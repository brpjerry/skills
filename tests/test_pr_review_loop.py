"""Tests for global/pr-review-loop/scripts/prloop.py. Stdlib only, no network: the forge is faked."""
import argparse
import contextlib
import http.client
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
import unittest.mock
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("prloop", ROOT / "global/pr-review-loop/scripts/prloop.py")
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)

HEAD = "1e3d0a99f4b29a83d95150f30aadf7a445ed19a1"
OLD = "bf8edb9160042d084d6fc42995a9000426042092"
MARKED = {  # a reviewer that posts as the owner and names the commit in its body
    **p.DEFAULTS["reviewer"],
    "match": "local-autoreviewer",
    "sha_pattern": r"local-autoreviewer job=\d+ sha=(?P<sha>[0-9a-f]{7,40})",
    "wants_feedback": True,
}


def review(rid, sha, at, body=None, commit=""):
    body = body if body is not None else f"### Review\nfindings\n<!-- local-autoreviewer job={rid} sha={sha} agent=x -->"
    return {"id": rid, "author": "owner", "state": "COMMENT", "commit": commit, "body": body, "at": at}


def comment(cid, at, body):
    return {"id": cid, "author": "owner", "body": body, "at": at}


def pr(n=7, head=HEAD, head_ref="feat/a", base_ref="main", **kw):
    return {"number": n, "title": f"PR {n}", "url": "", "state": "open", "merged": False, "draft": False,
            "mergeable": True, "head_sha": head, "head_ref": head_ref, "base_ref": base_ref, "same_repo": True,
            "target": base_ref, "stack": None, **kw}


class FakeApi(p.Api):
    kind = "fake"

    def __init__(self, prs, reviews=None, comments=None, cfg=None):
        super().__init__("owner/repo", "forge.test", cfg or p.merge_dicts(p.DEFAULTS, {"reviewer": MARKED}))
        self.prs = {x["number"]: x for x in prs}
        self._reviews, self._comments, self.calls = reviews or {}, comments or {}, []
        self._checks, self._required = [], []  # what norm_check() and required_checks() return

    def pr(self, n):
        return self.prs[n]

    def open_prs(self):
        return [x for x in self.prs.values() if x["state"] == "open"]

    def reviews(self, n):
        return self._reviews.get(n, [])

    def comments(self, n):
        return self._comments.get(n, [])

    def checks(self, sha):
        return self._checks

    def required_checks(self, base):
        return self._required

    def retarget(self, n, base):
        self.calls.append(("retarget", n, base))

    def merge(self, pr, method, delete_branch):
        self.calls.append(("merge", pr["number"], pr["head_sha"], method, delete_branch))
        if getattr(self, "merge_error", None):
            if self.merged_anyway:
                self.prs[pr["number"]] = {**pr, "state": "closed", "merged": True}
            raise self.merge_error
        return delete_branch

    merged_anyway = False


class FakeGitHub(p.GitHub):
    """The real GitHub client over canned `gh api` answers in GitHub's shapes."""
    ACTIONS = 15368
    delete_error = None  # what GitHub answers when asked to delete a branch
    branches = ()        # other than main

    def __init__(self, checks=(), rules=(), classic=(), cfg=None):
        super().__init__("owner/repo", "github.com", cfg or p.merge_dicts(p.DEFAULTS, {"reviewer": MARKED}))
        self.nodes, self.rules, self.classic, self.merged = [self.node(i, *c) for i, c in enumerate(checks)], rules, classic, []

    def node(self, i, name, result, workflow="CI", event="pull_request"):
        status, conclusion = ("COMPLETED", result) if result.isupper() else (result, None)
        return {"__typename": "CheckRun", "databaseId": i, "name": name, "status": status.upper(), "conclusion": conclusion,
                "checkSuite": {"app": {"databaseId": self.ACTIONS}, "workflowRun": {"event": event, "workflow": {"name": workflow}}}}

    def _gh(self, args, body=None):
        path = args[-1] if args[0] != "graphql" else "graphql"
        if path == "graphql":  # one node a page: the client must read them all
            rollup = lambda nodes: {"contexts": {"pageInfo": {}, "nodes": nodes}} if nodes else None
            return [{"data": {"repository": {"object": {"statusCheckRollup": rollup(n)}}}}
                    for n in ([[x] for x in self.nodes] or [[]])]
        if "/rules/branches/main" in path:
            if isinstance(self.rules, Exception):
                raise self.rules
            return [[{"type": "deletion"}, {"type": "required_status_checks", "parameters": {
                "required_status_checks": [{"context": n, "integration_id": a} for n, a in self.rules]}}]]
        if path.endswith("/branches/main"):
            return {"name": "main", "protection": {"required_status_checks": {
                "contexts": list(self.classic), "checks": [{"context": n, "app_id": None} for n in self.classic]}}}
        if path.endswith("/pulls/7"):
            return raw_pr()
        if "/pulls/7/reviews" in path:
            return [[raw_review()]]
        if "/issues/7/comments" in path:
            return [[raw_feedback()]]
        if "/pulls?state=open" in path:
            return [[raw_pr()]]
        if "/branches/" in path:
            return branch(path, self.branches)
        self.merged.append(args)
        if "DELETE" in args:
            if self.delete_error is None or self.delete_error.http is None:  # without an answer, it still worked
                self.branches = [b for b in self.branches if not path.endswith(f"/heads/{b}")]
            if self.delete_error:
                raise self.delete_error


class FakeStack(p.GitHub):
    """The real GitHub client over a repo with GitHub stack 116 in it: #7 on main, #8 on #7 and #9 on #8, all ready.

    It merges, moves and closes PRs as GitHub does, and keeps every call that changes something in `sent`.
    """
    UUID = "362d643c-d3a9-4dab-a10a-5d8c7de57f68"

    def __init__(self):
        super().__init__("owner/repo", "github.com", p.merge_dicts(p.DEFAULTS, {"reviewer": MARKED}))
        self.prs = {n: {"n": n, "head": f"{n}" * 40, "ref": f"feat/{n}", "base": base, "state": "open", "merged": False,
                        "draft": False, "reviewed": True, "answered": True, "ci": "SUCCESS", "stacked": True}
                    for n, base in ((7, "main"), (8, "feat/7"), (9, "feat/8"))}
        self.sent, self.requested = [], None
        self.answers = [self.result("pending", "Merge request is in progress.", uuid=self.UUID), "merge"]  # to each poll
        self.on_request = self.result("pending", "Merge request enqueued.", uuid=self.UUID)
        self.moves_next_pr, self.lands_unseen = True, False  # unseen: the request gets an error, but was carried out

    @staticmethod
    def result(status, message, **details):
        return {"status": status, "details": {"message": message, **details}}

    def raw(self, x):
        repo = {"full_name": "owner/repo"}
        stack = {"stack": {"base": {"ref": "main", "sha": None}, "id": 5683433, "number": 116, "position": x["n"] - 6, "size": 3}}
        return {"number": x["n"], "title": f"PR {x['n']}", "html_url": "", "state": x["state"], "merged": x["merged"],
                "draft": x["draft"], "mergeable": True, "head": {"sha": x["head"], "ref": x["ref"], "repo": repo},
                "base": {"ref": x["base"], "repo": repo}, **(stack if x["stacked"] else {})}

    def land(self, top):
        """What a merge of a stacked PR does: it and all below it merge, and the next one moves to main, rebased."""
        for x in self.prs.values():
            if x["stacked"] and x["n"] <= top:
                x.update(state="closed", merged=True)
        if (above := self.prs.get(top + 1)) and self.moves_next_pr:
            above.update(base="main", head="f" * 40)
        return self.result("merged", "Pull request was merged.", sha="cb48bb66d26c79dc5862f8a45a0a5c33a408db3d")

    def _gh(self, args, body=None):
        path = args[-1] if body is None else args[2]
        if args[0] == "-X":
            self.sent.append((args[1], path.removeprefix("repos/owner/repo/"), body))
        if args[0] == "graphql":
            ci = next(x["ci"] for x in self.prs.values() if f"sha={x['head']}" in args)
            return [{"data": {"repository": {"object": {"statusCheckRollup": {"contexts": {"nodes": [
                {"__typename": "StatusContext", "context": "test", "state": ci}]}}}}}}]
        if "DELETE" in args:
            for x in self.prs.values():  # GitHub closes the open PRs on or from a branch that is deleted
                if x["state"] == "open" and path.endswith((f"/heads/{x['base']}", f"/heads/{x['ref']}")):
                    x["state"] = "closed"
            return None
        if path.endswith("/merge-async"):
            self.requested = int(path.split("/")[-2])
            if self.lands_unseen:
                self.land(self.requested)
            if isinstance(self.on_request, Exception):
                raise self.on_request
            return self.on_request
        if "PUT" in args and path.endswith("/merge"):
            self.prs[int(path.split("/")[-2])].update(state="closed", merged=True)
            return None
        if "PATCH" in args:
            self.prs[int(path.split("/")[-1])].update(body)
        if path.endswith(f"/merge-async/{self.UUID}"):
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return self.land(self.requested) if answer == "merge" else answer
        if path.endswith("/stacks/116"):
            return {"id": 5683433, "number": 116, "base": {"ref": "main"}, "open": True, "pull_requests": [
                {**self.raw(x), "merged_at": "2026-12-23T10:53:31Z" if x["merged"] else None}
                for x in self.prs.values() if x["stacked"]]}
        if "/rules/branches/" in path:  # only main requires a check
            return [[{"type": "required_status_checks", "parameters": {
                "required_status_checks": [{"context": "test", "integration_id": None}]}}] if "/main" in path else []]
        if "/branches/" in path:
            name = path.partition("/branches/")[2]
            return {"name": name, "commit": {"sha": next((x["head"] for x in self.prs.values() if x["ref"] == name), "a" * 40)}}
        if "/pulls?state=open" in path:
            return [[self.raw(x) for x in self.prs.values() if x["state"] == "open"]]
        x = self.prs[int(path.partition("?")[0].split("/")[4])]
        if "/reviews" in path:
            r = review(x["n"], x["head"] if x["reviewed"] else OLD, "2026-11-28T21:00:00Z")
            return [[{**raw_review(), "id": x["n"], "body": r["body"]}]]
        if "/comments" in path:
            return [[raw_feedback()] if x["answered"] else []]
        return self.raw(x)


