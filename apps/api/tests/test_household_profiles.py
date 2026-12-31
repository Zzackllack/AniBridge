"""Household indexing profiles stay compatible with old presets and local edits."""

import hashlib
import json
import os
from pathlib import Path

import pytest


@pytest.fixture
def household(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "docker"))
    from household import bootstrap, configure, settings

    if not os.getuid() or not os.getgid():
        pytest.skip("run setup tests as a non-root owner")
    monkeypatch.setenv("PUID", str(os.getuid()))
    monkeypatch.setenv("PGID", str(os.getgid()))
    old = os.umask(0o077)
    try:
        yield bootstrap, configure, settings, tmp_path
    finally:
        os.umask(old)


def read_json(path: Path) -> dict:
    return json.loads(path.read_bytes())


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data))


def apply_settings(root: Path, configure, settings_data: dict) -> None:
    configure.apply(root, json.dumps(settings_data).encode())


def legacy_settings(settings_data: dict, **changes) -> dict:
    legacy = dict(settings_data, **changes)
    legacy.pop("indexing_profile", None)
    return legacy


def test_new_household_defaults_to_balanced(household):
    setup, _, settings, root = household
    setup.initialize("aio", root)
    stored = read_json(root / "config/settings.json")
    assert stored == settings.DEFAULTS
    assert stored["indexing_profile"] == "balanced"
    worker = read_json(root / "config/worker.json")
    assert worker["indexing_profile"] == "balanced"
    assert "indexing_profile" not in settings.worker_config_v1(stored, "aio")


def test_legacy_settings_without_key_keep_complete_intent(household):
    setup, _, settings, root = household
    setup.initialize("split", root)
    config = root / "config"
    current = read_json(config / "settings.json")
    legacy = legacy_settings(
        current,
        providers=["s.to"],
        languages=["en-dub"],
        streaming="both",
        secure_cookies=True,
    )
    original = (json.dumps(legacy, indent=2) + "\n").encode()
    (config / "settings.json").write_bytes(original)
    # Simulate a pre-receipt installation: the legacy worker predates the
    # generated-file digest, while the upgrade must still preserve its intent.
    (config / "worker.sha256").unlink(missing_ok=True)
    write_json(config / "worker.json", settings.worker_config_v1(legacy, "split"))
    credentials = (root / "data/credentials.json").read_bytes()
    marker = (config / setup.MARKER).read_bytes()

    assert settings.load_settings(config / "settings.json")["indexing_profile"] == (
        "complete"
    )
    setup.initialize("split", root)
    assert (config / "settings.json").read_bytes() == original
    worker = read_json(config / "worker.json")
    assert worker["indexing_profile"] == "complete"
    assert list(worker["providers"]) == ["s.to"]
    assert (root / "data/credentials.json").read_bytes() == credentials
    assert (config / setup.MARKER).read_bytes() == marker

    split_inode = (config / "worker.json").stat().st_ino
    setup.initialize("split", root)
    assert (config / "worker.json").stat().st_ino == split_inode
    setup.initialize("aio", root)
    assert read_json(config / "worker.json")["bind_host"] == "127.0.0.1"
    assert read_json(config / "worker.json")["indexing_profile"] == "complete"
    inode = (config / "worker.json").stat().st_ino
    setup.initialize("aio", root)
    assert (config / "worker.json").stat().st_ino == inode
    assert (root / "data/credentials.json").read_bytes() == credentials
    assert (config / "settings.json").read_bytes() == original


def test_legacy_settings_import_preserves_raw_shape(household):
    setup, configure, _, root = household
    setup.initialize("aio", root)
    current = read_json(root / "config/settings.json")
    legacy = legacy_settings(current, providers=["filmo.to"], streaming="only")
    raw = json.dumps(legacy).encode()
    configure.apply(root, raw)
    assert (root / "config/settings.json").read_bytes() == raw
    setup.initialize("aio", root)
    worker = read_json(root / "config/worker.json")
    assert worker["indexing_profile"] == "complete"
    assert list(worker["providers"]) == ["filmo.to"]


def test_profile_changes_in_both_directions_preserve_custom_choices(household):
    setup, configure, _, root = household
    setup.initialize("aio", root)
    config = root / "config"
    credentials = (root / "data/credentials.json").read_bytes()
    sentinels = {
        root / "state/ledger.sqlite": b"retry clocks and leases",
        root / "read/current.json": b'{"revision": 7}',
        root / "demand/queue.sqlite": b"pending demand",
    }
    for path, data in sentinels.items():
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)

    steps = (
        ("lightweight", "split", "0.0.0.0", ["filmo.to"], ["en-dub"], "both", True),
        ("complete", "aio", "127.0.0.1", ["s.to", "megakino"], ["de-sub"], "no", False),
        ("balanced", "split", "0.0.0.0", ["filmo.to"], ["en-dub"], "both", True),
    )
    previous = "balanced"
    for profile, mode, host, providers, languages, streaming, cookies in steps:
        custom = dict(
            read_json(config / "settings.json"),
            providers=providers,
            languages=languages,
            streaming=streaming,
            secure_cookies=cookies,
            indexing_profile=profile,
        )
        raw = (json.dumps(custom, indent=2) + "\n").encode()
        configure.apply(root, raw)
        # A stopped change takes effect on the next initializer run, not on import.
        assert read_json(config / "worker.json")["indexing_profile"] == previous
        setup.initialize(mode, root)
        previous = profile
        assert (config / "settings.json").read_bytes() == raw
        worker = read_json(config / "worker.json")
        assert worker["indexing_profile"] == profile
        assert worker["bind_host"] == host
        assert list(worker["providers"]) == providers
        assert (root / "data/credentials.json").read_bytes() == credentials
        for path, data in sentinels.items():
            assert path.read_bytes() == data


