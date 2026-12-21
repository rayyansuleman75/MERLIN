"""Action DSL v1 verb schemas, envelopes, and version stamp (Doc 1 §6.3)."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

DSL_VERSION: Literal[1] = 1
DSL_FROZEN: Literal[True] = True

ScrollDirection = Literal["up", "down", "left", "right"]
GateKind = Literal["G1", "G2", "G3", "G4", "G5"]
FsOperation = Literal["move", "copy", "delete", "scan"]


class ActionBase(BaseModel):
    """Base class for all Action DSL verbs."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class ClickAction(ActionBase):
    verb: Literal["click"] = "click"
    n: int = Field(ge=1, description="1-based element ID from compact state")


class TypeAction(ActionBase):
    verb: Literal["type"] = "type"
    n: int = Field(ge=1, description="1-based element ID from compact state")
    text: str = Field(description="Literal text or $param reference")
    clear: bool = Field(default=False, description="Clear existing field value first")
    press_enter: bool = Field(default=False, description="Press Enter after typing")


class SelectAction(ActionBase):
    verb: Literal["select"] = "select"
    n: int = Field(ge=1, description="1-based element ID from compact state")
    option: str = Field(min_length=1, description="Option text or value to choose")


class PressAction(ActionBase):
    verb: Literal["press"] = "press"
    key: str = Field(min_length=1, description="Key combination, e.g. ctrl+s, enter")


class ScrollAction(ActionBase):
    verb: Literal["scroll"] = "scroll"
    direction: ScrollDirection = Field(default="down")
    amount: int = Field(default=1, ge=1, description="Scroll step count")


class ScrollIntoViewAction(ActionBase):
    """Additive v1.x verb (Doc 1 §6.3): scroll element n into view."""

    verb: Literal["scroll_into_view"] = "scroll_into_view"
    n: int = Field(ge=1, description="1-based element ID from compact state")


class NavigateAction(ActionBase):
    verb: Literal["navigate"] = "navigate"
    url: str = Field(min_length=1, description="Target destination address")


class LaunchAction(ActionBase):
    verb: Literal["launch"] = "launch"
    app: str = Field(min_length=1, description="Application identifier or executable name")
    args: tuple[str, ...] = Field(default_factory=tuple)


class ReadAction(ActionBase):
    verb: Literal["read"] = "read"
    n: int = Field(ge=1, description="1-based element ID to inspect")


class WaitUntilAction(ActionBase):
    verb: Literal["wait_until"] = "wait_until"
    condition: str = Field(min_length=1, description="Expected state condition expression")
    timeout_s: float = Field(default=10.0, gt=0.0, description="Maximum wait time in seconds")


class ScreenshotAction(ActionBase):
    verb: Literal["screenshot"] = "screenshot"
    note: str = Field(default="", description="Audit annotation for the capture")
    region: tuple[int, int, int, int] | None = Field(
        default=None,
        description="Optional crop region (x, y, width, height) in CSS pixels",
    )

    @field_validator("region")
    @classmethod
    def _validate_region(
        cls,
        value: tuple[int, int, int, int] | None,
    ) -> tuple[int, int, int, int] | None:
        if value is None:
            return None
        x, y, width, height = value
        if x < 0 or y < 0 or width <= 0 or height <= 0:
            raise ValueError("region must be (x>=0, y>=0, width>0, height>0)")
        return value


class AskUserAction(ActionBase):
    verb: Literal["ask_user"] = "ask_user"
    question: str = Field(min_length=1, description="Question text shown to operator")
    options: tuple[str, ...] = Field(default_factory=tuple)


class HitlGateAction(ActionBase):
    verb: Literal["hitl_gate"] = "hitl_gate"
    kind: GateKind = Field(description="Gate type G1..G5")
    manifest: dict[str, Any] | str | None = Field(default=None)


class FsAction(ActionBase):
    verb: Literal["fs"] = "fs"
    op: FsOperation = Field(description="move, copy, delete, or scan")
    src: str | None = Field(default=None)
    dst: str | None = Field(default=None)
    path: str | None = Field(default=None)
    max_depth: int = Field(default=2, ge=0)


class DoneAction(ActionBase):
    verb: Literal["done"] = "done"
    summary: str = Field(default="", description="Completion summary statement")


class FailAction(ActionBase):
    verb: Literal["fail"] = "fail"
    reason: str = Field(min_length=1, description="Failure diagnostic message")


Action = Annotated[
    ClickAction
    | TypeAction
    | SelectAction
    | PressAction
    | ScrollAction
    | ScrollIntoViewAction
    | NavigateAction
    | LaunchAction
    | ReadAction
    | WaitUntilAction
    | ScreenshotAction
    | AskUserAction
    | HitlGateAction
    | FsAction
    | DoneAction
    | FailAction,
    Field(discriminator="verb"),
]

V1_VERB_NAMES: frozenset[str] = frozenset(
    {
        "click",
        "type",
        "select",
        "press",
        "scroll",
        "navigate",
        "launch",
        "read",
        "wait_until",
        "screenshot",
        "ask_user",
        "hitl_gate",
        "fs",
        "done",
        "fail",
    }
)

# Strictly additive post-freeze verbs (Doc 1 §6.3); V1_VERB_NAMES stays exact 15.
ADDITIVE_VERB_NAMES: frozenset[str] = frozenset({"scroll_into_view"})
ALL_VERB_NAMES: frozenset[str] = V1_VERB_NAMES | ADDITIVE_VERB_NAMES


class ResultEnvelope(BaseModel):
    """Standardized result returned by every action execution."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action_id: str = Field(min_length=1)
    verb: str = Field(min_length=1)
    success: bool
    output: Any = None
    error: str | None = None
    latency_ms: float = Field(ge=0.0)
    artifacts: dict[str, str] = Field(default_factory=dict)