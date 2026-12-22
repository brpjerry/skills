"""Tests for global/repo-maintainer/scripts/maintainer.py. Stdlib only, no network: GitHub calls are faked,
and the checkout logic runs against throwaway git repos."""
import argparse
import contextlib
import datetime as dt
import fcntl
import importlib.util
import io
import os
import shutil
import signal
import socket
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("maintainer", ROOT / "global/repo-maintainer/scripts/maintainer.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

# Test repos must not pick up the user's git config (signing, hooks, templates).
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "Test",
           "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.com"}
m.ENV.update(GIT_ENV)


def git(cwd, *args, strip=True):
    return m.sh(["git", "-C", str(cwd), *args], strip=strip)


def config(**over):
    cfg = m.merge(m.load_toml(m.SCRIPT.parent / "defaults.toml"),
                  {"repo": "me/proj", "branch": "main", "remote": "origin", "slug": "me_proj"})
    cfg["models"] = m.load_toml(m.SKILL_DIR / "models.toml")
    return m.merge(cfg, over)


def pr(number=1, author="me", branch="maintainer/scan-x", head="a" * 40, checks="SUCCESS", comments=(),
       mergeable="MERGEABLE", review_decision=""):
    rollup = [] if checks is None else [{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED",
                                         "conclusion": checks}]
    return {"number": number, "title": f"PR {number}", "url": f"https://github.com/me/proj/pull/{number}",
            "author": {"login": author}, "headRefName": branch, "headRefOid": head, "baseRefName": "main",
            "isDraft": False, "isCrossRepository": False, "mergeable": mergeable, "reviewDecision": review_decision,
            "statusCheckRollup": rollup, "createdAt": "2026-10-01T00:00:00Z", "updatedAt": "2026-10-02T00:00:00Z",
            "comments": list(comments), "reviews": []}


class Parsing(unittest.TestCase):
    def test_parse_remote(self):
        self.assertEqual(m.parse_remote("ssh://forgejo@192.168.0.74:2222/imouto/rockbox.git"),
                         ("192.168.0.74", 2222, "imouto/rockbox"))
        self.assertEqual(m.parse_remote("git@github.com:o/r.git"), ("github.com", 22, "o/r"))
        self.assertEqual(m.parse_remote("https://github.com/o/r"), ("github.com", 443, "o/r"))
        self.assertEqual(m.parse_remote("git://git.example.org/proj"), ("git.example.org", 9418, "proj"))
        self.assertIsNone(m.parse_remote("/srv/git/proj.git"))

    def test_github_repo_needs_github_itself(self):
        self.assertEqual(m.github_repo("https://github.com/o/r.git"), "o/r")
        self.assertEqual(m.github_repo("git@github.com:o/r.git"), "o/r")
        self.assertIsNone(m.github_repo("https://notgithub.com/o/r.git"))
        self.assertIsNone(m.github_repo("https://github.com.evil.example/o/r.git"))
        self.assertIsNone(m.github_repo("https://github.com/o/r/extra"))

    def test_slugs_keep_the_host_off_github(self):
        self.assertEqual(m.slugify("Me/Proj"), "me_proj")
        self.assertEqual(m.slugify("forge.internal/me/proj"), "forge.internal_me_proj")
        self.assertNotEqual(m.slugify("me/proj"), m.slugify("forge.internal/me/proj"))

    def test_remote_identity_compares_the_host(self):
        cfg = config(forge="git", repo="git.example.org/me/proj")
        self.assertEqual(m.remote_identity(cfg, "ssh://git@git.example.org/me/proj.git"), "git.example.org/me/proj")
        self.assertNotEqual(m.remote_identity(cfg, "ssh://git@other.example.org/me/proj.git"), cfg["repo"])

    def test_forgejo_remote_by_ip_matches_its_login_host(self):
        cfg = config(forge="forgejo", repo="localhost/me/proj")
        self.assertEqual(m.remote_identity(cfg, "ssh://git@127.0.0.1:2222/me/proj.git"), "localhost/me/proj")
        self.assertEqual(m.remote_identity(cfg, "ssh://git@localhost:2222/me/proj.git"), "localhost/me/proj")
        self.assertNotEqual(m.remote_identity(cfg, "ssh://git@127.0.0.1:2222/me/other.git"), cfg["repo"])
        with self.assertRaises(m.Failure):  # an unresolvable name says so instead of claiming a wrong remote
            m.remote_identity(cfg, "ssh://git@no-such-host.invalid/me/proj.git")

    def test_toml_str_round_trips(self):
        for value in ['/home/u/a"b', "back\\slash\\t", "tab\there", "ünïcode"]:
            self.assertEqual(tomllib.loads(f'x = "{m.toml_str(value)}"')["x"], value)

    def test_unit_str(self):
        self.assertEqual(m.unit_str('/a "b"/%i\\x'), '"/a \\"b\\"/%%i\\\\x"')
        self.assertEqual(m.unit_str("/opt/$HOME/run", exec_line=True), '"/opt/$$HOME/run"')
        self.assertEqual(m.unit_str("PATH=$HOME/bin"), '"PATH=$HOME/bin"')  # Environment= doesn't expand $

    def test_dep_files(self):
        for path in ["package.json", "web/yarn.lock", "Cargo.lock", ".github/workflows/ci.yml", "docker/Dockerfile"]:
            self.assertTrue(m.DEP_FILE.search(path), path)
        for path in ["src/main.rs", "README.md", "scripts/install.sh"]:
            self.assertFalse(m.DEP_FILE.search(path), path)


