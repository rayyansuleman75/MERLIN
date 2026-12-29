## HITL & Unseen-Site Reliability Audit (2026-12-29 — Verified Against Code + Live DB Logs)

> **Evidence sources:** Direct source review (`gates.py`, `gates_prompt.py`, `planner.py`, `validator.py`, `runtime.py`, `compact.py`, `dom.py`, `cdp.py`, `loop.py`, `distiller.py`, `playbook.py`, `executors.py`, `test_mid_exec_ask_user.py`) + live runs `artifacts/live_daraz_b550.db` (7 runs) and `artifacts/live_recruit_chat2.db` (`run-b15ece3f3957`).
> **Severity (Doc 5 §7.3):** `S1` safety/invariant/gate breach · `S2` contract/task-class failure · `S3` degraded UX/metric/hygiene.
> **Core rule (`INV-5`):** Every fix below is **target-blind** (generic HTML/ARIA/DOM/UX/HITL semantics — zero site-specific branches in `merlin/core/`).

---

### Summary Table (File → Problem → Doc Contract)

| ID | Sev | File(s) & Symbol(s) | Problem | Evidence | Doc / Contract Ref |
|---|---|---|---|---|---|
| `HITL-01` | `S2` | `merlin/core/planning/planner.py` (`_AMBIGUITY_RULES`, `clarify_if_ambiguous`) | Only 2 hardcoded regexes (`best/top/latest/newest/oldest/most ...`, `clean up/organize/tidy`) trigger pre-exec `G3` with robotic fixed questions while missing real upfront gaps (e.g., missing size/color/budget on shopping tasks). | Code inspection | `FS-1`, `FR-INT-04`, `FR-INT-05`, `NFR-11` |
| `HITL-02` | `S2` | `merlin/core/gates.py` (`build_g3_request`, `EvidencePack`), `merlin/core/loop.py` (`execute_step`), `merlin/clients/cli/gates_prompt.py` (`prompt_gate_decision_sync`) | Four distinct UX flows (`clarify_if_ambiguous`, true `G3` target disambiguation, runtime `ask_user`, `/ai` draft confirmation) are overloaded into `kind="G3"` with no prompt-purpose discriminator. `gates_prompt.py` guesses flow from dict keys (`has_paths` / `has_options` / `is_binary` / `not cands`). | Code inspection; `live_recruit_chat2.db` `s10–s21` all emit `G3` | `Doc 1 §6.7–6.8`, `FR-GATE-03`, `Doc 4 §2.3` |
| `HITL-03` | `S3` | `merlin/clients/cli/gates_prompt.py` (`render_gate_evidence`) | Every prompt (even simple field inputs/clarifications) prints a 64-char `===` banner, `gate_id`, raw JSON `intended_action`, and up to 3,000 tokens of raw `[1]...[N]` compact state above the cursor. | Code inspection | `Doc 4 §2.3`, `NFR-11` (`TAS`) |
| `HITL-04` | `S2` | `merlin/runtime.py` (`execute_live_dag` pre-submit `while missing:` loop, `_try_infer_required_field_from_task`) | Sequential 1-field-at-a-time ping-pong with hardcoded copy (`"Required field '{lbl}' is empty. Provide a value:"`), re-perceiving and opening a full `G3` wall per field; blank `elem.label` degrades to `"input [3]"`. | `live_recruit_chat2.db` (`run-b15ece3f3957`): 8 `G3` stops + 1 `G1` = **9 gates** for 1 form (`s10, s11, s12, s14, s16, s17, s19, s21, s23`) | `NFR-11` (`TAS`), `Doc 4 §2.3` |
| `HITL-05` | `S2` | `merlin/runtime.py` (`enters_draft_loop`, `_draft_field_text`, `execute_live_dag` `/ai` branch) | `/ai` is treated as prose copywriting whenever `target_elem is None or role in ("input","textarea")`. When operators use `/ai` to *steer* the agent on an open `ask_user`, it invokes the writing assistant instead of agent replanning/steering. Multi-line drafts on open `ask_user` also get embedded verbatim inside `re_step.description` for `decide()`. | `live_daraz_b550.db` `run-1c5fb73934c5` `s4`–`s5`: operator wrote `'/ai I didnt asked for sort by, dont use it'` → `[AI Note]: Operator instructed not to use price low to high sorting...` | `Doc 4 §2.3`, `FS-1`, `FS-4` |
| `HITL-06` | `S2` | `merlin/runtime.py` (`decide_with_target` Rule 8, `re_dec` check) | (a) Asks non-programmer operators for internal DOM indices (`n`)! (b) A 2nd `AskUserAction` after an open reply crashes the run (`FAILED: "repeatedly emitted ask_user without acting"`), breaking legitimate multi-turn disambiguation (e.g., out-of-stock → pick alt). (c) Declining a required checkbox/radio immediately aborts the whole run even on ambiguous widgets. | `live_daraz_b550.db` `run-f7a8fb710b37-s4-G3`: `"Please provide the index of the sorting dropdown menu to select 'Price low to high'."` | `Doc 4 §2.3`, `FR-INT-05`, `NFR-11` |
| `HITL-07` | `S2` | `merlin/adapters/tools/registry.json` *(uninspected)*, `merlin/core/planning/planner.py`, `merlin/runtime.py` (`is_submit_action`, `step_irreversible`) | Read-only catalog search submission (`browser.submit`) triggers a blocking `G1` **irreversible** safety gate, while `press("enter")` / `click` on the same search box runs ungated — inconsistent UX and unnecessary gate fatigue (`G1` must stay strict for state-changing submit/send/delete/pay per `INV-1`). | `live_daraz_b550.db`: `run-380cd6948b91-s2-G1` & `run-a1950f320d83-s2-G1` blocked on `"Submit the search form"` vs. ungated `press("enter")` / `click n=6` | `Doc 1 §6.7` (`G1`), `FR-GATE-01`, `INV-1`, `NFR-11` |
| `PER-01` | `S2` | `merlin/adapters/perception/dom.py` (`_JS_WALKER_SCRIPT`) | Zero non-interactive context emitted (no product title, price, stock status, `<article>`/card heading, `<fieldset>`/`<legend>`, `role="alert"`/toast, or modal/dialog boundary). Unseen listing pages expose dozens of indistinguishable `"Add to Cart"` / `"Quick View"` controls. | Code inspection | `Doc 1 §6.2`, `FR-PER-01`, `INV-5` |
| `PER-02` | `S2` | `merlin/adapters/perception/dom.py` (`_JS_WALKER_SCRIPT`) | Only checks `role="button"`; completely misses ARIA interactive widgets (`role="radio"`, `option`, `combobox`, `listbox`, `checkbox`, `switch`, `tab`, `menuitem`, `link`, `contenteditable`). Also misses `aria-required`, `aria-disabled` (out-of-stock looks enabled), `aria-checked`, `aria-selected`, `aria-pressed`, and `img[alt]` labels inside image-only product cards. `<select>` stores raw `el.value` (opaque IDs) and placeholder filtering drops only empty `value=""`. | Code inspection; consistent with Daraz custom sort dropdown being unfindable at `s4` | `FR-PER-01`, `Doc 1 §6.2`, `INV-5` |
| `PER-03` | `S2` | `merlin/core/compact.py` (`render_compact_state`), `merlin/runtime.py` (`decide_compact_tokens=3000`) | Linear DOM-order truncation (`stable_sort=False`) lets large header/mega-menu nav lists consume the 3,000-token budget and truncate main content, product grids, sort/filter controls, and modals (`<dialog open>` / `role="dialog"` / `aria-modal="true"` not prioritized). | `live_daraz_b550.db`: **every** Daraz interactive step (`s1`–`s4`) is `TRUNC` (`8,396–8,744ch`) | `Doc 1 §6.2`, `FR-PER-05`, `INV-5` |
| `DEC-01` | `S2` | `merlin/runtime.py` (`decide_with_target`) | `decide()` receives only `step.description` + `rendered.text` — **not** the original `task_text`, prior action history, or inline error/toast feedback from the previous click. | Code inspection; `live_daraz_b550.db` `s3` clicked footer link `n=271` (`/about-us/`) while intending sort/filter | `FS-4`, `FR-VER-03` |
| `VER-01` | `S1/S2` | `merlin/adapters/action/cdp.py` (`click`), `merlin/runtime.py` (`_verify_live_step`) | `click()` returns only `{clicked_n, url, navigated}` — no element state-flip (`checked`/`selected`/`expanded`/`pressed`), no `role="alert"`/toast, no modal open/close. (a) Any wrong URL change (e.g., `/about-us/`) falsely passes `url_changed`. (b) Non-navigating clicks (checkbox toggle, size pill, Add-to-Cart, filter) silently pass as `unverified_action` when `require_postcondition=False` (or fail valid clicks when `True`). (c) `file://` URLs have empty `netloc`, so `_build_action_for_node()` sets `expect=None` (`unverified_action`). | `live_daraz_b550.db` `s3` (`/about-us/` marked `passed:true, kind:"url_changed"`); `live_recruit_chat2.db` `s0` (`file://` `unverified_action`) & `s22` (required checkbox `unverified_action`) | `Doc 1 §6.5`, `FR-VER-01`, `FR-VER-02`, `FR-VER-04` |
| `CDP-01` | `S3` | `merlin/adapters/action/cdp.py` (`_track_action_requests`, `_settle_after_enter`, `click`, `select`) | `saw_nav[0]` flips `True` only on `resource_type == "document"` (not `fetch`/`xhr`), so every non-navigating click waits the full `DEFAULT_ENTER_SETTLE_S = 0.2` (200 ms) grace deadline even with zero network traffic — causing `web_lazy p50 = 187.64 ms > 150 ms` (`ADR-043`). Also, pointer-interception fallback covers `<input type="checkbox\|radio">` only, not ARIA toggles, and `select()` matching is case-sensitive. | Code inspection + `ADR-043` (`rply_latency_bench.py`) | `NFR-2`, `AC-7`, `Doc 5 §1.6` |
| `PLN-01` | `S2` | `merlin/core/planning/planner.py` (Rule 3, Rule 10), `merlin/adapters/tools/executors.py` (`_query_domain_affinity`) | (a) `run-4005454ccd06` falsely returned `BLOCKED` on `"Open Daraz Pakistan..."`. (b) `run-679ddd3ae5a4` ignored Rule 10 and searched `"Daraz Pakistan b550 motherboard"`, landing on `gigabyte.com/pk/.../sp` (no prices) → `[]` → `xls.write` `ValueError`. (c) Current explicit-domain fix in `executors.py` prevents generic-word spam boosting but does **not** boost dotless brand names like `"Daraz Pakistan"`. | `live_daraz_b550.db` `run-4005454ccd06`, `run-679ddd3ae5a4` (`s0`–`s4`) | `FR-PLN-01..03`, `Doc 4 §5`, `INV-5` |
| `DAT-01` | `S2` | `merlin/adapters/tools/executors.py` (`_xls_write`), `merlin/runtime.py` (`execute_live_dag`) | (a) Irrelevant catalog items saved without relevance/price validation (`"32 inch lcd ka motherboard not Android"`, mixed `1050` vs `"Rs. 1,050"`). (b) `xls.write` wrote to relative `"b550.csv"` instead of requested `D:\b550.csv` after `PermissionError: [Errno 13]` on `D:\b550.csv` (explains untracked root `b550.csv`!). (c) `run-1c5fb73934c5` remained stuck at `status=RUNNING` in `audit_runs`. | `live_daraz_b550.db` `s4`–`s7`, `audit_runs` | `FR-VER-01`, `FR-AUD-01` |
| `VAL-01` | `S3` | `merlin/core/planning/validator.py` (`_REF_RE`) | No placeholder blocker (`Rule 11` `""` and `$100` prices pass cleanly). Minor edge case: literal `$USD`-style tokens would false-match as unresolved output refs. | Code inspection | `FR-PLN-04` |
| `DIST-01` | `S2` | `merlin/core/loop.py` (`TrajectoryEntry`), `merlin/core/distiller.py` (`TrajectoryStore`, `distill_trajectory`) | **[FIXED & TESTED (`ADR-046`)]** Added `result_json` + `ALTER TABLE` migration + exact-match `$user_input_s<idx>` parameterization on `TypeAction`, `FsAction`, `ValueMatchesSpec`, `FileExistsSpec`, `FileHashSpec` (verified in `test_ct_dist_rply.py`). *(Remaining edge cases: `SelectAction` binding, substring mentions inside composed `/ai` drafts, `ReplayExecutor` handling of `AskUserAction` steps.)* | `git grep user_input_s` (0 hits before fix); `test_distiller_migrates_result_json_and_parameterizes_ask_user` passed | `INV-2`, `FR-PB-03`, `ADR-044` |
| `DOC-01` | `S3` | `docs/PROJECT_MIND.md`, `docs/DECISIONS.md`, `.gitignore`, git branch | (a) `docs/PROJECT_MIND.md`: `## Phase 0–2 Loose Ends...` above H1, duplicate `2026-12-29`/`2026-12-28` headers, unchecked `SEC-1-ACT` & `HITL-ASK-01`, missing `GM-3 demo pending` / `AC-7 187.64 ms` notes, local username `UserDead` exposed. (b) `docs/DECISIONS.md` `KRN` row stale (`16` vs `18` before branch edits; `19` after). (c) `.gitignore` missing `*.zip`/`*.rar`. (d) Worked directly on `main` *(now moved to `fix/search-and-distill-inv2`)*. (e) `docs/evidence/GM3/` empty (`.gitkeep` only). | `git status`, `git diff`, `git check-ignore`, `docs/DECISIONS.md` | `Doc 2 Rule 7`, `Doc 2 §7`, `Doc 5 §9.1`, `NFR-7`, `BOOT-12` |

