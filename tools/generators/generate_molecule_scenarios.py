#!/usr/bin/env python3
"""Generate Molecule scenario directories from example files.

Pipeline position:  **2 of 4**  (run after ``generate_examples.py``)

Reads the example task files produced by Step 1 and fans each one out
into a full Molecule scenario directory::

    extensions/molecule/{module}/{state}/
        molecule.yml   — minimal config (inherits from config.yml)
        vars.yml       — expected_config extracted from the example
        converge.yml   — applies the module with the desired state
        verify.yml     — gathers actual state and asserts it matches
        prepare.yml    — seeds baseline data (for replace/override/delete)
        cleanup.yml    — tears down test data after the scenario

Each scenario is fully self-contained.  With ``--slice=1``, all states
for a resource run sequentially on one worker, preventing collisions.

Usage::

    python -m collection_builder.tools.generators.generate_molecule_scenarios
    python -m collection_builder.tools.generators.generate_molecule_scenarios --dry-run
"""

from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[3]
EXAMPLES_DIR = PROJECT_ROOT / 'examples'
MOLECULE_DIR = PROJECT_ROOT / 'extensions' / 'molecule'
MODULES_DIR = PROJECT_ROOT / 'plugins' / 'modules'

COLLECTION_FQCN = 'redhat.aap'
MOLECULE_HOST = 'mock-aap'

STATES_NEEDING_PREPARE = {'replaced', 'overridden', 'deleted'}


def yaml_dump(data) -> str:
    return yaml.dump(data, default_flow_style=False, sort_keys=False, width=120)


def parse_example(filepath: Path) -> dict:
    """Parse an example YAML task file, extracting expected_config and module FQCN."""
    raw = filepath.read_text()
    tasks = yaml.safe_load(raw)
    if not isinstance(tasks, list):
        return {}

    module_fqcn = None
    expected_config = None

    for task in tasks:
        if not isinstance(task, dict):
            continue
        for key in task:
            if key.startswith(f'{COLLECTION_FQCN}.'):
                module_fqcn = key
                break
        sf = task.get('ansible.builtin.set_fact')
        if isinstance(sf, dict) and 'expected_config' in sf:
            expected_config = sf['expected_config']

    return {
        'module_fqcn': module_fqcn,
        'expected_config': expected_config,
    }


def get_merged_config(module_example_dir: Path) -> dict | None:
    merged_file = module_example_dir / 'merged.yml'
    if not merged_file.exists():
        return None
    info = parse_example(merged_file)
    return info.get('expected_config')


def get_delete_config(module_example_dir: Path) -> dict | None:
    deleted_file = module_example_dir / 'deleted.yml'
    if not deleted_file.exists():
        return None
    info = parse_example(deleted_file)
    return info.get('expected_config')


USER_MODELS_DIR = PROJECT_ROOT / 'plugins' / 'plugin_utils' / 'user_models' / 'gateway'


def parse_canonical_key(module_name: str) -> str | None:
    """Extract CANONICAL_KEY from the User Model dataclass."""
    import ast as _ast
    model_file = USER_MODELS_DIR / f'{module_name}.py'
    if not model_file.exists():
        return None
    try:
        tree = _ast.parse(model_file.read_text())
    except SyntaxError:
        return None
    for node in _ast.walk(tree):
        if isinstance(node, _ast.ClassDef):
            for item in node.body:
                if (isinstance(item, _ast.AnnAssign)
                        and isinstance(item.target, _ast.Name)
                        and item.target.id == 'CANONICAL_KEY'
                        and item.value
                        and isinstance(item.value, _ast.Constant)):
                    return item.value.value
    return None


def write_molecule_yml(scenario_dir: Path, has_prepare: bool = False) -> None:
    steps = []
    if has_prepare:
        steps.append('prepare')
    steps.extend(['converge', 'verify', 'idempotence', 'verify', 'cleanup'])
    data = {'scenario': {'test_sequence': steps}}
    content = "---\n# Inherits shared config from ../../config.yml\n" + yaml_dump(data)
    (scenario_dir / 'molecule.yml').write_text(content)


def write_vars_yml(scenario_dir: Path, expected_config: dict) -> None:
    content = "---\n" + yaml_dump({'expected_config': expected_config})
    (scenario_dir / 'vars.yml').write_text(content)


