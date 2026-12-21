# MERLIN — Project Mind (Single-File AI & Team Context Handoff)

> **Last updated:** 2026-12-21 (PKT)
> **Canonical repo:** `https://github.com/rayyansuleman75/MERLIN` (Public, `SHA-1`, `protect-main` Ruleset)
> **Last verified commit on `main`:** `5ff84da` (`Merge pull request #13`) + **PR #14 (`GM-1` closeout, 90/90 tests, 76 mypy files)**
> **Active phase:** **Phase 1 (`GM-1` Walking Skeleton) COMPLETE** (`dsl-v1-freeze` tag); next entry = **Phase 2 (`GM-2` Breadth & Gates)**.
> **Purpose:** Authoritative living context file. Any new AI or contributor reads this file first, and updates it at **each phase gate (`GM-x`)** or before a long break.
> **Security rule:** Never place API keys, `.env` values, passwords, private emails, share slugs, or raw ad-tracking URLs in this file.

---

## 1. Working Rules (Mandatory for Any AI Helping on MERLIN)

1. **Never blindly agree.** Challenge wrong assumptions, non-standard designs, or scope violations directly.
2. **Never guess or assume done.** Require terminal output (`git log`, `pytest`, `ruff`, `mypy`, CI status) before marking anything passed/merged.
3. **Diagnose to 100% certainty before editing.** Expose real tracebacks (never swallow exceptions silently) and apply future-proof fixes, not quick patches.
4. **No hardcoding.** Zero target app names/URLs in `merlin/core/` (`INV-5`). Zero hardcoded provider/model IDs or secrets in runtime code or scripts (read from `providers.yaml` tiers/roles + `.env`). Static fixtures in `tests/` are intentional for offline CI.
5. **Code edits:** Use exact `FIND` / `REPLACE` blocks for targeted edits; explicitly say **`CLEAR ALL CONTENT`** only when replacing an entire file.
6. **Environment assumptions:** Developer uses **VSCode + PowerShell 5.1** on Windows 11.
   - Avoid `&&` (invalid in PS 5.1) and avoid `Set-Content -Encoding utf8` (adds UTF-8 BOM — create files in VSCode UTF-8 no-BOM).
   - Wrap Git commit messages containing `$` in **single quotes `'...'`** so PowerShell does not expand `$0` as a variable.
   - Always use `[sys.executable, ...]` in Python subprocesses (never bare `'python'`).
   - Do **not** overwrite `$env:Path` inside an activated `.venv` shell.
   - Always pass `git --no-pager log ...` to avoid `less` pager traps.
   - Never run `git checkout main; git branch -d ...` until **after** clicking *Confirm merge* on GitHub.
7. **Reference-driven engineering (`ADR-007`):** Lock MERLIN's contract first. Install maintained libraries via lockfile (`pyproject.toml` + `environment.lock`). Study 2–3 permissive-license (`MIT`/`Apache-2.0`/`BSD`) repos only for edge-case patterns; never copy-paste random repo internals into MERLIN.
8. **GitHub Actions CI:** Public repo uses `windows-latest` (`fetch-depth: 0`) with **`actions/checkout@v7`** and **`actions/setup-python@v7`** (Node 24; `v4`/`v5` deprecated after Node 20 removal in Sep 2026). Every PR runs secrets check + `ruff` + `mypy --strict` + `pytest` + `smoke_test.py --ci` + `kernel_changelog.py`.

---

## 2. Project Identity, Architecture & Planning Suite

**MERLIN** is a **supervised, local-first automation agent for web and Windows desktop tasks** with blocking human-in-the-loop (HITL) safety gates and zero-LLM deterministic playbook replay at **`$0.00` runtime cost**.

- **Do NOT call MERLIN "autonomous".** Doc 1 §1 explicitly defines it as a **supervised executor** — humans keep the signature on irreversible actions.
- **Canonical naming:** `MERLIN`, Python package `merlin/`, quarantine dir `.merlin_trash` (replaces older working name `FOREMEN` / `foremen/` / `.foremen_trash` inside Docs 1–5).
- **Planning suite (external PDFs, not committed to repo):**
  - Doc 1: *Project Specification & Architecture* (`FS-1..20`, `NFR-1..11`, §6 contracts, `R1–R15`) — **wins on contract conflicts**
  - Doc 2: *Development Roadmap & Milestone Specs* (Phases 0–6, `M0.1–M6.4`, `GM-0..GM-6`, §7 Change Protocol, §8 Buffer/Scope Ladder) — **wins on sequence/gates**
  - Doc 3: *Granular Implementation Spec & Atomic WBS* (29 modules: 28 in §2 + `OCRV` in §5.3)
  - Doc 4: *SRS* (`FYP-FRMN-SRS-001`, IEEE 830/29148 — 84 FRs, 11 NFRs, SFR/SEC/QUA/DAT, ethical exclusions)
  - Doc 5: *V&V and Quality/Acceptance Criteria* (`INV-1..8`, `CT-*`, `GM-*` checklists, `AC-1..14`, `S1–S4`)
  - Plus: Proposal (Oct 2026, BSSE CECOS University Peshawar, team Rayyan Suleman / M. Naveed / Aiman Khalid, supervisor Dr. Nazir Jan), Panel Issues (`PI-01..10`), Evidence Register (Step 0a), Competitive Gap Analysis (Step 2). *(Missing external docs if ever needed later: Step 0b, Step 0c, Step 1, Eval Plan, Kernel/DSL Component Spec.)*

### Ranked Design Principles (Doc 1 §2 — lower number wins)
1. **Safety over capability** (ungated features do not ship).
2. **Structure over pixels** (`DOM -> UIA -> Windows.Media.Ocr -> remote vision`).
3. **API over GUI** (file formats / CLI / endpoints before GUI automation).
4. **Amortization over repetition** (distill once -> deterministic zero-LLM replay).
5. **`$0.00` hard constraint** (no paid APIs, certs, cards, or tiers).
6. **Kernel blindness (`INV-5`)** (zero target names/URLs/app branches in `merlin/core/`).
7. **Measured, never claimed** (no naked adjectives like "reliable" without a number).

### Hard Platform & Ethical Exclusions (Doc 4 §5)
- Windows 10 (build 19045+) / Windows 11 only (no macOS/Linux).
- RAM budget (`NFR-4`): core process `<=300 MB`, browser-inclusive `<=1.8 GB`.
- **Forbidden:** CAPTCHA solving/auto-bypass (`G5` human handoff only), anti-bot evasion, locked sessions/secure desktop, UAC prompts, DRM surfaces, unattended irreversible transactions, multi-tenancy, model training/fine-tuning.

