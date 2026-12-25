# skills

Specialized skill sets for Claude Code, Codex, and Antigravity. Each top-level
directory is a **workspace**: start a session inside it and you get that
workspace's skills, plus the shared skills at the repo root. These skills are
meant to be used from their workspace, not from other codebases.

```sh
cd <workspace>
claude    # or: codex, agy
```

All three tools load skills from the directory they start in and from every
parent up to the repo root. A session started at the repo root sees only the
shared skills.

**Global skills** in `global/` are the exception: they're meant for other
codebases. `just link-global` symlinks every global skill into
`~/.claude/skills` and `~/.codex/skills`, and symlinks only the *auto* ones
into `~/.gemini/config/skills` for Antigravity (which loads every linked skill
implicitly and doesn't enforce `disable-model-invocation`), unlinking any skill
that later becomes explicit-only; `git pull` here updates them. Explicit-only
global skills run only when invoked by name (`/<name>` in Claude Code,
`$<name>` in Codex) and aren't linked into Antigravity. The ones marked *auto*
load on their own across all three tools when a task matches their description
(and can also be invoked explicitly with `/<name>` in Claude Code and
Antigravity, or `$<name>` in Codex).

| Global skill | What it does |
|---|---|
| `repo-maintainer` | Timer-driven maintainer for one repo (GitHub, Forgejo or plain git), run from your checkout of it. It merges verified Dependabot PRs (the only PRs it reviews), looks after its own PRs, refreshes forks (mirror, feature branches, integration branch), fixes inefficiencies, and writes a daily report. Runs are saved as sessions you can resume to ask for changes. Set it up with `/repo-maintainer setup` inside the checkout. |
| `pr-review-loop` (*auto*) | Takes a change from a pushed branch to a merged PR on GitHub or Forgejo with an automatic review: getting one of the current head from a `local-autoreviewer` server, which posts nothing on the forge, triaging findings (fix the real ones, decline the rest in one line), opening the PR, and merging, including stacks. Reviewers that post on the PR work too. `scripts/prloop.py` does the forge side (`doctor`, `status`, `review`, `merge`, and `wait` and `watch` for posted reviews). Machine settings go in `~/.config/pr-review-loop/config.toml`; see `scripts/config.example.toml`. |
| `ticket-factory` (*auto*) | Orchestrates a backlog as parallel subagents: tickets in the repo's git-ignored `artifacts/`, one worktree, branch and PR per ticket through `pr-review-loop`, merges, owner review gates, and a ledger that lets a run survive usage limits and new sessions. Templates for the settings, agent brief, tickets, index and ledger are in `templates/`. |
| `cut-release` (*auto*) | Cuts, tags, publishes, and verifies releases on both GitHub (`brpjerry/workflows`: major/minor/patch/prerelease tags, Arch-only `-N` rebuilds, prior-CI gate, `draft-only` releases) and Forgejo (`n5pro-packages/arch-ci`: `vcs`, `upstream-vcs`, `release`, and `overlay` packages via squash-merged PRs and signed registry verification). |
| `android-device-debugging` (*auto*) | Rules and steps for working on an Android app on a real device over adb: look at what is installed first, keep one debug build and overwrite it, tell debug from release by the `DEBUGGABLE` flag, never touch a signed release or its data, and collect logcat, exit reasons and app telemetry. Project-specific ids, flags and paths stay in the project's own `CLAUDE.md` or `AGENTS.md`. |

## Layout

```
.
├── global/<name>/SKILL.md       # global skills, linked into ~/.claude/skills, ~/.codex/skills, and (for auto) ~/.gemini/config/skills
├── skills/                      # shared skills, loaded in every workspace
├── .claude/skills -> ../skills
├── .agents/skills -> ../skills
├── <workspace>/
│   ├── AGENTS.md                # workspace instructions (read by Codex and Antigravity)
│   ├── CLAUDE.md                # @AGENTS.md (read by Claude Code)
│   ├── skills/<name>/SKILL.md
│   ├── .claude/skills -> ../skills
│   └── .agents/skills -> ../skills
├── scripts/check.py             # layout and frontmatter validation
└── justfile
```

Each skill exists once, in a plain `skills/` folder. Claude Code reads
`.claude/skills`, while Codex and Antigravity read `.agents/skills`; both are
symlinks to that folder.

## Working on the repo

```sh
just setup                         # once per clone: run `just check` and `just test` before each commit
just new-workspace <name>
just new-skill <workspace> <name>  # use . as the workspace for a shared skill
just new-global-skill <name>
just link-global                   # after adding a global skill
just check
just test                          # tests in tests/, stdlib only
```

GitHub Actions runs `just check` and `just test`'s commands on every pull
request and on pushes to `main` (`.github/workflows/check.yml`).

## Conventions

- `SKILL.md` frontmatter needs `name` (lowercase-hyphenated, at most 64
  characters, same as its folder) and `description` (at most 1024 characters).
  Codex requires both.
- Claude-only frontmatter (`allowed-tools`, `disable-model-invocation`, ...) is
  fine. Codex-only metadata goes in `<skill>/agents/openai.yaml`.
- Keep `AGENTS.md`/`CLAUDE.md` out of the repo root and keep shared skills few,
  because both load into every workspace session.
- A workspace skill can't reuse a shared skill's name, and no skill can reuse a
  global skill's name.
- Global skills load into every session on the machine, so they are
  explicit-only by default: `disable-model-invocation: true` in `SKILL.md` and
  `policy.allow_implicit_invocation: false` in `agents/openai.yaml`. A global
  skill that should load on its own (and be callable by subagents) opts in on
  both sides instead: no `disable-model-invocation`, and
  `allow_implicit_invocation: true`. Keep its description specific so it
  doesn't trigger on unrelated work. `just check` enforces that the two agree,
  and `just link-global` links only auto-invocable global skills into
  Antigravity (`~/.gemini/config/skills`).
- Global skills keep their state outside this repo (for example under
  `~/.config` and `~/.local/state`).
- Session output belongs in `<workspace>/work/`, which is gitignored.
