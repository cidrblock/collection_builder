#!/usr/bin/env python3
"""Generate User Models, API dataclasses, and Transform mixins from OpenAPI specs.

Parses components/schemas from an OpenAPI spec and generates:
- User Model dataclasses (user-facing, writable fields only)
- API dataclasses (full schema including readOnly fields)
- Transform mixins (field mapping between User and API formats)

Usage:
    python -m collection_builder.tools.generators.generate_from_spec \
        --spec specs/gateway.json \
        --service gateway \
        --version v1 \
        --output-dir /path/to/collection/plugins/plugin_utils

Output structure:
    user_models/{service}/{resource}.py
    api/{service}/{version}/{resource}.py
"""

from __future__ import annotations

import argparse
import json
import re
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


# Schemas that are infrastructure, not resources
SKIP_SCHEMAS = {
    'api_root_view',
    'api_gateway_root_view',
    'session_view',
    'Status',
    'StatusService',
    'ClusterInfo',
    'RedisResponse',
    'UIAuthResponse',
}

# Common read-only base fields present on most DRF model serializers
COMMON_READONLY_FIELDS = {
    'id', 'url', 'related', 'summary_fields',
    'created', 'created_by', 'modified', 'modified_by',
}

# Python type mapping from JSON Schema types
TYPE_MAP = {
    'string': 'str',
    'integer': 'int',
    'number': 'float',
    'boolean': 'bool',
    'array': 'List',
    'object': 'Dict[str, Any]',
}


@dataclass
class FieldInfo:
    """Parsed field information from a JSON Schema property.

    Attributes:
        name: Python field name.
        json_name: Original JSON property name (same as name for snake_case APIs).
        python_type: Python type annotation string.
        required: Whether the field is required for creation.
        read_only: Whether the field is read-only (server-generated).
        nullable: Whether the field can be None.
        description: Field description from the spec.
        default: Default value if specified.
        enum_values: List of allowed enum values.
        max_length: Maximum string length.
    """

    name: str
    json_name: str
    python_type: str
    required: bool = False
    read_only: bool = False
    nullable: bool = False
    description: str = ""
    default: Any = None
    enum_values: Optional[List[str]] = None
    max_length: Optional[int] = None


@dataclass
class ResourceSchema:
    """Parsed resource schema ready for code generation.

    Attributes:
        name: Schema name (e.g., 'Organization').
        python_name: Python-friendly name (e.g., 'organization').
        fields: List of parsed fields.
        description: Schema description.
        has_patched: Whether a Patched* variant exists.
        has_update: Whether an *Update variant exists.
        crud_paths: Dict of HTTP method to API path.
        list_path: The collection endpoint path (e.g., '/organizations/').
    """

    name: str
    python_name: str
    fields: List[FieldInfo] = field(default_factory=list)
    description: str = ""
    has_patched: bool = False
    has_update: bool = False
    crud_paths: Dict[str, str] = field(default_factory=dict)
    list_path: Optional[str] = None


def load_spec(spec_path: str) -> Dict[str, Any]:
    """Load and return the OpenAPI spec.

    Args:
        spec_path: Path to the OpenAPI JSON file.

    Returns:
        Parsed spec dict.
    """
    with open(spec_path) as f:
        return json.load(f)


