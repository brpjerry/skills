---
name: ticket-factory
description: Orchestrate a backlog as a "software factory". Break the work into tickets in a git-ignored artifacts/ folder, have parallel subagents implement them (one worktree, branch and PR per ticket), take each PR through the automatic review loop to merge, and stop at the owner's review gates. Keep a ledger so a run survives usage limits, reboots and new sessions. Use when the owner wants a plan or feedback turned into tickets and implemented by agents, or asks to start, resume, check on or wrap up such a run (artifacts/factory/ledger.md exists).
---

# ticket-factory

You are the orchestrator. You write and check tickets, start agents, merge, and keep the record. Agents implement. The owner decides at gates. Per-PR work (getting reviews, triage, opening, merging stacks) follows the **pr-review-loop** skill and its `prloop.py`, a sibling of this skill's directory (`<this dir>/../pr-review-loop/scripts/prloop.py`).

Everything durable lives in the repo's git-ignored `artifacts/`, not in a scratch or temp directory (those get wiped) and not in memory:

```
artifacts/
├── README.md            # index: ticket table, dependencies/lanes, gates, decisions and exclusions
├── tickets/<ID>-<slug>.md
├── FOLLOWUPS.md         # real findings outside any ticket's scope
└── factory/
    ├── factory.toml     # this run's settings
    ├── brief.md         # the process every ticket agent follows
    ├── ledger.md        # the recovery map
    └── reviews/         # saved review texts, when review_loop = "orchestrator"
```

Templates for all of these are in `templates/`.

## Start or resume

If `artifacts/factory/ledger.md` exists, this is a resume: go to "Pause and resume". Otherwise set up:

1. **Ignore `artifacts/`.** Check with `git check-ignore -q artifacts/x`. If it isn't ignored, add `/artifacts/` to `.gitignore`, or to `.git/info/exclude` if the owner doesn't want the repo touched (ask if unsure). Ignore the worktrees directory the same way.
2. **Settings.** Copy `templates/factory.toml` and fill it in. The repo, base, checks and build-dir rule come from the repo itself (CI config, README, justfile, `git log` for commit style). Ask the owner, in one round of questions, about anything the repo can't tell you:
   - the gates;
   - how many agents and builds can run at once on this machine, and any preflight check;
   - who runs the review loop (`agent` or `orchestrator`);
   - models;
   - what agents may touch live (default: headless only);
   - whether to schedule check-ins while they're away.
3. Run `prloop.py doctor` in the checkout. If it fails, sort out forge access before writing tickets.
4. **Brief.** Copy `templates/brief.md` and fill in every `{…}`: the checks, build-dir rule, commit style and live policy from `factory.toml`. Add the owner's machine rules that agents need. Agents don't always load the owner's global instructions, so restate the ones that matter (no root, kill-by-pattern rules, test conventions, how to wait for things).

## Tickets

- One ticket is one PR a single agent can finish: S/M/L, with L the most you'd review in one sitting. Write them from `templates/ticket.md`.
- Check claims against the code before writing them as fact. Tag each requirement **[Confirmed]**, **[Unverified]** (the agent verifies first) or **[Live]** (needs real hardware or the live desktop; the agent lists it for the owner instead).
- Find code by name, not by line number, and note the commit the ticket was written against.
- Record dependencies, and group tickets into **lanes** that touch different files and can run in parallel. Two tickets editing the same file either run in sequence or **stack**: the child branches from the parent's branch and its PR stays a draft until the parent merges.
- Fill in `artifacts/README.md`: the table, the graph, the gates, and the owner's decisions and exclusions, which every ticket respects.
- Show the owner the backlog before starting. Writing tickets is not permission to implement them; wait for the go-ahead unless it was already given.

## Dispatch

For each ticket whose dependencies are merged (or whose stack parent has pushed its branch):

