# onboard-ai/main.py
from dotenv import load_dotenv
import firebase_admin
load_dotenv()
import warnings
import os
import json
import subprocess
import tempfile
import git
import base64
import hmac
import hashlib
from collections import defaultdict
from dataclasses import asdict
from flask import Flask, request
from flask_cors import CORS 
import threading
import uuid
import google.generativeai as genai
import datetime # <-- Added for timestamp
import re

from firebase_functions import firestore_fn, https_fn
from firebase_admin import initialize_app
from firebase_admin import auth
from google.cloud import firestore as google_firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from code_analyzer import CodeElement, CodeAnalyzer
from learning_path_generator import generate_onboarding_json
from celery_worker import run_analysis_task
import logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')

warnings.filterwarnings("ignore", category=UserWarning, module="google.auth.compute_engine._metadata")

# --- SHARED INITIALIZATION ---
auth_emulator_host = os.environ.get('FIREBASE_AUTH_EMULATOR_HOST')
logging.warning(f"DEBUG: FIREBASE_AUTH_EMULATOR_HOST is set to: {auth_emulator_host}")

if not firebase_admin._apps:
    initialize_app(options={'projectId': 'jobintro-ai'})

if os.environ.get('FIRESTORE_EMULATOR_HOST'):
    logging.info(f"Connecting to Firestore emulator at: {os.environ.get('FIRESTORE_EMULATOR_HOST')}")
    db = google_firestore.Client(project='jobintro-ai')
else:
    db = google_firestore.Client()
    

# Configure the Gemini AI Model
GOOGLE_API_KEY = os.environ.get("GOOGLE_API_KEY")
if GOOGLE_API_KEY:
    genai.configure(api_key=GOOGLE_API_KEY)
    MODEL = genai.GenerativeModel("gemini-1.5-flash")
else:
    logging.warning("GOOGLE_API_KEY environment variable not set. AI generation features will fail.")
    MODEL = None

app = Flask(__name__)
CORS(app)

# --- HELPER FUNCTIONS ---
# def _analyze_git_hotspots(repo_url: str, temp_dir: str) -> list[str]:
#     print("Analyzing Git history for hotspots...")
#     try:
#         subprocess.run(
#             ["git", "clone", "--depth", "100", repo_url, temp_dir],
#             check=True, capture_output=True, text=True, timeout=300
#         )
#         repo = git.Repo(temp_dir)
#         file_change_counts = defaultdict(int)
#         commits = list(repo.iter_commits(max_count=1000))
#         for commit in commits:
#             for file_path in commit.stats.files:
#                 file_change_counts[file_path] += 1
#         sorted_hotspots = sorted(file_change_counts.items(), key=lambda item: item[1], reverse=True)
#         return [file for file, count in sorted_hotspots[:10]]
#     except Exception as e:
#         print(f"Warning: Could not analyze Git history. Reason: {getattr(e, 'stderr', str(e))}")
#         return []

# def _delete_collection_by_project_id(collection_name: str, project_id: str):
#     print(f"Deleting existing documents from '{collection_name}' for projectId '{project_id}'...")
#     collection_ref = db.collection(collection_name)
#     query = collection_ref.where(filter=FieldFilter("projectId", "==", project_id))
#     deleted_count = 0
#     while True:
#         docs = query.limit(500).stream()
#         batch = db.batch()
#         doc_count_in_batch = 0
#         for doc in docs:
#             batch.delete(doc.reference)
#             doc_count_in_batch += 1
#         if doc_count_in_batch == 0:
#             break
#         batch.commit()
#         deleted_count += doc_count_in_batch
#     print(f"Deletion complete. Total deleted: {deleted_count}")

# def _save_analysis_to_firestore(project_id: str, elements: list[CodeElement]):
#     _delete_collection_by_project_id("code_elements", project_id)
#     _delete_collection_by_project_id("function_calls", project_id)
#     print(f"Saving {len(elements)} code elements to Firestore for project {project_id}...")
#     batch = db.batch()
#     element_id_map = {}
#     commit_counter = 0
#     MAX_WRITES_PER_BATCH = 450
#     for element in elements:
#         element_ref = db.collection("code_elements").document()
#         element_id_map[(element.file_path, element.name)] = element_ref.id
#         element_data = asdict(element)
#         element_data.pop("calls_made")
#         element_data["projectId"] = project_id
#         element_data["name_lowercase"] = element.name.lower() # Add a lowercase field for searching
#         element_data["file_path_lowercase"] = element.file_path.lower()
#         element_data["file_name_lowercase"] = os.path.basename(element.file_path).lower()
#         batch.set(element_ref, element_data)
#         commit_counter += 1
#         if commit_counter >= MAX_WRITES_PER_BATCH:
#             batch.commit()
#             batch = db.batch()
#             commit_counter = 0
#     for element in elements:
#         caller_id = element_id_map.get((element.file_path, element.name))
#         if not caller_id: continue
#         for callee_name in element.calls_made:
#             call_ref = db.collection("function_calls").document()
#             batch.set(call_ref, {
#                 "projectId": project_id,
#                 "callerId": caller_id,
#                 "callerName": element.name,
#                 "callerFilePath": element.file_path,
#                 "calleeName": callee_name
#             })
#             commit_counter += 1
#             if commit_counter >= MAX_WRITES_PER_BATCH:
#                 batch.commit()
#                 batch = db.batch()
#                 commit_counter = 0
#     if commit_counter > 0:
#         batch.commit()
#     print("Firestore granular save complete.")
    
