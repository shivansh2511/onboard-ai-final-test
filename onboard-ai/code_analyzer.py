# onboard-ai/code_analyzer.py
import os
import re
import logging
from collections import deque, defaultdict
from typing import List, Set, Optional, Dict, Tuple
from dataclasses import dataclass, field
from tree_sitter import Node, Parser
from tree_sitter_languages import get_language

@dataclass
class CodeElement:
    file_path: str
    name: str
    start_line: int
    end_line: int
    function_type: str
    code_snippet: Optional[str] = None
    calls_made: List[str] = field(default_factory=list)
    parent_class: Optional[str] = None
    api_route: Optional[str] = None
    http_method: Optional[str] = None

class CodeAnalyzer:
    def __init__(self):
        self.language_config = {
            'python': { 'extensions': ['.py'], 'get_lang': lambda: get_language('python'), 'def_query': "[(function_definition) @d (class_definition) @d]" },
            'java': { 'extensions': ['.java'], 'get_lang': lambda: get_language('java'), 'def_query': "[(method_declaration) @d (class_declaration) @d]" },
            'go': { 'extensions': ['.go'], 'get_lang': lambda: get_language('go'), 'def_query': "[(function_declaration) @d (method_declaration) @d]" },
            'tsx': { 'extensions': ['.tsx', '.jsx'], 'get_lang': lambda: get_language('tsx'), 'def_query': "[(function_declaration) @d (arrow_function) @d (class_declaration) @d (method_definition) @d]" },
            'javascript': { 'extensions': ['.js'], 'get_lang': lambda: get_language('javascript'), 'def_query': "[(function_declaration) @d (arrow_function) @d (method_definition) @d]" }
        }
        self.languages, self.parsers, self.definition_queries = {}, {}, {}
        for lang_name, config in self.language_config.items():
            try:
                lang_obj = config['get_lang']()
                self.languages[lang_name] = lang_obj
                parser = Parser()
                parser.set_language(lang_obj)
                self.parsers[lang_name] = parser
                self.definition_queries[lang_name] = lang_obj.query(config['def_query'])
            except Exception: pass
        
        if 'javascript' in self.languages:
            self.import_query_js = self.languages['javascript'].query("(import_statement (import_clause (identifier) @name) source: (string) @source)")
            self.app_use_query_js = self.languages['javascript'].query('(call_expression function: (member_expression property: (property_identifier) @prop) (#eq? @prop "use")) @use_call')
            self.api_route_query_js = self.languages['javascript'].query('(call_expression function: (member_expression object: (identifier) @router_obj property: (property_identifier) @method) arguments: (arguments (string) @path . (identifier) @handler) (#match? @method "^(get|post|put|delete|patch)$") (#eq? @router_obj "router"))')
            
    def _get_lang_from_extension(self, extension: str) -> Optional[str]:
        for lang_name, config in self.language_config.items():
            if extension in config['extensions']: return lang_name
        return None
    
    def _get_node_text(self, node: Node, code_bytes: bytes) -> str:
        return code_bytes[node.start_byte:node.end_byte].decode('utf-8', errors='ignore')

    def _find_router_mounts(self, tree: Node, code_bytes: bytes, current_file_path: str) -> list[tuple[str, str]]:
        mounts, imports = [], {}
        import_captures = self.import_query_js.captures(tree.root_node)
        captures_map = {}
        for node, name in import_captures:
            parent_id = node.parent.parent.id
            if parent_id not in captures_map: captures_map[parent_id] = {}
            captures_map[parent_id][name] = self._get_node_text(node, code_bytes)
        for _, capture_data in captures_map.items():
            if 'name' in capture_data and 'source' in capture_data:
                imports[capture_data['name']] = capture_data['source'].strip("'\"")
        
        use_captures = self.app_use_query_js.captures(tree.root_node)
        for node, _ in use_captures:
            function_node = node.child_by_field_name('function')
            if not function_node or not (self._get_node_text(function_node, code_bytes) == 'app.use'): continue
            args_node = node.child_by_field_name('arguments')
            if args_node and args_node.named_child_count == 2:
                arg1_node, arg2_node = args_node.named_children[0], args_node.named_children[1]
                if arg1_node.type == 'string' and arg2_node.type == 'identifier':
                    base_path = self._get_node_text(arg1_node, code_bytes).strip("'\"")
                    router_name = self._get_node_text(arg2_node, code_bytes)
                    if router_name in imports:
                        relative_path = imports[router_name]
                        current_dir = os.path.dirname(current_file_path)
                        resolved_path = os.path.normpath(os.path.join(current_dir, relative_path))
                        mounts.append((base_path, resolved_path.replace('\\', '/')))
        return mounts

    def _contains_jsx(self, node: Node) -> bool:
        if node and node.type in {"jsx_element", "jsx_self_closing_element"}: return True
        if node:
            for child in node.children:
                if self._contains_jsx(child): return True
        return False

    def _extract_calls(self, start_node: Node, code_bytes: bytes, lang: str) -> Set[str]:
        calls = set()
        if not start_node: return calls
        nodes_to_visit = deque([start_node])
        while nodes_to_visit:
            current_node = nodes_to_visit.popleft()
            if lang == 'tsx' and current_node.type in ['jsx_opening_element', 'jsx_self_closing_element']:
                name_node = current_node.child_by_field_name('name')
                if name_node: calls.add(self._get_node_text(name_node, code_bytes))
            elif current_node.type == 'call_expression':
                function_node = current_node.child_by_field_name('function')
                if function_node: calls.add(self._get_node_text(function_node, code_bytes))
            for child in current_node.children:
                if child.type not in ['function_definition', 'function_declaration', 'arrow_function', 'class_declaration', 'method_definition']:
                    nodes_to_visit.append(child)
        return calls

    def _get_definition_name(self, node: Node, code_bytes: bytes, file_path: str = None) -> str:
        name_node_types = ['function_definition','function_declaration','class_definition','class_declaration','method_declaration','method_definition']
        if node.type in name_node_types:
            name_node = node.child_by_field_name('name')
            if name_node: return self._get_node_text(name_node, code_bytes)
        elif node.type == 'arrow_function' and node.parent and node.parent.type == 'variable_declarator':
            name_node = node.parent.child_by_field_name('name')
            if name_node: return self._get_node_text(name_node, code_bytes)
        parent = node.parent
        if file_path and parent and parent.type == 'export_statement' and parent.child_by_field_name('value') == node:
            component_name = os.path.splitext(os.path.basename(file_path))[0]
            if component_name.lower() == 'index': return os.path.basename(os.path.dirname(file_path)).capitalize()
            return component_name.capitalize()
        return "anonymous"

    def _find_definitions(self, tree: Node, code_bytes: bytes, file_path: str, lang: str) -> List[CodeElement]:
        elements = []
        if lang not in self.definition_queries: return elements
        captures = self.definition_queries[lang].captures(tree.root_node)
        processed_names = set()
        for node, _ in captures:
            container_node = node
            current = node
            while current.parent and current.parent.type in ['variable_declarator', 'lexical_declaration', 'export_statement']:
                container_node = current.parent
                current = current.parent
            func_name = self._get_definition_name(node, code_bytes, file_path=file_path)
            if func_name in processed_names or func_name == "anonymous": continue
            processed_names.add(func_name)
            snippet = self._get_node_text(container_node, code_bytes)
            if len(snippet) > 2000: snippet = snippet[:2000] + "\n// ... (truncated)"
            body_node = node.child_by_field_name("body")
            is_component = self._contains_jsx(body_node) if lang == 'tsx' else False
            calls_made = sorted(list(self._extract_calls(body_node, code_bytes, lang)))
            elements.append(CodeElement(
                file_path=file_path, name=func_name, start_line=container_node.start_point[0] + 1, end_line=container_node.end_point[0] + 1,
                function_type="component" if is_component else "function", calls_made=calls_made, code_snippet=snippet
            ))
        return elements

    def _find_api_handlers(self, tree: Node, code_bytes: bytes, elements_map: dict, context: dict):
        base_path = context.get('base_path', '')
        if 'javascript' not in self.languages: return
        captures = self.api_route_query_js.captures(tree.root_node)
        captures_by_parent = defaultdict(dict)
        for node, name in captures:
            parent_id = node.parent.parent.parent.id
            captures_by_parent[parent_id][name] = self._get_node_text(node, code_bytes)
        for _, data in captures_by_parent.items():
            if 'method' in data and 'path' in data and 'handler' in data:
                http_method = data['method'].upper()
                route_text = data['path'].strip("'\"`")
                handler_name = data['handler']
                full_route = os.path.join(base_path, route_text).replace('\\', '/')
                if not full_route.startswith('/'): full_route = '/' + full_route
                if handler_name in elements_map:
                    element_to_update = elements_map[handler_name]
                    element_to_update.function_type = "api_handler"
                    element_to_update.api_route = full_route
                    element_to_update.http_method = http_method
    
    def analyze_code(self, code_content: str, file_path: str, context: dict) -> tuple[list[CodeElement], list[tuple[str, str]]]:
        print("--- RUNNING LATEST CODE: VERSION_2025_09_21_FINAL ---")
        extension = os.path.splitext(file_path)[1].lower()
        lang = self._get_lang_from_extension(extension)
        if not lang: return [], []
        parser = self.parsers[lang]
        code_bytes = code_content.encode('utf-8')
        tree = parser.parse(code_bytes)
        elements = self._find_definitions(tree, code_bytes, file_path, lang)
        elements_map_by_name = {el.name: el for el in elements}
        new_tasks = []
        if lang in ['javascript', 'tsx']:
            self._find_api_handlers(tree, code_bytes, elements_map_by_name, context)
            new_tasks = self._find_router_mounts(tree, code_bytes, file_path)
        return elements, new_tasks