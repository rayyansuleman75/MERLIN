 # Everything CLI (`es.exe`) Indexing & Latency Evidence (`M0.4` / `BOOT-10`)

- **Date:** 2026-12-19
- **Environment:** Windows 11 (`10.0.26300.0`), Everything `1.4.1.1032 (x64)`, ES CLI `1.1.1.40`
- **Drive verified indexed:** `D:\` (NTFS)
- **Method:** `Measure-Command { & es.exe ... }` in PowerShell inside `D:\FYP_Project` *(note: timings include PowerShell invocation + `es.exe` process-spawn overhead, so true Everything IPC lookup is lower than the wall-clock figures below)*.

| Label | Query | Hits Returned | Wall-Clock Latency | Target (`<1000 ms`) |
|---|---|---:|---:|---|
| `exact_file` | `-n 10 D:\ pyproject.toml` | 3 | 251.1 ms | PASS |
| `extension_py` | `-n 20 D:\ ext:py` | 20 | 98.9 ms | PASS |
| `extension_pdf` | `-n 20 D:\ ext:pdf` | 20 | 119.3 ms | PASS |
| `folder_merlin` | `-n 10 D:\ folder:merlin` | 5 | 204.2 ms | PASS |
| `wildcard_readme` | `-n 10 D:\ readme*.md` | 10 | 165.5 ms | PASS |

**Summary:** min `98.9 ms` · median `165.5 ms` · max `251.1 ms` · **5/5 PASS (`<1 s`)**.

*Note: `exact_file` returned `D:\FYP_Project\pyproject.toml` along with 2 other `D:\` paths, confirming live `D:\` NTFS indexing.*