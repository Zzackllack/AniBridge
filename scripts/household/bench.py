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

from bench_probes import PROBE_SOURCE, ProbeProcess, compose, run_observe, run_probe
from bench_metrics import (
    ALL_CASES,
    case_summary,
    queue_summary,
    memory_extended,
    parse_fixture_events,
    phase_summary,
    summarize_events,
)

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PILOT = ROOT / "scripts/catalog/query_pilot"
SAMPLE_SOURCE = (HERE / "sample.py").read_text()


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


def project(
    mode: str,
    directory: Path,
    *,
    extended: bool = False,
    provider_latency_ms: int = 150,
    canonical_latency_ms: int = 200,
) -> dict:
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
    extra_env = ""
    extra_volumes = ""
    if extended:
        control = directory / "control"
        control.mkdir()
        # The container runs as UID 1000, which can differ from the host owner.
        control.chmod(0o777)
        extra_env = (
            "      HOUSEHOLD_FIXTURE_SCENARIOS: '1'\n"
            "      HOUSEHOLD_FIXTURE_GATES: '1'\n"
            f"      HOUSEHOLD_FIXTURE_PROVIDER_LATENCY_MS: '{provider_latency_ms}'\n"
            f"      HOUSEHOLD_FIXTURE_CANONICAL_LATENCY_MS: '{canonical_latency_ms}'\n"
        )
        extra_volumes = f"      - '{control}:/control'\n"
    overlay.write_text(f"""services:
{roles}
    ports: !reset []
    environment:
      HOUSEHOLD_FIXTURE: '1'
      PYTHONPATH: /fixture:/opt
{extra_env}    volumes:
      - '{HERE}/fixture/sitecustomize.py:/fixture/sitecustomize.py:ro'
{extra_volumes}networks:
  default:
    internal: true
    ipam: !reset {{}}
""")
    env["COMPOSE_FILE"] = os.pathsep.join(map(str, [*files, overlay]))
    return env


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
                    SAMPLE_SOURCE,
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
            source=PROBE_SOURCE,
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


def apply_resources(
    env: dict,
    directory: Path,
    config: dict,
    *,
    cpuset: str | None,
    memory_limit: str | None,
) -> dict:
    if not cpuset and not memory_limit:
        return config
    services = {}
    for name in config["services"]:
        spec = {}
        if cpuset:
            spec["cpuset"] = cpuset
        if memory_limit:
            spec["mem_limit"] = memory_limit
            spec["memswap_limit"] = memory_limit
        services[name] = spec
    overlay = directory / "resources.json"
    overlay.write_text(json.dumps({"services": services}))
    env["COMPOSE_FILE"] = env["COMPOSE_FILE"] + os.pathsep + str(overlay)
    updated = verify_network(env)
    if cpuset and not all(
        service.get("cpuset") == cpuset for service in updated["services"].values()
    ):
        raise RuntimeError("cpuset resource overlay was not applied")
    return updated


def render_constraints(config: dict) -> dict:
    return {
        name: {
            key: service.get(key)
            for key in (
                "image",
                "cpus",
                "mem_limit",
                "memswap_limit",
                "pids_limit",
                "cpuset",
            )
        }
        for name, service in config["services"].items()
    }


def write_release(control: Path, tag: str) -> float:
    control.mkdir(parents=True, exist_ok=True)
    (control / f"release-{tag}").write_text(str(time.time()))
    return time.time()


GATE_MARKERS = {
    "listing": (
        "seen-listing-aniworld.to",
        "seen-listing-s.to",
        "seen-listing-filmo.to",
    ),
    "title-known": (
        "seen-title-known-aniworld.to",
        "seen-title-known-s.to",
    ),
    "offers-mapped": (
        "seen-offers-mapped-aniworld.to",
        "seen-offers-mapped-s.to",
    ),
}


def wait_for_markers(
    control: Path, markers: tuple[str, ...], *, timeout: float = 30.0
) -> None:
    deadline = time.monotonic() + timeout
    pending = [name for name in markers if not (control / name).exists()]
    while pending:
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"fixture gates not reached before timeout: {sorted(pending)}"
            )
        time.sleep(0.05)
        pending = [name for name in pending if not (control / name).exists()]