def _retrieve_context_for_question(project_id: str, question: str) -> list[dict]:
    # This helper is used by ask_assistant, so it stays.
    question_lower = question.lower()
    file_paths = {p.strip('`\'"') for p in re.findall(r'[\w/]+\.(?:js|jsx|ts|tsx|py|java|go)\b', question_lower)}
    keywords_backticked = {k.lower() for k in re.findall(r'`([^`]+)`', question)}
    keywords_pascal_case = {k.lower() for k in re.findall(r'\b([A-Z][a-zA-Z0-9_]+)\b', question)}
    general_keywords = {w.lower() for w in re.split(r'\s|\?', question) if len(w) > 3 and w.lower() not in ['what', 'the', 'are', 'is', 'in', 'file']}
    all_keywords = list(keywords_backticked | keywords_pascal_case | general_keywords)
    context_elements = {}
    if file_paths:
        file_query = db.collection("code_elements").where(filter=FieldFilter("projectId", "==", project_id)).where(filter=FieldFilter("file_name_lowercase", "in", list(file_paths)[:30])).limit(10).stream()
        for el in file_query: context_elements[el.id] = el.to_dict()
    if all_keywords:
        keyword_query = db.collection("code_elements").where(filter=FieldFilter("projectId", "==", project_id)).where(filter=FieldFilter("name_lowercase", "in", all_keywords[:30])).limit(5).stream()
        for el in keyword_query: context_elements[el.id] = el.to_dict()
    return list(context_elements.values())



# +++ AFTER (Replace the whole function) +++
def _generate_answer_with_ai(question: str, context: list[dict]): # -> Note: No return type hint
    if not MODEL:
        yield "AI model is not configured. Please set the GOOGLE_API_KEY."
        return

    prompt = f"""
    You are an expert AI programming assistant. Your task is to answer a developer's question about a codebase.
    Base your answer *exclusively* on the context provided below. Do not guess or provide information not present in the context.
    If the context does not contain the answer, say "I could not find enough information in the codebase to answer that."

    **USER'S QUESTION:**
    {question}

    **RELEVANT CODE CONTEXT:**
    ```json
    {json.dumps(context, indent=2)}
    ```

    **YOUR ANSWER:**
    """
    try:
        # 1. Add stream=True to the API call
        response_stream = MODEL.generate_content(
            prompt,
            generation_config=genai.types.GenerationConfig(temperature=0.1),
            stream=True
        )
        
        # 2. Loop through the stream and yield each chunk
        for chunk in response_stream:
            yield chunk.text

    except Exception as e:
        print(f"Gemini API call failed: {e}")
        yield "There was an error generating the AI response."
        
            
def _retrieve_context_for_learning_path(project_id: str) -> dict:
    """
    Fetches the high-level project summary and a sample of the most
    important code elements to be used as context for the AI.
    """
    # 1. Fetch the main project summary document
    project_doc_ref = db.collection("projects").document(project_id)
    project_doc = project_doc_ref.get()
    if not project_doc.exists:
        raise ValueError(f"Project with ID {project_id} not found.")

    project_data = project_doc.to_dict()
    hotspot_files = project_data.get("hotspot_files", [])

    # 2. Fetch a sample of code elements, prioritizing hotspots
    elements_context = []
    if hotspot_files:
        hotspot_query = db.collection("code_elements") \
            .where(filter=FieldFilter("projectId", "==", project_id)) \
            .where(filter=FieldFilter("file_path", "in", hotspot_files)) \
            .limit(20) \
            .stream()
        elements_context.extend([el.to_dict() for el in hotspot_query])

    # If we need more context, grab some other elements
    if len(elements_context) < 20:
        other_elements_query = db.collection("code_elements") \
            .where(filter=FieldFilter("projectId", "==", project_id)) \
            .limit(20 - len(elements_context)) \
            .stream()
        elements_context.extend([el.to_dict() for el in other_elements_query])

    return {
        "project_overview": project_data.get("project_overview"),
        "critical_workflows": project_data.get("critical_workflows"),
        "hotspot_files": hotspot_files,
        "code_elements_sample": elements_context
    }
    

# In main.py, replace the existing function with this one.

