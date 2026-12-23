# RCC maintenance and release staging

## Requesting a Josh Room release

From a same-repository branch that includes current `main`, request a draft
release PR with:

```bash
gh workflow run request-release.yml --repo joshyorko/josh-room --ref main \
  --field source_branch=chosen-branch --field bump=patch
```

Use `bump=minor`, `bump=major`, or a canonical higher `MAJOR.MINOR.PATCH` to
choose another version. The trusted workflow is restricted to Josh dispatching
from `main`. It rejects stale branches and existing branch, tag, or release
collisions, records every non-merge commit since the highest published
standalone-VSIX ancestor in `CHANGELOG.md`, and synchronizes the extension,
runtime, candidate-lock, template, and bootstrap versions without changing
dependency pins or historical promotion receipts. It opens a draft PR and
dispatches existing full CI for the exact generated commit. If PR creation or
CI dispatch fails after the branch push, use the recovery command in the run
summary; inspect the existing branch before retrying.

Review the draft and require the full Linux/Windows and managed-runtime checks
before merging. Merging to `main` starts the existing exact-source staging
workflow. Staging only creates workflow artifacts; its summary links to the
publish workflow. Josh previews the verified candidate and explicitly approves
publication through the single approval field; no source or run IDs are needed. Provider/platform
limits and the existing exact-source publication checks remain in force.

The RCC maintenance workflow qualifies the installed controller on Linux
and Windows using the latest published JAT runtime for the same verified
RCC version and source. If JAT has not published a compatible artifact,
maintenance records the dependency and stops before promotion. It never
relabels or republishes immutable JAT artifacts.

The VSIX packager is pinned to `@vscode/vsce` 4.0.0. Promotion updates the
template version in `devcontainer-template.json` and both release locks in the
same candidate, and its report includes each qualified JAT platform digest for
the generated PR description.

## Shared runtime from JAT v0.1.26