class PRGating(unittest.TestCase):
    def setUp(self):
        self.real_gh_pages = m.gh_pages
        m.gh_pages = lambda path: []  # no inline review comments unless a test says so
        self.now = dt.datetime(2026, 10, 31, 12, tzinfo=dt.timezone.utc)

    def tearDown(self):
        m.gh_pages = self.real_gh_pages

    def test_check_state(self):
        self.assertEqual(m.check_state(pr(checks=None)), ("none", []))
        self.assertEqual(m.check_state(pr(checks="FAILURE")), ("failure", ["ci"]))
        running = pr()
        running["statusCheckRollup"][0]["status"] = "IN_PROGRESS"
        self.assertEqual(m.check_state(running)[0], "pending")
        status = pr(checks=None)
        status["statusCheckRollup"] = [{"__typename": "StatusContext", "context": "ext", "state": "ERROR"}]
        self.assertEqual(m.check_state(status), ("failure", ["ext"]))

    def test_talk_ignores_own_posts_and_bot_commands_but_sees_edits(self):
        base = m.talk_key(pr())
        self.assertEqual(m.talk_key(pr(comments=[{"id": "c1", "body": f"done\n{m.MARKER}", "author": {"login": "me"}}])), base)
        self.assertEqual(m.talk_key(pr(comments=[{"id": "c2", "body": "@dependabot rebase", "author": {"login": "me"}}])), base)
        said = m.talk_key(pr(comments=[{"id": "c3", "body": "please rename", "author": {"login": "me"}}]))
        edited = m.talk_key(pr(comments=[{"id": "c3", "body": "please rename it", "author": {"login": "me"}}]))
        self.assertNotEqual(said, base)
        self.assertNotEqual(said, edited)
        inline = pr()
        inline["review_comments"] = [{"id": 9, "body": "nit", "user": {"login": "reviewer"}}]
        self.assertNotEqual(m.talk_key(inline), base)

    def test_settled_waits_for_the_grace_period(self):
        running = pr()
        running["statusCheckRollup"][0]["status"] = "QUEUED"
        pending = {}
        self.assertFalse(m.settled(running, pending, 6, self.now))
        self.assertFalse(m.settled(running, pending, 6, self.now + dt.timedelta(hours=5)))
        self.assertTrue(m.settled(running, pending, 6, self.now + dt.timedelta(hours=7)))
        self.assertTrue(m.settled(pr(), pending, 6, self.now))
        self.assertEqual(pending, {})

    def test_changed_prs_forgets_closed_prs(self):
        seen, pending = {"1": {"fp": "x"}, "7": {"fp": "y"}}, {"7": {"head": "h", "since": self.now.isoformat()}}
        out = m.changed_prs([pr(1)], seen, pending, 6, self.now)
        self.assertEqual([p["number"] for p, _, _ in out], [1])
        self.assertNotIn("7", seen)
        self.assertNotIn("7", pending)

    def gate(self, prs, state):
        ctx = m.Ctx(config(), dry_run=True)
        ctx.login, ctx.now, ctx._prs = "me", self.now, prs
        return m.gate_prs(ctx.cfg, None, state, ctx)

    def test_own_green_push_needs_no_agent(self):
        state = {}
        g = self.gate([pr(1), pr(2, author="someone-else"), pr(3, branch="feature")], state)
        self.assertEqual(g.status, "skipped")
        self.assertIn("1", state["prs"])  # recorded, so it isn't looked at again
        self.assertNotIn("2", state["prs"])  # other people's PRs are never this task's
        self.assertNotIn("3", state["prs"])  # nor the owner's own, non-maintainer PRs

    def test_feedback_failure_or_conflict_starts_the_agent(self):
        feedback = pr(comments=[{"id": "c1", "body": "rename this", "author": {"login": "me"}}])
        for case in [feedback, pr(checks="FAILURE"), pr(mergeable="CONFLICTING")]:
            g = self.gate([case], {})
            self.assertEqual(g.status, "work")
            self.assertEqual([p["number"] for p in g.context["prs"]], [1])