---

### Confirmed Working (Do NOT Rewrite — `Doc 2 §10`)
- **`merlin/core/gates.py`:** `GateQueue` indefinite blocking (`INV-4`), `BatchManifest` (`G2`), `build_g5_captcha_request`, and `_ephemeral_secrets` masking (`SEC-1`).
- **`merlin/core/loop.py`:** `KernelLoop.execute_step()` state machine, `INV-1` zero auto-retry on irreversible steps, `INV-6` audit chaining, `SEC-1-ACT` `redact_type_action_json()`.
- **`merlin/adapters/perception/dom.py`:** Recursive `clearStamps`, open Shadow DOM & same-origin iframe traversal, `capture_screenshot()` password/card/OTP masking.
- **`live_recruit_chat2.db` (`run-b15ece3f3957`):** Password masking (`s19`/`s20` `[REDACTED]` / `"***"`), `<select>` option verification (`s8`/`s9`), `TypeAction` read-back (`s1`–`s6`, `s13`, `s15`, `s18`, `s20`), and final submit `G1` (`s23`).
- **`merlin/core/planning/validator.py`:** Clean `graphlib` acyclicity, dynamic `$ref` URL guard, and `Rule 11` empty-string compatibility.

---

### Not Yet Inspected (Check Against Docs Next)
- `merlin/adapters/tools/registry.json` — verify `browser.submit` `default_gate`/`irreversible` and search-vs-commit distinction (`HITL-07`).
- `merlin/core/audit.py` & `merlin/clients/cli/app.py` — root cause of `run-1c5fb73934c5` remaining stuck at `status=RUNNING` (`DAT-01c`).
- `merlin/core/replay.py` — verify replay behavior on distilled playbooks containing `AskUserAction` steps.
- `merlin/core/dsl/models.py` — verify `SelectAction` field names for `distiller.py` exact-match binding.
- `merlin/adapters/action/uia_act.py` — `cdp.py:read()` password mock test (`ADR-041`) and desktop parity check.
- `docs/evidence/GM2/eval_table_v0.md` — confirm `M2.5` disclosure remains consistent with `Doc 2 Rule 2`.
- `pytest-cov` — not yet installed in `.venv` (`Doc 5 §7.2` `core/ >= 70%` coverage).

## Phase 0–2 Loose Ends & Honest Disclosures (Non-Blocking for Phase 3)
- [x] **Merge `SEC-1-ACT` (`fix/sec-1-action-redaction` @ `be019f8`):** Merged into `main` (`757de85`).
- [ ] **`M2.5` Measurement Disclosure (`ADR-038` vs `Doc 2 M2.5`):** `docs/evidence/GM2/eval_table_v0.md` (`20/20`, `100.0%`) is **adapter-driven `live_eval`**, not full 20-task NL-planned first-run SR (full LLM-planned 20-task SR is deferred to `M4.2`, alongside existing `10/10` Web, `5/5` Win, and Bata NL runs).
- [ ] **Doc-Suite Consistency (`Doc 5 §9.1`, batch before Phase 4/6):** (1) Align `Doc 2 M2.2` with `ADR-025` (`G4` deferred to `M6.1`); (2) amend `SRS EI-CM-1` for Tavily + Wikipedia search egress (`ADR-038`); (3) note `M0.6` verified on 1 dev machine + `windows-latest` CI (solo dev); (4) disclose `NFR-7`/`AC-11` (`7` Phase 2 `merlin/core/` revisions / `14` total after `SEC-1-ACT`).
- [ ] **Verification & Hygiene Reminders:** Capture one live physical `Ctrl+Alt+F12` kill-switch drill (`SFR-2`, `Doc 5 §8.4`); install/run `pytest-cov` before `GM-3` exit to measure `Doc 5 §7.2` (`core/ >=70%` coverage); revisit manual Urdu/RTL demo check before final SRS acceptance (`ADR-035`, automated tests pass).
- [ ] **Post-`GM-3` / Deferred Items:** `LIVE-05..07` (50+ item API-first/bounded pagination, links/alt, `browser.wait`), `FU-01` (Gemini Vision `0-1000` -> pixel bounds), `FU-02`, `FU-05`, `FU-06`, `P2-01 S3` (`navigate` title check), `CLI-RES` (`DagPlan` resume).

# MERLIN — Project Mind (Single-File AI & Team Context Handoff)

> **Last updated:** 2026-12-29 (PKT)  
> **Canonical repo:** `https://github.com/rayyansuleman75/MERLIN` (Public, `SHA-1`, `protect-main` Ruleset)  
> **Current HEAD on `main`:** `02bbc0a` | **Active Phase:** **Phase 3 (Amortization Engine)**  
> **Workflow:** Feature Branch → Local CI → Remote Push → PR Gate (CI) → Squash & Merge → Sync `main` & Delete Branch.  
> **Invariants Enforced:** `INV-1` (0 ungated irreversible actions), `INV-2` (0 user literals in playbooks), `INV-3` ($0.00 ledger), `INV-4` (indefinite gate wait), `INV-5` (kernel blindness — 0 site names in `core/`), `INV-6` (append-only audit chaining), `INV-7` (egress boundary), `INV-8` (idle guard <200ms).

---

## 1. Executive Summary & Architecture
- **Identity:** MERLIN is a supervised, local-first automation agent for web and Windows desktop tasks with blocking human-in-the-loop safety gates and zero-LLM deterministic playbook replay ($0.00 runtime cost).
- **Core Principles:** Safety over capability; Structure over pixels (DOM/UIA → OCR → Vision); API over GUI; Amortization over repetition; Kernel blindness (`INV-5`).
- **Narrow Waist:** Inbound compact element list (§6.2) → Model Router → Outbound Action DSL v1 (§6.3, frozen at 15 verbs).

---

## 2. Recent Milestones & ADR History
- **`ADR-040`–`ADR-043` (M3.1–M3.2):** Unified `execute_live_dag` on `KernelLoop.execute_step()`; `SEC-1-ACT` action redaction; `distill_trajectory` recovered-run support & `audit_playbooks_inv2.py` CI gate; `ReplayExecutor` `perceive_mode="lazy"`, replay stats auto-persistence & `rply_latency_bench.py`.
- **`ADR-044` (HITL-ASK-01):** Mid-execution `ask_user` via `G3`, ephemeral password transfer (`SEC-1`), pre-submit required-field guard, DOM type/label cleanups, and pool overflow (`gemini-small`, `openrouter-gemma`).
- **`ADR-045` (HITL-ASK-02):** Immutable `task_text` preservation, semantic-step planner Rule 12, unmatched-step skip via `DoneAction`, pre-submit semantic field inference, and conversational `_DraftSession` (`/ai` draft, `/edit` via notepad, `/prev` rollback).

---

## 3. Phase 3 (Amortization Engine) Status
- [x] **M3.1 Distiller Hardened (`DIST-01..05`):** Complete & CI-gated via `scripts/audit_playbooks_inv2.py` (`ADR-042`; `GM-3` demo pending per Doc 3 §12; non-sensitive `ask_user` auto-parameterization still open per `ADR-044`).
- [x] **M3.2 Replay Honest (`RPLY-01..04`):** Parameter rebinding, stats persistence, and lazy perceive complete (`ADR-043`; `GM-3` demo pending; `web_lazy p50=187.64 ms > 150 ms` disclosed per `AC-7`/`NFR-2`).
- [ ] **M3.3 Healing Measurable (`HEAL-01..03, 05`):** Multi-signal fingerprints, weighted matcher (`≥0.9` auto, `0.6–0.9` verify, `<0.6` LLM), and drift-injection rig (`HR` metric).
- [ ] **M3.4 Closed-Loop Healing (`HEAL-04, 06`):** Break → heal → continue → fingerprint update without human touch, and `R12` false-positive hunt.
- [ ] **M3.5 Regression Bed Frozen (`EVAL-05`):** 20-task suite frozen + CI PR gate hook.
- [ ] **Phase Gate (GM-3):** Three timed captures in `/docs/evidence/GM3/` (first-run, instant replay, break-heal).

> **Team reality:** Solo developer (`Rayyan Suleman`) building everything to spec; ignore academic calendar/deadlines and 3-person split for now.
> **Purpose:** Authoritative living context file. Any new AI or contributor reads this file first, and updates it at **each phase gate (`GM-x`)** or before a long break.
> **Security rule:** Never place API keys, `.env` values, passwords, private emails, share slugs, or raw ad-tracking URLs in this file.

---

## Active Issue Tracker — Phase 2 Closeout & Pre-GM-3 Audit (2026-12-28 PKT)

> Precedence: Doc 1 (contracts) > Doc 2 (gates) > Doc 3 (tasks) > Doc 5 (V&V); Doc 2 Rule 2 forbids letting Phase 3 absorb Phase 2 failures.
> Severity (Doc 5 §7.3): `S1` invariant/gate/safety breach · `S2` task-class/contract failure · `S3` degraded metric/hygiene.