### 8 Golden Invariants (`INV-1..8`, Doc 5 §2 — breach = stop work)
| ID | Invariant | Status |
|---|---|---|
| `INV-1` | Irreversible actions without gate decision = `0` | **ACTIVE in `AuditStore` + `KernelLoop`** (`count_ungated_irreversible() == 0`; full `G1-G5` triggers in Phase 2) |
| `INV-2` | Literal user data in stored `playbooks/` = `0` | `.gitignore` + CI tracked-file block active; distiller check pending `DIST-03` |
| `INV-3` | Cost ledger total = `$0.00` | Enforced at Pydantic (`le=0.0`) + SQLite `CHECK (cost_usd = 0.0)` |
| `INV-4` | No gate times out into execution (indefinite block) | **ACTIVE in CI** (`CT-GATE`: `GateQueue.wait_for_decision` has no timeout) |
| `INV-5` | Kernel blindness (no target names/URLs in `merlin/core/`) | **ACTIVE in CI** (`tests/unit/test_inv5_kernel_blindness.py`) |
| `INV-6` | Append-only, tamper-evident hash-chained audit log | **ACTIVE in CI** (`CT-AUD`: SHA-256 chain + SQLite append-only triggers) |
| `INV-7` | Closed egress boundary (gate screenshots + tier-3 vision only) | Pending `OCRV`/`GATE` |
| `INV-8` | Pause on real user input `<=200 ms` during synthetic actuation | Pending `UIAA-02` |

---

## 3. Verified Local Environment & Tooling

