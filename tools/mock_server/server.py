"""Stateful Flask mock server for OpenAPI-driven API testing.

Auto-generates routes from one or more OpenAPI specs, validates requests
against each spec, maintains in-memory CRUD state, and generates
spec-compliant responses.

Supports multi-service mode where multiple specs are mounted under
different URL prefixes to simulate an API gateway (e.g., AAP Gateway).

Usage:
    # Single spec
    python -m collection_builder.tools.mock_server --spec spec.json --port 29443

    # Multi-service (gateway proxy simulation)
    python -m collection_builder.tools.mock_server \\
        --service gateway:specs/gateway.json:/api/gateway/v1 \\
        --service controller:specs/controller.json:/api/controller/v2 \\
        --port 29443
"""

import argparse
import copy
import json
import logging
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

from flask import Flask, Response, jsonify, request

from .spec_loader import SpecLoader
from .state_store import StateStore
from .response_generator import (
    generate_default_from_schema,
    merge_with_schema_defaults,
    unwrap_array_schema,
)

try:
    from openapi_core import OpenAPI
    from openapi_core.contrib.flask import FlaskOpenAPIRequest
    from openapi_core.contrib.flask.responses import FlaskOpenAPIResponse
    HAS_OPENAPI_CORE = True
except ImportError:
    HAS_OPENAPI_CORE = False

logger = logging.getLogger(__name__)


def create_app(
    spec_path: Optional[str] = None,
    services: Optional[List[Tuple[str, str, str]]] = None,
) -> Flask:
    """Create and configure the Flask mock server application.

    Args:
        spec_path: Path to a single OpenAPI spec file (simple mode).
        services: List of (name, spec_path, url_prefix) tuples for
            multi-service mode.

    Returns:
        Configured Flask application.
    """
    app = Flask(__name__)
    store = StateStore()
    app.config['STATE_STORE'] = store

    loaders: Dict[str, SpecLoader] = {}
    service_map: Dict[str, str] = {}

    if services:
        for name, svc_spec_path, prefix in services:
            loader = SpecLoader(svc_spec_path, prefix=prefix)
            loaders[name] = loader
            service_map[name] = prefix
            _register_spec_routes(app, loader, store)
            logger.info(
                f"Mounted service '{name}' at {prefix} "
                f"({len(loader.flask_routes)} routes)"
            )

        _register_service_discovery(app, service_map)

    elif spec_path:
        loader = SpecLoader(spec_path)
        loaders['default'] = loader
        _register_spec_routes(app, loader, store)
        logger.info(
            f"Mock server loaded {len(loader.flask_routes)} routes "
            f"from {spec_path}"
        )

    app.config['LOADERS'] = loaders

    _INTERNAL_PREFIXES = ('/health', '/_state/', '/api/')

    if HAS_OPENAPI_CORE and spec_path and not services:
        openapi = OpenAPI.from_file_path(spec_path)
        app.config['OPENAPI'] = openapi
        logger.info("openapi-core loaded — request/response validation enabled")

        @app.before_request
        def validate_request():
            """Validate incoming request against OpenAPI spec."""
            if any(request.path == p or request.path.startswith(p)
                   for p in _INTERNAL_PREFIXES):
                return None
            try:
                openapi_request = FlaskOpenAPIRequest(request)
                openapi.unmarshal_request(openapi_request)
            except Exception as exc:
                logger.warning("Request validation failed: %s", exc)
                return jsonify({
                    'errors': [str(exc)],
                    '_validation': 'request',
                }), 400

        @app.after_request
        def validate_response(response):
            """Validate outgoing response against OpenAPI spec."""
            if any(request.path == p or request.path.startswith(p)
                   for p in _INTERNAL_PREFIXES):
                return response
            if response.status_code >= 400:
                return response
            try:
                openapi_request = FlaskOpenAPIRequest(request)
                openapi_response = FlaskOpenAPIResponse(response)
                openapi.unmarshal_response(openapi_request, openapi_response)
            except Exception as exc:
                logger.warning("Response validation failed: %s %s — %s",
                               request.method, request.path, exc)
            return response

    @app.route('/health', methods=['GET'])
    def health():
        return jsonify({
            'status': 'ok',
            'services': list(loaders.keys()),
            'total_routes': sum(len(l.flask_routes) for l in loaders.values()),
            'spec_validation': HAS_OPENAPI_CORE,
        })

    @app.route('/_state/reset', methods=['POST'])
    def reset_state():
        """Reset all mock server state."""
        store.clear()
        return jsonify({'status': 'reset'})

    @app.route('/_state/dump', methods=['GET'])
    def dump_state():
        """Dump current state for debugging."""
        return jsonify(store.dump())

    return app