def _generate_curriculum_with_ai(persona: str, context: dict) -> dict:
    """Constructs a prompt and calls the Gemini AI to generate a learning path."""
    if not MODEL:
        raise Exception("AI model is not configured.")

    # Prune context for a more focused prompt
    for element in context.get("code_elements_sample", []):
        element.pop("code_snippet", None)

    # --- REFINED PROMPT STARTS HERE ---
    prompt = f"""
    You are an expert senior developer creating a focused, step-by-step onboarding plan for a new hire.

    **New Hire Persona:** {persona}

    **Project Context:**
    - **Most Actively Developed Files (Hotspots):** {', '.join(context.get("hotspot_files", []))}
    - **Key Code Elements (Sample):** {json.dumps(context.get("code_elements_sample"), indent=2)}

    **Your Task:**
    Based *only* on the context above, generate a step-by-step learning path for the "{persona}".
    
    # CHANGED: Increased the number of steps to provide more value.
    The path should consist of 5 to 7 logical steps, ordered from high-level concepts to specific implementation details.
    
    For each step, provide a clear "title", a concise "explanation", and a list of up to 3 relevant "element_names" from the "Key Code Elements" that the new hire should study.

    # ADDED: Stricter output formatting to ensure reliable JSON.
    **CRITICAL:** Your entire response must be ONLY the raw JSON object, starting with {{ and ending with }}. Do not wrap it in markdown like ```json or add any other explanatory text.

    **JSON Format:**
    {{
      "steps": [
        {{
          "title": "Step 1: High-Level Overview & Core Components",
          "explanation": "Start by understanding the most active parts of the codebase and the main application component.",
          "element_names": ["App"]
        }},
        {{
          "title": "...",
          "explanation": "...",
          "element_names": ["..."]
        }}
      ]
    }}
    """
    # --- REFINED PROMPT ENDS HERE ---
    try:
        response = MODEL.generate_content(
            prompt,
            generation_config=genai.types.GenerationConfig(temperature=0.2)
        )
        cleaned_text = response.text.replace("```json", "").replace("```", "").strip()
        return json.loads(cleaned_text)
    except Exception as e:
        print(f"Gemini API call failed for curriculum generation: {e}")
        raise  
    
def _route_to_regex(route_pattern: str) -> re.Pattern:
    """
    Converts a framework-style route pattern (e.g., /users/:id) into a compiled regex object.
    """
    # This line replaces patterns like ':id' or ':name' with a regex group `([^/]+)`
    # which means "match one or more characters that are not a forward slash".
    regex_pattern = re.sub(r':\w+', r'([^/]+)', route_pattern)
    
    # This wraps the pattern to ensure it matches the entire path from start (^) to end ($),
    # and makes a trailing slash optional (/?).
    return re.compile(f"^{regex_pattern}/?$")


# This is the complete function to add back to main.py

# def _detect_project_roots(repo_path: str) -> list[str]:
#     """
#     Scans a repository to find directories that appear to be project roots.
#     For now, it identifies roots by the presence of a 'package.json' file.
#     """
#     print(f"Detecting project roots in: {repo_path}")
#     project_roots = []
    
#     root_identifiers = {'package.json'}
#     ignore_dirs = {'node_modules', '.git', 'dist', 'build'}

#     for dirpath, dirnames, filenames in os.walk(repo_path):
#         dirnames[:] = [d for d in dirnames if d not in ignore_dirs]
        
#         if any(f in filenames for f in root_identifiers):
#             print(f"  -> Found project root at: {os.path.relpath(dirpath, repo_path)}")
#             project_roots.append(dirpath)
            
#     if not project_roots:
#         print("  -> No specific project roots found. Analyzing the entire repository.")
#         return [repo_path]
        
#     return project_roots

# --- CORE ANALYSIS LOGIC ---

# In main.py
# def _run_analysis_logic(project_id: str, repo_url: str, persona: str, github_token: str = None, include_paths: list[str] = None, exclude_paths: list[str] = None, branch: str = None):
#     """
#     Orchestrates the entire analysis process for a given Git repository.
#     """
#     doc_ref = db.collection("projects").document(project_id)
#     try:
#         if not repo_url:
#             raise ValueError("Request must include 'repo_url'.")
        
#         if github_token and repo_url.startswith("https://github.com"):
#             logging.info("Using GitHub token for private repository.")
#             # This transforms the URL into: https://<token>@github.com/...
#             repo_url = repo_url.replace("https://", f"https://{github_token}@")

#         doc_ref.update({"status": "analyzing_history"})
#         with tempfile.TemporaryDirectory() as history_dir:
#             hotspot_files = _analyze_git_hotspots(repo_url, history_dir)
        
#         logging.info("Step 1 (Hotspot Analysis) complete.")

#         doc_ref.update({"status": "cloning_codebase"})
        
#         # <<< FIX 1: Use a dictionary to store elements, preventing duplicates >>>
#         all_code_elements_map = {}
        
#         with tempfile.TemporaryDirectory() as temp_dir:
#             clone_command = ["git", "clone"]
#             if branch:
#                 clone_command.extend(["--branch", branch])
#             clone_command.extend(["--depth", "1", repo_url, temp_dir])
#             subprocess.run(clone_command, check=True, capture_output=True, text=True, timeout=300)
            
#             logging.info(f"Step 2 (Code Cloning) complete. Cloned into {temp_dir}")
            
#             doc_ref.update({"status": "analyzing_code"})
#             analyzer = CodeAnalyzer()
#             repo_name = repo_url.split('/')[-1].replace('.git', '')

#             scan_roots = [os.path.join(temp_dir, path) for path in include_paths] if include_paths else _detect_project_roots(temp_dir)
#             logging.warning(f"DEBUGGING SCAN ROOTS: The detected roots are {scan_roots}")
#             logging.info(f"Scan roots determined: {scan_roots}")

