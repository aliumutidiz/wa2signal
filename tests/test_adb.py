from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

from wa2signal.adb import (
    SIGNAL_ANDROID_PACKAGE,
    build_intent_command,
    dirs_for_scope,
    get_adb_status,
    parse_adb_devices,
    parse_backup_hash_filename,
    parse_sha256_listing,
    parse_stat_listing,
    pull_stickers,
    quote_remote_shell,
)


def test_parse_adb_devices_states() -> None:
    sample = (
        "* daemon not running; starting now at tcp:5037\n"
        "* daemon started successfully\n"
        "List of devices attached\n"
        "R5CT123456A            device usb:1-2 product:panther model:Pixel_7 device:panther\n"
        "emulator-5554          unauthorized\n"
        "192.168.1.20:5555      offline\n"
    )
    devices = parse_adb_devices(sample)
    assert len(devices) == 3
    assert devices[0].serial == "R5CT123456A"
    assert devices[0].state == "device"
    assert devices[0].model == "Pixel 7"
    assert devices[1].state == "unauthorized"
    assert devices[2].state == "offline"


def test_quote_remote_shell_protects_ampersand_and_spaces() -> None:
    uri = "sgnl://addstickers?pack_id=abcdef0123&pack_key=9876543210"
    quoted = quote_remote_shell(uri)
    assert quoted == f"'{uri}'"
    assert quoted.startswith("'") and quoted.endswith("'")

    with_single_quote = "sgnl://linkdevice?uuid=a'b&pub_key=cd"
    assert quote_remote_shell(with_single_quote) == "'sgnl://linkdevice?uuid=a'\"'\"'b&pub_key=cd'"


def test_build_intent_command_escapes_uri_for_android_shell() -> None:
    uri = "sgnl://addstickers?pack_id=1234&pack_key=5678"
    cmd = build_intent_command("adb", uri, serial="SERIAL01")
    assert cmd == [
        "adb",
        "-s",
        "SERIAL01",
        "shell",
        "am",
        "start",
        "-a",
        "android.intent.action.VIEW",
        "-d",
        "'sgnl://addstickers?pack_id=1234&pack_key=5678'",
        SIGNAL_ANDROID_PACKAGE,
    ]


def test_get_adb_status_unauthorized() -> None:
    fake_proc = subprocess.CompletedProcess(
        args=["adb", "devices", "-l"],
        returncode=0,
        stdout="List of devices attached\nABC123\tunauthorized\n",
        stderr="",
    )
    with patch("wa2signal.adb.subprocess.run", return_value=fake_proc):
        status = get_adb_status("adb")
    assert status["available"] is True
    assert status["state"] == "unauthorized"
    assert status["device"]["serial"] == "ABC123"


def test_pull_stickers_skips_existing_files(tmp_path: Path) -> None:
    dest = tmp_path / "raw"
    dest.mkdir()
    existing = dest / "existing.webp"
    existing.write_bytes(b"original-bytes")

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "shell" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="1760000100|existing.webp\n1760000200|new_one.webp\n1760000300|ignore.nomedia\n",
                stderr="",
            )
        if "pull" in cmd:
            target = Path(cmd[-1])
            target.write_bytes(b"pulled-bytes")
            return subprocess.CompletedProcess(cmd, 0, stdout="1 file pulled", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    with patch("wa2signal.adb.subprocess.run", side_effect=fake_run):
        summary = pull_stickers(
            "adb",
            dest,
            serial="SER1",
            scope="chat",
            remote_dirs=("/sdcard/Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Stickers",),
        )

    assert summary["found"] == 2
    assert summary["pulled"] == 1
    assert summary["skipped"] == 1
    assert summary["failed"] == 0
    assert summary["phone_meta"]["new_one.webp"]["phone_mtime"] == 1760000200
    assert existing.read_bytes() == b"original-bytes"
    assert (dest / "new_one.webp").read_bytes() == b"pulled-bytes"


def test_dirs_for_scope_and_stat_parser() -> None:
    recent = dirs_for_scope("recent")
    assert all(tag == "chat" for _, tag in recent)

    packs = dirs_for_scope("packs")
    assert all(tag == "pack" for _, tag in packs)

    all_dirs = dirs_for_scope("all")
    all_tags = [tag for _, tag in all_dirs]
    assert all_tags.index("chat") < all_tags.index("pack")

    parsed = parse_stat_listing("1700000000|STK-20250101-WA0001.webp\nbadline\n1700000001|x.png\n")
    assert parsed == [(1700000000, "STK-20250101-WA0001.webp")]


def test_parse_backup_hash_filename_and_sha256_listing() -> None:
    import base64
    import hashlib
    import urllib.parse

    digest = hashlib.sha256(b"demo-sticker-bytes").digest()
    top_name = base64.b64encode(digest).decode().replace("/", "-") + ".webp.crypt14"
    assert parse_backup_hash_filename(f"./{top_name}") == (digest.hex(), "favorite")

    sub_b64 = urllib.parse.quote(base64.b64encode(digest).decode(), safe="")
    sub_name = f"./com.example.provider/12345/00_{sub_b64}.webp.crypt14"
    assert parse_backup_hash_filename(sub_name) == (digest.hex(), "added")
    assert parse_backup_hash_filename("./not-a-sticker.was.crypt14") is None

    listing = f"{digest.hex()}  STK-20260101-WA0001.webp\ninvalid line\n"
    assert parse_sha256_listing(listing) == {"STK-20260101-WA0001.webp": digest.hex()}
