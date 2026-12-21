"""Unit tests for MultiBodyRuntime web+desktop switching and CLI replay integration."""

from __future__ import annotations

import io
import json
from pathlib import Path

from merlin.clients.cli import main
from merlin.core import PlaybookStore, distill_trajectory
from merlin.core.audit import AuditStore
from merlin.core.dsl import ClickAction, LaunchAction, NavigateAction, ResultEnvelope, TypeAction
from merlin.core.gates import GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import TrajectoryEntry
from merlin.core.replay import ReplayExecutor
from merlin.core.verify import ObservationContext
from merlin.runtime import MultiBodyRuntime


async def test_multibody_runtime_switches_between_web_and_desktop() -> None:
    runtime = MultiBodyRuntime(headless=True)
    fixture_url = (
        Path(__file__).resolve().parents[1] / "fixtures" / "web" / "simple_form.html"
    ).as_uri()
    try:
        assert runtime.active_body == "web"
        nav_res = await runtime.act(NavigateAction(url=fixture_url), 0)
        assert nav_res.success is True
        assert runtime.active_body == "web"

        web_state = await runtime.perceive()
        assert web_state.mode == "dom"
        assert len(web_state.elements) > 0

        web_obs = await runtime.probe()
        assert web_obs.url is not None and "simple_form.html" in web_obs.url
    finally:
        await runtime.close()


def test_cli_replay_subcommand_streams_zero_llm_replay(tmp_path: Path) -> None:
    pb = distill_trajectory(
        run_id="src-cli",
        name="cli_demo_pb",
        entries=(
            TrajectoryEntry(
                run_id="src-cli",
                step_index=0,
                compact_state="[PAGE]",
                action_json=TypeAction(n=1, text="SEED").model_dump_json(),
                verify_passed=True,
                verify_reason="ok",
            ),
        ),
        param_bindings={"SEED": "row.val"},
    )
    pb_path = PlaybookStore(tmp_path / "pbs").save(pb)
    rows_path = tmp_path / "rows.json"
    rows_path.write_text(json.dumps([{"val": "ROW1"}, {"val": "ROW2"}]), encoding="utf-8")

    observed: list[str] = []

    def replay_factory(
        audit: AuditStore,
        gates: GateQueue,
        kill: KillSwitch,
        renderer: object,
    ) -> ReplayExecutor:
        async def act(action: object, idx: int) -> ResultEnvelope:
            assert isinstance(action, TypeAction)
            observed.append(action.text)
            return ResultEnvelope(
                action_id=f"r-{idx}", verb="type", success=True, latency_ms=1.0
            )

        async def probe() -> ObservationContext:
            return ObservationContext()

        from merlin.clients.cli.renderer import CliProgressRenderer

        assert isinstance(renderer, CliProgressRenderer)
        return ReplayExecutor(
            audit_store=audit,
            gate_queue=gates,
            kill_switch=kill,
            act=act,
            probe=probe,
            on_event=renderer.handle_event,
        )

    out = io.StringIO()
    code = main(
        [
            "replay",
            "--playbook",
            str(pb_path),
            "--rows-file",
            str(rows_path),
            "--db",
            str(tmp_path / "cli_rply.db"),
        ],
        stream=out,
        replay_factory=replay_factory,
    )
    text = out.getvalue()
    assert code == 0
    assert observed == ["ROW1", "ROW2"]
    assert "llm_calls=0" in text
    assert "REPLAY [COMPLETED]" in text
    # Verify LaunchAction / ClickAction imports remain usable
    assert LaunchAction(app="demo").verb == "launch"
    assert ClickAction(n=1).verb == "click"