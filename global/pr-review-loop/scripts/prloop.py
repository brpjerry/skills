#!/usr/bin/env python3
"""prloop: pull request state, the automatic-review gate, and stack-aware merges on GitHub and Forgejo.

Commands (run inside a checkout, or pass -C; --repo if its remote isn't the PR's repo):
  doctor                 show the detected forge, repo, config and whether the API answers
  status <pr>            head, draft/mergeable, CI, reviews and whether one covers the head; exit 0 when it does
  wait <pr>              poll until a review covers the current head, then print it (exit 3 on timeout)
  review <pr>            print the latest review (trimmed), or every review with --all
  watch                  print new reviews and comments on open PRs (once, or every N seconds with --every)
  merge <pr>             gate check (review and required CI checks), retarget PRs stacked on it, merge, delete its branch;
                         in a GitHub stack: check it and every open PR below it, and merge them together

Reviews come from local-autoreviewer on a machine that is connected to its server: it saves them in the repository, and
nothing about them is on the forge. Otherwise they are the ones that a reviewer posts on the PR.

Exit codes: 0 ok, 1 gate not met or merge refused, 2 usage/config/API error, 3 timeout, 4 PR not open.
Machine settings: ~/.config/pr-review-loop/config.toml (see config.example.toml next to this script).
Standard library only; GitHub calls go through `gh api`, Forgejo calls use the token `fj` stored, or an env var.
"""
import argparse
import http.client
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path

LOCAL, FORGE = "local-autoreviewer", "forge"  # where reviews come from
DEFAULTS = {
    "reviewer": {
        "kind": "auto",         # LOCAL, FORGE, or auto: LOCAL where its client is connected to a server
        "match": "",            # regex a review body must match to count as the reviewer's; empty: every review
        "sha_pattern": "",      # regex with group `sha` naming the reviewed commit; empty: the review's commit_id
        "feedback_marker": "Review feedback",
        "wants_feedback": False,
        "trim": [],
        "timeout_minutes": 75,
        "max_rounds": 10,
        "poll_seconds": 45,
    },
    "posting": {"first_line": ""},
    "merge": {"method": "squash", "delete_branch": True},
    "github": {"hosts": ["github.com"]},
    "forgejo": {"hosts": {}},
    "repos": {},
}
UNSUBMITTED = {"PENDING", "REQUEST_REVIEW"}  # a draft review (GitHub, Forgejo) or a review request (Forgejo)
# Check results that count as passed, as both forges count them for a required check, and those still to come.
# Anything else (failure, error, cancelled, timed_out, action_required, Forgejo's warning, ...) is failed.
PASSED = {"success", "neutral", "skipped"}
PENDING = {"pending", "expected"}
# Every check run and commit status of a commit, with what tells a rerun from another workflow's check of the same name.
CHECKS_QUERY = """
query($owner: String!, $name: String!, $sha: GitObjectID!, $endCursor: String) {
  repository(owner: $owner, name: $name) { object(oid: $sha) { ... on Commit { statusCheckRollup {
    contexts(first: 100, after: $endCursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        __typename
        ... on CheckRun { databaseId name status conclusion
                          checkSuite { app { databaseId } workflowRun { event workflow { name } } } }
        ... on StatusContext { context state }
      }
    }
  } } } }
}"""
# Seconds before each look at a PR whose merge call got no clear answer: the forge may still be working on it.
MERGE_RECHECKS = (0, 5, 10, 15)
# Seconds between two looks at a merge GitHub runs in the background, and how long to keep looking.
STACK_POLL, STACK_TIMEOUT = 4, 600
FJ_KEYS = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "forgejo-cli/keys.json"


class Fail(Exception):
    """An error for the user. http is the status the forge answered with, None if there was no answer.

    permanent: trying again can't help (nothing there, login refused, no token).
    answer: what the forge sent along with the error, None if that wasn't JSON.
    """

    def __init__(self, msg, code=2, http=None, permanent=False, answer=None):
        super().__init__(msg)
        self.code, self.http, self.answer = code, http, answer
        self.permanent = permanent or http in (401, 404)


def said(error):
    """The text of an error, or its type and arguments if the text is empty or blank."""
    return str(error).strip() or repr(error)


# ---------------------------------------------------------------- config and repo detection

def config_path():
    if p := os.environ.get("PR_REVIEW_LOOP_CONFIG"):
        return Path(p)
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "pr-review-loop/config.toml"