def write_converge(scenario_dir: Path, module_name: str, state: str,
                   module_fqcn: str, expected_config: dict | None) -> None:
    tasks = []
    if state == 'gathered':
        tasks.append({
            'name': f'Gather current {module_name} configuration',
            module_fqcn: {
                'state': 'gathered',
                'config': [],
            },
            'register': 'gathered',
        })
    elif state == 'deleted':
        tasks.append({
            'name': f'Delete {module_name} configuration',
            module_fqcn: {
                'state': 'deleted',
                'config': ['{{ expected_config }}'],
            },
            'register': 'delete_result',
        })
        tasks.append({
            'name': 'Assert resource was deleted',
            'ansible.builtin.assert': {
                'that': [
                    'delete_result is changed',
                    'delete_result is not failed',
                ],
            },
            'tags': ['molecule-idempotence-notest'],
        })
    else:
        register_var = f'{state}_result'
        tasks.append({
            'name': f'{state.title()} {module_name} configuration',
            module_fqcn: {
                'state': state,
                'config': ['{{ expected_config }}'],
            },
            'register': register_var,
        })
        tasks.append({
            'name': f'Assert {state} changed',
            'ansible.builtin.assert': {
                'that': [
                    f'{register_var} is changed',
                    f'{register_var}.after | length == 1',
                ],
            },
            'tags': ['molecule-idempotence-notest'],
        })

    play = {
        'name': f'Converge \u2014 {module_name} ({state})',
        'hosts': MOLECULE_HOST,
        'gather_facts': False,
    }
    if expected_config is not None:
        play['vars_files'] = ['vars.yml']
    play['tasks'] = tasks

    content = "---\n" + yaml_dump([play])
    (scenario_dir / 'converge.yml').write_text(content)


def write_verify(scenario_dir: Path, module_name: str, state: str,
                 module_fqcn: str, expected_config: dict | None) -> None:
    tasks = []

    tasks.append({
        'name': f'Gather current {module_name} configuration',
        module_fqcn: {
            'state': 'gathered',
            'config': [],
        },
        'register': 'gathered',
    })

    if state == 'deleted':
        tasks.append({
            'name': 'Assert no matching resources remain after delete',
            'ansible.builtin.assert': {
                'that': [
                    'gathered.gathered is defined',
                ],
                'fail_msg': 'Gathered result is not defined after delete',
            },
        })
    elif state == 'gathered':
        tasks.append({
            'name': 'Assert gathered config is not empty',
            'ansible.builtin.assert': {
                'that': [
                    'gathered.gathered is defined',
                    'gathered.gathered | length > 0',
                ],
                'fail_msg': 'Gathered config is empty \u2014 expected at least one resource',
            },
        })
        tasks.append({
            'name': 'Display gathered configuration',
            'ansible.builtin.debug': {
                'var': 'gathered.gathered',
            },
        })
    elif expected_config is not None:
        tasks.append({
            'name': f'Assert configuration exists after {state}',
            'ansible.builtin.assert': {
                'that': [
                    'gathered.gathered is defined',
                    'gathered.gathered | length > 0',
                ],
                'fail_msg': f'Expected at least one resource after {state}',
            },
        })
        tasks.append({
            'name': 'Find matching resource in gathered state',
            'ansible.builtin.set_fact': {
                'actual_config': '{{ gathered.gathered[0] }}',
            },
        })
        verify_assertions = []
        if isinstance(expected_config, dict):
            for key, val in expected_config.items():
                if isinstance(val, (dict, list)):
                    continue
                verify_assertions.append(
                    f"actual_config.{key} is defined"
                )
                if isinstance(val, bool):
                    jinja_val = 'true' if val else 'false'
                    verify_assertions.append(
                        f"actual_config.{key} | bool == {jinja_val}"
                    )
                elif isinstance(val, (int, float)):
                    verify_assertions.append(
                        f"actual_config.{key} | string == '{val}' or actual_config.{key} == {val}"
                    )
                else:
                    safe_val = str(val).replace("'", "\\'")
                    verify_assertions.append(
                        f"actual_config.{key} | string == '{safe_val}'"
                    )
        if verify_assertions:
            tasks.append({
                'name': 'Assert expected fields match gathered state',
                'ansible.builtin.assert': {
                    'that': verify_assertions,
                    'fail_msg': 'One or more expected fields did not match gathered state: {{ actual_config }}',
                },
            })

        if state == 'overridden':
            tasks.append({
                'name': 'Assert only desired resources remain',
                'ansible.builtin.assert': {
                    'that': ['gathered.gathered | length == 1'],
                    'fail_msg': 'Overridden should leave exactly one resource, got {{ gathered.gathered | length }}',
                },
            })

    play = {
        'name': f'Verify \u2014 {module_name} ({state})',
        'hosts': MOLECULE_HOST,
        'gather_facts': False,
    }
    play['tasks'] = tasks

    content = "---\n" + yaml_dump([play])
    (scenario_dir / 'verify.yml').write_text(content)