class FakeForgejo(p.Forgejo):
    """The real Forgejo client over canned API answers in Forgejo's shapes."""
    branches = ()  # other than main

    def __init__(self, checks=(), required=None, cfg=None):
        super().__init__("owner/repo", "forge.test", cfg or p.merge_dicts(p.DEFAULTS, {"reviewer": MARKED}))
        self.statuses = [{"id": i, "context": n, "status": r} for i, (n, r) in enumerate(checks)]
        self.required, self.merged = required, []

    def _call(self, method, path, body=None):
        if method != "GET":
            self.merged.append((method, path, body))
            return None
        path, _, query = path.partition("?")
        if path.endswith(f"/commits/{HEAD}/status"):
            page = int(query.rpartition("page=")[2])
            return {"state": "pending", "statuses": self.statuses[50 * (page - 1):50 * page]}
        if path.endswith("/branches/main"):
            return {"name": "main", "enable_status_check": self.required is not None,
                    "status_check_contexts": self.required or []}
        if "/branches/" in path:
            return branch(path, self.branches)
        if path.endswith("/pulls/7"):
            return raw_pr()
        if path.endswith("/reviews"):
            return [raw_review()]
        if path.endswith("/comments"):
            return [raw_feedback()]
        return [raw_pr()]


def branch(path, existing):
    name = path.partition("/branches/")[2]
    if name not in existing:
        raise p.Fail("Branch not found", http=404)
    return {"name": name, "commit": {"sha": HEAD}}


def raw_pr():
    repo = {"full_name": "owner/repo"}
    return {"number": 7, "title": "PR 7", "html_url": "", "state": "open", "merged": False, "draft": False,
            "mergeable": True, "head": {"sha": HEAD, "ref": "feat/a", "repo": repo}, "base": {"ref": "main", "repo": repo}}


def raw_review():
    r = review(1, HEAD, "2026-11-28T21:00:00Z")
    return {"id": 1, "user": {"login": "owner"}, "state": "COMMENT", "commit_id": HEAD, "body": r["body"], "submitted_at": r["at"]}


def raw_feedback():
    return {"id": 20, "user": {"login": "owner"}, "body": "**Review feedback**", "created_at": "2026-11-28T21:05:00Z"}


def run(fn, api, **kw):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = fn(api, argparse.Namespace(**kw))
    return rc, out.getvalue()


