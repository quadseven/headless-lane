<!-- BEGIN fleet-rules v1.4.0 (managed by Pulumi): this block is replaced on every provisioning run. Edit below the END line. -->
## Fleet rules

This repo follows the fleet rules, version 1.4.0. Sessions with the fleet plugin load them; any other engine reads the fleet's `FLEET.md` at that version.

When a pitfall costs a retry or a wrong turn, add one line under `## Pitfalls` below in the same PR, plus a regression test or check where code can catch it. When this file or `README.md` is wrong, stale or missing a needed step (a wrong name, a dead path, a command that fails, a status no longer true), fix it in the same PR and update its "Last checked against the code" date when it has one. File an improvement outside the task as a ticket under the repo's epic.
<!-- END fleet-rules -->

## Repo layout

- `lane/`: worker lane runtime and HTTP server (`lane/checks.py`, `lane/config.py`, `lane/errors.py`, `lane/github.py`, `lane/gitops.py`, `lane/heartbeat.py`, `lane/http_pool.py`, `lane/prbody.py`, `lane/reasons.py`, `lane/report.py`, `lane/sandbox.py`, `lane/sanitize.py`, `lane/server.py`, `lane/sprite.py`, `lane/status.py`, `lane/tick.py`, `lane/tree.py`, `lane/trust.py`).
- `deploy/`: host setup, GitHub App manifest, and issue seeding (`deploy/setup.sh`, `deploy/seed.py`, `deploy/app-manifest.json`).
- `kitchen/`: small demo codebase used by starter issues.
- `tests/`: `unittest` suite covering the lane runtime, `kitchen/`, and doc-sync regression checks.

## Checks and tests

- Full test suite: `python3 -P -m unittest discover -s tests -t .`
- Demo smoke check: `python3 -m kitchen 12 8`

## Lane guardrails and conventions

- Automated lane ticks cannot modify `.github/`, `lane/`, or `deploy/` (`FORBIDDEN_PREFIXES` in `lane/checks.py`).
- Pull requests opened by the lane reference issues with `Refs #N` (never closing keywords) and never auto-merge (`lane/prbody.py`, `lane/tick.py`).
- Keep `README.md` in sync with `lane/config.py`, `lane/server.py`, and repository paths (enforced by `tests/test_readme_doc.py`), and keep `AGENTS.md` in sync with repository paths, `lane/config.py`, and `lane/checks.py` (enforced by `tests/test_agents_doc.py`).

## Pitfalls

One line per trap that cost an agent a retry or a wrong turn: the trap, the symptom, the fix. Add a regression test or check where code can catch it.

- Raw `ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)` in TLS fixtures triggers CodeQL's insecure SSL/TLS protocol alert (TLSv1 and TLSv1.1 allowed); use `ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)` and set `minimum_version = ssl.TLSVersion.TLSv1_2`.
- Broad `try: ... except Exception: pass` blocks trigger Grug Elder's blocking `ruff S110` security lint; use `contextlib.suppress(...)` with specific exception types instead.
- Naming test fixture dicts or parameters `oauth` (or similar auth/secret terms) and writing their serialized bytes to disk triggers CodeQL's clear-text storage of sensitive information alert; use neutral variable names like `entry` and `extra_fields` instead.
- Hardcoded `/tmp/...` string literals in tests trigger Grug Elder's blocking `ruff S108` security lint; use non-`/tmp` synthetic paths (e.g. `/srv/sandbox`) or `tempfile.TemporaryDirectory()` instead.
- A temp directory on a setgid mount fails the permission checks of the full suite on a clean main (`1472 != 448` from `tests/test_deploy_setup.py`, 8 failures in all, because each new directory inherits the group bit); run the suite with `TMPDIR` on a mount without that bit, for example a small memory-backed directory.
