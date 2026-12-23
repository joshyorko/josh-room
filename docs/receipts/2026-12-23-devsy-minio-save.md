# Child and Catalog Save in Devsy CI

## Packaged extension Save

The [final comparison](2026-12-23-devsy-minio-startup.tsv) ran three
rounds in different orders. Each cell shows the median and range of three
saves. The speedup compares 1.0.9 to the build with both optimizations.

| Sidebar | 1.0.9, s | Child writer, s | Writer and checked imports, s | Speedup |
| --- | ---: | ---: | ---: | ---: |
| Loaded | 38.617 (37.874–49.898) | 5.259 (4.971–5.437) | 3.868 (3.773–4.233) | 9.98× |
| Cold | 38.174 (37.908–38.855) | 6.670 (6.466–6.725) | 5.040 (4.860–5.130) | 7.57× |

The 100× target on the loaded-sidebar fixture is 0.386 s. The final build
would still need a further 10.02× improvement to meet it. All trials count,
including the slowest baseline. These are small samples on one host.

All three versions used the final local RCC artifact. The earlier VSIX
versions used their own packaged controller sources, without the startup
loader. The 1.0.9 controller used its original Restic command path.
The current published runtime does not include the new commands or the
precompiled imports. Installing only a VSIX cannot reproduce these results.

### Earlier writer comparison

The [12 extension runs](2026-12-23-devsy-minio-extension.tsv) ran serially,
alternating versions against the previous local writer runtime.

| Sidebar | 1.0.9, s | Child writer, s | Speedup | Controller launches |
| --- | ---: | ---: | ---: | ---: |
| Loaded | 37.329 (37.205–38.192) | 4.991 (4.916–5.244) | 7.48× | 5 → 2 |
| Cold | 37.732 (36.036–37.922) | 6.710 (6.396–7.227) | 5.62× | 5 → 3 |

### Timing boundary

The timed path started at `saveRoom({current: true})` in the extracted VSIX
and ended when it returned a verified marker. Each run used the same 4 KiB
Git child edit and a fresh loopback MinIO fixture in Devsy CI. With the
sidebar loaded, both versions first loaded a live hierarchy and checked
workspace status outside the timer. The cold runs omitted this setup.
All runs started with an existing hydration receipt and a ready runtime.

Node 22.23.4 ran the packaged JavaScript with the extension test suite's
VS Code doubles, in-memory SecretStorage and automatic confirmation.
The readiness hook selected one locally acquired artifact per series.
The real RCC v18.20.0 processes, controller, age, Git, Restic
and MinIO handled the operation. The test checked each process receipt,
one approval, two identity lookups, operation completion, an unchanged
parent pin and an absent fourth child. After timing, a separate restore
to an empty folder had to match all paths, modes, bytes and link targets
and pass `git fsck --full`.

These measurements exclude installation, editor rendering and human
decision time. The RPA Explorer's workspace editor action addresses the
ordinary draft fixture. It cannot edit and verify this bound Git child.
Installed VS Code and remote Harvester performance remain unqualified.

## RCC command timings

The [21 command sequences](2026-12-23-devsy-minio-launches.tsv) replayed
the extension's calls with real RCC processes, a private scoped key handoff
and the Git edit below. Each row used a fresh MinIO fixture. The timer began
after any hierarchy load and ended when approved apply returned. These runs
selected commands in Python. They measure the controller boundary and exclude
the extension's JavaScript, SecretStorage implementation and editor.

| Hydration receipt and cache | Hierarchy loaded | 1.0.9 | Indexed | Fewer launches |
| --- | --- | ---: | ---: | ---: |
| Present | Yes | 36.218 s | 10.007 s | 5.922 s (2 launches) |
| Present | No | — | — | 7.463 s (3 launches) |
| Absent | No | 15.498 s | 10.959 s | 8.197 s (3 launches) |

Each time is the median of three runs. The first row loaded the same
hierarchy for all variants. Both 1.0.9 and Indexed still used five launches.
The second row used the same sidebar candidate with an explicit status call.
The last row used a separate earlier candidate and an independent set of
controller directories without the hydration receipts. Its fallback proof
avoids the many separate reads seen on this small 1.0.9 Git case. Keep the
rows separate when comparing versions.