class BotVerification(unittest.TestCase):
    def setUp(self):
        self.real_gh_pages = m.gh_pages
        self.commits, self.files = [], ["package.json", "package-lock.json"]
        m.gh_pages = lambda path: self.commits if path.endswith("/commits") else [{"filename": f} for f in self.files]

    def tearDown(self):
        m.gh_pages = self.real_gh_pages

    def commit(self, sha="b" * 40, author="dependabot[bot]", committer="web-flow", verified=True, kind="minor"):
        message = f"Bump x\n\nupdated-dependencies:\n- dependency-name: x\n  update-type: version-update:semver-{kind}\n"
        return {"sha": sha, "author": {"login": author}, "committer": {"login": committer},
                "commit": {"message": message, "author": {"email": "e"}, "verification": {"verified": verified}}}

    def verify(self, **pr_over):
        return m.verify_bot_pr(config(), pr(author="app/dependabot", head="b" * 40) | pr_over)

    def test_genuine_bot_commit(self):
        self.commits = [self.commit()]
        facts = self.verify()
        self.assertTrue(facts["verified"], facts["problems"])
        self.assertEqual(facts["update_type"], "minor")
        self.assertTrue(facts["merge_allowed_by_policy"])

    def test_each_problem_blocks_verification(self):
        cases = {
            "not the bot": [self.commit(author="mallory")],
            "unsigned": [self.commit(verified=False)],
            "signed by someone else": [self.commit(committer="mallory")],
            "head moved": [self.commit(sha="c" * 40)],
        }
        for name, commits in cases.items():
            self.commits = commits
            self.assertFalse(self.verify()["verified"], name)
        self.commits, self.files = [self.commit()], ["package.json", "src/evil.js"]
        self.assertFalse(self.verify()["verified"], "non-manifest file")

    def test_unknown_update_counts_as_major(self):
        self.commits = [self.commit(kind="patch")]
        self.commits[0]["commit"]["message"] = "Bump the npm group"
        cfg = config(deps={"merge": ["patch", "minor"]})
        facts = m.verify_bot_pr(cfg, pr(author="app/dependabot", head="b" * 40))
        self.assertEqual(facts["update_type"], "unknown")
        self.assertFalse(facts["merge_allowed_by_policy"])