def _resolve_ref(spec: Dict[str, Any], schema: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve a $ref to its target schema.

    Args:
        spec: Full OpenAPI spec.
        schema: Schema dict that may contain a $ref.

    Returns:
        Resolved schema.
    """
    if '$ref' not in schema:
        return schema
    ref_path = schema['$ref'].lstrip('#/').split('/')
    target = spec
    for part in ref_path:
        target = target.get(part, {})
    return target


def _to_snake_case(name: str) -> str:
    """Convert CamelCase or PascalCase to snake_case.

    Args:
        name: CamelCase string.

    Returns:
        snake_case string.
    """
    s1 = re.sub(r'(.)([A-Z][a-z]+)', r'\1_\2', name)
    s2 = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', s1)
    return s2.lower()


def _sanitize_description(desc: str) -> str:
    """Sanitize a description for use inside a Python string literal.

    Collapses multiline text to a single line and escapes quotes.

    Args:
        desc: Raw description string.

    Returns:
        Single-line, quote-escaped string.
    """
    desc = desc.replace('\\', '\\\\').replace('"', '\\"')
    desc = ' '.join(desc.split())
    if len(desc) > 200:
        desc = desc[:197] + '...'
    return desc


def _python_type_from_schema(
    prop_schema: Dict[str, Any],
    spec: Dict[str, Any],
    nullable: bool = False,
) -> str:
    """Derive Python type annotation from a JSON Schema property.

    Args:
        prop_schema: Property schema dict.
        spec: Full OpenAPI spec for $ref resolution.
        nullable: Whether the field is nullable.

    Returns:
        Python type annotation string.
    """
    resolved = _resolve_ref(spec, prop_schema)
    schema_type = resolved.get('type', 'object')

    if 'enum' in resolved:
        py_type = 'str'
    elif schema_type == 'array':
        items = resolved.get('items', {})
        items_resolved = _resolve_ref(spec, items)
        item_type = TYPE_MAP.get(items_resolved.get('type', 'object'), 'Any')
        py_type = f'List[{item_type}]'
    else:
        py_type = TYPE_MAP.get(schema_type, 'Any')

    if nullable:
        py_type = f'Optional[{py_type}]'

    return py_type


def parse_schema_fields(
    schema: Dict[str, Any],
    spec: Dict[str, Any],
    required_fields: Set[str],
) -> List[FieldInfo]:
    """Parse properties from a JSON Schema into FieldInfo objects.

    Args:
        schema: Schema dict with 'properties'.
        spec: Full OpenAPI spec.
        required_fields: Set of required field names.

    Returns:
        List of FieldInfo objects.
    """
    fields_list = []
    properties = schema.get('properties', {})

    for prop_name, prop_schema in properties.items():
        resolved = _resolve_ref(spec, prop_schema)
        nullable = resolved.get('nullable', False)
        read_only = resolved.get('readOnly', False)

        field_info = FieldInfo(
            name=prop_name,
            json_name=prop_name,
            python_type=_python_type_from_schema(resolved, spec, nullable),
            required=prop_name in required_fields,
            read_only=read_only,
            nullable=nullable,
            description=resolved.get('description', ''),
            default=resolved.get('default'),
            enum_values=resolved.get('enum'),
            max_length=resolved.get('maxLength'),
        )
        fields_list.append(field_info)

    return fields_list


def discover_resources(spec: Dict[str, Any]) -> List[ResourceSchema]:
    """Discover CRUD resources from the spec's schemas and paths.

    Identifies base entity schemas (not Patched*, Paginated*, *Associate,
    *Disassociate, or *Update variants) that have CRUD paths.

    Args:
        spec: Full OpenAPI spec.

    Returns:
        List of ResourceSchema objects for code generation.
    """
    schemas = spec.get('components', {}).get('schemas', {})
    paths = spec.get('paths', {})

    patched_names = {
        name[len('Patched'):] for name in schemas
        if name.startswith('Patched')
    }
    update_names = {
        name[:-len('Update')] for name in schemas
        if name.endswith('Update') and not name.startswith('Patched')
    }
    skip_prefixes = ('Paginated', 'Patched')
    skip_suffixes = ('Associate', 'Disassociate', 'Update')

    resources = []

    for schema_name, schema_def in schemas.items():
        if schema_name in SKIP_SCHEMAS:
            continue
        if any(schema_name.startswith(p) for p in skip_prefixes):
            continue
        if any(schema_name.endswith(s) for s in skip_suffixes):
            continue
        if schema_def.get('type') != 'object':
            continue
        if 'properties' not in schema_def:
            continue

        props = schema_def.get('properties', {})
        if 'id' not in props:
            continue

        python_name = _to_snake_case(schema_name)
        required_fields = set(schema_def.get('required', []))

        resource = ResourceSchema(
            name=schema_name,
            python_name=python_name,
            fields=parse_schema_fields(schema_def, spec, required_fields),
            description=schema_def.get('description', ''),
            has_patched=schema_name in patched_names,
            has_update=schema_name in update_names,
        )

        _find_crud_paths(resource, paths, schema_name)

        if resource.crud_paths:
            resources.append(resource)

    return sorted(resources, key=lambda r: r.python_name)


def _find_crud_paths(
    resource: ResourceSchema,
    paths: Dict[str, Any],
    schema_name: str,
) -> None:
    """Find CRUD paths that reference this schema.

    Also identifies the list endpoint (collection URL without {id}).

    Args:
        resource: ResourceSchema to populate with paths.
        paths: OpenAPI paths dict.
        schema_name: Schema name to search for in $ref.
    """
    ref_pattern = f'#/components/schemas/{schema_name}'
    patched_ref = f'#/components/schemas/Patched{schema_name}'
    update_ref = f'#/components/schemas/{schema_name}Update'
    patched_update_ref = f'#/components/schemas/Patched{schema_name}Update'

    candidate_list_paths: List[str] = []

    for path, path_item in paths.items():
        for method in ('get', 'post', 'put', 'patch', 'delete'):
            operation = path_item.get(method)
            if not operation:
                continue

            op_str = json.dumps(operation)
            if (ref_pattern in op_str
                    or patched_ref in op_str
                    or update_ref in op_str
                    or patched_update_ref in op_str):
                if method not in resource.crud_paths:
                    resource.crud_paths[method] = path
                if method == 'post' and '{' not in path:
                    candidate_list_paths.insert(0, path)
                elif method == 'get' and '{' not in path:
                    candidate_list_paths.append(path)

    if candidate_list_paths:
        resource.list_path = candidate_list_paths[0]


def _generate_user_model(resource: ResourceSchema, service: str) -> str:
    """Generate User Model dataclass source code.

    User Models contain only writable fields (not readOnly) plus the
    identity field (id) for update/delete operations.

    Args:
        resource: Parsed resource schema.
        service: Service name (e.g., 'gateway').

    Returns:
        Python source code string.
    """
    writable_fields = [
        f for f in resource.fields
        if not f.read_only or f.name == 'id'
    ]

    imports = _build_imports(writable_fields)

    lines = [
        f'"""User Model for {resource.name} ({service} service)."""',
        '',
        'from __future__ import annotations',
        '',
        'from dataclasses import dataclass, field',
        'from typing import ClassVar',
        imports,
        '',
        '',
    ]

    canonical_key = None
    if any(f.name == 'name' for f in writable_fields):
        canonical_key = 'name'
    else:
        for f in writable_fields:
            if f.required and f.name != 'id' and f.name not in (
                'type', 'configuration',
            ):
                canonical_key = f.name
                break

    lines.append(f'@dataclass')
    lines.append(f'class User{resource.name}:')

    if resource.description:
        desc = resource.description.replace('"', '\\"')
        lines.append(f'    """{desc}"""')
    else:
        lines.append(f'    """User Model for {resource.name} resource."""')

    lines.append('')
    lines.append(f'    MODULE_NAME: ClassVar[str] = "{resource.python_name}"')
    lines.append(f'    SERVICE: ClassVar[str] = "{service}"')
    lines.append(f'    SCOPE_PARAM: ClassVar[str] = "organization_id"')
    if canonical_key:
        lines.append(f'    CANONICAL_KEY: ClassVar[str] = "{canonical_key}"')
    else:
        lines.append(f'    CANONICAL_KEY: ClassVar[Optional[str]] = None')
    lines.append(f'    SYSTEM_KEY: ClassVar[str] = "id"')
    lines.append(f'    SUPPORTS_DELETE: ClassVar[bool] = True')

    valid_states = "{'merged', 'replaced', 'overridden', 'deleted', 'gathered'}"
    lines.append(f'    VALID_STATES: ClassVar[frozenset] = frozenset({valid_states})')
    lines.append('')

    required_writable = [f for f in writable_fields if f.required and f.name != 'id']
    optional_writable = [f for f in writable_fields if not f.required or f.name == 'id']

    for f in required_writable:
        type_str = f.python_type
        desc_meta = ''
        if f.description:
            desc = _sanitize_description(f.description)
            desc_meta = f' = field(metadata={{"description": "{desc}"}})'
        lines.append(f'    {f.name}: {type_str}{desc_meta}')

    for f in optional_writable:
        type_str = f.python_type
        if 'Optional' not in type_str:
            type_str = f'Optional[{type_str}]'
        default_val = 'None'
        if f.default is not None:
            default_val = repr(f.default)

        if f.description:
            desc = _sanitize_description(f.description)
            lines.append(
                f'    {f.name}: {type_str} = field('
                f'default={default_val}, '
                f'metadata={{"description": "{desc}"}})'
            )
        else:
            lines.append(f'    {f.name}: {type_str} = {default_val}')

    lines.append('')
    return '\n'.join(lines)


def _extract_api_path(
    resource: ResourceSchema,
    service: str,
    version: str,
) -> Optional[str]:
    """Extract the relative API path from the resource's list endpoint.

    Strips the service version prefix (e.g. /api/gateway/v1) to produce
    a relative path like /organizations/.

    Args:
        resource: Parsed resource schema with list_path.
        service: Service name (e.g., 'gateway').
        version: API version (e.g., 'v1').

    Returns:
        Relative path string, or None if no list endpoint found.
    """
    if not resource.list_path:
        return None

    prefix = f'/api/{service}/{version}'
    if resource.list_path.startswith(prefix):
        return resource.list_path[len(prefix):]
    return resource.list_path


def _generate_api_class(
    resource: ResourceSchema,
    service: str,
    version: str,
) -> str:
    """Generate API dataclass and Transform mixin source code.

    API dataclasses contain all fields (including readOnly) and an
    API_PATH ClassVar that holds the endpoint path relative to the
    service version prefix.

    Transform mixins provide the field mapping between User and API formats.

    Args:
        resource: Parsed resource schema.
        service: Service name.
        version: API version string (e.g., 'v1').

    Returns:
        Python source code string.
    """
    version_normalized = version.lstrip('v').replace('.', '_')
    imports = _build_imports(resource.fields)
    api_path = _extract_api_path(resource, service, version)

    lines = [
        f'"""API dataclass and transform mixin for {resource.name} '
        f'({service}/{version})."""',
        '',
        'from dataclasses import dataclass, field',
        'from typing import ClassVar',
        imports,
        '',
        '',
    ]

    api_class_name = f'API{resource.name}_v{version_normalized}'
    lines.append('@dataclass')
    lines.append(f'class {api_class_name}:')
    lines.append(f'    """API (Device) dataclass for {resource.name}."""')
    lines.append('')
    if api_path:
        lines.append(f"    API_PATH: ClassVar[str] = '{api_path}'")
    else:
        lines.append(f"    API_PATH: ClassVar[None] = None")
    lines.append('')

    required_fields = [f for f in resource.fields if f.required]
    optional_fields = [f for f in resource.fields if not f.required]

    for f in required_fields:
        lines.append(f'    {f.name}: {f.python_type}')

    for f in optional_fields:
        type_str = f.python_type
        if 'Optional' not in type_str:
            type_str = f'Optional[{type_str}]'
        lines.append(f'    {f.name}: {type_str} = None')

    if resource.fields:
        constraints = {}
        for f in resource.fields:
            if f.enum_values:
                constraints[f.name] = {'enum': f.enum_values}
        if constraints:
            lines.append('')
            lines.append(f'    _FIELD_CONSTRAINTS = {repr(constraints)}')

    lines.append('')
    lines.append('')

    mixin_name = f'{resource.name}TransformMixin_v{version_normalized}'
    lines.append(f'class {mixin_name}:')
    lines.append(
        f'    """Transform mixin for {resource.name} ({version}).'
    )
    lines.append('')
    lines.append(
        '    Since AAP APIs use snake_case matching User Model fields,'
    )
    lines.append(
        '    the field mapping is 1:1 (identity transform).'
    )
    lines.append('    """')
    lines.append('')

    writable_fields = [f for f in resource.fields if not f.read_only]
    mapping_entries = []
    for f in writable_fields:
        mapping_entries.append(f"        '{f.name}': '{f.json_name}',")

    lines.append('    _field_mapping = {')
    for entry in mapping_entries:
        lines.append(entry)
    lines.append('    }')
    lines.append('')
    lines.append('    @classmethod')
    lines.append(f'    def _get_api_class(cls):')
    lines.append(f'        return {api_class_name}')
    lines.append('')
    lines.append('    @classmethod')
    lines.append(f'    def _get_ansible_class(cls):')
    lines.append(
        f'        from ...user_models.{service}.{resource.python_name} '
        f'import User{resource.name}'
    )
    lines.append(f'        return User{resource.name}')
    lines.append('')

    return '\n'.join(lines)


