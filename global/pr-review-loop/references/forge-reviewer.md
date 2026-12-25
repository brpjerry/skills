# A reviewer that posts on the PR

For machines and repos where `prloop.py doctor` says `reviewer: posts on the PR`. Follow `SKILL.md`, with these differences. The loop is **open the PR → wait for the review of its head → triage → fix or decline → reply → repeat → merge.**

## Settings

They live in `~/.config/pr-review-loop/config.toml`; `scripts/config.example.toml` documents every key. Without that file, any review on the head commit counts, and `status`, `wait` and `merge` warn about it. Set `reviewer.match` when the reviewer posts as your own account, since then only its text tells it apart. Set `reviewer.sha_pattern` when it names the reviewed commit in its body. Set `reviewer.wants_feedback` when it asks for a reply every round; then `merge` refuses until the latest review has one.

## Ready or draft

Marking a PR ready is what starts the reviewer. Open it ready only when it is done and you're about to run the loop. Everything else is a draft, including every PR in a stack except the bottom one. A stack that is all ready gets re-reviewed after every rebase. In step 6, mark a stacked PR ready before starting its loop (or before waiting on upper PRs in a GitHub stack), not after.

## Wait for the review, instead of step 2

Start `prloop.py wait N` in the background, with a tool timeout a bit above `reviewer.timeout_minutes`, and do other work meanwhile. It polls until a review covers the head, then prints it. Exit 3 on timeout, 4 if the PR closed, 2 at once if the PR doesn't exist or the forge refuses the login; other API errors are retried. Don't hand-roll `sleep` loops and don't use `gh event listen`. Several PRs may be queued at the reviewer, so a long wait is normal. On timeout, run `status` once; if there is still no review of the head, stop and report `BLOCKED: no review of <sha>` rather than merging.

`prloop.py watch [--every 60]` prints new reviews and comments on all open PRs, which suits a monitor.

## Reply, once per round

Post one PR comment per review round, even when there is nothing to fix. If `reviewer.wants_feedback` is set, this is also the feedback the reviewer asked for, and it must exist before merging. Format:

```
<posting.first_line>

**Review feedback**

1. **Useful, fixed** in <short sha>. <one line on what changed>
2. **Declined.** <one-line reason>
3. **Real, out of scope:** <where it's tracked>

**Missed:** <what the review didn't catch, or "nothing I noticed">
```

For each follow-up round, post a new comment in the same shape, still headed `**Review feedback**` (or your `reviewer.feedback_marker`) near the top so `prloop.py` counts it as the reply. Put the findings under a `**Follow-up review**` section, numbered as the review numbers them. Post with `gh pr comment N -R OWNER/NAME --body-file F` or `fj pr comment OWNER/NAME#N --body-file F`. Write the body to a file whose name includes the PR number, and read it back before posting.

## No access to the forge

If a subagent can't reach the forge API, the orchestrator saves each review with `prloop.py review N --out <file>` and passes the path. The subagent posts nothing itself.
