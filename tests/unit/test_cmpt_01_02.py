"""Unit tests for CMPT-01/02 element rendering, masking, truncation, and ordering."""

from __future__ import annotations

from merlin.core.compact import (
    CompactPageState,
    ElementRecord,
    count_tokens,
    render_compact_state,
)


def test_password_values_are_masked_and_long_urls_truncated() -> None:
    long_url = "https://ads.example/click?" + ("x=12345&" * 40)
    state = CompactPageState(
        title="Login & Share",
        url="https://example.org/login",
        mode="dom",
        elements=(
            ElementRecord(role="input", label="Username", value="alice"),
            ElementRecord(
                role="input",
                label="Password",
                value="MyRealSecret123!",
                is_password=True,
            ),
            ElementRecord(role="link", label="Promo", value=long_url),
        ),
    )
    rendered = render_compact_state(state)
    assert "MyRealSecret123!" not in rendered.text
    assert 'value="***"' in rendered.text
    assert "..." in rendered.text
    assert len(long_url) > 200 and long_url not in rendered.text


def test_disabled_checked_and_expanded_flags_render_cleanly() -> None:
    state = CompactPageState(
        title="Controls",
        mode="uia",
        elements=(
            ElementRecord(role="button", label="Bold", checked=False),
            ElementRecord(role="button", label="Menu", expanded=True),
            ElementRecord(role="button", label="Save", enabled=False),
            ElementRecord(role="input", label="Search", value="test", enabled=False),
        ),
    )
    rendered = render_compact_state(state)
    lines = rendered.text.splitlines()
    assert lines[1] == '[1] button "Bold" unchecked'
    assert lines[2] == '[2] button "Menu" expanded'
    assert lines[3] == '[3] button "Save" disabled'
    assert lines[4] == '[4] input "Search" value="test" disabled'


def test_element_map_resolves_retained_ids_and_zero_token_empty() -> None:
    assert count_tokens("") == 0
    elem = ElementRecord(role="button", label="Go", patterns=("InvokePattern",))
    state = CompactPageState(title="App", mode="uia", elements=(elem,))
    rendered = render_compact_state(state)
    assert rendered.element_map[1] == elem
    assert rendered.element_map[1].patterns == ("InvokePattern",)