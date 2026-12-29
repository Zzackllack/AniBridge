"""Offline switch between household presets on a disposable set of volumes."""

import secrets
import tempfile
from pathlib import Path

from bench import compose, project, verify_network


def exercise(mode: str, env: dict) -> str:
    service = "anibridge" if mode == "aio" else "api"

    def run(*args: str) -> str:
        return compose(env, "exec", "-T", "-e", "HOUSEHOLD_FIXTURE=0", service, *args)

    compose(env, "up", "--wait", "--wait-timeout", "65", "--pull", "never")
    if mode == "split":
        # Compose reruns the one-shot initializer while both writers are live.
        compose(env, "up", "-d", "--pull", "never")
    else:
        # Last-good reads must also work without a running collector.
        compose(env, "exec", "-T", service, "supervisorctl", "stop", "collector")
    for args in [("episode", "123", "1", "1"), ("movie", "990001")]:
        print(run("python", "-m", "household.prepare", *args))
    return run("sha256sum", "/config/metadata-token", "/data/credentials.json")


def main() -> None:
    name = f"ab-switch-{secrets.token_hex(8)}"
    previous = None
    with tempfile.TemporaryDirectory() as directory:
        for index, mode in enumerate(("split", "aio", "split")):
            scratch = Path(directory) / str(index)
            scratch.mkdir()
            env = project(mode, scratch)
            env["COMPOSE_PROJECT_NAME"] = name
            env["ANIBRIDGE_DOWNLOADS"] = str(Path(directory) / "0/downloads")
            verify_network(env)
            try:
                current = exercise(mode, env)
                if previous is not None and current != previous:
                    raise RuntimeError("installation identity changed")
                previous = current
            finally:
                # A subsequent step only starts after all writers have stopped.
                compose(env, "down", "--timeout", "90")
        compose(env, "down", "--volumes")
    print("Split → AIO → split preserved credentials and verified results")


if __name__ == "__main__":
    main()
