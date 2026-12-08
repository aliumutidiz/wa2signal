from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from wa2signal.signal_bridge import (
    SignalError,
    build_manifest,
    build_pack_urls,
    generate_qr_svg,
    parse_accounts_output,
    parse_pack_upload_output,
    split_into_packs,
    upload_sticker_pack,
)


def test_split_into_packs_single_and_multi() -> None:
    small = [f"{i}.webp" for i in range(5)]
    assert split_into_packs(small, "My Pack") == [("My Pack", small)]

    large = [f"{i}.webp" for i in range(405)]
    packs = split_into_packs(large, "My Pack")
    assert len(packs) == 3
    assert [title for title, _ in packs] == ["My Pack (1/3)", "My Pack (2/3)", "My Pack (3/3)"]
    assert [len(items) for _, items in packs] == [200, 200, 5]


def test_build_manifest_schema() -> None:
    manifest = build_manifest("Cats", "Alice", [("000.webp", "🐱"), ("001.webp", "😺")])
    assert manifest == {
        "title": "Cats",
        "author": "Alice",
        "cover": {"file": "000.webp", "emoji": "🐱"},
        "stickers": [
            {"file": "000.webp", "emoji": "🐱"},
            {"file": "001.webp", "emoji": "😺"},
        ],
    }


def test_parse_pack_upload_output_variants() -> None:
    url_out = (
        "Sticker pack uploaded.\n"
        "https://signal.art/addstickers/#pack_id=0123456789abcdef&pack_key=fedcba9876543210\n"
    )
    assert parse_pack_upload_output(url_out) == ("0123456789abcdef", "fedcba9876543210")

    json_out = json.dumps({"packId": "aaaa1111", "packKey": "bbbb2222"})
    assert parse_pack_upload_output(json_out) == ("aaaa1111", "bbbb2222")

    with pytest.raises(SignalError):
        parse_pack_upload_output("unexpected output without identifiers")


def test_parse_accounts_output_variants() -> None:
    assert parse_accounts_output('[{"number": "+15550001111"}]') == ["+15550001111"]
    assert parse_accounts_output("Number: +15550002222\nNumber: +15550003333\n") == [
        "+15550002222",
        "+15550003333",
    ]


def test_generate_qr_svg_and_urls() -> None:
    svg = generate_qr_svg("sgnl://linkdevice?uuid=test&pub_key=abc")
    assert "<svg" in svg and "</svg>" in svg

    url, uri = build_pack_urls("deadbeef", "cafebabe")
    assert url == "https://signal.art/addstickers/#pack_id=deadbeef&pack_key=cafebabe"
    assert uri == "sgnl://addstickers?pack_id=deadbeef&pack_key=cafebabe"


def test_upload_sticker_pack_stages_manifest_and_parses_result(tmp_path: Path) -> None:
    s1 = tmp_path / "one.webp"
    s1.write_bytes(b"RIFFwebp")
    captured_manifest: dict[str, object] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        manifest_path = Path(cmd[-1])
        assert manifest_path.name == "manifest.json"
        captured_manifest.update(json.loads(manifest_path.read_text(encoding="utf-8")))
        assert (manifest_path.parent / "000.webp").is_file()
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="https://signal.art/addstickers/#pack_id=11223344&pack_key=55667788\n",
            stderr="",
        )

    with patch("wa2signal.signal_bridge.subprocess.run", side_effect=fake_run):
        entry = upload_sticker_pack(
            "signal-cli", "+15550000000", "Test Pack", "Tester", [(s1, "🙂")]
        )

    assert captured_manifest["title"] == "Test Pack"
    assert captured_manifest["author"] == "Tester"
    assert entry["pack_id"] == "11223344"
    assert entry["pack_key"] == "55667788"
    assert entry["sticker_count"] == 1
    assert entry["sgnl_uri"] == "sgnl://addstickers?pack_id=11223344&pack_key=55667788"
