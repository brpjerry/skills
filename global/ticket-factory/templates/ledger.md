# Factory ledger

The recovery map. Trust this file plus `git log`, `git worktree list` and `prloop.py status`
over memory. Update it at every dispatch, merge, gate and pause.

## Now
- Base `{base}` at `{sha}`, checks green: {yes/no}.
- Next gate: {name}, after {ids}. Waiting on: {owner | reviews | agents}.

## Tickets in flight

| Ticket | Branch | Worktree | Agent | PR | Head | Reviewed head | State / next step |
|---|---|---|---|---|---|---|---|

## Decisions to flag to the owner at the gate
- {decision made on the owner's behalf, and the alternative}

## Follow-ups (real, out of scope)
- {finding} (from #{pr})

## Log
- {date time}: {what happened: dispatched, merged #N as sha, paused at usage limit (state of each agent), resumed}
