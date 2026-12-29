"""Compare fresh Compose installs on offline fixture inputs, using prebuilt images."""

import argparse
import json
import os
import secrets
import subprocess
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PILOT = ROOT / "scripts/catalog/query_pilot"


def baseline(directory: Path, env: dict) -> list[Path]:
    providers = {
        site: "https://fixture.invalid" for site in ("aniworld.to", "s.to", "filmo.to")
    }
    worker = dict(
        providers=providers,
        source_id="private-linux-pilot",
        canonical_sources={"tv": "skyhook", "movie": "radarr"},
        state_dir="/state",
        output_dir="/read",
        bind_host="0.0.0.0",
        publication_sources=["skyhook-v1", "radarr-skyhook-v1"],
        limits={"publish_interval_s": 300},
    )
    config = directory / "config"
    config.mkdir(mode=0o700)
    (config / "worker.json").write_text(json.dumps(worker))
    (config / "metadata-token").write_text(secrets.token_urlsafe(32))
    env.update(
        PILOT_COMMIT=env.get("HOUSEHOLD_BASELINE_TAG", "aio-baseline"),
        PILOT_CONFIG_DIR=str(config),
        PILOT_SOURCE_ID=worker["source_id"],
        PILOT_CATALOG_SITES=",".join(providers),
    )
    for site in ("ANIWORLD", "STO", "FILMO"):
        env[f"PILOT_{site}_ORIGIN"] = "https://fixture.invalid"
    return [PILOT / "server.yaml", PILOT / "self-hosted.yaml"]


def project(mode: str, directory: Path) -> dict:
    env = os.environ.copy()
    downloads = directory / "downloads"
    downloads.mkdir()
    downloads.chmod(0o777)
    env.update(
        COMPOSE_PROJECT_NAME=f"ab-bench-{secrets.token_hex(8)}",
        ANIBRIDGE_DOWNLOADS=str(downloads),
        PUID="1000",
        PGID="1000",
    )
    files = (
        baseline(directory, env)
        if mode == "baseline"
        else [ROOT / f"docker/compose.{mode}.yaml"]
    )
    overlay = directory / "fixture.yaml"
    roles = (
        "  anibridge:"
        if mode == "aio"
        else "  api:\n    ports: !reset []\n  metadata:\n    ports: !reset []\n  collector:"
    )
    overlay.write_text(f"""services:
{roles}
    ports: !reset []
    environment:
      HOUSEHOLD_FIXTURE: '1'
      PYTHONPATH: /fixture:/opt
    volumes:
      - '{HERE}/fixture/sitecustomize.py:/fixture/sitecustomize.py:ro'
networks:
  default:
    internal: true
    ipam: !reset {{}}
""")
    env["COMPOSE_FILE"] = os.pathsep.join(map(str, [*files, overlay]))
    return env


def compose(env: dict, *args: str, source: str | None = None) -> str:
    return subprocess.run(
        ["docker", "compose", *args],
        env=env,
        cwd=ROOT,
        input=source,
        stdout=subprocess.PIPE,
        text=True,
        timeout=165,
        check=True,
    ).stdout


def memory(streams: list, probe: dict) -> dict:
    # Pair samples from the same 100 ms window. Never add unrelated peaks.
    buckets = {}
    for index, stream in enumerate(streams):
        # Do not move the writer's file offset or parse an unfinished sample.
        fd = stream.fileno()
        snapshot = os.pread(fd, os.fstat(fd).st_size, 0)
        for line in snapshot.split(b"\n")[:-1]:
            at, used, publishing = json.loads(line)
            bucket = buckets.setdefault(int(at * 10), {})
            previous = bucket.get(index, (0, False))
            bucket[index] = (max(used, previous[0]), publishing or previous[1])
    peaks = {}
    for stamp, readings in buckets.items():
        if len(readings) != len(streams):
            continue
        at = stamp / 10
        if any(active for _, active in readings.values()):
            phase = "publication"
        elif at >= probe["idle"] + 1:
            phase = "idle"
        elif probe["warm"] <= at < probe["idle"]:
            phase = "normal"
        elif at < probe["warm"]:
            phase = "startup_indexing"
        else:
            continue
        total = sum(size for size, _ in readings.values())
        peaks[phase] = max(peaks.get(phase, 0), total)
    return peaks


