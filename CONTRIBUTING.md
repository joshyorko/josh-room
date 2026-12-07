# Contributing and pull request evidence

Use this guide for every pull request. It defines Josh Room's project policy
for documentation and verification evidence.

## State the documentation impact

Every pull request must say which canonical documentation it updates, or give
a specific reason that the change has no documentation impact.

Update the canonical docs when a change alters behavior, commands, dependencies,
architecture, supported platforms, operations, or known limits. Read the docs
that describe the affected user or maintainer task before editing them. Update
those docs in the same pull request as the change.

If none of those contracts change, write a concrete reason. For example:

> No documentation impact. This changes an internal variable name without
> changing behavior, commands, dependencies, supported platforms, or operations.

Do not add empty or unrelated edits to make the documentation section look
complete. Do not use “N/A” or “docs unchanged” without saying why.

## Qualify the affected product surface

Follow [verify-product-surface](.agents/skills/verify-product-surface/SKILL.md)
for user-facing changes, including backend/controller changes that alter a
native workflow. Trace the affected extension command and run the actual
installed candidate through
[verify-rpa-explorer](.agents/skills/verify-rpa-explorer/SKILL.md). Identify the
VSIX digest, executed controller source, environment pins and target; retain
sanitized UI observations and corroborating postconditions. Do not count an
unrelated RPA scenario as qualification of a new feature.

If the harness cannot exercise the affected path, record the missing coverage
or prerequisite and the unqualified behavior. A scoped CLI experiment may be
reviewed on its own evidence, but cannot be labeled extension-complete. For
pure documentation or unrelated maintenance, state why UI qualification is not
applicable. The policy is not an automatic CI gate: the current CI does not run
the RPA explorer. Future enforcement should reuse its receipts and candidate
binding rather than require a blanket full UI suite for every change. Start
with cheap contract tests and manifest/mission coverage drift checks, plus an
affected-workflow evidence check that rejects a missing or mismatched receipt
or missing blocked/out-of-scope reason. Validate a future check against the
historical CLI-only completion report; do not treat this proposal as implemented.

## Report exact verification evidence

For each check, name the command or workflow, the scope it covered, and its
observed result. Use `PASS`, `FAIL`, `SKIPPED`, or `NOT RUN`. Keep failed results
in the report. State why a check was skipped or not run, and what that leaves
unverified. Do not turn an unavailable tool, credential, platform, or provider
into a pass.

Keep these evidence levels separate. A result at one level does not prove a
different level:

| Evidence | What it establishes | What it does not establish |
| --- | --- | --- |
| Mock or fixture test | The tested logic handles the supplied synthetic inputs. | That the actual command, package, runtime, platform, or provider works. |
| Actual CLI entry point | The checked-out command starts and performs the tested operation. | VSIX installation, native RCC/JAT execution, another platform, or live-provider behavior. |
| VSIX package check | The built extension package contains the checked files and metadata. | Successful installation or behavior on a target platform. |
| Installed VSIX workflow (RPA) | The observed user workflow and independently checked postconditions on the exact installed candidate and executed runtime. | Other commands, providers, platforms, or workflows not actually exercised. |
| Native RCC/JAT run | The tested operation works with the named RCC and JAT artifacts. | Other versions, platforms, or providers. |
| Platform qualification | The named checks passed on the named operating system and architecture. | Untested platforms or live-provider behavior. |
| Live-provider check | The named operation worked against the named real provider under the recorded conditions. | Other providers, credentials, environments, or operations. |

For release and promotion work, perform a cheap preflight against the actual
repository checkout before expensive platform qualification:

1. Run the actual entry point, not only a helper or fixture path.
2. Check that the real checkout has the files and layout the operation expects.
3. Exercise the plan or dry-run path when available, then inspect its exact
   planned inputs and outputs.
4. Run solve/build, qualification, and promotion as separate steps. A metadata
   update, lock-file edit, or plan-only result does not establish that those
   steps succeeded.

