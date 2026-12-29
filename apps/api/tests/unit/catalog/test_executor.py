"""Subprocess supervision tests, separate from provider or media import proof."""

import asyncio
import os
import sys

import pytest
from app.catalog.executor import SubprocessExecutor


def test_executor_passes_runtime_settings_without_api_credentials(
    tmp_path, monkeypatch
):
    settings = {
        "HOME": str(tmp_path / "existing-home"),
        "PYTHONPATH": str(tmp_path),
        "SSL_CERT_FILE": str(tmp_path / "ca.pem"),
    }
    credentials = (
        "CATALOG_API_TOKEN",
        "CATALOG_API_TOKEN_FILE",
        "INDEXER_API_KEY",
        "MANAGEMENT_API_TOKEN",
        "QBIT_PASSWORD",
        "STRM_PROXY_SECRET",
        "HTTPS_PROXY",
        "PROVIDER_PREMIUM_TOKEN",
    )
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    for key in credentials:
        monkeypatch.setenv(key, "test-fixture")
    expected = {
        **settings,
        "MALLOC_ARENA_MAX": "1",
        "ANIBRIDGE_SUPERVISOR_PID": str(os.getpid()),
    }
    script = (
        "import os;"
        f"assert not set({credentials!r}) & os.environ.keys();"
        f"assert all(os.environ[k] == v for k, v in {expected!r}.items())"
    )
    assert (
        asyncio.run(
            SubprocessExecutor({}, (), tmp_path)._run(
                "timeit", ["-n", "1", "-r", "1", script], deadline=5
            )
        )
        == 0
    )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux child enforcement")
def test_cancellation_reaps_transfer_process(tmp_path):
    executor = SubprocessExecutor({}, (), tmp_path)

    async def scenario():
        started = asyncio.get_running_loop().time()
        task = asyncio.create_task(
            executor._run(
                "timeit", ["-n", "1", "-r", "1", "import time; time.sleep(60)"]
            )
        )
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert asyncio.get_running_loop().time() - started < 2

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux child enforcement")
def test_deadline_stops_stalled_child(tmp_path):
    executor = SubprocessExecutor({}, (), tmp_path)

    async def scenario():
        started = asyncio.get_running_loop().time()
        with pytest.raises(TimeoutError):
            await executor._run(
                "timeit",
                ["-n", "1", "-r", "1", "import time; time.sleep(60)"],
                deadline=0.1,
            )
        assert asyncio.get_running_loop().time() - started < 2

    asyncio.run(scenario())


def test_absolute_deadline_overrides_continuous_activity_growth(tmp_path):
    # Activity growth alone can keep a stuck remux alive forever (one byte per
    # poll). The absolute deadline must win even though the artifact changes.
    executor = SubprocessExecutor({}, (), tmp_path)
    activity = tmp_path / "verified.mkv"
    # The supervisor can kill the child mid-write. Append without buffering so
    # earlier progress stays visible even when the child never closes the file.
    script = (
        "import time\n"
        f"with open({str(activity)!r}, 'ab', buffering=0) as output:\n"
        "    for _ in range(100):\n"
        "        output.write(b'x')\n"
        "        time.sleep(0.05)"
    )

    async def scenario():
        with pytest.raises(TimeoutError, match="local media phase deadline"):
            await executor._run(
                "timeit",
                ["-n", "1", "-r", "1", script],
                activity=activity,
                deadline=0.8,
            )

    asyncio.run(scenario())
    assert activity.stat().st_size > 1


def test_diagnostic_pipe_deadline_reaps_descendants_after_child_exit(tmp_path):
    import json

    diagnostic = tmp_path / "failure.json"
    script = (
        "import subprocess,sys;"
        "subprocess.Popen([sys.executable,'-c','import time;time.sleep(5)'])"
    )
    executor = SubprocessExecutor({}, (), tmp_path)
    with pytest.raises(TimeoutError, match="diagnostic pipes did not close"):
        asyncio.run(
            executor._run(
                "timeit",
                ["-n", "1", "-r", "1", script],
                deadline=4,
                diagnostic=diagnostic,
            )
        )
    assert json.loads(diagnostic.read_text())["reason"] == "diagnostic_drain_deadline"


