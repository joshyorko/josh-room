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

The standalone VSIX owns acquisition of the pinned RCC binary and keeps its
private `ROBOCORP_HOME` under VS Code global storage. It consumes the immutable JAT RCC v18.20.0 Environment Artifact; JAT remains a separate source and
runtime substrate, and Hauler remains JAT-owned through its `rccPostInstall`
contract. RCC owns environment specifications, artifact verification, and
materialization. Save asks JAT for `rcc_environment=auto` and may carry typed
Environment Artifact receipt metadata inside the encrypted inner manifest.

The current VSIX executes the controller source packaged under its own extension
root; the controller artifact's `source_sha` records environment-build provenance,
not the source revision executed by a later VSIX. In local-build fallback, JAT
artifacts remain lazy for non-JAT operations; a JAT-backed operation builds and
verifies a local artifact through managed RCC and persists its digest in fallback
state.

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