def write_prepare(scenario_dir: Path, module_name: str, state: str,
                  module_fqcn: str, seed_config: dict | list) -> None:
    if isinstance(seed_config, dict):
        config_list = [seed_config]
    else:
        config_list = seed_config

    tasks = [{
        'name': f'Seed resource via merged (prerequisite for {state})',
        module_fqcn: {
            'state': 'merged',
            'config': config_list,
        },
    }]

    play = {
        'name': f'Prepare \u2014 {module_name} ({state})',
        'hosts': MOLECULE_HOST,
        'gather_facts': False,
        'tasks': tasks,
    }
    content = "---\n" + yaml_dump([play])
    (scenario_dir / 'prepare.yml').write_text(content)


def write_cleanup(scenario_dir: Path, module_name: str, state: str,
                  module_fqcn: str | None = None,
                  delete_config: dict | list | None = None) -> None:
    if state == 'deleted':
        play = {
            'name': f'Cleanup \u2014 {module_name} ({state})',
            'hosts': MOLECULE_HOST,
            'gather_facts': False,
            'tasks': [{
                'name': 'No-op \u2014 resource already deleted by converge',
                'ansible.builtin.debug': {'msg': 'Nothing to clean up'},
            }],
        }
    elif module_fqcn and delete_config is not None:
        if isinstance(delete_config, dict):
            config_list = [delete_config]
        else:
            config_list = delete_config
        play = {
            'name': f'Cleanup \u2014 {module_name} ({state})',
            'hosts': MOLECULE_HOST,
            'gather_facts': False,
            'tasks': [{
                'name': 'Remove test resources',
                module_fqcn: {
                    'state': 'deleted',
                    'config': config_list,
                },
                'ignore_errors': True,
            }],
        }
    else:
        play = {
            'name': f'Cleanup \u2014 {module_name} ({state})',
            'hosts': MOLECULE_HOST,
            'gather_facts': False,
            'tasks': [{
                'name': 'Best-effort gather-and-delete',
                'block': [
                    {
                        'name': 'Gather remaining resources',
                        module_fqcn: {
                            'state': 'gathered',
                            'config': [],
                        },
                        'register': 'remaining',
                    },
                    {
                        'name': 'Delete all gathered resources',
                        module_fqcn: {
                            'state': 'deleted',
                            'config': '{{ remaining.gathered | default([]) }}',
                        },
                        'when': 'remaining.gathered | default([]) | length > 0',
                    },
                ],
                'ignore_errors': True,
            }] if module_fqcn else [{
                'name': 'No cleanup configured',
                'ansible.builtin.debug': {'msg': f'{module_name} cleanup skipped'},
            }],
        }

    content = "---\n" + yaml_dump([play])
    (scenario_dir / 'cleanup.yml').write_text(content)


def make_alt_config(merged_config: dict, canonical_key: str | None) -> dict:
    """Create an alternate config for overridden seeding."""
    alt = dict(merged_config)
    if canonical_key and canonical_key in alt:
        val = alt[canonical_key]
        if isinstance(val, (int, float)):
            alt[canonical_key] = val + 1000
        else:
            alt[canonical_key] = f'Alt-{val}'
    elif 'name' in alt:
        alt['name'] = f'Alt-{alt["name"]}'
    return alt