### 1. Fixed in PR #29
- [x] **P2-01 (`S2` | `FR-VER-01/04`, `M2.1`)** — `merlin/runtime.py`: `_verify_live_step()` verifies `SelectAction` (`selection_verified`) & `ClickAction` (`navigated`), labels unverifiable steps honestly (`unverified_action`), and mirrors `KernelLoop` `require_postcondition` + `requires_unverifiable_confirmation`. *(Remaining `S3` note: Doc 1 §6.5 mentions URL + title match on `navigate`; runtime checks host + HTTP `<400`.)*
- [x] **P2-02 (`S1/S2` | `FR-PER-06`)** — `merlin/adapters/action/cdp.py`: `_locate_element()` checks `page.frames` before the 2s wait and fails with `LookupError` instead of silently re-stamping shifted IDs.
- [x] **P2-03 (`S2` | `INV-1`)** — `merlin/core/audit.py`, `merlin/runtime.py`: `count_ungated_irreversible(run_id=...)` keeps global default (Doc 5 §2 `INV-1`) and passes `run_id` inside `execute_live_dag()`.
- [x] **P2-04 (`S2` | `FR-POOL-05`/`FR-AUD-01`)** — `merlin/runtime.py`: `_mirror_new_llm_calls()` tracks `seen_ledger_ids: set[int]` and uses exact/colon prefix match (`:dag-repair`).
- [x] **P2-05 (`S2` | `FR-VER-01`)** — `merlin/runtime.py`: `xls.write` post-check fails honestly when output lacks a valid non-empty file path.
- [x] **P2-06 (`S1` | `FR-GATE-01/07/11`, `INV-1`)** — `merlin/runtime.py`: gate `"edit"` enforces verb-family compatibility (`fs.delete` vs GUI) and emits `gate_edited`.
- [x] **P2-07 (`S2` | `FR-CLI-01`, `CLI-04`, `M1.6`)** — `merlin/clients/cli/app.py`: wired default live `KernelLoop` + `run_gate_prompt_loop` for CLI `resume` when `kernel_factory is None`.
- [x] **P2-08 (`S2` | `FS-15`, `FR-POOL-01`)** — `merlin/pool/router.py`: removed hardcoded `long_context -> large` fallback (`PoolConfig` + router fail loudly on missing role).
- [x] **P2-09 / V-02 / V-06 (`S2/S3`)** — `cdp.py`: `_JS_EXTRACT_TEXT` skips `display:none`/`visibility:hidden`/closed `<details>` and default-skips `NAV`/`ASIDE`/`FOOTER`, logs truncation warning; `select()` verifies selection & settles debounced reloads (`select_debounce_s=0.75`); `_track_action_requests` ignores cross-origin XHR and uses nav-only grace exit + post-drain `domcontentloaded`; `executors.py:_xls_write` extracts fenced & unfenced JSON arrays via `JSONDecoder().raw_decode()`.
- [x] **LIVE-01..04 (`S2`)** — `runtime.py`, `cdp.py`, `planner.py`: `_decide_for_step()` `<select>`-vs-`click` retry guard + cross-path filter-link guard + bounded `expanded=False` substep continuation (`max_expand_substeps=2`); `extract_text()` bounded hydration poll (`min_hydrated_chars=80`, `extract_ready_timeout_s=2.0`); normalized-host `UrlContainsSpec` on dynamic `navigate`; `planner.py` homepage-search rule. Verified live in `live12_bata.db`.
- [x] **P2-10 (`S3` | `NFR-7`, `AC-11`, Doc 5 `§7.2` & `§9.1`)** — `DECISIONS.md` & `PROJECT_MIND.md` synced (`164 passed`, `ruff` clean, `mypy` clean, `0` `TODO`s in `merlin/core/`; note `pytest-cov` not installed in `.venv` so Doc 5 §7.2 coverage % unmeasured locally; keep `FYP_Project.zip` untracked).

### 2. Dedicated PR After PR #29, BEFORE Starting Phase 3 (`GM-3`)
- [x] **ARCH-01a (`S2` | `FS-4`, Doc 1 §6.1, `FR-VER-03`, `FR-PLN-06`, `M2.1`, Doc 2 Rule 2)** — *Implemented & verified on `feat/arch01a-single-loop` (pending commit/merge; `ADR-040`).* Extracted canonical `KernelLoop.execute_step()` (`merlin/core/loop.py`) owning kill-switch, `GATE_WAIT`, `validate_gate_edit` + `gate_edited`, `run_failure_ladder()` (`FR-VER-03`: retry `<=2` w/ backoff, forced `0` auto-retries for `irreversible=True` per `INV-1`, `ladder_hop` event emission), `AuditStore.append_step()`, `TrajectoryEntry` recording (`DIST-01`), and `CheckpointStore.save()`. Refactored `KernelLoop._run_steps()` (aligned `PlanStep.max_retries` `le=2`, reused `DEFAULT_POLL_INTERVAL_S`/`DEFAULT_POLL_TIMEOUT_S`, index-based `VERIFYING -> EXECUTING`) and `execute_live_dag()` + `LIVE-01` expand substeps (`merlin/runtime.py`) onto `KernelLoop.execute_step()` with monotonic `next_step_idx` and `completed_node_ids: set[str]`. Consolidated `lookup_dotted()`/`resolve_arg(..., strict_full_ref=False)` in `merlin/core/planning/scheduler.py` (preserving unknown embedded `$tokens`); wired `trajectory_store=traj_store` in `merlin/clients/cli/app.py`; updated `tests/unit/test_cli_live_full.py` import. **Verified:** `ruff` clean, `mypy` clean (`67` files), `0` `TODO`s in `merlin/core/`, **`168 passed`** (incl. 4 new tests in `tests/unit/test_arch01a_single_loop.py`), and live Chrome E2E `run-e4aaaa2d4c0b` (`artifacts/live_arch01a_bata.db`: `COMPLETED`, `steps=9`, `traj_count=9`, `llm_calls=10`, `INV-1=0`, `INV-6=True`, `$0.00`, `D:\Shoes_Summary.csv` `443 bytes` / `16` ascending page-1 items). **`NFR-7` / `AC-11` disclosure:** `6` Phase 2 `merlin/core/` revisions (`13` total).

### 3. Pre-Phase-3 Safety Check & Scheduled Phase 3–5 Backlog (Separate Atomic PRs)

#### A. Pre-Phase-3 Safety Audit (Tiny Standalone PR Before Authenticated Flows / `GM-3`)
- [x] **SEC-1-ACT (`S1/S2` | `SEC-1`, `NFR-9`, `INV-2`)** — Completed in `ADR-041` (`redact_type_action_json()` + `is_sensitive_action` + `read()` masking; dedicated `cdp.py:read()` mock test remains noted).

#### B. Phase 3 (`GM-3` — Amortization Engine, Separate PRs)
- [x] **M3.1 / DIST-02..04 & FU-03 (`FR-PB-01..05`, `INV-2`)** — *Implemented on `feat/m3-1-distiller-hardening` (`ADR-042`).* Updated `distill_trajectory()` (`merlin/core/distiller.py`) to skip superseded `verify_passed=False` rows on recovered runs (still rejecting empty, zero-pass, or trailing-failed runs, plus strict opt-out), auto-parameterize redacted `"***"` credentials (`$secret_s<idx>`), fix `_infer_gate_kind()` via token-boundary regex (`FU-03`), and add `audit_playbook_literals()` / `audit_playbooks_dir()`. Added `PlaybookStore.list_playbooks()` (`merlin/core/playbook.py`), CI-gated `scripts/audit_playbooks_inv2.py` (`.github/workflows/ci.yml`), and `test_ct_dist_m31_hardening...` (`tests/contracts/test_ct_dist_rply.py`). Verified: `ruff` clean, `mypy` clean (`118` files), `171 passed`.
- [x] **M3.2 / RPLY-02..04 & FU-04 (`FR-PB-06..08`, `NFR-2`)** — *Implemented on `feat/m3-2-replay-hardening` (`ADR-043`).* Added `perceive_mode="lazy"` default + `step_latencies_ms` / `p50_step_ms` / `nfr2_ok` (`ReplayExecutor`, `merlin/core/replay.py`), `heals` delta + explicit file-path safety on `PlaybookStore.update_stats()` (`merlin/core/playbook.py`), auto stats update + `InterpolationError` catch + `playbook-stats` CLI (`app.py`, `reports.py`), `×3` row-file + `lazy`/`always` contract tests (`test_ct_dist_rply.py`), and `scripts/rply_latency_bench.py`. Verified: `ruff` clean, `mypy` clean (`119` files), `173 passed`; `rply_latency_bench.py --runs 5` (`LLM Delta=0`): `fs_copy=30.59 ms` (`PASS`), `desktop_stub_lazy=11.43 ms` (`PASS`), `web_lazy=187.64 ms` vs `web_always=204.80 ms` (200 ms `click()` settle / DOM `probe()`, disclosed per Doc 5 §1.6). `NFR-7`: `2` Ph3 / `16` total.
- [x] **HITL-ASK-01 (`ADR-044`, `ADR-045`):** Completed — mid-execution `AskUserAction` via `G3`, ephemeral secret transfer, pre-submit required-field guard, and conversational `_DraftSession` (`/ai`, `/edit`, `/prev`). Remaining follow-up: non-sensitive `ask_user` auto-parameterization in `distiller.py`.
- [ ] **M3.3–M3.4 / HEAL-01..06** — Multi-signal fingerprints, weighted matcher (`>=0.9` / `0.6–0.9` / `<0.6`), scope-limited re-locate + `es.exe`, zero-touch `break -> heal -> continue -> update` loop, drift-injection rig (`HR`), and `R12` false-positive hunt.
- [ ] **M3.5 / EVAL-05** — Freeze 20-task regression bed + PR gate hook (proven by red test); capture `docs/evidence/GM3/` (first-run / replay / break-heal).