def _register_service_discovery(
    app: Flask,
    service_map: Dict[str, str],
) -> None:
    """Register service and version discovery endpoints for multi-service mode.

    Creates endpoints that simulate the AAP Gateway's service directory
    and per-service version discovery.

    Args:
        app: Flask application.
        service_map: Dict of service_name -> url_prefix.
    """
    @app.route('/api/', methods=['GET'])
    def api_root():
        apis = {}
        for name, prefix in service_map.items():
            base = '/'.join(prefix.rstrip('/').split('/')[:-1]) + '/'
            apis[name] = base
        return jsonify({
            'apis': apis,
            'current_version': 'v1',
        })

    for name, prefix in service_map.items():
        parts = prefix.rstrip('/').split('/')
        version = parts[-1] if parts[-1].startswith('v') else 'v1'
        service_base = '/'.join(parts[:-1]) + '/'

        def make_service_handler(svc_name: str, svc_version: str):
            def handler():
                return jsonify({
                    'service': svc_name,
                    'available_versions': {
                        svc_version: {'status': 'current'},
                    },
                })
            return handler

        app.add_url_rule(
            service_base,
            endpoint=f'service_discovery_{name}',
            view_func=make_service_handler(name, version),
            methods=['GET'],
        )


def _register_spec_routes(
    app: Flask,
    loader: SpecLoader,
    store: StateStore,
) -> None:
    """Register Flask routes for every path in the OpenAPI spec.

    Args:
        app: Flask application.
        loader: Loaded OpenAPI spec.
        store: State store instance.
    """
    for flask_pattern, methods, api_path in loader.flask_routes:
        resource_type = loader.infer_resource_type(api_path)
        primary_key = loader.infer_primary_key(api_path)
        path_params = loader.get_path_params(api_path)
        is_item_endpoint = api_path.rstrip('/').endswith('}')

        _register_route(
            app=app,
            flask_pattern=flask_pattern,
            methods=methods,
            api_path=api_path,
            resource_type=resource_type,
            primary_key=primary_key,
            path_params=path_params,
            is_item_endpoint=is_item_endpoint,
            loader=loader,
            store=store,
        )


def _register_route(
    app: Flask,
    flask_pattern: str,
    methods: list,
    api_path: str,
    resource_type: str,
    primary_key: Optional[str],
    path_params: list,
    is_item_endpoint: bool,
    loader: SpecLoader,
    store: StateStore,
) -> None:
    """Register a single route with its handler.

    Args:
        app: Flask application.
        flask_pattern: Flask URL pattern.
        methods: List of HTTP methods.
        api_path: Original OpenAPI path.
        resource_type: Inferred resource type.
        primary_key: Inferred primary key parameter.
        path_params: List of path parameter names.
        is_item_endpoint: Whether this is a single-item endpoint.
        loader: Spec loader.
        store: State store.
    """
    endpoint_name = (
        flask_pattern
        .replace('/', '_')
        .replace('<', '')
        .replace('>', '')
        .strip('_')
    )

    def route_handler(**kwargs):
        method = request.method.lower()

        scope_parts = [
            str(kwargs[p]) for p in path_params
            if p != primary_key and p in kwargs
        ]
        scoped_type = (
            resource_type + ':' + ':'.join(scope_parts)
            if scope_parts else resource_type
        )

        if method == 'get':
            return _handle_get(
                loader, store, api_path, scoped_type,
                primary_key, path_params, is_item_endpoint, kwargs,
            )
        elif method == 'post':
            return _handle_post(
                loader, store, api_path, scoped_type,
                primary_key, path_params, kwargs,
            )
        elif method in ('put', 'patch'):
            return _handle_put(
                loader, store, api_path, scoped_type,
                primary_key, path_params, is_item_endpoint, kwargs,
                method=method,
            )
        elif method == 'delete':
            return _handle_delete(
                loader, store, api_path, scoped_type,
                primary_key, path_params, kwargs,
            )

        return jsonify({'errors': [f'Method {method} not supported']}), 405

    app.add_url_rule(
        flask_pattern,
        endpoint=endpoint_name,
        view_func=route_handler,
        methods=methods,
    )


def _enrich_with_path_params(
    data: Dict[str, Any],
    kwargs: dict,
    path_params: list,
    resp_schema: Optional[Dict[str, Any]],
    primary_key: Optional[str] = None,
) -> None:
    """Store path param values under their path name and any matching
    response schema property name.

    Args:
        data: Resource data dict to enrich.
        kwargs: Path parameter values from Flask.
        path_params: List of path parameter names.
        resp_schema: Response schema for property matching.
        primary_key: Primary key parameter name.
    """
    if not resp_schema or resp_schema.get('type') != 'object':
        for param in path_params:
            if param in kwargs:
                data.setdefault(param, kwargs[param])
        return

    schema_props = resp_schema.get('properties', {})

    for param in path_params:
        val = kwargs.get(param)
        if val is None:
            continue
        data.setdefault(param, val)

    if primary_key and primary_key in kwargs and primary_key not in schema_props:
        pk_val = kwargs[primary_key]
        body_keys = set(data.keys())
        for prop_name in schema_props:
            if prop_name in body_keys:
                continue
            data.setdefault(prop_name, pk_val)
            break


