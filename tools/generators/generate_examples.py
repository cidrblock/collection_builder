#!/usr/bin/env python3
"""Generate example task files from module DOCUMENTATION.

Pipeline position:  **1 of 4**  (run first)

Reads every module stub in ``plugins/modules/*.py``, parses its
DOCUMENTATION string, and emits one YAML task file per supported state::

    examples/{module}/{state}.yml

Each file is a self-contained Ansible task list that shows how to use the
module for that state (merged, replaced, overridden, gathered, deleted).

Outputs feed into both:
  1. ``generate_molecule_scenarios.py`` — Molecule test scaffolding
  2. ``inject_examples.py`` — ``ansible-doc`` EXAMPLES blocks

Usage::

    python -m collection_builder.tools.generators.generate_examples
    python -m collection_builder.tools.generators.generate_examples --check
"""

import ast
import os
import re
import sys
import yaml
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
MODULES_DIR = PROJECT_ROOT / 'plugins' / 'modules'
USER_MODELS_DIR = PROJECT_ROOT / 'plugins' / 'plugin_utils' / 'user_models' / 'gateway'
ACTION_DIR = PROJECT_ROOT / 'plugins' / 'action'
EXAMPLES_DIR = PROJECT_ROOT / 'examples'

COLLECTION_FQCN = 'redhat.aap'

FIELD_SAMPLES = {
    'name': 'Test-Config',
    'username': 'test_user',
    'email': 'admin@example.com',
    'description': 'Managed by Ansible',
    'enabled': True,
    'is_superuser': False,
    'number': 8080,
    'port': 8443,
    'http_port': 1,
    'service_cluster': 1,
    'service_port': 8080,
    'is_service_https': False,
    'service_path': '/api/',
    'gateway_path': '/api/v1/',
    'api_slug': 'v1',
    'address': '10.0.0.1',
    'order': 1,
    'pem_data': '-----BEGIN CERTIFICATE-----\nMIIBxTCCAWugAwIBAgIJ\n-----END CERTIFICATE-----',
    'sha256': 'abc123def456',
    'operation': 'create',
    'content_type': 1,
    'uid': 'test-uid-001',
    'provider': 'test-provider',
    'user': 1,
    'organization': 1,
    'client_type': 'confidential',
    'authorization_grant_type': 'authorization-code',
    'type': 'local',
    'configuration': {},
    'triggers': {},
    'permissions': ['view'],
    'role_definition': 1,
    'externally_managed': True,
    'service_type': 1,
    'mark_previous_inactive': False,
    'secret_length': 64,
    'algorithm': 'HS256',
    'ui_plugin_path': '/ui/',
    'first_name': 'Test',
    'last_name': 'User',
    'password': 'securePassword123!',
    'login_path': '/login/',
    'logout_path': '/logout/',
    'slug': 'test-authenticator',
    'scope': 'read',
    'tags': 'ansible,test',
}

REPLACED_OVERRIDES = {
    'name': 'Replaced-Config',
    'username': 'replaced_user',
    'description': 'Replaced by Ansible',
    'enabled': False,
    'number': 9090,
    'port': 9443,
    'order': 2,
    'email': 'replaced@example.com',
    'service_path': '/api/v2/',
    'gateway_path': '/api/v2/',
    'api_slug': 'v2',
    'address': '10.0.0.2',
    'first_name': 'Replaced',
    'last_name': 'Config',
    'type': 'ldap',
    'service_port': 9090,
    'login_path': '/sso/login/',
    'logout_path': '/sso/logout/',
    'scope': 'write',
    'tags': 'ansible,replaced',
    'is_superuser': True,
    'is_service_https': True,
    'mark_previous_inactive': True,
    'secret_length': 128,
    'algorithm': 'HS384',
    'is_active': False,
    'object_id': 'replaced-obj',
    'object_ansible_id': 'replaced-ansible-obj',
    'user_ansible_id': 'replaced-user-ansible',
    'team_ansible_id': 'replaced-team-ansible',
    'ui_plugin_path': '/ui/v2/',
    'content_type': 2,
    'operation': 'update',
    'provider': 'replaced-provider',
    'uid': 'replaced-uid',
    'client_type': 'public',
    'authorization_grant_type': 'password',
    'slug': 'replaced-authenticator',
    'externally_managed': False,
    'pem_data': '-----BEGIN CERTIFICATE-----\nREPLACEDDATA\n-----END CERTIFICATE-----',
    'sha256': 'replaced123',
    'node_tags': 'replaced,test',
    'auth_type': 'replaced-auth',
    'upstream_hostname': 'replaced.example.com',
    'dns_discovery_type': 'replaced-dns',
    'dns_lookup_family': 'replaced-family',
    'health_checks_enabled': False,
}

TYPE_DEFAULTS = {
    'str': 'example',
    'int': 1,
    'float': 0.0,
    'bool': True,
    'list': [],
    'dict': {},
}