#### C. Deferred Class C Features & Minor Hygiene (Do Not Mix Into `ARCH-01a` or `M3.1`)
- [ ] **LIVE-05 (`ARCH-01b`, Class C per Doc 2 §7)** — Infinite scroll / multi-page collection (`25`/`50` items) + variant sizes/colors (`FR-ACT-10` generic public JSON/API-first where ToS-compliant, zero site-specific logic in `merlin/core/` per `INV-5`, bounded `max_scrolls`/`max_pages`/`max_items` fallback).
- [ ] **LIVE-06** — Optional `include_links` / `include_media_alt` mode on `browser.extract` so product slugs / `img[alt]` are preserved instead of generic catalog labels (e.g., `Bata - Men`).
- [ ] **LIVE-07** — Optional `browser.wait` tool in `registry.json` + `executors.py` with configurable `max_wait_s` cap (`0` `merlin/core/` edits; Bata prompt requested `"wait for 1 sec"`).
- [ ] **FU-01** — Gemini Vision `0–1000` -> pixel bounds normalization.
- [ ] **FU-02** — MDN `browser.scroll` clamping / GitHub Turbo SPA settle / Tavily `time_range` recency.
- [ ] **FU-05** — `gates_prompt.py` WebSocket transport (`GATE-06` / Phase 5).
- [ ] **FU-06** — `pool_discover.py` defaults & `kernel_changelog.py` counts.
- [ ] **P2-01 (`S3` hygiene)** — `browser.navigate` checks normalized host + HTTP `<400`, not page title (Doc 1 §6.5).
- [ ] **CLI-RES (`S3` note)** — `merlin resume --plan-file` accepts `RunPlan` JSON only (matches `CLI-04`/`KRN-03`); `execute_live_dag()` stores `DagPlan` JSON in `audit_runs.plan_json`. Decide in Phase 3/5 whether `--live` DAG resume should accept `DagPlan` JSON.
- [ ] **Tooling (`Doc 5 §7.2`)** — `pytest-cov` not installed in `.venv`, so `core/` `>=70%` line coverage remains unmeasured locally.
- [ ] **Repo hygiene** — Keep `FYP_Project.zip` and `artifacts/*.db` untracked (never `git add .`).---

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
   - Use `-Encoding utf8` on `Get-Content` in PS 5.1 when printing UTF-8 files cleanly.
   - Pipe multi-line PowerShell scripts via `@' ... '@ | powershell.exe -NoProfile -NonInteractive -Command -` or check in a `.ps1` invoked via `-File` (avoids Win32 nested-quote and double-quoted backtick stripping bugs).
   - Always reconfigure child-script `sys.stdout` to UTF-8 (`if isinstance(sys.stdout, io.TextIOWrapper): sys.stdout.reconfigure(encoding="utf-8")`) so Windows `cp1252` pipes never corrupt `—` (`0x97`) or Urdu/RTL output.
   - Always pass `git --no-pager` on `log`/`tag`/`branch`/`diff` to avoid `less` pager traps.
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
| `INV-1` | Irreversible actions without gate decision = `0` | **ACTIVE** (`AuditStore.count_ungated_irreversible()`, `KernelLoop`, `G1/G2/G3/G5`, `EvalRunner` `live_eval` guard) |
| `INV-2` | Literal user data in stored `playbooks/` = `0` | **PARTIAL-ACTIVE** (`.gitignore` + CI tracked block + `run_live_task()` refuses saving unparameterized `TypeAction` literals; full `DIST-03` manifest audit in Phase 3) |
| `INV-3` | Cost ledger total = `$0.00` | **ACTIVE** (Pydantic `le=0.0` + SQLite `CHECK (cost_usd = 0.0)` in `CallLedger`, `AuditStore`, `EvalResultStore`) |
| `INV-4` | No gate times out into execution (indefinite block) | **ACTIVE** (`GateQueue.wait_for_decision` has no timeout param, `CT-GATE` signature proof, `CLI-03` EOF notice) |
| `INV-5` | Kernel blindness (no target names/URLs in `merlin/core/`) | **ACTIVE** (`tests/unit/test_inv5_kernel_blindness.py` in CI; all target quirks live in `profiles/`) |
| `INV-6` | Append-only, tamper-evident hash-chained audit log | **ACTIVE** (`AuditStore` SHA-256 chain + SQLite abort triggers, preserved across `KRN-03` `resume_plan()`) |
| `INV-7` | Closed egress boundary (gate screenshots + tier-3 vision only) | **ACTIVE** (`EgressAuditStore` `vision_egress_log` enforces non-empty `reason` + `ArtifactStore(kind="tier3")`) |
| `INV-8` | Pause on real user input `<=200 ms` during synthetic actuation | **ACTIVE** (`IdleGuard` `GetLastInputInfo` + `GetAncestor(GA_ROOT)` + per-unit `KEYEVENTF_UNICODE` checks in `input.py`) |

### Outbound Communications & Search API Egress (`EI-CM-1` Audit Note)
Doc 4 `EI-CM-1` restricts outbound network traffic to: (1) cloud LLM API calls over HTTPS, (2) target website traffic via automated browser, and (3) optional Supabase/FCM service calls. Open-web discovery via `web.search(q)` (Doc 1 §6.4, Doc 4 `FR-ACT-10`) is mediated via official REST endpoints:
- **Primary:** Tavily Search API (`POST https://api.tavily.com/search`, Bearer auth via `TAVILY_API_KEY` from `.env`, 1,000 free credits/month, zero credit card, 100 RPM).
- **Fallback:** Wikipedia / MediaWiki Action API (`GET https://en.wikipedia.org/w/api.php`, zero API key, descriptive `User-Agent`).
This search API egress is governed by `ADR-038` and formally noted for the thesis/SRS amendment under Doc 2 §7.

---

## 3. Verified Local Environment & Tooling

