"""Schema and loader for collection_config.yml.

Each collection that uses collection_builder as a submodule provides a
collection_config.yml at its root. This module loads and validates that
config so generators and tools can operate without hardcoded values.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

import yaml


@dataclass
class BrandingConfig:
    """Branding settings for documentation and CLI tools.

    Attributes:
        name: Human-readable collection name.
        cli_command: CLI binary name (e.g., 'aap-cli').
        mcp_command: MCP server binary name (e.g., 'aap-mcp-server').
        env_prefix: Environment variable prefix (e.g., 'AAP_').
    """

    name: str = "Resource Modules"
    cli_command: str = "collection-cli"
    mcp_command: str = "collection-mcp-server"
    env_prefix: str = ""


@dataclass
class CollectionConfig:
    """Configuration for an Ansible collection that uses collection_builder.

    Attributes:
        fqcn: Fully qualified collection name (e.g., 'redhat.aap').
        module_prefix: Prefix for module filenames (e.g., 'meraki_' or '').
        module_glob: Glob pattern for discovering module files.
        scope_prefixes: Default scope parameter values for test generation.
        spec_paths: Mapping of service name to spec file path.
        branding: Branding configuration for docs and CLI.
    """

    fqcn: str = ""
    module_prefix: str = ""
    module_glob: str = "*.py"
    scope_prefixes: Dict[str, str] = field(default_factory=dict)
    spec_paths: Dict[str, str] = field(default_factory=dict)
    branding: BrandingConfig = field(default_factory=BrandingConfig)


def load_config(
    config_path: Optional[str] = None,
    collection_root: Optional[str] = None,
) -> CollectionConfig:
    """Load collection configuration from YAML.

    Args:
        config_path: Explicit path to the config file. If None,
            looks for collection_config.yml in collection_root.
        collection_root: Root directory of the collection. Defaults
            to the current working directory.

    Returns:
        Populated CollectionConfig instance.

    Raises:
        FileNotFoundError: If the config file does not exist.
    """
    if config_path is None:
        root = Path(collection_root) if collection_root else Path.cwd()
        config_path = str(root / 'collection_config.yml')

    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(
            f"Collection config not found: {config_path}"
        )

    with open(path) as f:
        raw: Dict[str, Any] = yaml.safe_load(f) or {}

    branding_data = raw.pop('branding', {})
    branding = BrandingConfig(**branding_data) if branding_data else BrandingConfig()

    return CollectionConfig(
        fqcn=raw.get('fqcn', ''),
        module_prefix=raw.get('module_prefix', ''),
        module_glob=raw.get('module_glob', '*.py'),
        scope_prefixes=raw.get('scope_prefixes', {}),
        spec_paths=raw.get('spec_paths', {}),
        branding=branding,
    )