def sample_value(field_name, field_type, choices=None, replaced=False):
    """Pick a realistic value for a config field."""
    if choices:
        return choices[1] if replaced and len(choices) > 1 else choices[0]
    if replaced and field_name in REPLACED_OVERRIDES:
        return REPLACED_OVERRIDES[field_name]
    if field_name in FIELD_SAMPLES:
        return FIELD_SAMPLES[field_name]
    return TYPE_DEFAULTS.get(field_type, 'example')


def parse_user_model(module_name):
    """Extract CANONICAL_KEY and SYSTEM_KEY from the User Model dataclass."""
    model_file = USER_MODELS_DIR / f'{module_name}.py'
    if not model_file.exists():
        return {'CANONICAL_KEY': None, 'SYSTEM_KEY': None}

    source = model_file.read_text()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {'CANONICAL_KEY': None, 'SYSTEM_KEY': None}

    result = {'CANONICAL_KEY': None, 'SYSTEM_KEY': None}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    name = item.target.id
                    if name in result and item.value and isinstance(item.value, ast.Constant):
                        result[name] = item.value.value
    return result


def build_items(subopts, replaced=False, system_key=None, canonical_key=None):
    """Build (key, value) pairs from suboptions, skipping the system key."""
    items = []
    for fname, fspec in subopts.items():
        if fname == system_key:
            continue
        ftype = fspec.get('type', 'str')
        if ftype == 'dict' and fname not in FIELD_SAMPLES:
            continue
        if ftype == 'list' and fname not in FIELD_SAMPLES:
            continue
        use_replaced = replaced and fname != canonical_key
        items.append((fname, sample_value(fname, ftype,
                                          choices=fspec.get('choices'),
                                          replaced=use_replaced)))
    return items


def id_items(subopts, canonical_key=None, system_key=None):
    """Extract identity fields for delete operations."""
    if canonical_key and canonical_key in subopts:
        fspec = subopts[canonical_key]
        return [(canonical_key, sample_value(canonical_key, fspec.get('type', 'str'),
                                             choices=fspec.get('choices')))]
    items = []
    for fname, fspec in subopts.items():
        if fname == system_key:
            continue
        if fspec.get('required') or fname.endswith('_id') or fname == 'number':
            items.append((fname, sample_value(fname, fspec.get('type', 'str'),
                                              choices=fspec.get('choices'))))
            if len(items) >= 2:
                break
    if not items:
        first = next((k for k in subopts if k != system_key), None)
        if first:
            fspec = subopts[first]
            ftype = fspec.get('type', 'str')
            if ftype not in ('list', 'dict'):
                items.append((first, sample_value(first, ftype,
                                                  choices=fspec.get('choices'))))
    return items


def parse_module(filepath):
    """Parse DOCUMENTATION from a module file and return metadata."""
    content = filepath.read_text()
    m = re.search(r"DOCUMENTATION\s*=\s*r?'''(.*?)'''", content, re.DOTALL)
    if not m:
        m = re.search(r'DOCUMENTATION\s*=\s*r?"""(.*?)"""', content, re.DOTALL)
    if not m:
        return None
    try:
        doc = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return None

    opts = doc.get('options', {})
    module_name = doc.get('module', filepath.stem)
    state_choices = []
    config_subopts = {}

    for k, v in opts.items():
        if k == 'state':
            state_choices = v.get('choices', ['merged', 'gathered'])
        elif k == 'config':
            config_subopts = v.get('suboptions', {})

    if not config_subopts:
        return None

    keys = parse_user_model(module_name)

    return {
        'module_name': module_name,
        'fqcn': f'{COLLECTION_FQCN}.{module_name}',
        'state_choices': state_choices,
        'config_subopts': config_subopts,
        'short_desc': doc.get('short_description', module_name),
        'canonical_key': keys.get('CANONICAL_KEY'),
        'system_key': keys.get('SYSTEM_KEY'),
    }


def _format_yaml_value(val, indent=0):
    """Format a Python value as inline YAML."""
    if isinstance(val, bool):
        return 'true' if val else 'false'
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, list):
        if not val:
            return '[]'
        lines = []
        pad = ' ' * indent
        for v in val:
            lines.append(f'{pad}- {_format_yaml_value(v)}')
        return '\n' + '\n'.join(lines)
    if isinstance(val, dict):
        if not val:
            return '{}'
        return yaml.dump(val, default_flow_style=True).strip()
    if isinstance(val, str):
        if '\n' in val:
            return yaml.dump(val, default_flow_style=False).strip()
        if any(c in val for c in ':{}[]#&*!|>\',@'):
            return f'"{val}"'
        return val
    return str(val)


def format_expected_config(items, indent=4):
    """Format items as a YAML dict for set_fact."""
    pad = ' ' * indent
    lines = [f'{pad}expected_config:']
    for key, val in items:
        formatted = _format_yaml_value(val, indent=indent + 4)
        if formatted.startswith('\n'):
            lines.append(f'{pad}  {key}:{formatted}')
        else:
            lines.append(f'{pad}  {key}: {formatted}')
    return '\n'.join(lines)


