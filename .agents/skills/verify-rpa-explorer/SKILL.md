---
name: verify-rpa-explorer
description: Dogfood and qualify user-facing Josh Room changes through the actual installed VS Code VSIX and managed runtime with task-owned RCC Robocorp Browser automation, including Enter, Save, Catalog and recovery. Use for UI changes or controller/runtime changes that affect the editor workflow.
---

# Verify the installed Room explorer

Begin with [verify-product-surface](../verify-product-surface/SKILL.md). Select
an affected workflow from the current manifest and command implementation, not
just the nearest existing Catalog example. The current robot's feature map and
typed action contract define what is actually supported; inspect them before
claiming coverage. Record missing actions or prerequisites as unqualified.
Extend the existing narrow contract only when the task authorizes it and use
the receiver safety skill when its fence or accounting changes. Never bypass
it with arbitrary browser injection or a substitute CLI demo.

A single agent can drive a mission. If delegating in T3, read
`scripts/rpa_explorer/roles.json` and the live `orchestrator_capabilities`
catalog; preserve user pins and use supported provider/model/options. The role
file records historical pilot evidence, not a requirement to use Codex or a
claim that another provider has been qualified. Never invent model IDs or
substitute an unavailable model. These instructions apply to all agent harnesses.

## Coverage preflight

Read `scripts/rpa_explorer/mission.json`, `actions.py`, `target.py` and the
feature map before starting. The current mission admits nine commands and
covers scoped Catalog workflows. Native `joshRoom.enter` and `joshRoom.save`
are not admitted; general editor editing is not yet a qualified action. A
passing Catalog scenario cannot qualify those operations. Report unsupported
workflows as NOT RUN with the exact command/fixture/action gap (blocked by
harness coverage). If the task authorizes extending the harness, keep the
existing narrow typed actions and session fences, run relevant contract/safety
checks, and update the feature map only after observed evidence.

## Launch

Check disk space. Create TASK_ROOT with `mktemp -d /tmp/codex-room-verify-XXXXXX`.
Package the unchanged product using its existing `vscode-extension` npm package
command into TASK_ROOT/candidate.vsix. Set PILOT_VSIX, ROBOCORP_HOME to the task's
rcc-home, and PILOT_OUTPUT to a fresh output directory. Existing Docker access,
host Google Chrome and access to pinned runtime artifacts are prerequisites.
Never change host configuration to satisfy them.

From repo root run `rcc run -r scripts/rpa_explorer/robot.yaml -t verify_selection --silent`
for deterministic baseline verification. For adaptive exploration, create a
private empty inbox, set PILOT_INBOX and run `explore_batches` instead. Retain the
execution tool's process session and redirect stdout/stderr to TASK_LOG. Ready
must include an exact candidate/session binding, not merely a listening port.
One mission owns one browser/profile/container until teardown. Do not reset the
browser by spawning a robot for each batch, or drive a user's existing editor.

## Doctor

While active run `python3 scripts/rpa_explorer/doctor.py --mission "$PILOT_OUTPUT/mission" --vsix "$PILOT_VSIX"`.
It checks candidate identity, verified installed files, the declared session,
actual loopback HTTP readiness and absence of prior cleanup. Missing prerequisites
or stale receiver binding are harness/precondition failures, not product bugs.

## Drive

Use `python3 scripts/rpa_explorer/send.py --log "$TASK_LOG" --inbox "$PILOT_INBOX" --actions '<typed JSON array>'`.
The sender copies the last returned binding, refuses duplicates and refuses to
continue after a failed batch. Schema and budgets are in mission.json and the
README. Start with a command and a corresponding semantic assertion. Inspect
returned title/rows/notices before choosing the next action. Record a decision
for previously unprescribed follow-ups. Deterministic verify/regression/replay
tasks are separate from adaptive discovery. No arbitrary JavaScript or shell is
accepted by the browser action contract.

## Evidence

PILOT_STATE supplies compact semantic states, counters, receiver binding and
receipt references. Keep full screenshots/DOM, product output and Robocorp logs
in PILOT_OUTPUT, loading only needed evidence. surface.json inventories every
manifest command, view, menu and setting. Invoked does not mean passed. Verify
visible reviews/results and restored bytes/Git/pins separately. Provider setup
is synthetic fixture provisioning. CLI cold parent restoration is distinct
from native child entry and cold-discovery UI qualification. No test runtime,
provider stub, hidden setter or chooser injection is allowed.

## Cleanup

Submit `send.py --stop`; await the actual exit, target.json cleanup fields and
finalized artifact budget. The runner removes only its container, listener and
private profile/scratch. Retain sanitized evidence before deleting TASK_ROOT and
generated output/__pycache__. Remove only images/build artifacts this task made.
Never prune unrelated resources. SIGTERM raises through cleanup; SIGKILL cannot
promise cleanup. Evidence survives at the retained report location named by the
run, not in the disposable target.

## Helpers and feature map

send.py is transport-only; doctor.py is read-only. The actual UI uses
robocorp.browser configure/goto/page in an RCC task. Features are indexed in
features/README.md. Exact commands and setup boundaries are in
scripts/rpa_explorer/README.md. Use /maintain-verification-skill as the surface
changes and /verify-rpa-explorer-safety when receiver/accounting code changes.
