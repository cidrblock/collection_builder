#!/usr/bin/env python3
"""Generate Molecule scenario directories from User Model and API class metadata.

Produces one scenario per resource (not per state). All states are exercised
sequentially inside converge.yml::

    converge:  merged → replaced → overridden → gathered (with inline assertions)
    cleanup:   deleted (teardown — idempotence phase re-runs converge, not cleanup)

This means Molecule's built-in idempotence check validates that re-applying
merged/replaced/overridden on top of correct state is a no-op.

Output per module::

    extensions/molecule/{module}/
        molecule.yml    — inherits from ../config.yml
        vars.yml        — all test data
        converge.yml    — exercises merged, replaced, overridden, gathered
        cleanup.yml     — deletes all test resources

Usage::

    python -m collection_builder.tools.generators.generate_molecule_scenarios \\
        --user-models-dir plugins/plugin_utils/user_models/gateway \\
        --api-dir plugins/plugin_utils/api/gateway/v1 \\
        --output-dir extensions/molecule \\
        --collection-fqcn redhat.aap \\
        --hosts mock-aap
"""

from __future__ import annotations

import argparse
import ast
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import yaml


SKIP_MODULES: Set[str] = set()


@dataclass
class FieldMeta:
    """Parsed field from a User Model dataclass."""

    name: str
    python_type: str
    required: bool
    description: str = ''


@dataclass
class ModuleMeta:
    """Parsed metadata from a User Model + API class pair."""

    module_name: str
    class_name: str
    canonical_key: Optional[str]
    system_key: str
    valid_states: frozenset
    supports_delete: bool
    fields: List[FieldMeta]
    api_path: Optional[str]


def _parse_class_var(node: ast.Assign) -> tuple:
    """Extract ClassVar name and value from an AST assignment."""
    if not node.targets or not isinstance(node.targets[0], ast.Name):
        return None, None
    name = node.targets[0].id
    if isinstance(node.value, ast.Constant):
        return name, node.value.value
    if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name):
        if node.value.func.id == 'frozenset' and node.value.args:
            arg = node.value.args[0]
            if isinstance(arg, ast.Set):
                return name, frozenset(
                    e.value for e in arg.elts if isinstance(e, ast.Constant)
                )
    return name, None


def _parse_ann_field(node: ast.AnnAssign) -> tuple:
    """Extract ClassVar or instance field from an annotated assignment."""
    if not isinstance(node.target, ast.Name):
        return None, None, None

    name = node.target.id
    ann = ast.dump(node.annotation)

    if 'ClassVar' in ann:
        val = None
        if node.value:
            if isinstance(node.value, ast.Constant):
                val = node.value.value
            elif isinstance(node.value, ast.Call):
                if hasattr(node.value.func, 'id') and node.value.func.id == 'frozenset':
                    if node.value.args and isinstance(node.value.args[0], ast.Set):
                        val = frozenset(
                            e.value for e in node.value.args[0].elts
                            if isinstance(e, ast.Constant)
                        )
        return 'classvar', name, val

    type_str = ast.unparse(node.annotation) if hasattr(ast, 'unparse') else ''

    if node.value is None:
        required = True
    elif isinstance(node.value, ast.Call) and _is_field_call(node.value):
        required = not _field_has_default(node.value)
    elif isinstance(node.value, ast.Constant) and node.value.value is None:
        required = False
    else:
        required = False

    return 'field', name, (type_str, required)


def _is_field_call(node: ast.Call) -> bool:
    """Check if an AST Call node is a call to ``field(...)``."""
    return isinstance(node.func, ast.Name) and node.func.id == 'field'


def _field_has_default(call: ast.Call) -> bool:
    """Check if a ``field(...)`` call has a ``default=`` keyword."""
    return any(kw.arg == 'default' for kw in call.keywords)