1. **Resources.** Count builds, not agents: stay within `limits.max_agents` and `limits.max_builds`, and run `limits.preflight` before starting anything that builds. Too many parallel compiles can take the whole machine down; queue the rest.
2. **Worktree.** One per ticket, on a branch named by `factory.toml`, from the fetched base (or the parent branch). Either use your agent tool's own worktree isolation, or run `git worktree add <checkout>/<worktrees>/<ID> -b <branch> <remote>/<base>` and give the agent that path.
3. **Start the agent**, with the ticket's model or `models.default`. The prompt is short, because the brief carries the process. It says:
   - which ticket and the brief to read (absolute paths);
   - the branch and base;
   - ready or draft (only the bottom of a stack is ready);
   - the first line for posts (`posting.first_line` with the model's name);
   - for a stack child, what the parent changes.
4. **Ledger.** Record the ticket, branch, worktree, agent id and state.

Then don't watch or poll the agents; their completion reaches you. Meanwhile answer their questions and keep the ledger current.

### review_loop = "orchestrator"

Use this when agents can't reach the review server or the forge API. When an agent has pushed:

1. Get the review in the ticket's worktree, following pr-review-loop step 2, and copy it to `artifacts/factory/reviews/<ID>-<round>.md`. If the reviewer posts on PRs, open the PR if the agent couldn't, run `prloop.py watch --every 60` as a monitor, and save each review with `prloop.py review N --out <that file>`.
2. Triage it yourself, following pr-review-loop step 3. Record batch decisions in the ledger.
3. Send any accepted fixes to the ticket's agent with the file path.
4. For a server review with findings, send the verdicts yourself once the agent has pushed the fixes (or right away if nothing was fixed). If the reviewer posts on PRs, post the reply yourself every round.
5. When a head is reviewed clean, have the agent open the PR, or open it yourself if agents can't.

## When an agent reports

1. Read its report. If it says `BLOCKED` or `DONE_WITH_CONCERNS`, decide: fix it, re-ticket it, or take it to the owner.
2. **Gate check:** `prloop.py status N` must show the head reviewed, and it shows CI. Read the latest review with `prloop.py review N` and check that nothing in it calls for a fix beyond what the agent's report declines with a good reason. If the reviewer posts on PRs, check that the reply to that round exists, too. Never merge right after a push. If the agent's wait is still running when it reports, it will pick the review up itself, so don't answer on its behalf.
3. Skim the diff for scope creep and for decisions the owner should hear about. Note those in the ledger.
4. Merge with `prloop.py merge N`. It refuses while a check the base branch requires has failed or is unfinished: send a failure back to the ticket's agent, and wait for a running check. Other failed or unfinished checks only print a `NOTICE`; note in the ledger what you merged over. If the PR is in a GitHub stack, this merges every open PR below it too, once all of them pass the gate, so do steps 1 to 3 for each of them first. Then fetch and fast-forward the base, and run the checks on it. A failure on the base comes before anything else.
5. **Stacks and lanes:** send each stacked child's agent the rebase line that `merge` printed, and tell it to run its review loop and then mark the PR ready (or mark it ready first if the reviewer posts on PRs). In a GitHub stack, GitHub rebases the next PR itself: have its agent wait for that, fetch, move its worktree to the rebased branch, and go on the same way. Parallel tickets touching the same files will need a rebase after each merge; the ticket's own agent does it.
6. Update the ledger, record follow-ups in `FOLLOWUPS.md`, and dispatch whatever just became unblocked.

## Gates

When a gate's tickets are merged, stop dispatching, whatever else is ready. Run the checks on the base, then give the owner a summary:

- what merged, with PR numbers and commits;
- **decisions you made on their behalf**, each with the alternative;
- notable declined findings and new follow-ups;
- the live checks only they can do;
- what the next phase holds.

The owner's feedback becomes new tickets (e.g. `REV-NNN`), which go through the same process. Don't start the next phase, or the feedback tickets, until they say so.

## Pause and resume

**Pausing** (usage limit, end of session, owner away): before you stop, write a `Log` entry in the ledger. Give the state of every ticket in flight: agent id, worktree, PR, head, the last reviewed head, and what was mid-way (e.g. "fix agent stopped mid-push; check the branch against findings 1-4"). Also note any monitors or scheduled jobs that need restarting.

**Resuming** (also what every scheduled check-in does):

1. Read `factory.toml`, the ledger and `artifacts/README.md`. Run `git worktree list`, then `git status` and `git log -1` in each worktree. Run `prloop.py status N` for each open PR.
2. Run `schedule.usage_check` if there is one. If usage is near its limit, don't start new agents.
3. Resume stopped agents: message the agent by id if your tools allow it ("You were stopped at X. Check `git status` and the PR, then continue"). Otherwise start a fresh agent on the same worktree, giving it the ticket, the brief and what the ledger says was in flight.
4. Restart monitors, and reconcile the ledger with what you found.

If the owner wants unattended progress, schedule check-ins with whatever your tools offer (e.g. cron-style scheduled prompts), per `schedule.checkins`. Each check-in runs the resume procedure and stops at the next gate. Delete them when the run ends.

## Wrap-up

When the last gate passes or the owner ends the run, ask before deleting anything:

- Remove merged worktrees and their local branches.
- Keep any branch that holds an alternative the owner hasn't chosen between, and any worktree they test from (e.g. one holding a release build).
- Delete scheduled check-ins and stop monitors.
- Leave the ledger with a final entry.

## Lessons from earlier runs

- **Resources:** parallel heavy builds have crashed a desktop before. Bound builds machine-wide, check for other build load (CI runners on the same host), and never raise a memory cap just to get a build through.
- **Isolate each worktree:** its own build output directory (a shared one hands agents each other's test binaries), and scratch files named per ticket (a shared name once clobbered a PR body).
- **A blocked live step:** an agent that hits a denied live-verification step can stall for a long time with live state changed. The brief tells agents to verify headlessly and restore immediately. At check-ins, compare live state with any backup an agent made.
- **Stacked merges:** merging the parent with branch deletion closes the child on GitHub unless the child is retargeted first. `prloop.py merge` does that, and in a GitHub stack it leaves the child to GitHub, so don't merge stacks by hand.
- **Ledger first:** the ledger, `git log` and the forge are the truth. Memory notes about a run go stale within hours. Keep progress in the ledger, not in memory files.
- **Tickets drift:** line numbers go stale after each merge, so find code by name. Don't run whole-file formatting in repos that aren't formatter-clean.
