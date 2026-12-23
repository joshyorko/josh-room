# Architecture

```text
                         optional golden host
                    Room of Requirement image
                              │
                              │ may host
                              ▼
Josh Room native VS Code UX ──┬── managed pinned RCC
                              │       │
                              │       ▼
                              │  JAT Environment Artifact
                              │       ├── JAT runtime
                              │       ├── Hauler via JAT rccPostInstall
                              │       └── tar/zstd and JAT dependencies
                              │
                              ├── encrypts with age ──> selected physical bucket / Dimension
                              └── invokes JAT capture/restore/serve substrate
```

The native VS Code extension is the primary application surface. The CLI and
managed controller are shared implementation/automation interfaces, not a
substitute for the extension's user workflow. Keep domain logic in the existing
controller and qualify changes through the affected installed surface.

Josh Room owns logical projects, encrypted catalog resolution, snapshot
envelopes, encryption orchestration, local/R2 transport, safe hydration,
receipts, the CLI, and the thin Room template. It does not own base images,
Hauler capture internals, runtime environments, Actions execution, or agent
orchestration.

The public repository contains code, schemas, synthetic fixtures, tests, ADRs,
and the thin consumer template. Real credentials, age identities, catalogs,
snapshot objects, private paths, and employer/customer data stay outside Git.

The OMP extension under `omp-extension/` is a second, terminal-native surface.
OMP is the agent harness; Josh Room contributes a plugin to it that calls only the
JSON CLI (`context`, `status`, `snapshots list`, `projects list`, `snapshot create`,
`jat inspect`, `doctor`). It adds no agent loop, daemon, MCP server, or second
domain implementation. See [ADR 0010](adr/0010-omp-extension-surface.md).

The VSIX acquires one pinned RCC binary and keeps its private `ROBOCORP_HOME`
under VS Code global storage. The installed Room controller and JAT execute
from the same JAT RCC v18.20.2 Environment Artifact. JAT owns the recipe,
native freezes and release archives. Room verifies the archive, executing
prefix and tool receipts, plus the controller and verifier shipped in the VSIX.
Commands that need JAT source fetch and check its pinned source separately.
The compatibility fallback builds the pinned JAT recipe locally, verifies it
and records one shared digest. Verification failures stop the operation.

On Linux a trusted, bound Catalog or child can prepare one credential-free
interpreter over private pipes. Its single-threaded parent forks a fresh
process per phase. Encryption status, preview and confirmed apply use separate
handoffs. The controller checks the exact preview arguments and approval hash
before invoking the regular Save checks. The extension requires the RCC exit
receipt, discards the session on runtime or workspace changes, and never
automatically retries a dispatched write. See [Catalog Save](composition-updates.md).

Save requests `rcc_environment=auto` from JAT. A workspace's own Environment
Artifact is a captured component with its own encrypted receipt.

The repository and OCI Dev Container template retain the digest-pinned Room of
Requirement image as an optional pre-optimized/golden-host path. It is not a
dependency of VSIX activation, JAT artifact acquisition, or normal Josh Room
operations.

R2 and MinIO are concrete provider backends. The physical bucket / Josh Room
Dimension is the encryption boundary: each bucket has its own operational age
identity and encrypted catalog. MinIO keyset enrollment and catalog reads do
not require Cloudflare; Cloudflare remains the R2-only authority.

Provider credentials and encryption material are separate. Private identities
and credentials never enter config, workspace files, logs, receipts, argv, Git,
or examples. A fixed MinIO keyset makes bucket credentials an intentional trust
decision while never storing a recovery private identity in the bucket.

Legacy MinIO migration re-encrypts only the outer trusted envelope. It never
rebuilds or restores JAT payloads; production migration requires explicit
approval. Runtime, CI, and live gates remain separate.

Josh Room remains public-first and native-extension-aware. It does not add web
UI, webview, daemon, generic provider framework, automatic bucket administration,
JAT changes, or MinIO infrastructure changes.

## Composition preview

[Composable Rooms](room-composition.md) defines the offline schema/planner and
the retention, crash-consistency and capture-isolation gates that block split
publication. It does not change the storage or restore format.
