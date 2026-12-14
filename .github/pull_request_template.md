## Summary

- What changed and why?
- Related issue(s): `Closes #`

## Verification

- [ ] Ran `pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning` locally with zero regressions.
- [ ] Added or updated unit tests covering the new behavior (offline/deterministic where applicable).
- [ ] Updated relevant docs (`README.md`, `docs/`, `CHANGELOG.md`) if CLI or behavior changed.

## Project Invariants Checklist

- [ ] Strictly local-first and vendor-neutral (no VPN/firewall/TUN drivers, browser anti-detect, or web scraping).
- [ ] Transcript capture remains read-only on source files with symlink/reparse path traversal rejection.
- [ ] No credentials, secrets, or tokens logged or persisted in configs, JSON output, receipts, or tests.
- [ ] Mutating CLI commands preserve preview-first defaults (requiring explicit `--apply`).