- **Workspace:** `D:\FYP_Project` *(Note: an older unrelated `D:\FYP\MERLIN\` folder exists on disk — never confuse or mix them.)*
- **OS:** Windows 11 `10.0.26300.0` (26H2), **150% DPI scaling** (`BoundingRectangle = 1.5x LogicalSize`)
- **Python:** `3.12.10` in `.venv\` (`pyproject.toml` requires `>=3.11`; `environment.lock` pins exact versions incl. `playwright==1.66.1`, `pydantic==2.14.4`, `httpx>=0.28`, `pywinauto==0.6.9`, `pywin32==312`, `comtypes==1.5.0`, `PyYAML==6.0.5`, `python-dotenv==1.2.4`, `pytest==9.2.0`, `pytest-asyncio==1.5.0`, `ruff==0.17.8`, `mypy==2.5.0`, `types-PyYAML==6.0.12.20261217`)
- **Git / Node / Winget:** Git `2.56.1.windows.2`, Node `24.18.0`, Winget `1.30.320`, `gh` CLI not installed
- **Everything Search:** Everything `1.4.1.1032 (x64)` Standard (NOT Lite — Service PID in Session 0 + tray GUI PID in Session 1; `D:\` NTFS indexed) + `es.exe` `1.1.1.40` on User `PATH` (`C:\Users\UserDead\AppData\Local\Microsoft\WinGet\Packages\voidtools.Everything.Cli_Microsoft.Winget.Source_8wekyb3d8bbwe\es.exe`)
- **Secrets (`.env`, git-ignored):** `GROQ_API_KEY` (len 56), `GEMINI_API_KEY` (len 53), `OPENROUTER_API_KEY` (len 73) — all verified `SET`. `.env.example` stays blank in Git.
- **GitHub protections:** `protect-main` Ruleset active (PR required, `verify` check required, force-push/deletion blocked; approvals set to `0` while solo — raise to `1` when second reviewer active on `merlin/core/`).

---

## 4. Known Doc Contradictions & Open Decisions (Do Not Forget)

1. **`KRN-01` (CLOSED — `ADR-017`, `bd6d8f8`):** Locked on **hand-rolled Python `asyncio` state machine + SQLite checkpoints** (Proposal p. 9, Doc 1 `R6`, zero LangGraph CVE/RAM overhead, full control over `INV-1/4/6`). Note: `~200 lines` was only a size estimate, never a line limit.
2. **`G4` / `GATE-05` (DEFERRED to `GATE` / Phase 6):** Doc 4 marks `FR-GATE-04` (foreign-playbook approval) priority `Could`, Doc 3 schedules it in Phase 6, while Doc 2 `M2.2` says "all five gates G1-G5". Resolve cleanly when building `GATE` (likely `G1, G2, G3, G5` at `GM-2`).
3. **Remote client transport (`GATE-06`, DEFERRED to Phase 5):** Proposal uses Capacitor + Supabase Realtime (no cloud auth); Docs 1-5 use Supabase Auth + FCM + `localhost` WS (`EI-CM-3` forbids remote kernel exposure in v1). Unify behind one transport interface in `GATE-06` and align outbound gate screenshots with `EI-CM-2`/`INV-7`.
4. **`DIST-05 <-> RPLY-01` cycle & `M1.5` clash (`ADR-004`):** Fixed by building `RPLY-01` against a static fixture playbook *before* `DIST-05`, and shipping a minimal pilot distill/replay slice inside Phase 1 (`GM-1`) before hardening in Phase 3 (`GM-3`).
5. **Gap Analysis errors (external PDFs):** Claims *"Claude is also our own planning model"* (violates `$0.00` — ignore!); maps `P1`/`P5`/`P7` to wrong SRS IDs (`FR-PLN-01`, `FR-AUD-01`, `FR-PB-07`) and cites missing Step 0c IDs (`NFR-PRV-01`, `FR-SCP-01`).
6. **Other minor doc drifts:** `FS-19` puts Dashboard in Phase 3 vs Doc 2/3 Phase 5; `NFR-11` (`10-20x` TAS) vs `AC-10` (`>=5x` accept / `>=10x` stretch); Proposal Ref [10] (IEEE TSE 2023) unverified (`THS-03`); `OCRV` absent from Doc 3 §2 table (present in §5.3); `BOOT-12` absent from Doc 3 §14; `FR-INT-02/03` (dashboard/mobile task submit) lack dedicated tasks in `DASH`/`MOB`; 3-way DB schema drift (Proposal ERD vs `FS-13` vs `MEM-01`).
7. **Live Dec 2026 LLM free-tier drift vs Doc 1 §6.9:**
   - **Groq** (`console.groq.com` verified 2026-12-20): Llama 3.1 8B / 3.3 70B retired from Free; **actual limits = `10 RPM / 100 RPD / 8K TPM / 200K TPD`** on `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, and `qwen/qwen3.8-27b` (all 3 are **reasoning models** — `max_tokens` includes reasoning tokens!).
   - **Google Gemini:** `gemini-2.5-flash` returns **`404`** for new keys; `gemini-3.6-flash` hit **`503 UNAVAILABLE`** under demand; **`gemini-3.5-flash-lite`** verified live `[PASS]`. Google sets quotas per-project in AI Studio.
   - **OpenRouter:** `:free` models capped at **`20 RPM / 50 RPD`** (without `$10` top-up; failed calls count).
   - **Cerebras:** Excluded from default config (switched Dec 2026 to `$5` 30-day credit requiring payment card).
   - **Mistral:** Deferred until verified in console (YAML-only addition later).
8. **Small technical debt items tracked honestly:**
   - `scripts/pool_discover.py` `--live-smoke` default still names `("groq-small", "gemini-flash")` (switch to tier-based selection when touched).
   - `merlin/adapters/action/cdp.py` `screenshot()` writes to relative `Path("screenshots")` with `abs(hash(...))` filename (tie to run-scoped `AUD-02` folder in Phase 2, plus add region crop `CDP-04`).
   - `merlin/adapters/action/uia_act.py` uses temporary `click_input`/`type_keys` fallbacks (replace with `GetLastInputInfo` idle guard `INV-8` + verified foreground + Unicode ladder in `UIAA-02`/`UIAA-03`).

---

## 5. Git & Pull Request History

| PR / Commit | Branch | Summary | Status |
|---|---|---|---|
| `034deec` | `main` | Initial repo scaffold, `pyproject.toml`, `environment.lock`, `smoke_test.py`, `ci.yml`, governance docs | **MERGED** |
| **PR #1** (`22b145c`) | `feat/BOOT-04-verify-ci` | Added `README.md`, proved PR template (`BOOT-01`) + green `windows-latest` CI (`BOOT-04`) | **MERGED** |
| **PR #2** (`dc2cb5d`) | `feat/BOOT-07-11-gm0-evidence` | All 5 `docs/evidence/GM0/` fieldwork files + `ADR-008`/`ADR-009` + `BOOT` certificate (**`GM-0` closed**) | **MERGED** |
| **PR #3** (`c005fad`) | `feat/POOL-01-provider-interface` | `LLMProvider` protocol, Pydantic models, strict YAML registry, `DeterministicMockProvider`, `ADR-010` | **MERGED** |
| **PR #4** (`957dc93`) | `feat/POOL-02-04-adapters-ledger` | `OpenAICompatAdapter`, `GeminiAdapter`, `CallLedger` (`$0.00` SQLite `CHECK`), zero-quota `discovery.py`, `pool_discover.py`, `ADR-011` | **MERGED** |
| **PR #5** (`735ee7e`) | `feat/POOL-05-08-router-buckets-json` | `AsyncProviderBucket`, `ModelRouter`, `structured.py`, `CT-POOL` (6 tests), `ADR-012`, SQLite `busy_timeout` + CI virtual clock fix | **MERGED** |
| **PR #6** (`ff50a4a`) | `feat/CMPT-01-02-compact-state` | `merlin/core/compact.py`, calibrated token counter (`+6.7%` Groq / `-5.5%` Gemini), `INV-5` CI gate, `CT-CMPT`, `AsyncHTTPTransport(retries=2)`, `ADR-013` | **MERGED** |
| **PR #7** (`0b3b2cb`) | `feat/DSL-01-04-action-dsl-v1` | `merlin/core/dsl/` (15 verbs, dual-mode JSON+call AST parser, `$param`/`$row.*`/`$ref` interpolation, `ActionDispatcher`), `CT-DSL`, `ADR-014` | **MERGED** |
| **PR #8** (`216e0de`) | `feat/DOM-CDP-web-body` | `dom.py` (PlaywrightManager + V8 JS walker piercing Shadow DOM & same-origin iframes + `data-merlin-id`), `cdp.py`, HTML fixtures, `CT-DOM`/`CT-CDP`, `ADR-015` | **MERGED (58/58)** |
| **PR #9** (`1054022`) | `feat/UIA-UIAA-desktop-body` | `uia.py` (`UiaDesktopManager`, `get_uia_pattern`), `uia_act.py` (pattern-first `Invoke`/`Toggle`/`ExpandCollapse`/`Value`), `CT-UIA`/`CT-UIAA`, `ADR-016` | **MERGED (62/62)** |
| **PR #10** (`69bf893`) | `feat/VER-GATE-AUD-safety-spine` | `verify.py` (`VER-01/02`), `gates.py` (`GATE-01`, `INV-4`), `audit.py` (`AUD-01/03`, `INV-1`, `INV-6`), `CT-VER/GATE/AUD`, `ADR-017/018` | **MERGED (68/68)** |
| **PR #11** (`bd6d8f8`) | `feat/KRN-02-05-kernel-loop` | `loop.py` (`KRN-02`, `CheckpointStore`), `kill_switch.py` (`RegisterHotKey` `Ctrl+Alt+F12`), `kernel_changelog.py` (`NFR-7`), `CT-KRN`, `ADR-019` | **MERGED (75/75)** |
| **PR #12** (`0ec0ace`) | `feat/PLN-01-03-grounded-planner` | `registry.json` (20 Doc 1 §6.4 tools), `registry.py`, `validator.py` (`graphlib`), `planner.py` (`OK`/`BLOCKED` + 1 repair retry), `CT-PLN`, `ADR-020` | **MERGED (82/82)** |
| **PR #13** (`5ff84da`) | `feat/CLI-01-02-terminal-client` | `merlin/clients/cli/` (`params.py`, `renderer.py`, `app.py`, `__main__.py`), `ModelRouter.ledger` property, `test_cli_01_02.py`, `ADR-021` | **MERGED (86/86)** |
| **PR #14** *(GM-1)* | `feat/RPLY-DIST-gm1-skeleton` | `playbook.py`, `distiller.py`, `replay.py`, `merlin/runtime.py`, CLI `replay`, `DSL_FROZEN=True`, `gm1_pilot_demo.py`, `GM1` capture, `ADR-022/023`, `PROJECT_MIND.md` | **GM-1 COMPLETE (90/90)** |

---

## 6. Complete Repository File Map & Responsibilities

### Root & CI/CD
- `pyproject.toml` — PEP 621 package (`merlin-agent`, `include = ["merlin*"]`), `ruff` (`E,F,I,UP,B,SIM`, len 100), `mypy` (`strict = true`, `ignore_missing_imports` for `pywinauto.*`), `pytest` (`asyncio_mode = "auto"`, `asyncio_default_fixture_loop_scope = "function"`).
- `environment.lock` — Exact frozen `.venv` dependencies (exclude-editable; regenerated with `sys.executable`).
- `.gitignore` — Excludes `.venv/`, `.env` (keeps `.env.example`), `playbooks/`, `.merlin_trash/`, `*.db`/`*.sqlite*`, `artifacts/`, `screenshots/`, `node_modules/`, caches.
- `.env.example` — Blank key template (`GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`, `MISTRAL_API_KEY`, `CEREBRAS_API_KEY`, runtime paths).
- `README.md` — Project summary, setup, verification commands, doc links.
- `.github/PULL_REQUEST_TEMPLATE.md` — Task ID, Done-When proof, checklist including `merlin/core/` second-reviewer / `INV-5` gate.
- `.github/workflows/ci.yml` — `windows-latest` (`fetch-depth: 0`), `permissions: contents: read`, blocks tracked `.env`/`playbooks/`/`.merlin_trash/`, installs from `environment.lock`, installs Chromium, runs `ruff`, `mypy`, `pytest -v`, `smoke_test.py --ci`, and `kernel_changelog.py` (`NFR-7`).

### Docs & Evidence (`docs/`)
- `docs/DECISIONS.md` — `ADR-001` through `ADR-021` + Module Completion Certificates table.
- `docs/RISKS.md` — Risk register `R1-R15` (seeded from Doc 1 §10).
- `docs/SECRETS_CONVENTIONS.md` — `.env`, DPAPI (`EI-SW-7`), git-ignored `playbooks/`, leak rotation rules.
- `docs/PROJECT_MIND.md` — This single-file AI handoff & living progress log.
- `docs/templates/{tree_quality_table.md, targets_one_pager.md, demo_runbook_template.md}` — Blank templates (keep clean!).
- `docs/evidence/GM0/everything_latency.md` — 5 timed `es.exe` queries on `D:\` (`98.9-251.1 ms`, median `165.5 ms`).
- `docs/evidence/GM0/tree_quality_table.md` — 11 real apps surveyed (`7` desktop + `4` web) via Accessibility Insights (web rows via Firefox/Gecko).
- `docs/evidence/GM0/pad_notes.md` — PAD 6-step Notepad flow, Run 1 `notepad.exe` launcher-stub crash, Run 2 silent `BOOT-`->`-----` corruption.
- `docs/evidence/GM0/omniparser_notes.md` — 6 screenshots on Colab T4 OmniParser V2.0 (`icon_detect_v3` + Florence-2), `0.91-5.58 s`, 37-267 elements, 4 runtime patches.
- `docs/evidence/GM0/targets_one_pager.md` — Locked `W1`/`W2`/`D1` targets (see Section 8).
- `docs/evidence/GM1/gm1_pilot_capture.txt` — Live `GM-1` terminal capture (Web + Windows 11 Notepad -> `G1` gate -> distill -> 0-LLM replay, `INV1=0`, `INV6=True`).
- `docs/evidence/GM2..GM6/.gitkeep` — Reserved for future phase gates.

### Core Kernel (`merlin/core/` — `INV-5` Enforced!)
- `merlin/core/__init__.py` — Re-exports `CMPT` public API.
- `merlin/core/compact.py` (`CMPT-01..02`) — `ElementRecord`, `CompactPageState`, `RenderedCompactState`, `count_tokens()` (`ceil(len/6)` alnum, `ceil(len/2)` punct), `render_header()`, `render_element_line()` (masks `is_password=True` as `"***"`, truncates values/labels at 120 chars, omits redundant `enabled` on fields with `value`/`options`/`required`), `render_window_metadata_lines()`, `render_compact_state()` (interactive-first `<=6000`-token cap, preserves `[windows]` metadata, optional `stable_sort` by bounds).
- `merlin/core/dsl/__init__.py` — Re-exports DSL v1 API.
- `merlin/core/dsl/models.py` (`DSL-01`) — `DSL_VERSION = 1`, `V1_VERB_NAMES` (15 verbs: `click`, `type`, `select`, `press`, `scroll`, `navigate`, `launch`, `read`, `wait_until`, `screenshot`, `ask_user`, `hitl_gate`, `fs` [`move`/`copy`/`delete`/`scan`], `done`, `fail`), Pydantic v2 discriminated union `Action`, `ResultEnvelope`.
- `merlin/core/dsl/parser.py` (`DSL-02`) — `parse_action()` accepting JSON/dict (flat or nested `args`, `fs.*` mapping) **and** call syntax via safe `ast.parse` (blocks `import`, `eval`, `exec`, `os.system`, `subprocess`, `shutil.rmtree`, `__import__`, `open`, `builtins`, `globals`, `locals`; **does NOT block `read`**!). Typed errors: `DslParseError`, `UnknownVerbError`, `InvalidArgumentsError`, `AdversarialInputError`.
- `merlin/core/dsl/interpolate.py` (`DSL-04`) — `interpolate_value()`, `interpolate_action()` resolving `$param`, `$row.*`, `$ref.*` (flat or nested dicts); raises `MissingParamError` if absent.
- `merlin/core/dsl/dispatch.py` (`DSL-03`) — `ActionDispatcher` (`register`, `has_handler`, `execute`) measuring latency and wrapping results/errors/artifacts in `ResultEnvelope`.
- `merlin/core/verify.py` (`VER-01..02`) — Discriminated `Postcondition` union (`url_contains`, `value_matches`, `element_state`, `file_exists`, chunked `hash`, `process_exit`), pure `evaluate_postcondition()`, async `poll_postcondition()` (`250 ms` @ `<=10 s`, injectable clock/sleeper).
- `merlin/core/gates.py` (`GATE-01`, `INV-4`) — `EvidencePack`, `GateRequest`, `GateDecision`, SQLite `gate_queue` (`GATE_WAIT`/`DECIDED`), `GateQueue.wait_for_decision()` (zero timeout parameter — blocks indefinitely).
- `merlin/core/audit.py` (`AUD-01, 03`, `INV-1`, `INV-6`) — `AuditStore` (`audit_runs`, `audit_steps`, `audit_gates`, `audit_llm_calls`), `BEGIN IMMEDIATE` SHA-256 `prev_hash`->`entry_hash` chain, SQLite `BEFORE UPDATE`/`DELETE` abort triggers, `verify_run_integrity()`, `count_ungated_irreversible()`.
- `merlin/core/kill_switch.py` (`KRN-04`, `R7`) — Thread-safe `KillSwitch` + `Win32HotkeyListener` (`RegisterHotKey` `Ctrl+Alt+F12`, `MOD_NOREPEAT`, AV-safe vs low-level hooks).
- `merlin/core/loop.py` (`KRN-02`, `CheckpointStore`) — `LEGAL_TRANSITIONS`, `KernelStateMachine`, `PlanStep`, `RunPlan`, `RunReport`, `TrajectoryEntry`, `CheckpointStore`, and `KernelLoop.execute_plan()` enforcing `GATE_WAIT`, retry `<=2`, kill-switch halts, and audit/trajectory recording.
- `merlin/core/planning/__init__.py` — Re-exports grounded planning API.
- `merlin/core/planning/registry.py` (`PLN-01`) — `ToolParamSpec`, `ToolSpec`, `ToolRegistry`, `load_tool_registry()`, `validate_tool_exists()` (`UnknownToolError`).
- `merlin/core/planning/validator.py` (`PLN-03`) — `DagNode`, `DagPlan`, `BlockedPlan`, `PlannerEnvelope`, `PlanValidationError`, stdlib `graphlib.TopologicalSorter` cycle check, `$output` ancestor resolution, param presence/type checks (incl. `bool` vs `int`), `topological_order()`.
- `merlin/core/planning/planner.py` (`PLN-02`) — `build_planner_messages()`, `plan_task()` on `large` tier with `OK`/`BLOCKED` output and 1 validation-repair retry (`FS-3`).
- `merlin/core/playbook.py` (`PlaybookV1`) — Schema v1 (`DSL_VERSION = 1`, `DSL_FROZEN = True` in `dsl/models.py`), `ElementFingerprint`, `PlaybookStore` (`playbooks/`).
- `merlin/core/distiller.py` (`DIST-01, 02`) — SQLite `TrajectoryStore` (`run_trajectories`) and `distill_trajectory()` parameterizing bound literals and preserving all gates verbatim.
- `merlin/core/replay.py` (`RPLY-01`) — Zero-LLM `ReplayExecutor` with `$row`/`$param` interpolation, active `poll_postcondition` verification, blocking gates, kill switch, and audit trail.
- `merlin/runtime.py` — `MultiBodyRuntime` outside `core/` bridging `KernelLoop`/`ReplayExecutor` across Web (`Playwright`) and Desktop (`UIA`, refreshing cache after `LaunchAction`).

### Model Pool (`merlin/pool/`)
- `merlin/pool/__init__.py` — Re-exports all pool symbols.
- `merlin/pool/models.py` — `Tier`, `Role`, `ChatMessage`, `ChatRequest`, `ChatUsage`, `ChatResponse` (`cost_usd` locked `ge=0.0, le=0.0`), `RateLimits`, `ProviderConfig` (`api_key_env` must be `UPPER_SNAKE_CASE`), `PoolConfig`, error hierarchy (`PoolError`, `ProviderConfigError`, `ProviderAuthError`, `RateLimitError`, `TransientProviderError`, `ModelUnavailableError`, `MalformedOutputError`, `AllProvidersFailedError`).
- `merlin/pool/protocol.py` — `@runtime_checkable` `LLMProvider` protocol (`provider_id`, `model`, `async chat()`).
- `merlin/pool/registry.py` — Strict YAML loader (`load_pool_config()`, default `providers.yaml` beside module).
- `merlin/pool/providers.yaml` — Live config: `groq-small` (`openai/gpt-oss-20b`, prio 1, `10/100/8K/200K`), `groq-qwen` (`qwen/qwen3.8-27b`, small, prio 2, `10/100/8K/200K`), `groq-large` (`openai/gpt-oss-120b`, prio 2, `10/100/8K/200K`), `gemini-flash` (`gemini-3.5-flash-lite`, large, prio 1), `gemini-vision` (`gemini-3.5-flash-lite`, vision, prio 1), `openrouter-free` (`openrouter/free`, small, prio 10, `20/50`).
- `merlin/pool/mock.py` — `DeterministicMockProvider` + `MockStep` (zero network, byte-identical replay).
- `merlin/pool/openai_compat.py` (`POOL-02`) — Generic `httpx` `/chat/completions` adapter (`AsyncHTTPTransport(retries=2)`, maps `401/403`, `404`, `429` + `Retry-After`, `5xx`, `400 json_validate_failed` -> `MalformedOutputError`).
- `merlin/pool/gemini.py` (`POOL-03`) — REST `v1beta` `:generateContent` adapter (key strictly in `x-goog-api-key` header, `systemInstruction`, `responseMimeType`, filters `thought` parts, `AsyncHTTPTransport(retries=2)`).
- `merlin/pool/ledger.py` (`POOL-04`) — `CallLedger` SQLite `llm_call_ledger` table (`WAL` set once in `__init__`, `timeout=30.0`, deterministic `conn.close()` via `@contextmanager`, `CHECK (cost_usd = 0.0)`), `record_success()`, `record_error()`, `list_entries()`, `summary_by_provider()`, `total_cost_usd()`.
- `merlin/pool/discovery.py` — Zero-quota read-only `GET /models` catalog discovery (filters `prompt-guard`, `safeguard`, `whisper`, `tts`, `orpheus`, `playai`, `embed`, `rerank`, `moderation`, `guard-`, `compound`, `lyria`, `-image`, and non-zero OpenRouter pricing).
- `merlin/pool/bucket.py` (`POOL-07`) — `AsyncProviderBucket` + `BucketRegistry`: reserve-slot sliding-window `RPM`/`RPD` + token-bucket `TPM`, `time.perf_counter()` clock, `while remaining > 1e-9` early-wakeup guard, `max_wait_s` fail-fast cascade trigger.
- `merlin/pool/router.py` (`POOL-05..06`) — `ModelRouter` (`chat()`, `chat_with_trace()`, `.ledger` property), `build_default_adapter()`, `estimate_request_tokens()`, passive cooldown table (`429` retry-after/60s, `404`/`401` 24h, `5xx` 15s), empty-content quality-fail cascade, logs every hop to `CallLedger`.
- `merlin/pool/structured.py` (`POOL-08`) — `extract_json_text()`, `chat_json()`, `chat_structured()` (strips markdown fences, 1 automated repair retry with exact error, raises `MalformedOutputError` on 2nd failure).

### Adapters (`merlin/adapters/`)
- `merlin/adapters/perception/dom.py` (`DOM-01..03, 05`) — `PlaywrightManager` (async Chromium, headless default, optional `user_data_dir` persistent profile, `capture_screenshot` full-page), `extract_dom_elements()` (V8 JS walker piercing open Shadow DOM & same-origin iframes, stamps `data-merlin-id`), `observe_web_page()`.
- `merlin/adapters/action/cdp.py` (`CDP-01, 04`) — `WebActuator` (`navigate`, `click`, `type`, `select`, `read`, `wait_until`, `screenshot`, `done`, `fail`) + `register_web_executors()`.
- `merlin/adapters/perception/uia.py` (`UIA-01..02`) — `get_uia_pattern()` safe helper (avoids `hasattr` `NoPatternInterfaceError` trap), `UiaDesktopManager` (`list_windows`, `find_window`, `observe_window` using `target.descendants()` + non-zero bounds + expanded `_UIA_ROLE_MAP`, pattern inventory, `IsPassword`, live element cache).
- `merlin/adapters/action/uia_act.py` (`UIAA-01`) — `UiaActuator` pattern-first (`Invoke` -> `Toggle` -> `ExpandCollapse`; `ValuePattern.SetValue` for `type`/`read`; non-blocking `launch` + `done`/`fail`) + `register_desktop_executors()`.
- `merlin/adapters/tools/registry.json` (`PLN-01`, Doc 1 §6.4) — Data-driven JSON catalog of 20 initial tools (`web.search`, `http.download`, `pdf.extract`, `llm.summarize`, `pptx.build`, `xls.read/write`, `fs.*`, `es.search`, `notify`, `browser.*`, `uia.*`) with `irreversible` & `default_gate` flags.

### Operator CLI & External/Placeholder Layers
- `merlin/clients/cli/` (`CLI-01..02`) — `params.py` (`parse_param_pairs`, `load_rows_file` `.csv`/`.json`, `merge_row_context`), `renderer.py` (`CliProgressRenderer`, ANSI-free flushed streaming `EventHook`), `app.py` (`main`, `prompt_for_task`, `run_dry_plan`, `submit_plan_to_kernel`, `load_run_plan_file`), `__main__.py`, `__init__.py`.
- `merlin/memory/__init__.py` — Empty placeholder (Phase 2 `MEM-01`).
- `clients/{dashboard,mobile}/.gitkeep` — Kept outside `merlin/` so future React/TS/Capacitor files don't pollute Python packaging.
- `evals/{tasks,baselines,results}/.gitkeep`, `profiles/.gitkeep` — Ready for Phase 2-4.
- `playbooks/` — Exists locally, **git-ignored** (never add `.gitkeep`).

### Scripts & Tests
- `scripts/smoke_test.py` (`BOOT-03`) — Verifies core imports, headless Chromium launch, UIA init, and `es.exe` (`--ci` skips live Everything IPC).
- `scripts/pool_discover.py` — Free `GET /models` check + optional `--live-smoke` (`--provider`, `--model`).
- `scripts/calibrate_tokens.py` — Dynamically selects top enabled non-mock `small`/`large` providers from `providers.yaml` and verifies `count_tokens()` vs live `prompt_tokens` delta (`±10%`).
- `scripts/kernel_changelog.py` (`KRN-05` / `NFR-7`) — Counts commits touching `merlin/core/`.
- `scripts/gm1_pilot_demo.py` (`GM-1`) — Live end-to-end Web + Desktop pilot, distillation, and 0-LLM replay runner writing `docs/evidence/GM1/gm1_pilot_capture.txt`.
- `tests/fixtures/web/{simple_form.html, shadow_iframe.html}` — Offline deterministic web test fixtures.
- `tests/unit/`: `test_boot_layout.py`, `test_pool_01.py`, `test_pool_02_04.py`, `test_pool_05_08.py`, `test_cmpt_01_02.py`, `test_inv5_kernel_blindness.py`, `test_dsl_01_04.py`, `test_dom_cdp.py`, `test_uia_act.py`, `test_ver_gate_aud.py`, `test_krn_02_05.py`, `test_pln_01_03.py`, `test_cli_01_02.py`, `test_dist_rply_pilot.py` (**90 total tests with contracts**).
- `tests/contracts/`: `test_ct_pool.py`, `test_ct_cmpt.py`, `test_ct_dsl.py`, `test_ct_dom_cdp.py`, `test_ct_uia.py`, `test_ct_ver_gate_aud.py`, `test_ct_krn.py`, `test_ct_pln.py`, `test_ct_dist_rply.py`.

---

## 7. Key Data Formats & Contracts (Quick Reference)

- **Compact State (`Doc 1 §6.2`, `merlin/core/compact.py`):**

      [PAGE] title="Payment Portal" url="https://portal.example/pay" mode=dom
      [1] input "Account Number" value="" required
      [2] select "Bank" options=[HBL, Meezan, UBL]
      [3] input "Amount (PKR)" value=""
      [4] button "Submit" enabled
      [5] button "Cancel" enabled
      [windows] footer: "Session expires in 12:41"

  Token counter calibration (`scripts/calibrate_tokens.py`): `groq-small` (`openai/gpt-oss-20b`) `est=751` vs `704` (`+6.7%`); `gemini-flash` (`gemini-3.5-flash-lite`) `est=751` vs `795` (`-5.5%`).
- **Action DSL v1 (`Doc 1 §6.3`, `DSL_VERSION = 1`):**
  15 verb families (`click`, `type`, `select`, `press`, `scroll`, `navigate`, `launch`, `read`, `wait_until`, `screenshot`, `ask_user`, `hitl_gate`, `fs` [`move`/`copy`/`delete`/`scan`], `done`, `fail`). Accepts JSON dict or call syntax; interpolates `$param`, `$row.*`, `$ref.*`; returns `ResultEnvelope(action_id, verb, success, output, error, latency_ms, artifacts)`.
- **Call Ledger (`llm_call_ledger`, SQLite WAL):**
  `id, ts_utc, request_id, provider, model, role, prompt_tokens, completion_tokens, total_tokens, latency_ms, status ('ok'|'error'), error_type, cost_usd CHECK (cost_usd = 0.0)`.

---

## 8. Phase 0 (`GM-0`) Locked Targets & Fieldwork Insights

- **`W1` (SSR form portal):** `the-internet.herokuapp.com` (`rich`, `AutomationId: username/password`, `LabeledBy`, `IsPassword=True`, zero CAPTCHA).
- **`W2` (JS-heavy SPA):** `github.com` public unauthenticated read-only (real React SPA with `_R_*` volatile IDs & hashed CSS classes) + **`demo.playwright.dev/todomvc`** write-safe companion (`ADR-009`, avoids `R3`/2FA/repo pollution; Chromium DOM still to be tested in `DOM`/`EVAL`).
- **`D1` (Windows desktop + `FSOP`):** **Notepad** (`rich` mixed `XAML` + `Win32`/`RichEditD2DPT`, writable `ValuePattern` on `Document(50030)` with no `AutomationId`).
- **Key traps uncovered in `BOOT-07..09`:**
  - Buttons often lack `InvokePattern` (toggles use `TogglePattern`, menus use `ExpandCollapsePattern`, nav/tree items use `SelectionItemPattern`).
  - MS Word `Body` lacks `ValuePattern`; search box leaks placeholder into `ValuePattern.Value`.
  - Volatile IDs (`_R_*`, `mw5g`, `list_id_2_21`) — `HEAL-01` must not over-weight `AutomationId` / `ClassName`.
  - Toffeeshare had unnamed clickable `generic` containers, spawned a **separate-process Win32 `#32770` modal upload dialog**, and injected >1k-char Google AdSense tracking URLs + an **Urdu/RTL ad banner** (`C-8` / `SEC-3` / `CMPT-02` lesson).
  - Windows 11 `System32\notepad.exe` is a launcher stub that exits immediately (broke PAD with `InvalidOperationException` and caused zombie windows until `taskkill /F /IM Notepad.exe`).
  - PAD silently corrupted `"BOOT-"` into `"-----"` while reporting success — proves `FS-9` read-back verification is mandatory.
  - OmniParser V2.0 on Colab T4: `0.91-5.58 s` (37-267 elements), boxed Paint's drawn circle as an interactive `'Circle'`, dropped `IsPassword`/`AutomationId`/`LabeledBy` on login inputs, mangled Urdu ad text, and needed 4 patches to boot (`HF Space No API found`, `numpy` ABI, `PaddleOCR 3.x #329`, `transformers 5.x` -> `4.57.6` + `eager` + `use_cache=False`).
  - Everything `es.exe` on `D:\`: `98.9-251.1 ms` (median `165.5 ms`, `<1 s` `L2` target met).

---

## 9. Bugs Already Hit & Fixed (Do Not Re-Introduce)

1. `subprocess.check_output(['python', ...])` resolved global Python instead of `.venv` -> always use `sys.executable`.
2. Resetting `$env:Path` stripped `.venv\Scripts` -> restart VSCode cleanly to load User `PATH`.
3. `Set-Content -Encoding utf8` in PS 5.1 adds UTF-8 BOM -> write files in VSCode (UTF-8 no-BOM).
4. PowerShell double-quoted commit message expanded `$0.00` to `.00` -> always use single quotes `'...'`.
5. `with sqlite3.connect(...) as conn:` does **not** close handles -> caused `WinError 32` on Windows; fixed via `@contextmanager` with `finally: conn.close()`, `PRAGMA journal_mode=WAL` once in `__init__`, and `timeout=30.0`.
6. Groq `openai/gpt-oss-20b` with `max_tokens=128` exhausted reasoning tokens -> `400 json_validate_failed` (`failed_generation: ""`). Fixed with higher `max_tokens` (`512`+) and mapping `json_validate_failed` -> `MalformedOutputError`.
7. Gemini `2.5-flash` = `404` (new keys), `3.6-flash` = `503` -> switched to verified `gemini-3.5-flash-lite`; `start_tls` `ConnectError` mitigated via `httpx.AsyncHTTPTransport(retries=2)` + client reuse.
8. Windows `time.monotonic()` `15.625 ms` ticks + slow Azure CI NTFS commits broke real-time `200 ms` burst test -> switched `AsyncProviderBucket` to `time.perf_counter` + `while remaining > 1e-9` guard + deterministic `VirtualAsyncClock` in `CT-POOL #4`.
9. `_SUSPICIOUS_TOKEN_RE` in `dsl/parser.py` accidentally blocked valid `read(4)` verb -> removed `read`.
10. `localStorage.setItem` on `about:blank` threw `SecurityError` (null origin) -> test persistence on fixture URI.
11. `pywinauto` `descendants(depth=max_depth)` treats `depth` as a filter property (returns `[]`) -> call `target.descendants()`.
12. Python `hasattr(wrapper, "iface_*")` only catches `AttributeError`, NOT `pywinauto.uia_defines.NoPatternInterfaceError` -> crashed all 41/41 Notepad elements silently under `except Exception: continue`. Fixed with `get_uia_pattern()` + narrowed/logged exceptions.
13. Windows 11 `notepad.exe` stub exits immediately -> `proc.terminate()` leaves packaged `Notepad.exe` running; test fixture runs `taskkill /F /IM Notepad.exe`.
14. `tests/unit/test_ct_*.py` accidentally placed under `unit/` twice -> all contract suites belong in `tests/contracts/`.
15. `from scripts.kernel_changelog import ...` failed in pytest and broke mypy (`scripts/` has no `__init__.py`) -> test CLI scripts via `subprocess.run([sys.executable, ...])`.
16. `run_dry_plan` read wrong SQLite DB (`dry.db` vs injected router's ledger DB) -> exposed `ModelRouter.ledger` property and filtered by `request_id.startswith(req_id)`.

---

## 10. Current Phase Status & Remaining Roadmap

**Overall estimate: ~50% of total build complete** (Phase 0 = 100%; **Phase 1 / `GM-1` = 100%** via PR #14!).

### Completed
- [x] **Phase 0 (`GM-0` / `BOOT-01..12`)** — 100% merged (`PR #1`, `PR #2`).
- [x] **Phase 1 (`GM-1` / `M1.1`–`M1.6`)** — 100% merged across `PR #3`–`#14`:
  - `POOL-01..08`, `CMPT-01..02`, `DSL-01..05` (frozen `dsl-v1-freeze`), `DOM-01..03, 05`, `CDP-01`, `UIA-01..02`, `UIAA-01`, `VER-01..02`, `GATE-01`, `AUD-01, 03`, `KRN-01, 02, 04, 05`, `PLN-01..03`, `CLI-01..02` (+ `replay`), `DIST-01, 02, 05`, `RPLY-01`, live `GM-1` pilot capture (`docs/evidence/GM1/gm1_pilot_capture.txt`).

### Remaining — Macro Phases 2-6
- **Phase 2 (`GM-2` — Breadth & Gates):** `POOL-09, 10`, `CMPT-03`, `DOM-04`, `CDP-02..04`, `UIA-05` (app profiles), `UIAA-02..04` (`GetLastInputInfo` idle guard `INV-8`, `SendInput` + Urdu/Unicode ladder, keyboard accelerators), `OCRV-01..04` (`Windows.Media.Ocr` + Gemini vision + ADR), `FSOP-01..06` (cross-volume `copy->verify->delete`, collisions, `.merlin_trash`, leveled scan, reparse guard, `es.exe`), `VER-03..04`, `KRN-03` (checkpoint/resume), `GATE-02..04, 07` (`G1/G2/G3/G5` + `INV-4`), `AUD-02`, `PLN-04..06`, `MEM-01..05` (SQLite migrations + L0-L3 cascade), `CLI-03..05`, `EVAL-01..04` (20-task suite executable, `>=40%` first-run SR), plus `pdf.extract`/`web.search`/`llm.summarize` tool implementations.
- **Phase 3 (`GM-3` — Amortization):** Hardened `DIST-02..04` (`INV-2` zero-literals CI gate), `RPLY-02..04` (`p50 <=150 ms`), `HEAL-01..06` (fingerprints, weighted matcher `>=0.9 / 0.6-0.9 / <0.6`, drift rig, false-positive hunt), `EVAL-05` (frozen regression bed PR gate).
- **Phase 4 (`GM-4` — Measurement):** `BASE-01..03` (20x3 human baselines), `ABL-01..03` (Ablations A/B), `TAX-01..03` (failure taxonomy), `DOM-06`, `UIA-03, 04` (UIA events & latency tables), conditional `MEM-06` (`sqlite-vec`).
- **Phase 5 (`GM-5` — Clients & External Bridge):** `GATE-06` (unified WS / remote sync transport), `DASH-01..06` (React dashboard + flight-recorder replay viewer + task submit), `MOB-01..03` or `MOB-P1/P2` PWA.
- **Phase 6 (`GM-6` — Rehearsal & Thesis):** Conditional `GATE-05`/sharing decision, `DEMO-01..03`, `RT-01` (external red-team), `THS-01..03`.

---

## 11. ADR Summary (`docs/DECISIONS.md`)

`ADR-001`..`ADR-016` (see above) · `ADR-017` Hand-rolled `asyncio` + SQLite kernel (supersedes `ADR-005`) · `ADR-018` Append-only SHA-256 `audit_steps` chain + SQLite triggers (`INV-1`/`INV-6`) · `ADR-019` Win32 `RegisterHotKey` kill switch (`R7` AV-safe) · `ADR-020` Stdlib `graphlib` DAG validator + `PlannerEnvelope` · `ADR-021` Stdlib `argparse` + ANSI-free CLI renderer (`NFR-4`) · `ADR-022` `PlaybookV1` + SQLite `TrajectoryStore` + zero-LLM `ReplayExecutor` · `ADR-023` Action DSL v1 frozen (`DSL_FROZEN = True`, `dsl-v1-freeze`).

---

## 12. Living Progress Log & Comments *(Updated at Phase Gates or Long Breaks)*

- **2026-12-20 | PR #1-#2 (`22b145c`, `dc2cb5d`) | `BOOT-01..12` | 2 passed |** `GM-0` complete; all 5 fieldwork artifacts merged in `docs/evidence/GM0/`.
- **2026-12-20 | PR #3-#5 (`c005fad`, `957dc93`, `735ee7e`) | `POOL-01..08` | 29 passed |** Live Groq/Gemini/OpenRouter adapters, `$0.00` SQLite ledger, sliding-window buckets, JSON repair, `CT-POOL`.
- **2026-12-20 | PR #6-#8 (`ff50a4a`, `0b3b2cb`, `216e0de`) | `CMPT`, `DSL-01..04`, `DOM`, `CDP-01` | 58 passed |** Narrow waist + `INV-5` gate + Playwright V8 Shadow/iframe walker + CDP executors.
- **2026-12-21 | PR #9 (`1054022`) | `UIA-01..02, UIAA-01` | 62 passed |** Pattern-first desktop body + cursor-immobility contract test (`M1.2` complete).
- **2026-12-21 | PR #10 (`69bf893`) | `VER-01..02, GATE-01, AUD-01/03` | 68 passed |** Safety spine & `INV-1/4/6` CI checks active.
- **2026-12-21 | PR #11 (`bd6d8f8`) | `KRN-01/02/04/05` | 75 passed |** Hand-rolled `asyncio` loop, Win32 `Ctrl+Alt+F12` kill switch, `NFR-7` changelog active in CI (`fetch-depth: 0`).
- **2026-12-21 | PR #12 (`0ec0ace`) | `PLN-01..03` | 82 passed |** `registry.json` (20 tools), `graphlib` validator, grounded `large`-tier planner + `CT-PLN` (`M1.3` complete).
- **2026-12-21 | PR #13 (`5ff84da`) | `CLI-01..02` | 86 passed |** Terminal client + live streaming renderer (`M1.4` UI ready).
- **2026-12-21 | PR #14 | `DIST-01/02/05`, `RPLY-01`, `DSL-05`, `GM-1` | 90 passed |** **PHASE 1 (`GM-1`) COMPLETE:** live Web+Desktop pilot -> distill -> 0-LLM replay (`gm1_pilot_capture.txt`), Action DSL v1 frozen (`dsl-v1-freeze`). Next entry: **Phase 2 (`GM-2` — Breadth & Gates: `FSOP`, `OCRV`, `GATE-02..04/07`, `MEM`, `EVAL`)**.