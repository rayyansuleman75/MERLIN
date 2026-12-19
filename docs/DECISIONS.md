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

## Module Completion Certificates (Doc 3 §12)

| Module | Date | Contract Test | Evidence Path | Status |
|---|---|---|---|---|
| `BOOT` | — | `CT-BOOT` | `docs/evidence/GM0/` | IN PROGRESS |