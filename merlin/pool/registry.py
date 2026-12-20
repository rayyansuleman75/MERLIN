"""Strict YAML loader for MERLIN's config-driven provider registry."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import ValidationError

from merlin.pool.models import PoolConfig, ProviderConfigError

DEFAULT_PROVIDERS_PATH: Path = Path(__file__).with_name("providers.yaml")


def load_pool_config(path: Path = DEFAULT_PROVIDERS_PATH) -> PoolConfig:
    """Load and validate providers.yaml, raising ProviderConfigError on failure."""
    if not path.is_file():
        raise ProviderConfigError(f"Provider registry not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ProviderConfigError(f"Invalid YAML in {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ProviderConfigError(f"Expected YAML mapping at top level in {path}")

    try:
        return PoolConfig.model_validate(raw)
    except ValidationError as exc:
        raise ProviderConfigError(f"Schema validation failed for {path}: {exc}") from exc