def exercise(mode: str, env: dict, config: dict) -> dict:
    api = "anibridge" if mode == "aio" else "api"
    roles = [api] if mode == "aio" else [api, "collector", "metadata"]
    start = time.time()
    compose(env, "up", "-d", "--no-build", "--pull", "never", *roles)
    with ExitStack() as stack:
        streams = []
        monitors = []
        for role in roles:
            stream = stack.enter_context(tempfile.TemporaryFile(mode="w+"))
            streams.append(stream)
            monitor = subprocess.Popen(
                [
                    "docker",
                    "compose",
                    "exec",
                    "-T",
                    "-e",
                    "HOUSEHOLD_FIXTURE=0",
                    role,
                    "python",
                    "-c",
                    (HERE / "sample.py").read_text(),
                ],
                env=env,
                cwd=ROOT,
                stdout=stream,
                text=True,
            )
            monitors.append(monitor)
            stack.callback(monitor.wait, timeout=10)
            stack.callback(monitor.terminate)
        output = compose(
            env,
            "exec",
            "-T",
            api,
            "python",
            "-",
            source=(HERE / "probe.py").read_text(),
        )
        probe = json.loads(output.strip().splitlines()[-1])
        time.sleep(3)
        peaks = memory(streams, probe)
        if not {"idle", "startup_indexing"} <= peaks.keys():
            raise RuntimeError("missing whole-project cgroup samples")
        for monitor in monitors:
            if monitor.poll() is not None:
                raise RuntimeError("sampler exited early")
    logs = compose(env, "logs", "--no-color")
    events = [
        json.loads(line.split("HOUSEHOLD_FIXTURE_EVENT ", 1)[1])
        for line in logs.splitlines()
        if "HOUSEHOLD_FIXTURE_EVENT " in line
    ]
    assert {"/animes", "/serien", "/movies", "/v1/movie/990001"} <= {
        row["path"] for row in events
    }
    if mode != "baseline":
        for args in [("episode", "123", "1", "1"), ("movie", "990001")]:
            compose(env, "exec", "-T", api, "python", "-m", "household.prepare", *args)
    paths = ["/data", "/downloads"]
    worker = ["/config", "/state", "/read", "/demand"]
    mounts = (
        {api: paths + worker} if mode == "aio" else {api: paths, "collector": worker}
    )
    disk = {}
    for role, roots in mounts.items():
        for line in compose(env, "exec", "-T", role, "du", "-sb", *roots).splitlines():
            size, path = line.split()
            disk[path] = int(size)
    images = {config["services"][role]["image"] for role in roles}
    sizes = {
        image: int(
            subprocess.check_output(
                ["docker", "image", "inspect", "--format", "{{.Size}}", image],
                text=True,
            )
        )
        for image in images
    }
    return dict(
        mode=mode,
        ready_s=probe["ready"] - start,
        first_tv_s=probe["tv"]["at"] - start,
        first_movie_s=probe["movie"]["at"] - start,
        warm_tv_s=probe["warm_tv"]["seconds"],
        warm_movie_s=probe["warm_movie"]["seconds"],
        memory_peak_bytes=peaks,
        disk_bytes=disk,
        image_bytes=sizes,
        fixture_requests=len(events),
        attempts={name: probe[name]["attempts"] for name in ("tv", "movie")},
    )


def verify_network(env: dict) -> dict:
    config = json.loads(compose(env, "config", "--format", "json"))
    if not all(net.get("internal") for net in config["networks"].values()):
        raise RuntimeError("benchmark requires internal-only networks")
    if any(
        service.get("ports") or service.get("network_mode") not in (None, "none")
        for service in config["services"].values()
    ):
        raise RuntimeError("unexpected external network or published ports")
    return config


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=["baseline", "aio", "split"])
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        env = project(args.mode, Path(directory))
        config = verify_network(env)
        try:
            result = exercise(args.mode, env, config)
        finally:
            compose(env, "down", "--volumes", "--timeout", "90")
    data = json.dumps(result, indent=2)
    if args.output:
        args.output.write_text(data + "\n")
    print(data)


if __name__ == "__main__":
    main()
