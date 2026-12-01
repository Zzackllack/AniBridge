from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import textwrap
import tomllib

API_ROOT = Path(__file__).resolve().parents[2]


def _pinned_aniworld_version() -> str:
    """Return the exact ``aniworld`` version pinned in ``pyproject.toml``."""
    with (API_ROOT / "pyproject.toml").open("rb") as handle:
        dependencies = tomllib.load(handle)["project"]["dependencies"]
    for requirement in dependencies:
        match = re.fullmatch(r"aniworld==([\w.]+)", requirement.replace(" ", ""))
        if match:
            return match.group(1)
    raise AssertionError("pyproject.toml must pin aniworld with '=='")


def test_real_installed_aniworld_contracts(tmp_path: Path) -> None:
    """Probe the installed upstream package in a clean subprocess."""
    install_dir = tmp_path / "upstream-config"
    data_dir = tmp_path / "data"
    env = os.environ.copy()
    env.update(
        {
            "ANIWORLD_INSTALL_FOLDER": str(install_dir),
            "DATA_DIR": str(data_dir),
            "DOWNLOAD_DIR": str(tmp_path / "downloads"),
            "STO_BASE_URL": "https://configured.example",
            "ANIBRIDGE_UPDATE_CHECK": "0",
            "PUBLIC_IP_CHECK_ENABLED": "0",
            "EXPECTED_ANIWORLD_VERSION": _pinned_aniworld_version(),
        }
    )
    script = textwrap.dedent(
        """
        import inspect
        import os
        from importlib.metadata import version
        from pathlib import Path

        from app.utils.aniworld_compat import prepare_aniworld_home

        original_home = os.environ.get("HOME")
        install_dir = prepare_aniworld_home()
        import aniworld.config as config
        import aniworld.extractors as extractors
        import aniworld.models as models
        from aniworld.extractors.provider.voe import extract_voe_source_from_html
        from app.core.downloader.episode import build_episode

        assert version("aniworld") == os.environ["EXPECTED_ANIWORLD_VERSION"]
        assert not hasattr(models, "Episode")
        models.AniworldEpisode(
            url="https://aniworld.to/anime/stream/example/staffel-1/episode-1"
        )
        models.SerienstreamEpisode(
            url="https://serienstream.to/serie/example/staffel-1/episode-1"
        )
        assert Path(config.ANIWORLD_CONFIG_DIR) == install_dir
        assert os.environ.get("HOME") == original_home

        episode = build_episode(
            site="aniworld.to", slug="example", season=0, episode=1
        )
        assert episode.link.endswith("/filme/film-1")
        serienstream = build_episode(
            site="s.to", slug="example", season=1, episode=2
        )
        assert serienstream.link.startswith("https://configured.example/")
        assert type(serienstream._backend).__name__ == "SerienstreamSource"

        from app.hosts import get_host

        hosts = ("voe", "filemoon", "vidmoly", "doodstream", "vidoza")
        for host in hosts:
            function = extractors.provider_functions[
                f"get_direct_link_from_{host}"
            ]
            assert callable(function)
            assert len(inspect.signature(function).parameters) >= 1
        # Removed upstream in aniworld 5.1; AniBridge skips them up front.
        for name in ("Streamtape", "LoadX", "Luluvdo"):
            key = f"get_direct_link_from_{name.lower()}"
            assert key not in extractors.provider_functions
            assert not get_host(name).is_available()
        for name in ("VOE", "Filemoon", "Vidmoly", "Doodstream", "Vidoza"):
            assert get_host(name).is_available()

        # Opt-in browser challenge solving relies on these upstream helpers.
        import aniworld.playwright.captcha as captcha

        for name in ("solve_sto_modal", "solve_captcha_page"):
            assert callable(getattr(captcha, name))
        assert list(inspect.signature(captcha.solve_sto_modal).parameters) == [
            "episode_url", "provider_name", "language_label", "redirect_url",
        ]
        assert hasattr(config.GLOBAL_SESSION, "cookies")
        # The browser guard wraps this launcher (see browser_challenge).
        assert list(
            inspect.signature(captcha._launch_browser_context).parameters
        ) == ["runtime", "offscreen"]
        assert "context" in inspect.signature(captcha._BrowserHandle).parameters

        html = "<script>var sources = {'hls': 'https://cdn.example/master.m3u8'};</script>"
        assert extract_voe_source_from_html(html) == "https://cdn.example/master.m3u8"
        print("REAL_PACKAGE_CONTRACT_OK")
        """
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=API_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "REAL_PACKAGE_CONTRACT_OK" in result.stdout
