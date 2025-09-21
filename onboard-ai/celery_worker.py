# onboard-ai/celery_worker.py
import os
import logging
import tempfile
import git
import subprocess
import datetime
from collections import defaultdict
from dataclasses import asdict
from celery import Celery

from google.cloud import firestore as google_firestore
from google.cloud.firestore_v1.base_query import FieldFilter
import firebase_admin

from code_analyzer import CodeAnalyzer, CodeElement
from learning_path_generator import generate_onboarding_json
from graph_db import db as graph_db
from pinecone import Pinecone
from sentence_transformers import SentenceTransformer

celery_app = Celery(__name__, broker=os.environ.get("CELERY_BROKER_URL"), backend=os.environ.get("CELERY_RESULT_BACKEND"))

if not firebase_admin._apps:
    firebase_admin.initialize_app()
db = google_firestore.Client()

PINECONE_API_KEY = os.environ.get("PINECONE_API_KEY")
if PINECONE_API_KEY:
    pc = Pinecone(api_key=PINECONE_API_KEY)
    pinecone_index = pc.Index("onboard-ai") 
    embedding_model = SentenceTransformer('all-MiniLM-L6-v2')
else:
    pinecone_index = None
    embedding_model = None

def _analyze_git_hotspots(repo_url: str, temp_dir: str) -> list[str]:
    try:
        subprocess.run(["git", "clone", "--depth", "100", repo_url, temp_dir], check=True, capture_output=True, text=True, timeout=300)
        repo = git.Repo(temp_dir)
        file_change_counts = defaultdict(int)
        for commit in repo.iter_commits(max_count=1000):
            for file_path in commit.stats.files:
                file_change_counts[file_path] += 1
        return [file for file, count in sorted(file_change_counts.items(), key=lambda item: item[1], reverse=True)[:10]]
    except Exception: return []

def _delete_collection(collection_ref, project_id, batch_size=500):
    query = collection_ref.where(filter=FieldFilter("projectId", "==", project_id)).limit(batch_size)
    deleted = 0
    while True:
        docs = list(query.stream())
        if not docs: break
        batch = db.batch()
        for doc in docs: batch.delete(doc.reference)
        batch.commit()
        deleted += len(docs)
    return deleted

def _clear_graph_data_for_project(project_id: str):
    graph_db.query("MATCH (n {projectId: $projectId}) DETACH DELETE n", parameters={"projectId": project_id})

def _save_analysis_to_firestore(project_id: str, elements: list) -> dict:
    _delete_collection(db.collection("code_elements"), project_id)
    _delete_collection(db.collection("function_calls"), project_id)
    batch = db.batch()
    element_id_map = {}
    commit_counter = 0
    for element in elements:
        element_ref = db.collection("code_elements").document()
        element_id_map[(element.file_path, element.name)] = element_ref.id
        element_data = asdict(element)
        element_data.pop("calls_made", None)
        element_data["projectId"] = project_id
        batch.set(element_ref, element_data)
        commit_counter += 1
        if commit_counter >= 450: batch.commit(); batch = db.batch(); commit_counter = 0
    for element in elements:
        if hasattr(element, 'calls_made') and element.calls_made:
            caller_id = element_id_map.get((element.file_path, element.name))
            if not caller_id: continue
            for callee_name in element.calls_made:
                call_ref = db.collection("function_calls").document()
                batch.set(call_ref, { "projectId": project_id, "callerId": caller_id, "callerName": element.name, "callerFilePath": element.file_path, "calleeName": callee_name })
                commit_counter += 1
                if commit_counter >= 450: batch.commit(); batch = db.batch(); commit_counter = 0
    if commit_counter > 0: batch.commit()
    return element_id_map

def _detect_project_roots(repo_path: str) -> list[str]:
    roots = [dirpath for dirpath, _, filenames in os.walk(repo_path) if 'package.json' in filenames]
    return roots if roots else [repo_path]

def _embed_and_upsert_elements(elements: list[CodeElement], element_id_map: dict, project_id: str):
    if not pinecone_index or not embedding_model: return
    for i in range(0, len(elements), 100):
        batch = elements[i : i + 100]
        texts_to_embed = [f"File: '{el.file_path}', Name: '{el.name}', Type: {el.function_type}, Code: {el.code_snippet}" for el in batch]
        embeddings = embedding_model.encode(texts_to_embed)
        vectors_to_upsert = []
        for el, embedding in zip(batch, embeddings):
            firestore_id = element_id_map.get((el.file_path, el.name))
            if firestore_id:
                vectors_to_upsert.append({"id": firestore_id, "values": embedding.tolist(), "metadata": {"projectId": project_id}})
        if vectors_to_upsert: pinecone_index.upsert(vectors=vectors_to_upsert)

# In celery_worker.py

