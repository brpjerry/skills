# {ID}: {Title}

**Phase:** {phase} · **Size:** S|M|L · **Depends on:** {ids or none} · **Model:** {optional} · **Source:** {owner feedback | audit | plan}

## Context
Why this exists, in the owner's words where there are some. What the code does today, located by
type/function name (line numbers drift as other tickets merge), as of commit {sha}.

## Scope
- Each requirement is one bullet, tagged:
  - **[Confirmed]** checked against the code by the orchestrator;
  - **[Unverified]** reported but not re-checked: the agent verifies or reproduces it first, fixes it
    only if it holds, and reports Confirmed / Not reproduced with evidence in the PR;
  - **[Live]** only checkable on real hardware or the live desktop: implement what is safe, and list
    the check under "Live verification needed".

## Out of scope
- What not to touch, and neighbouring tickets that own it.

## Acceptance criteria
- [ ] Observable outcome, with how to verify it (test name, command, snapshot).
- [ ] Every new test is preceded by the project's test-tracking comment, if it has one.