#             initial_files = []
#             supported_extensions = {".js", ".jsx", ".ts", ".tsx", ".py", ".java", ".go"}
#             ignore_dirs = {'node_modules', '.git', 'dist', 'build', 'coverage', '.vscode', '.idea', 'public'}
#             if exclude_paths:
#                 ignore_dirs.update(exclude_paths)

#             for root in scan_roots:
#                 for dirpath, dirnames, filenames in os.walk(root):
#                     dirnames[:] = [d for d in dirnames if d not in ignore_dirs]
#                     for filename in filenames:
#                         if os.path.splitext(filename)[1].lower() in supported_extensions:
#                             initial_files.append(os.path.relpath(os.path.join(dirpath, filename), temp_dir))

#             logging.info(f"Found {len(initial_files)} initial files to analyze.")
            
#             analysis_queue = [(file_path, {'base_path': ''}) for file_path in initial_files]
#             processed_keys = set()
            
#             logging.info(f"Analysis queue initialized with {len(analysis_queue)} items.")

#             while analysis_queue:
#                 relative_path, context = analysis_queue.pop(0)
                
#                 # Use a combined key to allow re-processing with different context
#                 processing_key = (relative_path, context.get('base_path', ''))
#                 if processing_key in processed_keys:
#                     continue
#                 processed_keys.add(processing_key)

#                 logging.info(f"Analyzing: {relative_path} with base path: '{context.get('base_path')}'")
                
#                 full_path = os.path.join(temp_dir, relative_path)
#                 try:
#                     with open(full_path, 'r', encoding='utf-8', errors='ignore') as f:
#                         file_content = f.read()
                    
#                     analysis_output, new_tasks = analyzer.analyze_code(file_content, relative_path, context)
                    
#                     if analysis_output:
#                         # <<< FIX 2: Update the dictionary, overwriting old data >>>
#                         for element in analysis_output:
#                             element_key = (element.file_path, element.name)
#                             all_code_elements_map[element_key] = element

#                     for base_path, router_file_path in new_tasks:
#                         new_base_path = os.path.join(context.get('base_path', ''), base_path).replace('\\', '/')
#                         logging.info(f"  -> Found router mount. Queuing: {router_file_path} with base path: '{new_base_path}'")
#                         new_key = (router_file_path, new_base_path)
#                         if new_key not in processed_keys:
#                             analysis_queue.append((router_file_path, {'base_path': new_base_path}))
                
#                 except FileNotFoundError:
#                     logging.warning(f"Could not find file {relative_path} specified in an import. Skipping.")
#                 except Exception as e:
#                     logging.error(f"Could not process file {relative_path}. Reason: {e}", exc_info=True)
        
#         # <<< FIX 3: Convert the map back to a list for saving >>>
#         final_elements_list = list(all_code_elements_map.values())

#         if not final_elements_list:
#             doc_ref.update({"status": "complete", "message": "No analyzable code elements found."})
#             return
        
#         logging.info("Analysis complete. Saving results.")
#         doc_ref.update({"status": "saving_analysis"})
#         _save_analysis_to_firestore(project_id, final_elements_list)
#         doc_ref.update({"status": "generating_ai_content"})
#         analysis_results_dicts = [asdict(el) for el in final_elements_list]
#         final_json = generate_onboarding_json(analysis_results_dicts, repo_name, hotspot_files, persona)
#         final_json["analyzed_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
#         doc_ref.update(final_json)

#     except Exception as e:
#         logging.critical(f"A critical error occurred in analysis logic: {e}", exc_info=True)
#         doc_ref.update({"status": "error", "error_details": str(e)})
        
                    
# --- CLOUD FUNCTION: ANALYSIS TRIGGER ---
@firestore_fn.on_document_created(document="/projects/{projectId}")
def analyze_repository(event: firestore_fn.Event[firestore_fn.Change]) -> None:
    project_id = event.params["projectId"]
    project_data = event.data.to_dict()
    repo_url = project_data.get("repo_url")
    persona = project_data.get("persona", "Software Developer")
    config = project_data.get("config", {})
    
    # Send the job to the Celery queue
    run_analysis_task.delay(
        project_id=project_id, 
        repo_url=repo_url, 
        persona=persona, 
        branch=config.get("branch"),
        include_paths=config.get("includePaths"),
        exclude_paths=config.get("excludePaths")
    )
    logging.info(f"Task for new project {project_id} has been queued from Firestore trigger.")

# --- LOCAL FLASK ENDPOINT: ANALYSIS TRIGGER ---

@app.route("/", methods=["POST"])
def index():
    data = request.get_json()
    project_id = data.get("projectId")
    repo_url = data.get("repoUrl")
    persona = data.get("persona")
    github_token = data.get("githubToken")

    if not project_id or not repo_url:
        return {"error": "projectId and repoUrl are required"}, 400

    # The API's only job is to queue the task.
    # It passes all necessary info directly to the worker.
    run_analysis_task.delay(project_id, repo_url, persona, github_token)

    logging.info(f"Task for projectId {project_id} has been queued.")
    return {"message": "OK, analysis has been queued.", "projectId": project_id}, 200