def test_interrupted_profile_transition_resumes(household, monkeypatch):
    setup, configure, _, root = household
    setup.initialize("aio", root)
    config = root / "config"
    credentials = (root / "data/credentials.json").read_bytes()
    transitions = (
        ("lightweight", "split", "0.0.0.0"),
        ("balanced", "aio", "127.0.0.1"),
    )
    for profile, mode, host in transitions:
        custom = dict(read_json(config / "settings.json"), indexing_profile=profile)
        apply_settings(root, configure, custom)
        before = (config / "worker.json").read_bytes()
        original = setup.write_json

        def interrupt(path, data):
            if path.name == "worker.json":
                raise OSError("interrupted")
            original(path, data)

        with monkeypatch.context() as patch:
            patch.setattr(setup, "write_json", interrupt)
            with pytest.raises(OSError, match="interrupted"):
                setup.initialize(mode, root)
        assert (config / "worker.json").read_bytes() == before
        assert (root / "data/credentials.json").read_bytes() == credentials
        setup.initialize(mode, root)
        worker = read_json(config / "worker.json")
        assert worker["indexing_profile"] == profile
        assert worker["bind_host"] == host
        assert (root / "data/credentials.json").read_bytes() == credentials


def test_interrupted_receipt_write_recovers_after_settings_change(
    household, monkeypatch
):
    setup, configure, _, root = household
    setup.initialize("aio", root)
    config = root / "config"
    custom = dict(read_json(config / "settings.json"), indexing_profile="lightweight")
    apply_settings(root, configure, custom)
    original = setup.atomic_write

    def interrupt(path, data):
        if path.name == "worker.sha256":
            raise OSError("interrupted receipt")
        original(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(setup, "atomic_write", interrupt)
        with pytest.raises(OSError, match="interrupted receipt"):
            setup.initialize("aio", root)
    assert read_json(config / "worker.json")["indexing_profile"] == "lightweight"
    assert (config / "worker.sha256").read_bytes() != hashlib.sha256(
        (config / "worker.json").read_bytes()
    ).hexdigest().encode()

    custom["indexing_profile"] = "complete"
    apply_settings(root, configure, custom)
    setup.initialize("aio", root)
    worker = read_json(config / "worker.json")
    assert worker["indexing_profile"] == "complete"
    digest = hashlib.sha256((config / "worker.json").read_bytes()).hexdigest().encode()
    assert (config / "worker.sha256").read_bytes() == digest
    assert not (config / "worker.intent").exists()


@pytest.mark.parametrize("profile", ["Balanced", "fast", "", None, 1, ["balanced"]])
def test_invalid_profile_is_rejected_without_replacing_files(household, profile):
    setup, configure, _, root = household
    setup.initialize("aio", root)
    config = root / "config"
    before_settings = (config / "settings.json").read_bytes()
    before_worker = (config / "worker.json").read_bytes()
    before_credentials = (root / "data/credentials.json").read_bytes()
    edited = dict(read_json(config / "settings.json"), indexing_profile=profile)
    with pytest.raises(ValueError, match="indexing_profile"):
        apply_settings(root, configure, edited)
    assert not (config / "settings.draft").exists()
    assert (config / "settings.json").read_bytes() == before_settings
    assert (config / "worker.json").read_bytes() == before_worker
    assert (root / "data/credentials.json").read_bytes() == before_credentials


@pytest.mark.parametrize("interrupted", [False, True])
def test_manual_worker_edits_are_never_overwritten(household, interrupted):
    setup, configure, _, root = household
    setup.initialize("aio", root)
    config = root / "config"
    custom = read_json(config / "settings.json")
    custom["indexing_profile"] = "lightweight"
    apply_settings(root, configure, custom)
    worker = read_json(config / "worker.json")
    if interrupted:
        (config / setup.MARKER).rename(config / ".initializing")
    for edit in (
        dict(worker, providers={}),
        dict(worker, source_id="household-edited"),
        dict(worker, limits=dict(worker["limits"], publish_interval_s=400)),
        dict(worker, indexing_profile="turbo"),
        dict(worker, indexing_profile="complete"),
        {key: value for key, value in worker.items() if key != "indexing_profile"},
    ):
        write_json(config / "worker.json", edit)
        before = (config / "worker.json").read_bytes()
        with pytest.raises(ValueError, match="edited"):
            setup.initialize("aio", root)
        assert (config / "worker.json").read_bytes() == before
