# Josh Room agent boundaries

Josh Room is a public-first, one-owner, extension-first product for encrypted
development workspaces. The native VS Code extension (`vscode-extension/`) is
the primary user application. The CLI and managed controller supply the shared
domain operations; OMP is a secondary agent-native surface.

- Room of Requirement owns the base image and template.
- Josh All The Things owns capture/restore and Hauler details.
- age owns encryption. R2, MinIO, and S3 are concrete provider backends; the physical bucket/Dimension is the encryption boundary.
- RCC owns runtime environments; Actions owns runtime execution; Hive owns
  agents, models, tools, and task orchestration.
- Do not add web UI (hosted/control-plane web apps or management UIs),
  webview, daemon, watcher, generic provider framework, multi-user auth, sync,
  DevPod/Devsy, automatic bucket administration, or snapshot garbage
  collection. Narrow owner-authorized exception (#202): `josh-room view` may
  serve a localhost-only (`127.0.0.1`), read-only (`GET`/`HEAD` only)
  observability viewer and export self-contained zero-network offline HTML
  snapshots via the closed `ViewStateProvider` contract—never a hosted web UI,
  VS Code webview, background daemon, general-purpose host file server, or
  action/POST control plane. Do not make JAT changes or MinIO infrastructure
  changes.

Never commit real identities, credentials, catalogs, snapshots, private paths,
employer/customer data, or private repository names. Use synthetic fixtures.

Never add an interactive Cloudflare login to normal operations. Cloudflare is
the R2-only authority; MinIO keyset enrollment and catalog reads do not require
Cloudflare. Private R2
configuration lives under `$XDG_CONFIG_HOME/josh-room/` and contains only
non-secret settings plus an opaque keyring profile. Persistent sensitive auth
material belongs in the host OS Secret Service/keyring, not plaintext files or
the container filesystem. Prefer a dedicated bucket-scoped token; do not make
Josh Room depend on private Fizzy/Kamal configuration at runtime.

Provider credentials and encryption material are separate. Never put private
identities or credentials in config, workspace files, logs, receipts, argv, Git,
or examples. A fixed MinIO keyset intentionally makes a bucket credential an
enrollment-capable trust decision, but it never stores a recovery private
identity in the bucket.

## Product-first verification

For any change to user-visible behavior (including controller changes that affect
it), read [verify-product-surface](.agents/skills/verify-product-surface/SKILL.md)
before designing the change. Read the file directly if your agent does not
automatically discover repository skills. Trace the affected installed-extension
workflow, then dogfood that workflow with
[verify-rpa-explorer](.agents/skills/verify-rpa-explorer/SKILL.md) using the actual
candidate and its managed runtime. Use the existing RCC robot, not a new harness.

Report the exact candidate, executed runtime, observed UI result, and verified
postcondition. Retain sanitized evidence at a configurable, private, reboot-safe
location and checkpoint completed scenarios as described in CONTRIBUTING.md;
disposable target scratch is not the only copy of qualification evidence. A CLI/Neovim benchmark, passing unit tests, packaging or managed
runtime acquisition alone is not installed-extension qualification. If a required
UI path or prerequisite is missing, report it as a gap and the feature as not
UI-qualified; do not substitute an easier surface or fake a pass. Explicitly
scoped CLI-only experiments and unrelated maintenance do not require a UI run.

Run affected Python tests (`uv run pytest`), JavaScript extension tests
(`node --test vscode-extension/*.test.js`), OMP tests when affected, the real
JAT/age local vertical when applicable and installed, JSON/shell checks, secret
scanning, and `git diff --check`. Use
[verify-discovery-admission](.agents/skills/verify-discovery-admission/SKILL.md)
when changing discovery admission and
[verify-rpa-explorer-safety](.agents/skills/verify-rpa-explorer-safety/SKILL.md)
when changing receiver fencing or accounting.
Report unavailable tools and secret-gated R2 tests as skipped, never passed.

| Rule | Verification / enforcement |
| --- | --- |
| Exercise the affected primary product workflow | Installed VSIX RPA semantic assertions and actual postconditions; required by policy, not yet an automatic CI gate. |
| Bind evidence to the candidate and managed runtime | Existing candidate/session/installed-file checks, controller parity and runtime receipts; verify the executed source as well as environment pins. |
| Keep the RPA target isolated and bounded | Existing session fence, mission budgets, synthetic fixture and cleanup checks. |

Do not mistake this rule table for proof that an agent ran the checks.

For every pull request, state the documentation impact, exact verification
evidence, and remaining limits. Follow [CONTRIBUTING.md](CONTRIBUTING.md) for
when to update canonical docs and how to report evidence. Keep this file focused
on repository-wide agent boundaries; do not weaken security or publication
protections to make a change easier to document.
