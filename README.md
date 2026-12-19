# MERLIN

Supervised, local-first automation agent for web and Windows desktop tasks with blocking human-in-the-loop safety gates and zero-LLM deterministic playbook replay ($0.00 runtime cost).

> **Status:** Stage 0 (`BOOT`) — repository foundation, environment lock, smoke test, and CI.

## Requirements

- Windows 10 (build 19045+) or Windows 11
- Python 3.11+ (locked on 3.12.10)
- [Everything 1.4 Standard](https://www.voidtools.com/) (not Lite) + Everything CLI (`es.exe` on `PATH`)

## Local Setup (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r environment.lock
pip install --no-deps -e .
python -m playwright install chromium