def parse_user_model(filepath: Path) -> Optional[ModuleMeta]:
    """Parse a User Model Python file via AST to extract metadata."""
    source = filepath.read_text()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        if not node.name.startswith('User'):
            continue

        class_name = node.name
        classvars: Dict[str, Any] = {}
        fields: List[FieldMeta] = []

        for item in node.body:
            if isinstance(item, ast.Assign):
                cv_name, cv_val = _parse_class_var(item)
                if cv_name:
                    classvars[cv_name] = cv_val
            elif isinstance(item, ast.AnnAssign):
                kind, name, val = _parse_ann_field(item)
                if kind == 'classvar':
                    classvars[name] = val
                elif kind == 'field' and name != 'id':
                    type_str, required = val
                    fields.append(FieldMeta(
                        name=name,
                        python_type=type_str,
                        required=required,
                    ))

        module_name = classvars.get('MODULE_NAME')
        if not module_name:
            continue

        return ModuleMeta(
            module_name=module_name,
            class_name=class_name,
            canonical_key=classvars.get('CANONICAL_KEY'),
            system_key=classvars.get('SYSTEM_KEY', 'id'),
            valid_states=classvars.get('VALID_STATES', frozenset()),
            supports_delete=classvars.get('SUPPORTS_DELETE', True),
            fields=fields,
            api_path=None,
        )

    return None


def parse_api_path(filepath: Path) -> Optional[str]:
    """Parse API_PATH from an API class Python file."""
    source = filepath.read_text()
    match = re.search(r"API_PATH:\s*ClassVar\[str\]\s*=\s*'([^']+)'", source)
    if match:
        return match.group(1)
    return None


# ------------------------------------------------------------------ #
#  Test data generation                                                #
# ------------------------------------------------------------------ #

def _test_value(f: FieldMeta, resource_name: str, suffix: str = '') -> Any:
    """Generate a test value for a field based on its type."""
    t = f.python_type.replace(' ', '')

    if f.name == 'name':
        return f'Test{resource_name}{suffix}'
    if f.name == 'description':
        return f'Test description{" " + suffix if suffix else ""}'

    if 'Dict' in t:
        return {}
    if 'List' in t:
        return [f'test-{f.name}'] if 'str' in t else []
    if 'bool' in t:
        return True
    if 'int' in t:
        return 1
    if 'str' in t:
        if f.name in ('client_type',):
            return 'confidential'
        if f.name in ('authorization_grant_type',):
            return 'password'
        if f.name in ('type',):
            return 'local'
        if 'url' in f.name or 'uri' in f.name:
            return f'https://example.com/{f.name}'
        if 'path' in f.name:
            return f'/test/{f.name}/'
        if 'email' in f.name:
            return f'test-{resource_name.lower()}@example.com'
        return f'test-{f.name}{suffix}'

    return f'test-{f.name}'


def _build_config(meta: ModuleMeta, suffix: str = '') -> dict:
    """Build a single resource config dict with all required fields."""
    config: dict = {}
    for f in meta.fields:
        if f.required:
            config[f.name] = _test_value(f, meta.class_name[4:], suffix)
    if not suffix:
        for f in meta.fields:
            if not f.required and f.name in ('description',):
                config[f.name] = _test_value(f, meta.class_name[4:], suffix)
    return config


def _build_alt_config(meta: ModuleMeta) -> dict:
    """Build an alternate config (different canonical key) for override seeding."""
    config: dict = {}
    resource_name = meta.class_name[4:]
    for f in meta.fields:
        if f.required:
            if f.name == meta.canonical_key:
                config[f.name] = f'Alt{resource_name}'
            else:
                config[f.name] = _test_value(f, resource_name, 'Alt')
    config['description'] = 'Alternate resource'
    return config


def _build_replaced_config(meta: ModuleMeta) -> dict:
    """Build a replaced config (same identity, at least one changed value).

    Changes the first mutable field it can find — description if available,
    otherwise another optional or required non-key field.
    """
    config = _build_config(meta)
    field_names = {f.name for f in meta.fields}

    if 'description' in field_names:
        config['description'] = 'Replaced description'
        return config

    for f in meta.fields:
        if f.name == meta.canonical_key or f.name == 'id':
            continue
        t = f.python_type.replace(' ', '')
        if 'Dict' in t or 'List' in t:
            continue
        if 'bool' in t:
            config[f.name] = not config.get(f.name, True)
            return config
        if 'int' in t:
            config[f.name] = config.get(f.name, 1) + 100
            return config
        if 'str' in t:
            config[f.name] = config.get(f.name, 'test') + '-replaced'
            return config

    return config


# ------------------------------------------------------------------ #
#  YAML helpers                                                        #
# ------------------------------------------------------------------ #

