"""Tests for scripts/check.py's global-skill rules, against a throwaway repo layout."""
import contextlib
import importlib.util
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check", ROOT / "scripts/check.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


class GlobalSkills(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "skills").mkdir()
        for link in check.LINKS:
            (self.root / link).parent.mkdir(exist_ok=True)
            os.symlink("../skills", self.root / link)
        self.saved = check.ROOT, check.GLOBAL
        check.ROOT, check.GLOBAL = self.root, self.root / "global"
        check.errors.clear()

    def tearDown(self):
        check.ROOT, check.GLOBAL = self.saved
        check.errors.clear()
        self.tmp.cleanup()

    def skill(self, where, name, explicit=True, openai=True, implicit=False):
        d = self.root / where / name
        (d / "agents").mkdir(parents=True, exist_ok=True)
        flag = "disable-model-invocation: true\n" if explicit else ""
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Does a thing.\n{flag}---\n\n# {name}\n")
        if openai:
            value = "true" if implicit else "false"
            (d / "agents/openai.yaml").write_text(f"policy:\n  allow_implicit_invocation: {value}\n")

    def run_check(self):
        check.errors.clear()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = check.main()
        return rc, list(check.errors)

    def test_explicit_global_skill_passes(self):
        self.skill("global", "tool")
        self.assertEqual(self.run_check(), (0, []))

    def test_global_skill_must_be_explicit_in_both_tools(self):
        self.skill("global", "no-flag", explicit=False)
        self.skill("global", "no-openai", openai=False)
        rc, errors = self.run_check()
        self.assertEqual(rc, 1)
        self.assertTrue(any("no-flag/SKILL.md" in e and "disable-model-invocation" in e for e in errors), errors)
        self.assertTrue(any("no-openai/agents/openai.yaml" in e for e in errors), errors)

    # Bugs caught: 0, False positives: 0
    def test_global_skill_may_opt_in_to_implicit_invocation_in_both_tools(self):
        self.skill("global", "auto", explicit=False, implicit=True)
        self.assertEqual(self.run_check(), (0, []))

    # Bugs caught: 0, False positives: 0
    def test_implicit_opt_in_must_not_contradict_the_claude_flag(self):
        self.skill("global", "mixed", explicit=True, implicit=True)
        rc, errors = self.run_check()
        self.assertEqual(rc, 1)
        self.assertTrue(any("mixed/SKILL.md" in e and "contradicts" in e for e in errors), errors)

    # Bugs caught: 0, False positives: 0
    def test_invocation_policy_must_be_a_real_boolean(self):
        self.skill("global", "numeric", explicit=False)
        (self.root / "global/numeric/agents/openai.yaml").write_text("policy:\n  allow_implicit_invocation: 1\n")
        rc, errors = self.run_check()
        self.assertEqual(rc, 1)
        self.assertTrue(any("numeric/agents/openai.yaml" in e for e in errors), errors)

    # Bugs caught: 0, False positives: 0
    def test_invalid_frontmatter_fails_the_check_and_names_the_file(self):
        self.skill("global", "tool")
        md = self.root / "global/tool/SKILL.md"
        flag = "disable-model-invocation: true\n"  # valid otherwise, so nothing else can fail the check
        for text, reason in (("# tool\n", "must start with YAML frontmatter"),
                             ("---\nname: [unclosed\n---\n", "invalid YAML frontmatter"),
                             (f"---\nname: other\ndescription: Does a thing.\n{flag}---\n", "must match its directory")):
            md.write_text(text)
            rc, errors = self.run_check()
            self.assertEqual((rc, len(errors)), (1, 1), errors)
            self.assertTrue(errors[0].startswith("global/tool/SKILL.md: ") and reason in errors[0], errors)

    def test_names_cannot_collide_with_a_global_skill(self):
        self.skill("global", "tool")
        self.skill("skills", "tool")
        rc, errors = self.run_check()
        self.assertEqual(rc, 1)
        self.assertTrue(any("collides with the global skill" in e for e in errors), errors)

    # Bugs caught: 0, False positives: 0
    def test_is_auto_global_requires_valid_opt_in_and_fails_closed(self):
        self.skill("global", "auto", explicit=False, implicit=True)
        self.skill("global", "explicit", explicit=True, implicit=False)
        self.skill("global", "mixed", explicit=True, implicit=True)
        self.skill("global", "no-openai", explicit=False, openai=False)
        self.skill("global", "bom", explicit=False, implicit=True)
        (self.root / "global/bom/SKILL.md").write_text("\ufeff---\nname: bom\ndescription: x\n---\n")
        self.skill("global", "list-fm", explicit=False, implicit=True)
        (self.root / "global/list-fm/SKILL.md").write_text("---\n- a\n- b\n---\n")
        self.skill("global", "bad-yaml", explicit=False, implicit=True)
        (self.root / "global/bad-yaml/SKILL.md").write_text("---\nname: [unclosed\n---\n")

        self.assertTrue(check.is_auto_global(self.root / "global/auto"))
        for name in ("explicit", "mixed", "no-openai", "bom", "list-fm", "bad-yaml"):
            self.assertFalse(check.is_auto_global(self.root / "global" / name), name)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = check.main(["--global-policy", str(self.root / "global/auto")])
        self.assertEqual((rc, out.getvalue().strip()), (0, "auto"))

    # Bugs caught: 0, False positives: 0
    def test_link_global_links_auto_only_and_unlinks_when_made_explicit(self):
        self.skill("global", "auto", explicit=False, implicit=True)
        self.skill("global", "explicit", explicit=True, implicit=False)
        (self.root / "scripts").mkdir()
        shutil.copy2(ROOT / "scripts/check.py", self.root / "scripts/check.py")

        just_text = (ROOT / "justfile").read_text()
        after = just_text.split("link-global:\n", 1)[1].splitlines()
        body = []
        for line in after:
            if line and not line.startswith("    "):
                break
            body.append(line[4:] if line.startswith("    ") else line)
        script = "\n".join(body) + "\n"

        home = self.root / "home"
        ag_skills = home / ".gemini/config/skills"
        ag_skills.mkdir(parents=True)
        unrelated = self.root / "elsewhere"
        unrelated.mkdir()
        os.symlink(unrelated, ag_skills / "explicit")
        env = {**os.environ, "HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude"),
               "CODEX_HOME": str(home / ".codex")}

        r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=self.root, env=env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.readlink(ag_skills / "auto"), str(self.root / "global/auto"))
        self.assertEqual(os.readlink(ag_skills / "explicit"), str(unrelated))
        self.assertEqual(sorted(p.name for p in (home / ".claude/skills").iterdir()), ["auto", "explicit"])
        self.assertEqual(sorted(p.name for p in (home / ".codex/skills").iterdir()), ["auto", "explicit"])

        # Converting the auto skill to explicit-only removes its Antigravity link on the next run.
        self.skill("global", "auto", explicit=True, implicit=False)
        r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=self.root, env=env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.lexists(ag_skills / "auto"))
        self.assertEqual(os.readlink(ag_skills / "explicit"), str(unrelated))
        self.assertIn("unlinked", r.stdout)


if __name__ == "__main__":
    unittest.main()
