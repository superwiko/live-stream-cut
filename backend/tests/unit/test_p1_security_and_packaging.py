"""Unit tests for P1-4 (security), P1-5 (legacy path cleanup), P1-6 (HF Xet), P1-12 (packaging)."""

from __future__ import annotations

import importlib
import json
import os
import sys
import threading
import types
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.config import AppConfig
from app.core.security import (
    extract_host_hostname,
    is_allowed_fetch_site,
    is_allowed_host,
    is_allowed_origin,
)
from app.main import create_app
from app.repositories import params_repo
from app.services.media import model_downloader

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_DIR = REPO_ROOT / "backend"


# ---------------------------------------------------------------------------
# P1-4: Local API Host / Origin / Sec-Fetch-Site & WebSocket Origin Security
# ---------------------------------------------------------------------------


def test_security_helper_parsing() -> None:
    assert extract_host_hostname("127.0.0.1:8790") == "127.0.0.1"
    assert extract_host_hostname("LOCALHOST:5175") == "localhost"
    assert extract_host_hostname("[::1]:8790") == "::1"
    assert extract_host_hostname("[::1]") == "::1"
    assert extract_host_hostname("testserver") == "testserver"
    assert extract_host_hostname("localhost@evil.com") is None
    assert extract_host_hostname("127.0.0.1:notaport") is None

    assert is_allowed_host("127.0.0.1:8790") is True
    assert is_allowed_host("localhost:5175") is True
    assert is_allowed_host("[::1]:8790") is True
    assert is_allowed_host("testserver") is True
    assert is_allowed_host("test") is True
    assert is_allowed_host("evil.com") is False
    assert is_allowed_host("attacker.local:8790") is False
    assert is_allowed_host("127.0.0.1.evil.com") is False
    assert is_allowed_host("") is False
    assert is_allowed_host(None) is False

    assert is_allowed_origin(None) is True
    assert is_allowed_origin("http://127.0.0.1:8790") is True
    assert is_allowed_origin("http://127.0.0.1:5175") is True
    assert is_allowed_origin("http://localhost:5175") is True
    assert is_allowed_origin("https://localhost:8790") is True
    assert is_allowed_origin("http://[::1]:8790") is True
    assert is_allowed_origin("https://evil.com") is False
    assert is_allowed_origin("http://evil.com:8790") is False
    assert is_allowed_origin("http://localhost@evil.com") is False
    assert is_allowed_origin("null") is False
    assert is_allowed_origin("") is False

    assert is_allowed_fetch_site(None, path="/api/session/start") is True
    assert is_allowed_fetch_site("same-origin", path="/api/session/start") is True
    assert is_allowed_fetch_site("same-site", path="/api/session/start") is True
    assert is_allowed_fetch_site("cross-site", path="/api/session/start") is False
    assert is_allowed_fetch_site("CROSS-SITE", path="/api/health") is False
    assert is_allowed_fetch_site("cross-site", path="/ws/console") is False
    assert is_allowed_fetch_site("cross-site", path="/") is True