def merge_dicts(base, over):
    out = dict(base)
    for k, v in over.items():
        out[k] = merge_dicts(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_config(path=None):
    path = path or config_path()
    cfg = DEFAULTS
    if path.is_file():
        try:
            cfg = merge_dicts(DEFAULTS, tomllib.loads(path.read_text()))
        except tomllib.TOMLDecodeError as e:
            raise Fail(f"{path}: {e}")
    kind = cfg["reviewer"]["kind"]
    if kind == "auto":
        kind = LOCAL if client_config().is_file() else FORGE
    if kind not in (LOCAL, FORGE):
        raise Fail(f"{path}: reviewer.kind is auto, {LOCAL} or {FORGE}, not {kind!r}")
    # The other settings are about telling reviews on the forge apart and answering them there.
    forge_only = {key: DEFAULTS["reviewer"][key] for key in ("match", "sha_pattern", "wants_feedback", "trim")}
    return merge_dicts(cfg, {"reviewer": {"kind": kind, **(forge_only if kind == LOCAL else {})}})


def client_config():
    """The settings that local-autoreviewer's client writes when it connects this machine to a server."""
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "local-autoreviewer/client.toml"


def parse_remote(url):
    """(host, port, 'owner/name') from an https, ssh:// or scp-style git remote URL."""
    url = url.strip()
    m = re.match(r"^[\w.+-]+://(?:[^@/]+@)?([^/:]+)(?::(\d+))?/(.+?)(?:\.git)?/?$", url)
    if not m:
        m = re.match(r"^(?:[^@/]+@)?([^/:]+):(?!\d+/)()(.+?)(?:\.git)?/?$", url)
    if not m:
        raise Fail(f"can't parse remote URL {url!r}; pass --repo HOST/OWNER/NAME")
    host, port, path = m.group(1), m.group(2) or None, m.group(3)
    if path.count("/") != 1:
        raise Fail(f"remote {url!r} doesn't name owner/repo")
    return host, port, path


def fj_keys():
    try:
        return json.loads(FJ_KEYS.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def forgejo_host(host, port, cfg):
    """The configured or fj-known Forgejo host name for a remote's host[:port], else None."""
    hosts = cfg["forgejo"]["hosts"]
    keys = fj_keys()
    for cand in ([f"{host}:{port}"] if port else []) + [host]:
        if cand in hosts:
            return cand
        alias = keys.get("aliases", {}).get(cand)
        if alias:
            return alias
        if cand in keys.get("hosts", {}):
            return cand
    return None


def git(*args, cwd=None):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise Fail(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout.strip()


def detect(args, cfg):
    """Build the API client for --repo, or for the checkout's remote."""
    api = find_api(args, cfg)
    api.checkout = args.C
    return api


def find_api(args, cfg):
    if args.repo:
        parts = args.repo.split("/")
        if len(parts) == 2:
            host, port, slug = "github.com", None, args.repo
        elif len(parts) == 3:
            hp, slug = parts[0], "/".join(parts[1:])
            host, _, port = hp.partition(":")
            port = port or None
        else:
            raise Fail("--repo is OWNER/NAME (GitHub) or HOST/OWNER/NAME")
    else:
        host, port, slug = parse_remote(git("remote", "get-url", args.remote, cwd=args.C))
    if host in cfg["github"]["hosts"]:
        return GitHub(slug, host, cfg)
    fhost = forgejo_host(host, port, cfg)
    if fhost:
        return Forgejo(slug, fhost, cfg)
    raise Fail(f"{host} is neither a GitHub host nor a Forgejo host known to fj or the config "
               f"([forgejo.hosts.\"{host}\"] in {config_path()})")


# ---------------------------------------------------------------- forge clients (same REST shapes)

class Api:
    kind = "?"
    checkout = None  # the directory to look for saved reviews in, if not the current one

    def __init__(self, slug, host, cfg):
        self.slug, self.host, self.cfg = slug, host, cfg

    def repo_cfg(self):
        return self.cfg["repos"].get(self.slug, {})

    def get(self, path):
        raise NotImplementedError

    def list(self, path):
        raise NotImplementedError

    def send(self, method, path, body=None):
        raise NotImplementedError

    def merge(self, pr, method, delete_branch):
        """Merge a PR at the head that was checked. With delete_branch, returns what branch_gone() does, or why the
        branch was kept."""
        raise NotImplementedError

    def branch_gone(self, ref):
        """Whether a branch no longer exists; None if the forge won't say."""
        try:
            self.get(f"repos/{self.slug}/branches/{urllib.parse.quote(ref)}")
        except Fail as e:
            if e.http == 404:
                return True
            print(f"warning: couldn't look up {ref}: {e}", file=sys.stderr)
            return None
        return False

    def pr(self, n):
        return norm_pr(self.get(f"repos/{self.slug}/pulls/{n}"))

    def open_prs(self):
        return [norm_pr(p) for p in self.list(f"repos/{self.slug}/pulls?state=open")]

    def reviews(self, n):
        reviews = [norm_review(r) for r in self.list(f"repos/{self.slug}/pulls/{n}/reviews")]
        return [r for r in reviews if r["state"] not in UNSUBMITTED]

    def comments(self, n):
        return [norm_comment(c) for c in self.list(f"repos/{self.slug}/issues/{n}/comments")]

    def checks(self, sha):
        """The latest result of every check on a commit, as norm_check() dicts."""
        raise NotImplementedError

    def required_checks(self, base):
        """The checks a branch requires before a merge: {name, app}, plus glob when name is a pattern (Forgejo)."""
        raise NotImplementedError

    def retarget(self, n, base):
        self.send("PATCH", f"repos/{self.slug}/pulls/{n}", {"base": base})


class GitHub(Api):
    kind = "github"

    def _gh(self, args, body=None):
        if self.host != "github.com":
            args = ["--hostname", self.host, *args]
        try:
            r = subprocess.run(["gh", "api", *args], input=json.dumps(body) if body is not None else None,
                               capture_output=True, text=True, timeout=120,
                               env={**os.environ, "GH_PROMPT_DISABLED": "1"})
        except subprocess.TimeoutExpired:
            raise Fail(f"gh api {' '.join(args)}: timed out")
        if r.returncode:
            err = "\n".join(l for l in r.stderr.splitlines() if not l.startswith(("hint:", "  "))).strip()
            status = re.search(r"\(HTTP (\d{3})\)|^gh: HTTP (\d{3})$", err, re.M)  # the second when there is no message
            try:
                answer = json.loads(r.stdout)
            except json.JSONDecodeError:
                answer = None
            raise Fail(f"gh api {' '.join(args)}: {err or r.stdout.strip()}", answer=answer,
                       http=int(status[1] or status[2]) if status else None,
                       permanent=r.returncode == 4)  # gh's exit code for "not logged in"
        try:
            return json.loads(r.stdout) if r.stdout.strip() else None
        except json.JSONDecodeError:
            raise Fail(f"gh api {' '.join(args)}: response wasn't JSON")

    def get(self, path):
        return self._gh([path])

    def list(self, path):
        sep = "&" if "?" in path else "?"
        pages = self._gh(["--paginate", "--slurp", f"{path}{sep}per_page=100"])
        return [x for page in pages or [] for x in page]

    def send(self, method, path, body=None):
        return self._gh(["-X", method, path] + (["--input", "-"] if body is not None else []), body)

    def checks(self, sha):
        owner, name = self.slug.split("/")
        pages = self._gh(["graphql", "--paginate", "--slurp", "-f", f"query={CHECKS_QUERY}",
                          "-f", f"owner={owner}", "-f", f"name={name}", "-f", f"sha={sha}"])
        out, runs = [], {}
        for page in pages or []:
            rollup = (page["data"]["repository"]["object"] or {}).get("statusCheckRollup") or {}
            for c in rollup.get("contexts", {}).get("nodes", []):
                if c["__typename"] == "StatusContext":
                    out.append(norm_check(c["context"], c["state"]))
                    continue
                suite = c.get("checkSuite") or {}
                run = suite.get("workflowRun") or {}
                app = (suite.get("app") or {}).get("databaseId")
                key = c["name"], app, (run.get("workflow") or {}).get("name"), run.get("event")
                # The newest run counts, so a rerun replaces the earlier result; the same workflow run for another
                # event is a result of its own.
                rank = c["conclusion"] != "CANCELLED", c["databaseId"]
                if key not in runs or rank > runs[key][0]:
                    done = c["status"] == "COMPLETED"
                    runs[key] = rank, norm_check(c["name"], c["conclusion"] if done else "pending", app)
        # A cancelled run says nothing about the commit, so it counts only when the workflow has no other run of the
        # check: a push and its pull request, or two events a moment apart, can start two and cancel one.
        live = {key[:3] for key, (rank, _) in runs.items() if rank[0]}
        return out + [c for key, (rank, c) in runs.items() if rank[0] or key[:3] not in live]

    def required_checks(self, base):
        """From classic branch protection and from rulesets; both are readable without admin rights."""
        branch = urllib.parse.quote(base)
        classic = ((self.get(f"repos/{self.slug}/branches/{branch}") or {}).get("protection") or {}).get(
            "required_status_checks") or {}
        out = [{"name": c["context"], "app": c.get("app_id")} for c in classic.get("checks") or []]
        out += [{"name": n, "app": None} for n in classic.get("contexts") or [] if n not in {r["name"] for r in out}]
        try:
            rules = self.list(f"repos/{self.slug}/rules/branches/{branch}")
        except Fail as e:
            if "Upgrade to GitHub" not in str(e):  # a private repo on the free plan can't have rulesets
                raise
            rules = []
        for rule in rules:
            if rule["type"] == "required_status_checks":
                out += [{"name": c["context"], "app": c.get("integration_id")}
                        for c in rule["parameters"]["required_status_checks"]]
        # App id -1 is classic protection's "any app".
        out = [{**r, "app": r["app"] if (r["app"] or 0) > 0 else None} for r in out]
        return [r for i, r in enumerate(out) if r not in out[:i]]

    def merge(self, pr, method, delete_branch):
        self.send("PUT", f"repos/{self.slug}/pulls/{pr['number']}/merge",
                  {"merge_method": method, "sha": pr["head_sha"]})
        if not (delete_branch and pr["same_repo"]):
            return False
        try:
            others = [x for x in self.open_prs() if x["number"] != pr["number"]]
        except Fail as e:  # the merge happened, so this is only about the branch
            print(f"warning: {e}", file=sys.stderr)
            others = None
        return self.clean_up(pr, others)

    def tip(self, ref):
        """The newest commit of a branch, None if the branch is gone."""
        try:
            return self.get(f"repos/{self.slug}/branches/{urllib.parse.quote(ref)}")["commit"]["sha"]
        except Fail as e:
            if e.http == 404:
                return None
            raise

    def clean_up(self, pr, others):
        """Delete the branch of a merged PR, unless an open PR uses it (GitHub would close that PR with it) or it has
        commits from after the checks.

        others: the other open PRs in this repo, None if they couldn't be read. Returns what branch_gone() does, or why
        the branch was kept.
        """
        ref = pr["head_ref"]
        if others is None:
            print(f"warning: didn't delete {ref}: couldn't see whether an open PR uses it", file=sys.stderr)
            return None
        if users := [f"#{o['number']}" for o in others if ref == o["base_ref"] or o["same_repo"] and ref == o["head_ref"]]:
            return f"{', '.join(users)} uses it"
        try:
            tip = self.tip(ref)
        except Fail as e:
            print(f"warning: didn't delete {ref}: couldn't look at it: {e}", file=sys.stderr)
            return None
        if tip is None:  # the repo may auto-delete merged branches
            return True
        return self.delete_branch(ref) if tip == pr["head_sha"] else "it has commits that weren't merged"

    def delete_branch(self, ref):
        """Delete a merged branch; returns what branch_gone() does."""
        try:
            self.send("DELETE", f"repos/{self.slug}/git/refs/heads/{urllib.parse.quote(ref)}")
        except Fail as e:  # the merge happened; a leftover branch is only worth a warning
            if "Reference does not exist" in str(e):  # gone since we looked
                return True
            gone = self.branch_gone(ref)  # a call that timed out may have worked
            if not gone:
                print(f"warning: merged, but couldn't delete {ref}: {e}", file=sys.stderr)
            return gone
        return True

    def stack(self, number):
        """The PRs of a stack, bottom first."""
        return [{"number": p["number"], "head_ref": p["head"]["ref"], "state": p["state"], "merged": bool(p["merged_at"])}
                for p in self.get(f"repos/{self.slug}/stacks/{number}")["pull_requests"]]

    def merge_stack(self, pr, method):
        """Merge a PR of a stack and every open PR below it, which GitHub does in the background.

        Returns its result: a status (merged, failed, or enqueued for a merge queue) and details with a message.
        """
        path = f"repos/{self.slug}/pulls/{pr['number']}/merge-async"
        try:
            result = self.send("PUT", path, {"sha": pr["head_sha"], "merge_method": method, "merge_action": "direct_merge"})
        except Fail as e:
            result = e.answer  # a PR that can't be merged (400) or already is being merged (409) gets a result too
            if not (isinstance(result, dict) and "details" in result):
                raise
        uuid, deadline = result["details"].get("uuid"), time.monotonic() + STACK_TIMEOUT
        while result["status"] == "pending":
            if time.monotonic() >= deadline:
                raise Fail(f"GitHub is still merging #{pr['number']} after {STACK_TIMEOUT // 60} min")
            time.sleep(STACK_POLL)
            try:
                result = self.get(f"{path}/{uuid}")
            except Fail as e:
                if e.permanent:
                    raise Fail(f"lost sight of a merge GitHub had accepted: {e}")
                print(f"warning: {e}", file=sys.stderr)
        return result


class Forgejo(Api):
    kind = "forgejo"

    def __init__(self, slug, host, cfg):
        super().__init__(slug, host, cfg)
        hc = cfg["forgejo"]["hosts"].get(host, {})
        self.base = (hc.get("api") or f"https://{host.split(':')[0]}/api/v1").rstrip("/")
        self.token = os.environ.get(hc.get("token_env", ""), "") if hc.get("token_env") else ""
        if not self.token:
            self.token = fj_keys().get("hosts", {}).get(host, {}).get("token", "")

    def _call(self, method, path, body=None):
        if not self.token:
            raise Fail(f"no API token for {self.host}: run `fj auth login` or set token_env in the config", permanent=True)
        req = urllib.request.Request(f"{self.base}/{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"token {self.token}", "Accept": "application/json",
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            try:
                text = e.read().decode(errors="replace")[:300]
            except (OSError, http.client.HTTPException) as broken:  # the handlers below don't cover this one
                text = f"(couldn't read the error text: {broken!r})"
            raise Fail(f"{method} {path}: HTTP {e.code} {text}", http=e.code)
        except urllib.error.URLError as e:
            raise Fail(f"{method} {path}: {said(e.reason)}")
        except (OSError, http.client.HTTPException) as e:  # read timeouts, resets, truncated responses
            raise Fail(f"{method} {path}: {said(e)}")
        try:
            return json.loads(data) if data.strip() else None
        except json.JSONDecodeError:
            raise Fail(f"{method} {path}: response wasn't JSON")

    def get(self, path):
        return self._call("GET", path)

    def list(self, path):
        sep = "&" if "?" in path else "?"
        out, page = [], 1
        while True:
            batch = self._call("GET", f"{path}{sep}limit=50&page={page}") or []
            out += batch
            if len(batch) < 50:
                return out
            page += 1

    def send(self, method, path, body=None):
        return self._call(method, path, body)

    def checks(self, sha):
        out, page = [], 1
        while True:  # the combined status holds the latest result per context, paged
            batch = (self.get(f"repos/{self.slug}/commits/{sha}/status?limit=50&page={page}") or {}).get("statuses") or []
            out += [norm_check(c["context"], c["status"]) for c in batch]
            if len(batch) < 50:
                return out
            page += 1

    def required_checks(self, base):
        b = self.get(f"repos/{self.slug}/branches/{urllib.parse.quote(base)}") or {}
        if not b.get("enable_status_check"):
            return []
        # Status checks turned on without naming any: Forgejo then wants every check to pass, and at least one.
        return [{"name": n, "app": None, "glob": True} for n in b.get("status_check_contexts") or ["*"]]

    def merge(self, pr, method, delete_branch):
        delete = bool(delete_branch and pr["same_repo"])
        self.send("POST", f"repos/{self.slug}/pulls/{pr['number']}/merge",
                  {"Do": method, "head_commit_id": pr["head_sha"], "delete_branch_after_merge": delete})
        # Forgejo keeps a branch that another open PR uses, and doesn't mention it.
        return self.branch_gone(pr["head_ref"]) if delete else False


def norm_pr(p):
    head_repo = (p.get("head") or {}).get("repo") or {}
    base_repo = (p.get("base") or {}).get("repo") or {}
    stack = p.get("stack")  # GitHub's stacked PRs; a chain of PRs nobody made a stack of has none
    return {
        "number": p["number"], "title": p.get("title", ""), "url": p.get("html_url", ""),
        "state": p.get("state"), "merged": bool(p.get("merged")), "draft": bool(p.get("draft")),
        "mergeable": p.get("mergeable"), "head_sha": p["head"]["sha"], "head_ref": p["head"]["ref"],
        "base_ref": p["base"]["ref"],
        # A deleted fork has head.repo = null: treat it as foreign, never as this repo's branch.
        "same_repo": bool(head_repo.get("full_name")) and head_repo.get("full_name") == base_repo.get("full_name"),
        # What the PR merges into: in a stack that is the branch below the whole stack, whose rules GitHub applies.
        "target": stack["base"]["ref"] if stack else p["base"]["ref"],
        "stack": {"number": stack["number"], "position": stack["position"], "size": stack["size"]} if stack else None,
    }


def norm_review(r):
    return {"id": r["id"], "author": (r.get("user") or {}).get("login", "?"), "state": r.get("state", ""),
            "commit": r.get("commit_id") or "", "body": r.get("body") or "", "at": r.get("submitted_at") or ""}


def norm_comment(c):
    return {"id": c["id"], "author": (c.get("user") or {}).get("login", "?"), "body": c.get("body") or "",
            "at": c.get("created_at") or ""}


def norm_check(name, result, app=None):
    result = (result or "").lower()
    state = "passed" if result in PASSED else "pending" if result in PENDING else "failed"
    return {"name": name, "state": state, "app": app}


# ---------------------------------------------------------------- where reviews come from

def is_local(api):
    return api.cfg["reviewer"].get("kind") == LOCAL


def reviews_of(api, pr):
    return saved_reviews(api, pr) if is_local(api) else api.reviews(pr["number"])


def saved_reviews(api, pr):
    """The reviews of a PR's head and branch that local-autoreviewer saved in this repository, for all its worktrees.
    They look like reviews on the forge."""
    repo = api.slug if api.host == "github.com" else f"{api.host.split(':')[0]}/{api.slug}"
    try:
        folder = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=api.checkout)) / LOCAL
    except Fail as e:
        raise Fail(f"the reviews are saved in the checkout, so run this inside it or pass -C ({e})")
    found = []
    for file in folder.glob("*/review.json"):
        try:
            r = json.loads(file.read_text())
            same_branch = (pr["same_repo"] and r["branch"] == pr["head_ref"]  # a fork can have a branch of the same name
                           and r["repo"].casefold() == repo.casefold())
            if r["state"] == "done" and (r["sha"] == pr["head_sha"] or same_branch):
                at = datetime.fromtimestamp(r["finished_at"], timezone.utc).isoformat()
                found.append({"id": r["id"], "author": r["reviewer"], "state": "COMMENT", "commit": r["sha"],
                              "body": file.with_name("review.md").read_text(), "at": at})
        except (OSError, ValueError, LookupError, TypeError, AttributeError) as e:
            print(f"warning: skipped {file}: {e!r}", file=sys.stderr)
    return found


# ---------------------------------------------------------------- gate logic (pure)

def when(ts):
    try:
        t = datetime.fromisoformat(ts)
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


def local_time(ts):
    """A forge timestamp in this machine's time zone, e.g. 'Dec 6, 2026 12:35 PM PST'."""
    if not ts:
        return "?"
    t = when(ts)
    if t == datetime.min.replace(tzinfo=timezone.utc):
        return ts
    t = t.astimezone()
    return f"{t:%b} {t.day}, {t.year} {t.hour % 12 or 12}:{t:%M %p} {t.tzname() or ''}".rstrip()


def is_reviewer(review, rcfg):
    pat = rcfg.get("match")
    return not pat or bool(re.search(pat, review["body"]))


def reviewer_reviews(reviews, rcfg):
    """The reviews that count as the automatic reviewer's, oldest first."""
    return sorted((r for r in reviews if is_reviewer(r, rcfg)), key=lambda r: when(r["at"]))


def reviewed_sha(review, rcfg):
    pat = rcfg.get("sha_pattern")
    if pat:
        m = re.search(pat, review["body"])
        return m.group("sha") if m else ""
    return review["commit"]


def covers(review, head, rcfg):
    sha = reviewed_sha(review, rcfg)
    return len(sha) >= 7 and head.startswith(sha)


def is_feedback(comment, rcfg):
    marker = rcfg.get("feedback_marker")
    return bool(marker) and marker in comment["body"][:400]


def gate(pr, reviews, comments, rcfg):
    revs = reviewer_reviews(reviews, rcfg)
    head_reviews = [r for r in revs if covers(r, pr["head_sha"], rcfg)]
    head_review = head_reviews[-1] if head_reviews else None
    latest = revs[-1] if revs else None
    feedback = [c for c in comments if is_feedback(c, rcfg)]
    answered = bool(latest) and any(when(c["at"]) >= when(latest["at"]) for c in feedback)
    return {
        "head": pr["head_sha"], "reviewed": bool(head_reviews), "head_review": head_review, "rounds": len(revs),
        "latest": latest, "latest_sha": reviewed_sha(latest, rcfg) if latest else "",
        "feedback_comments": len(feedback), "latest_answered": answered,
    }


def trim(body, patterns):
    for p in patterns:
        body = re.sub(p, "", body, flags=re.S)
    return re.sub(r"\n\s*\n+", "\n\n", body).strip()


def children(pr, open_prs):
    """Open PRs whose base is this PR's branch (the next layer of a stack). A fork's branch has none."""
    if not pr["same_repo"]:
        return []
    return [p for p in open_prs if p["base_ref"] == pr["head_ref"] and p["number"] != pr["number"]]


def named(pattern, name):
    return pattern == name or fnmatchcase(name, pattern)


def ci_gate(checks, required, ignore=()):
    """What a head's checks mean for a merge into its base. Only a required check that isn't ignored can block it.

    checks or required is None when the forge didn't say.
    """
    def meets(rule, check):
        same = named(rule["name"], check["name"]) if rule.get("glob") else rule["name"] == check["name"]
        return same and (None in (rule["app"], check["app"]) or rule["app"] == check["app"])

    rows = [{"name": c["name"], "state": c["state"], "required": any(meets(r, c) for r in required or [])}
            for c in checks or []]
    rows += [{"name": r["name"], "state": "not reported", "required": True}
             for r in required or [] if not any(meets(r, c) for c in checks or [])]
    for row in rows:
        row["ignored"] = any(named(i, row["name"]) for i in ignore)
        row["blocks"] = row["required"] and not row["ignored"] and row["state"] != "passed"
    return {"checks": rows, "required": None if required is None else [r["name"] for r in required],
            "checks_known": checks is not None}


def ci_refusal(pr, ci):
    if ci["required"] is None:
        return f"couldn't read which checks {pr['target']} requires (try again, or --ignore-ci)"
    if blocking := [c for c in ci["checks"] if c["blocks"]]:
        if not ci["checks_known"]:
            return f"couldn't read CI, and {pr['target']} requires checks (try again, or --ignore-ci)"
        names = ", ".join(f"{c['name']} ({c['state']})" for c in blocking)
        return f"{pr['target']} requires checks that haven't passed on {pr['head_sha'][:10]}: {names} (or --ignore-ci)"
    return None


def ci_lines(pr, ci):
    """CI for a person: one summary line, then the checks that haven't passed."""
    rows, base = ci["checks"], pr["target"]
    states = ["failed", "pending", "not reported", "passed"]
    counts = [f"{n} {s}" for s in states if (n := sum(c["state"] == s for c in rows))]
    head = ", ".join(counts) or "no checks reported"
    if not ci["checks_known"]:
        head = "unknown, the checks couldn't be read"
    if ci["required"] is None:
        rule = f"couldn't read which checks {base} requires"
    elif ci["required"]:
        rule = f"{base} requires {', '.join(ci['required'])}"
    else:
        rule = f"{base} requires no checks, so CI can't block a merge"
    lines = [f"CI: {head}; {rule}"]
    for state in states[:-1] if ci["checks_known"] else []:
        for c in rows:
            if c["state"] == state:
                why = "ignored in the config" if c["ignored"] else "required" if c["required"] else "not required"
                lines.append(f"  {state}: {c['name']} ({why})")
    return lines


def merge_refusal(pr, g, force, rcfg):
    if pr["merged"] or pr["state"] != "open":
        return f"#{pr['number']} is not open (state={pr['state']}, merged={pr['merged']})"
    if pr["draft"]:
        return f"#{pr['number']} is a draft"
    if pr["mergeable"] is False:
        return f"#{pr['number']} has conflicts; rebase it first"
    if not force and not g["reviewed"]:
        how = (f"in a checkout of {pr['head_ref']} run `{LOCAL} review`, which also gets one that was asked for elsewhere"
               if rcfg.get("kind") == LOCAL else "wait for it")
        return f"no review covers head {pr['head_sha'][:10]} of #{pr['number']} yet ({how}, or --force)"
    if not force and rcfg.get("wants_feedback") and not g["latest_answered"]:
        return f"the latest review of #{pr['number']} has no '{rcfg.get('feedback_marker')}' reply yet (post it, or --force)"
    return None


# ---------------------------------------------------------------- commands

def show_status(api, pr, g, kids, ci, out=None):
    out = out or sys.stdout
    draft = " draft" if pr["draft"] else ""
    print(f"#{pr['number']} {pr['title']}\n  {pr['url']}", file=out)
    print(f"  state={pr['state']}{draft} merged={pr['merged']} mergeable={pr['mergeable']} "
          f"{pr['head_ref']} -> {pr['base_ref']} head={pr['head_sha'][:10]}", file=out)
    if stack := pr["stack"]:
        print(f"  stack: {stack['position']} of {stack['size']} from the bottom of GitHub stack {stack['number']} "
              f"on {pr['target']}", file=out)
    latest = g["latest"]
    who = f" ({latest['id']} by {latest['author']})" if latest and is_local(api) else ""
    print(f"  reviews: {g['rounds']}" + (f", latest{who} {local_time(latest['at'])} covers {g['latest_sha'][:10] or '?'}" if latest else ""), file=out)
    if api.cfg["reviewer"].get("wants_feedback"):
        print(f"  feedback comments: {g['feedback_comments']}; latest review answered: {g['latest_answered']}", file=out)
    for line in ci_lines(pr, ci):
        print(f"  {line}", file=out)
    for k in kids:
        print(f"  stacked on it: #{k['number']} {k['head_ref']}{' (draft)' if k['draft'] else ''}", file=out)
    print("  GATE: " + ("head reviewed" if g["reviewed"] else f"NOT MET: no review of {pr['head_sha'][:10]}"), file=out)


def load(api, n):
    pr = api.pr(n)
    return pr, gate(pr, reviews_of(api, pr), [] if is_local(api) else api.comments(n), api.cfg["reviewer"])


def load_ci(api, pr):
    """The head's checks against what the branch it merges into requires. An API error is shown and noted, not raised:
    CI that can't be read shouldn't hide the rest of the status, and the merge gate decides what an unknown means."""
    def read(what, fn, arg):
        try:
            return fn(arg)
        except Fail as e:
            print(f"warning: couldn't read {what}: {e}", file=sys.stderr)
            return None

    return ci_gate(read(f"the checks on {pr['head_sha'][:10]}", api.checks, pr["head_sha"]),
                   read(f"the checks {pr['target']} requires", api.required_checks, pr["target"]),
                   api.repo_cfg().get("ignore_checks", []))


def cmd_doctor(api, _args):
    print(f"forge: {api.kind}  host: {api.host}  repo: {api.slug}")
    print(f"config: {config_path()} ({'found' if config_path().is_file() else 'not found, using defaults'})")
    r = api.cfg["reviewer"]
    if is_local(api):
        print(f"reviewer: {LOCAL} (check it with `{LOCAL} doctor`), max_rounds={r['max_rounds']}; nothing is posted")
    else:
        print(f"reviewer: posts on the PR, match={r['match'] or '(any review)'} "
              f"sha={'pattern' if r['sha_pattern'] else 'commit_id'} "
              f"wants_feedback={r['wants_feedback']} timeout={r['timeout_minutes']}m max_rounds={r['max_rounds']}")
    print(f"merge: method={api.repo_cfg().get('merge_method', api.cfg['merge']['method'])} "
          f"delete_branch={api.cfg['merge']['delete_branch']} "
          f"ignore_checks={api.repo_cfg().get('ignore_checks', [])}")
    first = api.cfg["posting"]["first_line"]
    print(f"first line of posts: {first or '(none)'}")
    prs = api.open_prs()
    print(f"API ok: {len(prs)} open PR(s)")
    return 0


def cmd_status(api, args):
    pr, g = load(api, args.pr)
    kids = children(pr, api.open_prs()) if pr["state"] == "open" else []
    ci = load_ci(api, pr)
    if args.json:
        brief = lambda r: {k: v for k, v in (r or {}).items() if k != "body"} or None
        g = {**g, "latest": brief(g["latest"]), "head_review": brief(g["head_review"])}
        print(json.dumps({"pr": pr, "gate": g, "ci": ci, "stacked": [k["number"] for k in kids]}, indent=1))
    else:
        show_status(api, pr, g, kids, ci)
    return 0 if g["reviewed"] else 1


def print_review(api, review, full, limit=None):
    body = review["body"] if full else trim(review["body"], api.cfg["reviewer"]["trim"])
    if limit:
        body = body[:limit]
    sha = reviewed_sha(review, api.cfg["reviewer"])
    return f"--- review {review['id']} by {review['author']} at {local_time(review['at'])} on {sha[:10]} ---\n{body}\n"


def cmd_review(api, args):
    revs = reviewer_reviews(reviews_of(api, api.pr(args.pr)), api.cfg["reviewer"])
    if not revs:
        print(f"no reviews on #{args.pr}", file=sys.stderr)
        return 1
    text = "".join(print_review(api, r, args.full, args.max_chars) for r in (revs if args.all else revs[-1:]))
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
        print(f"wrote {args.out}")
    else:
        sys.stdout.write(text)
    return 0


def cmd_wait(api, args):
    rcfg = api.cfg["reviewer"]
    if is_local(api):
        raise Fail(f"reviews aren't posted on the PR here. In a checkout of its branch, run `{LOCAL} review`, which waits "
                   "for the review and prints it")
    minutes = rcfg["timeout_minutes"] if args.timeout is None else args.timeout
    deadline = time.monotonic() + 60 * minutes
    interval = args.interval or rcfg["poll_seconds"]
    head = "?"
    while True:
        try:
            pr, g = load(api, args.pr)
        except Fail as e:
            if e.permanent:
                raise
            # A transient API error shouldn't end a long wait.
            print(f"warning: {e}", file=sys.stderr)
        else:
            head = pr["head_sha"][:10]
            if pr["state"] != "open":
                print(f"#{args.pr} is {'merged' if pr['merged'] else pr['state']}")
                return 4
            if g["reviewed"]:
                show_status(api, pr, g, [], load_ci(api, pr))
                sys.stdout.write(print_review(api, g["head_review"], args.full))
                return 0
        left = deadline - time.monotonic()
        if left <= 0:
            print(f"TIMEOUT: no review of #{args.pr} head {head} after {minutes} min")
            return 3
        time.sleep(min(interval, left))


def cmd_watch(api, args):
    state = Path(args.state) if args.state else (
        Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
        / "pr-review-loop" / f"{api.host}_{api.slug.replace('/', '_')}.seen")
    state.parent.mkdir(parents=True, exist_ok=True)
    seen = set(state.read_text().split()) if state.exists() else set()
    while True:
        new = []
        try:
            for pr in api.open_prs():
                for r in api.reviews(pr["number"]):
                    key = f"r{r['id']}"
                    if key not in seen:
                        sha = reviewed_sha(r, api.cfg["reviewer"])[:10]
                        rcfg = api.cfg["reviewer"]
                        head = is_reviewer(r, rcfg) and covers(r, pr["head_sha"], rcfg)
                        new.append((key, f"#{pr['number']} review {r['id']} by {r['author']} {r['state']} on {sha}"
                                         f"{' (head)' if head else ''}"))
                for c in api.comments(pr["number"]):
                    key = f"c{c['id']}"
                    if key not in seen:
                        text = " ".join(c["body"].split())[:120]
                        new.append((key, f"#{pr['number']} comment {c['id']} by {c['author']}: {text}"))
        except Fail as e:
            if not args.every:  # a one-shot caller must see the failure; a long-running watch keeps going
                raise
            print(f"warning: {e}", file=sys.stderr, flush=True)
        for key, line in new:
            seen.add(key)
            print(line, flush=True)
        if new:
            state.write_text("\n".join(sorted(seen)) + "\n")
        if not args.every:
            return 0
        time.sleep(args.every)


def went_through(api, pr, error):
    """Whether a merge call that failed merged the PR after all; None if the forge won't say.

    A 4xx is an answer, so one look is enough (someone else may have merged it). After a timeout or a server error the
    merge may still be running, so look again for a while.
    """
    refused = error.http is not None and error.http < 500
    merged = None
    for pause in MERGE_RECHECKS[:1] if refused else MERGE_RECHECKS:
        time.sleep(pause)
        try:
            merged = api.pr(pr["number"])["merged"]
        except Fail as e:
            print(f"warning: {e}", file=sys.stderr)
            merged = False if refused else None  # "not merged yet" from an earlier look may be out of date
        if merged:
            break
    return merged


def put_back(api, pr, moved):
    """The parent didn't merge, so its stacked PRs belong on its branch again."""
    for k in moved:
        try:
            api.retarget(k["number"], pr["head_ref"])
            print(f"put #{k['number']} back on {pr['head_ref']}")
        except Fail as e:
            print(f"warning: couldn't put #{k['number']} back on {pr['head_ref']}: {e}", file=sys.stderr)


def may_merge(api, pr, g, args):
    """Run every merge check on a PR and print its CI. When one fails, say why and return False."""
    if why := merge_refusal(pr, g, args.force, api.cfg["reviewer"]):
        print(f"REFUSED: {why}")
        return False
    ci = load_ci(api, pr)
    why = ci_refusal(pr, ci)
    clean = ci["required"] and all(c["state"] == "passed" for c in ci["checks"])
    refused = why and not args.ignore_ci
    who = f"#{pr['number']}: " if pr["stack"] else ""  # in a stack there are several to tell apart
    print(("" if clean or refused else "NOTICE: ") + who + "\n".join(ci_lines(pr, ci)))
    if refused:
        print(f"REFUSED: {who}{why}")
        return False
    if why:
        print(f"NOTICE: --ignore-ci overrides this: {who}{why}")
    return True


def branch_fate(ref, gone):
    """What became of a merged branch. gone: what branch_gone() returns, or why the branch was kept."""
    if isinstance(gone, str):
        return f"{ref} is still there: {gone}"
    return {True: f"deleted {ref}", False: f"{ref} is still there", None: f"{ref} may still be there"}[gone]


def merge_in_stack(api, pr, g, args, method, delete):
    """Merge a PR of a GitHub stack. The open PRs below it are merged along with it, so all of them have to be ready."""
    number = pr["stack"]["number"]
    stack = api.stack(number)
    at = [layer["number"] for layer in stack].index(pr["number"])
    group = []
    for layer in stack[:at]:
        if not layer["merged"]:  # a closed one is refused: GitHub merges nothing above it
            below, its_gate = load(api, layer["number"])
            if not may_merge(api, below, its_gate, args):
                return 1
            group.append(below)
    if not may_merge(api, pr, g, args):
        return 1
    group.append(pr)
    names = ", ".join(f"#{x['number']}" for x in group)
    if args.dry_run:
        print(f"would:\n  {method}-merge into {pr['target']}, together: "
              + ", ".join(f"#{x['number']} at {x['head_sha'][:10]}" for x in group))
        if delete:
            print("  delete their branches, except one that another open PR is based on")
        return 0
    try:
        result = api.merge_stack(pr, method)
    except Fail as error:
        if not went_through(api, pr, error):
            if error.http is not None and error.http < 500:
                raise
            raise Fail(f"{error}\ncan't tell whether {names} merged: look at them, or run this again to follow the merge")
        # As for a single PR, the branches are left alone: someone may have pushed to them again since.
        print(f"NOTICE: the merge call failed, but #{pr['number']} is merged: {error}")
        if delete:
            print("NOTICE: the branches may still exist; delete those that have nothing new and that no open PR uses")
        result, delete = {"status": "merged"}, False
    if result["status"] != "merged":
        failed = result["status"] == "failed"
        print(f"{'REFUSED by GitHub' if failed else 'NOT MERGED YET'}: {names}: {result['details']['message']}")
        merged = {layer["number"] for layer in api.stack(number) if layer["merged"]}
        if landed := [f"#{x['number']}" for x in group if x["number"] in merged]:
            print(f"NOTICE: {', '.join(landed)} did merge before that")
        return 1
    print(f"merged {names} ({method}) into {pr['target']}")
    above = next((layer for layer in stack[at + 1:] if layer["state"] == "open"), None)
    if delete:
        delete_group(api, group, above and above["number"])
    if above:
        ref = above["head_ref"]
        print(f"next: #{above['number']} ({ref}) is the lowest open PR of the stack now, and GitHub rebases it itself.\n"
              f"  Wait until its base is {pr['target']}, then git fetch {args.remote} and move your local {ref} to "
              f"{args.remote}/{ref}\n  (git reset --hard if nothing is unpushed); its review loop starts over (mark it ready if it "
              "is a draft)")
    return 0


def delete_group(api, group, above):
    """Delete the branches of PRs merged as a stack, except those that are still needed.

    GitHub moves the next PR of the stack (above) to the base on its own, some time after the merge.
    """
    refs, numbers, others = {x["head_ref"] for x in group}, {x["number"] for x in group}, None
    for pause in MERGE_RECHECKS:
        time.sleep(pause)
        try:
            others = [x for x in api.open_prs() if x["number"] not in numbers]
        except Fail as e:
            others = None
            print(f"warning: {e}", file=sys.stderr)
            continue
        if not any(x["number"] == above and x["base_ref"] in refs for x in others):
            break
    for x in group:
        print(f"  {branch_fate(x['head_ref'], api.clean_up(x, others))}")


def cmd_merge(api, args):
    pr, g = load(api, args.pr)
    method = args.method or api.repo_cfg().get("merge_method") or api.cfg["merge"]["method"]
    delete = api.cfg["merge"]["delete_branch"] and not args.keep_branch
    if pr["stack"]:
        return merge_in_stack(api, pr, g, args, method, delete)
    if not may_merge(api, pr, g, args):
        return 1
    kids = children(pr, api.open_prs())
    plan = [f"retarget #{k['number']} from {pr['head_ref']} to {pr['base_ref']}" for k in kids]
    plan.append(f"{method}-merge #{pr['number']} at {pr['head_sha'][:10]} into {pr['base_ref']}")
    if delete and pr["same_repo"]:
        plan.append(f"delete branch {pr['head_ref']}, unless it gets new commits or another open PR uses it")
    if args.dry_run:
        print("would:\n  " + "\n  ".join(plan))
        return 0
    moved = []
    try:
        for k in kids:  # before the merge: deleting the base branch would close them
            api.retarget(k["number"], pr["base_ref"])
            moved.append(k)
            print(f"retargeted #{k['number']} to {pr['base_ref']}")
    except Fail:
        put_back(api, pr, moved)
        raise
    try:
        gone = api.merge(pr, method, delete)
    except Fail as error:
        merged = went_through(api, pr, error)
        if merged is None:  # the base is safe either way; back on a merged branch they would be closed with it
            left = f"; left on {pr['base_ref']}: " + ", ".join(f"#{k['number']}" for k in moved) if moved else ""
            raise Fail(f"{error}\ncan't tell whether #{pr['number']} merged, look at it before trying again{left}")
        if not merged:
            put_back(api, pr, moved)
            raise
        # The branch is left alone: someone may have pushed to it again since.
        print(f"NOTICE: the merge call failed, but #{pr['number']} is merged: {error}")
        if delete and pr["same_repo"]:
            print(f"NOTICE: {pr['head_ref']} may still exist; delete it if nothing new is on it")
            delete = False
    print(f"merged #{pr['number']} ({method}) into {pr['base_ref']}"
          + (f"; {branch_fate(pr['head_ref'], gone)}" if delete and pr["same_repo"] else ""))
    for k in kids:
        print(f"next: rebase #{k['number']} ({k['head_ref']}) onto the new {pr['base_ref']}:\n"
              f"  git fetch {args.remote} && git rebase --onto {args.remote}/{pr['base_ref']} {pr['head_sha']} {k['head_ref']}\n"
              f"  then push --force-with-lease; its review loop starts over (mark it ready if it was the next in line)")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="prloop", description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--repo", help="OWNER/NAME on github.com, or HOST/OWNER/NAME (default: from the git remote)")
    ap.add_argument("--remote", default="origin", help="git remote to read the repo from (default origin)")
    ap.add_argument("-C", default=None, help="checkout directory (default: current)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor")
    p = sub.add_parser("status"); p.add_argument("pr", type=int); p.add_argument("--json", action="store_true")
    p = sub.add_parser("review"); p.add_argument("pr", type=int)
    p.add_argument("--all", action="store_true", help="every review, oldest first")
    p.add_argument("--full", action="store_true", help="don't apply the configured trim patterns")
    p.add_argument("--max-chars", type=int); p.add_argument("--out", help="write to this file instead of stdout")
    p = sub.add_parser("wait"); p.add_argument("pr", type=int)
    p.add_argument("--timeout", type=int, help="minutes (default: reviewer.timeout_minutes)")
    p.add_argument("--interval", type=int, help="seconds between polls"); p.add_argument("--full", action="store_true")
    p = sub.add_parser("watch"); p.add_argument("--every", type=int, help="poll every N seconds instead of once")
    p.add_argument("--state", help="file of seen ids (default under ~/.local/state/pr-review-loop)")
    p = sub.add_parser("merge"); p.add_argument("pr", type=int)
    p.add_argument("--method", choices=["squash", "merge", "rebase"])
    p.add_argument("--keep-branch", action="store_true")
    p.add_argument("--force", action="store_true",
                   help="merge without a review of the head; in a GitHub stack for every PR that is merged")
    p.add_argument("--ignore-ci", action="store_true",
                   help="merge although a required check failed, is unfinished or can't be read; in a GitHub stack "
                        "for every PR that is merged")
    p.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    try:
        cfg = load_config()
        api = detect(args, cfg)
        if args.cmd in ("status", "wait", "merge") and not config_path().is_file() and cfg["reviewer"]["kind"] == FORGE:
            print(f"warning: no config at {config_path()}, so any review of the head counts, even your own, and a merge "
                  "needs no reply to it (see config.example.toml next to this script)", file=sys.stderr)
        return globals()[f"cmd_{args.cmd}"](api, args)
    except Fail as e:
        print(f"error: {e}", file=sys.stderr)
        return e.code
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