def test_bounded_cleanup_timeout_does_not_mask_the_original_fault(
    tmp_path, monkeypatch
):
    import inspect
    import json

    import app.catalog.executor as executor_module

    class Proxy:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        async def wait_for(self, awaitable, timeout):
            if timeout == 2:
                if inspect.iscoroutine(awaitable):
                    awaitable.close()
                raise TimeoutError("synthetic unreapable child")
            return await asyncio.wait_for(awaitable, timeout)

    monkeypatch.setattr(executor_module, "asyncio", Proxy())
    executor = SubprocessExecutor({}, (), tmp_path)
    status = tmp_path / "status.json"
    status.write_text(
        json.dumps({"phase": "downloading", "progress": {"downloaded_bytes": 1}})
    )

    def progress(update):
        raise RuntimeError("synthetic progress callback fault")

    async def scenario():
        with pytest.raises(RuntimeError, match="synthetic progress callback fault"):
            await executor._run(
                "timeit",
                ["-n", "1", "-r", "1", "import time; time.sleep(60)"],
                status=status,
                progress=progress,
            )
        # Let the real child watcher reap the SIGKILLed process.
        await asyncio.sleep(0.1)

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux child enforcement")
def test_execution_rechecks_save_path_after_admission(tmp_path):
    download = tmp_path / "downloads"
    download.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = download / "changed"
    link.symlink_to(outside, target_is_directory=True)
    executor = SubprocessExecutor(
        {"aniworld.to": "https://example.invalid"}, ("VOE",), download
    )
    payload = {"provider": "aniworld.to", "mode": "download", "save_path": str(link)}
    result = asyncio.run(executor(payload, lambda update: None))
    assert result.code == "invalid_output_path"
    assert not list(outside.iterdir())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux child enforcement")
def test_installed_parser_and_transfer_import_within_child_address_limit(tmp_path):
    # This formerly failed with RuntimeError from the upstream pool's thread
    # startup. No provider request is needed to reproduce the address exhaustion.
    script = "\n".join(
        [
            "import logging, os, resource",
            "from catalog_core.supervisor import limit_child",
            "limit_child(output_bytes=resource.RLIM_INFINITY)",
            "logging.disable(logging.CRITICAL)",
            "from loguru import logger",
            "logger.remove(); logger.disable('')",
            f"os.environ['ANIWORLD_INSTALL_FOLDER'] = {str(tmp_path / 'upstream')!r}",
            "from app.catalog.aniworld_resolution import resolve",
            "from app.catalog.media_download import transfer",
            "from app.catalog.resolution_transport import Budget",
            "budget = Budget()",
            "from app.utils.aniworld_compat import prepare_aniworld_home",
            "prepare_aniworld_home()",
            "from aniworld.extractors.provider.voe import extract_voe_source_from_html",
            "assert resource.getrlimit(resource.RLIMIT_AS)[0] == 256 * 1024**2",
            "budget.close()",
        ]
    )
    executor = SubprocessExecutor({}, (), tmp_path)
    assert (
        asyncio.run(
            executor._run("timeit", ["-n", "1", "-r", "1", script], deadline=20)
        )
        == 0
    )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux child enforcement")
@pytest.mark.parametrize("channel", ["stdout", "stderr"])
def test_child_output_overflow_fails_even_when_child_exits_successfully(
    tmp_path, channel
):
    executor = SubprocessExecutor({}, (), tmp_path)
    code = asyncio.run(
        executor._run(
            "timeit",
            ["-n", "1", "-r", "1", f"import sys; sys.{channel}.write('x' * 70000)"],
            deadline=5,
        )
    )
    assert code != 0