def test_http_security_middleware_blocks_untrusted_host_origin_and_csrf(tmp_path: Path) -> None:
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg)

    with TestClient(app) as client:
        # Allowed local Host + Origin
        ok_resp = client.get(
            "/api/health",
            headers={
                "Host": "127.0.0.1:8790",
                "Origin": "http://127.0.0.1:5175",
            },
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["status"] == "ok"

        # Allowed IPv6 loopback Host + Origin
        ok_v6 = client.get(
            "/api/health",
            headers={
                "Host": "[::1]:8790",
                "Origin": "http://[::1]:5175",
            },
        )
        assert ok_v6.status_code == 200

        # Blocked DNS rebinding Host
        bad_host = client.get("/api/health", headers={"Host": "evil.com"})
        assert bad_host.status_code == 403

        bad_host_port = client.get("/api/health", headers={"Host": "attacker.local:8790"})
        assert bad_host_port.status_code == 403

        # Blocked untrusted Origin on POST
        bad_origin = client.post(
            "/api/settings/test",
            headers={
                "Host": "127.0.0.1:8790",
                "Origin": "https://evil.com",
            },
        )
        assert bad_origin.status_code == 403

        # Blocked null Origin on POST
        null_origin = client.post(
            "/api/settings/test",
            headers={
                "Host": "127.0.0.1:8790",
                "Origin": "null",
            },
        )
        assert null_origin.status_code == 403

        # Blocked cross-site Sec-Fetch-Site on POST (even without Origin)
        bad_fetch_site = client.post(
            "/api/session/stop",
            headers={
                "Host": "127.0.0.1:8790",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        assert bad_fetch_site.status_code == 403


def test_websocket_security_rejects_evil_origin_and_host(tmp_path: Path) -> None:
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg)

    with TestClient(app) as client:
        # Both /ws/console and /ws/stream reject evil Origin before accept
        for ws_path in ("/ws/console", "/ws/stream"):
            with (
                pytest.raises(WebSocketDisconnect) as exc_info,
                client.websocket_connect(
                    ws_path,
                    headers={
                        "Host": "127.0.0.1:8790",
                        "Origin": "https://evil.com",
                    },
                ),
            ):
                pass
            assert exc_info.value.code == 1008

        # Both /ws/console and /ws/stream reject evil Host before accept
        for ws_path in ("/ws/console", "/ws/stream"):
            with (
                pytest.raises(WebSocketDisconnect) as exc_info,
                client.websocket_connect(
                    ws_path,
                    headers={"Host": "evil.com"},
                ),
            ):
                pass
            assert exc_info.value.code == 1008

        # Valid local Host + Origin succeeds on /ws/console
        with client.websocket_connect(
            "/ws/console",
            headers={
                "Host": "127.0.0.1:8790",
                "Origin": "http://127.0.0.1:5175",
            },
        ) as ws:
            frame = ws.receive_json()
            assert frame["type"] == "init_snapshot"


# ---------------------------------------------------------------------------
# P1-5: No legacy ~/.live-auto fallback or selector note leak
# ---------------------------------------------------------------------------


def test_params_repo_ignores_legacy_live_auto_models_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "fake_home"
    legacy_model = fake_home / ".live-auto" / "models" / "Qwen3-ASR-1.7B-6bit"
    legacy_model.mkdir(parents=True, exist_ok=True)
    (legacy_model / "config.json").write_text("{}", encoding="utf-8")
    (legacy_model / "model.safetensors").write_bytes(b"weights")

    monkeypatch.setenv("HOME", str(fake_home))
    data_root = tmp_path / "livecut_data"
    detected = params_repo.default_asr_models_dir(data_root)
    assert detected == (data_root / "models").resolve()
    assert ".live-auto" not in str(detected)

    params_src = (BACKEND_DIR / "app" / "repositories" / "params_repo.py").read_text(
        encoding="utf-8"
    )
    assert "live-auto" not in params_src


def test_douyin_selectors_default_has_no_legacy_name_leak() -> None:
    selectors_path = BACKEND_DIR / "resources" / "douyin_selectors.default.json"
    raw = selectors_path.read_text(encoding="utf-8")
    assert "live-auto" not in raw
    parsed = json.loads(raw)
    assert "selectors" in parsed
    assert isinstance(parsed["selectors"]["live_ended_marker"], list)


# ---------------------------------------------------------------------------
# P1-6: Disable huggingface_hub Xet protocol so hf-mirror.com is not bypassed
# ---------------------------------------------------------------------------


def test_hf_hub_disable_xet_set_on_import_and_mirror_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Module import sets HF_HUB_DISABLE_XET=1 when unset
    monkeypatch.delenv("HF_HUB_DISABLE_XET", raising=False)
    importlib.reload(model_downloader)
    assert os.environ.get("HF_HUB_DISABLE_XET") == "1"

    monkeypatch.delenv("HF_HUB_DISABLE_XET", raising=False)
    import app.main as app_main

    importlib.reload(app_main)
    assert os.environ.get("HF_HUB_DISABLE_XET") == "1"

    monkeypatch.delenv("HF_HUB_DISABLE_XET", raising=False)
    import desktop_entry

    importlib.reload(desktop_entry)
    assert os.environ.get("HF_HUB_DISABLE_XET") == "1"

    # Mirror download forces HF_HUB_DISABLE_XET=1 right before snapshot_download
    captured: dict[str, Any] = {}
    fake_hf = types.ModuleType("huggingface_hub")

    def _fake_snapshot_download(*, repo_id: str, local_dir: str, endpoint: str) -> None:
        captured["xet"] = os.environ.get("HF_HUB_DISABLE_XET")
        captured["endpoint"] = endpoint
        captured["repo_id"] = repo_id
        captured["local_dir"] = local_dir

    fake_hf.snapshot_download = _fake_snapshot_download  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf)
    monkeypatch.setenv("HF_HUB_DISABLE_XET", "0")

    model_downloader._default_download_qwen(
        model_downloader.QWEN_17B_REPO,
        tmp_path / "qwen",
        model_downloader.HF_MIRROR_ENDPOINT,
        threading.Event(),
    )
    assert captured["xet"] == "1"
    assert captured["endpoint"] == model_downloader.HF_MIRROR_ENDPOINT


# ---------------------------------------------------------------------------
# P1-12: GPLv3 compliance, macOS 15 first-run guide, spec & Makefile gates
# ---------------------------------------------------------------------------


def test_license_and_third_party_notices_present_and_complete() -> None:
    license_path = REPO_ROOT / "LICENSE"
    notices_path = REPO_ROOT / "THIRD_PARTY_NOTICES.md"

    assert license_path.is_file()
    assert notices_path.is_file()

    license_text = license_path.read_text(encoding="utf-8")
    assert "MIT License" in license_text
    assert "THIRD_PARTY_NOTICES.md" in license_text

    notices_text = notices_path.read_text(encoding="utf-8")
    assert "FFmpeg" in notices_text
    assert "GPL" in notices_text
    assert "--enable-gpl" in notices_text
    assert "--enable-libx264" in notices_text
    assert "--enable-libx265" in notices_text
    assert "https://www.gnu.org/licenses/gpl-3.0.txt" in notices_text
    assert "https://ffmpeg.org/download.html" in notices_text


def test_packaging_spec_dmg_script_and_makefile_compliance() -> None:
    spec_text = (REPO_ROOT / "packaging" / "livecut.spec").read_text(encoding="utf-8")
    assert "LICENSE" in spec_text
    assert "THIRD_PARTY_NOTICES.md" in spec_text
    assert '"pytest_asyncio"' in spec_text

    dmg_text = (REPO_ROOT / "scripts" / "build_dmg.sh").read_text(encoding="utf-8")
    assert "隐私与安全性" in dmg_text
    assert "仍要打开" in dmg_text
    assert "xattr -cr /Applications/LiveCut.app" in dmg_text
    assert "THIRD_PARTY_NOTICES.md" in dmg_text
    assert "LICENSE" in dmg_text
    assert "右键打开" not in dmg_text

    makefile_text = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    assert "dmg: test" in makefile_text
