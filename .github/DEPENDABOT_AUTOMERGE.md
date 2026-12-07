# Dependabot automatic merge policy

The [Dependabot auto-merge workflow](workflows/dependabot-automerge.yml) reconciles
eligible dependency PRs after CI or CodeQL completes. A scheduled run every six hours
recovers missed or concurrent events. It reads repository metadata and merges at most
one fully validated head per run; the next PR must rebase onto the new `main` and pass
its checks again.

## Eligibility

- The PR must be open, non-draft, and authored by the actual GitHub Dependabot account
  (including its immutable user ID), from a Dependabot uv/npm branch in this repository
  targeting `main`. Its single commit must have a verified GitHub signature, be authored
  by Dependabot, and directly descend from the current `main`.
- Only changes to `uv.lock`, the Web/API-client npm locks, and their corresponding npm
  dependency version ranges are eligible. Python manifest/build-system changes, Docker
  and Compose images, workflows/actions, and application code require manual review.
- Every changed direct or transitive dependency reported by GitHub Dependency Review
  must have an unambiguous old/new version pair. Stable patch upgrades are eligible;
  stable minor upgrades require the explicit ecosystem-specific
  [allowlist](../infra/ci/dependabot_policy.py). Major upgrades, 0.x minor upgrades,
  prereleases, downgrades, additions, removals, unknown versions, and incomplete metadata
  require manual review. Both locked versions and changed npm version ranges are checked.
- All 12 expected checks, including the aggregate `CI required` and CodeQL result, must
  be successful for the exact PR head, with successful current CI/CodeQL workflow runs
  and no failed or pending commit status. The protected branch must retain its strict CI
  and CodeQL rules.
- Merge conflicts, pending checks, requested reviewers, requested changes,
  or a `hold`, `do-not-merge`, `no-automerge`, `manual-review`, or `needs-review` label
  prevent automation. No human PR is changed, approved, or merged by this workflow.

After evaluating the policy, the script re-reads the head, base, review state and checks,
then uses GitHub's merge API with the validated commit SHA. The branch rules still apply;
there is no administrative bypass, automatic approval, forced rebase, or queued native
auto-merge that could later merge a different head.

## Run and inspect

In **Actions → Dependabot auto-merge → Run workflow**, select `main`. Leave **dry_run**
enabled to report eligible PRs without writing anything. Set it to false to reconcile
eligible PRs immediately under the same rules. The run log records each eligible or held
candidate and the reason; the summary records the counts.

The default-branch workflow uses only the short-lived GitHub-provided token with limited
job permissions, and never checks out or executes a PR's code, downloads its artifacts,
or installs its dependencies. It needs neither a PAT nor the repository's native
**Allow auto-merge** setting. Regular push-triggered workflows may not run for merges
performed with this token; the complete PR CI and CodeQL gates are already required on
the current base, and image publishing remains separately controlled by version tags.

To temporarily pause one PR, apply a hold label. To pause the entire mechanism, disable
the workflow in Actions. An API error, unexpected response, failed check, or unsupported
upgrade leaves the PR for manual review rather than weakening the policy.
