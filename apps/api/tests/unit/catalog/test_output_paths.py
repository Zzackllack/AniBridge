from app.catalog.output_paths import output_paths


def test_output_components_are_utf8_safe_and_within_filesystem_limit(tmp_path):
    payload = {
        "original_label": "猫" * 200,
        "save_path": str(tmp_path),
        "mode": "download",
    }
    job_id = "a" * 36
    root, output = output_paths(payload, job_id)

    assert len(root.name.encode("utf-8")) <= 255
    assert len(output.name.encode("utf-8")) <= 255
    assert len(root.name.removesuffix(f".{job_id}").encode("utf-8")) <= (
        255 - len(f".{job_id}".encode("utf-8"))
    )
    assert output.name.endswith(".mkv")
    assert root.name.encode().decode("utf-8") == root.name


def test_strm_extension_uses_the_same_component_budget(tmp_path):
    root, output = output_paths(
        {
            "original_label": "界" * 100,
            "save_path": str(tmp_path),
            "mode": "strm",
        },
        "b" * 36,
    )

    assert len(root.name.encode("utf-8")) <= 255
    assert len(output.name.encode("utf-8")) <= 255
    assert output.suffix == ".strm"


def test_valid_historical_unicode_name_is_stable_without_filesystem_checks(tmp_path):
    label = "猫" * 60  # 180 UTF-8 bytes, valid under the old codepoint cap.
    job_id = "c" * 36
    parent = tmp_path.resolve()
    legacy_root = parent / f"{label}.{job_id}"

    root, output = output_paths(
        {
            "original_label": label,
            "save_path": str(tmp_path),
            "mode": "download",
        },
        job_id,
    )

    assert root == legacy_root
    assert output.name == f"{label}.mkv"