def _verify_github_signature(req: request):
    """Verifies the GitHub webhook signature against our stored secret."""
    signature = req.headers.get("X-Hub-Signature-256")
    if not signature:
        raise Exception("Request is missing X-Hub-Signature-256 header.")

    payload = req.get_data()
    
    # Find the project based on the repo URL in the payload
    payload_data = req.get_json()
    repo_url = payload_data.get("repository", {}).get("clone_url")
    if not repo_url:
        raise Exception("Webhook payload is missing repository clone_url.")
    
    project_query = db.collection("projects").where(filter=FieldFilter("repo_url", "==", repo_url)).limit(1).stream()
    project_doc = next(project_query, None)
    
    if not project_doc:
        raise Exception(f"No project found with repo_url: {repo_url}")
    
    project_data = project_doc.to_dict()
    secret = project_data.get("githubWebhookSecret")
    
    if not secret:
        raise Exception(f"Project {project_doc.id} does not have a webhook secret configured.")

    # Compare the signatures
    expected_hash = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    expected_signature = f"sha256={expected_hash}"

    if not hmac.compare_digest(expected_signature, signature):
        raise Exception("Invalid webhook signature.")
        
    logging.info(f"GitHub signature verified successfully for project {project_doc.id}")
    return project_doc.id, project_data

@app.route("/webhook/github", methods=['POST'])
def github_webhook_endpoint():
    """Receives webhook events from GitHub, verifies them, and triggers re-analysis."""
    try:
        # We only care about push events
        if request.headers.get("X-GitHub-Event") != "push":
            return {"status": "ok", "message": "Event ignored (not a push event)."}, 200

        project_id, project_data = _verify_github_signature(request)
        
        payload_data = request.get_json()
        # We only care about pushes to the default branch (e.g., refs/heads/main)
        default_branch = payload_data.get("repository", {}).get("default_branch", "main")
        if payload_data.get("ref") != f"refs/heads/{default_branch}":
             return {"status": "ok", "message": f"Event ignored (not a push to default branch '{default_branch}')."}, 200

        logging.info(f"Webhook received for project {project_id}. Triggering re-analysis.")
        
        # Trigger the same Celery task as our main endpoint
        run_analysis_task.delay(
            project_id=project_id,
            repo_url=project_data.get("repo_url"),
            persona=project_data.get("persona")
        )
        
        return {"status": "ok", "message": "Re-analysis task queued."}, 200

    except Exception as e:
        logging.error(f"Error processing GitHub webhook: {e}", exc_info=True)
        return {"status": "error", "message": str(e)}, 400

@app.route("/projects/<project_id>/webhook", methods=['POST'])
def configure_webhook_secret(project_id):
    """An endpoint for the user to save their GitHub webhook secret."""
    try:
        data = request.get_json()
        secret = data.get("secret")
        if not secret:
            return {"error": "Secret is required."}, 400
        
        doc_ref = db.collection("projects").document(project_id)
        doc_ref.update({"githubWebhookSecret": secret})
        
        logging.info(f"Successfully configured webhook secret for project {project_id}")
        return {"message": "Webhook secret saved successfully."}, 200
    except Exception as e:
        logging.error(f"Error saving webhook secret for project {project_id}: {e}", exc_info=True)
        return {"error": "An internal error occurred."}, 500



# --- CLOUD FUNCTION: WORKFLOW TRACING ---

