"""Data-driven tool registry schema and loader (PLN-01, Doc 1 §6.4)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from merlin.core.dsl.models import GateKind

ToolParamType = Literal["str", "int", "float", "bool", "list", "dict", "any"]

DEFAULT_TOOL_REGISTRY_PATH: Path = (
    Path(__file__).resolve().parents[2] / "adapters" / "tools" / "registry.json"
)


class ToolRegistryError(Exception):
    """Base error for tool registry loading or lookup failures."""


class UnknownToolError(ToolRegistryError):
    """Raised when a tool name is absent from the loaded registry."""


class ToolParamSpec(BaseModel):
    """Metadata describing a single tool argument."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: ToolParamType = "any"
    required: bool = True
    description: str = ""


class ToolSpec(BaseModel):
    """Single callable tool entry exposed to the planner."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
    description: str = Field(min_length=1)
    params: dict[str, ToolParamSpec] = Field(default_factory=dict)
    returns: ToolParamType = "any"
    irreversible: bool = False
    default_gate: GateKind | None = None


class ToolRegistry(BaseModel):
    """Versioned tool registry loaded as data at boot (zero hardcoding in core/)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    tools: tuple[ToolSpec, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_unique_names(self) -> ToolRegistry:
        seen: set[str] = set()
        for tool in self.tools:
            if tool.name in seen:
                raise ValueError(f"Duplicate tool name in registry: {tool.name!r}")
            seen.add(tool.name)
        return self

    def by_name(self) -> dict[str, ToolSpec]:
        return {tool.name: tool for tool in self.tools}

    def get(self, tool_name: str) -> ToolSpec:
        spec = self.by_name().get(tool_name)
        if spec is None:
            raise UnknownToolError(f"Unknown tool not in registry: {tool_name!r}")
        return spec

    def has_tool(self, tool_name: str) -> bool:
        return tool_name in self.by_name()

    def to_prompt_summary(self) -> str:
        """Compact deterministic JSON summary injected into planner prompts."""
        items = [
            {
                "name": t.name,
                "description": t.description,
                "params": {
                    k: {"type": v.type, "required": v.required}
                    for k, v in t.params.items()
                },
                "returns": t.returns,
                "irreversible": t.irreversible,
            }
            for t in self.tools
        ]
        return json.dumps(items, indent=2, sort_keys=True)


def load_tool_registry(path: Path = DEFAULT_TOOL_REGISTRY_PATH) -> ToolRegistry:
    """Load and validate registry.json, raising ToolRegistryError on failure."""
    if not path.is_file():
        raise ToolRegistryError(f"Tool registry file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ToolRegistryError(f"Invalid JSON in tool registry {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ToolRegistryError(f"Expected JSON object at root of tool registry {path}")

    try:
        return ToolRegistry.model_validate(raw)
    except ValidationError as exc:
        raise ToolRegistryError(f"Tool registry schema error in {path}: {exc}") from exc


def validate_tool_exists(registry: ToolRegistry, tool_name: str) -> ToolSpec:
    """Assert tool_name exists in registry or raise UnknownToolError."""
    return registry.get(tool_name)