def yaml_dump(data: Any) -> str:
    """Dump data to YAML with consistent formatting."""
    return yaml.dump(data, default_flow_style=False, sort_keys=False, width=120)


# ------------------------------------------------------------------ #
#  Scenario file writers                                               #
# ------------------------------------------------------------------ #

def _mod_call(fqcn: str, meta: ModuleMeta, state: str, config_expr: str) -> dict:
    """Build a module call task dict."""
    return {
        f'{fqcn}.{meta.module_name}': {
            'state': state,
            'config': config_expr,
        },
    }


def write_scenario(
    scenario_dir: Path,
    meta: ModuleMeta,
    fqcn: str,
    hosts: str,
) -> None:
    """Generate a single scenario directory for a resource.

    converge.yml exercises merged → replaced → overridden → gathered
    with inline assertions.  cleanup.yml deletes all test resources.
    Molecule's idempotence phase re-runs converge, validating that
    re-applying data operations is a no-op.
    """
    resource_name = meta.class_name[4:]
    mod = f'{fqcn}.{meta.module_name}'
    states = meta.valid_states

    merged_cfg = _build_config(meta)
    replaced_cfg = _build_replaced_config(meta)
    alt_cfg = _build_alt_config(meta)
    override_cfg = _build_config(meta, suffix='Final')

    # -- vars.yml --------------------------------------------------------
    vars_data: dict = {
        'merged_config': [merged_cfg],
    }
    if 'replaced' in states:
        vars_data['replaced_config'] = [replaced_cfg]
    if 'overridden' in states:
        vars_data['override_seed'] = [merged_cfg, alt_cfg]
        vars_data['overridden_config'] = [override_cfg]

    (scenario_dir / 'vars.yml').write_text('---\n' + yaml_dump(vars_data))

    # -- converge.yml ----------------------------------------------------
    tasks: list = []

    # --- merged ---------------------------------------------------------
    if 'merged' in states:
        tasks.append({
            'name': f'Merged: create {meta.module_name}',
            mod: {'state': 'merged', 'config': '{{ merged_config }}'},
            'register': 'merged_result',
        })
        tasks.append({
            'name': 'Merged: assert changed',
            'ansible.builtin.assert': {
                'that': [
                    'merged_result.changed',
                    'merged_result.after | length > 0',
                ],
            },
            'tags': ['molecule-idempotence-notest'],
        })

    # --- replaced -------------------------------------------------------
    if 'replaced' in states:
        tasks.append({
            'name': f'Replaced: update {meta.module_name}',
            mod: {'state': 'replaced', 'config': '{{ replaced_config }}'},
            'register': 'replaced_result',
        })
        tasks.append({
            'name': 'Replaced: assert changed',
            'ansible.builtin.assert': {
                'that': ['replaced_result.changed'],
            },
            'tags': ['molecule-idempotence-notest'],
        })

    # --- overridden -----------------------------------------------------
    if 'overridden' in states:
        tasks.append({
            'name': f'Override: seed extra {meta.module_name}',
            mod: {'state': 'merged', 'config': '{{ override_seed }}'},
            'tags': ['molecule-idempotence-notest'],
        })
        tasks.append({
            'name': f'Override: enforce desired set',
            mod: {'state': 'overridden', 'config': '{{ overridden_config }}'},
            'register': 'override_result',
        })
        tasks.append({
            'name': 'Override: assert changed',
            'ansible.builtin.assert': {
                'that': ['override_result.changed'],
            },
            'tags': ['molecule-idempotence-notest'],
        })

    # --- gathered -------------------------------------------------------
    if 'gathered' in states:
        tasks.append({
            'name': f'Gathered: read all {meta.module_name}',
            mod: {'state': 'gathered', 'config': []},
            'register': 'gathered_result',
        })
        tasks.append({
            'name': 'Gathered: assert data returned',
            'ansible.builtin.assert': {
                'that': [
                    'not gathered_result.changed',
                    'gathered_result.gathered | length > 0',
                ],
            },
        })

    play = {
        'name': f'Converge — {meta.module_name}',
        'hosts': hosts,
        'gather_facts': False,
        'vars_files': ['vars.yml'],
        'tasks': tasks,
    }
    (scenario_dir / 'converge.yml').write_text('---\n' + yaml_dump([play]))

    # -- cleanup.yml -----------------------------------------------------
    if 'deleted' in states and meta.supports_delete:
        cleanup_tasks = [
            {
                'name': f'Gather remaining {meta.module_name}',
                mod: {'state': 'gathered', 'config': []},
                'register': 'remaining',
            },
            {
                'name': f'Delete all test {meta.module_name}',
                mod: {
                    'state': 'deleted',
                    'config': '{{ remaining.gathered | default([]) }}',
                },
                'register': 'delete_result',
                'when': 'remaining.gathered | default([]) | length > 0',
            },
            {
                'name': 'Assert cleanup deleted resources',
                'ansible.builtin.assert': {
                    'that': ['delete_result.changed'],
                },
                'when': 'remaining.gathered | default([]) | length > 0',
                'tags': ['molecule-idempotence-notest'],
            },
        ]
    else:
        cleanup_tasks = [
            {
                'name': f'No delete support for {meta.module_name}',
                'ansible.builtin.debug': {'msg': 'Skipping cleanup'},
            },
        ]

    cleanup_play = {
        'name': f'Cleanup — {meta.module_name}',
        'hosts': hosts,
        'gather_facts': False,
        'tasks': cleanup_tasks,
    }
    (scenario_dir / 'cleanup.yml').write_text('---\n' + yaml_dump([cleanup_play]))

    # -- molecule.yml ----------------------------------------------------
    data = {
        'scenario': {
            'test_sequence': ['converge', 'idempotence', 'cleanup'],
        },
    }
    content = '---\n# Inherits shared config from ../config.yml\n' + yaml_dump(data)
    (scenario_dir / 'molecule.yml').write_text(content)