@https_fn.on_request()
def trace_workflow(req: https_fn.Request) -> https_fn.Response:
    headers = {"Access-Control-Allow-Origin": "*"}
    if req.method == 'OPTIONS':
        headers.update({'Access-Control-Allow-Methods': 'POST', 'Access-Control-Allow-Headers': 'Content-Type', 'Access-Control-Max-Age': '3600'})
        return https_fn.Response(status=204, headers=headers)
    try:
        data = req.get_json()
        element_id = data.get("elementId")
        project_id = data.get("projectId")

        if not element_id or not project_id:
            return https_fn.Response(json.dumps({"error": "elementId and projectId are required"}), status=400, headers=headers)
            
        frontend_element_doc = db.collection("code_elements").document(element_id).get()
        if not frontend_element_doc.exists:
            return https_fn.Response(json.dumps({"error": "Frontend element not found"}), status=404, headers=headers)

        frontend_element = frontend_element_doc.to_dict()
        frontend_element['id'] = frontend_element_doc.id
        
        api_calls_query = db.collection("function_calls").where(filter=FieldFilter("callerId", "==", element_id)).stream()
        traces = []
        api_calls_found = False

        all_handlers_query = db.collection("code_elements").where(filter=FieldFilter("projectId", "==", project_id)).where(filter=FieldFilter("function_type", "==", "api_handler")).stream()
        all_handlers = list(all_handlers_query)
        
        for call in api_calls_query:
            callee_name = call.get("calleeName")
            if callee_name and callee_name.startswith("API_CALL:"):
                api_calls_found = True
                called_api_route = callee_name.replace("API_CALL:", "").strip()
                
                backend_handler_doc = None

                # --- METHOD 1: Regex Match (For simple dynamic routes like /users/${id}) ---
                for handler_doc in all_handlers:
                    handler_pattern = handler_doc.to_dict().get("api_route")
                    if handler_pattern:
                        route_regex = _route_to_regex(handler_pattern)
                        if route_regex.match(called_api_route):
                            backend_handler_doc = handler_doc
                            break
                
                # --- METHOD 2: Heuristic Fallback (For complex variables like ${setAvatarRoute}) ---
                if not backend_handler_doc and '${' in called_api_route:
                    print("Regex match failed, trying heuristic search...")
                    # Extract variable names from the template string, e.g., ["setAvatarRoute", "user"]
                    template_vars = [v.split('.')[0].lower() for v in re.findall(r'\$\{(.*?)\}', called_api_route)]
                    
                    best_match = None
                    highest_score = 0

                    for handler_doc in all_handlers:
                        handler_pattern = handler_doc.to_dict().get("api_route")
                        if handler_pattern:
                            # Get static parts of the handler, e.g., ["api", "auth", "setavatar"]
                            static_parts = [part.lower() for part in handler_pattern.split('/') if not part.startswith(':') and part]
                            if not static_parts: continue

                            current_score = 0
                            # Check if any part of the backend route is in our template variable names
                            for part in static_parts:
                                for var in template_vars:
                                    if part in var:
                                        current_score += 1
                            
                            if current_score > highest_score:
                                highest_score = current_score
                                best_match = handler_doc
                    
                    if highest_score > 0:
                        backend_handler_doc = best_match

                # --- Final Result Processing ---
                if backend_handler_doc:
                    handler_data = backend_handler_doc.to_dict()
                    handler_data['id'] = backend_handler_doc.id
                    traces.append({"status": "COMPLETE_TRACE", "api_route": called_api_route, "frontend_element": frontend_element, "backend_handler": handler_data})
                else:
                    traces.append({"status": "PARTIAL_TRACE_NO_HANDLER", "api_route": called_api_route, "frontend_element": frontend_element, "backend_handler": None})

        if not api_calls_found:
            return https_fn.Response(json.dumps({"status": "NO_API_CALLS_FOUND", "traces": [], "frontend_element": frontend_element}), status=200, headers=headers)
        
        return https_fn.Response(json.dumps({"traces": traces}), status=200, headers=headers)
    except Exception as e:
        print(f"Error in trace_workflow: {e}")
        return https_fn.Response(json.dumps({"error": "An internal error occurred."}), status=500, headers=headers)
        
    
# --- LOCAL FLASK ENDPOINT: WORKFLOW TRACING ---
@app.route("/trace_workflow", methods=['POST', 'OPTIONS'])
def local_trace_workflow():
    class MockRequest:
        def __init__(self, data, method, headers):
            self._json = data
            self.method = method
            self.headers = headers
        def get_json(self):
            return self._json
    # Pass request.method to the mock object
    mock_req = MockRequest(request.get_json(silent=True), request.method, request.headers)
    response = trace_workflow(mock_req)
    return (response.data, response.status_code, response.headers)

# --- CLOUD FUNCTION: IMPACT ANALYSIS ---
@https_fn.on_request()
def get_impact_analysis(req: https_fn.Request) -> https_fn.Response:
    headers = {"Access-Control-Allow-Origin": "*"}
    if req.method == 'OPTIONS':
        headers.update({'Access-Control-Allow-Methods': 'POST', 'Access-Control-Allow-Headers': 'Content-Type', 'Access-Control-Max-Age': '3600'})
        return https_fn.Response(status=204, headers=headers)
    try:
        data = req.get_json()
        function_name = data.get("functionName")
        project_id = data.get("projectId")
        if not function_name or not project_id:
            return https_fn.Response(json.dumps({"error": "functionName and projectId are required"}), status=400, headers=headers)
        print(f"Running impact analysis for function '{function_name}' in project '{project_id}'")
        impact_tree = {"name": function_name, "callers": []}
        queue = [(function_name, impact_tree)]
        processed_functions = {function_name}
        while queue:
            current_func_name, current_parent_node = queue.pop(0)
            callers_query = db.collection("function_calls").where(filter=FieldFilter("projectId", "==", project_id)).where(filter=FieldFilter("calleeName", "==", current_func_name)).stream()
            for call in callers_query:
                caller_data = call.to_dict()
                caller_name = caller_data.get("callerName")
                if caller_name and caller_name not in processed_functions:
                    processed_functions.add(caller_name)
                    caller_node = {"name": caller_name, "filePath": caller_data.get("callerFilePath"), "elementId": caller_data.get("callerId"), "callers": []}
                    current_parent_node["callers"].append(caller_node)
                    queue.append((caller_name, caller_node))
        return https_fn.Response(json.dumps(impact_tree), status=200, headers=headers)
    except Exception as e:
        print(f"Error in get_impact_analysis: {e}")
        return https_fn.Response(json.dumps({"error": "An internal error occurred."}), status=500, headers=headers)

