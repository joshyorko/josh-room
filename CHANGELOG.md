# Changelog

## [1.0.11]

- fix(catalog): honor local Git exclusions and verify installed worktree saves
- fix(catalog): save clean Git worktrees and flag uncommitted work
- Verify installed Catalog receipts and close detached Hauler test listeners (#269)

## [1.0.10]

- Use Hauler 2.2.0 to fix Windows registry uploads during native OCI recovery.
- Let Save check encryption through Linux Secret Service even before the sidebar has loaded the selected Dimension.
- Share the verified JAT 0.1.26 environment between the installed Room controller and JAT on Linux and Windows. Use RCC 18.20.2 and retain recovery of older supported workspace artifacts.
- Prepare one short-lived controller for eligible Linux Catalog saves. Keep fresh credentials, review, stale-plan checks and execution receipts for each Save.
- Reduce repeated repository opens for incremental Git child saves. Verify the written snapshot and preserve the full recovery path when the optimized path is unavailable.

## [1.0.9]

- Recover interrupted Catalog saves and reduce repeated child verification work

## [1.0.8]

- Simplify foreground Room edit session reuse
- Eliminate redundant room-edit startup imports and session I/O

## [1.0.6]

- Address interrupted Catalog Save review findings
- Recover interrupted Catalog Saves

## [1.0.5]

- Make Catalog Save incremental. Verify unchanged Rooms without copying or restoring their contents, and back up an edited child against its exact prior recovery point without rewriting unchanged siblings.
- Preserve approval checks and exact child pins during incremental Save. Fall back to full verification when capture evidence is missing or inconclusive.
- Adopt RCC v18.20.0, JAT v0.1.24, and the guarded Rattler → pip controller environment. Rattler disables Conda link scripts. Preserve existing recovery points and support reading v18.19.12 RCC component receipts.

- Known Windows limitation: native OCI registry Serve still fails on blob upload with the unchanged Hauler binary in the JAT v0.1.24 runtime ([Hauler #916](https://github.com/hauler-dev/hauler/issues/916)). Native Windows OCI pull is recorded as unqualified. Windows file-only Serve and portable recovery, and the Linux OCI round trip, remain required.

## [1.0.4]

- Known Windows limitation: native OCI registry Serve with official JAT v0.1.22 / Hauler v2.2.0-dev.5 fails registry upload with HTTP 500 ([Hauler #916](https://github.com/hauler-dev/hauler/issues/916)). Native Windows OCI pulls are not qualified. File-only Serve, portable capture/restore and unaffected Windows checks remain required; Linux retains the full OCI smoke test. Only the exact official binary/runtime and diagnosed failure receive a recorded known-limitation result, never an OCI pass.

- Promote published RCC v18.19.12, JAT v0.1.22 runtime, and separately qualified Linux/Windows controller artifacts.
- Align native RCC capture and encrypted artifact receipts with v18.19.12 while retaining previously supported snapshot receipt versions.

## [1.0.3]

- Land Josh Room VS Code navigation and Catalog UX on main (#248) (#249)
- Discover, restore, save, and delete Catalog Rooms from Rooms (#247)
- Preserve standalone Catalog Git history with worktreeConfig enabled (#246)
- Allow unselected nonportable directories in Catalog plans (#245)
- test(rpa): verify installed Catalog recovery in an isolated pilot (#244)
- Fix Catalog folder selection and capture review (#243)

## [1.0.0]

- Add the read-only Room viewer and self-contained offline snapshot exports.
- Expand Save and New Room's component picker, and add proof-backed opt-in Codex and Claude history for Linux with MinIO. Unsupported modes stay unavailable.
- Compose child Rooms with explicit pins and parent refresh, and recover exact historical files through Time Machine.
- Preserve OCI image identities across Hauler capture, Serve, digest pulls, downloads and exports.
- Improve managed Windows recovery with private credential handoffs and fail-closed recovery checks.

## [0.1.52]

- feat: exhaustive paginated directory discovery preview (#198) (#204)
- fix: harden composition previews and offline evidence (#198) (#203)

## [Unreleased]

- Select Catalog children in bulk and browse authenticated child recovery points from an entered parent.

- Resolve the selected Catalog Dimension’s existing encryption domain during planning and verify it again before Save.

- Preserve self-contained Git history in Catalog children across initial capture, child Save and exact-pin entry. Show the effective Git capture mode before approval.
- Select RCC, Homebrew recovery or Hauler content per Catalog child and retain exact saved component references across parent refresh.
- Compare a selected live file with an exact saved recovery point from the native Room viewer.

- Explore live Room directories in bounded pages, inspect individual files on demand, and see which folders a frozen observation covered.

- Keep child folders with reserved composition metadata out of split selection, stop discovery at those boundaries, and reject ambiguous source paths and Win32 sibling aliases.
- Refuse contradictory offline composition evidence about encrypted objects, parent lineage, optional origins, and timezone offsets.
- Let users correct overlapping or oversized split selections and explain when discovery has no supported choices.
- Allow one validated continuation alongside historical composition pins, refuse unsupported Save previews before provider setup, and keep manifest paths and IDs compatible with capture policy and catalog identities.

## [0.1.51]

- Add an explicit native checkbox preview for splitting a workspace into child Rooms, with bounded offline discovery and exact proposed exclusions.
- Add strict composition-manifest and candidate-v4 evidence validation with exact historical pins and read-only reconciliation.
- Refuse unsupported composed Save before capture or provider work, while preserving historical restore and export compatibility.
- Ship newly qualified Linux and Windows managed controller artifacts containing the composition preview and safety checks.
- Keep writable split publication, selective hydration and unload unavailable pending the documented retention and publication safeguards.

## [0.1.50]

- Save resolved symlink targets in Restic snapshots and surface operation diagnostics in Room Store responses.
- Preserve root context and compact scope-aware onboarding guides.
- Refresh Linux and Windows controller artifacts from source `c70f0799e07ec8db89365f7c123e27d94b1f18f6`, retaining verified RCC v18.19.11 and JAT v0.1.18 runtimes.

## [0.1.49]

- Report bounded onboarding discovery coverage, observed counts, and limits before continuing with a new Room.
- Preserve the onboarding-policy link byte-for-byte when packaging the VSIX.
- Install official checksum-verified age tooling in CI before running encryption tests.
- Promote published RCC v18.19.11 and JAT v0.1.18 runtime with separately qualified Linux/Windows controller environments.
- Require RCC v18.19.11 for native Room Store capture and accept its encrypted snapshot receipts while retaining older supported receipt versions.

## [0.1.48]

- fix: restore R2 Save and editor connection behavior (#186)

## [0.1.47]

- Add explicit Amazon S3 and HTTPS S3-compatible storage connections.
- Generate evidence-linked Room onboarding guides and editor configuration before capture.
- Scope recovery tree identities to their Room and Dimension.
- Refresh the qualified Linux/Windows controller artifacts for these changes while retaining RCC v18.19.10 and JAT v0.1.17.
- Align Dimension schema regression checks with provider-specific endpoint and region requirements.

## [0.1.46]

- Promote published RCC v18.19.10, JAT v0.1.17 runtime, and separately qualified Linux/Windows controller artifacts.
- Require RCC v18.19.10 for native Room Store capture and accept its encrypted snapshot receipts while retaining older supported versions.

## [0.1.45]

- Update managed RCC to v18.19.9, JAT to verified runtime v0.1.16, and Linux/Windows controller artifacts.
- Align native Room Store capture with RCC v18.19.9 and accept its encrypted snapshot receipts while retaining older supported receipt versions.

## [0.1.44]

- fix: sync bundled CLI worktree guidance
- fix: address remaining worktree review findings
- test: bound Windows incremental-save fixture per file
- fix: satisfy replay evidence condition lint
- feat: streamline branch-selected release requests
- fix: harden linked worktree safety checks
- fix: harden linked worktree diagnostics
- fix: recognize linked worktree gitdir pointers
- Explain safe removal for linked worktrees
