"""Unit/integration tests for CLI-04, POOL-10 burst drill, and non-GUI tool executors."""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from merlin.adapters.action.fsops import CollisionError
from merlin.adapters.tools.executors import (
    SearchBackendError,
    SearchFallbackError,
    ToolDependencyError,
    build_default_tool_executors,
    http_download,
    llm_summarize,
    pdf_extract,
    pptx_build,
    search_tavily,
    search_wikipedia,
    web_search,
    xls_read,
    xls_write,
)
from merlin.clients.cli import main as cli_main
from merlin.clients.cli.control import ControlSignalStore, apply_pending_kill_signal
from merlin.core.audit import AuditStore
from merlin.core.compact import CompactPageState, ElementRecord, RenderedCompactState
from merlin.core.dsl import Action, ClickAction, ResultEnvelope
from merlin.core.gates import GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore, KernelLoop, PlanStep, RunPlan
from merlin.core.planning.registry import load_tool_registry
from merlin.core.planning.scheduler import execute_dag_parallel
from merlin.core.planning.validator import DagNode, DagPlan
from merlin.pool import (
    CallLedger,
    DeterministicMockProvider,
    MockStep,
    ModelRouter,
    PoolConfig,
    ProviderConfig,
)


def _mock_router(db_path: Path, reply: str) -> ModelRouter:
    cfg = PoolConfig(
        role_to_tier={
            "decide": "small",
            "extract": "small",
            "compact": "small",
            "long_context": "large",
            "plan": "large",
            "replan": "large",
            "vision": "vision",
        },
        providers=(
            ProviderConfig(
                id="mock-small",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-s",
                tier="small",
                roles=("compact", "decide", "extract"),
                priority=1,
            ),
            ProviderConfig(
                id="mock-large",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-l",
                tier="large",
                roles=("plan", "replan", "long_context"),
                priority=1,
            ),
        ),
    )
    m_small = DeterministicMockProvider(
        [MockStep(content=reply)], provider_id="mock-small", model="mock-s"
    )
    m_large = DeterministicMockProvider(
        [MockStep(content=reply)], provider_id="mock-large", model="mock-l"
    )
    return ModelRouter(
        cfg,
        CallLedger(db_path),
        adapters={"mock-small": m_small, "mock-large": m_large},
    )


def test_cli04_status_kill_and_resume_commands(tmp_path: Path) -> None:
    import io

    db_path = tmp_path / "ctrl.db"
    missing_db = tmp_path / "absent.db"

    # Missing DB fails cleanly without creating phantom file
    assert cli_main(["status", "--db", str(missing_db)], stream=io.StringIO()) == 1
    assert not missing_db.exists()
    assert cli_main(["kill", "--db", str(missing_db)], stream=io.StringIO()) == 1
    assert not missing_db.exists()

    audit = AuditStore(db_path)
    ckpts = CheckpointStore(db_path)
    plan = RunPlan(
        plan_id="p-cli04",
        task_text="resumable job",
        steps=(
            PlanStep(step_index=0, description="s0", action=ClickAction(n=1)),
            PlanStep(step_index=1, description="s1", action=ClickAction(n=1)),
            PlanStep(step_index=2, description="s2", action=ClickAction(n=1)),
        ),
    )
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(plan.model_dump_json(), encoding="utf-8")

    audit.start_run(run_id="r-ctrl", task_text="resumable job", plan_json=plan.model_dump_json())
    ckpts.save(
        run_id="r-ctrl",
        last_verified_step_index=0,
        completed_steps=(0,),
        state="HALTED",
        reason="operator stop",
    )

    # Kill command writes durable cross-process signal
    kill_out = io.StringIO()
    assert (
        cli_main(
            ["kill", "--run-id", "r-ctrl", "--reason", "stop now", "--db", str(db_path)],
            stream=kill_out,
        )
        == 0
    )
    assert "KILL SIGNAL QUEUED" in kill_out.getvalue()

    status_out = io.StringIO()
    assert cli_main(["status", "--run-id", "r-ctrl", "--db", str(db_path)], stream=status_out) == 0
    assert "completed=[0]" in status_out.getvalue()
    assert "Kill Signal     : PENDING (stop now)" in status_out.getvalue()

    # Propagating kill signal marks KillSwitch and clears pending row
    ks = KillSwitch()
    assert apply_pending_kill_signal(db_path, "r-ctrl", ks) is True
    assert ks.is_triggered() is True
    assert ControlSignalStore(db_path).pending_kill("r-ctrl") is None

    # Resume skips step 0 and executes only steps 1 and 2
    executed: list[int] = []

    def _factory(
        a: AuditStore,
        g: GateQueue,
        c: CheckpointStore,
        k: KillSwitch,
        r: object,
    ) -> KernelLoop:
        _ = r

        async def _perceive() -> CompactPageState:
            return CompactPageState(
                title="T", mode="dom", elements=(ElementRecord(role="button", label="Go"),)
            )

        async def _decide(_s: PlanStep, _r: RenderedCompactState) -> Action:
            return ClickAction(n=1)

        async def _act(action: Action, idx: int) -> ResultEnvelope:
            executed.append(idx)
            return ResultEnvelope(
                action_id=f"res-{idx}", verb=action.verb, success=True, latency_ms=1.0
            )

        async def _probe() -> Any:
            from merlin.core.verify import ObservationContext

            return ObservationContext()

        return KernelLoop(
            audit_store=a,
            gate_queue=g,
            checkpoint_store=c,
            kill_switch=k,
            perceive=_perceive,
            decide=_decide,
            act=_act,
            probe=_probe,
        )

    res_out = io.StringIO()
    code = cli_main(
        [
            "resume",
            "--run-id",
            "r-ctrl",
            "--plan-file",
            str(plan_file),
            "--db",
            str(db_path),
        ],
        stream=res_out,
        kernel_factory=_factory,
    )
    assert code == 0
    assert executed == [1, 2]
    assert "REPORT [COMPLETED]" in res_out.getvalue()