def _build_imports(fields_list: List[FieldInfo]) -> str:
    """Build typing imports needed by the fields.

    Args:
        fields_list: List of fields to check types for.

    Returns:
        Import statement string.
    """
    needs = set()
    for f in fields_list:
        if 'Optional' in f.python_type:
            needs.add('Optional')
        if 'List' in f.python_type:
            needs.add('List')
        if 'Dict' in f.python_type:
            needs.add('Dict')
        if 'Any' in f.python_type:
            needs.add('Any')

    if not needs:
        needs.add('Optional')

    sorted_needs = sorted(needs)
    return f'from typing import {", ".join(sorted_needs)}'


def generate_for_spec(
    spec_path: str,
    service: str,
    version: str,
    output_dir: str,
    dry_run: bool = False,
) -> List[str]:
    """Generate all code for a single service spec.

    Args:
        spec_path: Path to the OpenAPI spec file.
        service: Service name (e.g., 'gateway').
        version: API version (e.g., 'v1').
        output_dir: Base output directory (e.g., plugins/plugin_utils).
        dry_run: If True, print what would be generated without writing.

    Returns:
        List of generated file paths.
    """
    spec = load_spec(spec_path)
    resources = discover_resources(spec)

    out_base = Path(output_dir)
    user_models_dir = out_base / 'user_models' / service
    version_normalized = version.lstrip('v').replace('.', '_')
    api_dir = out_base / 'api' / service / f'v{version_normalized}'

    generated_files = []

    for directory in (user_models_dir, api_dir):
        directory.mkdir(parents=True, exist_ok=True)
        init_file = directory / '__init__.py'
        if not init_file.exists():
            init_file.write_text('')

    for resource in resources:
        user_model_code = _generate_user_model(resource, service)
        user_model_path = user_models_dir / f'{resource.python_name}.py'

        api_code = _generate_api_class(resource, service, version)
        api_path = api_dir / f'{resource.python_name}.py'

        if dry_run:
            print(f"  [dry-run] {user_model_path}")
            print(f"  [dry-run] {api_path}")
        else:
            user_model_path.write_text(user_model_code)
            api_path.write_text(api_code)
            print(f"  {user_model_path}")
            print(f"  {api_path}")

        generated_files.extend([str(user_model_path), str(api_path)])

    print(f"\nGenerated {len(resources)} resources for {service}/{version}")
    return generated_files


def main() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description='Generate User Models and API classes from OpenAPI specs',
    )
    parser.add_argument(
        '--spec', required=True,
        help='Path to OpenAPI spec file',
    )
    parser.add_argument(
        '--service', required=True,
        help='Service name (e.g., gateway, controller, eda)',
    )
    parser.add_argument(
        '--version', required=True,
        help='API version (e.g., v1, v2)',
    )
    parser.add_argument(
        '--output-dir', required=True,
        help='Base output directory (e.g., plugins/plugin_utils)',
    )
    parser.add_argument(
        '--dry-run', action='store_true',
        help='Show what would be generated without writing files',
    )
    args = parser.parse_args()

    generate_for_spec(
        spec_path=args.spec,
        service=args.service,
        version=args.version,
        output_dir=args.output_dir,
        dry_run=args.dry_run,
    )


if __name__ == '__main__':
    main()