On Dakota, launching an empty Python command via RCC took 440 ms and
listing local Dimensions took 1.038 s (three-run medians). With the bundled
flag the medians were 417 ms and 1.046 s. One CPU profile attributed 180 ms
of 350 ms of sampled CPU time to verifying the artifact manifest closure.
The candidate retains RCC verification and the existing invocation flags.

## Unprofiled controller comparison

The isolated Git child took 43% of the time needed for the same edit via
the whole catalog. A 100× improvement over 1.0.9 would require 0.304 s.
The speedup column compares the child writer to 1.0.9.

| Edit | 1.0.9, s | Indexed, s | Child writer median (range), s | Speedup |
| --- | ---: | ---: | ---: | ---: |
| Git child, one file | 30.427 | 3.133 | 2.046 (1.945–2.679) | 14.87× |
| Whole catalog, same Git edit | 34.692 | 4.937 | 4.803 (4.743–4.961) | 7.22× |
| Child, 80 files | 8.936 | 3.576 | 2.672 (2.555–2.716) | 3.34× |
| Larger Git child, first edit | 11.159 | 5.250 | 4.311 (4.286–4.370) | 2.59× |
| Larger Git child, repeat edit | 12.031 | 3.590 | 2.899 (2.806–2.919) | 4.15× |

The [30 baseline and indexed saves](2026-12-23-devsy-minio-unprofiled.tsv)
and [15 child writer saves](2026-12-23-devsy-minio-writer.tsv) ran serially
using 27 fresh Devsy CI loopback MinIO fixtures. Each median covers three
trials with managed Python 3.13.11. The first two variants shared the reader
environment. The third used the rebuilt environment with writer support.
The writer still used full restore verification on all wide and first
large edits. The whole catalog retained separate native backup commands.
The timer covered the packaged controller functions for preview and approved
apply. It excluded startup, extension orchestration, user input and independent
restore. Every run passed the restore checks described below.

Each small Git trial added the same 4 KiB file. The 80-file edit used a
different child after the direct Save. The larger fixture below also had
100 synthetic exclusion rules in this comparison. The test checked that
two excluded paths remained local and absent from the restored snapshot.

## Reader profile

On a Git child, median preview plus approved apply fell from 30.353 s in
1.0.9 to 2.934 s with the candidate controller and reader. That is a 10.35×
speedup. A 100× result on this workload would require 0.304 s. Repository
opening across the two phases took 1.566 s and backup took 0.834 s.

| Workload | 1.0.9 | Candidate | Speedup | Restic processes |
| --- | ---: | ---: | ---: | ---: |
| Git child, one added file | 30.353 s | 2.934 s | 10.35× | 41 → 5 |
| Catalog, one child changed | 14.432 s | 5.105 s | 2.83× | 19 → 7 |
| Child, 80 added files | 8.957 s | 3.606 s | 2.48× | 13 → 6 |

Each column uses the median of three fresh trials. The
[trial records](2026-12-23-devsy-minio-save.tsv) also include three runs of an
earlier candidate before reader interruption and shutdown handling changed.
The table uses only the rows marked `1.0.9` and `final` in this first profile,
before the ignore matcher changed. Process counts include
version checks. Profile times are cumulative and may overlap. The Git child
verification step alone fell from 23.670 s to 0.042 s. The 80-file case
retained its full restore when the incremental read budget ran out.

### Method

Devsy CI used its Docker provider on Linux, Python 3.12.16, Git 2.39.5,
Restic 0.19.1, age 1.3.1 and MinIO RELEASE.2025-09-07T16-13-09Z on
loopback. Each trial started a new server and synthetic bucket for both
the encrypted catalog and Restic repository. The setup followed
`multi_child_runtime` in `tests/test_composition_incremental_save.py`.
It hydrated three of four children. In order, the timed edits were one
4 KiB file in the child containing a symlink through `save_catalog_workspace`,
one 4 KiB file in the Git child through `save_child`, then 80 distinct
4 KiB files in the third child through `save_child`.