def test_pool10_burst_drill_script_mock_zero_429(tmp_path: Path) -> None:
    out_file = tmp_path / "burst_evidence.json"
    db_file = tmp_path / "burst.db"
    proc = subprocess.run(
        [
            sys.executable,
            "scripts/pool_burst_drill.py",
            "--mode",
            "mock",
            "--calls",
            "20",
            "--db",
            str(db_file),
            "--out",
            str(out_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report = json.loads(out_file.read_text(encoding="utf-8"))
    assert report["succeeded"] == 20
    assert report["unhandled_429"] == 0
    assert report["total_cost_usd"] == 0.0


async def test_tools_executors_and_parallel_scheduler_integration(tmp_path: Path) -> None:
    # http.download rejects non-http scheme & auto-renames collisions
    with pytest.raises(ValueError, match="http/https"):
        await http_download("file:///etc/passwd", tmp_path / "x.txt")

    def _dl_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"hello-world")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_dl_handler)) as client:
        d1 = await http_download("https://example.local/a.txt", tmp_path / "a.txt", client=client)
        d2 = await http_download("https://example.local/a.txt", tmp_path / "a.txt", client=client)
    assert Path(d1["path"]).name == "a.txt"
    assert Path(d2["path"]).name == "a_1.txt"
    assert d1["size_bytes"] == 11

    # web.search + llm.summarize + csv xls.write/read
    async def _fake_search(q: str, limit: int) -> list[dict[str, str]]:
        return [{"title": f"Hit {q}", "url": "https://example.local", "snippet": "ok"}][:limit]

    hits = await web_search("merlin", limit=3, search_fn=_fake_search)
    assert len(hits) == 1

    async def _fake_rank_search(_q: str, _limit: int) -> list[dict[str, str]]:
        return [
            {"title": "Primary", "url": "https://primary.test/a", "snippet": "1"},
            {"title": "Spam News", "url": "https://bestnews.test/page/2/", "snippet": "2"},
            {"title": "Docs Sub", "url": "https://docs.target.org/guide", "snippet": "3"},
        ]

    # Generic words must not override relevance ranking; page>=2 is still demoted.
    generic_hits = await web_search("best news", limit=3, search_fn=_fake_rank_search)
    assert [h["url"] for h in generic_hits] == [
        "https://primary.test/a",
        "https://docs.target.org/guide",
        "https://bestnews.test/page/2/",
    ]
    # Explicit dotted domain in query promotes exact host or subdomain match.
    host_hits = await web_search("target.org guide", limit=3, search_fn=_fake_rank_search)
    assert host_hits[0]["url"] == "https://docs.target.org/guide"

    router = _mock_router(tmp_path / "sum.db", "Short summary.")
    summary = await llm_summarize(router, "Long input text")
    assert summary == "Short summary."
    assert router.ledger.total_cost_usd() == 0.0

    csv_path = tmp_path / "data.csv"
    xls_write(csv_path, [{"name": "Alice", "score": "10"}])
    assert xls_read(csv_path) == [{"name": "Alice", "score": "10"}]

    # pypdf is declared in pyproject.toml: verify real PDF extraction end-to-end
    stream = b"BT /F1 12 Tf 72 720 Td (MERLIN PDF OK) Tj ET"
    pdf_objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n"
        ),
        (
            f"4 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream\nendobj\n"
        ),
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    pdf_buf = bytearray(b"%PDF-1.4\n")
    pdf_offs = [0]
    for obj in pdf_objs:
        pdf_offs.append(len(pdf_buf))
        pdf_buf.extend(obj)
    xref_pos = len(pdf_buf)
    pdf_buf.extend(f"xref\n0 {len(pdf_offs)}\n".encode("ascii"))
    pdf_buf.extend(b"0000000000 65535 f \n")
    for off in pdf_offs[1:]:
        pdf_buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    pdf_buf.extend(
        (
            f"trailer\n<< /Size {len(pdf_offs)} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    dummy_pdf = tmp_path / "sample.pdf"
    dummy_pdf.write_bytes(bytes(pdf_buf))
    assert "MERLIN PDF OK" in pdf_extract(dummy_pdf)
    with contextlib.suppress(ToolDependencyError):
        pptx_build({"title": "Deck", "slides": []}, tmp_path / "deck.pptx")

    # Parallel DAG execution through build_default_tool_executors
    notified: list[tuple[str, str]] = []

    def _record_notify(user: str, text: str) -> bool:
        notified.append((user, text))
        return True

    executors = build_default_tool_executors(
        router=router,
        search_fn=_fake_search,
        notify_fn=_record_notify,
    )
    reg = load_tool_registry()
    dag = DagPlan(
        task="search and notify",
        nodes=(
            DagNode(id="s1", tool="web.search", args={"query": "a"}, output="o1"),
            DagNode(id="s2", tool="web.search", args={"query": "b"}, output="o2"),
            DagNode(
                id="n1",
                tool="notify",
                args={"user": "op", "text": "done"},
                after=("s1", "s2"),
            ),
        ),
    )
    rep = await execute_dag_parallel(
        dag,
        reg,
        lambda node, args: executors[node.tool](args),
        max_concurrency=2,
    )
    assert len(rep.outcomes) == 3
    assert notified == [("op", "done")]


async def test_tavily_wikipedia_search_grounding_collision_and_notify(tmp_path: Path) -> None:
    seen_auth: list[str] = []

    def _tavily_ok(req: httpx.Request) -> httpx.Response:
        seen_auth.append(req.headers.get("authorization", ""))
        body = json.loads(req.content.decode("utf-8"))
        assert body["search_depth"] == "basic"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Result 1",
                        "url": "https://example.org/1",
                        "content": "Exact snippet fact.",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_tavily_ok)) as client:
        hits = await search_tavily("merlin", 3, api_key="tvly-test", client=client)
    assert seen_auth == ["Bearer tvly-test"]
    assert hits == [
        {
            "title": "Result 1",
            "url": "https://example.org/1",
            "snippet": "Exact snippet fact.",
            "source": "tavily",
        }
    ]

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(401))
    ) as client:
        with pytest.raises(SearchBackendError, match="401"):
            await search_tavily("merlin", 2, api_key="bad", client=client)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(429))
    ) as client:
        with pytest.raises(SearchFallbackError, match="429"):
            await search_tavily("merlin", 2, api_key="tvly-test", client=client)

    def _wiki_ok(req: httpx.Request) -> httpx.Response:
        assert "MERLIN-Agent" in req.headers.get("user-agent", "")
        return httpx.Response(
            200,
            json={
                "query": {
                    "search": [
                        {
                            "title": "Solo Leveling",
                            "pageid": 12345,
                            "snippet": "<span class='searchmatch'>Web novel</span> &amp; manhwa.",
                        }
                    ]
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_wiki_ok)) as client:
        whits = await search_wikipedia("Solo Leveling", 2, client=client)
    assert whits == [
        {
            "title": "Solo Leveling",
            "url": "https://en.wikipedia.org/?curid=12345",
            "snippet": "Web novel & manhwa.",
            "source": "wikipedia",
        }
    ]

    # Empty container inputs refused before touching ModelRouter
    router = _mock_router(tmp_path / "ground.db", "Grounded summary.")
    execs = build_default_tool_executors(router=router, collision_policy="auto_rename")
    with pytest.raises(ValueError, match="empty input"):
        await execs["llm.summarize"]({"text": []})
    with pytest.raises(ValueError, match="empty input"):
        await execs["llm.summarize"]({"text": "{}"})
    with pytest.raises(ValueError, match="empty input"):
        await llm_summarize(router, "   ")

    # notify refuses to fake success when notify_fn is absent
    with pytest.raises(RuntimeError, match="notify_fn is None"):
        await execs["notify"]({"user": "op", "text": "hi"})

    # collision='ask' overrides default auto_rename and raises on existing destination
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("a", encoding="utf-8")
    dst.write_text("b", encoding="utf-8")
    with pytest.raises(CollisionError):
        await execs["fs.copy"]({"src": str(src), "dst": str(dst), "collision": "ask"})


async def test_xls_write_extracts_prose_with_fenced_or_unfenced_json(tmp_path: Path) -> None:
    execs = build_default_tool_executors()

    fenced_prose = (
        "Only 12 shoes found.\n\n"
        '```json\n[{"name": "Bata - Men", "price": "Rs.699.00"}]\n```\n'
        "End of list."
    )
    out1 = tmp_path / "fenced.csv"
    await execs["xls.write"]({"file_path": str(out1), "rows": fenced_prose})
    assert "Bata - Men,Rs.699.00" in out1.read_text(encoding="utf-8-sig")

    unfenced_prose = (
        "Note [1]: fewer than 25 items.\n\n"
        '[{"name": "Northstar - Men", "price": "Rs.2,449.00"}]'
    )
    out2 = tmp_path / "unfenced.csv"
    await execs["xls.write"]({"file_path": str(out2), "rows": unfenced_prose})
    assert "Northstar - Men" in out2.read_text(encoding="utf-8-sig")

    with pytest.raises(ValueError, match="valid JSON list"):
        await execs["xls.write"](
            {"file_path": str(tmp_path / "bad.csv"), "rows": 'Broken: [{"name": "Cut'}
        )


async def test_router_missing_role_raises_key_error_without_fallback(tmp_path: Path) -> None:
    cfg = PoolConfig.model_construct(
        role_to_tier={"decide": "small", "plan": "large"},
        providers=(
            ProviderConfig(
                id="mock-large",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-l",
                tier="large",
                roles=("long_context", "plan"),
                priority=1,
            ),
        ),
    )
    mock = DeterministicMockProvider(
        [MockStep(content="ok")], provider_id="mock-large", model="mock-l"
    )
    router = ModelRouter(
        cfg, CallLedger(tmp_path / "missing_role.db"), adapters={"mock-large": mock}
    )
    with pytest.raises(KeyError, match="long_context"):
        await llm_summarize(router, "Dense catalog text")


def test_cli_resume_without_kernel_factory_wires_default_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from io import StringIO
    from types import SimpleNamespace

    from merlin.core.loop import RunReport

    db_path = tmp_path / "resume_default.db"
    AuditStore(db_path)
    plan_file = tmp_path / "resume_plan.json"
    plan_file.write_text(
        RunPlan(plan_id="p-res", task_text="resume without factory", steps=()).model_dump_json(),
        encoding="utf-8",
    )

    cfg = PoolConfig(
        role_to_tier={
            "decide": "small",
            "extract": "small",
            "compact": "small",
            "long_context": "large",
            "plan": "large",
            "replan": "large",
            "vision": "vision",
        },
        providers=(
            ProviderConfig(
                id="mock-small",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-s",
                tier="small",
                roles=("compact", "decide", "extract"),
                priority=1,
            ),
            ProviderConfig(
                id="mock-large",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-l",
                tier="large",
                roles=("long_context", "plan", "replan"),
                priority=1,
            ),
        ),
    )

    state = {"built": 0, "closed": False}

    class _DummyRuntime:
        async def perceive(self) -> CompactPageState:
            return CompactPageState(title="t", url="https://example.com", mode="dom")

        async def decide(self, _s: PlanStep, _r: RenderedCompactState) -> Action:
            return ClickAction(n=1)

        async def act(self, _a: Action, _i: int) -> ResultEnvelope:
            return ResultEnvelope(action_id="a", verb="click", success=True, latency_ms=1.0)

        async def probe(self) -> Any:
            return None

        async def capture_gate_screenshot(self, _r: str, _s: int, _k: str) -> str | None:
            return None

        async def close(self) -> None:
            state["closed"] = True

    def _fake_build_live_runtime(**_kwargs: Any) -> Any:
        state["built"] += 1
        return SimpleNamespace(runtime=_DummyRuntime())

    async def _fake_resume_plan(self: KernelLoop, *, run_id: str, plan: RunPlan) -> RunReport:
        return RunReport(
            run_id=run_id,
            task_text=plan.task_text,
            status="COMPLETED",
            steps_total=0,
            steps_completed=0,
            steps_failed=0,
            last_verified_step_index=None,
            checkpoint_saved=True,
            summary="resumed via default factory",
            trajectory_count=0,
            duration_ms=1.0,
        )

    monkeypatch.setattr("merlin.clients.cli.app.load_pool_config", lambda: cfg)
    monkeypatch.setattr("merlin.clients.cli.app.build_live_runtime", _fake_build_live_runtime)
    monkeypatch.setattr("merlin.clients.cli.app.KernelLoop.resume_plan", _fake_resume_plan)

    out = StringIO()
    code = cli_main(
        [
            "resume",
            "--run-id",
            "r-default",
            "--plan-file",
            str(plan_file),
            "--db",
            str(db_path),
        ],
        stream=out,
        input_fn=lambda _p: "",
    )
    assert code == 0
    assert state["built"] == 1
    assert state["closed"] is True
    assert "No runtime adapter factory wired" not in out.getvalue()
    assert "REPORT [COMPLETED]" in out.getvalue()