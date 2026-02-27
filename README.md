# Collection Builder

Shared tooling and framework code for OpenAPI-driven Ansible resource module collections.

This repository is consumed as a **git submodule** by individual collections (e.g., `cisco.meraki_rm`, `redhat.aap`). It provides:

- **Mock Server** — Spec-agnostic Flask server that auto-generates routes from any OpenAPI spec for integration testing
- **Code Generators** — Tools for generating Molecule scenarios, examples, model tests, coverage reports, and documentation
- **Platform Framework** — Generic base classes for bidirectional data transformation
- **Doc Templates** — Jinja2 templates for generic framework documentation

## Usage

Add as a submodule to your Ansible collection:

```bash
git submodule add <repo-url> collection_builder
```

Create a `collection_config.yml` at the collection root:

```yaml
fqcn: redhat.aap
module_prefix: ""
module_glob: "*.py"
spec_paths:
  gateway: specs/gateway.json
branding:
  name: "AAP Resource Modules"
  cli_command: "aap-cli"
  mcp_command: "aap-mcp-server"
  env_prefix: "AAP_"
```

Run generators:

```bash
python collection_builder/tools/generators/generate_molecule_scenarios.py
python -m collection_builder.tools.mock_server --spec specs/gateway.json
```

## Structure

```
collection_builder/
  platform/              # Shared generic framework code
    base_transform.py    # Bidirectional data transformation mixin
    types.py             # Shared type definitions
  tools/
    mock_server/          # Spec-agnostic stateful mock server
    generators/           # Code generation tools
    md_to_html.py         # Markdown to HTML converter
  docs/
    templates/            # Jinja2 doc templates
```
