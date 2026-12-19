## Task ID
- Task: `feat/<TASK-ID>` (e.g., `BOOT-04`, `POOL-01`)

## Done-When Proof
- Test / capture / measured output demonstrating the task's done-when:
  - 

## Mandatory Checklist
- [ ] `ruff check merlin scripts tests` passes
- [ ] `mypy merlin scripts tests` passes
- [ ] `pytest -v` passes (and `CT-<MODULE>` passes if closing a module)
- [ ] **Kernel touch check:** Does this PR modify `merlin/core/`? (If YES, requires second-reviewer approval & kernel-blindness check `INV-5` — zero target names/URLs/app branches.)
- [ ] Non-obvious design choice logged in `docs/DECISIONS.md` (*chose X over Y because Z*)
- [ ] Evidence artifact filed under `docs/evidence/GMx/` if this task feeds a gate
- [ ] No secrets (`.env`), no `playbooks/`, no literal user data (`INV-2`) committed