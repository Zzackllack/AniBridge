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
from typing import Any, Dict, List, Optional
import unittest

import yaml


WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"


def workflow_config(workflow: str) -> Dict[str, Any]:
    """Load a checked-out workflow, normalizing PyYAML's boolean `on` key."""
    config = yaml.safe_load((WORKFLOWS / f"{workflow}.yml").read_text())
    if True in config and "on" not in config:
        config["on"] = config[True]
    return config


def steps(workflow: str, job: str) -> List[Dict[str, Any]]:
    """Load a job's steps from the checked-out workflow."""
    return workflow_config(workflow)["jobs"][job]["steps"]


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

    def test_preview_image_trust_and_aio_matrix(self) -> None:
        """Keep stacked previews trusted and smoke all three image packages."""
        config = workflow_config("preview-images")
        triggers = config["on"]
        self.assertEqual(triggers["pull_request"]["branches"], ["v3", "aio/**"])
        self.assertEqual(triggers["push"]["branches"], ["v3", "preview/**"])
        self.assertNotIn("pull_request_target", triggers)
        self.assertEqual(config["permissions"], {"contents": "read"})
        build = config["jobs"]["build"]
        self.assertIn(
            "github.event.pull_request.head.repo.full_name == github.repository",
            build["if"],
        )
        self.assertIn("github.actor != 'dependabot[bot]'", build["if"])
        components = {
            item["name"]: item for item in build["strategy"]["matrix"]["component"]
        }
        self.assertEqual(set(components), {"api", "catalog-worker", "aio"})
        self.assertEqual(components["aio"]["file"], "docker/aio/Dockerfile")
        publish = config["jobs"]["publish"]
        self.assertEqual(
            set(publish["strategy"]["matrix"]["component"]),
            {"api", "catalog-worker", "aio"},
        )
        self.assertEqual(build["permissions"]["packages"], "write")
        self.assertEqual(publish["permissions"]["packages"], "write")
        self.assertEqual(publish["needs"], "smoke")
        smoke = config["jobs"]["smoke"]
        self.assertEqual(smoke["needs"], "build")
        self.assertEqual(smoke["permissions"]["packages"], "read")
        self.assertIn("household_smoke.sh", str(smoke["steps"]))
        for job in (build, publish):
            self.assertNotIn("household_smoke.sh", str(job["steps"]))
        self.assertNotIn("actions/checkout", str(publish["steps"]))
        script = "\n".join(step.get("run", "") for step in publish["steps"])
        self.assertIn("tested_digest", script)
        self.assertIn("amd64", script)
        self.assertIn("arm64", script)

    def test_required_tests_cover_stacked_bases_and_aio(self) -> None:
        """Required tests run for every stacked base without path filtering."""
        config = workflow_config("tests")
        triggers = config["on"]
        self.assertEqual(triggers["pull_request"]["branches"], ["main", "v3", "aio/**"])
        self.assertNotIn("paths", triggers["pull_request"])
        images = config["jobs"]["images"]
        components = {
            item["name"]: item for item in images["strategy"]["matrix"]["component"]
        }
        self.assertIn("aio", components)
        self.assertEqual(components["aio"]["file"], "docker/aio/Dockerfile")
        smoke = [
            step
            for step in images["steps"]
            if step.get("name") == "Smoke role startup offline"
        ]
        self.assertEqual(len(smoke), 1)
        self.assertIn("scripts/ci/household_smoke.sh", smoke[0]["run"])
        gate = config["jobs"]["gate"]
        self.assertIn("images", gate["needs"])

    def test_household_smoke_script_is_executable_and_valid_bash(self) -> None:
        """Check the offline role smoke script before CI calls it."""
        script = WORKFLOWS.parents[1] / "scripts/ci/household_smoke.sh"
        self.assertTrue(script.is_file())
        self.assertTrue(os.access(script, os.X_OK))
        subprocess.run(["bash", "-n", str(script)], check=True)
        text = script.read_text()
        self.assertIn("household.status", text)
        self.assertIn("--health", text)
        self.assertIn("household.bootstrap split", text)
        self.assertIn("household.launch", text)

    def test_release_tag_guard(self) -> None:
        """Verify tag acceptance and cleanup against a disposable bare remote."""
        guard_steps = steps("release-on-tag", "reject-manual-release-tags")
        checkout = guard_steps[0]["with"]
        self.assertEqual(checkout["ref"], "refs/heads/main")
        self.assertEqual(checkout["fetch-depth"], 0)
        script = guard_steps[-1]["run"]
        self.git("init", "--bare", "-q", "-b", "main", "remote.git")
        self.git("remote", "add", "origin", "remote.git")

        def tag(name: str, subject: Optional[str] = None) -> None:
            """Publish an annotated test tag with a chosen commit subject."""
            self.git(
                "commit",
                "--allow-empty",
                "-qm",
                subject or f"chore(release): cut {name}",
            )
            self.git("tag", "-a", name, "-m", "Release")
            self.git("push", "-q", "origin", f"refs/tags/{name}")

        def guard(
            name: str,
            *,
            accepted: bool,
            retained: bool,
            event_sha: Optional[str] = None,
        ) -> None:
            """Check both the workflow exit status and the remote tag state."""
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