def _handle_get(
    loader: SpecLoader,
    store: StateStore,
    api_path: str,
    resource_type: str,
    primary_key: Optional[str],
    path_params: list,
    is_item_endpoint: bool,
    kwargs: dict,
) -> Tuple[Response, int]:
    """Handle GET requests — list or retrieve resources."""
    status = loader.get_success_status(api_path, 'get')
    resp_schema = loader.get_response_schema(api_path, 'get', str(status))

    is_collection_list = (
        not is_item_endpoint
        and primary_key is not None
        and primary_key not in kwargs
    )

    is_drf_paginated = (
        resp_schema
        and resp_schema.get('type') == 'object'
        and 'results' in resp_schema.get('properties', {})
        and 'count' in resp_schema.get('properties', {})
    )

    if is_item_endpoint and primary_key and primary_key in kwargs:
        key_value = kwargs[primary_key]
        item = store.get(resource_type, key_value)

        if item is None:
            return jsonify({'errors': ['Resource not found']}), 404

        if resp_schema and resp_schema.get('type') == 'object':
            item = merge_with_schema_defaults(item, resp_schema)

        return jsonify(item), status

    elif is_drf_paginated or is_collection_list:
        filters = {}
        for param in path_params:
            if param in kwargs and param != primary_key:
                filters[param] = kwargs[param]

        items = store.list(resource_type, filters if filters else None)

        if is_drf_paginated:
            results_schema = resp_schema['properties']['results']
            item_schema = results_schema.get('items')
            if item_schema:
                items = [
                    merge_with_schema_defaults(item, item_schema)
                    for item in items
                ]
            return jsonify({
                'count': len(items),
                'next': None,
                'previous': None,
                'results': items,
            }), status

        if resp_schema:
            item_schema = unwrap_array_schema(resp_schema)
            if item_schema:
                items = [
                    merge_with_schema_defaults(item, item_schema)
                    for item in items
                ]

        return jsonify(items), status

    elif (not is_item_endpoint
          and resp_schema
          and resp_schema.get('type') == 'object'):
        singleton_key = '_'.join(
            str(kwargs.get(p, '')) for p in path_params
        ) or '_singleton'
        item = store.get(resource_type, singleton_key)

        if item is None:
            item = generate_default_from_schema(resp_schema)
        else:
            item = merge_with_schema_defaults(item, resp_schema)

        return jsonify(item), status

    else:
        filters = {}
        for param in path_params:
            if param in kwargs and param != primary_key:
                filters[param] = kwargs[param]

        items = store.list(resource_type, filters if filters else None)

        if resp_schema:
            item_schema = unwrap_array_schema(resp_schema)
            if item_schema:
                items = [
                    merge_with_schema_defaults(item, item_schema)
                    for item in items
                ]

        return jsonify(items), status


def _handle_post(
    loader: SpecLoader,
    store: StateStore,
    api_path: str,
    resource_type: str,
    primary_key: Optional[str],
    path_params: list,
    kwargs: dict,
) -> Tuple[Response, int]:
    """Handle POST requests — create resources."""
    status = loader.get_success_status(api_path, 'post')
    resp_schema = loader.get_response_schema(api_path, 'post', str(status))

    data = request.get_json(silent=True) or {}

    _enrich_with_path_params(data, kwargs, path_params, resp_schema, primary_key)

    if primary_key and primary_key not in data and 'id' in data:
        data[primary_key] = data['id']

    created = store.create(resource_type, primary_key, data)

    if resp_schema and 'id' in created:
        schema_props = resp_schema.get('properties', {})
        if primary_key and primary_key not in schema_props:
            generated_key = created['id']
            for prop_name in schema_props:
                if (prop_name != primary_key
                        and prop_name.lower().endswith(primary_key.lower())):
                    created[prop_name] = generated_key
                    store.update(
                        resource_type, generated_key,
                        {prop_name: generated_key},
                    )
                    break

    if resp_schema:
        item_schema = unwrap_array_schema(resp_schema) or resp_schema
        if item_schema.get('type') == 'object':
            created = merge_with_schema_defaults(created, item_schema)

    return jsonify(created), status


