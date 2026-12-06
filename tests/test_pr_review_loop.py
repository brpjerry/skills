"""Tests for global/pr-review-loop/scripts/prloop.py. Stdlib only, no network: the forge is faked."""
import argparse
import contextlib
import importlib.util
import io
import json
import tempfile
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

    def args(self, **kw):
        return {"pr": 7, "force": False, "method": None, "keep_branch": False, "dry_run": False, **kw}

    # Bugs caught: 0, False positives: 0
    def test_stacked_children_are_retargeted_before_the_parent_merges(self):
        child = pr(8, head="c" * 40, head_ref="feat/b", base_ref="feat/a", draft=True)
        other = pr(9, head="d" * 40, head_ref="feat/c", base_ref="main")
        api = FakeApi([pr(), child, other], reviews=self.reviewed())
        rc, out = run(p.cmd_merge, api, **self.args())
        self.assertEqual(rc, 0)
        self.assertEqual(api.calls, [("retarget", 8, "main"), ("merge", 7, HEAD, "squash", True)])
        self.assertIn(f"git rebase --onto origin/main {HEAD} feat/b", out)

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

    # Bugs caught: 0, False positives: 0
    def test_dry_run_changes_nothing_and_repo_override_picks_the_method(self):
        cfg = p.merge_dicts(p.DEFAULTS, {"reviewer": MARKED, "repos": {"owner/repo": {"merge_method": "merge"}}})
        api = FakeApi([pr()], reviews=self.reviewed(), cfg=cfg)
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


if __name__ == "__main__":
    unittest.main()
