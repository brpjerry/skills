"""Tests for global/pr-review-loop/scripts/prloop.py. Stdlib only, no network: the forge is faked."""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import time
import unittest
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
            "mergeable": True, "head_sha": head, "head_ref": head_ref, "base_ref": base_ref, "same_repo": True, **kw}


class FakeApi(p.Api):
    kind = "fake"

    def __init__(self, prs, reviews=None, comments=None, cfg=None):
        super().__init__("owner/repo", "forge.test", cfg or p.merge_dicts(p.DEFAULTS, {"reviewer": MARKED}))
        self.prs = {x["number"]: x for x in prs}
        self._reviews, self._comments, self.calls = reviews or {}, comments or {}, []

    def pr(self, n):
        return self.prs[n]

    def open_prs(self):
        return [x for x in self.prs.values() if x["state"] == "open"]

    def reviews(self, n):
        return self._reviews.get(n, [])

    def comments(self, n):
        return self._comments.get(n, [])

    def retarget(self, n, base):
        self.calls.append(("retarget", n, base))

    def merge(self, pr, method, delete_branch):
        self.calls.append(("merge", pr["number"], pr["head_sha"], method, delete_branch))
        if getattr(self, "merge_error", None):
            raise p.Fail(self.merge_error)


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


class Merge(unittest.TestCase):
    def reviewed(self, n=7):
        return {n: [review(1, HEAD, "2026-11-28T21:00:00Z")]}

    def answered(self, n=7):
        return {n: [comment(20, "2026-11-28T21:05:00Z", "From: X\n\n**Review feedback**\n1. Useful, fixed.")]}

    def args(self, **kw):
        return {"pr": 7, "force": False, "method": None, "keep_branch": False, "dry_run": False, "remote": "origin", **kw}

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
        api.merge_error = "Head branch was modified"
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(p.Fail):
            p.cmd_merge(api, argparse.Namespace(**self.args()))
        self.assertEqual(api.calls, [("retarget", 8, "main"), ("merge", 7, HEAD, "squash", True),
                                     ("retarget", 8, "feat/a")])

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


class Status(unittest.TestCase):
    # Bugs caught: 1, False positives: 0
    def test_exit_code_reports_the_gate_and_lists_stacked_prs(self):
        child = pr(8, head="c" * 40, head_ref="feat/b", base_ref="feat/a")
        api = FakeApi([pr(), child], reviews={7: [review(1, OLD, "2026-11-28T21:00:00Z")]})
        rc, out = run(p.cmd_status, api, pr=7, json=False)
        self.assertEqual(rc, 1)
        self.assertIn("NOT MET", out)
        self.assertIn("stacked on it: #8", out)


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
    def test_review_out_creates_missing_directories(self):
        api = FakeApi([pr()], reviews={7: [review(1, HEAD, "2026-11-28T21:00:00Z")]})
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "factory/reviews/pr7-1.md"
            rc, _ = run(p.cmd_review, api, pr=7, all=False, full=False, max_chars=None, out=str(out))
            self.assertEqual(rc, 0)
            self.assertIn("findings", out.read_text())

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


if __name__ == "__main__":
    unittest.main()