# --- LOCAL FLASK ENDPOINT: IMPACT ANALYSIS ---
@app.route("/get_impact_analysis", methods=['POST', 'OPTIONS'])
def local_get_impact_analysis():
    class MockRequest:
        def __init__(self, data, method):
            self._json = data
            self.method = method
        def get_json(self):
            return self._json
    # Pass request.method to the mock object
    mock_req = MockRequest(request.get_json(silent=True), request.method)
    response = get_impact_analysis(mock_req)
    return (response.data, response.status_code, response.headers)

# --- V2 FEATURE: AI Q&A ASSISTANT ---

@https_fn.on_request()
def ask_assistant(req: https_fn.Request) -> https_fn.Response:
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive"
    }
    if req.method == 'OPTIONS':
        headers.update({'Access-Control-Allow-Methods': 'POST', 'Access-Control-Allow-Headers': 'Content-Type', 'Access-Control-Max-Age': '3600'})
        return https_fn.Response(status=204, headers=headers)
        
    try:
        data = req.get_json()
        project_id = data.get("projectId")
        question = data.get("question")

        if not project_id or not question:
            return https_fn.Response("projectId and question are required", status=400, headers=headers)
            
        logging.info(f"Received question for project '{project_id}': '{question}'")
        
        doc_ref = db.collection("projects").document(project_id)

        # --- NEW LOGIC: CHAT HISTORY ---
        # STEP 1: Immediately save the user's question to the database.
        user_message = {
            "role": "user",
            "content": question,
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat()
        }
        # Use ArrayUnion to safely append the new message to the history array.
        doc_ref.update({"chatHistory": google_firestore.ArrayUnion([user_message])})
        
        retrieved_context = _retrieve_context_for_question(project_id, question)
        
        # STEP 2: Create a new generator that saves the AI's answer AFTER streaming.
        def saving_response_generator():
            if not retrieved_context:
                error_message = "I'm sorry, I couldn't find any specific code elements related to your question. Could you try asking about a specific function or component?"
                
                # Still save the assistant's canned response to history
                assistant_message = {
                    "role": "assistant",
                    "content": error_message,
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat()
                }
                doc_ref.update({"chatHistory": google_firestore.ArrayUnion([assistant_message])})
                yield f"data: {json.dumps({'text': error_message})}\n\n"
                return

            full_answer_chunks = []
            # Get the original generator that calls the AI
            ai_stream_generator = _generate_answer_with_ai(question, retrieved_context)

            # Stream to the user while collecting the chunks
            for chunk in ai_stream_generator:
                full_answer_chunks.append(chunk)
                yield f"data: {json.dumps({'text': chunk})}\n\n"

            # After the stream is finished, save the complete answer.
            full_answer = "".join(full_answer_chunks)
            assistant_message = {
                "role": "assistant",
                "content": full_answer,
                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat()
            }
            doc_ref.update({"chatHistory": google_firestore.ArrayUnion([assistant_message])})

        # Return a streaming response, passing our new saving_response_generator to it.
        return https_fn.Response(saving_response_generator(), headers=headers)

    except Exception as e:
        logging.error(f"Error in ask_assistant: {e}", exc_info=True)
        error_headers = {"Access-Control-Allow-Origin": "*", "Content-Type": "application/json"}
        return https_fn.Response(json.dumps({"error": f"An internal error occurred: {e}"}), status=500, headers=error_headers)    
        
        
# --- LOCAL FLASK ENDPOINT: AI Q&A ASSISTANT ---
@app.route("/ask", methods=['POST', 'OPTIONS'])
def local_ask_assistant():
    class MockRequest:
        def __init__(self, data, method, headers):
            self._json = data
            self.method = method
            self.headers = headers
        def get_json(self):
            return self._json
    # Pass request.method to the mock object
    mock_req = MockRequest(request.get_json(silent=True), request.method, request.headers)
    response = ask_assistant(mock_req)
    return (response.data, response.status_code, response.headers)

