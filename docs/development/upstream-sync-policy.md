# Upstream synchronization policy

Before a feature change, inspect upstream/main, merged and open related pull requests, and accepted issues. Reuse the upstream implementation where its behavior meets the personal fork's requirements. Record personal differences and their rationale in the feature matrix.

Use a separate integration branch and worktree for each synchronization. Fetch both repositories, record exact SHAs and merge-base, inspect the merge-tree result, then merge without rewriting either history. Review automatically merged files for semantic conflicts as well as resolving textual conflicts. Never replace entire core files with one side. Preserve original contributor authorship.

Run the relevant regression suites and document unresolved differences before opening a draft PR. Use GitHub Actions for full image builds. A version release requires a fresh upstream delta review. Merging, publishing, and deploying each require separate approval.

The audit script only reads Git objects and GitHub metadata. The candidate workflow is manual until its schedule is explicitly enabled on the default branch. It never executes upstream code or pushes changes.
