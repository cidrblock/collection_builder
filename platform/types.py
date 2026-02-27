"""Shared type definitions for OpenAPI-driven Ansible collections.

This module contains dataclasses and type definitions used throughout
the framework.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class EndpointOperation:
    """Configuration for a single API endpoint operation.

    Defines how to call a specific API endpoint, what data to send,
    and how it relates to other operations.

    Attributes:
        path: API endpoint path (e.g., '/api/v1/organizations/').
        method: HTTP method ('GET', 'POST', 'PUT', 'PATCH', 'DELETE').
        fields: List of dataclass field names to include in request.
        path_params: Optional list of path parameter names.
        path_param_aliases: Optional mapping of path param to alternative
            field names.
        required_for: Optional operation type this is required for
            ('create', 'update', 'delete', 'find', or None for always).
        depends_on: Optional name of operation this depends on.
        order: Execution order (lower runs first).
    """

    path: str
    method: str
    fields: List[str]
    path_params: Optional[List[str]] = None
    path_param_aliases: Optional[Dict[str, List[str]]] = None
    required_for: Optional[str] = None
    depends_on: Optional[str] = None
    order: int = 0


@dataclass
class ResourceModuleStates:
    """Defines which states a resource module supports.

    Resource modules implement a subset of the canonical states.
    This dataclass declares which states are available.

    Attributes:
        merged: Supports merged state (create/update, default).
        replaced: Supports replaced state (full resource replacement).
        overridden: Supports overridden state (replace all instances).
        deleted: Supports deleted state (remove resource).
        gathered: Supports gathered state (read-only).
    """

    merged: bool = True
    replaced: bool = False
    overridden: bool = False
    deleted: bool = True
    gathered: bool = True


@dataclass
class ModuleConfig:
    """Configuration for a resource module.

    Defines the module's identity, scope, and capabilities.

    Attributes:
        name: Module name (e.g., 'organization', 'job_template').
        domain: API domain or service (e.g., 'gateway', 'controller').
        scope: Scope type ('organization', 'network', 'device').
        scope_param: Name of the scope path parameter.
        primary_key: Primary key field in the API (e.g., 'id').
        states: Supported resource module states.
    """

    name: str
    domain: str
    scope: str
    scope_param: str
    primary_key: Optional[str] = None
    states: ResourceModuleStates = field(default_factory=ResourceModuleStates)