# --- NEW: ENDPOINT TO EXPORT FULL JSON REPORT ---
@https_fn.on_request()
def get_full_report(req: https_fn.Request) -> https_fn.Response:
    headers = {"Access-Control-Allow-Origin": "*", 'Content-Type': 'application/json'}
    if req.method == 'OPTIONS':
        headers.update({
            'Access-Control-Allow-Methods': 'GET',
            'Access-Control-Allow-Headers': 'Content-Type',
            'Access-Control-Max-Age': '3600'
        })
        return https_fn.Response(status=204, headers=headers)

    try:
        project_id = req.path.split('/')[-1]
        if not project_id:
            return https_fn.Response(json.dumps({"error": "Project ID is required in the URL."}), status=400, headers=headers)

        print(f"Generating full report for project ID: {project_id}")

        project_doc = db.collection("projects").document(project_id).get()
        if not project_doc.exists:
            return https_fn.Response(json.dumps({"error": "Project not found"}), status=404, headers=headers)

        full_report = project_doc.to_dict()
        full_report["projectId"] = project_id

        # --- THIS IS THE FIX ---
        # We now explicitly add the document ID to each element's data
        elements_query = db.collection("code_elements").where(filter=FieldFilter("projectId", "==", project_id)).limit(1000).stream()
        code_elements_list = []
        for doc in elements_query:
            element_data = doc.to_dict()
            element_data['id'] = doc.id  # Add the document ID here
            code_elements_list.append(element_data)
        full_report["code_elements"] = code_elements_list
        # ---------------------

        calls_query = db.collection("function_calls").where(filter=FieldFilter("projectId", "==", project_id)).limit(2000).stream()
        function_calls_list = [doc.to_dict() for doc in calls_query]

        dependency_graph = {"internal": defaultdict(list), "external": set()}
        all_internal_elements = {(el.get("file_path"), el.get("name")) for el in full_report["code_elements"]}

        for call in function_calls_list:
            caller_file = call.get("callerFilePath")
            callee_name = call.get("calleeName")
            is_internal = any(callee_name == name and file_path.endswith(caller_file) for file_path, name in all_internal_elements) or callee_name.startswith("./")

            if not is_internal and '.' in callee_name or not any(c in callee_name for c in './'):
                dependency_graph["external"].add(callee_name.split('.')[0])
            else:
                dependency_graph["internal"][caller_file].append(callee_name)

        dependency_graph["external"] = sorted(list(dependency_graph["external"]))
        full_report["dependency_graph"] = dependency_graph
        full_report.pop("function_calls", None)

        class CustomEncoder(json.JSONEncoder):
            def default(self, obj):
                if hasattr(obj, 'isoformat'):
                    return obj.isoformat()
                return super().default(obj)

        return https_fn.Response(json.dumps(full_report, cls=CustomEncoder, indent=2), status=200, headers=headers)

    except Exception as e:
        print(f"Error in get_full_report: {e}")
        return https_fn.Response(json.dumps({"error": "An internal error occurred."}), status=500, headers=headers)

# Add a local test route that accepts a URL parameter
@app.route("/get_full_report/<project_id>", methods=['GET', 'OPTIONS'])
def local_get_full_report(project_id):
    # Handle CORS preflight request
    if request.method == 'OPTIONS':
        headers = {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET',
            'Access-Control-Allow-Headers': 'Content-Type',
            'Access-Control-Max-Age': '3600'
        }
        return ('', 204, headers)

    logging.info(f"--- local_get_full_report endpoint hit for projectId: {project_id} ---")
    
    class MockRequest:
        def __init__(self, path, method):
            self.path = path
            self.method = method

    mock_req = MockRequest(f"/get_full_report/{project_id}", request.method)
    response = get_full_report(mock_req)
    return (response.data, response.status_code, response.headers)

# --- V3 FEATURE: PERSONALIZED LEARNING PATHS ---
@https_fn.on_request()
def generate_learning_path(req: https_fn.Request) -> https_fn.Response:
    """
    Generates a personalized learning path for a given project and developer persona.
    """
    headers = {"Access-Control-Allow-Origin": "*"}
    if req.method == 'OPTIONS':
        headers.update({
            'Access-Control-Allow-Methods': 'POST',
            'Access-Control-Allow-Headers': 'Content-Type',
            'Access-Control-Max-Age': '3600'
        })
        return https_fn.Response(status=204, headers=headers)

    try:
        data = req.get_json()
        project_id = data.get("projectId")
        persona = data.get("persona")

        if not project_id or not persona:
            return https_fn.Response(json.dumps({"error": "projectId and persona are required"}), status=400, headers=headers)

        print(f"Generating learning path for project '{project_id}' with persona '{persona}'")

        # Step 1: Retrieve Context
        context = _retrieve_context_for_learning_path(project_id)

        # Step 2 & 3: Augment Prompt, Generate Curriculum, and Save
        learning_path_data = _generate_curriculum_with_ai(persona, context)

        # Add metadata before saving
        learning_path_data['projectId'] = project_id
        learning_path_data['persona'] = persona
        learning_path_data['userId'] = "default_user" # Placeholder for future multi-user support
        learning_path_data['createdAt'] = datetime.datetime.now(datetime.timezone.utc).isoformat()

        # Save the new learning path to Firestore
        path_doc_ref = db.collection("learning_paths").document()
        path_doc_ref.set(learning_path_data)

        response_data = {
            "message": "Successfully generated learning path.",
            "learningPathId": path_doc_ref.id,
            "data": learning_path_data
        }

        return https_fn.Response(json.dumps(response_data), status=200, headers=headers)

    except Exception as e:
        print(f"Error in generate_learning_path: {e}")
        return https_fn.Response(json.dumps({"error": f"An internal error occurred: {e}"}), status=500, headers=headers)

# Also add a local test route to the Flask app
@app.route("/generate_learning_path", methods=['POST', 'OPTIONS'])
def local_generate_learning_path():
    """A local Flask route to simulate the generate_learning_path function."""
    class MockRequest:
        def __init__(self, data, method):
            self._json = data
            self.method = method
        def get_json(self):
            return self._json

    mock_req = MockRequest(request.get_json(silent=True), request.method)
    response = generate_learning_path(mock_req)

    return (response.data, response.status_code, response.headers)

@app.route("/health")
def health_check():
    """A simple endpoint to confirm the server is reachable."""
    print("Health check endpoint was hit successfully!")
    return "Server is running!", 200


# --- ENTRY POINT FOR DOCKER ---
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8081)))