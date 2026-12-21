"""Data-driven app/site profile registry from GM-0 survey evidence (UIA-05, MEM-04)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field

DEFAULT_PROFILES_DIR = Path("profiles")
TreeQuality = Literal["rich", "partial", "none"]
PerceptionMode = Literal["dom", "uia", "ocr", "vision"]
TargetKind = Literal["desktop", "web"]


class AppProfile(BaseModel):
    """Target profile metadata keeping all app quirks outside merlin/core/ (INV-5)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    kind: TargetKind
    match_patterns: tuple[str, ...] = Field(min_length=1)
    tree_quality: TreeQuality
    preferred_perception: PerceptionMode
    supported_patterns: tuple[str, ...] = ()
    quirks: tuple[str, ...] = ()
    traps: tuple[str, ...] = ()
    volatile_id_patterns: tuple[str, ...] = ()
    captcha_observed: bool = False
    captcha_count: int = Field(default=0, ge=0)
    demoted: bool = False
    source: str = "GM-0 BOOT-07"


class _ProfileFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int = Field(ge=1)
    profiles: tuple[AppProfile, ...] = ()


class AppProfileStore:
    """Loads YAML target profiles from profiles/ and advises perception routing."""

    def __init__(self, profiles: tuple[AppProfile, ...] = ()) -> None:
        by_id: dict[str, AppProfile] = {}
        for profile in profiles:
            if profile.id in by_id:
                raise ValueError(f"Duplicate app profile id: {profile.id!r}")
            by_id[profile.id] = profile
        self._profiles = by_id

    @classmethod
    def load_dir(cls, profiles_dir: Path = DEFAULT_PROFILES_DIR) -> AppProfileStore:
        """Load and validate all *.yaml profile files inside profiles_dir."""
        if not profiles_dir.is_dir():
            raise FileNotFoundError(f"Profiles directory not found: {profiles_dir}")
        loaded: list[AppProfile] = []
        for path in sorted(profiles_dir.glob("*.yaml")):
            raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
            if raw is None:
                continue
            parsed = _ProfileFile.model_validate(raw)
            loaded.extend(parsed.profiles)
        return cls(tuple(loaded))

    def list_profiles(self) -> tuple[AppProfile, ...]:
        return tuple(self._profiles.values())

    def get(self, profile_id: str) -> AppProfile:
        if profile_id not in self._profiles:
            raise KeyError(f"Unknown app profile: {profile_id!r}")
        return self._profiles[profile_id]

    def match_desktop(self, window_title: str) -> AppProfile | None:
        """Match a desktop window title using profile regex patterns."""
        for profile in self._profiles.values():
            if profile.kind != "desktop":
                continue
            if any(re.search(pat, window_title, re.IGNORECASE) for pat in profile.match_patterns):
                return profile
        return None

    def match_web(self, url: str) -> AppProfile | None:
        """Match a web URL host exactly or as subdomain (never loose substring)."""
        host = urlparse(url).netloc.lower().split(":", 1)[0]
        if not host:
            return None
        for profile in self._profiles.values():
            if profile.kind != "web":
                continue
            for pat in profile.match_patterns:
                target = pat.lower().strip()
                if host == target or host.endswith(f".{target}"):
                    return profile
        return None

    def select_perception_mode(
        self,
        *,
        window_title: str | None = None,
        url: str | None = None,
    ) -> tuple[PerceptionMode, AppProfile | None]:
        """Consult profile store to pick initial perception mode and flag demoted targets."""
        profile: AppProfile | None = None
        if url is not None:
            profile = self.match_web(url)
            default_mode: PerceptionMode = "dom"
        elif window_title is not None:
            profile = self.match_desktop(window_title)
            default_mode = "uia"
        else:
            raise ValueError("Provide either window_title or url")

        if profile is None:
            return default_mode, None
        if profile.demoted:
            raise PermissionError(
                f"Target profile {profile.id!r} is demoted (e.g., repeated CAPTCHA challenges)"
            )
        if profile.tree_quality == "none":
            return "ocr", profile
        return profile.preferred_perception, profile