# ------------------------------------------------------------------ #
#  Orchestration                                                       #
# ------------------------------------------------------------------ #

def process_module(
    meta: ModuleMeta,
    output_dir: Path,
    fqcn: str,
    hosts: str,
    dry_run: bool = False,
) -> List[str]:
    """Generate the scenario directory for a single module."""
    if meta.module_name in SKIP_MODULES:
        return [f'SKIP {meta.module_name}: in SKIP_MODULES']

    if not meta.api_path:
        return [f'SKIP {meta.module_name}: no API_PATH (not a standard CRUD resource)']

    scenario_dir = output_dir / meta.module_name
    actions = [f'CREATE {scenario_dir}']

    if dry_run:
        return actions

    if scenario_dir.exists():
        shutil.rmtree(scenario_dir)
    scenario_dir.mkdir(parents=True, exist_ok=True)
    write_scenario(scenario_dir, meta, fqcn, hosts)

    return actions


def main() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description='Generate Molecule scenarios from User Model metadata',
    )
    parser.add_argument(
        '--user-models-dir', required=True,
        help='Path to user_models/{service}/ directory',
    )
    parser.add_argument(
        '--api-dir', required=True,
        help='Path to api/{service}/{version}/ directory',
    )
    parser.add_argument(
        '--output-dir', required=True,
        help='Path to extensions/molecule/ directory',
    )
    parser.add_argument(
        '--collection-fqcn', required=True,
        help='Collection FQCN (e.g., redhat.aap)',
    )
    parser.add_argument(
        '--hosts', default='mock-aap',
        help='Target host name for playbooks',
    )
    parser.add_argument(
        '--dry-run', action='store_true',
        help='Preview without writing files',
    )
    args = parser.parse_args()

    user_models_dir = Path(args.user_models_dir)
    api_dir = Path(args.api_dir)
    output_dir = Path(args.output_dir)

    model_files = sorted(user_models_dir.glob('*.py'))
    model_files = [f for f in model_files if f.name != '__init__.py']

    print(f'Found {len(model_files)} user model files')
    total = 0

    for model_file in model_files:
        meta = parse_user_model(model_file)
        if not meta:
            print(f'  SKIP {model_file.name}: could not parse')
            continue

        api_file = api_dir / model_file.name
        if api_file.exists():
            meta.api_path = parse_api_path(api_file)

        actions = process_module(meta, output_dir, args.collection_fqcn, args.hosts, args.dry_run)
        for a in actions:
            print(f'  {a}')
            if a.startswith('CREATE'):
                total += 1

    verb = 'Would create' if args.dry_run else 'Created'
    print(f'\n{verb} {total} scenarios')


if __name__ == '__main__':
    main()