def exercise_extended(
    mode: str,
    env: dict,
    config: dict,
    control: Path,
    *,
    settle_timeout: float = 45.0,
) -> tuple[dict, str]:
    api = "anibridge" if mode == "aio" else "api"
    collector = api if mode == "aio" else "collector"
    roles = [api] if mode == "aio" else [api, "collector", "metadata"]
    start = time.time()
    case_data = {case: {"attempts": []} for case in ALL_CASES}
    timeline: dict[str, float] = {"start": start}
    gates = {"listing": False, "title-known": False, "offers-mapped": False}
    compose(env, "up", "-d", "--no-build", "--pull", "never", *roles)
    try:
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
                        SAMPLE_SOURCE,
                    ],
                    env=env,
                    cwd=ROOT,
                    stdout=stream,
                    text=True,
                )
                monitors.append(monitor)
                stack.callback(monitor.wait, timeout=10)
                stack.callback(monitor.terminate)

            health = run_probe(env, api, ["--mode", "health"], timeout=90)
            ready = health["ready"]
            timeline["ready"] = ready

            def record(case: str, phase: str, result: dict) -> dict:
                item = dict(result)
                item["phase"] = phase
                case_data[case]["attempts"].append(item)
                return item

            def settle(case: str) -> dict | None:
                attempts = case_data[case]["attempts"]
                if attempts and attempts[-1].get("complete"):
                    return attempts[-1]
                deadline = time.time() + settle_timeout
                while time.time() < deadline:
                    retry_started = time.time()
                    try:
                        result = run_probe(
                            env,
                            api,
                            ["--mode", "request", "--case", case],
                            timeout=30,
                        )
                    except (
                        subprocess.CalledProcessError,
                        subprocess.TimeoutExpired,
                        RuntimeError,
                    ):
                        retry_ended = time.time()
                        result = {
                            "case": case,
                            "started": retry_started,
                            "ended": retry_ended,
                            "seconds": retry_ended - retry_started,
                            "status": None,
                            "items": 0,
                            "correct": False,
                            "complete": False,
                            "error": "probe_failed",
                        }
                    record(case, "cold_retry", result)
                    if result.get("complete"):
                        return result
                    time.sleep(0.5)
                return None

            # 1. Simultaneous truly-cold TV and movie requests before listings exist.
            initial_probe = ProbeProcess(
                env,
                api,
                ["--mode", "concurrent", "--cases", "tv_example,movie"],
            )
            initial_probe.wait_for_prefix_count("PROBE_REQUEST ", 2, timeout=15)
            if initial_probe.result is None and not initial_probe.failures:
                wait_for_markers(control, GATE_MARKERS["listing"])
            gates["listing"] = True
            timeline["listing_released_at"] = write_release(control, "listing")
            initial = initial_probe.finish(timeout=40)
            for case in ("tv_example", "movie"):
                result = initial["results"].get(case)
                if result is None:
                    result = {
                        "case": case,
                        "status": None,
                        "items": 0,
                        "correct": False,
                        "complete": False,
                        "error": "missing_concurrent_result",
                    }
                record(case, "cold_initial", result)
            timeline["initial_completed_at"] = time.time()
            initial_settled = {}
            for case in ("tv_example", "movie"):
                settled = case_data[case]["attempts"][-1]
                if not settled.get("complete"):
                    settled = settle(case)
                if settled and settled.get("complete"):
                    settled_at = settled.get("ended", time.time())
                    initial_settled[case] = settled_at
                    timeline[f"{case}_settled_at"] = settled_at
            if len(initial_settled) == 2:
                timeline["initial_settled_at"] = max(initial_settled.values())

            # 2. Known title from the listing whose details are still held.
            known_probe = ProbeProcess(
                env, api, ["--mode", "request", "--case", "tv_known"]
            )
            known_probe.wait_for_prefix_count("PROBE_REQUEST ", 1, timeout=10)
            if known_probe.result is None and not known_probe.failures:
                wait_for_markers(control, GATE_MARKERS["title-known"])
            gates["title-known"] = True
            timeline["known_title_released_at"] = write_release(control, "title-known")
            known_result = known_probe.finish(timeout=35)
            timeline["tv_known_request_started"] = known_result.get(
                "started", time.time()
            )
            record("tv_known", "cold_initial", known_result)
            if not known_result.get("complete"):
                known_result = settle("tv_known") or known_result
            if known_result.get("complete"):
                timeline["tv_known_settled_at"] = known_result.get(
                    "ended", time.time()
                )

            # 3. Mapped title with offers still held.
            mapping = run_observe(
                env,
                collector,
                [
                    "wait-mapping",
                    "--namespace",
                    "tvdb",
                    "--external-id",
                    "125",
                    "--provider",
                    "aniworld.to",
                    "--provider",
                    "s.to",
                    "--timeout",
                    "60",
                ],
                timeout=70,
            )
            if not mapping["ok"]:
                raise RuntimeError("mapped scenario never reached canonical mapping")
            timeline["mapped_observed_at"] = mapping["at"]
            mapped_probe = ProbeProcess(
                env, api, ["--mode", "request", "--case", "tv_mapped"]
            )
            mapped_probe.wait_for_prefix_count("PROBE_REQUEST ", 1, timeout=10)
            timeline["tv_mapped_request_started"] = time.time()
            mapped_result = mapped_probe.finish(timeout=35)
            record("tv_mapped", "cold_initial", mapped_result)
            timeline["tv_mapped_initial_finished_at"] = time.time()
            if mapped_probe.result is None and not mapped_probe.failures:
                wait_for_markers(control, GATE_MARKERS["offers-mapped"])
            gates["offers-mapped"] = True
            timeline["mapped_offers_released_at"] = write_release(
                control, "offers-mapped"
            )
            if not mapped_result.get("complete"):
                mapped_result = settle("tv_mapped") or mapped_result
            if mapped_result.get("complete"):
                timeline["tv_mapped_settled_at"] = mapped_result.get(
                    "ended", time.time()
                )

            # 4. Warm hits and no upstream churn during them.
            warm_start = time.time()
            warm = run_probe(
                env,
                api,
                [
                    "--mode",
                    "concurrent",
                    "--cases",
                    ",".join(ALL_CASES),
                ],
                timeout=60,
            )
            warm_end = time.time()
            for case in ALL_CASES:
                result = warm["results"].get(case)
                if result is None:
                    result = {
                        "case": case,
                        "status": None,
                        "items": 0,
                        "correct": False,
                        "complete": False,
                        "error": "missing_warm_result",
                    }
                record(case, "warm", result)
            demand = run_probe(env, api, ["--mode", "demand"], timeout=20)
            snapshot = run_observe(env, collector, ["snapshot"], timeout=30)
            idle_start = time.time()
            time.sleep(3)
            end = time.time()
            peaks, detailed_memory, role_memory = memory_extended(
                streams,
                roles,
                start,
                ready,
                warm_start,
                idle_start,
                end,
                timeline,
            )
            for monitor in monitors:
                if monitor.poll() is not None:
                    raise RuntimeError("sampler exited early")

        logs = compose(env, "logs", "--no-color")
        events = parse_fixture_events(logs)
        warm_new_events = [
            event
            for event in events
            if event.get("kind") in {"provider_start", "canonical_start"}
            and isinstance(event.get("started"), (int, float))
            and warm_start <= event["started"] <= warm_end
        ]
        required = {"/animes", "/serien", "/movies", "/v1/movie/990001"}
        if not required <= {event.get("path") for event in events}:
            raise RuntimeError(
                f"fixture did not observe expected discovery paths: {sorted(required)}"
            )
        event_summary = summarize_events(events, start)
        phases = phase_summary(events, start, snapshot)

        disk_paths = ["/data", "/downloads"]
        worker_paths = ["/config", "/state", "/read", "/demand"]
        mounts = (
            {api: disk_paths + worker_paths}
            if mode == "aio"
            else {api: disk_paths, "collector": worker_paths}
        )
        disk = {}
        for role, roots in mounts.items():
            for line in compose(
                env, "exec", "-T", role, "du", "-sb", *roots
            ).splitlines():
                size, path = line.split()
                disk[path] = int(size)
        images = {config["services"][role]["image"] for role in roles}
        image_sizes = {}
        image_revisions = {}
        for image in images:
            image_sizes[image] = int(
                subprocess.check_output(
                    ["docker", "image", "inspect", "--format", "{{.Size}}", image],
                    text=True,
                )
            )
            try:
                labels = json.loads(
                    subprocess.check_output(
                        [
                            "docker",
                            "image",
                            "inspect",
                            "--format",
                            "{{json .Config.Labels}}",
                            image,
                        ],
                        text=True,
                    )
                )
            except (subprocess.CalledProcessError, ValueError):
                labels = {}
            image_revisions[image] = (labels or {}).get(
                "org.opencontainers.image.revision"
            )

        cases, costs = case_summary(case_data, start, events, event_summary)
        initial_requests = [
            case_data[case]["attempts"][0]
            for case in ("tv_example", "movie")
            if case_data[case]["attempts"]
        ]
        skew = None
        if len(initial_requests) == 2:
            started = [
                attempt.get("started")
                for attempt in initial_requests
                if isinstance(attempt.get("started"), (int, float))
            ]
            if len(started) == 2:
                skew = abs(started[0] - started[1])
        extended = {
            "schema": 1,
            "cases": cases,
            "simultaneous_initial": {
                "cases": ["tv_example", "movie"],
                "start_skew_s": skew,
                "results": {
                    case: case_data[case]["attempts"][0]
                    for case in ("tv_example", "movie")
                    if case_data[case]["attempts"]
                },
            },
            "timeline": {key: value for key, value in timeline.items()},
            "gates": {
                "released": gates,
                "markers": sorted(
                    path.name
                    for path in control.iterdir()
                    if path.name.startswith("seen-")
                )
                if control.exists()
                else [],
            },
            "phases": phases,
            "attempts": {
                "same_request_correct": costs["original_correct"],
                "same_request_complete": costs["original_complete"],
                "original_requests": costs["original_requests"],
                "cold_attempts_total": costs["attempts_total"],
                "cold_attempts_miss": costs["attempts_miss"],
                "cold_attempts_incomplete": costs["attempts_incomplete"],
            },
            "costs": costs,
            "events": {
                **event_summary,
                "all": events,
            },
            "queue": queue_summary(demand, start),
            "state": snapshot,
            "memory_phases": {
                "total_peak_bytes": detailed_memory,
                "role_peak_bytes": role_memory,
            },
            "warm": {
                "started_at": warm_start,
                "ended_at": warm_end,
                "new_upstream_events_during_warm": len(warm_new_events),
                "results": warm.get("results", {}),
            },
        }

        first_tv = cases["tv_example"]["first_correct_from_start_s"]
        first_movie = cases["movie"]["first_correct_from_start_s"]
        result = {
            "mode": mode,
            "ready_s": ready - start,
            "first_tv_s": first_tv,
            "first_movie_s": first_movie,
            "warm_tv_s": cases["tv_example"]["warm_seconds"],
            "warm_movie_s": cases["movie"]["warm_seconds"],
            "memory_peak_bytes": peaks,
            "disk_bytes": disk,
            "image_bytes": image_sizes,
            "image_revisions": image_revisions,
            "fixture_requests": sum(
                1
                for event in events
                if event.get("kind") in {"provider", "canonical"}
            ),
            "attempts": {
                "tv": [
                    [attempt.get("status"), attempt.get("items")]
                    for attempt in case_data["tv_example"]["attempts"]
                    if attempt.get("phase") != "warm"
                ],
                "movie": [
                    [attempt.get("status"), attempt.get("items")]
                    for attempt in case_data["movie"]["attempts"]
                    if attempt.get("phase") != "warm"
                ],
            },
            "extended": extended,
        }
        return result, logs
    finally:
        # Release every fixture gate so a failed or timed-out run can stop cleanly.
        for tag in ("listing", "title-known", "offers-mapped"):
            try:
                write_release(control, tag)
            except OSError:
                pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=["baseline", "aio", "split"])
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--scenario",
        choices=["auto", "legacy", "extended"],
        default="auto",
        help="extended is the default for household aio/split modes",
    )
    parser.add_argument("--cpuset", help="pin every service to this fixed CPU set")
    parser.add_argument(
        "--memory-limit",
        help="fixed per-service memory and memory+swap limit, e.g. 2g",
    )
    parser.add_argument(
        "--source", help="optional source revision recorded in the result"
    )
    parser.add_argument(
        "--expect-profile",
        choices=("legacy", "balanced", "complete", "lightweight"),
        help="fail if the generated worker policy differs from this profile",
    )
    parser.add_argument("--logs-output", type=Path)
    args = parser.parse_args()
    scenario = args.scenario
    if scenario == "auto":
        scenario = "extended" if args.mode in ("aio", "split") else "legacy"
    if scenario == "extended" and args.mode == "baseline":
        parser.error("extended scenario supports household aio and split modes")
    with tempfile.TemporaryDirectory() as directory:
        directory_path = Path(directory)
        env = project(
            args.mode,
            directory_path,
            extended=scenario == "extended",
        )
        config = verify_network(env)
        config = apply_resources(
            env,
            directory_path,
            config,
            cpuset=args.cpuset,
            memory_limit=args.memory_limit,
        )
        logs = None
        try:
            if scenario == "extended":
                result, logs = exercise_extended(
                    args.mode, env, config, directory_path / "control"
                )
            else:
                result = exercise(args.mode, env, config)
                if args.logs_output:
                    logs = compose(env, "logs", "--no-color")
            if args.mode == "baseline":
                result["indexing_profile"] = "legacy"
            else:
                service = "anibridge" if args.mode == "aio" else "api"
                worker = json.loads(
                    compose(env, "exec", "-T", service, "cat", "/config/worker.json")
                )
                result["indexing_profile"] = worker.get("indexing_profile", "legacy")
        finally:
            compose(env, "down", "--volumes", "--timeout", "90")
    if args.cpuset:
        result["cpuset"] = args.cpuset
    if args.memory_limit:
        result["memory_limit"] = args.memory_limit
    if args.source:
        result["source"] = args.source
    result["constraints"] = render_constraints(config)
    data = json.dumps(result, indent=2)
    if args.output:
        args.output.write_text(data + "\n")
    if args.logs_output and logs is not None:
        args.logs_output.parent.mkdir(parents=True, exist_ok=True)
        args.logs_output.write_text(logs)
    print(data)
    if args.expect_profile and result.get("indexing_profile") != args.expect_profile:
        raise SystemExit("unexpected indexing profile")
    if scenario == "extended":
        evidence = result["extended"]
        if evidence["warm"]["new_upstream_events_during_warm"]:
            raise SystemExit("warm reads triggered new upstream traffic")
        phases = evidence["phases"]
        if phases["first_inventory_s"] is None or phases["first_publication_s"] is None:
            raise SystemExit("missing inventory or publication evidence")
        if {m["provider"] for m in phases["mappings"]} != {
            "aniworld.to",
            "s.to",
            "filmo.to",
        }:
            raise SystemExit("missing canonical mapping evidence")
        for name, case in result["extended"]["cases"].items():
            if any(
                item.get("error") or item.get("status") not in (200, 429, 503)
                for item in case["attempts"]
            ):
                raise SystemExit(f"{name} returned invalid evidence")
            if not case["settled"] or not case["warm_matches_settled"]:
                raise SystemExit(f"{name} failed to settle with stable GUIDs")
            if case["first_correct_from_start_s"] > 120 or case["warm_seconds"] >= 0.5:
                raise SystemExit(f"{name} exceeded the controlled latency budget")


if __name__ == "__main__":
    main()
