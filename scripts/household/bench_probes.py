"""Run bounded probes inside an isolated household Compose project."""

import json
import queue
import subprocess
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PROBE_SOURCE = (HERE / "probe.py").read_text()
OBSERVE_SOURCE = (HERE / "observe.py").read_text()


def compose(
    env: dict, *args: str, source: str | None = None, timeout: float = 165
) -> str:
    return subprocess.run(
        ["docker", "compose", *args],
        env=env,
        cwd=ROOT,
        input=source,
        stdout=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=True,
    ).stdout


def parse_probe_output(text: str, returncode: int) -> dict:
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
            except ValueError:
                break
            if (
                returncode != 0
                and "results" not in payload
                and payload.get("status") is None
            ):
                raise RuntimeError(f"probe failed ({returncode}): {text[-2000:]}")
            return payload
    raise RuntimeError(f"probe produced no JSON ({returncode}): {text[-2000:]}")


def run_probe(env: dict, api: str, args: list[str], *, timeout: float = 60) -> dict:
    output = compose(
        env,
        "exec",
        "-T",
        api,
        "python",
        "-",
        *args,
        source=PROBE_SOURCE,
        timeout=timeout,
    )
    return parse_probe_output(output, 0)


def run_observe(env: dict, role: str, args: list[str], *, timeout: float = 60) -> dict:
    output = compose(
        env,
        "exec",
        "-T",
        role,
        "python",
        "-",
        *args,
        source=OBSERVE_SOURCE,
        timeout=timeout,
    )
    return parse_probe_output(output, 0)


class ProbeProcess:
    """Run probe.py asynchronously and consume its streaming marker lines."""

    def __init__(self, env: dict, api: str, args: list[str]) -> None:
        self.proc = subprocess.Popen(
            ["docker", "compose", "exec", "-T", api, "python", "-", *args],
            env=env,
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        self.proc.stdin.write(PROBE_SOURCE)
        self.proc.stdin.close()
        self.lines: list[str] = []
        self.requested: set[str] = set()
        self.failures: set[str] = set()
        self.result: dict | None = None
        self.queue: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self) -> None:
        try:
            for line in self.proc.stdout:
                self.queue.put(line)
        finally:
            self.queue.put(None)

    def _record_marker(self, line: str) -> None:
        stripped = line.strip()
        if stripped.startswith("PROBE_REQUEST "):
            parts = stripped.split()
            if len(parts) >= 2:
                self.requested.add(parts[1])
        elif stripped.startswith("PROBE_FAILURE "):
            parts = stripped.split()
            if len(parts) >= 2 and parts[1] not in self.requested:
                self.failures.add(parts[1])

    def _consume_terminal(self) -> bool:
        try:
            returncode = self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            return False
        try:
            self.result = parse_probe_output("".join(self.lines), returncode)
        except RuntimeError:
            return False
        return True

    def wait_for_prefix_count(
        self, prefix: str, count: int, *, timeout: float
    ) -> list[str]:
        matches = []
        deadline = time.monotonic() + timeout
        while len(self.requested | self.failures) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.proc.kill()
                raise TimeoutError(
                    f"timed out waiting for {count} {prefix.strip()} lines"
                )
            try:
                line = self.queue.get(timeout=remaining)
            except queue.Empty:
                self.proc.kill()
                raise TimeoutError(
                    f"timed out waiting for {count} {prefix.strip()} lines"
                ) from None
            if line is None:
                if self._consume_terminal():
                    return matches
                raise RuntimeError(
                    "probe exited before markers:\n" + "".join(self.lines)
                )
            self.lines.append(line)
            found = line.count(prefix)
            if found:
                matches.extend([line.strip()] * found)
            self._record_marker(line)
        return matches

    def finish(self, *, timeout: float = 60) -> dict:
        if self.result is not None:
            return self.result
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.proc.kill()
                raise TimeoutError("probe did not finish")
            try:
                line = self.queue.get(timeout=remaining)
            except queue.Empty:
                self.proc.kill()
                raise TimeoutError("probe did not finish") from None
            if line is None:
                break
            self.lines.append(line)
        try:
            returncode = self.proc.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            self.proc.kill()
            raise TimeoutError("probe did not exit") from None
        self.result = parse_probe_output("".join(self.lines), returncode)
        return self.result
