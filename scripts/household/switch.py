"""Offline switch between household presets on a disposable set of volumes."""

import json
import secrets
import tempfile
from pathlib import Path

from bench import compose, project, verify_network
from bench_probes import run_probe


def change_profile(env: dict, mode: str, settings: dict, index: int) -> None:
    service = "anibridge" if mode == "aio" else "initialize"
    command = ("run", "--rm", "--no-deps", "-T", "--entrypoint", "python")

    def snapshot(action: str) -> str:
        return compose(
            env,
            *command,
            "--user",
            "1000:1000",
            service,
            "-",
            action,
            str(980000 + index),
            source=Path(__file__).with_name("switch_state.py").read_text(),
        )

    before = snapshot("seed")
    compose(
        env,
        *command,
        service,
        "-m",
        "household.configure",
        "apply",
        source=json.dumps(settings),
    )
    compose(env, *command, service, "-m", "household.bootstrap", mode)
    if snapshot("check") != before:
        raise RuntimeError(
            "stopped update changed pending demand, retry clocks or publication pointers"
        )


def exercise(mode: str, env: dict, expected: str) -> tuple[str, dict]:
    service = "anibridge" if mode == "aio" else "api"

    def run(*args: str) -> str:
        return compose(env, "exec", "-T", "-e", "HOUSEHOLD_FIXTURE=0", service, *args)

    compose(env, "up", "--wait", "--wait-timeout", "65", "--pull", "never")
    print(run("python", "-m", "household.status"))
    if mode == "split":
        # Compose reruns the one-shot initializer while both writers are live.
        compose(env, "up", "-d", "--pull", "never")
    else:
        # Last-good reads must also work without a running collector.
        compose(env, "exec", "-T", service, "supervisorctl", "stop", "collector")
    worker = json.loads(run("cat", "/config/worker.json"))
    settings = json.loads(run("cat", "/config/settings.json"))
    if (
        worker["indexing_profile"] != expected
        or settings["indexing_profile"] != expected
    ):
        raise RuntimeError("stopped profile change was not applied")
    for args in [
        ("episode", "123", "1", "1"),
        ("movie", "990001"),
        ("season", "123", "1"),
    ]:
        print(run("python", "-m", "household.prepare", *args))
    identity = run("sha256sum", "/config/metadata-token", "/data/credentials.json")
    releases = run_probe(env, service, ["--mode", "identity"], timeout=130)
    return identity + json.dumps(releases, sort_keys=True), settings


def main() -> None:
    name = f"ab-switch-{secrets.token_hex(8)}"
    previous = None
    settings = None
    profiles = ("balanced", "lightweight", "complete")
    with tempfile.TemporaryDirectory() as directory:
        for index, mode in enumerate(("split", "aio", "split")):
            scratch = Path(directory) / str(index)
            scratch.mkdir()
            env = project(mode, scratch)
            env["COMPOSE_PROJECT_NAME"] = name
            env["ANIBRIDGE_DOWNLOADS"] = str(Path(directory) / "0/downloads")
            verify_network(env)
            try:
                if settings is not None:
                    settings["indexing_profile"] = profiles[index]
                    change_profile(env, mode, settings, index)
                current, settings = exercise(mode, env, profiles[index])
                if previous is not None and current != previous:
                    raise RuntimeError("installation identity or release GUIDs changed")
                previous = current
            finally:
                # A subsequent step only starts after all writers have stopped.
                compose(env, "down", "--timeout", "90")
        compose(env, "down", "--volumes")
    print("Split → AIO → split preserved credentials and verified results")


if __name__ == "__main__":
    main()