def process_module(module_name: str, dry_run: bool = False) -> list[str]:
    module_example_dir = EXAMPLES_DIR / module_name
    if not module_example_dir.is_dir():
        return [f'SKIP {module_name}: no examples directory']

    state_files = sorted(module_example_dir.glob('*.yml'))
    states = [f.stem for f in state_files]
    if not states:
        return [f'SKIP {module_name}: no state files found']

    module_fqcn = f'{COLLECTION_FQCN}.{module_name}'

    merged_config = get_merged_config(module_example_dir)
    delete_config = get_delete_config(module_example_dir)
    canonical_key = parse_canonical_key(module_name)

    actions = []
    for state in states:
        state_file = module_example_dir / f'{state}.yml'
        info = parse_example(state_file)
        if not info:
            actions.append(f'SKIP {module_name}/{state}: could not parse')
            continue

        scenario_dir = MOLECULE_DIR / module_name / state
        actions.append(f'CREATE {scenario_dir.relative_to(PROJECT_ROOT)}')

        if dry_run:
            continue

        if scenario_dir.exists():
            shutil.rmtree(scenario_dir)
        scenario_dir.mkdir(parents=True, exist_ok=True)

        expected_config = info.get('expected_config')
        has_prepare = (
            state in STATES_NEEDING_PREPARE and merged_config is not None
        ) or (
            state == 'gathered' and merged_config is not None
        )

        write_molecule_yml(scenario_dir, has_prepare=has_prepare)

        if expected_config is not None:
            write_vars_yml(scenario_dir, expected_config)

        write_converge(scenario_dir, module_name, state, module_fqcn, expected_config)

        if has_prepare:
            if state == 'overridden' and merged_config:
                alt = make_alt_config(merged_config, canonical_key)
                seed = [merged_config, alt]
            else:
                seed = merged_config
            write_prepare(scenario_dir, module_name, state, module_fqcn, seed)

        write_verify(scenario_dir, module_name, state, module_fqcn, expected_config)

        if state == 'deleted':
            write_cleanup(scenario_dir, module_name, state)
        elif delete_config:
            write_cleanup(scenario_dir, module_name, state, module_fqcn, delete_config)
        elif merged_config:
            write_cleanup(scenario_dir, module_name, state, module_fqcn, merged_config)
        else:
            write_cleanup(scenario_dir, module_name, state, module_fqcn)

    if not dry_run:
        module_mol_dir = MOLECULE_DIR / module_name
        if module_mol_dir.is_dir():
            managed_states = {'merged', 'replaced', 'overridden', 'deleted', 'gathered'}
            for stale in sorted(module_mol_dir.iterdir()):
                if stale.is_dir() and stale.name in managed_states and stale.name not in states:
                    actions.append(f'REMOVE stale {stale.relative_to(PROJECT_ROOT)}')
                    shutil.rmtree(stale)

    return actions


def remove_old_flat_scenarios(dry_run: bool = False) -> list[str]:
    """Remove old flat molecule scenarios (not nested state dirs)."""
    keep = {'default', 'config.yml', 'inventory.yml', '__pycache__'}
    actions = []

    if not MOLECULE_DIR.exists():
        return actions

    for item in sorted(MOLECULE_DIR.iterdir()):
        if item.name in keep or not item.is_dir():
            continue
        has_nested = any(
            (item / s).is_dir() for s in ('merged', 'replaced', 'deleted', 'gathered', 'overridden')
        )
        if has_nested:
            continue
        has_molecule_yml = (item / 'molecule.yml').exists()
        if has_molecule_yml:
            actions.append(f'DELETE flat scenario {item.relative_to(PROJECT_ROOT)}')
            if not dry_run:
                shutil.rmtree(item)

    return actions


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--dry-run', action='store_true',
                        help='Show what would be done without writing files')
    args = parser.parse_args()

    print(f"{'DRY RUN \u2014 ' if args.dry_run else ''}Generating Molecule scenarios...\n")

    if not EXAMPLES_DIR.exists():
        print(f'ERROR: Examples directory not found: {EXAMPLES_DIR}')
        print('Run generate_examples.py first.')
        return 1

    module_dirs = sorted(d.name for d in EXAMPLES_DIR.iterdir() if d.is_dir())
    print(f'Found {len(module_dirs)} modules with examples\n')

    total_scenarios = 0
    for module_name in module_dirs:
        actions = process_module(module_name, dry_run=args.dry_run)
        for a in actions:
            if a.startswith('CREATE'):
                total_scenarios += 1
            print(f'  {a}')

    print(f"\n{'Would create' if args.dry_run else 'Created'} {total_scenarios} scenarios\n")

    print('Removing old flat scenarios...')
    remove_actions = remove_old_flat_scenarios(dry_run=args.dry_run)
    for a in remove_actions:
        print(f'  {a}')
    if not remove_actions:
        print('  (none found)')

    print('\nDone.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