class Remotes(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_parses_the_remote_forms_git_accepts(self):
        cases = {
            "git@github.com:owner/repo.git": ("github.com", None, "owner/repo"),
            "https://github.com/owner/repo": ("github.com", None, "owner/repo"),
            "ssh://forgejo@forge.example:2222/team/app.git": ("forge.example", "2222", "team/app"),
            "https://forge.example/team/app.git/": ("forge.example", None, "team/app"),
        }
        for url, want in cases.items():
            self.assertEqual(p.parse_remote(url), want, url)
        with self.assertRaises(p.Fail):
            p.parse_remote("/srv/git/repo.git")

    # Bugs caught: 0, False positives: 0
    def test_forgejo_hosts_come_from_fj_aliases_or_the_config(self):
        with tempfile.TemporaryDirectory() as d:
            keys = Path(d) / "keys.json"
            keys.write_text(json.dumps({"hosts": {"forge.example": {"token": "t"}},
                                        "aliases": {"forge.example:2222": "forge.example"}}))
            saved, p.FJ_KEYS = p.FJ_KEYS, keys
            try:
                cfg = p.merge_dicts(p.DEFAULTS, {"forgejo": {"hosts": {"git.example": {}}}})
                self.assertEqual(p.forgejo_host("forge.example", "2222", cfg), "forge.example")
                self.assertEqual(p.forgejo_host("forge.example", None, cfg), "forge.example")
                self.assertEqual(p.forgejo_host("git.example", None, cfg), "git.example")
                self.assertIsNone(p.forgejo_host("gitlab.com", None, cfg))
            finally:
                p.FJ_KEYS = saved


class Gate(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_only_a_review_of_the_current_head_satisfies_the_gate(self):
        old = review(1, OLD, "2026-11-28T21:00:00-08:00")
        g = p.gate(pr(), [old], [], MARKED)
        self.assertFalse(g["reviewed"])
        self.assertEqual(g["latest_sha"], OLD)
        new = review(2, HEAD[:12], "2026-11-28T21:30:00-08:00")  # short sha in the marker still counts
        self.assertTrue(p.gate(pr(), [new, old], [], MARKED)["reviewed"])

    # Bugs caught: 0, False positives: 0
    def test_human_reviews_on_the_same_account_do_not_count_when_match_is_set(self):
        human = review(3, "", "2026-11-28T22:00:00-08:00", body="LGTM", commit=HEAD)
        g = p.gate(pr(), [human], [], MARKED)
        self.assertEqual((g["reviewed"], g["rounds"]), (False, 0))

    # Bugs caught: 0, False positives: 0
    def test_without_settings_the_forge_commit_id_decides(self):
        r = review(4, "", "2026-11-28T22:00:00Z", body="", commit=HEAD)
        self.assertTrue(p.gate(pr(), [r], [], p.DEFAULTS["reviewer"])["reviewed"])
        self.assertFalse(p.gate(pr(), [{**r, "commit": OLD}], [], p.DEFAULTS["reviewer"])["reviewed"])

    # Bugs caught: 0, False positives: 0
    def test_latest_review_is_answered_only_by_feedback_posted_after_it(self):
        r1 = review(1, OLD, "2026-11-28T21:00:00-08:00")
        r2 = review(2, HEAD, "2026-11-29T05:30:00Z")  # 21:30 -08:00, in UTC
        before = comment(10, "2026-11-28T21:10:00-08:00", "From: X\n\n**Review feedback**\n1. fixed")
        chatter = comment(11, "2026-11-29T06:00:00Z", "unrelated note")
        g = p.gate(pr(), [r2, r1], [before, chatter], MARKED)
        self.assertFalse(g["latest_answered"])
        after = comment(12, "2026-11-28T21:45:00-08:00", "From: X\n\nReview feedback: round 2")
        self.assertTrue(p.gate(pr(), [r2, r1], [before, after], MARKED)["latest_answered"])

    # Bugs caught: 0, False positives: 0
    def test_trim_drops_configured_noise(self):
        body = "Summary\n<details>\nlong diff\n</details>\n\n\n\nKeep\n_Feedback on this review? reply…_\n<sub>x</sub>"
        self.assertEqual(p.trim(body, [r"<details>.*?</details>", r"_Feedback on this review\?.*"]), "Summary\n\nKeep")


def merge_args(**kw):
    return {"pr": 7, "force": False, "ignore_ci": False, "method": None, "keep_branch": False, "dry_run": False,
            "remote": "origin", **kw}


class Merge(unittest.TestCase):
    def reviewed(self, n=7):
        return {n: [review(1, HEAD, "2026-11-28T21:00:00Z")]}

    def answered(self, n=7):
        return {n: [comment(20, "2026-11-28T21:05:00Z", "From: X\n\n**Review feedback**\n1. Useful, fixed.")]}

    def args(self, **kw):
        return merge_args(**kw)

    # Bugs caught: 0, False positives: 1
    def test_stacked_children_are_retargeted_before_the_parent_merges(self):
        child = pr(8, head="c" * 40, head_ref="feat/b", base_ref="feat/a", draft=True)
        other = pr(9, head="d" * 40, head_ref="feat/c", base_ref="main")
        api = FakeApi([pr(), child, other], reviews=self.reviewed(), comments=self.answered())
        rc, out = run(p.cmd_merge, api, **self.args())
        self.assertEqual(rc, 0)
        self.assertEqual(api.calls, [("retarget", 8, "main"), ("merge", 7, HEAD, "squash", True)])
        self.assertIn(f"git rebase --onto origin/main {HEAD} feat/b", out)

    # Bugs caught: 0, False positives: 0
    def test_refuses_until_the_latest_review_has_a_feedback_reply(self):
        api = FakeApi([pr()], reviews=self.reviewed())
        rc, out = run(p.cmd_merge, api, **self.args())
        self.assertEqual((rc, api.calls), (1, []))
        self.assertIn("Review feedback", out)
        api._comments = self.answered()
        self.assertEqual(run(p.cmd_merge, api, **self.args())[0], 0)

    # Bugs caught: 0, False positives: 0
    def test_a_failed_merge_puts_retargeted_children_back(self):
        child = pr(8, head="c" * 40, head_ref="feat/b", base_ref="feat/a", draft=True)
        api = FakeApi([pr(), child], reviews=self.reviewed(), comments=self.answered())
        api.merge_error = p.Fail("Head branch was modified", http=409)
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(p.Fail):
            p.cmd_merge(api, argparse.Namespace(**self.args()))
        self.assertEqual(api.calls, [("retarget", 8, "main"), ("merge", 7, HEAD, "squash", True),
                                     ("retarget", 8, "feat/a")])

    # Bugs caught: 0, False positives: 0
    def test_a_merge_call_that_timed_out_but_succeeded_counts_as_merged(self):
        child = pr(8, head="c" * 40, head_ref="feat/b", base_ref="feat/a", draft=True)
        api = FakeApi([pr(), child], reviews=self.reviewed(), comments=self.answered())
        api.merge_error, api.merged_anyway = p.Fail("timed out"), True
        rc, out = run(p.cmd_merge, api, **self.args())
        self.assertEqual(rc, 0)
        self.assertEqual(api.calls, [("retarget", 8, "main"), ("merge", 7, HEAD, "squash", True)])
        self.assertIn("merged #7", out)
        self.assertNotIn("deleted feat/a", out)  # nobody knows whether the forge got that far
        self.assertIn(f"git rebase --onto origin/main {HEAD} feat/b", out)

    # Bugs caught: 0, False positives: 0
    def test_a_merge_still_running_after_a_timeout_is_looked_at_again(self):
        api = FakeApi([pr()], reviews=self.reviewed(), comments=self.answered())
        api.merge_error, looks = p.Fail("timed out"), iter([pr(), pr(), pr(), pr(state="closed", merged=True)])
        api.pr = lambda n: next(looks)  # the first look is the gate's own
        with unittest.mock.patch.object(p.time, "sleep"):
            self.assertEqual(run(p.cmd_merge, api, **self.args())[0], 0)

    # Bugs caught: 0, False positives: 0
    def test_children_stay_on_the_base_when_nobody_knows_whether_the_parent_merged(self):
        child = pr(8, head="c" * 40, head_ref="feat/b", base_ref="feat/a", draft=True)
        api = FakeApi([pr(), child], reviews=self.reviewed(), comments=self.answered())
        api.merge_error, down = p.Fail("timed out"), p.Fail("no route to host")
        # The gate's look, one that still finds it open, then none that gets an answer.
        with unittest.mock.patch.object(api, "pr", side_effect=[pr(), pr(), *[down] * 9]), \
                unittest.mock.patch.object(p.time, "sleep"), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaisesRegex(p.Fail, "can't tell whether #7 merged.*left on main: #8"):
            run(p.cmd_merge, api, **self.args())
        self.assertEqual(api.calls, [("retarget", 8, "main"), ("merge", 7, HEAD, "squash", True)])

    # Bugs caught: 0, False positives: 0
    def test_a_fork_pr_has_no_stacked_children(self):
        fork = pr(head_ref="main", base_ref="dev", same_repo=False)
        targets_main = pr(9, head="d" * 40, head_ref="feat/c", base_ref="main")
        api = FakeApi([fork, targets_main], reviews=self.reviewed(), comments=self.answered())
        rc, _ = run(p.cmd_merge, api, **self.args())
        self.assertEqual(rc, 0)
        self.assertEqual(api.calls, [("merge", 7, HEAD, "squash", True)])

    # Bugs caught: 0, False positives: 0
    def test_refuses_without_a_review_of_the_head_unless_forced(self):
        api = FakeApi([pr()], reviews={7: [review(1, OLD, "2026-11-28T21:00:00Z")]})
        rc, out = run(p.cmd_merge, api, **self.args())
        self.assertEqual((rc, api.calls), (1, []))
        self.assertIn("REFUSED", out)
        rc, _ = run(p.cmd_merge, api, **self.args(force=True))
        self.assertEqual(rc, 0)
        self.assertEqual(api.calls[-1][0], "merge")

    # Bugs caught: 0, False positives: 0
    def test_refuses_drafts_conflicts_and_closed_prs_even_when_forced(self):
        for state in ({"draft": True}, {"mergeable": False}, {"state": "closed", "merged": True}):
            api = FakeApi([pr(**state)], reviews=self.reviewed())
            rc, _ = run(p.cmd_merge, api, **self.args(force=True))
            self.assertEqual((rc, api.calls), (1, []), state)

    # Bugs caught: 0, False positives: 1
    def test_dry_run_changes_nothing_and_repo_override_picks_the_method(self):
        cfg = p.merge_dicts(p.DEFAULTS, {"reviewer": MARKED, "repos": {"owner/repo": {"merge_method": "merge"}}})
        api = FakeApi([pr()], reviews=self.reviewed(), comments=self.answered(), cfg=cfg)
        rc, out = run(p.cmd_merge, api, **self.args(dry_run=True))
        self.assertEqual((rc, api.calls), (0, []))
        self.assertIn("merge-merge #7", out)
        run(p.cmd_merge, api, **self.args())
        self.assertEqual(api.calls, [("merge", 7, HEAD, "merge", True)])


class GitHubStack(unittest.TestCase):
    """GitHub merges a stacked PR together with every open PR below it, so `merge` checks them all first."""

    def merge(self, api, pr=8, **kw):
        err = io.StringIO()
        with unittest.mock.patch.object(p.time, "sleep"), contextlib.redirect_stderr(err):
            rc, out = run(p.cmd_merge, api, **merge_args(pr=pr, **kw))
        return rc, out, err.getvalue()

    # Bugs caught: 0, False positives: 0
    def test_a_stacked_pr_merges_with_those_below_it_and_the_one_above_stays_open(self):
        api = FakeStack()
        rc, out, _ = self.merge(api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.sent, [
            ("PUT", "pulls/8/merge-async", {"sha": "8" * 40, "merge_method": "squash", "merge_action": "direct_merge"}),
            ("DELETE", "git/refs/heads/feat/7", None), ("DELETE", "git/refs/heads/feat/8", None)])
        self.assertEqual([(x["n"], x["state"], x["merged"]) for x in api.prs.values()],
                         [(7, "closed", True), (8, "closed", True), (9, "open", False)])
        self.assertIn("merged #7, #8 (squash) into main", out)
        self.assertIn("next: #9", out)
        self.assertNotIn("git rebase", out)  # GitHub does that itself

    # Bugs caught: 0, False positives: 0
    def test_what_already_merged_from_the_stack_is_not_checked_again(self):
        api = FakeStack()
        api.land(7)
        api.prs[7]["reviewed"] = False
        api.prs[8]["head"] = "8" * 40
        rc, out, _ = self.merge(api, pr=9)
        self.assertEqual(rc, 0)
        self.assertIn("merged #8, #9 (squash) into main", out)

    # Bugs caught: 0, False positives: 0
    def test_refuses_and_names_the_first_pr_below_that_is_not_ready(self):
        for problem, why in (({"reviewed": False}, "no review covers head 7777777777 of #7"), ({"draft": True}, "#7 is a draft"),
                             ({"answered": False}, "the latest review of #7 has no"), ({"state": "closed"}, "#7 is not open"),
                             ({"ci": "FAILURE"}, r"#7: main requires checks that haven't passed on 7777777777: test \(failed\)")):
            with self.subTest(problem=problem):
                api = FakeStack()
                api.prs[7].update(problem)
                api.prs[8].update(reviewed=False)  # not ready either, but #7 comes first
                rc, out, _ = self.merge(api, pr=9)
                self.assertEqual((rc, api.sent), (1, []))
                self.assertRegex(out, f"REFUSED: {why}")

    # Bugs caught: 0, False positives: 0
    def test_the_chosen_pr_needs_the_checks_of_the_branch_below_the_stack(self):
        api = FakeStack()
        api.prs[8]["ci"] = "PENDING"  # feat/7, which #8 is based on, requires nothing
        rc, out, _ = self.merge(api)
        self.assertEqual((rc, api.sent), (1, []))
        self.assertRegex(out, r"REFUSED: #8: main requires checks .*test \(pending\)")

    # Bugs caught: 0, False positives: 0
    def test_dry_run_names_the_group_and_changes_nothing(self):
        api = FakeStack()
        rc, out, _ = self.merge(api, dry_run=True)
        self.assertEqual((rc, api.sent), (0, []))
        self.assertIn("squash-merge into main, together: #7 at 7777777777, #8 at 8888888888", out)

    # Bugs caught: 0, False positives: 0
    def test_prints_githubs_reason_when_the_merge_fails(self):
        for landed in (False, True):  # GitHub's guide says a failure can come after some of the PRs merged
            with self.subTest(landed=landed):
                api = FakeStack()
                api.answers = [api.result("failed", "Merge conflict: the pull request could not be merged.")]
                if landed:
                    api.answers[0:0] = [api.on_request]
                    real = api.stack
                    api.stack = lambda n: [{**x, "merged": x["number"] == 7 and api.requested is not None} for x in real(n)]
                rc, out, _ = self.merge(api)
                self.assertEqual((rc, [c[0] for c in api.sent]), (1, ["PUT"]))
                self.assertIn("REFUSED by GitHub: #7, #8: Merge conflict", out)
                self.assertEqual("NOTICE: #7 did merge before that" in out, landed)

    # Bugs caught: 0, False positives: 0
    def test_an_error_answer_with_a_result_is_used(self):
        closed = p.Fail("gh: HTTP 400", http=400, answer=FakeStack.result("failed", "Pull request is closed."))
        api = FakeStack()
        api.on_request = closed
        rc, out, _ = self.merge(api)
        self.assertEqual(rc, 1)
        self.assertIn("REFUSED by GitHub: #7, #8: Pull request is closed.", out)
        api = FakeStack()  # a merge that is running already, say from a call that was cut off, is followed
        api.on_request = p.Fail("gh: HTTP 409", http=409, answer=api.on_request)
        rc, out, _ = self.merge(api)
        self.assertEqual(rc, 0)
        self.assertIn("merged #7, #8", out)

    # Bugs caught: 0, False positives: 0
    def test_a_place_in_a_merge_queue_is_not_reported_as_merged(self):
        api = FakeStack()
        api.on_request = api.result("enqueued", "Pull request is already in the merge queue.")
        rc, out, _ = self.merge(api)
        self.assertEqual((rc, [c[0] for c in api.sent]), (1, ["PUT"]))
        self.assertIn("NOT MERGED YET: #7, #8: Pull request is already in the merge queue.", out)

    # Bugs caught: 0, False positives: 0
    def test_a_short_failure_does_not_end_the_wait_for_the_result(self):
        api = FakeStack()
        api.answers[1:1] = [p.Fail("gh: Server Error (HTTP 502)", http=502), p.Fail("timed out")]
        rc, out, err = self.merge(api)
        self.assertEqual(rc, 0)
        self.assertIn("HTTP 502", err)

    # Bugs caught: 0, False positives: 0
    def test_a_merge_call_that_timed_out_but_succeeded_counts_as_merged(self):
        api = FakeStack()
        api.on_request, api.lands_unseen = p.Fail("timed out"), True
        rc, out, _ = self.merge(api)
        self.assertEqual(rc, 0)
        self.assertIn("NOTICE: the merge call failed, but #8 is merged: timed out", out)
        self.assertEqual([c[0] for c in api.sent], ["PUT"])  # the branches may have new commits by now

    # Bugs caught: 0, False positives: 0
    def test_says_when_nobody_knows_whether_the_group_merged(self):
        unanswered, lost, endless = FakeStack(), FakeStack(), FakeStack()
        unanswered.on_request = p.Fail("timed out")
        lost.answers = [p.Fail("gh: Not Found (HTTP 404)", http=404)]
        endless.answers = [endless.on_request] * 3
        for api, why in ((unanswered, "timed out"), (lost, "Not Found"), (endless, "still merging #8")):
            with self.subTest(why=why), unittest.mock.patch.object(p.time, "monotonic", side_effect=range(0, 9999, 300)), \
                    self.assertRaisesRegex(p.Fail, f"(?s){why}.*can't tell whether #7, #8 merged"):
                self.merge(api)
            self.assertEqual([c[0] for c in api.sent], ["PUT"])

    # Bugs caught: 0, False positives: 0
    def test_a_refused_request_is_not_called_unclear(self):
        api = FakeStack()
        api.on_request = p.Fail("gh: Validation Failed (HTTP 422)", http=422, answer={"message": "Validation Failed"})
        with self.assertRaises(p.Fail) as caught:
            self.merge(api)
        self.assertEqual(str(caught.exception), "gh: Validation Failed (HTTP 422)")

    # Bugs caught: 0, False positives: 0
    def test_a_branch_an_open_pr_is_based_on_is_kept(self):
        api = FakeStack()
        api.moves_next_pr = False
        api.prs[50] = {**api.prs[9], "n": 50, "ref": "feat/50", "base": "feat/7", "head": "5" * 40, "stacked": False}
        rc, out, _ = self.merge(api)
        self.assertEqual((rc, [c[0] for c in api.sent]), (0, ["PUT"]))
        self.assertIn("feat/7 is still there: #50 uses it", out)
        self.assertIn("feat/8 is still there: #9 uses it", out)
        self.assertEqual((api.prs[9]["state"], api.prs[50]["state"]), ("open", "open"))

    # Bugs caught: 0, False positives: 0
    def test_a_branch_that_is_the_head_of_another_open_pr_is_kept(self):
        api = FakeStack()
        api.prs[50] = {**api.prs[7], "n": 50, "base": "release", "stacked": False}  # feat/7 also goes to a release branch
        rc, out, _ = self.merge(api)
        self.assertEqual(rc, 0)
        self.assertIn("feat/7 is still there: #50 uses it", out)
        self.assertIn("deleted feat/8", out)

    # Bugs caught: 0, False positives: 0
    def test_a_branch_with_a_late_push_is_kept(self):
        api = FakeStack()
        land = api.land
        api.land = lambda top: (land(top), api.prs[7].update(head="b" * 40))[0]  # pushed before the cleanup
        rc, out, _ = self.merge(api)
        self.assertEqual(rc, 0)
        self.assertIn("feat/7 is still there: it has commits that weren't merged", out)
        self.assertEqual([c[1] for c in api.sent if c[0] == "DELETE"], ["git/refs/heads/feat/8"])

    # Bugs caught: 0, False positives: 0
    def test_no_branch_is_deleted_when_the_open_prs_cannot_be_read(self):
        api = FakeStack()
        with unittest.mock.patch.object(api, "open_prs", side_effect=p.Fail("gh: Server Error (HTTP 502)", http=502)):
            rc, out, _ = self.merge(api)
        self.assertEqual((rc, [c[0] for c in api.sent]), (0, ["PUT"]))
        self.assertIn("merged #7, #8", out)

    # Bugs caught: 0, False positives: 0
    def test_status_shows_the_stack_and_what_its_base_requires(self):
        rc, out = run(p.cmd_status, FakeStack(), pr=8, json=False)
        self.assertEqual(rc, 0)
        self.assertIn("stack: 2 of 3 from the bottom of GitHub stack 116 on main", out)
        self.assertIn("main requires test", out)

    # Bugs caught: 0, False positives: 0
    def test_a_chain_that_is_not_a_stack_keeps_the_old_calls(self):
        api = FakeStack()
        for x in api.prs.values():
            x["stacked"] = False
        rc, out, _ = self.merge(api, pr=7)
        self.assertEqual(rc, 0)
        self.assertEqual(api.sent, [("PATCH", "pulls/8", {"base": "main"}),
                                    ("PUT", "pulls/7/merge", {"merge_method": "squash", "sha": "7" * 40}),
                                    ("DELETE", "git/refs/heads/feat/7", None)])
        self.assertIn(f"git rebase --onto origin/main {'7' * 40} feat/8", out)


class SinglePrBranch(unittest.TestCase):
    """Merging one GitHub PR deletes its branch only when nothing needs it any more, as for a stack."""

    def merge(self, api):
        for x in api.prs.values():
            x["stacked"] = False
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc, out = run(p.cmd_merge, api, **merge_args(pr=7))
        self.assertEqual((rc, api.prs[7]["merged"]), (0, True))
        return out, [c[1] for c in api.sent if c[0] == "DELETE"], err.getvalue()

    # Bugs caught: 0, False positives: 0
    def test_a_branch_with_a_late_push_is_kept(self):
        api = FakeStack()
        send = api.send

        def push_after_merge(method, path, body=None):
            result = send(method, path, body)
            if path.endswith("/pulls/7/merge"):
                api.prs[7]["head"] = "b" * 40
            return result
        with unittest.mock.patch.object(api, "send", push_after_merge):
            out, deleted, _ = self.merge(api)
        self.assertIn("merged #7 (squash) into main; feat/7 is still there: it has commits that weren't merged", out)
        self.assertEqual(deleted, [])

    # Bugs caught: 0, False positives: 0
    def test_a_branch_that_is_the_head_of_another_open_pr_is_kept(self):
        api = FakeStack()
        api.prs[50] = {**api.prs[7], "n": 50, "base": "release"}  # feat/7 also goes to a release branch
        out, deleted, _ = self.merge(api)
        self.assertIn("feat/7 is still there: #50 uses it", out)
        self.assertEqual((deleted, api.prs[50]["state"]), ([], "open"))

    # Bugs caught: 0, False positives: 0
    def test_the_branch_is_kept_when_the_open_prs_or_the_branch_cannot_be_read(self):
        for unreadable in ("/pulls?state=open", "/branches/feat/7"):
            with self.subTest(unreadable=unreadable):
                api = FakeStack()
                gh = api._gh

                def fails_after_merge(args, body=None):
                    if api.prs[7]["merged"] and unreadable in args[-1]:
                        raise p.Fail("gh: Server Error (HTTP 502)", http=502)
                    return gh(args, body)
                with unittest.mock.patch.object(api, "_gh", fails_after_merge):
                    out, deleted, err = self.merge(api)
                self.assertIn("merged #7 (squash) into main; feat/7 may still be there", out)
                self.assertIn("didn't delete feat/7: couldn't", err)
                self.assertIn("HTTP 502", err)
                self.assertEqual(deleted, [])

    # Bugs caught: 0, False positives: 0
    def test_a_fork_branch_and_its_namesake_here_are_left_alone(self):
        api = FakeStack()
        raw = api.raw
        fork = {"full_name": "someone/repo"}
        api.raw = lambda x: {**raw(x), "head": {**raw(x)["head"], "repo": fork}} if x["n"] == 7 else raw(x)
        out, deleted, _ = self.merge(api)
        self.assertIn("merged #7 (squash) into main\n", out)
        self.assertEqual(deleted, [])


class BranchAfterMerge(unittest.TestCase):
    """The last line of a merge says what became of the branch, not what was asked for. Runs on both real clients."""

    def merge(self, api, **kw):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc, out = run(p.cmd_merge, api, **merge_args(**kw))
        self.assertEqual(rc, 0)
        return out.splitlines()[-1], err.getvalue()

    # Bugs caught: 0, False positives: 0
    def test_a_deleted_branch_is_reported_as_deleted(self):
        for api in (FakeGitHub(), FakeForgejo()):
            with self.subTest(forge=api.kind):
                api.branches = ["feat/a"] if api.kind == "github" else []  # Forgejo deletes it as part of the merge
                self.assertEqual(self.merge(api), ("merged #7 (squash) into main; deleted feat/a", ""))
                self.assertNotIn("feat/a", api.branches)

    # Bugs caught: 0, False positives: 0
    def test_a_branch_that_was_to_be_kept_is_not_mentioned(self):
        for api in (FakeGitHub(), FakeForgejo()):
            with self.subTest(forge=api.kind):
                api.branches = ["feat/a"]
                self.assertEqual(self.merge(api, keep_branch=True), ("merged #7 (squash) into main", ""))

    # Bugs caught: 0, False positives: 0
    def test_a_refused_deletion_on_github_is_not_reported_as_deleted(self):
        api = FakeGitHub()
        api.branches, api.delete_error = ["feat/a"], p.Fail("Resource not accessible (HTTP 403)", http=403)
        line, err = self.merge(api)
        self.assertEqual(line, "merged #7 (squash) into main; feat/a is still there")
        self.assertIn("HTTP 403", err)

    # Bugs caught: 0, False positives: 0
    def test_a_branch_github_had_already_deleted_counts_as_deleted(self):
        api = FakeGitHub()
        self.assertEqual(self.merge(api), ("merged #7 (squash) into main; deleted feat/a", ""))
        self.assertEqual([args[1] for args in api.merged], ["PUT"])
        api = FakeGitHub()  # it is deleted between the look at it and our own request
        api.branches, api.delete_error = ["feat/a"], p.Fail("gh: Reference does not exist (HTTP 422)", http=422)
        self.assertEqual(self.merge(api), ("merged #7 (squash) into main; deleted feat/a", ""))

    # Bugs caught: 0, False positives: 0
    def test_a_branch_forgejo_kept_for_another_pr_is_not_reported_as_deleted(self):
        api = FakeForgejo()  # Forgejo answers the merge with 200 and without a word about the branch
        api.branches = ["feat/a"]
        self.assertEqual(self.merge(api), ("merged #7 (squash) into main; feat/a is still there", ""))

    # Bugs caught: 0, False positives: 0
    def test_a_deletion_on_github_that_timed_out_but_worked_counts_as_deleted(self):
        api = FakeGitHub()
        api.branches, api.delete_error = ["feat/a"], p.Fail("timed out")
        self.assertEqual(self.merge(api), ("merged #7 (squash) into main; deleted feat/a", ""))

    # Bugs caught: 0, False positives: 0
    def test_an_unknown_outcome_is_reported_as_unknown(self):
        for api in (FakeGitHub(), FakeForgejo()):
            with self.subTest(forge=api.kind):
                api.branches, api.delete_error = ["feat/a"], p.Fail("timed out")
                real = api.get

                def get(path):
                    # GitHub's branch is looked at before the deletion too, and that works here.
                    asked = api.kind == "forgejo" or any("DELETE" in call for call in api.merged)
                    if path.endswith("/branches/feat/a") and asked:
                        raise p.Fail("timed out")
                    return real(path)
                with unittest.mock.patch.object(api, "get", get):
                    line, err = self.merge(api)
                self.assertEqual(line, "merged #7 (squash) into main; feat/a may still be there")
                self.assertIn("timed out", err)


class Status(unittest.TestCase):
    # Bugs caught: 1, False positives: 0
    def test_exit_code_reports_the_gate_and_lists_stacked_prs(self):
        child = pr(8, head="c" * 40, head_ref="feat/b", base_ref="feat/a")
        api = FakeApi([pr(), child], reviews={7: [review(1, OLD, "2026-11-28T21:00:00Z")]})
        rc, out = run(p.cmd_status, api, pr=7, json=False)
        self.assertEqual(rc, 1)
        self.assertIn("NOT MET", out)
        self.assertIn("stacked on it: #8", out)


class Ci(unittest.TestCase):
    """CI is always shown, but only checks the base branch requires can stop a merge. Runs on both real clients."""

    def clients(self, checks, required, cfg=None):
        """Both forges with the same check results; results are GitHub's, lower-cased for Forgejo."""
        yield FakeGitHub(checks, rules=[(n, FakeGitHub.ACTIONS) for n in required], cfg=cfg)
        yield FakeGitHub(checks, classic=required, cfg=cfg)
        forgejo = [(n, "pending" if r in ("queued", "in_progress") else r.lower()) for n, r in checks]
        yield FakeForgejo(forgejo, list(required) or None, cfg=cfg)

    def each(self, *args, **kw):
        for i, api in enumerate(self.clients(*args, **kw)):
            with self.subTest(forge=api.kind, i=i):
                yield api

    # Bugs caught: 0, False positives: 0
    def test_a_required_check_that_failed_is_running_or_never_started_blocks_the_merge(self):
        for checks, state in (([("lint", "SUCCESS"), ("test", "FAILURE")], "failed"),
                              ([("lint", "SUCCESS"), ("test", "in_progress")], "pending"),
                              ([("lint", "SUCCESS")], "not reported"), ([], "not reported")):
            for api in self.each(checks, ["test"]):
                rc, out = run(p.cmd_merge, api, **merge_args(force=True))  # --force is about the review, not CI
                self.assertEqual((rc, api.merged), (1, []))
                self.assertRegex(out, rf"REFUSED: .*test \({state}\)")
                self.assertNotIn("NOTICE", out)  # that's for a merge that goes ahead

    # Bugs caught: 0, False positives: 0
    def test_an_optional_check_that_failed_or_is_running_is_shown_but_does_not_block(self):
        checks = [("test", "SUCCESS"), ("gui", "FAILURE"), ("package", "queued")]
        for required in (["test"], []):
            for api in self.each(checks, required):
                rc, out = run(p.cmd_merge, api, **merge_args())
                self.assertEqual(rc, 0)
                self.assertTrue(api.merged)
                self.assertIn("NOTICE: CI: 1 failed, 1 pending, 1 passed", out)
                self.assertIn("failed: gui (not required)", out)
                self.assertIn("pending: package (not required)", out)

    # Bugs caught: 0, False positives: 0
    def test_passed_required_checks_merge_without_a_notice(self):
        for api in self.each([("test", "SUCCESS"), ("docs", "SKIPPED")], ["test", "docs"]):
            rc, out = run(p.cmd_merge, api, **merge_args())
            self.assertEqual(rc, 0)
            self.assertNotIn("NOTICE", out)

    # Bugs caught: 0, False positives: 0
    def test_a_repo_without_required_checks_merges_with_a_notice(self):
        for checks in ([], [("test", "SUCCESS")]):
            for api in self.each(checks, []):
                rc, out = run(p.cmd_merge, api, **merge_args())
                self.assertEqual(rc, 0)
                self.assertRegex(out, "NOTICE: .*main requires no checks")

    # Bugs caught: 0, False positives: 0
    def test_the_override_and_the_ignore_list_let_a_required_check_through(self):
        ignoring = p.merge_dicts(p.DEFAULTS, {"reviewer": MARKED, "repos": {"owner/repo": {"ignore_checks": ["test (*)"]}}})
        checks = [("test (linux)", "FAILURE")]
        for api in self.each(checks, ["test (linux)"]):
            rc, out = run(p.cmd_merge, api, **merge_args(ignore_ci=True))
            self.assertEqual(rc, 0)
            self.assertIn("NOTICE: --ignore-ci", out)
        for api in self.each(checks, ["test (linux)"], cfg=ignoring):
            rc, out = run(p.cmd_merge, api, **merge_args())
            self.assertEqual(rc, 0)
            self.assertIn("failed: test (linux) (ignored in the config)", out)

    # Bugs caught: 0, False positives: 0
    def test_status_shows_ci_without_changing_the_review_gate(self):
        for api in self.each([("test", "FAILURE"), ("package", "in_progress")], ["test"]):
            rc, out = run(p.cmd_status, api, pr=7, json=False)
            self.assertEqual(rc, 0)
            self.assertIn("CI: 1 failed, 1 pending; main requires test", out)
            self.assertIn("failed: test (required)", out)
            blocked = [c["name"] for c in json.loads(run(p.cmd_status, api, pr=7, json=True)[1])["ci"]["checks"] if c["blocks"]]
            self.assertEqual(blocked, ["test"])

    # Bugs caught: 0, False positives: 0
    def test_unreadable_required_checks_refuse_the_merge_but_not_the_status(self):
        api = FakeGitHub([("test", "SUCCESS")], rules=p.Fail("gh api: HTTP 502"))
        with contextlib.redirect_stderr(io.StringIO()):
            rc, out = run(p.cmd_merge, api, **merge_args())
            self.assertEqual((rc, api.merged), (1, []))
            self.assertRegex(out, "REFUSED: couldn't read which checks main requires")
            self.assertEqual(run(p.cmd_status, api, pr=7, json=False)[0], 0)
            self.assertEqual(run(p.cmd_merge, api, **merge_args(ignore_ci=True))[0], 0)

    # Bugs caught: 0, False positives: 0
    def test_github_private_repo_on_the_free_plan_has_no_rulesets(self):
        upgrade = p.Fail("gh api x: gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)")
        self.assertEqual(FakeGitHub(rules=upgrade).required_checks("main"), [])

    # Bugs caught: 0, False positives: 0
    def test_github_rerun_replaces_a_result_but_another_workflow_does_not(self):
        rerun = FakeGitHub([("test", "FAILURE"), ("test", "SUCCESS")])
        self.assertEqual([c["state"] for c in rerun.checks(HEAD)], ["passed"])
        other = FakeGitHub([("test", "FAILURE", "Nightly"), ("test", "SUCCESS", "CI")], rules=[("test", None)])
        self.assertEqual(sorted(c["state"] for c in other.checks(HEAD)), ["failed", "passed"])
        self.assertEqual(run(p.cmd_merge, other, **merge_args())[0], 1)

    # Bugs caught: 0, False positives: 0
    def test_github_cancelled_duplicate_run_does_not_hide_the_other_result(self):
        # Two runs of one workflow start in the same second and one is cancelled; either can have the newer id.
        for results, want in ((["CANCELLED", "SUCCESS"], "passed"), (["SUCCESS", "CANCELLED"], "passed"),
                              (["in_progress", "CANCELLED"], "pending"), (["FAILURE", "CANCELLED"], "failed"),
                              (["CANCELLED"], "failed")):
            with self.subTest(results=results):
                api = FakeGitHub([("test", r) for r in results], rules=[("test", FakeGitHub.ACTIONS)])
                self.assertEqual([c["state"] for c in api.checks(HEAD)], [want])
                self.assertEqual(run(p.cmd_merge, api, **merge_args())[0], 0 if want == "passed" else 1)
        for push, want in (("CANCELLED", ["passed"]), ("FAILURE", ["failed", "passed"])):  # the branch's push and its PR
            api = FakeGitHub([("test", push, "CI", "push"), ("test", "SUCCESS", "CI", "pull_request")])
            self.assertEqual(sorted(c["state"] for c in api.checks(HEAD)), want)

    # Bugs caught: 0, False positives: 0
    def test_github_required_check_must_come_from_the_required_app(self):
        api = FakeGitHub([("test", "SUCCESS")], rules=[("test", 999)])
        rc, out = run(p.cmd_merge, api, **merge_args())
        self.assertEqual(rc, 1)
        self.assertIn("test (not reported)", out)

    # Bugs caught: 0, False positives: 0
    def test_github_required_names_are_literal_and_a_commit_status_can_meet_them(self):
        api = FakeGitHub([("build 3", "SUCCESS")], rules=[("build [3.12]", None)])
        self.assertEqual(run(p.cmd_merge, api, **merge_args())[0], 1)
        api.nodes.append({"__typename": "StatusContext", "context": "build [3.12]", "state": "PENDING"})
        self.assertIn("build [3.12] (pending)", run(p.cmd_merge, api, **merge_args())[1])
        api.nodes[-1]["state"] = "SUCCESS"
        self.assertEqual(run(p.cmd_merge, api, **merge_args())[0], 0)

    # Bugs caught: 0, False positives: 0
    def test_unreadable_checks_block_only_where_checks_are_required(self):
        for required, want in ((["test"], 1), ([], 0)):
            for api in self.each([], required):
                with unittest.mock.patch.object(api, "checks", side_effect=p.Fail("HTTP 502")), \
                        contextlib.redirect_stderr(io.StringIO()):
                    rc, out = run(p.cmd_merge, api, **merge_args())
                self.assertEqual(rc, want)
                self.assertIn("the checks couldn't be read", out)

    # Bugs caught: 0, False positives: 0
    def test_forgejo_required_names_are_globs_and_none_named_means_every_check(self):
        many = [(f"CI / unit {i} (push)", "success") for i in range(50)]
        for required, extra, want in ((["CI / *"], ("CI / gui (push)", "failure"), 1),
                                      (["CI / unit*"], ("CI / gui (push)", "failure"), 0),
                                      ([], ("CI / gui (push)", "warning"), 1), ([], ("CI / gui (push)", "success"), 0)):
            with self.subTest(required=required, extra=extra):
                api = FakeForgejo([*many, extra], required)
                rc, out = run(p.cmd_merge, api, **merge_args())
                self.assertEqual(rc, want, out)
        self.assertEqual(run(p.cmd_merge, FakeForgejo([], []), **merge_args())[0], 1)


class LocalTimes(unittest.TestCase):
    """Printed times are in the machine's time zone with AM/PM, not the forge's UTC stamps."""

    def setUp(self):
        self.old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/Los_Angeles"
        time.tzset()

    def tearDown(self):
        if self.old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self.old_tz
        time.tzset()

    # Bugs caught: 0, False positives: 0
    def test_status_and_review_print_local_12_hour_times(self):
        api = FakeApi([pr()], reviews={7: [review(1, HEAD, "2026-12-06T20:35:48Z")]})
        _, out = run(p.cmd_status, api, pr=7, json=False)
        self.assertIn("latest Dec 6, 2026 12:35 PM PST covers", out)
        _, out = run(p.cmd_review, api, pr=7, all=False, full=False, max_chars=None, out=None)
        self.assertIn("at Dec 6, 2026 12:35 PM PST on", out)
        self.assertNotIn("20:35", out)

    # Bugs caught: 0, False positives: 0
    def test_local_time_handles_dst_midnight_and_fallbacks(self):
        self.assertEqual(p.local_time("2026-07-04T00:05:00+00:00"), "Jul 3, 2026 5:05 PM PDT")
        self.assertEqual(p.local_time("2026-12-07T08:05:00Z"), "Dec 7, 2026 12:05 AM PST")
        self.assertEqual(p.local_time("garbage"), "garbage")
        self.assertEqual(p.local_time(""), "?")


class Normalize(unittest.TestCase):
    def raw(self, head_repo, base_repo="owner/repo"):
        return {"number": 1, "head": {"sha": HEAD, "ref": "main", "repo": head_repo and {"full_name": head_repo}},
                "base": {"ref": "dev", "repo": {"full_name": base_repo}}}

    # Bugs caught: 0, False positives: 0
    def test_only_a_branch_of_this_repo_counts_as_same_repo(self):
        self.assertTrue(p.norm_pr(self.raw("owner/repo"))["same_repo"])
        self.assertFalse(p.norm_pr(self.raw("someone/repo"))["same_repo"])
        self.assertFalse(p.norm_pr(self.raw(None))["same_repo"])  # the fork was deleted

    # Bugs caught: 0, False positives: 0
    def test_draft_reviews_and_review_requests_are_not_reviews(self):
        api = FakeApi([pr()])
        api.list = lambda path: [
            {"id": 1, "state": "PENDING", "commit_id": HEAD, "body": "", "user": {"login": "owner"}},
            {"id": 2, "state": "REQUEST_REVIEW", "commit_id": HEAD, "body": "", "user": {"login": "owner"}},
            {"id": 3, "state": "COMMENTED", "commit_id": HEAD, "body": "ok", "user": {"login": "bot"}},
        ]
        self.assertEqual([r["id"] for r in p.Api.reviews(api, 7)], [3])


class Errors(unittest.TestCase):
    """Both clients say which errors waiting can't fix, from what `gh` prints and what Forgejo answers."""

    def gh(self, stderr, returncode=1, stdout=""):
        done = subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)
        api = p.GitHub("owner/repo", "github.com", p.DEFAULTS)
        with unittest.mock.patch.object(p.subprocess, "run", return_value=done), self.assertRaises(p.Fail) as caught:
            api.pr(7)
        return caught.exception

    # Bugs caught: 0, False positives: 0
    def test_github_errors(self):
        for stderr, code, http, permanent in (
                ("gh: Not Found (HTTP 404)", 1, 404, True),
                ("gh: Bad credentials (HTTP 401)\nTry authenticating with:  gh auth login", 1, 401, True),
                ("To get started with GitHub CLI, please run:  gh auth login", 4, None, True),
                ("gh: API rate limit exceeded for user ID 1. (HTTP 403)", 1, 403, False),
                ("gh: Server Error (HTTP 502)", 1, 502, False),
                ("error connecting to api.github.com", 1, None, False)):
            e = self.gh(stderr, code)
            self.assertEqual((e.http, e.permanent), (http, permanent), stderr)

    # Bugs caught: 0, False positives: 0
    def test_github_error_without_a_message_keeps_its_status_and_answer(self):
        # An answer about a stack merge has its message further in, so gh prints only the status.
        body = '{"status":"failed","details":{"message":"Pull request is closed."}}'
        e = self.gh("gh: HTTP 400", stdout=body)
        self.assertEqual((e.http, e.answer), (400, json.loads(body)))
        self.assertIsNone(self.gh("gh: Bad Gateway (HTTP 502)", stdout="<html>").answer)

    # Bugs caught: 0, False positives: 0
    def test_forgejo_errors(self):
        api = p.Forgejo("owner/repo", "forge.test", p.DEFAULTS)
        api.token = "t"
        answer = lambda code: urllib.error.HTTPError("https://forge.test", code, "", {}, io.BytesIO(b"{}"))
        for error, http, permanent in ((answer(404), 404, True), (answer(401), 401, True), (answer(500), 500, False),
                                       (urllib.error.URLError("refused"), None, False), (TimeoutError(), None, False)):
            if http:
                self.addCleanup(error.close)
            with unittest.mock.patch.object(p.urllib.request, "urlopen", side_effect=error), \
                    self.assertRaises(p.Fail) as caught:
                api.pr(7)
            self.assertEqual((caught.exception.http, caught.exception.permanent), (http, permanent), error)
        api.token = ""
        with self.assertRaises(p.Fail) as caught:
            api.pr(7)
        self.assertTrue(caught.exception.permanent)

    # Bugs caught: 0, False positives: 0
    def test_a_forgejo_connection_error_without_a_text_names_its_type(self):
        api = p.Forgejo("owner/repo", "forge.test", p.DEFAULTS)
        api.token = "t"
        for error, reason in ((ConnectionResetError(), "ConnectionResetError"),
                              (http.client.BadStatusLine("\r\n"), "BadStatusLine"),
                              (urllib.error.URLError(TimeoutError()), "TimeoutError"),
                              (TimeoutError("timed out"), "timed out"), (urllib.error.URLError("refused"), "refused")):
            with self.subTest(error=error), self.assertRaisesRegex(p.Fail, f"pulls/7: {reason}"), \
                    unittest.mock.patch.object(p.urllib.request, "urlopen", side_effect=error):
                api.pr(7)

    # Bugs caught: 0, False positives: 0
    def test_forgejo_error_whose_text_breaks_off_keeps_its_status(self):
        api = p.Forgejo("owner/repo", "forge.test", p.DEFAULTS)
        api.token = "t"
        for broken in (http.client.IncompleteRead(b"Bad Gate", 7), TimeoutError("timed out"), ConnectionResetError()):
            error = urllib.error.HTTPError("https://forge.test", 502, "", {}, io.BytesIO())
            self.addCleanup(error.close)
            with self.subTest(broken=broken):
                with unittest.mock.patch.object(error, "read", side_effect=broken), \
                        unittest.mock.patch.object(p.urllib.request, "urlopen", side_effect=error), \
                        self.assertRaisesRegex(p.Fail, f"HTTP 502 .*{type(broken).__name__}") as caught:
                    api.pr(7)
                self.assertEqual((caught.exception.http, caught.exception.permanent), (502, False))


class Commands(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_wait_returns_the_review_of_the_head_or_reports_a_closed_pr(self):
        api = FakeApi([pr()], reviews={7: [review(1, OLD, "2026-11-28T20:00:00Z", body="old marker local-autoreviewer job=1 sha=" + OLD),
                                            review(2, HEAD, "2026-11-28T21:00:00Z")]})
        rc, out = run(p.cmd_wait, api, pr=7, timeout=0, interval=1, full=True)
        self.assertEqual(rc, 0)
        self.assertIn("--- review 2 ", out)
        api.prs[7] = pr(state="closed", merged=True)
        self.assertEqual(run(p.cmd_wait, api, pr=7, timeout=0, interval=1, full=True)[0], 4)

    # Bugs caught: 0, False positives: 0
    def test_wait_times_out_without_a_review_of_the_head(self):
        api = FakeApi([pr()], reviews={7: [review(1, OLD, "2026-11-28T20:00:00Z")]})
        rc, out = run(p.cmd_wait, api, pr=7, timeout=0, interval=1, full=False)
        self.assertEqual(rc, 3)
        self.assertIn("TIMEOUT", out)

    # Bugs caught: 0, False positives: 0
    def test_wait_stops_at_once_on_an_error_that_waiting_cannot_fix(self):
        for error in (p.Fail("Not Found", http=404), p.Fail("Bad credentials", http=401), p.Fail("no token", permanent=True)):
            api = FakeApi([pr()])
            with unittest.mock.patch.object(api, "pr", side_effect=error) as looked, self.assertRaises(p.Fail):
                run(p.cmd_wait, api, pr=7, timeout=0, interval=1, full=False)
            self.assertEqual(looked.call_count, 1)

    # Bugs caught: 0, False positives: 0
    def test_wait_outlives_a_transient_error(self):
        api = FakeApi([pr()], reviews={7: [review(1, HEAD, "2026-11-28T21:00:00Z")]})
        errors = [p.Fail("HTTP 502", http=502), p.Fail("rate limited", http=403), p.Fail("timed out"), pr()]
        with unittest.mock.patch.object(api, "pr", side_effect=errors), unittest.mock.patch.object(p.time, "sleep"), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run(p.cmd_wait, api, pr=7, timeout=60, interval=1, full=False)[0], 0)

    # Bugs caught: 0, False positives: 0
    def test_review_out_creates_missing_directories(self):
        api = FakeApi([pr()], reviews={7: [review(1, HEAD, "2026-11-28T21:00:00Z")]})
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "factory/reviews/pr7-1.md"
            rc, _ = run(p.cmd_review, api, pr=7, all=False, full=False, max_chars=None, out=str(out))
            self.assertEqual(rc, 0)
            self.assertIn("findings", out.read_text())

    # Bugs caught: 0, False positives: 0
    def test_commands_that_judge_reviews_warn_when_there_is_no_config_file(self):
        api = FakeApi([pr()], reviews={7: [review(1, HEAD, "2026-11-28T21:00:00Z", commit=HEAD)]}, cfg=p.DEFAULTS)
        with tempfile.TemporaryDirectory() as d:
            config = Path(d) / "config.toml"
            for argv in (["status", "7", "--json"], ["wait", "7", "--timeout", "0"], ["merge", "7", "--dry-run"]):
                for exists in (False, True):
                    with self.subTest(argv=argv, exists=exists):
                        config.write_text("") if exists else config.unlink(missing_ok=True)
                        out, err = io.StringIO(), io.StringIO()
                        with unittest.mock.patch.dict(os.environ, PR_REVIEW_LOOP_CONFIG=str(config), XDG_CONFIG_HOME=d), \
                                unittest.mock.patch.object(p, "detect", return_value=api), \
                                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                            self.assertEqual(p.main(argv), 0)
                        self.assertEqual(str(config) in err.getvalue(), not exists)
                        self.assertNotIn(str(config), out.getvalue())  # stdout is for the result, which may be JSON

    # Bugs caught: 0, False positives: 0
    def test_one_shot_watch_fails_loudly_but_reports_new_events_once(self):
        api = FakeApi([pr()], reviews={7: [review(1, HEAD, "2026-11-28T21:00:00Z")]},
                      comments={7: [comment(5, "2026-11-28T21:05:00Z", "Review feedback")]})
        with tempfile.TemporaryDirectory() as d:
            state = os.path.join(d, "seen")
            rc, out = run(p.cmd_watch, api, every=None, state=state)
            self.assertEqual(rc, 0)
            self.assertIn("review 1 by owner COMMENT on 1e3d0a99f4 (head)", out)
            self.assertIn("comment 5", out)
            self.assertEqual(run(p.cmd_watch, api, every=None, state=state)[1], "")

            def broken():
                raise p.Fail("HTTP 401")
            api.open_prs = broken
            with self.assertRaises(p.Fail):
                run(p.cmd_watch, api, every=None, state=state)


class LocalReviews(unittest.TestCase):
    """Reviews of local-autoreviewer, which its client saves in the repository instead of posting them."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.repo = self.home / "checkout"
        for args in (["init", "-q", self.repo], ["-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                                "commit", "-q", "--allow-empty", "-m", "x"],
                     ["-C", self.repo, "worktree", "add", "-q", "-b", "other", self.home / "worktree"]):
            subprocess.run(["git", *args], check=True, capture_output=True)
        env = unittest.mock.patch.dict(os.environ, XDG_CONFIG_HOME=str(self.home),
                                       PR_REVIEW_LOOP_CONFIG=str(self.home / "config.toml"))
        env.start()
        self.addCleanup(env.stop)

    def connect(self):
        (self.home / "local-autoreviewer").mkdir()
        (self.home / "local-autoreviewer/client.toml").write_text("")

    def save(self, number, sha=HEAD, **changes):
        folder = self.repo / ".git/local-autoreviewer" / str(number)
        folder.mkdir(parents=True)
        (folder / "review.json").write_text(json.dumps({
            "id": number, "repo": "forge.test/owner/repo", "branch": "feat/a", "sha": sha, "state": "done",
            "reviewer": "codex", "finished_at": 1798189983.07 + number, **changes}))
        (folder / "review.md").write_text(f"# Review {number}\n")

    def api(self, host="forge.test", **kw):
        api = FakeApi([pr(**kw)], cfg=p.load_config())
        api.host = host
        api.checkout = str(self.home / "worktree")  # the reviews are the same in every worktree
        return api

    # Bugs caught: 0, False positives: 0
    def test_a_connected_machine_uses_them_whatever_is_set_for_a_reviewer_that_posts(self):
        config = self.home / "config.toml"
        config.write_text("[reviewer]\nmatch = 'bot'\nwants_feedback = true\nmax_rounds = 3\n")
        self.assertEqual(p.load_config()["reviewer"]["kind"], p.FORGE)
        self.connect()
        found = p.load_config()["reviewer"]
        self.assertEqual((found["kind"], found["match"], found["wants_feedback"], found["max_rounds"]),
                         (p.LOCAL, "", False, 3))
        config.write_text("[reviewer]\nkind = 'forge'\nmatch = 'bot'\n")
        self.assertEqual((p.load_config()["reviewer"]["kind"], p.load_config()["reviewer"]["match"]), (p.FORGE, "bot"))
        config.write_text("[reviewer]\nkind = 'other'\n")
        with self.assertRaisesRegex(p.Fail, "reviewer.kind"):
            p.load_config()

    # Bugs caught: 0, False positives: 0
    def test_only_a_finished_review_of_the_head_lets_a_pr_merge(self):
        self.connect()
        args = merge_args()
        self.save(1, OLD)
        rc, out = run(p.cmd_merge, self.api(), **args)
        self.assertEqual(rc, 1)
        self.assertIn("run `local-autoreviewer review`", out)
        self.save(2, HEAD, state="failed")
        self.assertEqual(run(p.cmd_merge, self.api(), **args)[0], 1)
        self.save(3, HEAD)
        api = self.api()
        self.assertEqual(run(p.cmd_merge, api, **args)[0], 0)  # without a reply on the PR
        self.assertIn(("merge", 7, HEAD, "squash", True), api.calls)

    # Bugs caught: 0, False positives: 0
    def test_status_and_review_show_those_of_the_branch_and_skip_others(self):
        self.connect()
        self.save(1, OLD)
        self.save(2, HEAD)
        self.save(3, "c" * 40, repo="forge.test/owner/another")
        self.save(4, "d" * 40, branch="feat/b")
        self.save(5, HEAD, finished_at="yesterday")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rc, out = run(p.cmd_status, self.api(), pr=7, json=False)
            self.assertEqual(rc, 0)
            self.assertIn("reviews: 2, latest (2 by codex)", out)
            rc, out = run(p.cmd_review, self.api(), pr=7, all=True, full=False, max_chars=None, out=None)
        self.assertEqual([line for line in out.splitlines() if line.startswith("#")], ["# Review 1", "# Review 2"])
        self.assertIn("5/review.json", err.getvalue())

    # Bugs caught: 0, False positives: 0
    def test_which_reviews_belong_to_a_pr(self):
        self.connect()
        self.save(1, HEAD, branch="another-name")
        self.save(2, OLD, repo="Owner/Repo")  # how the client writes a repo on github.com
        self.save(3, OLD)
        for host, same_repo, expected in (("github.com", True, [1, 2]), ("forge.test", True, [1, 3]),
                                          ("forge.test", False, [1])):  # a fork's branch only has the same name
            with self.subTest(host=host, same_repo=same_repo):
                api = self.api(host, same_repo=same_repo)
                self.assertEqual(sorted(r["id"] for r in p.saved_reviews(api, api.pr(7))), expected)

    # Bugs caught: 0, False positives: 0
    def test_wait_says_what_to_run_instead(self):
        self.connect()
        with self.assertRaisesRegex(p.Fail, "local-autoreviewer review"):
            run(p.cmd_wait, self.api(), pr=7, timeout=0, interval=1, full=False)


if __name__ == "__main__":
    unittest.main()
