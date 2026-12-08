from __future__ import annotations

import time
from unittest.mock import patch

from fastapi.testclient import TestClient

from conftest import make_animated_webp, make_static_webp
from wa2signal.app import create_app
from wa2signal.config import Settings


def _wait_for_job(client: TestClient, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/api/jobs/{job_id}")
        assert res.status_code == 200
        data = res.json()
        if data["status"] != "running":
            return data
        time.sleep(0.05)
    raise AssertionError(f"Job {job_id} did not finish within {timeout}s")


def test_api_status_and_sticker_listing(workspace_settings: Settings) -> None:
    make_static_webp(workspace_settings.raw_dir / "ok.webp", size=(512, 512))
    make_static_webp(workspace_settings.raw_dir / "small.webp", size=(256, 256))
    make_animated_webp(
        workspace_settings.raw_dir / "long.webp", frame_count=40, frame_duration_ms=100
    )
    (workspace_settings.raw_dir / "broken.webp").write_bytes(b"corrupt")

    app = create_app(workspace_settings)
    client = TestClient(app)

    index_res = client.get("/")
    assert index_res.status_code == 200
    assert "wa2signal" in index_res.text

    status_res = client.get("/api/status")
    assert status_res.status_code == 200
    counts = status_res.json()["counts"]
    assert counts["total"] == 4
    assert counts["ready"] == 1
    assert counts["fixable"] == 2
    assert counts["unrecoverable"] == 1

    fixable = client.get("/api/stickers?status=fixable").json()
    assert fixable["total_filtered"] == 2
    assert {item["filename"] for item in fixable["items"]} == {"small.webp", "long.webp"}

    anim = client.get("/api/stickers?kind=animated").json()
    assert [item["filename"] for item in anim["items"]] == ["long.webp"]

    img_res = client.get("/api/stickers/ok.webp/image?v=1")
    assert img_res.status_code == 200
    assert img_res.headers["content-type"] == "image/webp"

    thumb_res = client.get("/api/stickers/long.webp/thumb?v=1")
    assert thumb_res.status_code == 200
    assert thumb_res.headers["content-type"] == "image/webp"
    assert (workspace_settings.thumbs_dir / "long.webp").is_file()

    names_res = client.get("/api/stickers/filenames?status=fixable")
    assert names_res.status_code == 200
    assert set(names_res.json()["filenames"]) == {"small.webp", "long.webp"}

    app.state.store.merge_phone_meta(
        {
            "ok.webp": {"source": "favorite", "phone_mtime": 1760000200, "favorite": True},
            "small.webp": {"source": "pack", "phone_mtime": 1760000100},
        }
    )
    app.state.index.refresh(force=False)
    fav_only = client.get("/api/stickers?source=favorites").json()
    assert [item["filename"] for item in fav_only["items"]] == ["ok.webp"]
    pack_only = client.get("/api/stickers?source=pack").json()
    assert [item["filename"] for item in pack_only["items"]] == ["small.webp"]
    chat_only = client.get("/api/stickers?source=chat").json()
    assert "small.webp" not in {item["filename"] for item in chat_only["items"]}
    assert "ok.webp" in {item["filename"] for item in chat_only["items"]}

    packs_res = client.get("/api/packs")
    assert packs_res.status_code == 200
    assert isinstance(packs_res.json()["items"], list)

    by_names = client.post("/api/stickers/by-names", json={"filenames": ["ok.webp", "long.webp"]})
    assert by_names.status_code == 200
    assert [item["filename"] for item in by_names.json()["items"]] == ["ok.webp", "long.webp"]

    traversal = client.get("/api/stickers/..%5Csecret.webp/image")
    assert traversal.status_code == 400


def test_api_optimize_single_and_batch_sse(workspace_settings: Settings) -> None:
    make_static_webp(workspace_settings.raw_dir / "rect1.webp", size=(300, 400))
    make_animated_webp(
        workspace_settings.raw_dir / "long1.webp", frame_count=38, frame_duration_ms=100
    )

    app = create_app(workspace_settings)
    client = TestClient(app)

    single = client.post("/api/stickers/rect1.webp/optimize")
    assert single.status_code == 200
    assert single.json()["sticker"]["status"] == "ready"

    batch = client.post("/api/optimize/all")
    assert batch.status_code == 200
    job_id = batch.json()["job_id"]
    assert batch.json()["total"] == 1

    snapshot = _wait_for_job(client, job_id)
    assert snapshot["status"] == "done"
    assert snapshot["result"]["optimized"] == 1

    sse = client.get(f"/api/jobs/{job_id}/events")
    assert sse.status_code == 200
    assert "event: done" in sse.text


def test_api_upload_and_history_flow(workspace_settings: Settings) -> None:
    make_static_webp(workspace_settings.raw_dir / "s1.webp", size=(512, 512))
    make_static_webp(workspace_settings.raw_dir / "s2.webp", size=(512, 512))
    make_static_webp(workspace_settings.raw_dir / "bad.webp", size=(200, 200))

    app = create_app(workspace_settings)
    client = TestClient(app)

    fake_pack = {
        "pack_id": "aabbccdd",
        "pack_key": "11223344",
        "title": "Demo Pack",
        "author": "Tester",
        "sticker_count": 2,
        "url": "https://signal.art/addstickers/#pack_id=aabbccdd&pack_key=11223344",
        "sgnl_uri": "sgnl://addstickers?pack_id=aabbccdd&pack_key=11223344",
        "created_at": "2026-01-01T00:00:00+00:00",
    }

    with (
        patch("wa2signal.app.find_binary", side_effect=lambda name, _override=None: f"/bin/{name}"),
        patch("wa2signal.app.list_accounts", return_value=["+15551234567"]),
        patch("wa2signal.app.upload_sticker_pack", return_value=fake_pack),
        patch("wa2signal.app.open_uri_on_device", return_value="Starting: Intent") as mock_open,
    ):
        # Selecting a non-ready sticker must be rejected.
        bad_req = client.post(
            "/api/signal/upload",
            json={
                "filenames": ["s1.webp", "bad.webp"],
                "title": "Demo Pack",
                "author": "Tester",
            },
        )
        assert bad_req.status_code == 400

        res = client.post(
            "/api/signal/upload",
            json={
                "filenames": ["s1.webp", "s2.webp"],
                "title": "Demo Pack",
                "author": "Tester",
                "default_emoji": "🙂",
                "open_on_phone": True,
            },
        )
        assert res.status_code == 200
        job_id = res.json()["job_id"]
        done = _wait_for_job(client, job_id)
        assert done["status"] == "done"
        assert done["result"]["total_packs"] == 1
        mock_open.assert_called_once_with("/bin/adb", fake_pack["sgnl_uri"])

        hist = client.get("/api/history").json()["items"]
        assert len(hist) == 1
        assert hist[0]["pack_id"] == "aabbccdd"

        reopen = client.post("/api/history/aabbccdd/open-phone")
        assert reopen.status_code == 200

        # Clearing local sticker workspace must remove files but preserve upload history.
        cleared = client.post("/api/workspace/clear")
        assert cleared.status_code == 200
        assert cleared.json()["cleared_files"] >= 3
        assert cleared.json()["counts"]["total"] == 0
        assert list(workspace_settings.raw_dir.glob("*.webp")) == []
        assert len(client.get("/api/history").json()["items"]) == 1

        deleted = client.delete("/api/history/aabbccdd")
        assert deleted.status_code == 200
        assert client.get("/api/history").json()["items"] == []
