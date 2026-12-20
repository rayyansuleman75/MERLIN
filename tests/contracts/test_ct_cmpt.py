"""CT-CMPT contract suite encoding Doc 1 §6.2 and Doc 5 §4.1."""

from __future__ import annotations

from merlin.core.compact import (
    CompactPageState,
    ElementRecord,
    count_tokens,
    render_compact_state,
)

EXPECTED_SPEC_TEXT = "\n".join(
    [
        '[PAGE] title="Payment Portal" url="https://portal.example/pay" mode=dom',
        '[1] input "Account Number" value="" required',
        '[2] select "Bank" options=[HBL, Meezan, UBL]',
        '[3] input "Amount (PKR)" value=""',
        '[4] button "Submit" enabled',
        '[5] button "Cancel" enabled',
        '[windows] footer: "Session expires in 12:41"',
    ]
)


def _spec_fixture() -> CompactPageState:
    return CompactPageState(
        title="Payment Portal",
        url="https://portal.example/pay",
        mode="dom",
        elements=(
            ElementRecord(role="input", label="Account Number", value="", required=True),
            ElementRecord(role="select", label="Bank", options=("HBL", "Meezan", "UBL")),
            ElementRecord(role="input", label="Amount (PKR)", value=""),
            ElementRecord(role="button", label="Submit", enabled=True),
            ElementRecord(role="button", label="Cancel", enabled=True),
        ),
        window_metadata=(("footer", "Session expires in 12:41"),),
    )


def test_ct_cmpt_renders_doc1_spec_format_byte_for_byte() -> None:
    """CT-CMPT #1: Render of spec fixture matches Doc 1 §6.2 byte-for-byte."""
    rendered = render_compact_state(_spec_fixture())
    assert rendered.text == EXPECTED_SPEC_TEXT
    assert rendered.retained_count == 5
    assert rendered.truncated is False


def test_ct_cmpt_hard_cap_interactive_first_and_retains_timer_metadata() -> None:
    """CT-CMPT #2: Hard cap enforced, interactive-first truncation, session timer survives."""
    decorative = tuple(
        ElementRecord(
            role="text",
            label=f"Decorative banner copy paragraph number {i} for layout fill",
            interactive=False,
        )
        for i in range(40)
    )
    interactive = tuple(
        ElementRecord(
            role="button",
            label=f"Action Button Number {i:03d} With Descriptive Label Text",
            interactive=True,
            bounds=(10, 50 + i * 20, 200, 68 + i * 20),
        )
        for i in range(500)
    )
    state = CompactPageState(
        title="Huge Form",
        url="https://portal.example/huge",
        mode="dom",
        elements=(*decorative, *interactive),
        window_metadata=(("footer", "Session expires in 12:41"),),
    )

    rendered = render_compact_state(state, max_tokens=6000)
    assert rendered.token_count <= 6000
    assert rendered.truncated is True
    assert '[windows] footer: "Session expires in 12:41"' in rendered.text
    # Every retained element must be interactive before any decorative node appears
    assert all(elem.interactive for elem in rendered.element_map.values())
    assert "Decorative banner" not in rendered.text


def test_ct_cmpt_numbering_stable_independent_of_walk_order() -> None:
    """CT-CMPT #3: Re-walk in scrambled order yields identical 1-based IDs."""
    e1 = ElementRecord(role="input", label="Email", value="", bounds=(20, 100, 300, 130))
    e2 = ElementRecord(role="input", label="Code", value="", bounds=(20, 150, 300, 180))
    e3 = ElementRecord(role="button", label="Verify", bounds=(20, 200, 120, 235))
    e4 = ElementRecord(role="text", label="Hint", interactive=False, bounds=(20, 250, 250, 270))

    walk_a = CompactPageState(title="Step", mode="dom", elements=(e1, e2, e3, e4))
    walk_b = CompactPageState(title="Step", mode="dom", elements=(e4, e3, e1, e2))

    res_a = render_compact_state(walk_a, stable_sort=True)
    res_b = render_compact_state(walk_b, stable_sort=True)
    assert res_a.text == res_b.text
    assert res_a.element_map == res_b.element_map


def test_ct_cmpt_token_counter_agrees_with_calibrated_baseline_within_10_pct() -> None:
    """CT-CMPT #4: Offline token counter stays within +/-10% of measured LLM prompt tokens."""
    elements = tuple(
        ElementRecord(
            role="input" if i % 3 == 0 else "button",
            label=f"Customer Field Or Action Control {i:02d}",
            value=f"sample-{i}" if i % 3 == 0 else None,
            required=(i % 6 == 0),
        )
        for i in range(40)
    )
    rendered = render_compact_state(
        CompactPageState(
            title="Calibration Page",
            url="https://portal.example/calibration",
            mode="dom",
            elements=elements,
            window_metadata=(("footer", "Session expires in 12:41"),),
        )
    )
    # Measured baselines via scripts/calibrate_tokens.py: groq-small=704, gemini-flash=795
    est = count_tokens(rendered.text)
    for measured in (704, 795):
        rel_err = abs(est - measured) / measured
        assert rel_err <= 0.10