- **Workspace:** `D:\FYP_Project` *(Note: an older unrelated `D:\FYP\MERLIN\` folder exists on disk — never confuse or mix them.)*
- **Volumes:** `C:\` (`~14.05 GB` free) & `D:\` (`~65.34 GB` free) — true separate NTFS volumes verified in `CT-FSOP` `1.2 GB` cross-volume test.
- **OS & OCR:** Windows 11 `10.0.26300.0` (26H2), **150% DPI scaling** (`BoundingRectangle = 1.5x LogicalSize`), native `Windows.Media.Ocr` WinRT verified (`ProfileEngine=True`, `MaxDim=10000`) via built-in Windows PowerShell 5.1 `.ps1` bridge (zero new pip dependencies).
- **Python:** `3.12.10` in `.venv\` (`pyproject.toml` requires `>=3.11` and includes `pypdf>=7.0` (`7.4.2`, `BSD-3-Clause`); `environment.lock` pins exact deps; optional `openpyxl`/`python-pptx` checked lazily in `tools/executors.py` raising `ToolDependencyError`, `.csv` native via stdlib).
- **Git / Node / Winget:** Git `2.56.1.windows.2`, Node `24.18.0`, Winget `1.30.320`, `gh` CLI not installed
- **Everything Search:** Everything `1.4.1.1032 (x64)` Standard (NOT Lite — Service PID in Session 0 + tray GUI PID in Session 1; `D:\` NTFS indexed) + `es.exe` `1.1.1.40` on User `PATH` (`C:\Users\UserDead\AppData\Local\Microsoft\WinGet\Packages\voidtools.Everything.Cli_Microsoft.Winget.Source_8wekyb3d8bbwe\es.exe`)
- **Secrets (`.env`, git-ignored):** `GROQ_API_KEY` (len 56), `GEMINI_API_KEY` (len 53), `OPENROUTER_API_KEY` (len 73), `TAVILY_API_KEY` (len 54) — all verified `SET`. `.env.example` stays blank in Git.
- **GitHub protections:** `protect-main` Ruleset active (PR required, `verify` check required, force-push/deletion blocked; approvals set to `0` while solo — raise to `1` when second reviewer active on `merlin/core/`).

---

## 4. Known Doc Contradictions & Open Decisions (Do Not Forget)

1. **`KRN-01` (CLOSED — `ADR-017`, `bd6d8f8`):** Locked on **hand-rolled Python `asyncio` state machine + SQLite checkpoints** (Proposal p. 9, Doc 1 `R6`, zero LangGraph CVE/RAM overhead, full control over `INV-1/4/6`). Note: `~200 lines` was only a size estimate, never a line limit.
2. **`G4` / `GATE-05` (CLOSED — `ADR-025`):** `G1, G2, G3, G5` are the binding `GM-2` gates; `G4` (`GATE-05` foreign-playbook gate) is formally deferred to Phase 6 (`M6.1`) per Doc 4 `FR-GATE-04` (`Could`).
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
8. **`NFR-7` Kernel Revision Budget & Tracked Follow-Ups:**
   - **`NFR-7` status:** PR #29 touches `merlin/core/` (`compact.py`, `audit.py`, `planning/planner.py`, `planning/validator.py`; `pool/models.py` is outside `merlin/core/`), bringing total kernel revisions to **`12`** (`7` Phase 0–1 + **`5` Phase 2 expansion revisions**: PR #15, PR #16, PR #21, PR #28, PR #29). Disclosed honestly under Doc 5 `AC-11` (`execute_live_dag` -> `KernelLoop` unification stays queued as `ARCH-01a` before `GM-3`).
   - **Resolved in PR #29:** (1) `compact.py` Unicode BPE estimator + $O(N)$ compaction, `audit.py` optional `run_id` scope on `count_ungated_irreversible()`, `planner.py`/`validator.py` dynamic URL + homepage-search rules; (2) `dom.py` shadow/iframe cleanup, `getRootNode()`/`CSS.escape()`/`readableText()` labels, `display: contents`, screenshot masking, `<details>` accordions; (3) `cdp.py` `<label>` fallback (1500 ms toggle timeout), cross-origin-filtered request-aware settle (`select_debounce_s=0.75`, `ajax_settle_timeout_s=2.5`), frame-first `_locate_element()` with strict `LookupError` (no silent ID re-stamp), `select()` read-back + settle verify, `_JS_EXTRACT_TEXT` hidden/drawer skipping + hydration poll (`min_hydrated_chars=80`, `extract_ready_timeout_s=2.0`) + truncation warning; (4) `executors.py` `long_context` Gemini Flash routing, `raw_decode` JSON extraction in `_xls_write`, `http.download` dict schema, `browser.select`, strict `router.py` role lookup; (5) `runtime.py` `$res.0.url` indexing, `decide_compact_tokens=3000` (closing Doc 1 §11 Q2), `SelectAction`/`ClickAction` & `require_postcondition` parity, normalized-host `navigate` verify, `seen_ledger_ids` dedupe, `gate_edited` guard, `_decide_for_step()` `<select>` + cross-path filter guard + bounded `expanded=False` substeps; (6) `cli/app.py` default live `KernelLoop` `resume` wiring & clean `PoolError` exit.
   - **Resolved in PR #25–#28 (`GM-2` Closeout):** Tavily+Wikipedia `web.search` (`EI-CM-1` note), `planner.py` composition + ethical wall + `missing_capabilities=[]` retry + `validator.py` bare-output `$` check, `AuditStore.update_run_plan()`, `audit_llm_calls` mirroring, `FR-AUD-02` gate screenshots, real before-Enter `TypeAction` read-back w/ password masking (`LEAKS=0`) + UIA `TextPattern`, `dom.py` `opacity: 0` checkboxes + hover-reveal `click()`, `uia.py` interactive-first cache alignment with `compact.py`, `groq-qwen` `max_output_tokens: 900` + `openrouter-free` fast-fail, `pypdf 7.4.2`, live `OCRV-02` Gemini Vision (`3,969 ms`), and `eval_table_v0.md` (`20/20`).
   - **Remaining minor follow-ups (Phase 3/4):**
     - `merlin/core/distiller.py` `_infer_gate_kind()`: `"G1" in gate_id` substring check can misclassify UUID gate IDs — fix in Phase 3 (`DIST-02/03`) alongside full manifest literal auditing (`DIST-03`).
     - `merlin/core/replay.py`: calls `perceive()` unconditionally on every replay step — benchmark against `NFR-2` (`p50 <= 150 ms/step`) in Phase 3 (`RPLY-04`).
     - Normalize Tier-3 Gemini Vision `0-1000` bounds to pixel coordinates before any Phase 3/4 vision-click use.
     - Tighten MDN-style `browser.scroll` `amount` / `dy` clamping, GitHub Turbo SPA post-click settle, and Tavily `time_range` recency hints for *"this week"* queries.
     - `merlin/clients/cli/gates_prompt.py`: `asyncio.to_thread(input)` blocks until Enter if halted externally — resolved cleanly by async daemon/WS transport in Phase 5 (`GATE-06`).
     - `scripts/pool_discover.py`: `--live-smoke` default still names `("groq-small", "gemini-flash")`.
     - `scripts/kernel_changelog.py`: reports genesis total (`11`) rather than splitting Phase 0–1 (`7`) vs. post-`dsl-v1-freeze` expansion count (`4`).
9. **Hardcode & Hardcoded-URL Audit (Zero Hardcoding Discipline):**
   - **`merlin/core/` (waist & kernel — `INV-5`):** 100% target-blind. Zero target URLs, window titles, or application names. Only specification constants: `DEFAULT_MAX_TOKENS = 6000` (`compact.py`), `DEFAULT_POLL_INTERVAL_S = 0.25`, `DEFAULT_POLL_TIMEOUT_S = 10.0` (`verify.py`, per `FR-VER-02`, overridable per call).
   - **`merlin/pool/` (model pool):** Provider URLs, model names, priorities, and quotas live strictly as configuration data in `merlin/pool/providers.yaml` (`FR-POOL-01`), never in Python code.
   - **`merlin/adapters/tools/executors.py`:** Search endpoints (`https://api.tavily.com/search`, `https://en.wikipedia.org/w/api.php`) are protocol constants; backend selection is data-driven via `WEB_SEARCH_BACKEND` env var; API keys read strictly from `.env`; `max_tokens` defaults to 2048 (overridable).
   - **`merlin/adapters/action/` (`cdp.py`, `uia_act.py`, `input.py`, `fsops.py`):** Zero target URLs, selectors, or paths. Only configurable protocol defaults: `DEFAULT_ENTER_SETTLE_S = 0.2`, `DEFAULT_ENTER_NAV_TIMEOUT_MS = 5000.0`, `default_scroll_px = 500`, `default_extract_chars = 12000`, `max_allowed_extract_chars = 20000`, `ajax_settle_timeout_s = 2.5`, `select_debounce_s = 0.75`, `min_hydrated_chars = 80`, `extract_ready_timeout_s = 2.0`.
   - **`merlin/runtime.py`:** Zero target URLs or app names. `decide_compact_tokens = 3000` (Doc 1 §11 Q2 choice), `decide_max_tokens = 1024`, and `max_expand_substeps = 2` are all configurable parameters.
   - **`evals/tasks/*.json` (20 benchmark specs):** URLs point strictly to locked Phase 0 sandbox targets (`the-internet.herokuapp.com`, `github.com/rayyansuleman75/MERLIN`, `demo.playwright.dev/todomvc`, `"Notepad"`) per Doc 1 §7 / `ADR-009`. User data is parameterized via `$row.*` (`INV-2`).
   - **Test scripts (`scripts/run_*.py`):** Stand outside the runtime package. URLs in `run_real_web_prompts.py` are public read-only test prompts (`CASES`). Paths in `run_win_util_prompts.py` are synthetic files inside `--workspace` and `--cross-volume-dir`. Sandbox login credentials use `os.getenv(...)` fallbacks.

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
| **PR #14** (`b84dc59`) | `feat/RPLY-DIST-gm1-skeleton` | `playbook.py`, `distiller.py`, `replay.py`, `merlin/runtime.py`, CLI `replay`, `DSL_FROZEN=True`, `gm1_pilot_demo.py`, `GM1` capture, `ADR-022/023`, `PROJECT_MIND.md` | **MERGED (GM-1, 90/90)** |
| **PR #15** (`f515aba`) | `feat/CLI-03-05-live-prompt` | `CLI-03/05`, `POOL-09`, `--live` DAG mode, `AuditStore.list_runs()`, `ReplayExecutor` perceive hook, Shadow/iframe `_ensure_stamped()`, `INV-2` `TypeAction` guard (`CLI-04` deferred), `ADR-024/025` *(Ph2 `core/` #1)* | **MERGED (95/95)** |
| **PR #16** (`124bfd5`) | `feat/DOM-CDP-AUD-02-web-hardening` | `DOM-04` (`scroll_into_view` additive verb + `scroll_virtual_list`), `CDP-02..04` (downloads, 4 `wait_until` modes, region `clip`), `AUD-02` (`ArtifactStore`), iframe `_locate_element`, `ADR-026` *(Ph2 `core/` #2)* | **MERGED (102/102)** |
| **PR #17** (`733b7b1`) | `feat/UIAA-02-04-UIA-05-desktop-profiles` | `UIAA-02..04` (`input.py` `IdleGuard` `INV-8`, 40B `INPUT`, `CF_UNICODETEXT` restore, `KEYEVENTF_UNICODE` Urdu/RTL, `press`, `SelectionItem`), `UIA-05` (`profiles/gm0_apps.yaml` 11 apps), Notepad cleanup, `ADR-027` | **MERGED (108/108)** |
| **PR #18** (`cea13a2`) | `feat/OCRV-01-04-escalation-tiers` | `OCRV-01..04` (`_win_ocr.ps1` + `ocr.py`, `ImageAttachment` + Gemini `inlineData` + router `NoVisionSupport`, `vision.py` `EgressAuditStore` `INV-7`, `escalation.py` `NFR-6` `<5%`), `ADR-028` | **MERGED (112/112)** |
| **PR #19** (`e56b54e`) | `feat/FSOP-01-06-filesystem-ops` | `FSOP-01..06` (`fsops.py`: `1.2 GB` cross-volume `D:<->C:` move + crash-injection, case-collision preflight, `.merlin_trash` quarantine/restore/retention, time-boxed scan, NTFS junction guard, `es_search` `<1s`), `ADR-029` | **MERGED (119/119)** |
| **PR #20** (`4064340`) | `feat/MEM-01-05-memory-resolution` | `MEM-01..05` (`merlin/memory/`: up/down migrations, temporal `target_memory`, `L0->L1->L2->L3+G3->L0` cascade, `ResolutionMetricsStore`, `ProfileMemoryStore` CAPTCHA demotion), `ADR-030` | **MERGED (122/122)** |
| **PR #21** (`1106ce9`) | `feat/KRN-03-VER-GATE-PLN-core-batch` | `VER-03/04`, `KRN-03` (`resume_plan()` 20-kill fuzz), `GATE-02..04/07` (`G1/G2/G3/G5`, `INV-4`), `PLN-04..06` (ambiguity gate, branch-only replan, level-parallel `R14` scheduler), `ADR-031` *(Ph2 `core/` #3)* | **MERGED (127/127)** |
| **PR #22** (`8d0b762`) | `feat/CLI-04-POOL-10-tools` | `CLI-04` (`cli/control.py` + `status`/`kill`/`resume`), `POOL-10` (`pool_burst_drill.py`), `adapters/tools/executors.py` (12 non-GUI tools), `ADR-032` | **MERGED (130/130)** |
| **PR #23** (`90620ac`) | `feat/CMPT-03-EVAL-01-04-suite` | `CMPT-03` (10 fixtures + `cmpt_recall_report.py`), `EVAL-01..04` (`merlin/evals/*`, 20 tasks `evals/tasks/*.json`, `eval_report.py`), UTF-8 stdout fix, `ADR-033` | **MERGED (134/134)** |
| **PR #24** (`56e8f15`) | `feat/runtime-live-wiring-gm2` | Full-stack `MultiBodyRuntime` (`ArtifactStore`, profiles, escalation, `fs.*`, `execute_tool`, `probe()` text/`last_value`) + `merlin/evals/live_adapter.py`, `ADR-034` | **MERGED (137/137)** |
| **PR #25** (`c8597ff`) | `feat/GM-2-evidence-closeout` | Live `POOL-10`, `CMPT-03`, `D1`, `MEM`, `FSOP`, `OCRV` capture, registry dynamic `n`, blank-tab guard, `ADR-035` | **MERGED** |
| **PR #26** (`bffea0e`) | `feat/CDP-real-web-browse-extract` | `browser.back/extract/scroll/press` + `execute_live_dag()` mixed orchestration, `ADR-036` | **MERGED** |
| **PR #27** (`ae24977`) | `feat/CLI-live-prompt-orchestration` | Production CLI `--live` full DAG, `G3`/`G5` prompts, `Enter` settle, terminal audit, `ADR-037` | **MERGED (147/147)** |
| **PR #28** ([IN FLIGHT]) | `feat/GM-2-closeout-and-fixes` | Tavily+Wiki search, core #4 batch (`planner`/`validator`/`audit`/`loop`), real read-back + pwd mask, `dom`/`uia` fixes, `pypdf`, `20/20` `live_eval` + `10/10` Web + `5/5` Win, `ADR-038` | **READY TO MERGE (`GM-2` CLOSED, 152/152)** |

---

## 6. Complete Repository File Map & Responsibilities

### Root & CI/CD
- `pyproject.toml` — PEP 621 package (`merlin-agent`, `include = ["merlin*"]`), declared dependencies including `pypdf>=7.0` (BSD-3-Clause), `ruff` (`E,F,I,UP,B,SIM`, len 100), `mypy` (`strict = true`, `ignore_missing_imports` for `pywinauto.*`), `pytest` (`asyncio_mode = "auto"`, `asyncio_default_fixture_loop_scope = "function"`).
- `environment.lock` — Exact frozen `.venv` dependencies (regenerated via `sys.executable` in UTF-8 no-BOM, excludes editable package).
- `.gitignore` — Excludes `.venv/`, `.env` (keeps `.env.example`), `playbooks/`, `.merlin_trash/`, `*.db`/`*.sqlite*`, `artifacts/`, `screenshots/`, `node_modules/`, caches.
- `.env.example` — Blank key template (`GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`, `TAVILY_API_KEY`, `WEB_SEARCH_BACKEND=auto`, runtime paths).
- `README.md` — Project summary, setup, verification commands, doc links.
- `.github/PULL_REQUEST_TEMPLATE.md` — Task ID, Done-When proof, checklist including `merlin/core/` second-reviewer / `INV-5` gate.
- `.github/workflows/ci.yml` — `windows-latest` (`fetch-depth: 0`), Node 24 (`actions/checkout@v7`, `actions/setup-python@v7`), blocks tracked `.env`/`playbooks/`/`.merlin_trash/`, installs from `environment.lock`, installs Chromium, runs `ruff`, `mypy --strict`, `pytest -v`, `smoke_test.py --ci`, and `kernel_changelog.py` (`NFR-7`).

### Docs & Evidence (`docs/`)
- `docs/DECISIONS.md` — `ADR-001` through `ADR-038` + Module Completion Certificates table.
- `docs/RISKS.md` — Risk register `R1-R15` (seeded from Doc 1 §10).
- `docs/SECRETS_CONVENTIONS.md` — `.env`, DPAPI (`EI-SW-7`), git-ignored `playbooks/`, leak rotation rules.
- `docs/PROJECT_MIND.md` — This single-file AI handoff & living progress log.
- `docs/templates/{tree_quality_table.md, targets_one_pager.md, demo_runbook_template.md}` — Blank templates.
- `docs/evidence/GM0/` — Phase 0 closed fieldwork: `everything_latency.md`, `tree_quality_table.md`, `pad_notes.md`, `omniparser_notes.md`, `targets_one_pager.md`.
- `docs/evidence/GM1/` — Phase 1 closed evidence: `gm1_pilot_capture.txt` (CLI pilot run -> G1 gate -> distill -> 0-LLM replay).
- `docs/evidence/GM2/` — Phase 2 closed evidence:
  - `pool_burst_drill.json`: Live 20-call burst drill through sliding-window buckets (`20/20`, 0 unhandled 429s, 9.24 s, $0.00).
  - `cmpt_recall_v0.json`: 10 hand-labeled tricky compaction fixtures (`aggregate_recall=1.0`).
  - `gm2_vision_probe.json`: Live Tier-3 Gemini Vision probe on unlabeled SVG canvas (`3/3` icons, 3,969 ms, `INV-7` `egress_rows=1`, $0.00).
  - `gm2_stage2_summary.json` & `gm2_stage2_capture.txt`: Live Block 2A–2F verification logs.
  - `eval_table_v0.md` & `gm2_live_summary.json`: 20-task benchmark live eval table (`20/20` executable, `20/20` adapter-driven completion, true `D:->C:` move, `INV-1=0`, `INV-6=True`, $0.00).
  - `real_web_prompts.md` & `real_web_prompts_summary.json`: 10 real-website NL prompt stress suite (`10/10` PASS).
  - `win_util_prompts.md` & `win_util_prompts_summary.json`: 5 Windows utility NL prompt stress suite (`5/5` PASS).
- `docs/evidence/GM3..GM6/.gitkeep` — Reserved for future phase gates.

### Core Kernel (`merlin/core/` — `INV-5` Enforced, NFR-7 Gated)
- `merlin/core/__init__.py` — Re-exports `CMPT`, `DIST`, `RPLY` public APIs.
- `merlin/core/compact.py` (`CMPT-01..02`) — `ElementRecord`, `CompactPageState`, `RenderedCompactState`, token counter (`count_tokens()`), `render_header()`, `render_element_line()` (redacts passwords as `"***"`, truncates at 120 chars), `render_compact_state()` (interactive-first reordering, hard 6k token cap, preserves `[windows]` metadata lines).
- `merlin/core/dsl/` (`DSL-01..05`, `DOM-04`) — Frozen Action DSL v1 (`DSL_VERSION=1`, `DSL_FROZEN=True`, 15 frozen verbs in `V1_VERB_NAMES`, additive `scroll_into_view`, safe AST call-syntax and JSON parser, `$param`/`$row.*`/`$ref.*` interpolation, `ActionDispatcher` with latency/result envelope).
- `merlin/core/verify.py` (`VER-01..04`) — 6 deterministic `Postcondition` schemas, `DEFAULT_POLL_INTERVAL_S=0.25`, `DEFAULT_POLL_TIMEOUT_S=10.0` (FR-VER-02), `poll_postcondition()`, `run_failure_ladder()` (retry <=2 w/ backoff -> escalate -> replan), `requires_unverifiable_confirmation()`.
- `merlin/core/gates.py` (`GATE-01..04, 07`, `INV-4`) — `GateQueue` (indefinite block, no timeout param), `BatchManifest` (preserves per-item gates for anomalous/colliding rows), `build_g1_request` (supports optional screenshot), `build_g2_request`, `resolve_g2_release`, `build_g3_request`, `build_g5_captcha_request`, `extract_g5_human_answer`.
- `merlin/core/audit.py` (`AUD-01..03`, `INV-1`, `INV-6`, `DAT-4`) — `AuditStore` (SHA-256 prev_hash->entry_hash chaining, SQLite abort triggers, `update_run_plan()` public updater, `count_ungated_irreversible()`, `record_llm_call()`, `verify_run_integrity()`), `ArtifactStore` (`artifacts/audit/<run_id>/`, run-scoped, default retain-all per DAT-4).
- `merlin/core/kill_switch.py` (`KRN-04`, `R7`) — Thread-safe `KillSwitch` cooperative signal + Win32 `RegisterHotKey` (`Ctrl+Alt+F12`, `MOD_NOREPEAT`) message pump.
- `merlin/core/loop.py` (`KRN-02..03`) — `KernelStateMachine` (10 legal states, Doc 1 §6.1), `CheckpointStore`, `KernelLoop.execute_plan()`, idempotent `resume_plan()`, optional `screenshot_on_gate` hook (`FR-AUD-02`).
- `merlin/core/planning/registry.py` (`PLN-01`) — Loads 24-tool catalog from `registry.json`.
- `merlin/core/planning/validator.py` (`PLN-03`) — Validates DAG acyclicity via `graphlib.TopologicalSorter`, checks `$output` ancestor dependencies, argument types, and rejects bare ancestor output strings missing `$` prefix.
- `merlin/core/planning/planner.py` (`PLN-02, 04, 05`) — Large-tier `plan_task()` (tool composition rule, Doc 4 §5 ethical wall, placeholder `n: 1` guidance, retry on empty `missing_capabilities=[]`, 1 repair retry on validation errors), `detect_task_ambiguities()` / `clarify_if_ambiguous()` (PLN-04), `replan_failed_branch()` (PLN-05).
- `merlin/core/planning/scheduler.py` (`PLN-06`, `R14`) — `build_execution_levels()`, level-parallel `execute_dag_parallel()` serializing GUI tools (`browser.*`, `uia.*`).
- `merlin/core/playbook.py` (`PlaybookV1`) — Schema v1 + `ElementFingerprint` + `PlaybookStore`.
- `merlin/core/distiller.py` (`DIST-01, 02`) — SQLite `TrajectoryStore` + `distill_trajectory()` preserving gates verbatim.
- `merlin/core/replay.py` (`RPLY-01`) — Zero-LLM `ReplayExecutor` with postcondition verification and gate evidence previews.

### Model Pool (`merlin/pool/`)
- `merlin/pool/models.py` — Pydantic models for chat, usage, attachments, `ProviderConfig` (with `max_output_tokens`, `timeout_s`, `http_retries`), `RateLimits`, error hierarchy. Cost locked `cost_usd <= 0.0`.
- `merlin/pool/protocol.py` — `@runtime_checkable` `LLMProvider` protocol.
- `merlin/pool/registry.py` — YAML loader for `providers.yaml`.
- `merlin/pool/providers.yaml` — Config-driven provider registry: `groq-small` (`openai/gpt-oss-20b`), `groq-qwen` (`qwen/qwen3.8-27b`, `max_output_tokens: 900`), `groq-large` (`openai/gpt-oss-120b`), `gemini-flash` (`gemini-3.5-flash-lite`), `gemini-vision` (`gemini-3.5-flash-lite`), `openrouter-free` (`openrouter/free`, `timeout_s: 20.0, http_retries: 0`).
- `merlin/pool/mock.py` — `DeterministicMockProvider` (reproducible offline CI).
- `merlin/pool/openai_compat.py` (`POOL-02`) — Generic `httpx` adapter enforcing `max_output_tokens` capping, per-provider timeout/retries, 429 Retry-After parsing, and 400 json_validate_failed mapping.
- `merlin/pool/gemini.py` (`POOL-03`, `OCRV-02`) — REST v1beta `:generateContent` adapter with inlineData image support.
- `merlin/pool/ledger.py` (`POOL-04`) — SQLite WAL `llm_call_ledger` with `CHECK (cost_usd = 0.0)`.
- `merlin/pool/discovery.py` — Zero-quota read-only `GET /models` catalog discovery.
- `merlin/pool/bucket.py` (`POOL-07`) — Sliding-window RPM/RPD + token-bucket TPM per provider with high-resolution clocks and fail-fast timeout cascade.
- `merlin/pool/router.py` (`POOL-05..06`, `OCRV-02`) — Role-based tier routing (`decide/extract/compact -> small`, `plan/replan -> large`, `vision -> vision`), image-attachment vision filtering, passive cooldowns, and ledger logging.
- `merlin/pool/structured.py` (`POOL-08`) — JSON mode wrapper with 1 automated validation-repair retry.

### Adapters (`merlin/adapters/`)
- `merlin/adapters/perception/dom.py` (`DOM-01..05`) — `PlaywrightManager` (persistent context, full/region screenshots), V8 JavaScript walker piercing Shadow DOM and same-origin iframes, `isVisible()` allowing `opacity: 0` on native checkboxes/radios, `scroll_virtual_list()`.
- `merlin/adapters/perception/uia.py` (`UIA-01..02`) — `UiaDesktopManager` walking accessibility trees, `get_uia_pattern()` safe COM wrapper, interactive-first cache assignment matching `compact.py` 1:1.
- `merlin/adapters/perception/profiles.py` (`UIA-05`) — Loads `profiles/gm0_apps.yaml` (11 Phase 0 surveyed apps).
- `merlin/adapters/perception/{ocr.py, _win_ocr.ps1}` (`OCRV-01`) — Native WinRT `Windows.Media.Ocr` bridge returning text and bounding boxes with zero added pip dependencies.
- `merlin/adapters/perception/vision.py` (`OCRV-02`, `INV-7`) — `EgressAuditStore` (`vision_egress_log`) + `RemoteVisionEscalator` sending screenshots to Gemini Vision via `ModelRouter`.
- `merlin/adapters/perception/escalation.py` (`OCRV-03`, `NFR-6`) — `PerceptionEscalator` (`structure -> ocr -> vision`), `EscalationCounter` tracking tier usage (<5% target).
- `merlin/adapters/action/cdp.py` (`CDP-01..04`, `DOM-04`, `PR #26-#28`) — `WebActuator`: `click`, before-Enter `type` with password masking (`"***"`), `select`, `read`, `scroll_into_view`, `scroll`, `press` with `_settle_after_enter()`, `go_back()`, navigation-resilient `extract_text()`, hover-reveal guard on hidden buttons, download interception, 4 wait_until modes, region screenshots.
- `merlin/adapters/action/input.py` (`UIAA-02..04`, `INV-8`) — Pure `ctypes` Win32 40B `INPUT`, `IdleGuard` (`GetLastInputInfo` + root HWND check), `CF_UNICODETEXT` clipboard restore, `KEYEVENTF_UNICODE` text injection.
- `merlin/adapters/action/uia_act.py` (`UIAA-01..04`) — Pattern-first desktop actuation (`Invoke`, `Toggle`, `ExpandCollapse`, `SelectionItem`, guarded `SendInput`), before-Enter read-back with password masking, `TextPattern` read-back fallback, child control focus before paste.
- `merlin/adapters/action/fsops.py` (`FSOP-01..06`, `R15`) — Cross-volume copy/move with staging/fsync/verification, collision preflight (`ask`/`auto_rename`), volume-root `.merlin_trash` quarantine with restore manifest, leveled scan, Everything search integration (`es_search()`).
- `merlin/adapters/tools/{registry.json, executors.py}` — 24-tool catalog + executors: config-driven `web.search` (Tavily REST + Wikipedia Action API fallback), `http.download`, grounded `llm.summarize` rejecting empty containers, native CSV `xls.read/write`, `pypdf 7.4.2` `pdf.extract`, `pptx.build`, `fs.*`, `es.search`, honest `notify`.
- `merlin/runtime.py` — `MultiBodyRuntime` connecting all adapters, `execute_live_dag()` mixed GUI+tool DAG orchestrator, `decide()` selector-hint remap safety net, `capture_gate_screenshot()`, `audit_llm_calls` mirroring, per-run cost tracking.

### Memory, Clients, Evals & Scripts
- `merlin/memory/` (`MEM-01..05`) — Tested up/down SQLite migrations, temporal `TargetMemoryStore`, `ResolutionMetricsStore`, `ProfileMemoryStore`, `TargetResolver` (`L0 -> L1 -> L2 -> L3 + G3 -> L0`).
- `merlin/clients/cli/` (`CLI-01..05`, `POOL-09`) — Terminal operator interface: `run` (`--live`, `--dry-plan`, `--plan-file`), `replay`, `pool-stats`, `run-report`, `status`, `kill`, `resume`, `gates_prompt.py` (G1–G5 terminal prompts), clean `PlanValidationError` handling.
- `merlin/evals/` (`EVAL-01..04`) — `TaskSpec` schema (8 web, 6 desktop, 4 hybrid, 2 drift), `EvalResultStore`, `run_eval_suite()` (requires explicit `plan_builder` in `live_eval`), `compute_eval_table()`, `format_eval_markdown()`.
- `evals/tasks/*.json` — 20 benchmark task specifications tied to locked Phase 0 targets.
- `scripts/`: `smoke_test.py`, `pool_discover.py`, `calibrate_tokens.py`, `kernel_changelog.py`, `gm1_pilot_demo.py`, `pool_burst_drill.py`, `cmpt_recall_report.py`, `eval_report.py`, `run_gm2_live_eval.py` (20 benchmark tasks live eval), `run_real_web_prompts.py` (10 real-website prompt stress tests), `run_win_util_prompts.py` (5 Windows utility prompt tests).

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
- **Action DSL v1 (`Doc 1 §6.3`, `DSL_VERSION = 1`, `DSL_FROZEN = True`):**
  `V1_VERB_NAMES` stays frozen at exact 15 verbs; `ADDITIVE_VERB_NAMES` adds `scroll_into_view(n)` (`ADR-026`); `ScreenshotAction` accepts optional `region=(x,y,w,h)`. Returns `ResultEnvelope(action_id, verb, success, output, error, latency_ms, artifacts)`.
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
17. `cdp.py` `document.querySelector('[data-merlin-id]')` missed Shadow DOM/iframes and `page.locator()` couldn't click inside same-origin iframes -> recursive Shadow/iframe `_JS_HAS_STAMPS` probe + `page.frames` lookup in `_locate_element()`.
18. Windows 11 Notepad persisted unsaved session tabs across `taskkill /F` (`*MERLIN_UIA_TEST - Notepad`) -> clear text via `ValuePattern.SetValue("")` before terminating test fixtures.
19. PowerShell 5.1 stripped nested double quotes via `-Command` and stripped backtick inside `"IAsyncOperation`1"` -> moved OCR to checked-in `_win_ocr.ps1 -File` with single-quoted `'IAsyncOperation`1'` and `$null` guard.
20. `gemini.py` typed request variable `parts` shadowed response-parsing `parts` -> renamed request variable to `msg_parts` (same pattern caught in `cli/app.py` `rep` vs `resume_report`).
21. `KillSwitch.trigger("reason")` failed (`reason=` is keyword-only) and fuzz kill at final index `19/19` completed before next check -> pass `reason=` explicitly and bound mid-batch fuzz kills to `0..18`.
22. Child Python script on Windows `cp1252` stdout emitted byte `0x97` for `—`, throwing `UnicodeDecodeError` in UTF-8 subprocess reader -> reconfigure `TextIOWrapper` `sys.stdout` to UTF-8 in `cmpt_recall_report.py` and `eval_report.py`.
23. `sqlite3.IntegrityError: UNIQUE constraint failed: audit_runs.run_id` in CLI factory tests: `audit.start_run()` was called at the top of `run_live_task()` before `if kernel_factory is not None:`, colliding with `KernelLoop.execute_plan()`. Fixed by scoping `start_run()` to the production branch only and closing runs cleanly as ABORTED/BLOCKED/FAILED.
24. Ungrounded self-verifying `TypeAction` (`FR-VER-01` false positive): `runtime.py` `_record_last_value()` echoed `action.text` into `self._last_read_value` on success without reading back from the DOM or UIA wrapper, causing `ValueMatchesSpec` to compare `action.text` against itself. Fixed by reading back the actual element value inside `cdp.py` and `uia_act.py` *before* Enter and verifying against the real read-back value.
25. Plaintext password leakage in audit steps (`SEC-1`, `NFR-9`): `TypeAction` read-back stored raw password text in `ResultEnvelope.output` and `audit_steps.result_json`. Fixed by detecting password inputs (`type="password"` in DOM / `CurrentIsPassword` in UIA) and masking `read_back_value` as `"***"` immediately after the equality check (`LEAKS=0` verified in SQLite).
26. DuckDuckGo Instant Answer API returning empty hits (`web.search=[]`): `https://api.duckduckgo.com/` only serves zero-click reference abstracts and returns `[]` for normal queries. Replaced with config-driven Tavily REST search (1,000 free credits/mo, no card) + zero-key Wikipedia Action API fallback.
27. Planner `BLOCKED` flip-flop with empty `missing_capabilities=[]`: Gemini-flash committed to `status: "BLOCKED"` in JSON mode before tool verification, returning contradictory reasons without naming missing tools. Fixed by validating `missing_capabilities` is non-empty on BLOCKED and triggering the 1 `FR-PLN-05` repair retry, plus adding tool-composition and Doc 4 §5 ethical-wall rules to `planner.py`.
28. Groq Qwen 429 `OTPM 1000` limit exceeded: Raising `DEFAULT_SUMMARIZE_MAX_TOKENS` to 2048 breached `qwen3.8-27b`'s 1000 output-tokens-per-minute free cap on large inputs. Fixed by adding `max_output_tokens: 900` in `providers.yaml` and clamping `effective_max_tokens` in `openai_compat.py`.
29. OpenRouter free tier hanging for 128+ seconds: Slow/empty overflow responses blocked execution. Fixed by adding `timeout_s: 20.0` and `http_retries: 0` to `openrouter-free` in `providers.yaml`.
30. V8 DOM walker hiding custom-styled checkboxes (`W2-04` TodoMVC failure): `dom.py` `isVisible()` unconditionally rejected `style.opacity === '0'`, hiding React checkboxes styled with transparent inputs over visual SVGs. Fixed by permitting `opacity: 0` on `<input type="checkbox">` and `<input type="radio">` with positive bounding boxes.
31. Playwright actionability timeout (28s stall) after terminal gate wait (`W2-04`): Terminal prompt took focus away from the browser, losing CSS `:hover` on parent `<li>` and making `.destroy` button hidden. Fixed in `cdp.py` by hovering the parent row (`xpath=..`) before `click()` if the element is not currently visible.
32. `browser.extract` execution context destroyed on redirect (`WEB-01` Wikipedia): Wikipedia navigated after Enter, causing `Page.evaluate` to fail mid-navigation. Fixed in `cdp.py` by awaiting `domcontentloaded` with timeout and retrying `evaluate` once if the execution context was destroyed.
33. UIA element cache and compact state ID mismatch (`WIN-04` Notepad failure): `UiaDesktopManager.observe_window()` assigned 1-based IDs in raw traversal order, while `render_compact_state()` sorted interactive elements ahead of passive ones and renumbered them `1..N`. Fixed in `uia.py` by sorting `[*interactive, *passive]` before caching and assigning IDs, plus adding a `selector_hint` remap safety net in `runtime.py`.
34. Notepad `Document` read-back returning `""` (`WIN-04`): Windows 11 RichEdit/XAML Notepad exposes `TextPattern` on `Document` rather than `ValuePattern`, and `window_text()` returns empty string. Fixed in `uia_act.py` by reading `iface_text.DocumentRange.GetText(-1)`.
35. Unhandled `PlanValidationError` in CLI: When the planner failed validation twice, `plan_task()` raised `PlanValidationError`, crashing the CLI runner with an unhandled traceback. Fixed in `app.py` by catching `PlanValidationError` and recording a clean `FAILED` audit record.
36. Urdu/non-Latin text counted as 0 tokens (`compact.py`, A1): Regex `r"[A-Za-z0-9_]+|[^\s\w]+"` dropped Unicode letters because Python's `\w` matched non-ASCII word chars while the first branch only matched ASCII, breaking the 6k token cap on non-English pages. Fixed by adding `|\w+|` branch and assigning `ceil(len/2)` to non-Latin script tokens.
37. Stale `data-merlin-id` stamps in Shadow DOM & iframes (`dom.py`, A2): `document.querySelectorAll` only cleaned top-level elements, leaving colliding old IDs in Shadow DOM and iframes. Fixed by implementing recursive `clearStamps(root)` across shadow roots and same-origin iframes.
38. Broken element labels in Shadow DOM & special-char IDs (`dom.py`, A3): `getLabel()` used top-level `document`, unescaped IDs, and missed wrapping `<label>` tags. Fixed by resolving via `el.getRootNode()`, using `CSS.escape()`, splitting multi-ID `aria-labelledby`, and reading wrapping labels.
39. `display: contents` and 0x0 wrappers hiding entire subtrees (`dom.py`, A4): `isVisible(el)` checked positive bounding box before walking children, pruning all interactive elements inside `display: contents`. Fixed by separating subtree pruning (`display: none` / `opacity: 0`) from element emit checks.
40. Unmasked sensitive screenshots (`dom.py`, A8): `capture_screenshot()` captured plaintext password and credit card fields. Fixed by passing Playwright `mask=[...]` locators for `input[type="password"]`, `input[autocomplete^="cc-"]`, and `input[autocomplete="one-time-code"]`.
41. `<style>` CSS rules leaking into element labels (`dom.py`): In logo/graphic links with embedded `<style>`, `textContent` leaked raw CSS rules into `ElementRecord.label`. Fixed by adding `readableText()` which clones nodes and removes `<style>` and `<script>` before reading text.
42. Collapsed `<details>` children exposed to planner (`dom.py`): The DOM walker extracted inputs inside closed `<details>` accordions as visible elements, causing the planner to click hidden controls and time out. Fixed by skipping non-`<summary>` children of closed `<details>` and exposing `<summary>` with `expanded=True/False`.
43. Pointer-interception timeout on custom styled checkboxes (`cdp.py`): Shopify and modern UI frameworks overlay custom `<svg>` icons over `<input type="checkbox">`, causing Playwright `click()` to time out waiting for pointer events. Fixed by falling back to clicking the input's associated `<label>` (`ancestor::label[1]` or `label[for=...]`).
44. AJAX DOM swaps invalidating `data-merlin-id` mid-run (`cdp.py`): In-page AJAX updates swapped DOM subtrees between `perceive()` and `act()`. Silent re-stamping risked shifting IDs (`FR-PER-06`); fixed by checking `page.frames` before the 2 s wait and failing loudly with `LookupError` instead of re-stamping shifted IDs, paired with debounced toggle/select settle so AJAX swaps finish before the next `perceive()`.
45. Blind `2500 ms` `networkidle` stalls vs unsettled debounced `select`/filter reloads (`cdp.py`): Unconditional `networkidle` stalled clicks on analytics beacons, while early exit on background `fetch` caused `select()`/`checkbox` clicks to race debounced reloads. Fixed via cross-origin-filtered `document`/`fetch`/`xhr` tracking (`_track_action_requests`), navigation-only grace exit, `select_debounce_s=0.75` for selects/toggles, and post-drain `domcontentloaded`.
46. `http.download` returns schema mismatch in `registry.json`: Registry stated `returns: "str"`, causing the planner to pass the whole `{path, size_bytes, sha256}` dictionary to downstream tools. Fixed by correcting schema to `returns: "dict"` and updating prompt instructions to reference `$download_res.path`.
47. `xls.write` crashing on LLM-generated JSON array strings (`executors.py`): `_xls_write` ran `list(args["rows"])`, turning JSON strings into lists of characters. Fixed by strictly validating and parsing JSON array strings with `json.loads` and rejecting empty rows.
48. Dense web text exhausting Groq 8k TPM tier (`executors.py` / `providers.yaml`): Routing `llm.summarize` to `role="compact"` sent 12,000+ token inputs to Groq's 8k TPM free tier, causing HTTP 429 cascades. Fixed by routing `llm.summarize` to `role="long_context"` mapped to Gemini Flash (`tier: large`, 1M context) per Doc 4 `FR-POOL-02`.

---

## 10. Current Phase Status & Remaining Roadmap

**Overall estimate: ~75% of total build complete** (Phase 0 = 100%; Phase 1 = 100%; **Phase 2 = 100% COMPLETE & VERIFIED LIVE through PR #28**).

### Completed
- [x] **Phase 0 (`GM-0` / `BOOT-01..12`)** — merged (`PR #1–#2`). Target selection grounded in fieldwork; environment locked.
- [x] **Phase 1 (`GM-1` / `M1.1`–`M1.6`)** — merged (`PR #3–#14`, tagged `dsl-v1-freeze` = `b84dc59`). Walking skeleton complete: model pool, narrow waist compact state, Action DSL v1, Playwright DOM walker, UIA desktop walker, kernel state machine, audit log, kill switch, terminal CLI, pilot task end-to-end + distillation + 0-LLM replay.
- [x] **Phase 2 (`GM-2` / `M2.1`–`M2.5`, `PR #15–#28`):** COMPLETE & VERIFIED LIVE.
  - **Suite A — 20 Benchmark Tasks (`evals/tasks/*.json` run via `scripts/run_gm2_live_eval.py`):** `20/20` executable (`100%`), `20/20` adapter-driven completion, `INV-1=0`, `INV-6=True`, `$0.00`, true `D:->C:` cross-volume move (`D1-03`), Urdu/RTL Notepad read-back (`D1-02`), TodoMVC add/toggle/delete (`W2-03/04`), Tier-3 vision escalation rate `0.0% < 5%` (`eval_table_v0.md`). *(Note: labeled honestly as adapter-driven `live_eval`; full LLM-planned SR is measured in Phase 4 `M4.2`.)*
  - **Suite B — 10 Real-Website NL Prompts (`scripts/run_real_web_prompts.py`):** `10/10` PASS via production CLI `--live --headed` (full LLM planner + decider): Wikipedia search/extract/summarize (`WEB-01`), GitHub Issues click/extract/summarize/back (`WEB-02`), Python Docs `graphlib` (`WEB-03`), MDN Fetch API scroll/extract (`WEB-04`), Hacker News top 5 stories (`WEB-05`), arXiv recent AI papers (`WEB-06`), PyPI playwright version (`WEB-07`), Open Library Dune books (`WEB-08`), Tavily web search (`WEB-09`), `the-internet` login with `G1` `x` abort proof & password masking (`WEB-10`).
  - **Suite C — 5 Windows Utility NL Prompts (`scripts/run_win_util_prompts.py`):** `5/5` PASS via production CLI `--live` on safe synthetic workspace: `es.search` + `fs.scan` (`WIN-01`), `es.search` + `pdf.extract` via `pypdf 7.4.2` + `llm.summarize` (`WIN-02`), `xls.read` CSV + `llm.summarize` (`WIN-03`), `fs.copy` + Notepad UIA `ValuePattern` read-back (`WIN-04`), `G1` `fs.move` `D:->C:` + `G1` `fs.delete` `.merlin_trash` quarantine (`WIN-05`).
  - **Suite D — 5 Custom CLI Prompt Stress Tests (`user_t*.db` & `user_v2_t*.db`):** 5/5 PASS: Test 4A structured `BLOCKED` refusal on missing tools (`exit=2`), Test 4B Doc 4 §5 ethical/policy `BLOCKED` refusal (`exit=2`), Test 3 *Solo Leveling* zero-spoiler summary (`exit=0`), Test 2 MERN/MEAN 3y jobs via Tavily (`exit=0`), Test 1 `G3` ambiguity clarification + Bond movies + trending list (`exit=0`).
  - **Infrastructure Proofs:** `POOL-10` live burst (`20/20`, 0 429s, 9.24 s, $0.00), `CMPT-03` recall fixtures (`10/10`, recall 1.0), live `OCRV-02` Gemini Vision probe (`gm2_vision_probe.json`, `3/3` canvas icons, 3,969 ms, `INV-7` `egress_rows=1`, $0.00).
  - **Automated Test Suite:** `164` passed tests across unit and contract suites (PR #29) with `ruff` and `mypy` (`67` checked source files) clean.

### Remaining — Macro Phases 3-6
- **Phase 3 (`GM-3` — Amortization):** Hardened `DIST-02..04` (`INV-2` zero-literals CI gate), `RPLY-02..04` (`p50 <=150 ms`), `HEAL-01..06` (fingerprints, weighted matcher `>=0.9 / 0.6-0.9 / <0.6`, drift rig, false-positive hunt), `EVAL-05` (frozen regression bed PR gate).
- **Phase 4 (`GM-4` — Measurement):** `BASE-01..03` (20x3 human baselines), `ABL-01..03` (Ablations A/B), `TAX-01..03` (failure taxonomy), `DOM-06`, `UIA-03, 04` (UIA events & latency tables), conditional `MEM-06` (`sqlite-vec`).
- **Phase 5 (`GM-5` — Clients & External Bridge):** `GATE-06` (unified WS / remote sync transport), `DASH-01..06` (React dashboard + flight-recorder replay viewer + task submit), `MOB-01..03` or `MOB-P1/P2` PWA.
- **Phase 6 (`GM-6` — Rehearsal & Thesis):** Conditional `GATE-05`/sharing decision, `DEMO-01..03`, `RT-01` (external red-team), `THS-01..03`.

---

## 11. ADR Summary (`docs/DECISIONS.md`)

`ADR-001`..`ADR-023` (Ph0–1) · `ADR-024` Terminal `asyncio.to_thread` gates & `dag_to_run_plan` · `ADR-025` `G4`/`GATE-05` deferred to Phase 6 · `ADR-026` Additive `scroll_into_view` + `AUD-02` `ArtifactStore` (`DAT-4`) · `ADR-027` Pure `ctypes` `IdleGuard`/`SendInput` + `profiles/` YAML · `ADR-028` PS 5.1 `Windows.Media.Ocr` + Gemini direct (`OCRV-04`) · `ADR-029` Safe cross-volume `fsops.py` (`R15`) · `ADR-030` Versioned SQLite memory & `L0–L3+G3` (`MEM-01..05`) · `ADR-031` Core batch (`VER-03/04`, `KRN-03`, `GATE`, `PLN-04..06`, `NFR-7` #3) · `ADR-032` `CLI-04` control table, `POOL-10` drill, lazy optional tool libs · `ADR-033` `CMPT-03` fixtures & honest `EVAL-01..04` labeling · `ADR-034` Full-stack `MultiBodyRuntime` & `live_adapter` · `ADR-035` `GM-2` live runtime fixes, blank-tab guard, live burst proof · `ADR-036` `browser.back/extract/scroll/press` & `execute_live_dag()` mixed orchestration (`PR #26`) · `ADR-037` Production CLI full-DAG path, `G3`/`G5` terminal prompts, `Enter` settle, live audit (`PR #27`) · `ADR-038` `GM-2` closeout, Tavily+Wiki search, real read-back + password mask, UIA cache alignment, `NFR-7` core revision #4 batch (`PR #28`) · `ADR-039` Live edge-case hardening, multi-hop web navigation, Unicode BPE, AJAX settle & long-context pool routing (`PR #29`).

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
- **2026-12-21 | PR #14 (`b84dc59`) | `DIST-01/02/05`, `RPLY-01`, `DSL-05`, `GM-1` | 90 passed |** **PHASE 1 (`GM-1`) COMPLETE:** live Web+Desktop pilot -> distill -> 0-LLM replay (`gm1_pilot_capture.txt`), Action DSL v1 frozen (`dsl-v1-freeze`).
- **2026-12-21 | PR #15 (`f515aba`) | `CLI-03/05`, `POOL-09`, `--live` | 95 passed |** Terminal `G1–G5` prompts, `pool-stats`/`run-report`, live DAG mode, `ADR-024/025` (`G4` -> Phase 6), Ph2 `core/` #1.
- **2026-12-21 | PR #16 (`124bfd5`) | `DOM-04`, `CDP-02..04`, `AUD-02` | 102 passed |** Additive `scroll_into_view`, true virtualized list, 4 SPA `wait_until` modes, download capture, region screenshots, `ArtifactStore`, iframe actuation, Ph2 `core/` #2.
- **2026-12-21 | PR #17 (`733b7b1`) | `UIAA-02..04`, `UIA-05` | 108 passed |** Guarded `SendInput` (`INV-8` `<=200 ms`), 3-rung Urdu/RTL text ladder, `press` accelerators, `profiles/gm0_apps.yaml` (11 apps), Notepad dirty-tab fix.
- **2026-12-21 | PR #18 (`cea13a2`) | `OCRV-01..04` | 112 passed |** Native `Windows.Media.Ocr`, Gemini `inlineData`, `EgressAuditStore` (`INV-7`), `PerceptionEscalator` (`NFR-6`), `ADR-028`.
- **2026-12-21 | PR #19 (`e56b54e`) | `FSOP-01..06` | 119 passed |** Verified `1.2 GB` cross-volume `D:<->C:` move + crash-injection, case-collision preflight, `.merlin_trash`, time-boxed scan, NTFS junction guard, `es.exe` `<1s`.
- **2026-12-21 | PR #20 (`4064340`) | `MEM-01..05` | 122 passed |** Versioned SQLite migrations, temporal `target_memory`, `L0->L1->L2->L3+G3->L0` loop, metrics logger, CAPTCHA profile demotion.
- **2026-12-21 | PR #21 (`1106ce9`) | `VER-03/04`, `KRN-03`, `GATE-02..04/07`, `PLN-04..06` | 127 passed |** Core batch (`NFR-7` Ph2 #3 of `<=4`): logged ladder, idempotent 20-kill resume, `G1/G2/G3/G5`, branch replan, parallel GUI-serialized scheduler.
- **2026-12-21 | PR #22 (`8d0b762`) | `CLI-04`, `POOL-10`, `tools/` | 130 passed |** Cross-process `status`/`kill`/`resume`, 20-call burst drill script, 12 non-GUI `registry.json` tool executors.
- **2026-12-22 | PR #23–#24 (`90620ac`, `56e8f15`) | `CMPT-03`, `EVAL-01..04`, `MultiBodyRuntime` | 137 passed |** 10 recall fixtures, 20 validated specs, `EvalRunner`, full Phase 2 runtime wiring.
- **2026-12-25 | PR #25–#27 (`c8597ff`, `bffea0e`, `ae24977`) | `GM-2` stage captures, `browser.extract/back`, CLI `--live` | 147 passed |** Live burst (`20/20`), `CMPT-03` (`10/10`), CLI `--live` full DAG + live Tests 1–4B audit (`ADR-035..037`).
- **2026-12-25 | PR #28 (`485b30a`) | `GM-2` Closeout | 152 passed |** **PHASE 2 (`GM-2`) MERGED TO MAIN:** Tavily+Wikipedia search, core batch #4, real read-back + password mask (`LEAKS=0`), `pypdf 7.4.2`, live Gemini Vision probe, `eval_table_v0.md` (`20/20`), `10/10` Web NL prompts, `5/5` Win NL prompts.
- **2026-12-28 | PR #29 ([READY]) | Edge-Case Hardening, Verification & Live Multi-Hop | 164 passed |** Unicode BPE (`compact.py`), DOM walker shadow/iframe/label/accordion/masking overhaul (`dom.py`), request-aware settle / `select()` & toggle debounce / hydration wait / frame-first `_locate_element` (`cdp.py`), `long_context` Gemini Flash routing + `raw_decode` `_xls_write` (`executors.py`), strict `router.py` role lookup, run-scoped `audit.py` `INV-1`, `$res.0.url` indexing + `SelectAction`/`ClickAction`/`require_postcondition` + normalized-host `navigate` + `_decide_for_step()` `<select>` & filter-guard + `LIVE-01` L2 substeps (`runtime.py`), default `resume` live factory + clean `PoolError` (`app.py`), live MAL / Pakistan GDP CSV / Solo Leveling / arXiv PDF + `pypdf` PASS, and `live12_bata.db` exact URL parity + sorted Men New Arrivals CSV (`D:\Shoes_Summary.csv`). **Next:** Squash-merge PR #29 -> `ARCH-01a` single-loop PR -> launch **Phase 3 (`GM-3`)**.