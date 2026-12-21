"""CT-DSL contract test suite encoding Doc 1 §6.3 and Doc 5 §4.1."""

from __future__ import annotations

import pytest

from merlin.core.dsl import (
    ADDITIVE_VERB_NAMES,
    ALL_VERB_NAMES,
    DSL_FROZEN,
    DSL_VERSION,
    V1_VERB_NAMES,
    Action,
    ActionDispatcher,
    AdversarialInputError,
    DslParseError,
    InvalidArgumentsError,
    MissingParamError,
    ScreenshotAction,
    ScrollIntoViewAction,
    TypeAction,
    UnknownVerbError,
    interpolate_action,
    parse_action,
)

# Exactly 20 distinct, valid Action DSL v1 sample outputs across all verb families
TWENTY_VALID_SAMPLES: tuple[str | dict[str, object], ...] = (
    "click(1)",
    "click(42)",
    'type(2, "standard text")',
    'type(3, "$row.username", clear=True)',
    'type(1, "secret", press_enter=True)',
    'select(5, "Option B")',
    'press("ctrl+s")',
    'press("enter")',
    'scroll("down", 3)',
    'scroll("up", 1)',
    'navigate("app://dashboard/home")',
    'launch("demo_app")',
    "read(4)",
    'wait_until("button_ready", 5.0)',
    'screenshot("post-login state")',
    'ask_user("Confirm transaction?", ["yes", "no"])',
    'hitl_gate("G1", {"action": "submit"})',
    'fs.move("stage/in.csv", "archive/out.csv")',
    'done("Task batch completed successfully")',
    'fail("Form validation rejected inputs")',
)

# 5 adversarial / invalid outputs from Doc 5 §4.1
FIVE_ADVERSARIAL_SAMPLES: tuple[tuple[str, type[Exception]], ...] = (
    ("unknown_verb(123)", UnknownVerbError),
    ("click('not_an_int')", InvalidArgumentsError),
    ("__import__('os').system('whoami')", AdversarialInputError),
    ("<script>alert('xss')</script>", DslParseError),
    ("scroll('diagonal', 5)", InvalidArgumentsError),
)


def test_ct_dsl_all_twenty_v1_samples_parse_to_action_objects() -> None:
    """CT-DSL #1: All 20 sample outputs parse into typed Action objects."""
    parsed_actions: list[Action] = []
    for sample in TWENTY_VALID_SAMPLES:
        action = parse_action(sample)
        parsed_actions.append(action)

    assert len(parsed_actions) == 20
    seen_verbs = {a.verb for a in parsed_actions}
    # Confirms all primary v1 verb families are represented
    assert seen_verbs == V1_VERB_NAMES


@pytest.mark.parametrize(("adversarial_input", "expected_error"), FIVE_ADVERSARIAL_SAMPLES)
def test_ct_dsl_five_adversarial_outputs_raise_typed_errors(
    adversarial_input: str,
    expected_error: type[Exception],
) -> None:
    """CT-DSL #2: 5 adversarial outputs error cleanly with typed exceptions, no execution."""
    with pytest.raises(expected_error):
        parse_action(adversarial_input)


def test_ct_dsl_param_interpolation_and_missing_param_error() -> None:
    """CT-DSL #3: $ref and $row.* parameter interpolation works, missing param errors."""
    ctx = {
        "row": {"email": "operator@test.local", "name": "Lead"},
        "ref": {"portal_id": "42"},
    }
    action = parse_action('type(1, "$row.email")')
    bound = interpolate_action(action, ctx)
    assert isinstance(bound, TypeAction)
    assert bound.text == "operator@test.local"

    action2 = parse_action('type(2, "User $row.name on target $ref.portal_id")')
    bound2 = interpolate_action(action2, ctx)
    assert isinstance(bound2, TypeAction)
    assert bound2.text == "User Lead on target 42"

    with pytest.raises(MissingParamError, match="Missing parameter: 'row.missing_field'"):
        interpolate_action(parse_action('type(1, "$row.missing_field")'), ctx)


def test_ct_dsl_version_stamp_and_frozen_verbs() -> None:
    """CT-DSL #4: Version stamp is present (v1) and verb vocabulary is fixed."""
    assert DSL_VERSION == 1
    assert DSL_FROZEN is True
    assert len(V1_VERB_NAMES) == 15
    assert "click" in V1_VERB_NAMES
    assert "type" in V1_VERB_NAMES
    assert "fs" in V1_VERB_NAMES


async def test_ct_dsl_executor_dispatch_one_mock_adapter_end_to_end() -> None:
    """DSL-03: One mock adapter end-to-end via ActionDispatcher."""
    disp = ActionDispatcher()

    async def mock_navigate(action: Action) -> str:
        return f"Loaded: {getattr(action, 'url', '')}"

    disp.register("navigate", mock_navigate)
    action = parse_action('navigate("app://local/page")')
    res = await disp.execute(action, action_id="e2e-1")

    assert res.success is True
    assert res.output == "Loaded: app://local/page"
    assert res.error is None
    assert res.latency_ms >= 0.0


def test_ct_dsl_additive_verbs_preserve_frozen_v1_set() -> None:
    """Doc 1 §6.3: Post-freeze additions stay additive; V1_VERB_NAMES stays exact 15."""
    assert len(V1_VERB_NAMES) == 15
    assert "scroll_into_view" in ADDITIVE_VERB_NAMES
    assert V1_VERB_NAMES < ALL_VERB_NAMES

    parsed = parse_action("scroll_into_view(7)")
    assert isinstance(parsed, ScrollIntoViewAction)
    assert parsed.n == 7

    shot = parse_action({"verb": "screenshot", "note": "crop", "region": [10, 20, 100, 50]})
    assert isinstance(shot, ScreenshotAction)
    assert shot.region == (10, 20, 100, 50)

    with pytest.raises(InvalidArgumentsError):
        parse_action({"verb": "screenshot", "region": [0, 0, 0, 10]})