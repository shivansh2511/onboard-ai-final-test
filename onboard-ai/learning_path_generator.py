# onboard-ai/learning_path_generator.py
import json
import os
from typing import List, Dict, Any
import google.generativeai as genai
import time
import random

# --- Configuration ---
GOOGLE_API_KEY = os.environ.get("GOOGLE_API_KEY")
if not GOOGLE_API_KEY:
    raise ValueError("GOOGLE_API_KEY environment variable not set.")

genai.configure(api_key=GOOGLE_API_KEY)
MODEL = genai.GenerativeModel("gemini-1.5-flash")


def _call_generative_ai_with_retry(prompt: str, max_retries: int = 3) -> Dict[str, Any]:
    """A robust wrapper for the Gemini API with exponential backoff and retry logic."""
    last_exception = None
    for attempt in range(max_retries):
        try:
            response = MODEL.generate_content(
                prompt,
                generation_config=genai.types.GenerationConfig(temperature=0.1)
            )
            # Handle potential non-JSON parts of the response
            cleaned_text = response.text
            json_start = cleaned_text.find('{')
            json_end = cleaned_text.rfind('}') + 1
            if json_start != -1 and json_end != -1:
                json_str = cleaned_text[json_start:json_end]
                return json.loads(json_str)
            raise json.JSONDecodeError("No valid JSON found in AI response", cleaned_text, 0)
        except json.JSONDecodeError as e:
            last_exception = e
            print(f"Attempt {attempt + 1} failed: AI returned malformed JSON. Retrying...")
            prompt += "\n\nReminder: Your previous response was not valid JSON. Please regenerate the response and ensure it strictly adheres to the requested JSON format, with no other text."
            time.sleep(2 ** attempt)
        except Exception as e:
            last_exception = e
            print(f"Attempt {attempt + 1} failed with API error: {e}. Retrying...")
            time.sleep(2 ** attempt)
    raise Exception(f"AI call failed after {max_retries} attempts. Last error: {last_exception}")

# --- NEW: Helper function to create a small, smart context sample ---
def _prune_and_simplify_context(all_elements: List[Dict], hotspot_files: List[str], max_elements: int = 100) -> List[Dict]:
    """Selects a representative sample of code elements, prioritizing hotspots."""
    
    # Helper to simplify a single element
    def simplify(el):
        return {
            "path": el.get("file_path"),
            "name": el.get("name"),
            "type": el.get("function_type"),
            "api_route": el.get("api_route"),
            "calls": el.get("calls_made", [])
        }

    # Prioritize elements from hotspot files
    hotspot_elements = [simplify(el) for el in all_elements if el.get("file_path") in hotspot_files]
    
    # Get a set of names we've already included to avoid duplicates
    included_names = {el['name'] for el in hotspot_elements}
    
    # Add other elements until we reach the max limit
    other_elements = [simplify(el) for el in all_elements if el.get("file_path") not in hotspot_files and el.get("name") not in included_names]
    
    # Combine the lists
    pruned_list = hotspot_elements
    remaining_space = max_elements - len(pruned_list)
    if remaining_space > 0:
        pruned_list.extend(other_elements[:remaining_space])
        
    return pruned_list[:max_elements]


def _clean_mermaid_code(raw_text: str) -> str:
    """Finds the start of a valid Mermaid diagram and strips any preceding junk."""
    # Look for the first occurrence of 'graph' or 'sequenceDiagram'
    graph_pos = raw_text.find('graph')
    sequence_pos = raw_text.find('sequenceDiagram')

    start_pos = -1
    if graph_pos != -1 and sequence_pos != -1:
        start_pos = min(graph_pos, sequence_pos)
    elif graph_pos != -1:
        start_pos = graph_pos
    elif sequence_pos != -1:
        start_pos = sequence_pos
    
    if start_pos != -1:
        return raw_text[start_pos:]
    
    # If no valid start is found, return the original text to let Mermaid handle the error
    return raw_text


def _generate_overview_and_architecture(
    sampled_elements: List[Dict],
    repo_name: str,
    hotspot_files: List[str],
    persona: str
) -> Dict[str, Any]:
    """Step 1: Generate the project overview and architecture diagram."""
    prompt = f"""
    You are a 10x principal engineer. Generate a high-level onboarding guide for a "{persona}" on the "{repo_name}" project.

    CRITICAL CONTEXT - GIT HOTSPOTS:
    These are the most important files: {json.dumps(hotspot_files, indent=2)}

    CODEBASE ANALYSIS (A Sample of Key Elements):
    {json.dumps(sampled_elements, indent=2)}

    YOUR TASKS:
    1.  **Project Overview:** Write a concise, insightful paragraph.
    2.  **Architecture Diagram:** Create a high-level Mermaid.js diagram (`graph TD`).

    OUTPUT FORMAT:
    Respond with ONLY a valid JSON object.
    {{
      "project_overview": "...",
      "architecture_diagram_mermaid": "..."
    }}
    """
    response_data = _call_generative_ai_with_retry(prompt)

    if 'architecture_diagram_mermaid' in response_data:
        response_data['architecture_diagram_mermaid'] = _clean_mermaid_code(response_data['architecture_diagram_mermaid'])

    return response_data


def _generate_critical_workflows(overview: str, sampled_elements: List[Dict], persona: str) -> List[Dict[str, str]]:
    """Step 2: Identify and diagram critical workflows."""
    prompt = f"""
    You are a senior product manager. Based on the context, identify UP TO 3 critical user workflows.

    Project Overview: "{overview}"
    Code Elements (Sample): {json.dumps(sampled_elements, indent=2)}

    OUTPUT FORMAT:
    Respond with ONLY a valid JSON object containing a "critical_workflows" array. For each workflow, provide:
    1. `name`: Short name.
    2. `description`: One-sentence summary.
    3. `diagram_mermaid`: A detailed Mermaid.js **sequenceDiagram**.
    4. `relevant_elements`: List of 3-4 code element names involved.
    """
    response_data = _call_generative_ai_with_retry(prompt)
    workflows = response_data.get("critical_workflows", [])
    
    for workflow in workflows:
        if 'diagram_mermaid' in workflow:
            workflow['diagram_mermaid'] = _clean_mermaid_code(workflow['diagram_mermaid'])

    return workflows

# --- MODIFIED: Main orchestrator now uses the pruned context ---
def generate_onboarding_json(
    analysis_results: List[Dict],
    repo_name: str,
    hotspot_files: List[str],
    persona: str = "Software Developer"
) -> Dict[str, Any]:
    """Orchestrates the full onboarding JSON generation."""
    if not analysis_results:
        return {"status": "error", "error_details": "No code elements were found to analyze."}

    # Step 1: Create a small, smart sample of the context
    pruned_context = _prune_and_simplify_context(analysis_results, hotspot_files)

    # Step 2: Generate overview and architecture using the small sample
    overview_data = _generate_overview_and_architecture(pruned_context, repo_name, hotspot_files, persona)
    overview_text = overview_data.get("project_overview", "An application for developers.")

    # Step 3: Generate workflows using the same small sample
    critical_workflows = _generate_critical_workflows(overview_text, pruned_context, persona)

    final_output = {
        "repo_name": repo_name,
        "persona": persona,
        "project_overview": overview_data.get("project_overview"),
        "architecture_diagram_mermaid": overview_data.get("architecture_diagram_mermaid"),
        "critical_workflows": critical_workflows,
        "hotspot_files": hotspot_files,
        "status": "complete",
        "disclaimer": "This content is AI-generated and may contain inaccuracies."
    }

    return final_output