The timer covered the controller's preview and revalidated apply with
cProfile enabled. It excluded fixture creation, editor and RCC startup,
human confirmation and independent restores. After each save the test
checked the new marker, parent pin and absent fourth child, restored to
an empty destination and compared paths, modes, file digests and link
targets, excluding local Room markers. Git restores passed `git fsck --full`.
This measures controller operations using the packaged Python sources.
It does not measure Harvester, a remote provider or the installed VS Code UI.

The [earlier local profile](2026-12-22-released-save-profile.tsv) used a
different storage fixture. Those timings and its experimental read limits
are excluded from these comparisons.

### Larger Git child

The [larger profile](2026-12-23-devsy-minio-scale.tsv) ran through RCC in
Devsy with managed Python 3.13.11. It added 1,024 tracked files in 32
directories and a 64 MiB untracked file. Each trial changed the contents of
one 4 KiB tracked file without changing its size, then changed it again
against the new pin. Across three trials per version, the first save after
hydration took 13.077 s in 1.0.9 and 7.785 s with the reader (1.68×).
Repeat saves took 13.406 s and 5.899 s (2.27×). All first saves used the
full restore proof. All repeat saves used incremental verification. These
timings include profiling and use the fixture's standard capture policy.

## Independent timing checks

### Managed Python startup

The [launch profile](2026-12-23-save-launch-profile.tsv) compares two
individual saves with cProfile on Dakota. Each used two verified RCC
processes, the same Git fixture and an independent cold restore. These
diagnostics ran outside Devsy. Python compilation across the two phases
fell from 1.249 s to 0.161 s. Constructing a second provider backend took
about 5 ms per phase. The test kept both backend constructions.

The checked-import profile spent 1.467 s opening the repository. A further
1.233 s was outside the Python profile, including two RCC launches. The
native backup call took 20 ms and the changed-byte check took 4 ms. The
function figures include callees and cannot all be added together. Even
one of the observed authenticated opens exceeded the 100× target.

The Linux build precompiled modules from its pinned interpreter, packages
and controller. Both local builds produced the same archive. The verifier
matched the acquired archive digest and its 62 controller source hashes.
The real RCC environment disabled Python bytecode writes without a caller
override. The in-memory loader leaves custom resolvers ahead of the
standard source resolver. It accepts only checked-hash entries for the
resolved source path and content in this environment.

### Restic and inventory

On a synthetic local repository, a Restic version check took 7.6–10.3 ms,
a fresh authenticated config read took 669.7–676.5 ms, and an unchanged
backup took 673.2–702.5 ms. A locked reader took 663.9 ms for its first
config request and at most 0.1 ms for each of four additional requests.
These are local timings, not a universal lower bound. They show why
eliminating process launches alone cannot deliver a 300 ms save here.

On a separate synthetic Git tree with 8,192 files, reusing collision keys
saved only 4.7 ms across three scans and source record collections (four
trials). That change was discarded. The indexed ignore matcher agreed with
1.0.9 on 24,000 generated path decisions across 80 rule sets, including
both Git capture modes.

## Verification

The final managed artifact passed the crypto and startup smoke checks
in a clean RCC home. The Python unit selection passed 3,676 tests and 66
subtests, with 15 skips and 138 deselections. After adding two platform
guard cases, the 36 focused startup and artifact tests passed. The
extension suite passed 584 tests with four skips. Two of those skips
passed separately with the real Python bridge. The two tests requiring
the preconfigured managed runtime root were skipped. Ruff, Go formatting,
packaged source and template comparisons, the repository material scanner
and Git whitespace checks passed.

No installed editor, native Windows, real JAT or live R2 result is claimed.
The verification used the repository's material scanner. Gitleaks was
unavailable. No production catalog, release pin or extension was changed.