def gen_merged(meta):
    fqcn = meta['fqcn']
    short = meta['short_desc']
    items = build_items(meta['config_subopts'], system_key=meta.get('system_key'),
                        canonical_key=meta.get('canonical_key'))
    fact_block = format_expected_config(items)
    return f"""---
# {short} — create or update

- name: Define expected configuration
  ansible.builtin.set_fact:
{fact_block}

- name: Create {meta['module_name']} with merged state
  {fqcn}:
    state: merged
    config:
      - "{{{{ expected_config }}}}"
  register: merge_result

- name: Assert resource was created
  ansible.builtin.assert:
    that:
      - merge_result is changed
      - merge_result.after | length == 1
"""


def gen_replaced(meta):
    fqcn = meta['fqcn']
    short = meta['short_desc']
    items = build_items(meta['config_subopts'], replaced=True,
                        system_key=meta.get('system_key'),
                        canonical_key=meta.get('canonical_key'))
    fact_block = format_expected_config(items)
    return f"""---
# {short} — full resource replacement

- name: Define replacement configuration
  ansible.builtin.set_fact:
{fact_block}

- name: Replace {meta['module_name']} configuration
  {fqcn}:
    state: replaced
    config:
      - "{{{{ expected_config }}}}"
  register: replace_result

- name: Assert resource was replaced
  ansible.builtin.assert:
    that:
      - replace_result is changed
      - replace_result.after | length == 1
"""


def gen_overridden(meta):
    fqcn = meta['fqcn']
    short = meta['short_desc']
    items = build_items(meta['config_subopts'], replaced=True,
                        system_key=meta.get('system_key'),
                        canonical_key=meta.get('canonical_key'))
    fact_block = format_expected_config(items)
    return f"""---
# {short} — override all instances

- name: Define desired-state configuration
  ansible.builtin.set_fact:
{fact_block}

- name: Override all {meta['module_name']} — desired state only
  {fqcn}:
    state: overridden
    config:
      - "{{{{ expected_config }}}}"
  register: override_result

- name: Assert resources were overridden
  ansible.builtin.assert:
    that:
      - override_result is changed
      - override_result.after | length == 1
"""


def gen_gathered(meta):
    fqcn = meta['fqcn']
    short = meta['short_desc']
    return f"""---
# {short} — gather current configuration

- name: Gather current {meta['module_name']} configuration
  {fqcn}:
    state: gathered
    config: []
  register: gathered

- name: Assert gathered config is not empty
  ansible.builtin.assert:
    that:
      - gathered.gathered is defined
      - gathered.gathered | length > 0
    fail_msg: "Gathered config is empty — expected at least one resource"

- name: Display gathered configuration
  ansible.builtin.debug:
    var: gathered.gathered
"""


def gen_deleted(meta):
    fqcn = meta['fqcn']
    short = meta['short_desc']
    items = id_items(meta['config_subopts'],
                     canonical_key=meta.get('canonical_key'),
                     system_key=meta.get('system_key'))
    fact_block = format_expected_config(items)
    return f"""---
# {short} — remove configuration

- name: Define resource to delete
  ansible.builtin.set_fact:
{fact_block}

- name: Delete {meta['module_name']} configuration
  {fqcn}:
    state: deleted
    config:
      - "{{{{ expected_config }}}}"
  register: delete_result

- name: Assert resource was deleted
  ansible.builtin.assert:
    that:
      - delete_result is changed
      - delete_result is not failed
"""


STATE_GENERATORS = {
    'merged': gen_merged,
    'replaced': gen_replaced,
    'overridden': gen_overridden,
    'gathered': gen_gathered,
    'deleted': gen_deleted,
}


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--check', action='store_true',
                        help='Dry-run: report what would be generated')
    args = parser.parse_args()

    dry_run = args.check
    prefix = 'DRY RUN — ' if dry_run else ''

    module_files = sorted(MODULES_DIR.glob('*.py'))
    created = 0
    modules = 0
    errors = []

    for mf in module_files:
        if mf.stem.startswith('_') or mf.stem == '__init__':
            continue

        meta = parse_module(mf)
        if not meta:
            errors.append(f'  SKIP {mf.name}: could not parse DOCUMENTATION or no config suboptions')
            continue

        module_dir = EXAMPLES_DIR / meta['module_name']
        if not dry_run:
            module_dir.mkdir(parents=True, exist_ok=True)
        modules += 1

        states = meta['state_choices']
        generated_states = []

        for state in ['merged', 'replaced', 'overridden', 'gathered', 'deleted']:
            if state in states:
                gen_fn = STATE_GENERATORS[state]
                content = gen_fn(meta)
                if not dry_run:
                    (module_dir / f'{state}.yml').write_text(content)
                created += 1
                generated_states.append(state)

        if not dry_run:
            for old in module_dir.glob('*.yml'):
                if old.stem not in generated_states:
                    old.unlink()

        print(f'  OK {meta["module_name"]}/ ({", ".join(generated_states)})')

    print(f'\n{"=" * 60}')
    verb = 'Would create' if dry_run else 'Created'
    print(f'{prefix}{verb}: {created} state files across {modules} modules')
    if errors:
        print(f'\nSkipped ({len(errors)}):')
        for e in errors:
            print(e)
    return 0


if __name__ == '__main__':
    sys.exit(main())
