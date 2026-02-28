"""OpenAPI spec loading, path parsing, and schema extraction.

Loads an OpenAPI spec and provides:
- Path-to-Flask route conversion
- Schema lookup by path + method + direction (request/response)
- Primary key inference from path parameters
- Response status code lookup
"""

import json
import re
from typing import Any, Dict, List, Optional, Tuple

PathItem = Dict[str, Any]
Schema = Dict[str, Any]


class SpecLoader:
    """Loads and indexes an OpenAPI spec for the mock server.

    Attributes:
        spec: The parsed OpenAPI spec dict.
        paths: Dict of API paths to path item objects.
        flask_routes: List of (flask_pattern, methods, api_path) tuples.
    """

    def __init__(self, spec_path: str, prefix: str = "") -> None:
        """Load and index an OpenAPI spec file.

        Args:
            spec_path: Path to the OpenAPI JSON spec file.
            prefix: Optional URL prefix to prepend to all routes
                (e.g., '/api/gateway/v1').
        """
        with open(spec_path) as f:
            self.spec = json.load(f)

        self.prefix = prefix.rstrip('/')
        self.paths: Dict[str, PathItem] = self.spec.get('paths', {})
        self._schemas: Dict[str, Schema] = (
            self.spec.get('components', {}).get('schemas', {})
        )
        self.flask_routes = self._build_flask_routes()

    def _resolve_ref(self, schema: Optional[Schema]) -> Optional[Schema]:
        """Resolve a $ref to its target schema.

        Args:
            schema: Schema dict that may contain a $ref.

        Returns:
            Resolved schema dict, or the input if no $ref.
        """
        if not schema or '$ref' not in schema:
            return schema
        ref_path = schema['$ref']
        parts = ref_path.lstrip('#/').split('/')
        target = self.spec
        for part in parts:
            target = target.get(part, {})
        return target if target else schema

    def _build_flask_routes(self) -> List[Tuple[str, List[str], str]]:
        """Convert OpenAPI paths to Flask route patterns.

        OpenAPI uses {paramName}, Flask uses <paramName>.

        Returns:
            List of (flask_pattern, [http_methods], original_api_path) tuples.
        """
        routes = []
        for api_path, path_item in self.paths.items():
            if self.prefix and api_path.startswith(self.prefix):
                full_path = api_path
            elif self.prefix:
                full_path = self.prefix + api_path
            else:
                full_path = api_path
            flask_pattern = re.sub(r'\{(\w+)\}', r'<\1>', full_path)

            methods = [
                m.upper()
                for m in ('get', 'post', 'put', 'patch', 'delete')
                if m in path_item
            ]

            if methods:
                routes.append((flask_pattern, methods, api_path))

        return routes

    def get_request_schema(
        self, api_path: str, method: str,
    ) -> Optional[Schema]:
        """Get the request body schema for a path + method.

        Args:
            api_path: Original OpenAPI path (with {params}).
            method: HTTP method (lowercase).

        Returns:
            JSON schema dict, or None if no request body.
        """
        path_item = self.paths.get(api_path, {})
        operation = path_item.get(method, {})

        schema = (
            operation
            .get('requestBody', {})
            .get('content', {})
            .get('application/json', {})
            .get('schema')
        )
        return self._resolve_ref(schema)

    def get_response_schema(
        self, api_path: str, method: str, status_code: str = '200',
    ) -> Optional[Schema]:
        """Get the response schema for a path + method + status.

        Args:
            api_path: Original OpenAPI path.
            method: HTTP method (lowercase).
            status_code: HTTP status code string.

        Returns:
            JSON schema dict, or None if no response schema.
        """
        path_item = self.paths.get(api_path, {})
        operation = path_item.get(method, {})

        schema = (
            operation
            .get('responses', {})
            .get(status_code, {})
            .get('content', {})
            .get('application/json', {})
            .get('schema')
        )
        return self._resolve_ref(schema)

    def get_success_status(self, api_path: str, method: str) -> int:
        """Get the success status code for a path + method.

        Args:
            api_path: Original OpenAPI path.
            method: HTTP method (lowercase).

        Returns:
            HTTP status code integer (e.g., 200, 201, 204).
        """
        path_item = self.paths.get(api_path, {})
        operation = path_item.get(method, {})
        responses = operation.get('responses', {})

        for code in ('200', '201', '202', '204'):
            if code in responses:
                return int(code)

        return 200

    def get_path_params(self, api_path: str) -> List[str]:
        """Extract path parameter names from an API path.

        Args:
            api_path: OpenAPI path (e.g., '/organizations/{id}/').

        Returns:
            List of parameter names (e.g., ['id']).
        """
        return re.findall(r'\{(\w+)\}', api_path)

    def infer_primary_key(self, api_path: str) -> Optional[str]:
        """Infer the primary key for a resource from path parameters.

        For item endpoints (path ends with {param}), the primary key is
        the last parameter. For collection endpoints, look for a sibling
        item path in the spec and use its trailing parameter.

        Args:
            api_path: OpenAPI path.

        Returns:
            Primary key parameter name, or None if no path params.
        """
        params = self.get_path_params(api_path)
        if not params:
            return None

        if api_path.rstrip('/').endswith('}'):
            return params[-1]

        for candidate in self.paths:
            stripped = re.sub(r'/\{[^}]+\}/?$', '', candidate)
            if stripped.rstrip('/') == api_path.rstrip('/') and candidate != api_path:
                sibling_params = self.get_path_params(candidate)
                if sibling_params:
                    return sibling_params[-1]

        return params[-1]

    def infer_resource_type(self, api_path: str) -> str:
        """Infer resource type name from an API path.

        Takes the path segments after the last path parameter and returns
        a normalized key.

        Args:
            api_path: OpenAPI path.

        Returns:
            Resource type string.
        """
        path = re.sub(r'/\{[^}]+\}/?$', '', api_path)
        segments = path.split('/')
        after_param: List[str] = []
        found_param = False
        for seg in segments:
            if '{' in seg:
                found_param = True
                after_param = []
                continue
            if found_param and seg:
                after_param.append(seg)

        if after_param:
            return '_'.join(after_param)

        return path.strip('/').replace('/', '_')
