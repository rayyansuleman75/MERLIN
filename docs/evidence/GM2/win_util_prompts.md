# MERLIN Windows Utility NL Prompt Stress Suite

- **Passed:** `5/5`
- **Cross-volume:** `D: -> C:`

| Case | Capability | Status | Disk | Steps | Gates | LLM | INV-1 | INV-6 | Cost | Pass |
|---|---|---|---|---:|---:|---:|---:|---|---:|---|
| `WIN-01` | es.search + fs.scan | `COMPLETED` | True | 2 | 0 | 1 | 0 | True | $0.00 | PASS |
| `WIN-02` | es.search + pdf.extract + llm.summarize | `COMPLETED` | True | 3 | 0 | 2 | 0 | True | $0.00 | PASS |
| `WIN-03` | xls.read + llm.summarize | `COMPLETED` | True | 2 | 0 | 2 | 0 | True | $0.00 | PASS |
| `WIN-04` | fs.copy + Notepad UIA | `COMPLETED` | True | 3 | 0 | 2 | 0 | True | $0.00 | PASS |
| `WIN-05` | G1 fs.move (D->C) + G1 fs.delete (.merlin_trash) | `COMPLETED` | True | 2 | 2 | 1 | 0 | True | $0.00 | PASS |
