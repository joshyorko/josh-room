# Catalog children with linked Git worktrees

## Sub-features
Save a full-repository child with a clean linked checkout, a local ignore
rule and a missing checkout. Refuse a new untracked file before publication.

## How to get to it (user POV)
Choose Save Catalog Room, select the source and enter a name. Choose storage.
If whole-folder preservation reports unsupported Git history, choose
**Split folders into Rooms…** and check the main repository.

## Driving it with RCC Browser
Use the provider launch in the parent skill. Run separate `explore_batches`
missions with `PILOT_WORKTREE_CASE=clean` and `PILOT_WORKTREE_CASE=dirty`.
Use fresh output and inbox directories. Run doctor before the first batch.

1. Dispatch `joshRoom.saveCatalog`, choose `/pilot/workspace`, assert
   **Name the Catalog**, and dismiss. Run `joshRoom.checkWorkspace` to
   acquire the managed runtime. Wait for the workspace report.
2. Send fixture `enroll`. Start Save Catalog Room again. Enter
   **Worktree Pilot** and choose **Synthetic Catalog Pilot**.
3. In **Catalog needs attention**, click **Split folders into Rooms…**.
   Toggle only **a**. Submit with a text action whose value is empty.
4. For dirty, assert **A linked Git worktree has uncommitted work**.
   Before teardown verify the synthetic topic checkout still has its
   unfinished file. Only the enrollment keyset should exist in the bucket.
5. For clean, assert **1 child Room**, choose **Save catalog**, assert
   **Recovery point saved.**, then run `copy_recovery_receipt`.
   Follow [cold hydration](cold-hydration.md). Require
   `worktree_branches_verified` on the hydration receipt.

## Gotchas
Check Workspace still diagnoses ordinary workspace links. It does not
establish Catalog admission. The child must appear in the review.
Keep the typed ledger and postconditions. A staging-space refusal is a
failed run. Use a disk-backed task directory if tmpfs has limited headroom.