The 2026-10-13 RCC release work showed why these checks need separate evidence:
fixture tests passed while the actual CLI import path failed; the template
checkout did not contain the root `release-lock.json` assumed by first
promotion; and Windows checkout representation affected source-integrity
verification. A metadata or lock update did not establish solve, build,
qualification, or promotion. These are preflight lessons, not reasons to relax
release protections.

Bind each release artifact and result to the exact source SHA, product or
runtime version, file digest, platform and architecture, workflow and run, and
dependency pins that produced it. Record these values in a sanitized receipt or
link to retained workflow evidence. Confirm that the checkout used for
verification is the checkout named by the evidence. Source provenance and
functional correctness are separate claims; record evidence for both.

## Retain evidence across interruptions

Choose a caller-configurable, private, durable run directory outside Git and
outside disposable target scratch. On Linux, prefer the explicitly selected
`JOSH_ROOM_VERIFICATION_ROOT`, or a directory under the XDG state home (default
`$HOME/.local/state`). Verify that the selected filesystem actually survives a
reboot; a path spelling alone is not a durability guarantee. Do not hardcode a
machine-specific absolute path or assume the system temporary directory is
persistent. If no suitable location is available, report the retention blocker.

Keep the exact candidate identity, sanitized receipts, relevant logs, reports,
and evidence digests in the durable run directory. Checkpoint each completed
scenario before starting another expensive operation or handing work to another
agent. Keep task-owned containers, profiles, inboxes and transient credentials
isolated and disposable. Reuse verified immutable runtime/package artifacts
through existing cache mechanisms where available; do not share mutable test
profiles, credentials or RCC homes between concurrent missions. Retained
artifacts must satisfy the existing evidence budgets and privacy rules; do not
archive real secrets, private workspace content or unreviewed diagnostic dumps.

After interruption, verify the retained receipt hashes, candidate and runtime
identity, and actual cleanup before trusting a completed scenario. Mark missing
or interrupted evidence as incomplete; replay only affected scenarios in a
fresh session. Never resume a stale receiver lease or relabel reconstructed
transcript notes as original receipts. Record the retained evidence location in
the handoff and PR, using synthetic or relative paths in public documentation.

For cross-platform source-integrity checks, account for platform checkout
representations such as line endings and file modes. State which representation
the check verifies. Do not claim portability from one platform's run.

Use synthetic names, paths, identities, catalogs, snapshots, and credentials in
examples and receipts. Never add secrets or private/customer data. Keep existing
security boundaries, required review gates, and publication protections intact.

## Repository format and Josh Room policy

Josh Room's rules in this guide are project policy. They are stricter than the
format requirements of the open agent-instruction and Agent Skills formats.

`AGENTS.md` is an open Markdown convention with no required heading schema. See
the [AGENTS.md format](https://agents.md/). Josh Room uses the root
[`AGENTS.md`](AGENTS.md) for concise repository-wide agent boundaries and links
to this guide for the PR evidence procedure. More-specific nested instructions
may apply to files in their directory; see [ChatGPT's layered AGENTS.md
guidance](https://learn.chatgpt.com/docs/agent-configuration/agents-md).

An Agent Skill is a directory with a `SKILL.md` file. The open specification
requires YAML frontmatter with `name` and `description`; the `name` must match
the skill directory. See the [Agent Skills specification](https://agentskills.io/specification).
Codex discovers repository skills under `.agents/skills/`; see [Build
skills](https://learn.chatgpt.com/docs/build-skills). These formats do not
certify a repository's policy or prove that a skill's advice produces correct
behavior. Josh Room's project requirements are the rules above, not a claim of
universal “2026 agentic standards” certification.

## Focused skill

Use [Josh Room PR evidence](.agents/skills/josh-room-pr-evidence/SKILL.md) when
preparing, reviewing, or revising a pull request. Keep the detailed procedure in
this guide; the skill provides task-specific prompts and small scenario
evaluations that check whether it applies the procedure correctly.
