# MERLIN — Decision Log (ADRs)

Format: *chose X over Y because Z; revisit-if W.*

## Architecture Decision Records

- **ADR-001 (2026-12-19) — Canonical name `MERLIN`:** Chose `MERLIN` (`merlin/` package, `.merlin_trash` quarantine) over `FOREMEN` because Docs 1–5 carried the working name while the submitted proposal and panel records use `MERLIN`; revisit-if none (final).
- **ADR-002 (2026-12-19) — Packaging & lockfile:** Chose `pyproject.toml` (PEP 621) + `.venv` + `environment.lock` (`pip freeze --exclude-editable`, Python `>=3.11`, locked on `3.12.10`) over bare `requirements.txt` because editable package install prevents root-level import collisions and keeps CI deterministic; revisit-if dependency solver conflicts appear.
- **ADR-003 (2026-12-19) — Windows-native CI:** Chose `windows-latest` GitHub Actions runner installing from `environment.lock` with `--ci` skipping live Everything IPC over Ubuntu runners because MERLIN is Windows-only (`C-2`, `NFR-10`) and must validate `pywinauto`/Win32 imports on every PR; revisit-if runner minutes become constrained.
- **ADR-004 (2026-12-19) — Break `DIST-05 <-> RPLY-01` cycle & `M1.5` clash:** Chose building `RPLY-01` against a static fixture playbook before `DIST-05`, and shipping a minimal pilot distill/replay slice inside Phase 1 (`GM-1`) before hardening in Phase 3 (`GM-3`), over strictly deferring `DIST/RPLY` to Phase 3; revisit-if Phase 1 contracts drift.
- **ADR-005 (OPEN) — Kernel engine (`KRN-01`):** Hand-rolled Python `asyncio` state machine + SQLite checkpoints vs `langgraph` + patched `langgraph-checkpoint-sqlite` (`LANGGRAPH_STRICT_MSGPACK=true`). Decided via bounded spike at Stage 1 entry.
- **ADR-006 (OPEN) — `G4` gate & remote transport (`GATE-06`):** Deferring `G4` foreign-playbook gate decision until `GATE`, and dashboard/mobile transport (`localhost` WS vs `Supabase Realtime` vs `FCM`) until `GATE-06`.
- **ADR-007 (2026-12-19) — Reference-driven engineering policy:** Chose installing maintained packages via lockfile + studying 2–3 permissive-license (`MIT`/`Apache-2.0`/`BSD`) repos only for edge-case patterns before clean-room implementation against MERLIN contracts, over copy-pasting external repos; revisit-if none.
- **ADR-008 (2026-12-20) — Accessibility Insights substituting for `Inspect.exe` (`BOOT-07`):** Chose Microsoft's Accessibility Insights for Windows (Live Inspect) over installing the multi-GB Windows SDK solely for legacy `Inspect.exe`, because both query the same Windows UI Automation API and show full properties/patterns; web rows (`#8`–`#11`) were surveyed via Firefox (`Gecko`), with Chromium DOM quirks verified later in `DOM-01..05`; revisit-if UIA differences appear on `pywinauto`.
- **ADR-009 (2026-12-20) — `W2` split target (`BOOT-11`):** Chose `github.com` (public read-only, surveyed in `M0.1` `#9`) paired with `demo.playwright.dev/todomvc` (write-safe React SPA companion, DOM verified in `DOM-01`) over automated authenticated writes on GitHub, because GitHub login/writes risk `R3` bot checks, 2FA, and repo pollution while `todomvc` allows deterministic async mutation and delete-gate tests; revisit-if `todomvc` lacks async complexity during `EVAL-03`.
- **ADR-010 (2026-12-20) — `POOL` adapters & Dec 2026 free tiers:** Chose generic `httpx` `openai_compat` + `gemini` adapters over heavyweight SDKs/LiteLLM to stay inside `NFR-4` (≤300 MB RAM) and inspect rate-limit headers directly; excluded Cerebras from default `providers.yaml` because its Dec 2026 trial requires a payment method and expires in 30 days (`NFR-5`).
- **ADR-011 (2026-12-20) — Zero-quota discovery & verified Gemini model (`POOL-02..04`):** Chose read-only `GET /models` metadata discovery (0 tokens/RPD) + passive failure cascade over pinging every listed model at startup (which burns 50–100 RPD caps and hits guardrails/media models); selected `gemini-3.5-flash-lite` after live smoke caught `404` for new keys on `gemini-2.5-flash` and `503 UNAVAILABLE` on `gemini-3.6-flash`.
- **ADR-012 (2026-12-20) — Sliding-window RPM + TPM bucket & zero-wait cascade (`POOL-07`):** Chose a reserve-slot sliding-window RPM/RPD + token-bucket TPM limiter with `max_bucket_wait_s` fail-fast cascade over naive fixed-capacity RPM token buckets (which permit up to `2*rpm-1` calls inside one 60s window and risk `429` bursts); `max_bucket_wait_s=None` enables queuing in burst drills.

## Module Completion Certificates (Doc 3 §12)

| Module | Date | Contract Test | Evidence Path | Status |
|---|---|---|---|---|
- **ADR-010 (2026-12-20) — `POOL` adapters & Dec 2026 free tiers:** Chose generic `httpx` `openai_compat` + `gemini` adapters over heavyweight SDKs/LiteLLM to stay inside `NFR-4` (≤300 MB RAM) and inspect rate-limit headers directly; excluded Cerebras from default `providers.yaml` because its Dec 2026 trial requires a payment method and expires in 30 days (`NFR-5`).

| `BOOT` | 2026-12-20 | `CT-BOOT` (local + `windows-latest` CI) | `docs/evidence/GM0/` | DONE (PR #2, `dc2cb5d`) |
| `POOL` | 2026-12-20 | `CT-POOL` (`tests/contracts/test_ct_pool.py`) | `POOL-01..08` verified | `M1.1` READY (`POOL-09/10` & `GM-1` demo pending) |