# Josh Room

Your development workspaces, on demand, through the native VS Code extension.

The standalone VSIX is the primary Josh Room application: manage storage,
Dimensions, Rooms, recovery points, Save, Enter and JAT tools from the native
editor UI. The Python CLI and managed controller provide the shared encrypted
snapshot operations; the OMP extension is a secondary agent-native surface.
Josh Room gives logical names to encrypted development-workspace snapshots and
restores them into a local or remote development workspace.

R2, MinIO, and explicit Amazon S3 / S3-compatible storage are concrete provider backends. Each physical bucket / Josh Room
Dimension is one encryption domain with its own operational identity and
catalog. MinIO and S3 keyset enrollment and catalog reads do not require Cloudflare;
Cloudflare remains the R2-only authority. Provider credentials and encryption
material are separate, and private identities or credentials never appear in
config, workspace files, logs, receipts, argv, Git, or examples.

Open the **Josh Room** Activity Bar view in VS Code or VS Code Insiders, connect
storage, and choose a Room to enter. See the standalone VSIX instructions below.

The Room of Requirement host image is optional.

## Move a folder with JATT

Josh Room uses [JATT (Josh-All-The-Things)](https://github.com/joshyorko/josh-all-the-things)
to pack a folder, including uncommitted files, into one archive called a haul.
Try it without cloud storage in VS Code. Open **JAT Tools** in the Josh Room
sidebar.

1. Put a text file in a new folder called `demo`. Choose **Pack Folder into JAT**,
   select `demo` and save `demo.haul.tar.zst` beside it.
2. Choose **Workspace only** and press Esc to skip advanced options.
3. Choose **Restore Workspace**, select the haul and pick a parent folder.
   Name the new folder `demo-copy` and open it to check your file.

Keep secrets out of the folder. JATT doesn't read `.gitignore`.

## Standalone VSIX

Maintainers can request a release from an existing branch with the trusted
main-branch workflow:

```bash
gh workflow run request-release.yml --repo joshyorko/josh-room --ref main \
  --field source_branch=chosen-branch --field bump=patch
```

The workflow opens a draft release PR and dispatches full CI for its exact
generated commit. Review and merge only after Linux, Windows, and managed
runtime qualification pass. Main then stages the exact merged source. In
**Stage and publish release artifacts**, select `main` and leave the single
approval field at `REJECT` to preview the verified version, SHA, and evidence.
Rerun with `APPROVE` to publish; no internal IDs are needed. See the
[release maintenance and staging guide](docs/rcc-maintenance-to-release.md)
for exact gates and limits.

On a plain supported Linux amd64 VS Code or VS Code Insiders host, install the
released VSIX directly:

```bash
code-insiders --install-extension /path/to/josh-room-1.0.10.vsix
```

The extension acquires its pinned RCC binary and one JAT Environment Artifact
under VS Code global storage. The installed Room controller runs in that same
environment with age, Restic and Hauler. On Linux, opening a trusted Catalog
or child Room can prepare the controller before Save. Preview and confirmation
still happen once you choose Save. No Homebrew, host RCC, host
Hauler, Action Server, global Josh Room CLI, or Room of Requirement image is
required. The standalone VSIX requires no host enrollment.

## Optional Room of Requirement golden host

The repository still offers a pre-optimized Room of Requirement entrypoint for
development and comparison. This path is optional and is not required by the
VSIX:

```bash
devpod up github.com/joshyorko/josh-room --ide vscode-insiders
```

DevPod clones the repository, discovers the root `.devcontainer`, starts the
digest-pinned golden image, copies the extension into the user-scoped VS Code
server directory, and opens VS Code Insiders with the Josh Room Activity Bar
view. The bootstrap does not install a global Josh Room CLI or runtime tools.

The same configuration is published for standard Dev Container template
consumers:

```bash
devcontainer templates apply \
  --template ghcr.io/joshyorko/josh-room/templates/room:0.1.2
```

The OCI template is an additional standards-based distribution path. DevPod
does not require users to apply it when opening this repository directly.

## What it is not

Josh Room is not an image factory, backup daemon, source-control system, remote
development provider, agent harness, package runtime, scheduler, or multi-user
platform. It may run in a published Room of Requirement image, but the
standalone VSIX does not consume or require that image.

## Synthetic local demo

Install the CLI and point it at a checked-out Josh's All the Things tree:

```bash
uv tool install -e .
export JOSH_ROOM_JAT_ROOT=/path/to/josh-all-the-things
export JOSH_ROOM_IDENTITY=/path/to/synthetic-daily.agekey
export JOSH_ROOM_RECIPIENTS='age1daily...,age1recovery...'

josh-room doctor --backend local
josh-room snapshot create demo-project --source ./examples/demo-project
josh-room hydrate demo-project --destination ./demo-restored --ide terminal
```

Never commit an age identity, R2 credential, real catalog, or snapshot.

## Private instance

The Cloudflare Worker authenticates Josh in the browser and returns only a
short-lived, bucket-scoped runtime session to the disposable Room. Persistent
R2 authority and the operational age identity do not live on the host or in
the repository. See [private R2 setup](docs/R2-SETUP.md).

Production snapshots require independent daily-use and offline-recovery age
recipients. Every recipient must decrypt independently. The private R2 bucket
remains private; object keys contain only ciphertext SHA-256 digests.

## Josh's golden path

### Room use

The optional golden-host template copies the native extension without running a
JAT workload. On a plain host, the packaged extension owns RCC bootstrap and
the JAT artifact owns Hauler.

For daily use, open the Josh Room Activity Bar view, connect or select storage,
then use the native Enter Room and Save Room commands. For CLI automation or a
scoped diagnostic, the underlying operations are also available:

```bash
josh-room doctor --backend r2
josh-room enter hive
```

Cloudflare R2 uses the existing OAuth flow: the first R2 operation opens a local
browser authorization and reuses its short-lived session until expiry. MinIO
uses a user-supplied endpoint and masked credentials entered once through the
native Connect Storage flow. S3 uses an explicit region and bucket, an optional
HTTPS endpoint, and masked access/secret/session credentials through the same
private authority seam; see [S3 setup and acceptance](docs/S3-SETUP.md).
A reusable Provider Connection owns that authority;
each Dimension is one bucket-backed encrypted catalog, containing Rooms and
their immutable JAT history. R2 and VS Code Insiders are the defaults.
Extension-mode `doctor` reports the managed RCC/JAT runtime and controller
state; standalone CLI mode may report optional host integrations separately.
`enter` discovers logical project names from the encrypted R2, MinIO, or S3 catalog
selected for the Room, hydrates safely, then launches VS Code Insiders.

The bundled extension provides a native Rooms TreeView, toolbar actions,
per-Room Enter/Serve/Delete actions, Docker-style operation progress, and a
timestamped Josh Room log channel. Save, Enter, Delete, and JAT
Build/Restore/Serve show their real auth, encryption, R2 transfer, and
RCC/Hauler stages with percentages where the underlying operation exposes real
measurements. A visible pulse travels through the status-bar progress track;
indeterminate JAT phases use a moving scanner instead of a fake percentage. The
current Room quietly changes to `Needs save` after workspace edits and returns
to `Saved` when those contents are reverted to the captured baseline. Clicking
its status-bar Save indicator opens the existing Save flow.
Repositories do not need a Josh Room `.vscode/tasks.json`.
`Josh: Save Current Room` saves the open Room using its existing binding. The
first Save in a session asks whether to include local OCI images; later Saves of
that Room reuse the choice and show it in the preview. To choose another scope,
use `Josh: Save Folder As Room`. That command opens a folder picker and a Quick
Pick of saved Rooms plus “Create a new Room”. The selected folder is
the snapshot source. Creating a new Room initializes its missing root
`AGENTS.md` and configured VS Code files before preview; existing files remain
unchanged. See [workspace onboarding and capture policy](docs/workspace-capture-policy.md)
for editor settings and CLI options. Selecting an existing Room appends an immutable
snapshot and advances its `latest` pointer; it does not create another logical
Room. `Josh: Enter Room` reopens an already materialized `(Dimension, Room)` on
the device without downloading it again. A missing Room is restored beneath
the configured Josh Room workspace root; selecting another historical JAT reuses
that same folder after an explicit clean/dirty-state confirmation.
Save can include all tagged local OCI images in the JAT haul. Right-click a Room
and choose `Josh: Serve Room Content…`, or right-click a logical recovery point
and choose `Josh: Serve this Logical JAT…`. Logical Room Store snapshots offer
Files, Registry, Files + Registry, or Auto through the existing
`josh-room snapshot serve` path; no portable export is needed first. Ports are
selected by JAT and reported through a private startup receipt. The extension
uses those actual endpoints for status, Copy Fileserver URL / Copy Registry URL,
and image addresses. A JAT workspace archive is served as an archive, not as its
nested source files. Legacy portable snapshots retain their older command path
without the logical-JAT mode picker. Stopping the foreground terminal cleans up
staging.

Automatic endpoint reporting requires the matching qualified JAT runtime;
current released JAT pins lacking that contract fail clearly instead of guessing
fixed ports. **Unpatched Hauler 2.1.1 already supports artifact serving.** Its
fileserver listens on all interfaces, while its displayed `127.0.0.1` URL is the
local connection address. The mode picker and CLI disclose possible network exposure before startup.
The startup receipt and status report the actual listener scope; the registry remains localhost-only. Hauler's optional future bind-host
feature is not required. No dependency pin is promoted by this PR. See
[native serving](docs/room-store-export.md#native-serving-endpoints) for the
receipt/runtime qualification gate. Room View's separate read-only observability
transport remains strictly bound to `127.0.0.1` and does not start Hauler.

A separate `JAT Tools` view preserves one-off automation outside the Room/storage
workflow: pack any folder into a portable capability capsule (with optional
images.txt, Hauler manifest, chunked, or explicitly slim advanced capture),
inspect a capsule's inventory, extract one selected reference, restore a
workspace, serve a capsule (Auto / Files / Registry / Files + Registry), export
images for containerd, or seed a registry or directory. New operations invoke the
canonical JAT CLI contract inside the acquired JAT Environment Artifact; Hauler
behavior stays owned by JAT. These commands require no Room, catalog, OAuth, or
R2 operation.

Inspect shows the stored JAT reference and any digest reported by JAT. Show
Images lists OCI registry repository names. Select one to copy its catalog
name. Older receipts provide no verified source-to-pull mapping, so the
extension offers no image-specific pull command. With a version 1 JAT Serve image mapping, Show Images also presents
the recorded source, stored identity and digest. Copy Pull Command copies the
producer-verified immutable reference for the active localhost session. Closing
Serve expires that reference. Missing or incompatible mappings retain catalog
browsing without a pull action. Extract suggests a new folder for the selected entry.
Export Images saves all images together in one containerd archive.

Room rows show Current and the known save state. Recovery points show their date,
Latest and Open status, and logical or portable kind. Their full ID is available
in the tooltip. Room context menus contain Link, Repair, Serve and Delete; ready
Dimensions expose settings and maintenance, with MinIO recovery actions where
applicable. The Save preview identifies the destination and capture scope and
lists any deletions that need confirmation. Choose Show Details on a Save receipt
to inspect sanitized evidence in the Josh Room output. Unsaved editor buffers are
not captured until their files are saved.

Delete Snapshot is available from the Room row and lists that Room's recovery
points. Individual recovery-point rows also offer a scoped Delete Recovery Point
action. Both require modal confirmation; deleting Latest promotes the newest
remaining recovery point, while deleting the final one removes the now-empty
Room. Delete Room is a separate irreversible action that names the Room,
Dimension, and affected recovery-point count. Active Rooms and recovery points
cannot be deleted. Objects remain protected whenever another snapshot
references them. An invalid workspace binding blocks deletion until it is linked
or repaired. Completed deletion reloads the authoritative catalog; a refresh
failure does not repeat the mutation. Cleanup-pending or incomplete controller
receipts are shown separately from completed removal. R2 deletion uses the
controller’s existing Cloudflare/device authorization and age material. MinIO
deletion uses the selected Dimension’s encryption keyset. Storage, encryption,
and hydration remain owned by the CLI. See the [deletion evidence and regression
account](docs/receipts/issue-165/README.md).

## Extension surfaces

Josh Room has two native extension surfaces over the same CLI/controller
authority:

- The **VS Code extension** (`vscode-extension/`) owns the graphical Dimension,
  Room, Save/Enter, storage, and JAT tools UX.
- The **Oh My Pi (OMP) extension** (`omp-extension/`) owns agent-native Room
  context: a compact Room status indicator, the `/room` action hub and direct
  subcommands, read-only snapshot and Room browsing, explicit checkpoints, and
  bounded model tools with native OMP approval tiers. See
  [omp-extension/README.md](omp-extension/README.md) and
  [ADR 0010](docs/adr/0010-omp-extension-surface.md).

Neither surface reimplements provider, encryption, marker, storage, RCC, or JAT
logic.


```text
josh-room workspace-check [--workspace <path>] [--json]
josh-room doctor [--backend local|r2] [--ide terminal|vscode|vscode-insiders] [--json]
josh-room projects list [--backend local|r2] [--json]
josh-room rooms remove <project> [--backend local|r2] [--json]
josh-room snapshots list <project> [--backend local|r2] [--json]
josh-room snapshots remove <project> <snapshot> [--backend local|r2] [--json]
josh-room snapshot create <project> [--source <path>] [--image <ref> ... | --all-images] [--backend local|r2] [--json]
josh-room hydrate <project> --destination <path> [--backend local|r2] [--ide terminal|vscode|vscode-insiders] [--json]
josh-room enter [<project>] [--backend local|r2] [--ide terminal|vscode|vscode-insiders] [--json]
josh-room serve <project> [--snapshot latest|<id>] [--backend local|r2|minio] [--dimension <id>] [--json]
josh-room enter <project> --ide nvim --path <room-relative-file> [--snapshot latest|<id>] [--dimension <id>]
josh-room provider connection list [--json]
josh-room provider connection create|update|reconnect|disconnect [options] [--json]
josh-room provider bucket list|create|check [options] [--json]
josh-room dimensions list [--dimension <id>] [--with-hierarchy] [--json]
josh-room auth start [--purpose encryption|r2] | wait [--purpose encryption|r2] | cancel | status [options] [--json]
josh-room jat build --source <path> --output <haul.tar.zst> [--image <ref> ... | --all-images] [--images-file <images.txt> ...] [--hauler-manifest <manifest.yaml> ...] [--chunk-size <size>] [--exclude-extras] [--json]
josh-room jat restore --haul <haul.tar.zst> --destination <path> [--json]
josh-room jat inspect --haul <haul.tar.zst> [--json]
josh-room jat extract --haul <haul.tar.zst> --reference <ref> --destination <path> [--json]
josh-room jat serve --haul <haul.tar.zst> [--mode auto|files|registry|both] [--fileserver-port 0] [--registry-port 0] [--startup-file <private.json>] [--json]
josh-room jat export --haul <haul.tar.zst> --output <images.tar> [--json]
josh-room jat copy --haul <haul.tar.zst> --to <registry://...|dir://...> [--retries <n>] [--plain-http] [--insecure] [--json]
josh-room view serve --provider <name|module:attr> [--port 0] [--interval 5] [--require-token] [--json]
josh-room view export (--provider <name|module:attr> | --from-state <state.json> [--attachments-dir <dir>]) --output <file.html> [--no-attachments] [--max-size 50MB] [--sensitivity-ack] [--json]
josh-room view inspect <file.html> [--json]
```

The native extension also offers **Josh: Check Workspace**. This read-only
check uses the same local workspace validation as Save and does not query a
provider or prove that a Room Store Save will succeed. If linked Git worktrees
are reported, inspect them with `git worktree prune --dry-run --verbose`; Josh
Room never prunes them automatically.

`provider connection` and `provider bucket` are the canonical storage boundary.
The older `connections` and `buckets` command families remain compatibility
aliases only. `enter` resolves the selected Dimension and Room, reuses a
corroborated device-local materialization when present, or hydrates into the
configured workspace root and launches the selected IDE only after durable
completion. For a single edit before hydration, use on-demand editing.

### Edit a Room file before hydration

In VS Code with a Linux extension host, run **Josh Room: Open Room File…**,
choose a MinIO or S3 Room, and browse to a UTF-8 text file up to 2 MiB.
The same picker offers exact Catalog parent and child recovery points.
If the Rooms view already has a list, the picker can show those entries
immediately. Choose **Refresh Room list** to query storage again. The controller
verifies the selected recovery point against storage before opening a file.
Within one Open Room File session it reuses the keyset, catalog and Catalog
authority it authenticated for that session's first choice or listing. Save
re-reads and re-authenticates them before its conditional write, so a recovery
point removed or retired during browsing is refused at Save.
You can also enter a relative path. To reopen a draft against an older
snapshot, use **Open Room File…** on that recovery point in the Rooms view.
The editor reads the pinned file and any existing draft without hydrating
the workspace. Opening a parent file leaves child recovery points pinned.
**Enter Room…** still opens the full filesystem workspace.

On a Room draft tab, **Save Room Draft** and the editor's Save action both
commit to Room storage. The success notice follows conditional upload and
ciphertext read-back. A failed or stale write leaves the buffer modified.
Save actions on ordinary file tabs still save to the local filesystem.

The first draft save can reuse the controller session from Open Room File.
The session closes after one save attempt, when the tab closes, or after
30 seconds waiting for a save. Subsequent saves start a managed controller.

VS Code can store plaintext recovery backups of modified native editor
buffers, even with hot exit turned off. The extension asks before loading
the first Room file in a session. Use an editor profile suitable for that
plaintext exposure. The extension and controller pass file text through
memory and pipes. The remote draft is encrypted for its recovery recipients.

Use a Linux terminal with Neovim 0.10 or later and age installed. Sign in to a Dimension
with a Room Store snapshot.

```bash
josh-room enter room-synthetic --dimension minio-main --ide nvim
```

Choose a file in Neovim or append `--path notes.txt` to open it directly.
Use `:RoomBrowse` or `:RoomOpen relative/path.txt` to switch files.
Enter pins the recovery point selected from the encrypted Catalog and
reads existing UTF-8 text files up to 2 MiB from its Restic snapshot.
Save publishes the usual snapshot. You can choose the file after
publication. On first use, the managed Restic runtime may need installing.
Large directory trees, repository indexes, and storage latency can add
time. Use full hydration for a local filesystem tree, builds, or other editors.

For frequently used entry files, MinIO and S3 publishers can still opt
in to a bounded age-encrypted copy from an exact snapshot. Opening that
file directly with `--path` skips Restic.
In VS Code, choosing **Enter a relative path** for the same file also skips
Restic.

```bash
josh-room room-store prepare-edit room-synthetic --dimension minio-main \
  --snapshot <id> --path notes.txt
```

Use `:w` to save an encrypted draft to the Dimension. Neovim acknowledges
the write after a conditional upload and verification of the exact ciphertext
from storage. A rejected or unconfirmed write leaves the buffer modified.
S3-compatible editing requires conditional PUT support and permission to
read and write the edit objects and distinguish missing keys. After a newer
snapshot is published, use `--snapshot <id>` to reopen the draft against
its original recovery point.

The latest draft for each pinned path survives loss of the client disk
as long as the bucket retains the object. Josh Room prints its opaque
object key on a normal editor exit. To recover with the offline recovery
identity, download the object from that Dimension. If you lost the key
receipt, list `edit/v2/draft/` and identify the draft by the Room, path,
and snapshot ID inside the decrypted file. Catalog drafts use
`composition/v1/<namespace>/edit/v2/draft/`. The draft also contains the
original file digest. Run this command in a private terminal.

```bash
age --decrypt --identity /path/to/recovery.agekey /path/to/saved-draft.age
```

Keep a separate copy of the ciphertext for recovery after bucket loss.
The prepared file and draft use locators derived from the operational
identity. If the identity changes, recover an existing draft using its
object key and offline identity, and prepare the entry file again. Drafts
from the earlier local-edit candidate can still be decrypted from their
original `edit-drafts` directory. To put a draft into a new Room snapshot,
hydrate the Room, apply the recovered text, and use the regular Save workflow.

## Opt-in agent session checkpoint

The [native agent recovery checkpoint](docs/native-agent-recovery.md) provides
host-admitted T3 process isolation and encrypted Codex/qualified Claude native-file
capture and verification. Explicit single-session Codex history materialization uses a Linux
anonymous-inode transaction; whole-profile native restore remains blocked.
Codex and the narrow Claude linear-text slice are history-only. T3 capture remains
blocked on a missing upstream identity-preserving recovery API. Normal Save and Enter are unchanged.

## Evidence and current limits

For user-facing changes, qualify the actual installed candidate with the existing
[RCC RPA explorer](scripts/rpa_explorer/README.md) and
[product-surface verification skill](.agents/skills/verify-product-surface/SKILL.md).
CLI/Neovim, unit-test, packaging and managed-runtime results are separate
engineering evidence, not proof of the native extension workflow.

The test suite includes real synthetic JAT/Hauler/age local hydration and a
secret-gated private R2 create/read-back/catalog/fresh-hydrate acceptance test.
Generic S3 tests do not substitute for live R2 evidence.

The optional golden-host readiness gate resolves the `secure` Room image to an
immutable digest and runs a clean non-root Podman smoke proving its image
contract. That evidence does not substitute for the standalone VSIX gate.

This remains a review checkpoint, not the final portability release. The standalone clean-container
VSIX acceptance and dedicated short-lived R2 credential rotation remain open.
Josh Room consumes the immutable JAT RCC v18.20.2 Environment Artifact during
extension bootstrap, and Save requests JAT `rcc_environment=auto` with optional
typed receipt metadata. RCC/JAT retain ownership of acquisition and production
details. Actions Runtime, Hive projections, OpenAI uploads, periodic capture,
and garbage collection remain deliberately deferred.

Cloudflare OAuth uses the official hosted Josh Room authority by default.
`JOSH_ROOM_AUTH_URL` is an optional override for self-hosted or custom
deployments; the public repository contains no personal account configuration.

Legacy MinIO migration re-encrypts only the outer trusted envelope. It never
rebuilds or restores JAT payloads, and production migration requires explicit
approval. The embedded payload remains byte-identical.

Josh Room remains public-first and native-extension-aware. Runtime, CI, and live
gates are reported separately. The project does not add web UI, webview, daemon,
generic provider framework, automatic bucket administration, JAT changes, or
MinIO infrastructure changes.

See [architecture](docs/architecture.md), [Room View](docs/room-view.md), [ADRs](docs/adr), and
[deferred integrations](docs/DEFERRED-INTEGRATIONS.md).
