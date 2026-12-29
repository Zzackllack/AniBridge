# /// script
# dependencies = ["pyyaml>=6,<7"]
# ///
"""Run offline workflow checks with uv run .github/scripts/test_workflow_guards.py.

PyYAML extracts the actual workflow steps. Git supplies disposable repositories
and Node runs the validator with a mock client to avoid live GitHub requests.
"""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from typing import Any, Dict, List
import unittest

import yaml


WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"


def steps(workflow: str, job: str) -> List[Dict[str, Any]]:
    """Load a job's steps from the checked-out workflow."""
    config = yaml.safe_load((WORKFLOWS / f"{workflow}.yml").read_text())
    return config["jobs"][job]["steps"]


class WorkflowGuards(unittest.TestCase):
    """Exercise workflow decisions with local Git objects."""

    def setUp(self) -> None:
        """Create a repository restricted to file transport."""
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.repo = Path(scratch.name)
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": scratch.name,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
        }
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "test@example.invalid")

    def git(self, *args: str) -> str:
        """Run Git in the fixture and return its trimmed output."""
        return subprocess.check_output(
            ["git", *args], cwd=self.repo, env=self.env, text=True
        ).strip()

    def check_codeowners(self, error: str = "", warning: str = "") -> None:
        """Check the committed rules against simulated user and team lookups."""
        check = steps("codeowners-review", "validate-codeowners")[-1]["with"]["script"]
        harness = """
            const core = {
              setFailed: message => {throw Error(message)},
              warning: message => console.warn(message),
            };
            const github = {
              request: async (_, {username}) => {
                if (username !== 'owner') throw {status: 404};
              },
              rest: {teams: {getByName: async ({team_slug}) => {
                if (team_slug === 'hidden') throw {status: 404};
                if (team_slug === 'forbidden') throw {status: 403};
                if (team_slug !== 'visible') throw Error('unexpected team');
              }}},
            };
        """
        result = subprocess.run(
            ["node", "-e", harness + "(async () => {" + check + "})();"],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            text=True,
        )
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
            if warning:
                self.assertIn(warning, result.stderr)
            else:
                self.assertEqual(result.stderr, "")

    def test_codeowners_must_be_a_regular_file(self) -> None:
        """Reject symlinks before considering lower-priority ownership files."""
        # Even a dangling link must not fall through to a lower-priority file.
        (self.repo / "CODEOWNERS").write_text("* @owner", encoding="utf-8")
        (self.repo / ".github").mkdir()
        link = self.repo / ".github/CODEOWNERS"
        for target in ("../CODEOWNERS", "missing"):
            with self.subTest(target=target):
                link.unlink(missing_ok=True)
                link.symlink_to(target)
                self.git("add", "CODEOWNERS", ".github/CODEOWNERS")
                self.git("commit", "-qm", "Proposed symlink")
                self.check_codeowners("must be a regular file")

    def test_unverified_team(self) -> None:
        """Warn when the job token cannot establish team visibility."""
        for team in ("hidden", "forbidden"):
            with self.subTest(team=team):
                path = self.repo / "CODEOWNERS"
                path.write_text(f"* @org/{team}", encoding="utf-8")
                self.git("add", "CODEOWNERS")
                self.git("commit", "-qm", "Team owner")
                self.check_codeowners(warning=f"Could not verify @org/{team}")

    def test_proposed_codeowners(self) -> None:
        """Check exemptions, comments, escaped paths, syntax and owner errors."""
        for rule, error in [
            ("* @owner # @missing is a comment\n/docs/generated/ # exempt", ""),
            ("/docs/generated/", ""),
            (r"/generated\ docs/ @owner", ""),
            (r"/generated\ docs/ # exempt", ""),
            (r"/generated\ docs/ @missing", "could not be resolved"),
            (r"/literal\\ @missing", "could not be resolved"),
            ("!docs/", "Unsupported CODEOWNERS pattern"),
            (r"\#file @owner", "Unsupported CODEOWNERS pattern"),
            ("* @owner\n/docs/[a-z]/", "Unsupported CODEOWNERS pattern"),
            (r"/generated\ docs/\[literal\] @owner", ""),
            ("* @org/visible", ""),
            ("* @org/hidden @missing", "could not be resolved"),
            ("* @org/bad/team", "malformed"),
            ("# " + "x" * 1_100_000 + "\n* @owner", ""),
            ("# empty", "no ownership rules"),
            ("* @#", "malformed"),
            ("* @missing # @owner", "could not be resolved"),
            ("# " + "x" * (3 * 1024 * 1024) + "\n* @owner", "3 MB"),
        ]:
            with self.subTest(start=rule[:24], size=len(rule)):
                (self.repo / "CODEOWNERS").write_text(rule, encoding="utf-8")
                self.git("add", "CODEOWNERS")
                self.git("commit", "-qm", "Proposed rules")
                self.check_codeowners(error)


if __name__ == "__main__":
    unittest.main()
