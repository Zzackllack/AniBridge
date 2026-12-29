import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts.release import cut_release


def test_bump_version_semver() -> None:
    assert cut_release.bump_version("2.4.8", "patch") == "2.4.9"
    assert cut_release.bump_version("2.4.8", "minor") == "2.5.0"
    assert cut_release.bump_version("2.4.8", "major") == "3.0.0"


def test_apply_release_plan_updates_version_surfaces(
    tmp_path: Path, monkeypatch
) -> None:
    version_file = tmp_path / "VERSION"
    pyproject_file = tmp_path / "pyproject.toml"
    lock_file = tmp_path / "uv.lock"
    openapi_file = tmp_path / "openapi.json"
    package_file = tmp_path / "package.json"

    version_file.write_text("2.4.8\n", encoding="utf-8")
    pyproject_file.write_text('version = "2.4.8"\n', encoding="utf-8")
    dependency = '[[package]]\nname = "other"\nversion = "2.4.8"\n'
    lock_file.write_text(
        dependency + '[[package]]\nname = "anibridge"\nversion = "2.4.7"\n',
        encoding="utf-8",
    )
    openapi_file.write_text('{\n  "version": "2.4.8"\n}\n', encoding="utf-8")
    package_file.write_text(
        '{\n  "version": "2.4.8",\n  "private": true\n}\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(cut_release, "VERSION_FILE", version_file)
    monkeypatch.setattr(cut_release, "PYPROJECT_FILE", pyproject_file)
    monkeypatch.setattr(cut_release, "OPENAPI_FILE", openapi_file)
    monkeypatch.setattr(cut_release, "DOCS_PACKAGE_FILE", package_file)

    plan = cut_release.ReleasePlan(
        previous_version="2.4.8",
        next_version="2.4.9",
        release_type="patch",
        release_tag="v2.4.9",
        previous_tag="v2.4.8",
        files=("VERSION", "pyproject.toml", "uv.lock", "openapi.json", "package.json"),
    )
    cut_release.apply_release_plan(plan)

    assert version_file.read_text(encoding="utf-8") == "2.4.9\n"
    assert pyproject_file.read_text(encoding="utf-8") == 'version = "2.4.9"\n'
    assert lock_file.read_text(encoding="utf-8") == (
        dependency + '[[package]]\nname = "anibridge"\nversion = "2.4.9"\n'
    )
    assert '"version": "2.4.9"' in openapi_file.read_text(encoding="utf-8")
    assert '"version": "2.4.9",' in package_file.read_text(encoding="utf-8")


def test_failed_lock_check_prevents_release_refs(tmp_path: Path, monkeypatch) -> None:
    """Validate the bumped files before creating the release commit or tag."""
    version = tmp_path / "VERSION"
    version.write_text("2.6.0\n", encoding="utf-8")
    monkeypatch.setattr(cut_release, "VERSION_FILE", version)
    monkeypatch.setattr(cut_release, "git_output", lambda *args: "")
    apply = Mock()
    git = Mock()
    monkeypatch.setattr(cut_release, "apply_release_plan", apply)
    monkeypatch.setattr(cut_release, "run_git", git)

    def reject_lock(
        command: list[str], *, cwd: Path, check: bool, timeout: int
    ) -> None:
        """Simulate uv rejecting a stale lockfile after the bump."""
        apply.assert_called_once()
        assert command == ["uv", "lock", "--check", "--offline"]
        assert cwd == cut_release.PYPROJECT_FILE.parent
        assert check and timeout > 0
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(cut_release.subprocess, "run", reject_lock)
    with pytest.raises(subprocess.CalledProcessError):
        cut_release.main(["--release-type", "patch", "--apply", "--commit", "--tag"])
    git.assert_not_called()


def test_main_outputs_release_plan_json(tmp_path: Path, monkeypatch) -> None:
    version_file = tmp_path / "VERSION"
    output_path = tmp_path / "release-plan.json"
    version_file.write_text("9.8.7\n", encoding="utf-8")

    monkeypatch.setattr(cut_release, "VERSION_FILE", version_file)
    monkeypatch.setattr(cut_release, "git_output", lambda *args, **kwargs: "")

    exit_code = cut_release.main(
        ["--release-type", "patch", "--output-json", str(output_path)]
    )

    assert exit_code == 0
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert "apps/api/uv.lock" in payload["files"]
    assert payload["next_version"] == "9.8.8"
    assert payload["release_tag"] == "v9.8.8"


def test_build_release_plan_prefers_matching_current_version_tag(monkeypatch) -> None:
    monkeypatch.setattr(
        cut_release,
        "git_output",
        lambda *args, timeout=30: (
            "v9.8.7" if args == ("tag", "-l", "v9.8.7") else "v9.9.0\nv9.8.7\n"
        ),
    )
    monkeypatch.setattr(
        cut_release,
        "VERSION_FILE",
        Path("/tmp/anibridge-version-test"),
    )
    cut_release.VERSION_FILE.write_text("9.8.7\n", encoding="utf-8")

    plan = cut_release.build_release_plan("patch")

    assert plan.previous_tag == "v9.8.7"