@celery_app.task(name='run_analysis_task')
def run_analysis_task(project_id: str, repo_url: str, persona: str, github_token: str = None, include_paths: list[str] = None, exclude_paths: list[str] = None, branch: str = None):
    doc_ref = db.collection("projects").document(project_id)
    try:
        # --- THIS IS THE FIX ---
        # The worker's first action is to create the document.
        # .set(..., merge=True) is an "upsert": it creates if not present, or updates if it is.
        doc_ref.set({
            "repo_url": repo_url,
            "persona": persona,
            "status": "queued",
            "createdAt": datetime.datetime.now(datetime.timezone.utc).isoformat()
        }, merge=True)
        # --- END OF FIX ---

        _clear_graph_data_for_project(project_id)
        
        original_repo_url = repo_url # Keep original for repo_name
        if github_token: repo_url = repo_url.replace("https://", f"https://{github_token}@")
        
        with tempfile.TemporaryDirectory() as temp_dir:
            doc_ref.update({"status": "analyzing_history"})
            hotspot_files = _analyze_git_hotspots(repo_url, temp_dir)
            
            doc_ref.update({"status": "cloning_codebase"})
            clone_command = ["git", "clone", "--depth", "1", repo_url, temp_dir]
            if branch: clone_command[2:2] = ["--branch", branch]
            subprocess.run(clone_command, check=True, capture_output=True, text=True, timeout=300)
            
            doc_ref.update({"status": "analyzing_code"})
            analyzer = CodeAnalyzer()
            repo_name = original_repo_url.split('/')[-1].replace('.git', '')
            scan_roots = [os.path.join(temp_dir, path) for path in include_paths] if include_paths else _detect_project_roots(temp_dir)
            all_code_elements, initial_files = [], []
            supported_extensions = {".js", ".jsx", ".ts", ".tsx", ".py", ".java", ".go"}
            ignore_dirs = {'node_modules', '.git', 'dist', 'build'}
            if exclude_paths: ignore_dirs.update(exclude_paths)

            for root in scan_roots:
                for dirpath, dirnames, filenames in os.walk(root):
                    dirnames[:] = [d for d in dirnames if d not in ignore_dirs]
                    for filename in filenames:
                        if os.path.splitext(filename)[1].lower() in supported_extensions:
                            initial_files.append(os.path.relpath(os.path.join(dirpath, filename), temp_dir))
            
            analysis_queue = deque([(fp, {'base_path': ''}) for fp in sorted(list(set(initial_files)))])
            processed_keys = set()

            while analysis_queue:
                relative_path, context = analysis_queue.popleft()
                processing_key = (relative_path, context.get('base_path', ''))
                if processing_key in processed_keys: continue
                processed_keys.add(processing_key)

                full_path = os.path.join(temp_dir, relative_path)
                try:
                    with open(full_path, 'r', encoding='utf-8', errors='ignore') as f:
                        file_content = f.read()
                    analysis_output, new_tasks = analyzer.analyze_code(file_content, relative_path, context)
                    if analysis_output: all_code_elements.extend(analysis_output)
                    if new_tasks:
                        for base_path, router_file_path in new_tasks:
                            new_base_path = os.path.join(context.get('base_path', ''), base_path).replace('\\', '/')
                            if (router_file_path, new_base_path) not in processed_keys:
                                analysis_queue.appendleft((router_file_path, {'base_path': new_base_path}))
                except Exception as e: logging.error(f"Could not process file {relative_path}. Reason: {e}")
            
            if not all_code_elements:
                doc_ref.update({"status": "complete", "message": "No analyzable code elements found."}); return

            doc_ref.update({"status": "saving_analysis"})
            for element in all_code_elements:
                graph_db.query("MERGE (f:File {path: $path, projectId: $projectId})", {"path": element.file_path, "projectId": project_id})
                props = {k: v for k, v in asdict(element).items() if v is not None and k not in ['calls_made', 'code_snippet']}
                props["projectId"] = project_id
                label = "Class" if element.parent_class else "Function"
                graph_db.query(f"CREATE (e:{label} $props)", {"props": props})
                graph_db.query("MATCH (e {name: $name, file_path: $file_path, projectId: $projectId}), (f:File {path: $file_path, projectId: $projectId}) MERGE (e)-[:DEFINED_IN]->(f)", {"name": element.name, "file_path": element.file_path, "projectId": project_id})
            
            for element in all_code_elements:
                if element.calls_made:
                    for callee_name in element.calls_made:
                        graph_db.query("MATCH (caller {name: $caller_name, file_path: $caller_file, projectId: $projectId}), (callee {name: $callee_name, projectId: $projectId}) MERGE (caller)-[:CALLS]->(callee)", {"caller_name": element.name, "caller_file": element.file_path, "callee_name": callee_name, "projectId": project_id})
            
            element_id_map = _save_analysis_to_firestore(project_id, all_code_elements)
            doc_ref.update({"status": "embedding_code"})
            _embed_and_upsert_elements(all_code_elements, element_id_map, project_id)
            doc_ref.update({"status": "generating_ai_content"})
            final_json = generate_onboarding_json([asdict(el) for el in all_code_elements], repo_name, hotspot_files, persona)
            final_json["status"] = "complete"
            doc_ref.update(final_json)

    except Exception as e:
        logging.critical(f"A critical error occurred in analysis logic: {e}", exc_info=True)
        doc_ref.update({"status": "error", "error_details": str(e)})