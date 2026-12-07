---
name: verify-product-surface
description: Route user-facing Josh Room design, implementation, performance and verification work to the actual installed primary VS Code extension. Use before claiming a feature works, including Enter, editing, Save, recovery and controller/runtime changes; avoid mistaking CLI or Neovim evidence for product evidence.
---

# Verify the product surface

## Before changing code

1. Read root AGENTS.md, the affected user documentation, the extension manifest
   and command implementation, and the relevant controller/runtime contract.
   State which user action and observable outcome the task changes.
2. For an explicitly CLI-only experiment, record that scope. Otherwise start
   from the primary native VS Code workflow, even when the proposed optimization
   is inside the controller. OMP has its own secondary surface; do not substitute
   it or another editor for the primary application.
3. Read [verify-rpa-explorer](../verify-rpa-explorer/SKILL.md) and its feature map
   directly. Use existing RCC robot tasks and supported typed actions. Check
   prerequisites, candidate binding, budgets and cleanup before executing.
   In particular inspect the current mission command allowlist and fixture/action
   coverage. Command admission alone does not qualify a workflow, and a passing
   Catalog scenario does not prove native Enter or Save. Missing coverage is an
   explicit blocker, not permission to use CLI evidence.

## Evidence gate

- Package and install the exact candidate; retain source SHA plus worktree
  fingerprint if dirty, VSIX digest, installed-file checks, executed controller
  source identity and actual RCC/JAT environment pins. A controller artifact's
  build-source SHA is not necessarily the VSIX's executed source. Follow the
  durable evidence and interruption rules in [CONTRIBUTING.md](../../../CONTRIBUTING.md)
  and the explorer's launch instructions; checkpoint completed scenarios.
- Exercise the affected visible workflow; verify semantic UI results AND
  underlying data/pin/recovery postconditions with synthetic fixtures. Measure
  end-to-end latency at the actual user boundary when performance is the goal.
- Keep CLI, unit, managed-runtime, packaging and installed UI results separate.
  A local editor save is not evidence of a remotely durable save. An unrelated
  passing RPA mission is not evidence for the changed operation.
- If the installed path is missing or the harness/host is blocked, record the
  exact missing command/action/prerequisite, mark the affected UI qualification
  FAIL, SKIPPED or NOT RUN as appropriate, and stop short of claiming completion.
  Do not change trust, security, host configuration or evidence to get green.
- For unrelated maintenance or docs-only changes, document why this gate does
  not apply. Do not run an expensive UI suite merely because this skill exists.

## Regression lesson and evaluation cases

During a cold-entry experiment, implementation and independent qualification
both measured Neovim instead of native VS Code Enter. Both proved useful
underlying behavior; neither qualified the primary product. The existing
extension command still called hydration. Treat this as a repeated
surface-substitution error, not a failure of the benchmark itself.

| Input | Required decision |
| --- | --- |
| CLI selective edit succeeds under two seconds, native Enter still hydrates | Scope the result to CLI; inspect and qualify native Enter before claiming the product target. |
| Existing Catalog RPA mission passes, changed action cannot be driven | Mark the new action unqualified; document or safely extend the existing harness within task scope. |
| Candidate VSIX installed, controller execution identity unverified | Do not attribute runtime behavior to the changed source. |
| Pure documentation edit or explicitly bounded CLI experiment | Skip unrelated UI runs with scope and reason; report no extension qualification claim. |

The existing RPA receiver and receipts enforce target binding and evidence
bounds, not agent invocation. This skill is routing policy, not a new runtime
check. A future automated gate should reject missing or mismatched affected
workflow receipts and be tested against the historical substitution case.
