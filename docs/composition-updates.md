# Append-only child Save and explicit parent pin refresh

This extension depends on the isolated namespace vertical in PR #216. It does
not admit legacy repository migration, unload, deletion, or release publication.

## Reviewed transaction boundaries

Child Save accepts only an entered, path-bound namespace child, its exact current
logical baseline, and a retained operation ID. Planning stages the source through
held no-follow descriptors, binds its policy, record metadata and content digest,
and compares it with the authenticated saved baseline. Unchanged content does not
publish a new descriptor, catalog record or Restic snapshot. Changed content
reserves its exact logical output in CAS before backup; Restic receives the exact
prior payload snapshot as parent. Completed tagged orphan snapshots are verified
and reused. A claim without a completed snapshot still refuses automatic takeover.

The original child Save contract uses `composition-safety-v2`, preserving existing
operations, catalogs, pins and repository bindings. A separate bounded child-update
ledger reserves and atomically publishes child records. Old v1 namespace readers
reject this contract; their stale CAS cannot overwrite it. Legacy root repositories
remain physically isolated. There is no retention deletion API.

A committed child Save updates only the child's local guard and marker. Both
old/new marker combinations are accepted solely when resuming that same committed
operation. Content changed after remote commit is not rebound as saved. A parent
is never refreshed implicitly.
If local rebinding fails after a verified remote commit, the CLI returns a nonzero
`saved-local-binding-unverified` receipt containing the saved pin and operation ID.
The working folder and later local edits remain unverified. Preserve both the
receipt and local edits; do not clear the guard or start a blind replacement.
Committed-operation retries re-read the exact descriptor and verify restored
payload bytes before reporting success or rebinding metadata.

For a bound child or Catalog, the extension can use the loaded MinIO or S3
Dimension's domain and generation to look up the identity in SecretStorage.
An incomplete or mismatched row requires an explicit status check. Preview
and apply each receive their own credential handoff and verify the live
keyset and namespace. A disconnected R2 source need not be opened to save
to MinIO. A change of identity or authority can still block the save.

Each phase opens a fresh, locked [Restic session](restic-adapter.md#snapshot-operations)
when the managed runtime supports it. During an initial standalone Linux
child apply without components, one session can inspect the parent, run a
single approved backup and verify its result. If the writer fails to exit
cleanly, that attempt cannot publish a descriptor. A retry of the approved
operation can recover one tagged snapshot only after a separate restore
and full content comparison. A missing or ambiguous capture stays blocked.
Catalog saves, retries, component captures and Windows keep separate backup
commands. Older runtimes retain their original command paths.

On Linux the managed RCC artifact can include precompiled Python modules
for child and whole Catalog saves and encryption status. The controller
uses the ordinary source resolver and checks the selected file's digest
and Python's checked hash. A source change or an unavailable cache uses
the source path. This cache contains program code only. It does not keep
a process, credentials, approval or repository session alive across calls.

Parent refresh requires a current exact parent baseline and explicit
`child-path=exact-snapshot` selections. It proves availability of those saved child
pins, restores the immutable old parent privately, changes only its manifest, and
publishes a new parent with exact lineage. Existing child paths and Room IDs cannot
be remapped. Unselected pins stay unchanged. Historical parent operations and
manifests retain their old pins, regardless of current child latest. Working parent
folders remain bound to their old snapshot; restore the returned new parent pin
into an absent destination to use its updated references.

Review conclusion: these bounded append-only transitions need no unload or
filesystem deletion authority. Independent review and installed/native qualification
of this extension remain separate gates; the prior installed receipt covers only
the earlier PR #216 source revision. Release remains on owner HOLD.

New Git-aware reservations bind the child path, capture mode, staged policy,
approved inventory and source records in the versioned namespace plan. A child
Save retains the authenticated mode. Changes to a ref, stash or index can advance
the child pin even when its working files have identical bytes. A source-only
baseline stays source-only. Recovering Git history requires a new capture from a
repository that still has the objects and refs. Old parents retain their exact
child points across updates and explicit parent refreshes.


## Linked worktrees

For full-repository Catalog children, Save checks linked checkouts next to
the main checkout or under `~/.t3/worktrees/`. It leaves the checkouts and
Git records in place. The snapshot keeps local branches and commits but
omits machine-specific worktree records. A changed child with these records
needs space for a temporary copy.

If you deleted a checkout, Save still checks its Git index for staged work.
For existing checkouts, Save also checks tracked edits and untracked files.
Git-ignored files in linked checkouts stay local. Run `git worktree list`
in the affected repository. Check `git status` in each checkout and commit
or stash unfinished work, including new files. Save again.

Save stops if it cannot verify a checkout, including locked worktrees,
unsupported paths, or a detached commit outside all local branches.
Create a branch to keep a detached commit. Save never prunes worktrees.
These checks apply to **Save Catalog** and **Save Child Room**.

## Save an open Catalog

Choose **Save Catalog** in the Rooms sidebar to review changes to the Catalog
root and its entered child Rooms. The review lists which child pins will
advance. Child Rooms that have yet to be restored keep their pinned recovery
points. An occupied folder, link, unreadable path, or invalid child binding
blocks the Save before publication. To save a child without advancing the
parent, open that child and use **Save**.

A changing whole-Catalog Save reserves encrypted authority capacity for its
reviewed output and an abort receipt before publishing any child point. If
either would exceed the authority limits, the Save stops before admission.
While the intent is pending, other Saves and retirement are blocked in that
Catalog. If the
operation is explicitly cancelled (`SIGTERM` / `SIGINT`), the controller checks
whether the authority accepted its intent, including cancellation during
admission. It attempts to abort that exact pending Save or finalize it if the
parent already committed remotely. If the process stops unexpectedly (for
example, container loss or power loss), or cancellation cleanup cannot reach
the authority, run
`composition save-intent --dimension <id> --namespace <id> --json` to inspect
its operation ID, approval digest, and child publication status. You can either
resume with the exact same sources and approval, or explicitly abandon the
interrupted Save with
`composition abort-save-preview --dimension <id> --namespace <id> --json`
followed by
`composition abort-save --dimension <id> --namespace <id> --approve <digest>`.
Aborting upgrades the namespace authority to `composition-authority-v4`,
preserves every already-committed child or parent recovery point, fences the
aborted operation ID and its capture claims from reuse, and unblocks subsequent
Saves and Catalog deletion. VS Code offers recovery when Catalog deletion is
blocked or a Catalog Save encounters a pending operation during planning or
apply. A change to child metadata alone can invalidate an interrupted Save.
In that case, **Discard & Save** releases the unfinished reservation and
keeps local files and committed recovery points. Cancel to leave the
reservation in place. A fresh Save gets its own approval after recovery.
A child point can already be saved when the parent fails. A completed remote
publication retains the exact operation binding for local marker repair and is
finalized rather than aborted. An unbound capture claim that does not belong to
a committed or aborted operation still requires operator reconciliation.

The reservation upgrades that Catalog's authority format (`composition-authority-v3`,
or `composition-authority-v4` once an interrupted Save is aborted). Older controllers
refuse newer formats. The existing ledger size and record limits still apply.