The writer passed 14 Devsy CI integration cases with real age and Restic
and the suite's SQLite S3 fixture. The interruption test killed the writer
after it wrote and verified a snapshot. The operation stayed uncommitted,
and the child marker still referred to the baseline. On the same operation,
damage to a restored file of the same size prevented publication. A second
restore matched the approved source and recovered the snapshot without a
second backup. Withholding a data pack or replacing it with same-size
corruption after reading the tree also failed closed in two local tests.

Six additional tests ran in Devsy with the reader build, real age and
Restic, and the test suite's SQLite-backed S3 fixture. They passed for
unchanged children, one changed child, wrong bytes of the same length,
missing packs and corrupt captures, stale pins and link changes, and
interruption after a child claim. The isolated test directory omitted the
pytest marker registration, so pytest reported 16 unknown-marker warnings.

RCC v18.20.0 resolved the packaged Linux freeze in a private home and
rebuilt the reader with the same binary digest. The managed smoke test
covered encryption, exact recovery, snapshot and tree reads, file checksums
and rejection of an incorrect repository ID and a non-exact snapshot alias.

## Identity

Source base `cef92af546205c22466b071cb69d6c0e11b07bde` with local changes.
The optimization requires a managed environment built with the new reader.
The existing published environment uses the original command path.

| Input | SHA-256 |
| --- | --- |
| Released 1.0.9 VSIX | `12e03dc7c4e131768d3ebf0bafc9e483f106479038e1134b147a46d94a6b35a5` |
| Initial VSIX | `540c6d19f47905198852eebb8adad3e3a44429d9f91050648ef4817d864ef6e4` |
| Reader VSIX | `0e01bed8ad08803a807eaa1cb4dad03e5074bf07e67a47408cd9afd46bbe5907` |
| Both builds, restic_store.py | `9f5e342ffc10d2736e02521478f0e53ee7a67b45c2a5399c154e471a5eca55af` |
| Reader build, composition_updates.py | `cc2da02b0be777ff7fc5630bb90f88770549a6812b9f7b8a831c7fcc659046bb` |
| Indexed VSIX | `431275a2fc87e4c13d97dd54eb90c2328c8966b18a07a1789821b239fb323a05` |
| Fewer launches VSIX | `60ff9912e8fee81f247748209c0d9ad4a9b8bf30c8a318640c2e36119062fe90` |
| Sidebar VSIX | `9e58338272de560e288b642b70efe30b079846c41948bf4b78a851e551494bb5` |
| Child writer VSIX | `ee108431598ee77380379799b5861c528fe61c94d001816b801dd03a20ed6801` |
| Child writer local RCC environment | `9c6152318f7126deccfdc81cfa760f3a950d0241182c27dc1c4d9c69ee035a96` |
| Child writer local RCC archive | `8dc35fbdd1e79cebc144a5e9552105a63e863ea25223b7fd384f5aae0e934874` |
| Child writer, Restic 0.19.1, Go 1.25.10 | `7baabff9567b7529a3c1667574303cf81dd2f6b1bc7e9390dd2d9cb22a729260` |
| Checked imports VSIX | `d9ac0061793522690209a3c3dd130cb7c275871bf2aa40a16aa3529f89a37a03` |
| Checked imports local RCC environment | `b189e891a2911aac61de74525a52d5fab08fa5faffac6100116953b70935411e` |
| Checked imports local RCC archive | `1ddde12a9a18074ea772af904c98676ba2eea97ffcb20248d705a155dafb856b` |
| Checked Python bytecode archive | `a2078c058fe86d6bdae23777e7cea7f75e6ccabdae0452174cf00a509e842e21` |
| Indexed build, workspace_policy.py | `8af1673ce5b9509bf5a3dc1e8f82a7daf3d528ef4d4ed425a8d39092ab11269e` |
| Indexed build, composition_updates.py | `12332341d1feb42aaa731fb9337b1bf03b88bd5b55aba8bd82500cadd1e9113e` |
| Local RCC environment | `5cf2b55e1a66c17271b1ed7d37285275c22252245176371d276379b61b55c6d2` |
| Reader built with Go 1.25.10 | `7f8c2f54ab3cfcedec0bf5259053bd4e2f6f36ab654f1e13459089467dd50cac` |
