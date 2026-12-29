"""Prove setup can resume, but cannot silently replace an installed household."""

import json
import os
from pathlib import Path

import pytest
from catalog_core.files import ProcessLock


@pytest.fixture
def household(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "docker"))
    from household import bootstrap

    # Tests in CI and the native image run unprivileged. Never drop the
    # pytest process's UID when a developer happens to run pytest as root.
    if not os.getuid() or not os.getgid():
        pytest.skip("run setup tests as a non-root owner")
    monkeypatch.setenv("PUID", str(os.getuid()))
    monkeypatch.setenv("PGID", str(os.getgid()))
    old = os.umask(0o077)
    try:
        yield bootstrap, tmp_path
    finally:
        os.umask(old)


def test_secrets_and_edits_survive_mode_switch(household):
    setup, root = household
    setup.initialize("split", root)
    config = root / "config"
    secret_files = [config / "metadata-token", root / "data/credentials.json"]
    before = [p.read_bytes() for p in secret_files]
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in secret_files)
    settings = config / "settings.json"
    edited = dict(
        json.loads(settings.read_text()), providers=["s.to"], languages=["en-dub"]
    )
    settings.write_text(json.dumps(edited))
    setup.initialize("aio", root)
    assert before == [p.read_bytes() for p in secret_files]
    assert json.loads(settings.read_bytes()) == edited
    worker = json.loads((config / "worker.json").read_bytes())
    assert worker["bind_host"] == "127.0.0.1"
    assert list(worker["providers"]) == ["s.to"]
    assert worker["limits"]["total_disk_bytes"] <= 30_000_000_000
    setup.initialize("split", root)
    assert json.loads((config / "worker.json").read_bytes())["bind_host"] == "0.0.0.0"


def test_interrupted_setup_keeps_existing_secret(household, monkeypatch):
    setup, root = household
    write = setup.write_json

    def interrupt(path, data):
        if path.name == "worker.json":
            raise OSError("interrupted")
        write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(setup, "write_json", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            setup.initialize("aio", root)
    token = root / "config/metadata-token"
    value = token.read_bytes()
    setup.initialize("aio", root)
    assert token.read_bytes() == value
    token.unlink()
    with pytest.raises(ValueError, match="Restore"):
        setup.initialize("aio", root)
    assert not token.exists()


@pytest.mark.parametrize(
    "lock", ["config/setup.lock", "state/worker.lock", "data/household-api.lock"]
)
def test_concurrent_owner_refused(household, lock):
    setup, root = household
    setup.initialize("split", root)
    owner = ProcessLock(root / lock)
    try:
        with pytest.raises(RuntimeError, match="already owned"):
            setup.initialize("aio", root)
    finally:
        owner.close()
    assert (
        json.loads((root / "config/worker.json").read_bytes())["bind_host"] == "0.0.0.0"
    )


def test_refuse_foreign_data_and_preserve_media(household):
    setup, root = household
    for name in ("data", "downloads"):
        (root / name).mkdir(mode=0o700)
    media = root / "downloads/keep"
    media.write_bytes(b"untouched")
    media.chmod(0o444)
    (root / "data/legacy.db").touch()
    with pytest.raises(ValueError, match="unrecognized"):
        setup.initialize("aio", root)
    assert media.read_bytes() == b"untouched" and media.stat().st_mode & 0o777 == 0o444


def test_reject_unsafe_paths_and_volume_mix(household):
    setup, root = household
    setup.initialize("split", root)
    token = root / "config/metadata-token"
    token.unlink()
    token.symlink_to(root / "config/settings.json")
    with pytest.raises(ValueError, match="unsafe"):
        setup.initialize("split", root)
    (root / "state" / setup.MARKER).write_text("0" * 32)
    with pytest.raises(ValueError, match="another installation"):
        setup.initialize("split", root)


def test_low_space_and_invalid_ids_fail_before_secret_generation(
    household, monkeypatch
):
    setup, root = household
    monkeypatch.setattr(setup, "MIN_FREE", 10**20)
    with pytest.raises(ValueError, match="space"):
        setup.initialize("split", root)
    monkeypatch.setenv("PUID", "0")
    with pytest.raises(ValueError, match="PUID"):
        setup.initialize("split", root)
    assert not (root / "config/metadata-token").exists()


def test_settings_import_validates_before_replacement(household):
    setup, root = household
    from household.configure import apply

    setup.initialize("aio", root)
    config = root / "config"
    original = (config / "settings.json").read_bytes()
    with pytest.raises(ValueError):
        apply(root, b'{"operators": []}')
    assert not (config / "settings.draft").exists()
    assert (config / "settings.json").read_bytes() == original
    updated = dict(json.loads(original), providers=["filmo.to"])
    apply(root, json.dumps(updated).encode())
    setup.initialize("aio", root)
    worker = config / "worker.json"
    assert list(json.loads(worker.read_bytes())["providers"]) == ["filmo.to"]
    custom = dict(json.loads(worker.read_bytes()), source_id="another")
    worker.write_text(json.dumps(custom))
    with pytest.raises(ValueError, match="edited"):
        setup.initialize("aio", root)
    assert json.loads(worker.read_bytes()) == custom


def test_running_split_allows_validation_only(household):
    from household.configure import apply

    setup, root = household
    setup.initialize("split", root)
    worker = root / "config/worker.json"
    before = worker.stat()
    owner = ProcessLock(root / "state/worker.lock")
    try:
        setup.initialize("split", root)
        assert before.st_ino == worker.stat().st_ino
        with pytest.raises(RuntimeError, match="already owned"):
            apply(root, (root / "config/settings.json").read_bytes())
        (root / "config/metadata-token").unlink()
        with pytest.raises(ValueError, match="missing"):
            setup.initialize("split", root)
    finally:
        owner.close()


def test_upgrade_recognizes_v1_defaults(household, monkeypatch):
    setup, root = household
    setup.initialize("aio", root)
    original = setup.worker_config

    def changed(settings, mode):
        config = original(settings, mode)
        config["limits"]["publish_interval_s"] = 400
        return config

    monkeypatch.setattr(setup, "worker_config", changed)
    setup.initialize("aio", root)
    assert (
        json.loads((root / "config/worker.json").read_bytes())["limits"][
            "publish_interval_s"
        ]
        == 400
    )


def test_reader_must_retain_group_access_on_restart(household):
    setup, root = household
    setup.initialize("aio", root)
    (root / "read").chmod(0o700)
    with pytest.raises(ValueError, match="0750"):
        setup.initialize("aio", root)


def test_client_handoff_uses_only_the_controlling_terminal(
    household, monkeypatch, capfd
):
    from household import configure

    setup, root = household
    setup.initialize("aio", root)
    path = root / "data/credentials.json"
    keys = json.loads(path.read_bytes())
    master, slave = os.openpty()
    os.set_blocking(master, False)
    try:

        def terminal(name, flags):
            assert name == "/dev/tty" and flags & os.O_WRONLY
            return os.dup(slave)

        with monkeypatch.context() as patch:
            patch.setattr(os, "open", terminal)
            configure.show_clients(path)
        assert capfd.readouterr() == ("", "")
        rendered = os.read(master, 4096).decode()
        assert keys["INDEXER_API_KEY"] in rendered
        assert keys["QBIT_PASSWORD"] in rendered
        assert keys["QBIT_SESSION_SECRET"] not in rendered
        assert keys["STRM_PROXY_SECRET"] not in rendered
    finally:
        os.close(master)
        os.close(slave)