[JAT v0.1.26](https://github.com/joshyorko/josh-all-the-things/releases/tag/v0.1.26-jat-runtime)
owns the recipe, generated native freezes, hooks, release receipts and one
archive per platform. It uses [RCC v18.20.2](https://github.com/joshyorko/rcc/releases/tag/v18.20.2)
from commit `ba834191c7e408fc37700f675c841e03222cec35`. JAT releases first.
Room packages its controller source and prefix verifier in the VSIX and
pins their hashes independently of the environment digest. No Room
environment release is needed when controller code changes.

Run **RCC shared JAT runtime maintenance** for the intended source. Check the
`rcc-jat-runtime-candidate` report and both `rcc-shared-candidate-*` receipts.
Each runner downloads and verifies RCC and the matching JAT archive, checks
the executed version, acquires it into a fresh home, runs prefix and controller
checks and repeats acquisition by digest after deleting the downloaded archive.
Promotion rechecks the latest upstream release, source, tools, archive
identity and native receipts before preparing the extension and template.
For the initial migration, feed those same artifacts and source SHA to
`scripts/promote_rcc_candidate.py` with `--plan-only`, then apply the verified
plan on the consumer branch. Review and merge the complete pin update together.

For rollback, reinstall the complete previous 1.0.9 VSIX and restore its
matching template pins. Keep the 1.0.9 RCC v18.20.0 and JAT v0.1.24 assets
available. Preserve pending operations and the newer VSIX for recovery of
components produced with the newer RCC. Never relabel a component or substitute
an older archive for a new digest. The new reader continues to check original
v18.20.0 and v18.19.12 component receipts.

## Previous Windows Serve limitation

The [Windows consumer failure on JAT v0.1.25](https://github.com/joshyorko/josh-room/actions/runs/51317256024/job/158531253388)
occurred while Hauler was uploading an OCI blob to its local registry.
[JAT PR #51](https://github.com/joshyorko/josh-all-the-things/pull/51)
pins Hauler v2.2.0 and checks a registry upload and byte-for-byte readback
inside the acquired Windows artifact. Room also requires the full native
OCI image round trip, including the pull. Do not extend the historical
[Hauler #916](https://github.com/hauler-dev/hauler/issues/916) exception to
this version. Rolling back to v0.1.25 restores the affected Windows binary.

## RCC v18.19.12 adoption

The 1.0.4 candidate consumes published [RCC v18.19.12](https://github.com/joshyorko/rcc/releases/tag/v18.19.12),
source `22f64b93130ed54c2280f790d6ee5e178c0533f2`, and immutable
[JAT v0.1.22-jat-runtime](https://github.com/joshyorko/josh-all-the-things/releases/tag/v0.1.22-jat-runtime),
source `1d757a5ab75e82c4132e6356e382290c31af7ebd`.
Native capture requires the managed RCC version. Envelope validation accepts
v18.19.12 while retaining v18.19.11 and every previously supported receipt
version. Controller qualification, installed-VSIX acceptance on Linux/Windows,
merged-main staging, and owner-authorized publication remain separate gates.

Josh authorized shipping this candidate with the known native Windows OCI
registry Serve limitation on 2026-11-27. Official JAT v0.1.22 and its official
Hauler v2.2.0-dev.5 remain unchanged. The installed acceptance still attempts
the OCI round trip: only native Windows, the exact JAT tag/source/artifact,
the actual official Hauler executable SHA256, and the structured Serve failure
with registry blob POST HTTP 500 / failed config copy can produce a
`known-limitation` receipt. That receipt retains sanitized diagnostics and
explicitly records native Windows OCI pull as `not-passed`. Unrelated failures,
timeouts, changed binaries and identities still fail. No blanket allow-failure
or publication protection change is used.

File-only Serve and portable Save/Enter/Build/Inspect/Restore are required before
this case, and all subsequent Windows acceptance remains required. Linux still
runs the complete OCI manifest/config/layer and real Hauler pull round trip.
The [upstream issue](https://github.com/hauler-dev/hauler/issues/916) and
[controlled native Windows A/B](https://github.com/joshyorko/josh-all-the-things/actions/runs/45994681751/job/140491000109)
explain the limitation, not successful native Windows OCI serving. Release
notes must retain this distinction. The older v0.1.21-only historical exception
is separate. The v0.1.24 case is documented above.

## RCC v18.19.11 adoption

This promotion consumes published [RCC v18.19.11](https://github.com/joshyorko/rcc/releases/tag/v18.19.11),
source `953eda18d3d1f4a286c17709f282315a2ed16a16`, and immutable
[JAT v0.1.18-jat-runtime](https://github.com/joshyorko/josh-all-the-things/releases/tag/v0.1.18-jat-runtime),
source `5437ce5fff658dc2f74d2db6bc3a72079b0cad37`.
Native Room Store capture requires RCC v18.19.11. Encrypted snapshot envelopes
accept its receipts while retaining every previously supported version.
Both shipped controller source copies, runtime manifests, freezes, and release
locks advance together. Controller environment qualification, exact-head
consumer CI, merged-main staging, and owner-approved publication remain
separate evidence gates. Metadata changes alone do not establish those results.

## RCC v18.19.10 adoption

This promotion consumes published [RCC v18.19.10](https://github.com/joshyorko/rcc/releases/tag/v18.19.10),
source `cf7a47e7b9430db4abebae68776f65f3e309624e`, and immutable
[JAT v0.1.17-jat-runtime](https://github.com/joshyorko/josh-all-the-things/releases/tag/v0.1.17-jat-runtime),
source `d3c9bee87584f4dbfba11c6e6bb72de3f7476607`.
The controller is built separately by Josh Room's native Linux/Windows
maintenance matrix; the published JAT artifacts are consumed without rebuilding.
Native Room Store capture requires RCC v18.19.10. Encrypted snapshot envelopes
also accept its receipts while retaining every previously supported version.
Both shipped controller source copies, runtime manifests, freezes, and release
locks advance together. Upstream signed-fixture qualification does not change
the published runtime's existing unsigned local admission policy.

## RCC v18.19.9 adoption

The previous runtime promotion adopted RCC v18.19.9 and JAT v0.1.16. Native Room Store
capture requires the promoted RCC version; encrypted snapshot envelopes accept
v18.19.9 receipts while retaining the previously supported versions. Both
shipped controller source copies, consumer manifests, freezes, and release locks
advance together before standalone publication.

## Patched Node 22 qualification

CI, capture, and release workflows select Node through one workflow value,
`NODE_VERSION: "22.23.4"`. Node 22.23.4 contains the 2026-10-21 Node 22
high-severity security fixes. Requesting the `22` major alone can accept an
unpatched runtime on an older run and does not record which runtime produced an
artifact.

Every `actions/setup-node` step is followed by
`node scripts/verify_node_version.js --minimum "$NODE_VERSION" --source-sha "$GITHUB_SHA" --report <path>`.
The verifier compares `process.versions.node` with the pinned minimum, rejects a
malformed source SHA, and fails the job when the observed runtime is older than
22.23.4. On success it writes a deterministic JSON receipt containing the
observed Node and npm versions, the minimum, the exact source SHA, and the
Actions runner image labels (`github_actions`, `runner_os`, `runner_arch`,
`image_os`, `image_version`). Evidence paths are `$RUNNER_TEMP/node-runtime.json`
for CI tests and both release jobs, `dist/managed-runtime-evidence/` for the
managed-runtime consumer matrix, `dist/release-candidate/` for the CI candidate,
`dist/capture-candidate/` before the capture identity inventory, and
`$RUNNER_TEMP/capture-native-ui/` for the native Windows UI receipt.

Three runtime layers stay distinct:

- **Project Node** (`node_version`, e.g. `22.23.4`) is the interpreter selected
  by `actions/setup-node` for the job's own commands. The minimum applies here.
- **JavaScript action runtime** (`actions_runtime.declared_runtime`, e.g.
  `node24`) is the runtime GitHub uses to execute the action implementation.
  The runner image is not the action runtime, and a job cannot inspect the
  executing action runtime directly. The CI `release-candidate` job therefore
  resolves the exact `actions/setup-node` `v7` tag commit with `git ls-remote`,
  fetches `action.yml` from that commit, parses its `runs.using` value, and
  writes `dist/release-candidate/actions-runtime.json` with the action, ref,
  commit SHA, declared runtime, and commit-bound raw source URL. That commit and
  its declared runtime are the reproducible action-runtime evidence.
- **Runner image** (`image_os`, `image_version`) describes the hosted runner
  image. It is recorded for context and does not identify either Node runtime.

Release staging copies the CI candidate's `node-runtime.json` and
`actions-runtime.json` to `dist/` and fails when either is absent.
`scripts/release_staging.py` requires both files, checks the project Node
schema, pinned minimum, observed version, satisfied flag, source SHA, and Actions
identity, and checks the action runtime schema, action, ref, exact 40-hex commit,
`node<N>` declared runtime, and commit-bound source URL. It embeds the normalized
identities as `node_runtime` and `actions_runtime` and covers both files with the
staged asset digests. A staged or published candidate without patched-Node or
action-runtime evidence is rejected. Rebuild an older staged candidate from a
new patched-Node CI run instead of publishing it without that evidence.
Publishing otherwise keeps the exact-source checks and Josh's explicit
`APPROVE` gate unchanged. See
[the 2026-10-24 qualification receipt](receipts/2026-10-24-node-22-qualification.md).

When a verified JAT release advances its producer source, Josh Room records the
exact release tag, commit, source archive digest, workflow receipt, and platform
receipts in a draft consumer promotion PR. The PR describes the previous-to-new
JAT source handoff and waits for consumer review and merge. The handoff does not
edit `joshyorko/josh-all-the-things`; any upstream JAT source change still
requires separate authorization. A successful runtime promotion also advances
the extension patch version consistently in both extension copies, runtime
manifests, candidate locks, and template bootstrap pins.

GitHub does not start pull-request workflows for a PR created with
`GITHUB_TOKEN`. After opening or updating the draft promotion PR, maintenance
uses the supported `workflow_dispatch` event to start `ci.yml` on the exact PR
branch SHA. The run verifies that checkout SHA against the supplied SHA and
executes the full Linux/Windows CI matrix.
JAT source archive requests use that read-only workflow token only on the
GitHub API host.
This dispatch path becomes available after the updated `ci.yml` reaches the
default branch; its first main-branch CI run also builds and stages the exact
main candidate.

On `main`, the trusted `ci.yml` run builds a versioned VSIX only after the
required tests and managed-runtime checks pass. After that workflow completes
successfully, the release workflow validates its exact workflow ID/path, run,
jobs, GitHub Actions check app, repository, branch, and source SHA. It then
downloads the VSIX candidate from that exact CI run, verifies its packaged
source bytes and receipt, builds the Python distributions, and uploads a
90-day Actions workflow artifact containing the candidate, checksums, runtime
identities, and provenance receipt. Staging does not create a Git tag or
release.

## Previewing and publishing

Open **Stage and publish release artifacts**, choose `main`, and run with the
single approval field left at `REJECT`. This is a read-only preview: its summary
shows the verified release version, exact main SHA, CI and staging evidence, and
immutable artifact ID. No GitHub release, tag, or template is published.

To publish, rerun that workflow on `main` and intentionally select `APPROVE`.
The workflow resolves the dispatch's exact main commit and the newest successful
trusted staging run for that SHA, then requires its unique unexpired artifact.
Both workflow runs and artifact inventories are paginated. Discovery never falls
back to a stage for another commit or an older run with more convenient evidence.
If CI or staging is incomplete, missing, expired, or ambiguous, the run stops
with an explanation. Wait for qualification or produce fresh staging evidence
before retrying. Publication remains supported only from current `main`; other
source branches go through the release-request PR first.

The preview verifies the immutable receipts and fresh CI evidence. Approval
repeats discovery and verification; if main changes, an old preview or queued
publication cannot authorize a stale source. Publication and recovery share one
repository-wide lock, separate from staging. The workflow revalidates the
trusted CI run, stage run, candidate bytes, controller/JAT release assets and
digests, and current `main`. Only after that gate does it create or safely
resume the exact versioned draft release/tag, reconcile the staged assets, and
publish the GitHub release and Dev Container template. Before creating the
draft release/tag, it installs the pinned Dev Container CLI 0.89.0 and checks
the template manifest, configuration, bootstrap syntax, and required publish
CLI options. Template publication passes `ghcr.io` as the registry and
`$GITHUB_REPOSITORY/templates` as the namespace. Retries reject changed
sources, candidate bytes, runtime pins, tag targets, or unexpected release
assets. The template validation workflow remains validation-only.

The separate **Advanced release recovery** workflow retains explicit source and
staging-run overrides and the paired empty-draft recovery fields. Use it only
when intentionally recovering an identified draft. It calls the same guarded
publish implementation under the owner's identity; it cannot bypass current-main,
CI, provenance, digest, tag, or draft protections. Its approval also defaults to
`REJECT`. Ordinary publication does not require this recovery workflow.

The repository must allow GitHub Actions to create pull requests. If that
permission is disabled, maintenance leaves its generated branch and qualification
evidence intact and reports the PR-creation failure. It does not
change repository permissions. After the permission is corrected, the PR
handoff regenerates the candidate from the qualified current `main`, without
rebasing historical maintenance commits or copying their older manifests.
Missing generated changes come from the verified controller/JAT receipts.
Before replacing an existing branch, maintenance preserves its tip under
`maintenance/rcc-runtimes-backup-<sha>` and pushes with an exact lease. Manual
changes remain recoverable there for separate review. An existing attempt is
reused only if its complete tree matches fresh generation and it contains the
qualified main commit. The full CI dispatch names the resulting SHA.
Branch dispatches run qualification; promotion still requires current `main`.
Published JAT digests bind the actual archive bytes. A local rebuild is a
separate candidate even when it uses the same recipe. A mismatch in source,
archive, native execution or tool receipts stops promotion. Existing releases
retain their original assets and integrity checks.
An unchanged branch with no diff from `main` does not create an empty PR.
The handoff retains the detailed preflight report when the branch already
contains the generated update, so a retry does not erase source or artifact
provenance from the PR description.

## 0.1.35 runtime adoption

The 0.1.35 extension candidate and 0.1.5 Dev Container template adopt RCC
18.19.7 at `758c97808bef8ae8bc5779d82c23ee11abfa47b3`. Native Room Store
capture requires that version, and encrypted snapshot metadata accepts its
artifact receipts while retaining support for previously supported versions.
Both extension copies, bootstrap pins, runtime manifests, and release locks
advance together. RCC 18.19.7 fixes pip installation targeting the wrong Python
interpreter during legacy Conda/micromamba environment builds.

Compatible immutable JAT runtime `v0.1.13-jat-runtime` uses source
`3a3d897c31264308f1c1721d8fc3c9ebca4c8293`. Its Linux and Windows qualification,
publication, and postpublication checks passed in
[run 38891273008](https://github.com/joshyorko/josh-all-the-things/actions/runs/38891273008).
Room controller qualification and JAT compatibility passed in
[maintenance run 38891973950](https://github.com/joshyorko/josh-room/actions/runs/38891973950).
The first promotion attempt hit a stale already-merged maintenance branch;
after resetting only that branch to current main with an exact lease, the
failed promotion job resumed using the same qualified artifacts and immutable
controller prerelease. No platform rebuild or artifact replacement was needed.

The release workflow reports the staged SHA256SUMS in its log and summary for
owner review. Josh must still supply the exact current source SHA, staging run
ID, and `APPROVE`; leave both empty-draft recovery fields blank for a new
release. Staging does not publish the extension or template.

## 0.1.36 filtered-capture runtime adoption

The subsequent 0.1.36 extension candidate and 0.1.6 template retain the 0.1.35
controller and RCC 18.19.7 pins. Their JAT source and both platform artifact pins
advance together to immutable
[`v0.1.14-jat-runtime`](https://github.com/joshyorko/josh-all-the-things/releases/tag/v0.1.14-jat-runtime),
source `fe43065a654d1649ba9ebe5a6f202eac612e4385`. This runtime embeds JAT's
explicit filtered-capture implementation; the previous dependency-only runtime
does not establish that capability.

The Linux and Windows source-embedded archives passed filtered restore and native
schema-v3 promotion qualification in
[run 38934211098](https://github.com/joshyorko/josh-all-the-things/actions/runs/38934211098).
After separate approval, native publishers pushed those unchanged archives in
[run 38938335140](https://github.com/joshyorko/josh-all-the-things/actions/runs/38938335140).
[Run 38938737552](https://github.com/joshyorko/josh-all-the-things/actions/runs/38938737552)
verified registry layers, uploaded the eight hash-verified assets to the known
draft ID, and published the immutable prerelease from that exact source. The
driver commits are publication tooling, not runtime source. Resolved freezes
were recovered from the qualified archives without rebuilding them.

Room adoption verifies the published source archive, actual release asset
metadata, original receipts, and RCC provenance before updating the four JAT
manifest/lock objects. The still-unpublished Room candidate remains 0.1.36;
published 0.1.35 artifacts are untouched. Final source qualification and a fresh
stage must follow adoption. Josh still supplies that exact source SHA, stage run
ID, and `APPROVE` for final Room publication.

Managed consumer acceptance uses a separate synthetic Python RCC project to
verify user environment capture and restored artifact anchors. Its environment
must not copy JAT's producer freeze: that freeze contains JAT source-relative
installation hooks and belongs to the producer checkout. The user-project
capture, larger workspace capture and required RCC anchor assertions remain
part of the native consumer gate.

## Resume an interrupted empty draft

The publish workflow retains the release ID returned by the create API and
uses it for subsequent reads and asset uploads. Reads retry at most five times;
creation is never retried automatically. If reads remain unavailable, the run
reports the retained ID and stops without uploading or publishing. This handles
read-after-create failures without assuming whether their cause is API timing
or token visibility.

For a known draft, supply `resume_empty_draft_id` and
`expected_draft_source_sha`. The workflow loads that exact ID directly, without
requiring tag or listing discovery first. Before retargeting an empty draft to
a newly qualified main source, it verifies the expected old source, exact tag,
draft state, non-prerelease state, absence of assets and tag, and original
source-bound body. Existing matching assets and published retries continue
through the unchanged reconciliation gates. A failed lookup never authorizes
creating a replacement draft.

After a workflow repair changes main, wait for that new source's CI and staging
run, then use the new `source_sha` and `stage_run_id` with the preserved draft ID
and its original source SHA. Do not reuse the older source's staging input for
the repaired workflow. Final publication still requires Josh's `APPROVE`.

## 0.1.40 runtime adoption

The 0.1.40 extension candidate and 0.1.10 Dev Container template adopt
[JAT v0.1.15-jat-runtime](https://github.com/joshyorko/josh-all-the-things/releases/tag/v0.1.15-jat-runtime)
from source `aa8d5ec7d628d44baed838f5e39983badcc99fe3`. Both controller
platforms retain RCC 18.19.7 at `758c97808bef8ae8bc5779d82c23ee11abfa47b3`.
The controller artifacts were produced from
`d90860fc8352a86ec26b6b3253d5e4a5d617f5d8`; native qualification, JAT
compatibility, publication and downloaded-asset verification passed in
[maintenance run 40719166972](https://github.com/joshyorko/josh-room/actions/runs/40719166972).
The consumer manifests, freezes, source/template pins and release locks advance
together. Installed users receive these pins through the published VSIX and
template. Exact-head consumer CI and merged-main release staging remain
separate publication gates.