class Reports(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.real_state = m.STATE_DIR
        m.STATE_DIR = Path(self.tmp.name)
        self.repo = m.Repo("me_proj")
        self.repo.dir.mkdir(parents=True)
        self.tz = dt.timezone(dt.timedelta(hours=-7))

    def tearDown(self):
        m.STATE_DIR = self.real_state
        self.tmp.cleanup()

    def run_on(self, day, task, status, hhmm="10:00"):
        self.repo.record({"task": task, "date": day, "start": f"{day}T{hhmm}:00", "status": status, "note": "n"})

    def test_due_days(self):
        cfg, t = config(), dt.datetime(2026, 10, 31, 12, tzinfo=self.tz)
        self.run_on("2026-10-20", "prs", "ok")  # older than catch_up_days
        self.run_on("2026-10-29", "prs", "skipped")
        self.run_on("2026-10-30", "deps", "ok")
        self.run_on("2026-10-31", "prs", "ok")
        self.run_on("2026-10-31", "report", "done")
        self.assertEqual(m.due_days(cfg, self.repo, {}, t), ["2026-10-29", "2026-10-30"])
        self.assertIn("2026-10-31", m.due_days(cfg, self.repo, {}, t.replace(hour=23, minute=55)))
        state = {"reports": {"2026-10-29": 0, "2026-10-30": 1, "2026-10-31": 1}}
        self.assertEqual(m.due_days(cfg, self.repo, state, t.replace(day=31, hour=23, minute=55)), [])
        self.run_on("2026-10-31", "deps", "ok", "23:58")
        self.assertEqual(m.due_days(cfg, self.repo, state, dt.datetime(2026, 11, 1, 9, tzinfo=self.tz)), ["2026-10-31"])

    def test_backoff(self):
        last = dt.datetime(2026, 10, 31, 10, tzinfo=self.tz)
        later = last + dt.timedelta(minutes=30)
        for count, hours in [(2, None), (3, 2), (5, 8), (9, 24)]:
            state = {"failures": {"prs": {"count": count, "last": last.isoformat()}}}
            until = m.paused_until(state, "prs", later)
            self.assertEqual(until and (until - last).total_seconds() / 3600, hours)

    def test_failed_publish_leaves_the_day_unreported(self):
        cfg = config(forge="git", repo="git.example.org/me/proj", report_dir=str(Path(self.tmp.name) / "file-not-dir"))
        state = {}  # (forge git: no PR lookups, so no network)
        Path(cfg["report_dir"]).write_text("in the way")  # publish can't make a directory here
        self.run_on("2026-10-30", "prs", "skipped")
        ctx = m.Ctx(cfg, dry_run=False)
        ctx.day, ctx.login = "2026-10-30", "me"
        with self.assertRaises(OSError):
            m.gate_report(cfg, self.repo, state, ctx)
        self.assertNotIn("2026-10-30", state.get("reports", {}))

    def test_quiet_report_lists_standing_attention(self):
        text = m.quiet_report(config(), self.repo, "2026-10-31", [], {"prs": 3}, {}, ["**Idle PRs:** #4"])
        self.assertIn("## Needs your attention", text)
        self.assertIn("#4", text)
        self.assertIn("prs ×3", text)
        self.assertIn("Quiet day", m.quiet_report(config(), self.repo, "2026-10-31", [], {"prs": 3}, {}))


class Checkout(unittest.TestCase):
    """restore, recover and update_local against real git repos."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.co = self.dir / "co"
        git(self.dir, "init", "-q", "-b", "main", "co")
        (self.co / "a.txt").write_text("one\n")
        git(self.co, "add", "a.txt")
        git(self.co, "commit", "-qm", "init")
        self.repo = m.Repo("t")
        self.repo.checkout = self.co
        self.cfg = config()

    def tearDown(self):
        self.tmp.cleanup()

    def head(self, cwd=None):
        return git(cwd or self.co, "symbolic-ref", "--quiet", "--short", "HEAD")

    def test_restore_stashes_only_the_agents_leftovers(self):
        (self.co / "notes.txt").write_text("the owner's\n")
        (self.co / "abc.txt").write_text("the owner's too\n")
        pos = m.position(self.repo)
        git(self.co, "switch", "-q", "--detach", "main")
        (self.co / "a.txt").write_text("changed by the agent\n")
        (self.co / " lead.txt").write_text("agent\n")
        (self.co / "a*.txt").write_text("agent\n")  # as a pathspec this would also match abc.txt
        notes = m.restore(self.repo, pos, "test")
        self.assertEqual(self.head(), "main")
        self.assertTrue((self.co / "notes.txt").exists() and (self.co / "abc.txt").exists())
        self.assertFalse((self.co / " lead.txt").exists() or (self.co / "a*.txt").exists())
        stashed = git(self.co, "stash", "show", "--include-untracked", "--name-only", "stash@{0}", strip=False)
        self.assertEqual(set(stashed.splitlines()), {"a.txt", " lead.txt", "a*.txt"})
        self.assertTrue(any("stashed 3" in n for n in notes))

    def test_restore_undoes_an_unfinished_merge(self):
        git(self.co, "switch", "-qc", "side")
        (self.co / "a.txt").write_text("side\n")
        git(self.co, "commit", "-qam", "side")
        git(self.co, "switch", "-q", "main")
        pos = m.position(self.repo)
        git(self.co, "switch", "-q", "--detach", "main")
        (self.co / "a.txt").write_text("main\n")
        git(self.co, "commit", "-qam", "main")
        m.sh(["git", "-C", str(self.co), "merge", "side"], check=False)  # conflicts
        self.assertTrue(m.operations(self.repo))
        m.restore(self.repo, pos, "test")
        self.assertEqual(m.operations(self.repo), [])
        self.assertEqual(self.head(), "main")

    def test_recover_from_the_agents_own_branch(self):
        state = {"position": m.position(self.repo)}
        git(self.co, "switch", "-qc", "maintainer/scan-x")
        self.assertIn("recovered", m.recover(self.cfg, self.repo, state))
        self.assertEqual(self.head(), "main")
        self.assertNotIn("position", state)

    def test_recover_leaves_the_owners_new_branch_alone(self):
        state = {"position": m.position(self.repo)}
        git(self.co, "switch", "-qc", "owner-work")
        self.assertIsNone(m.recover(self.cfg, self.repo, state))
        self.assertEqual(self.head(), "owner-work")
        self.assertNotIn("position", state)

    def test_failed_recovery_is_kept_for_the_next_run(self):
        state = {"position": {"head": "deleted-branch", "detached": False, "untracked": []}}
        git(self.co, "switch", "-q", "--detach", "main")
        with self.assertRaises(m.Failure):
            m.recover(self.cfg, self.repo, state)
        self.assertIn("position", state)

    def test_update_local_fast_forwards_only_clean_worktrees(self):
        bare = self.dir / "remote.git"
        git(self.dir, "init", "-q", "--bare", "-b", "main", "remote.git")
        git(self.co, "remote", "add", "origin", str(bare))
        for b in ("b1", "b2", "b3"):
            git(self.co, "branch", b)
        git(self.co, "push", "-q", "origin", "main", "b1", "b2", "b3")
        git(self.co, "worktree", "add", "-q", str(self.dir / "wt1"), "b1")
        git(self.co, "worktree", "add", "-q", str(self.dir / "wt2"), "b2")
        (self.dir / "wt2" / "a.txt").write_text("the owner's work in progress\n")
        other = self.dir / "other"
        git(self.dir, "clone", "-q", str(bare), "other")
        for b in ("main", "b1", "b2", "b3"):
            git(other, "switch", "-q", b)
            (other / f"{b}.txt").write_text(b)
            git(other, "add", ".")
            git(other, "commit", "-qm", f"advance {b}")
            git(other, "push", "-q", "origin", b)
        git(self.co, "fetch", "-q", "origin")
        notes = m.update_local(self.cfg, self.repo)
        tip = lambda ref: git(self.co, "rev-parse", ref)
        for b in ("main", "b1", "b3"):  # main is checked out in the clean main worktree, b3 nowhere
            self.assertEqual(tip(b), tip(f"origin/{b}"), b)
        self.assertNotEqual(tip("b2"), tip("origin/b2"))
        self.assertEqual((self.dir / "wt2" / "a.txt").read_text(), "the owner's work in progress\n")
        self.assertTrue((self.dir / "wt1" / "b1.txt").exists())
        self.assertTrue(any("left local b2" in n for n in notes))


class Network(unittest.TestCase):
    """Retries and offline runs, with fake commands and local sockets instead of the network."""

    # Hosts that can't be reached: as git, gh and ssh printed them during the 2026-11-04 outage, and git's
    # and curl's forms for a refused or failed connection.
    DOWN = ["fatal: unable to access 'https://github.com/herdrdev/herdr.git/': Could not resolve host: github.com",
            "fatal: unable to look up git.rockbox.org (port 9418) (Temporary failure in name resolution)",
            "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com",
            "ssh: connect to host forge.internal port 2222: Connection refused",
            "ssh: Could not resolve hostname forge.internal: Name or service not known",
            "fatal: unable to connect to 127.0.0.1:\n127.0.0.1[0: 127.0.0.1]: errno=Connection refused",
            "fatal: unable to access 'https://github.com/o/r.git/': Failed to connect to github.com port 443 after "
            "130000 ms: Couldn't connect to server"]
    # Connections or servers that failed partway.
    SERVER = ["HTTP 502: Bad Gateway (https://api.github.com/graphql)",
              "error: RPC failed; curl 56 GnuTLS recv error (-110)\nfatal: early EOF",
              "fatal: the remote end hung up unexpectedly",
              'Post "https://api.github.com/graphql": net/http: TLS handshake timeout',
              'Get "https://api.github.com/user": dial tcp 140.82.112.6:443: i/o timeout',
              'Get "https://api.github.com/user": context deadline exceeded (Client.Timeout exceeded while awaiting '
              'headers)',
              "fatal: unable to access 'https://github.com/o/r.git/': Operation timed out after 300000 milliseconds"]
    OTHER = ["fatal: couldn't find remote ref refs/heads/nope", "HTTP 404: Not Found (https://api.github.com/x)",
             "git@forge.internal: Permission denied (publickey).\nfatal: Could not read from remote repository.",
             "GraphQL: Could not resolve to a Repository with the name 'me/gone'. (repository)",
             "fatal: couldn't find remote ref refs/heads/timeout",
             "fatal: repository 'https://example.org/me/timeout-tools.git/' not found"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.saved = m.RETRY_DELAYS, m.STATE_DIR, m.CONFIG_DIR, m.unreachable, m.sh
        m.RETRY_DELAYS, m.STATE_DIR, m.CONFIG_DIR = (0, 0, 0), self.dir / "state", self.dir / "config"
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def tearDown(self):
        m.RETRY_DELAYS, m.STATE_DIR, m.CONFIG_DIR, m.unreachable, m.sh = self.saved
        self.tmp.cleanup()

    def flaky(self, error, failures):
        """A command that prints `error` and exits 128 on its first `failures` runs, and a count of its runs."""
        (self.dir / "err").write_text(error)
        count = self.dir / "count"
        count.write_text("0")
        script = 'n=$(cat "$1"); echo $((n + 1)) > "$1"; if [ "$n" -ge "$3" ]; then echo ok; else cat "$2" >&2; exit 128; fi'
        return ["sh", "-c", script, "flaky", str(count), str(self.dir / "err"), str(failures)], lambda: int(count.read_text())

    def closed_port(self):
        with socket.create_server(("127.0.0.1", 0)) as s:
            return s.getsockname()[1]

    def test_classifies_errors(self):
        for e in self.DOWN:
            self.assertTrue(m.UNREACHABLE.search(e) and m.NETWORK_ERROR.search(e), e)
        for e in self.SERVER:
            self.assertTrue(m.NETWORK_ERROR.search(e) and not m.UNREACHABLE.search(e), e)
        for e in self.OTHER:
            self.assertFalse(m.NETWORK_ERROR.search(e), e)

    def test_network_error_is_retried_until_it_clears(self):
        cmd, runs = self.flaky(self.DOWN[0], failures=2)
        self.assertEqual(m.sh(cmd, retry=True), "ok")
        self.assertEqual(runs(), 3)

    def test_host_still_unreachable_is_offline(self):
        cmd, runs = self.flaky(self.DOWN[1], failures=99)
        with self.assertRaises(m.Offline):
            m.sh(cmd, retry=True)
        self.assertEqual(runs(), len(m.RETRY_DELAYS) + 1)

    def test_server_still_failing_is_a_failure(self):
        cmd, runs = self.flaky(self.SERVER[0], failures=99)
        with self.assertRaises(m.Failure) as caught:
            m.sh(cmd, retry=True)
        self.assertNotIsInstance(caught.exception, m.Offline)
        self.assertEqual(runs(), len(m.RETRY_DELAYS) + 1)

    def test_other_errors_and_local_commands_are_not_retried(self):
        for error, retry in [(self.OTHER[0], True), (self.OTHER[3], True), (self.DOWN[0], False)]:
            cmd, runs = self.flaky(error, failures=99)
            with self.assertRaises(m.Failure) as caught:
                m.sh(cmd, retry=retry)
            self.assertNotIsInstance(caught.exception, m.Offline)
            self.assertEqual(runs(), 1)

    def test_network_commands_print_english(self):
        self.assertEqual(m.sh(["sh", "-c", "echo $LC_ALL"], retry=True), "C")

    def test_gh_retries_unless_told_not_to(self):
        calls = []
        m.sh = lambda cmd, **kw: calls.append(kw) or ""
        m.gh("api", "user")
        m.gh("repo", "view", "o/r", retry=False)
        self.assertEqual([c["retry"] for c in calls], [True, False])

    def test_unreachable_checks_the_forge_but_not_the_upstream(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        git(self.dir, "init", "-q", "co")
        repo = m.Repo("t")
        repo.checkout = self.dir / "co"
        closed = self.closed_port()
        cfg = config(forge="git", repo="127.0.0.1/me/proj", upstream=f"git://127.0.0.1:{closed}/up", upstream_branch="main")
        git(repo.checkout, "remote", "add", "origin", f"ssh://git@127.0.0.1:{server.getsockname()[1]}/me/proj.git")
        self.assertEqual(m.unreachable(cfg, repo, "sync", wait_minutes=0), [])  # the fetch tries the upstream
        git(repo.checkout, "remote", "set-url", "origin", f"ssh://git@127.0.0.1:{closed}/me/proj.git")
        self.assertEqual(m.unreachable(cfg, repo, "sync", wait_minutes=0), [f"127.0.0.1:{closed}"])
        self.assertEqual(m.unreachable(cfg, repo, "report", "2026-11-04", wait_minutes=0), [])  # the runner writes it
        repo.dir.mkdir(parents=True)
        repo.record({"task": "scan", "date": "2026-11-04", "status": "ok", "session": "s"})
        self.assertEqual(m.unreachable(cfg, repo, "report", "2026-11-04", wait_minutes=0),  # the agent writes it
                         [f"127.0.0.1:{closed}"])

    def test_fetch_from_an_unreachable_upstream_is_offline(self):
        git(self.dir, "init", "-q", "--bare", "-b", "main", "origin.git")
        git(self.dir, "clone", "-q", str(self.dir / "origin.git"), "co")
        repo = m.Repo("t")
        repo.checkout = self.dir / "co"
        cfg = config(forge="git", repo="example.org/me/proj",
                     upstream=f"git://127.0.0.1:{self.closed_port()}/up", upstream_branch="main")
        with self.assertRaises(m.Offline):
            m.fetch(cfg, repo)

    def report_setup(self):
        m.CONFIG_DIR.mkdir()
        (m.CONFIG_DIR / "example.org_me_proj.toml").write_text(
            f'repo = "example.org/me/proj"\nforge = "git"\nbranch = "main"\nremote = "origin"\n'
            f'checkout = "{m.toml_str(self.dir / "co")}"\nreport_dir = "{m.toml_str(self.dir / "reports")}"\n')
        cfg, repo = m.load_config("example.org_me_proj")
        repo.dir.mkdir(parents=True)
        return cfg, repo

    def test_offline_run_is_retried_for_a_while_without_backing_off(self):
        cfg, repo = self.report_setup()
        args = argparse.Namespace(force=False, dry_run=False)
        ctx = m.Ctx(cfg, dry_run=False)
        ctx.day = "2026-11-04"
        m.unreachable = lambda *a, **kw: ["github.com:443"]
        self.assertEqual(m.run_task(cfg, repo, "report", ctx, args), m.EX_TEMPFAIL)
        self.assertEqual(repo.runs()[-1]["status"], "blocked")
        self.assertEqual(repo.runs()[-1]["note"], "offline: can't reach github.com:443")
        self.assertNotIn("failures", repo.state())
        state = repo.state()
        state["offline"]["report"] = (m.now() - dt.timedelta(hours=m.OFFLINE_RETRY_HOURS + 1)).isoformat()
        repo.save(state)
        self.assertEqual(m.run_task(cfg, repo, "report", ctx, args), 0)  # offline too long: left to the timer
        self.assertNotIn("report", repo.state()["offline"])
        self.assertEqual(m.run_task(cfg, repo, "report", ctx, args), m.EX_TEMPFAIL)  # the timer's run starts anew
        m.unreachable = lambda *a, **kw: []
        self.assertEqual(m.run_task(cfg, repo, "report", ctx, args), 0)
        self.assertEqual(repo.runs()[-1]["status"], "done")
        self.assertNotIn("report", repo.state()["offline"])

    def test_offline_report_leaves_the_other_days_for_the_retry(self):
        cfg, repo = self.report_setup()
        today = m.now().date()
        days = [(today - dt.timedelta(days=n)).isoformat() for n in (3, 2)]
        for day in days:
            repo.record({"task": "sync", "date": day, "start": f"{day}T06:30:00", "status": "done", "note": "n"})
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        args = argparse.Namespace(slug="example.org_me_proj", task="report", dry_run=False, force=False, date=None)
        m.unreachable = lambda *a, **kw: ["example.org:22"]
        self.assertEqual(m.cmd_run(args), m.EX_TEMPFAIL)
        reported = lambda: [r.get("day") for r in repo.runs() if r["task"] == "report"]
        self.assertEqual(reported(), days[:1])
        state = repo.state()  # still offline when the window runs out: the next day doesn't open a new one
        state["offline"]["report"] = (m.now() - dt.timedelta(hours=m.OFFLINE_RETRY_HOURS + 1)).isoformat()
        repo.save(state)
        self.assertEqual(m.cmd_run(args), 0)
        self.assertEqual(reported(), [days[0], days[0]])
        self.assertNotIn("report", repo.state()["offline"])
        m.unreachable = lambda *a, **kw: []
        self.assertEqual(m.cmd_run(args), 0)
        self.assertEqual(sorted(repo.state()["reports"]), days)

    # Bugs caught: 0, False positives: 0
    def test_a_run_that_never_got_the_lock_is_recorded_and_reported_as_failed(self):
        cfg, repo = self.report_setup()
        self.addCleanup(setattr, m, "LOCK_WAIT_MINUTES", m.LOCK_WAIT_MINUTES)
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        m.LOCK_WAIT_MINUTES = -1  # out of time at the first look
        m.unreachable = lambda *a, **kw: []
        args = argparse.Namespace(slug="example.org_me_proj", task="scan", dry_run=True, force=False, date=None)
        with open(repo.dir / "lock", "w") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            with self.assertRaises(m.Failure):
                m.cmd_run(args)
            self.assertEqual(repo.runs(), [])  # a dry run records nothing
            args.dry_run = False
            with self.assertRaises(m.Failure):
                m.cmd_run(args)
        [run] = repo.runs()
        self.assertEqual((run["task"], run["status"]), ("scan", "failed"))
        self.assertIn("lock", run["note"])
        self.assertEqual(repo.state(), {})  # the lock holder's to write, so nothing backs off
        args.task, args.date = "report", run["date"]
        self.assertEqual(m.cmd_run(args), 0)
        report = next((self.dir / "reports").rglob("*.md")).read_text()
        self.assertIn("1 runs failed", report)
        self.assertIn("another run held the lock", report)

    @unittest.skipUnless(shutil.which("systemd-analyze"), "needs systemd-analyze")
    def test_units_restart_offline_runs(self):
        cfg, repo = self.report_setup()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            m.cmd_install(argparse.Namespace(slug="example.org_me_proj", dry_run=True))
        services = out.getvalue().count("[Service]")
        self.assertEqual(services, 2)  # scan and report: no fork, no GitHub
        for line in [f"RestartForceExitStatus={m.EX_TEMPFAIL}", "RestartSec=5min", "RestartMaxDelaySec=1h"]:
            self.assertEqual(out.getvalue().count(line), services, line)

if __name__ == "__main__":
    unittest.main()
