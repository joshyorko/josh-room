# Catalog save measurements

[Paired runs](2026-12-22-catalog-save.tsv) compare the recovery candidate with the next local build on d40ccb3d63ada22fd371ddfc1438f444d80917ad. Trials overlapped on a shared Linux host. Timings exclude fixture setup, user confirmation and the independent cold restore.

Each trial used the multi_child_runtime fixture, Restic 0.19.1, age 1.3.1 and SQLite S3. Three of four children were present. The test added 80 directories to child c with a file per directory. It timed save_catalog_workspace preview and approved apply separately, required a verified saved marker and restored all 80 files from the new parent pin into an empty destination. This measures local controller performance only.

The candidate reused a single authenticated revision during review and checked for drift at the end. It reused the fresh tree-bound child inventory inside capture. The reduction in reads was consistent. Timing ranges overlapped. Neither the 565 ms target nor a live MinIO speedup has been demonstrated.

| SHA-256 | Artifact |
| --- | --- |
| 06566cec87ad7eea9097177f7a2526772a94e1cfe92ca9d461706246b8606c18 | Baseline composition_updates.py |
| 6217c10dfdb206d2837af7442a43e6241195dba0d935b05461d60b39bbb29d9a | Baseline composition_lifecycle.py |
| a4de04d5fa3a8e1c3bc23fadf8cbef39f564914bd42ce7707f335dab2545c7a2 | Candidate composition_updates.py |
| b96e4917d40aa6723a2db6a79a364d3fef3faf3a2c4e5b51a6563d5900b86ef0 | Candidate composition_lifecycle.py |
| d3e22ada93478757b3e59f0651d820d74a9cea4cc64ed662e83bfb95c82d4b41 | Candidate VSIX |
