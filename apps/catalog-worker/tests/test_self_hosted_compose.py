"""Offline validation of the opt-in self-hosted Compose overlay."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
QUERY_PILOT = ROOT / "scripts/catalog/query_pilot"
SERVER = QUERY_PILOT / "server.yaml"
OVERLAY = QUERY_PILOT / "self-hosted.yaml"


def rendered_services(tmp_path):
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("docker CLI is required for Compose config validation")
    config_dir = tmp_path / "private-config"
    config_dir.mkdir()
    (config_dir / "worker.json").write_text("{}\n")
    (config_dir / "metadata-token").write_text("fixture-token\n")
    env = os.environ.copy()
    env.update(
        {
            "PILOT_COMMIT": "test-commit",
            "PILOT_CONFIG_DIR": str(config_dir),
            "COMPOSE_FILE": f"{SERVER}:{OVERLAY}",
        }
    )
    result = subprocess.run(
        [
            docker,
            "compose",
            "-p",
            "anibridge-private-catalog",
            "config",
            "--format",
            "json",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def mounts(service):
    return {mount["target"]: mount for mount in service.get("volumes", [])}


def test_overlay_keeps_auth_boundaries_and_private_defaults(tmp_path):
    overlay_text = OVERLAY.read_text()
    # No client-side keys or literal bearer token in the deployment file.
    assert "SONARR" not in overlay_text.upper()
    assert "RADARR" not in overlay_text.upper()
    assert "CATALOG_API_TOKEN:" not in overlay_text
    assert "CATALOG_API_TOKEN_FILE: /config/metadata-token" in overlay_text

    config = rendered_services(tmp_path)
    services = config["services"]
    assert {"initialize", "collector", "metadata", "api"} <= services.keys()

    api = services["api"]
    assert api["build"]["dockerfile"] == "apps/api/Dockerfile"
    assert api["build"]["args"]["PILOT_COMMIT"] == "test-commit"
    assert api["image"] == "anibridge-query-api:test-commit"
    assert api["environment"]["CATALOG_MODE"] == "query"
    assert api["environment"]["CATALOG_API_URL"] == "http://metadata:8080"
    assert api["environment"]["CATALOG_SOURCE_ID"] == "private-linux-pilot"
    assert api["environment"]["CATALOG_API_TOKEN_FILE"] == "/config/metadata-token"
    assert api["environment"]["CATALOG_DEMAND_DIR"] == "/demand"
    assert api["environment"]["CATALOG_ALLOW_PRIVATE_HTTP"] == "true"
    assert "CATALOG_API_TOKEN" not in api["environment"]

    api_mounts = mounts(api)
    assert set(api_mounts) == {"/config", "/demand", "/data", "/downloads"}
    assert api_mounts["/config"]["source"] == "config"
    assert api_mounts["/config"]["read_only"] is True
    assert api_mounts["/demand"]["source"] == "demand"
    assert "worker-state" not in {m["source"] for m in api["volumes"]}
    assert "read-catalog" not in {m["source"] for m in api["volumes"]}

    collector = services["collector"]
    assert collector["environment"]["CATALOG_DEMAND_DIR"] == "/demand"
    assert collector["cpus"] == 2
    assert int(collector["mem_limit"]) == 2 * 1024**3
    assert int(collector["memswap_limit"]) == 2 * 1024**3
    collector_mounts = mounts(collector)
    assert collector_mounts["/demand"]["source"] == "demand"
    assert {"/config", "/state", "/read", "/demand"} <= collector_mounts.keys()

    metadata = services["metadata"]
    metadata_mounts = mounts(metadata)
    assert metadata_mounts["/config"]["read_only"] is True
    assert metadata_mounts["/config"]["source"] == "config"
    assert metadata_mounts["/read"]["source"] == "read-catalog"
    assert {"/config", "/read"} == metadata_mounts.keys()
    assert "demand" not in {m["source"] for m in metadata["volumes"]}
    assert "worker-state" not in {m["source"] for m in metadata["volumes"]}
    assert "--serve" in metadata["command"]
    assert "--token-file" in metadata["command"]
    assert "/config/metadata-token" in metadata["command"]
    assert "CATALOG_DEMAND_DIR" not in metadata.get("environment", {})

    initialize = services["initialize"]
    assert mounts(initialize)["/demand"]["source"] == "demand"
    initialize_command = " ".join(initialize["command"])
    assert "chown -R 1000:1000 /demand" in initialize_command
    assert "chmod 700 /demand" in initialize_command

    assert config["volumes"]["demand"]["name"] == "anibridge-private-catalog_demand"

    for service_name, published in (("api", "18000"), ("metadata", "18080")):
        ports = services[service_name]["ports"]
        assert len(ports) == 1
        assert ports[0]["host_ip"] == "127.0.0.1"
        assert ports[0]["published"] == published
