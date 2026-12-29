# /// script
# dependencies = ["pyyaml>=6,<7"]
# ///
"""Run with uv run .github/scripts/test_workflow_guards.py (requires Node and Git)."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

import yaml


WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"


def steps(workflow: str, job: str) -> list[dict]:
    config = yaml.safe_load((WORKFLOWS / f"{workflow}.yml").read_text())
    return config["jobs"][job]["steps"]


class WorkflowGuards(unittest.TestCase):
    def setUp(self) -> None:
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
        return subprocess.check_output(
            ["git", *args], cwd=self.repo, env=self.env, text=True
        ).strip()

    def test_proposed_codeowners(self) -> None:
        check = steps("codeowners-review", "validate-codeowners")[-1]["with"]["script"]
        # The validator must read the committed blob. Only GitHub lookups are mocked.
        harness = """
            const core = {setFailed: message => {throw Error(message)}};
            const github = {request: async (_, {username}) => {
              if (username !== 'owner') throw {status: 404};
            }};
        """
        for rule, error in [
            ("* @owner # @missing is a comment\n/docs/generated/ # exempt", ""),
            ("/docs/generated/", ""),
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


if __name__ == "__main__":
    unittest.main()
