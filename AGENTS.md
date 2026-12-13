<!-- BEGIN fleet-rules v1.4.0 (managed by Pulumi): this block is replaced on every provisioning run. Edit below the END line. -->
## Fleet rules

This repo follows the fleet rules, version 1.4.0. Sessions with the fleet plugin load them; any other engine reads the fleet's `FLEET.md` at that version.

When a pitfall costs a retry or a wrong turn, add one line under `## Pitfalls` below in the same PR, plus a regression test or check where code can catch it. When this file or `README.md` is wrong, stale or missing a needed step (a wrong name, a dead path, a command that fails, a status no longer true), fix it in the same PR and update its "Last checked against the code" date when it has one. File an improvement outside the task as a ticket under the repo's epic.
<!-- END fleet-rules -->

## Pitfalls

One line per trap that cost an agent a retry or a wrong turn: the trap, the symptom, the fix. Add a regression test or check where code can catch it.
