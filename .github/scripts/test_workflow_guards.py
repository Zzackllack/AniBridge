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

    def check_codeowners(self, error: str = "") -> None:
        check = steps("codeowners-review", "validate-codeowners")[-1]["with"]["script"]
        # The validator must read the committed blob. Only GitHub lookups are mocked.
        harness = """
            const core = {setFailed: message => {throw Error(message)}};
            const github = {request: async (_, {username}) => {
              if (username !== 'owner') throw {status: 404};
            }};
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

    def test_codeowners_must_be_a_regular_file(self) -> None:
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

    def test_proposed_codeowners(self) -> None:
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
                self.check_codeowners(error)

    def test_release_tag_guard(self) -> None:
        guard_steps = steps("release-on-tag", "reject-manual-release-tags")
        checkout = guard_steps[0]["with"]
        self.assertEqual(checkout["ref"], "refs/heads/main")
        self.assertEqual(checkout["fetch-depth"], 0)
        script = guard_steps[-1]["run"]
        self.git("init", "--bare", "-q", "-b", "main", "remote.git")
        self.git("remote", "add", "origin", "remote.git")

        def tag(name: str, subject: str | None = None) -> None:
            self.git(
                "commit",
                "--allow-empty",
                "-qm",
                subject or f"chore(release): cut {name}",
            )
            self.git("tag", "-a", name, "-m", "Release")
            self.git("push", "-q", "origin", f"refs/tags/{name}")

        def guard(
            name: str, *, accepted: bool, retained: bool, event_sha: str | None = None
        ) -> None:
            ref = f"refs/tags/{name}"
            result = subprocess.run(
                ["bash", "-ec", script],
                cwd=self.repo,
                capture_output=True,
                text=True,
                env={
                    **self.env,
                    "GITHUB_REF": ref,
                    "GITHUB_SHA": event_sha or self.git("rev-parse", f"{ref}^{{}}"),
                },
            )
            self.assertEqual(result.returncode == 0, accepted, result.stderr)
            self.assertEqual(bool(self.git("ls-remote", "origin", ref)), retained, name)

        tag("v2.6.1")
        # A missing main must fail the job without deleting a potentially valid tag.
        guard("v2.6.1", accepted=False, retained=True)
        tag("v3.0.0")
        self.git("push", "-q", "origin", "main")
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        guard("v2.6.1", accepted=True, retained=True)
        guard("v3.0.0", accepted=False, retained=False)

        self.git("switch", "-qc", "other")
        tag("v2.6.2")
        guard("v2.6.2", accepted=False, retained=False)
        tag("v2.6.3", "Manual tag")
        guard("v2.6.3", accepted=False, retained=False)

        # The checked-out invalid tag has since been replaced on the remote.
        tag("v2.6.4", "Manual tag")
        self.git("push", "-q", "--force", "origin", "main:refs/tags/v2.6.4")
        guard("v2.6.4", accepted=False, retained=True)

        # A tag can point to an object that cannot be checked out as a commit.
        fixture = self.repo / "fixture"
        fixture.write_text("tag target", encoding="utf-8")
        blob = self.git("hash-object", "-w", "fixture")
        self.git("tag", "v2.6.5", blob)
        self.git("tag", "-a", "v2.6.6", "HEAD^{tree}", "-m", "Tree")
        self.git("push", "-q", "origin", "refs/tags/v2.6.5", "refs/tags/v2.6.6")
        guard(
            "v2.6.5",
            accepted=False,
            retained=True,
            event_sha=self.git("rev-parse", "main"),
        )
        with self.subTest(target="blob"):
            guard("v2.6.5", accepted=False, retained=False)
        with self.subTest(target="annotated tree"):
            guard(
                "v2.6.6",
                accepted=False,
                retained=False,
                event_sha=self.git("rev-parse", "refs/tags/v2.6.6"),
            )


if __name__ == "__main__":
    unittest.main()
