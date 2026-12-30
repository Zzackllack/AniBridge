"""Household CLI acceptance is stricter than a nonempty RSS feed."""

import json
import os
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from catalog_core import identity, magnet


@pytest.fixture
def commands(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "docker"))
    from household import prepare, status

    return prepare, status


def feed(canonical: dict | None) -> bytes:
    site, title = "aniworld.to", "/anime/stream/example"
    episode = title + "/staffel-1/episode-2"
    entity = identity.entity_id(site, episode)
    uri = magnet.encode(
        dict(
            provider=site,
            title_id=identity.title_id(site, title),
            entity_id=entity,
            release_id=identity.release_id(site, entity, "de-dub"),
            title_anchor=title,
            entity_anchor=episode,
            slug="example",
            path=episode,
            kind="episode",
            native_season=1,
            native_episode=2,
            language="de-dub",
            mode="download",
            canonical=canonical,
        ),
        "Example.S01E01.German.Dub",
    )
    root = ET.fromstring("<rss><channel><item><link/></item></channel></rss>")
    root.find("./channel/item/link").text = uri
    return ET.tostring(root)


def test_prepare_requires_verified_coordinates(commands):
    prepare, _ = commands
    params = prepare.parameters(["episode", "123", "1", "1"])
    expected = dict(namespace="tvdb", external_id="123", season=1, episode=1)
    assert prepare.matches(feed(expected), params) == [
        "Example.S01E01.German.Dub (aniworld.to, de-dub)"
    ]
    for mismatch in (
        None,
        dict(expected, episode=2),
        dict(expected, external_id="321"),
    ):
        assert not prepare.matches(feed(mismatch), params)
    assert not prepare.matches(feed(expected), prepare.parameters(["movie", "123"]))


@pytest.mark.parametrize(
    "args", [["movie", "0"], ["episode", "1", "2", "0"], ["movie"], ["search"]]
)
def test_no_broad_prepare(commands, args):
    with pytest.raises(SystemExit):
        commands[0].parameters(args)


def test_no_publication_is_healthy(commands, monkeypatch):
    _, status = commands
    calls = []

    def request(host, port, path, body=None, *args, **kwargs):
        calls.append((host, port, path))
        if body == b"{}":
            return 401, b""
        return (200 if port == 8000 else 503), b'{"error":"catalog_pending"}'

    monkeypatch.setattr(status, "request", request)
    assert status.check_processes(False) is None
    assert status.publication("metadata", "aniworld.to", "unused") == (
        "no readable publication yet",
        False,
    )
    assert all("torznab" not in path for _, _, path in calls)


def test_reader_error_is_not_initial_indexing(commands, monkeypatch):
    _, status = commands
    monkeypatch.setattr(
        status, "request", lambda *a, **k: (503, b'{"error":"catalog_unavailable"}')
    )
    assert status.publication("metadata", "aniworld.to", "unused") == (
        "reader returned HTTP 503",
        False,
    )


def test_preview_only_and_private_reader():
    if not shutil.which("docker"):
        pytest.skip("Compose CLI required")
    root = Path(__file__).resolve().parents[3] / "docker"
    for mode in ("aio", "split"):
        rendered = subprocess.check_output(
            [
                "docker",
                "compose",
                "-f",
                str(root / f"compose.{mode}.yaml"),
                "config",
                "--format",
                "json",
            ],
            env={"PATH": os.environ["PATH"]},
        )
        services = json.loads(rendered)["services"]
        for name, service in services.items():
            assert "build" not in service
            assert "-preview:v3" in service["image"]
            ports = service.get("ports", [])
            if name in ("anibridge", "api"):
                assert len(ports) == 1
                assert ports[0]["host_ip"] == "127.0.0.1"
                assert ports[0]["target"] == 8000
            else:
                assert not ports
        if mode == "split":
            assert {volume["target"] for volume in services["metadata"]["volumes"]} == {
                "/config",
                "/read",
            }


def test_season_prepare_verifies_specials_and_positive_episode(commands):
    prepare, _ = commands
    params = prepare.parameters(["season", "123", "0"])
    expected = dict(namespace="tvdb", external_id="123", season=0, episode=1)
    assert prepare.matches(feed(expected), params)
    for wrong in (None, dict(expected, season=1), dict(expected, external_id="321")):
        assert not prepare.matches(feed(wrong), params)


def test_diagnostics_are_local_and_distinguish_ambiguity(commands, monkeypatch, capsys):
    from household import indexing
    from catalog_core import demand

    monkeypatch.setattr(indexing.time, "time", lambda: 100)
    monkeypatch.setattr(
        demand,
        "diagnostics",
        lambda *args: [
            demand.Diagnostic("s.to", "miss", "ambiguous", 12, 150),
            demand.Diagnostic("aniworld.to", "published", "publication", 10, 0),
        ],
    )
    indexing.explain({"t": "tvsearch", "tvdbid": "123", "apikey": "private-key"})
    output = capsys.readouterr().out
    assert "Multiple titles" in output and "Retry in 50s" in output
    assert "filters" in output and "private-key" not in output