The Rooms sidebar marks changes against each local Room's saved baseline,
including terminal edits and changes found after reopening VS Code. Check
the affected row in **Rooms** for live operation status. Click the Josh Room
status item to view the current operation and available actions, such as
cancelling, copying a recovery receipt, or opening the Output log.

## CLI

Use `composition plan-child-save` with `--dimension`, `--namespace`, `--room`,
`--child-snapshot`, `--workspace`, and a stable `--operation-id`. Review its request
and `changed` field, then repeat as `composition save-child --approve <digest>`.
Retain the exact baseline, operation ID and digest for retries.

Use `composition plan-parent-refresh` with `--dimension`, `--namespace`,
`--parent-room`, `--parent-snapshot`, a stable `--operation-id`, and one or more
`--set-child path=exact-logical-snapshot` selections. Repeat as
`composition refresh-parent-pins --approve <digest>`. Neither operation accepts
`latest`. Changing a reserved request requires reconciliation, not a new blind retry.

The native **Save Child Room** action is also used by ordinary Save when the
current folder is a guarded namespace child. **Refresh Catalog Child Pins**
publishes one explicitly selected path/pin per action. Pending operation ID,
baseline, output and approval are retained in VS Code workspace state before
publication and cleared only after a verified result. A changed pending approval
refuses a blind retry. Normal unbound/full-Room Save and its component picker
retain their existing routing. Catalog children use explicit component options. A component-bearing
approval uses the v4 namespace contract. Providers and restore stages verify
its references against the isolated repository. Native action tests are not installed-VSIX acceptance.

On Linux the extension can start a controller when the verified runtime is
ready for a trusted Catalog or child, and again when the workspace becomes
dirty. It waits up to 75 seconds for Save. The idle process receives no
provider handoff, age identity or approval. Save checks the current encryption
state when needed, previews the change and waits for the user's confirmation.
The extension keeps the interpreter for up to 110 seconds during review.
When the session has expired before dispatch, Save can use a fresh verified
controller. Cancellation or a crash after dispatch never triggers an automatic
second write. Inspect any pending operation and resume its original ID.

The bounded ledger retains at most 128 child updates and 32 parent operations per
namespace, including initial capture. Reaching a bound refuses further writes;
history is never trimmed. No-op checks restore the authenticated baseline and read
payloads; they avoid new catalog entries, descriptors and snapshots, not all
provider reads or temporary repository locking.

New child-update approvals identify `sha256-framed-v2`: path, entry type, mode,
byte length and file bytes are framed before hashing. Existing immutable
descriptors have no such digest field; they remain readable and their restored
payloads are compared using the new algorithm. Old ledger entries without an
algorithm remain readable and immutable, but cannot be resumed with their old
approval digest. An uncommitted old entry requires reconciliation; a completed
entry may be followed by a newly approved operation at its exact saved baseline.
Neither retries nor history are silently upgraded. Tagged snapshot retries recover
real persisted byte counts and verify actual payload ancestry before publication.

Every child update also requires authenticated `source.composition_policy` equal
to `inherited-rules-v2` on its exact baseline before any staging or publication.
This is independent of operation ID and hash version. New initial captures stamp
it only after proving the rebased policy view; verified updates retain it. Legacy
descriptors remain readable/restorable but cannot authorize new child writes.
Editing an ignore-file comment cannot supply provenance. Legacy-policy
reconciliation is not implemented and never happens implicitly.

The live effective policy digest must exactly equal the authenticated baseline
before staging, for fresh operations and no-ops alike. It is checked again before
capture and descriptor/catalog publication; the private view and restored output
must preserve that same digest. All policy edits, including comments, require
unsupported explicit reconciliation and cannot silently acquire provenance. The
experimental `inherited-rules-v1` marker remains readable/restorable but no longer
authorizes updates: earlier builds could stamp a changed policy. Only new v2
generated captures or verified unchanged-policy v2 updates can supply the proof.
