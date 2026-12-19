# MERLIN — Risk Register (Seeded from Doc 1 §10)

| ID | Risk | Observable Trigger | Fallback / Mitigation |
|---|---|---|---|
| R1 | Free-tier LLM collapse | Provider 429s >20% of a day or deprecation notice | Re-weight pool config; tighten compaction; playbook-first mode |
| R2 | UIA absent on D1 | `Inspect.exe` shows empty/partial tree | OCR tier (`Windows.Media.Ocr`) + coordinate fallback, or re-select D1 |
| R3 | Anti-bot hostility on web target | Repeated challenges on clean, polite runs | Headed persistent profile, or substitute target within class |
| R4 | Dev machine RAM thrash (`NFR-4`) | OOM / swap thrash running Chromium + core | Browser suites on GitHub Actions runners; single-context discipline |
| R5 | Playbook healing underperforms | Phase-3 HR <50% | Assisted replay (LLM on ambiguous steps) / template mode |
| R6 | Framework friction (LangGraph) | Overhead / opaque debugging in `KRN-01` | Hand-rolled `asyncio` loop + SQLite checkpoints + gate queue |
| R7 | Antivirus flags `SendInput` | AV quarantines/blocks synthetic input | Pattern-first actuation (`Invoke`/`Value`/`Toggle`); runbook notes |
| R8 | Mobile client slips | Phase-5 window at risk | PWA + Web Push fallback |
| R9 | Live-demo flakiness | Unrehearsed failure in dry run | Demo runbook + deterministic replays + real failure reel |
| R10 | Provider ToS / regional shift | Registry entry fails compliance/availability | Config swap; Colab T4 open-weights for eval batching only |
| R11 | Playbook poisoning (sharing) | Security work incomplete at Phase-6 entry | Keep local-only; sharing ships as Future Work |
| R12 | Healing false-positive | Verified wrong-action incident in evals | Tighten thresholds; mandatory verify-after-act; G1 on destructive ops |
| R13 | Mid-batch session expiry | Portal re-auth triggered mid-run | Checkpoint-at-gate + re-auth G1 + idempotent resume |
| R14 | Parallel DAG 429 burst | Any 429 burst under parallel execution | Token-bucket scheduler; serialize GUI branches |
| R15 | Data loss on file ops | Failed cross-volume move | `copy -> verify -> delete-source`; `.merlin_trash` quarantine |