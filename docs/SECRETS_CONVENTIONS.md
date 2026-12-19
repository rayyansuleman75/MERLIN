# MERLIN — Secrets & Local Data Conventions

1. **API keys (`.env`):** Copy `.env.example` to `.env` locally. Never commit `.env` or paste keys into source code, configs, PRs, logs, or screenshots. Only free-tier keys (`$0.00` hard constraint, `NFR-5`) are permitted.
2. **Target-app credentials (later stages):** Never store target website/desktop passwords in `.env`, `playbooks/`, SQLite plaintext columns, or repo files. When target auth storage is required (`EI-SW-7`, `SEC-1`), store credentials exclusively via Windows OS protection (**DPAPI** / Windows Credential Manager).
3. **Private local artifacts (`.gitignore`):** `playbooks/`, `.merlin_trash/`, `*.db`, `*.sqlite*`, `artifacts/`, and `screenshots/` are git-ignored by default so user data never enters version control (`INV-2`, `NFR-9`).
4. **CI enforcement:** GitHub Actions fails any commit or PR that tracks `.env`, `playbooks/`, or `.merlin_trash/`.
5. **If a secret leaks:** Immediately revoke/rotate the key at the provider dashboard, remove it from Git history, and log the incident in `docs/DECISIONS.md`.