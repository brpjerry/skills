# {Project}: ticket backlog

Goal in two sentences. Every agent reads `factory/brief.md` first, then its ticket.

## Tickets

| ID | Title | Phase | Size | Depends on | Status |
|---|---|---|---|---|---|
| T01 | ... | 0 | M | — | todo |

## Dependencies and lanes

Lanes are tickets that can run in parallel because they touch different files. Tickets in one
lane that touch the same file run in sequence or stack.

```
T01 ─┬─ T02 ── T04
     └─ T03
```

## Gates

| Gate | After | What the owner reviews |
|---|---|---|
| A | T01-T03 | foundations |

## Decided / excluded / deferred
- Decisions the owner made that every ticket must respect, and what is out of scope.
