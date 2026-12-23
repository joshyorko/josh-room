# Native Room Store CLI behavior

## Save an object-storage Room

`snapshot create` uses the native Room Store for a selected MinIO, R2, or S3 Dimension when the CLI has that Dimension's encryption material. The CLI keeps the Python `operations.create_snapshot()` API on the portable JAT path.

Run `snapshot preview` to scan the workspace before saving:

```sh
josh-room snapshot preview my-room --source . --dimension archive --json
```

The preview reports scanned bytes, the previous and current entry counts, and any suspicious deletion confirmation token. For a workspace with `robot.yaml`, it sets `rcc_capture_pending`. Preview does not run RCC, initialize the Room Store repository, enroll a keyset, or install Restic.

Save with:

```sh
josh-room snapshot create my-room --source . --dimension archive --json
```

The first Save initializes the Dimension's Room Store repository and publishes a complete logical JAT. Later Saves reuse unchanged Restic data. A no-op Save returns `status: already-saved` and adds no recovery point. Human output says `Already saved — no new backup data`. Temporary Restic lock writes can still occur; this is not a claim of zero network writes.

If a Save reports `deletion-confirmation-required`, review a fresh preview and pass its token back with `--confirm-deletion`:

```sh
josh-room snapshot create my-room --source . --dimension archive --confirm-deletion TOKEN --json
```

Save installs the checksum-pinned Restic 0.19.1 runtime on demand. Preview does not install it. Preview and Enter require an already prepared, verified runtime.

The CLI wheel includes the same pinned Restic manifest and installer as the
VSIX. It resolves these assets inside its installed package, so an installed
wheel does not require a repository checkout or an adjacent VSIX. The separate
published 0.1.52 wheel lacks these assets; its recorded Save failure is not
changed by this correction.

When the source contains `robot.yaml`, Save captures the workspace's RCC Environment Artifact and stores its RCCA as a Room Store component. The managed extension uses RCC v18.20.2. Standalone capture checks the selected supported RCC version before export. Save stops if RCC cannot publish or export that artifact. The source workspace and its robot files also remain part of the complete Restic snapshot.

The CLI does not capture requested Hauler images yet. It fails closed when you pass `--image` or `--all-images`.

## Enter a saved Room

`enter` and `hydrate` inspect the selected catalog record's `payload_kind`:

- `room-store-v1` restores the logical JAT through Restic.
- A record without `payload_kind` uses the existing portable JAT and RCC restore path.
- Any other `payload_kind` fails closed.

For example:

```sh
josh-room enter my-room --dimension archive --snapshot latest --ide vscode
```

The Room Store adapter supports MinIO, R2, and explicit S3 Dimensions. Local storage and explicit portable JAT creation keep their existing paths. S3 uses the existing Restic engine and Dimension encryption boundary; see [S3 setup and acceptance](S3-SETUP.md) for credential handling and the separate real-provider qualification gates.

## Connecting storage

MinIO connection selection shows the connection ID and endpoint so connections
with the same display name can be distinguished. Cancelling this selection does
not start credential entry. Selecting an already configured bucket is safe to
repeat: an identical Dimension definition is reused without rewriting config;
a different definition under the same ID is rejected instead of overwritten.

An empty Secret Service lookup is normal before the first credential is stored.
The native helper's silent no-match exit is recognized as reachable; locked,
disconnected and other error results remain unavailable. Credentials still use
the native secure store, never a plaintext fallback.

## Recover a historical file without entering a Room

The additive `recovery tree|inspect|diff|extract` commands require an exact
historical point. See [historical recovery](historical-recovery.md) for absent
destination safety, format capabilities, native navigation and current limits.
Portable snapshots continue to use the existing explicit whole-Room workflow.