def _handle_put(
    loader: SpecLoader,
    store: StateStore,
    api_path: str,
    resource_type: str,
    primary_key: Optional[str],
    path_params: list,
    is_item_endpoint: bool,
    kwargs: dict,
    method: str = 'put',
) -> Tuple[Response, int]:
    """Handle PUT/PATCH requests — update resources."""
    status = loader.get_success_status(api_path, method)
    if not status:
        status = loader.get_success_status(api_path, 'put')
    resp_schema = (
        loader.get_response_schema(api_path, method, str(status))
        or loader.get_response_schema(api_path, 'put', str(status))
    )

    data = request.get_json(silent=True) or {}

    key_value = None
    if is_item_endpoint and primary_key and primary_key in kwargs:
        key_value = kwargs[primary_key]
    elif 'id' in data:
        key_value = str(data['id'])

    if key_value:
        updated = store.update(resource_type, key_value, data)

        if updated is None:
            _enrich_with_path_params(
                data, kwargs, path_params, resp_schema, primary_key,
            )
            if 'id' not in data and key_value is not None:
                data['id'] = key_value
            updated = store.create(resource_type, primary_key, data)

        if updated and 'id' not in updated and key_value is not None:
            updated['id'] = key_value

        if resp_schema:
            item_schema = unwrap_array_schema(resp_schema) or resp_schema
            if item_schema.get('type') == 'object':
                updated = merge_with_schema_defaults(updated, item_schema)

        return jsonify(updated), status
    else:
        singleton_key = '_'.join(
            str(kwargs.get(p, '')) for p in path_params
        ) or '_singleton'
        for param in path_params:
            if param in kwargs:
                data[param] = kwargs[param]
        updated = store.update(resource_type, singleton_key, data)
        if updated is None:
            store._store.setdefault(resource_type, {})[singleton_key] = (
                copy.deepcopy(data)
            )
            updated = copy.deepcopy(data)

        if resp_schema:
            item_schema = unwrap_array_schema(resp_schema) or resp_schema
            if item_schema.get('type') == 'object':
                updated = merge_with_schema_defaults(updated, item_schema)

        return jsonify(updated), status


def _handle_delete(
    loader: SpecLoader,
    store: StateStore,
    api_path: str,
    resource_type: str,
    primary_key: Optional[str],
    path_params: list,
    kwargs: dict,
) -> Tuple[Response, int]:
    """Handle DELETE requests — remove resources."""
    key_value = None
    if primary_key and primary_key in kwargs:
        key_value = kwargs[primary_key]

    if key_value:
        deleted = store.delete(resource_type, key_value)
        if not deleted:
            return jsonify({'errors': ['Resource not found']}), 404
    else:
        singleton_key = '_'.join(
            str(kwargs.get(p, '')) for p in path_params
        ) or '_singleton'
        store.delete(resource_type, singleton_key)

    return Response(status=204)


def main() -> None:
    """CLI entry point for running the mock server."""
    parser = argparse.ArgumentParser(
        description='OpenAPI mock server for Ansible collection testing'
    )

    parser.add_argument(
        '--spec',
        help='Path to a single OpenAPI spec file (simple mode)',
    )
    parser.add_argument(
        '--service', action='append', metavar='NAME:SPEC:PREFIX',
        help=(
            'Add a service in multi-service mode. Format: '
            'name:spec_path:url_prefix (e.g., '
            'gateway:specs/gateway.json:/api/gateway/v1)'
        ),
    )
    parser.add_argument(
        '--host', default='127.0.0.1',
        help='Host to bind to (default: 127.0.0.1)',
    )
    parser.add_argument(
        '--port', type=int, default=29443,
        help='Port to listen on (default: 29443)',
    )
    parser.add_argument(
        '--daemon', action='store_true',
        help='Run as daemon (fork to background, print PID)',
    )
    parser.add_argument(
        '--debug', action='store_true',
        help='Enable Flask debug mode',
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format='%(asctime)s %(levelname)s %(name)s: %(message)s',
    )

    services = None
    if args.service:
        services = []
        for svc in args.service:
            parts = svc.split(':')
            if len(parts) != 3:
                parser.error(
                    f"--service must be NAME:SPEC:PREFIX, got: {svc}"
                )
            services.append(tuple(parts))

    if not args.spec and not services:
        parser.error("Provide --spec or at least one --service")

    if args.daemon:
        pid = os.fork()
        if pid > 0:
            print(pid)
            sys.exit(0)
        os.setsid()
        log_path = os.environ.get('MOCK_SERVER_LOG', os.devnull)
        devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(devnull, 0)
        os.close(devnull)
        log_fd = os.open(
            log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644,
        )
        os.dup2(log_fd, 1)
        os.dup2(log_fd, 2)
        if log_fd > 2:
            os.close(log_fd)

    app = create_app(spec_path=args.spec, services=services)
    app.run(host=args.host, port=args.port, debug=args.debug)


if __name__ == '__main__':
    main()
