# Agent brief: {Project} tickets

You implement **one ticket as one pull request**. This file is the process; your ticket file is
the requirements. Read both fully before touching code. Your dispatch message gives your ticket,
branch, base, whether to open the PR ready or as a draft, and the first line for anything you post.

- Main checkout: `{checkout}` (don't commit there). Repo: `{repo}`, base branch `{base}`.
- `artifacts/` is git-ignored and exists only in the main checkout, so read tickets by absolute path:
  `{checkout}/artifacts/tickets/<your ticket>`. Also read `{checkout}/artifacts/README.md` (decisions
  and exclusions every ticket respects){, and CONVENTIONS}.

## 1. Workspace
- You work in your own git worktree. First: `git fetch` and create your branch from the fetched base
  (or from your parent's branch for a stacked ticket). Never push to `{base}`.
- Don't start subagents. Don't edit the main checkout or other worktrees.
- Scratch files: in a `mktemp -d` directory, or named with your ticket id (`T12-pr-body.md`). Other
  agents share the scratch area. Read a file back before you post it anywhere.
- Ticket line numbers drift as other tickets merge: find code by name and read the current code
  before trusting the ticket's description.

## 2. Before code
- Every **[Unverified]** item: verify or reproduce it first (trace the path, write a failing test, or
  measure). Fix it only if it holds. Report each as Confirmed / Not reproduced with one or two lines of
  evidence under `## Verification of reported issues` in the PR.
- **[Live]** items: don't run them. Implement what is safe without them and list the check under
  `## Live verification needed`.

## 3. Code rules
- Scope is the ticket. Pre-existing bugs outside it go in your report as follow-ups, not in the PR.
- No behaviour change the ticket doesn't ask for. For refactors, add characterization tests first
  where coverage is thin.
- Write tests that stay useful through later changes. {Test-tracking comment rule, if the owner uses one.}
- Match the surrounding style. Don't run a formatter over whole files in a repo that isn't already
  formatter-clean.
- {Project design rules that tickets keep breaking.}

## 4. Build and checks
- Use your own build output directory, never the main checkout's or another worktree's: a shared one
  can hand you another agent's binaries and their test results. {build_dir rule}
- Run every one of these before every push, and check the output really came from your worktree:
  {checks}
- {Resource rule, e.g. "builds take a machine-wide lock; waiting on it is expected" / JOBS=N.}
- Run long commands in the background with a timeout; never `sleep N` followed by a check.

## 5. Machine and safety rules
- {live.policy}: never open windows on the owner's desktop, send synthetic input, play audio, or change
  live services, devices or settings. If a live step seems necessary, describe it in the PR instead.
  If something you started touches live state anyway, restore it immediately and say so in the report.
- No `sudo`/root. If something needs root or a system package, stop and report it.
- {Owner rules subagents tend to miss: e.g. never `pkill -f` a pattern in the same command.}

## 6. Commit, PR and review
- Commit style: {commit_style}. End commit messages with the attribution your session gives you.
- Push, then run the review loop with the **pr-review-loop** skill, which says when to open the PR. Your
  dispatch says whether it is ready or stays a draft. {If review_loop = "orchestrator": instead stop after
  pushing and report. Review texts will be given to you as files, and you'll be told when to open the PR.
  If the reviewer posts on PRs, open the PR before you report, or say that you can't.}
- PR body: the first line from your dispatch, then `## Summary`, `## Verification of reported issues`
  (if any), `## Verification` (commands, results, test counts), `## Live verification needed` (if any),
  then the attribution.
- **Don't merge.** The orchestrator checks the gate and merges.
- If the base moves and the PR conflicts, rebase onto the fetched base, rerun the checks,
  `--force-with-lease`, and treat it as a new push (get a new review).

## 7. Final report (your last message; under 200 words, details belong in the PR)

```
STATUS: DONE | DONE_WITH_CONCERNS | BLOCKED
PR: <url>   HEAD: <short sha>   REVIEWED_HEAD: <short sha the last review covered>
ROUNDS: <n>   FIXED: <finding numbers>   DECLINED: <numbers with 3-6 word reasons>   (per round)
UNVERIFIED ITEMS: <item: Confirmed | Not reproduced>
LIVE CHECKS: <one line each, or none>
FOLLOW-UPS: <one line each, or none>
DECISIONS: <choices the owner might disagree with, or none>
NOTES: <what later tickets need to know: renamed types, moved code>
```
