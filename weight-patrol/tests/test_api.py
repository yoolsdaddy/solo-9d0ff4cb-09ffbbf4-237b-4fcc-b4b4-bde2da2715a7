"""FastAPI 路由测试，使用假 proc 树与 monkeypatch 的配置。"""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from weight_patrol import api
from weight_patrol.config import Settings

from .conftest import patch_inode, weight_smaps


@pytest.fixture()
def client(fake_proc, monkeypatch):
    proc_root, weight, make_pid = fake_proc
    text1 = patch_inode(weight_smaps(anon_kb=0), weight)
    text2 = patch_inode(weight_smaps(anon_kb=2048), weight)
    make_pid(2001, "reader", text1, "python -m weight_patrol.worker --role reader")
    make_pid(2002, "rewriter", text2,
             "python -m weight_patrol.worker --role rewriter")
    cfg = Settings(weight_paths=[weight], deadline_ms=300,
                   proc_root=proc_root, exclude_self=False)
    monkeypatch.setattr(api, "default_settings", cfg)
    with TestClient(api.app) as c:
        yield c, weight


def test_health(client):
    c, _ = client
    resp = c.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_inspect_payload_shape_and_totals(client):
    c, weight = client
    resp = c.get("/inspect")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["process_count"] == 2
    assert body["totals"]["anonymous_bytes"] == 2048 * 1024
    assert body["weight_paths"] == [weight]
    assert "sampled_at_iso" in body and body["window_ms"] >= 0
    comms = {p["comm"] for p in body["processes"]}
    assert comms == {"reader", "rewriter"}
    # 默认不带逐 VMA 明细
    assert "vmas" not in body["processes"][0]


def test_inspect_include_vmas(client):
    c, _ = client
    body = c.get("/inspect", params={"include_vmas": True}).json()
    vmas = body["processes"][0]["vmas"]
    assert len(vmas) == 1
    assert vmas[0]["anonymous_bytes"] in (0, 2048 * 1024)
    assert vmas[0]["path"].endswith("model.bin")


def test_inspect_deadline_param_validation(client):
    c, _ = client
    assert c.get("/inspect", params={"deadline_ms": 1}).status_code == 422
    assert c.get("/inspect", params={"deadline_ms": 99999}).status_code == 422
    ok = c.get("/inspect", params={"deadline_ms": 200})
    assert ok.status_code == 200
    assert ok.json()["deadline_ms"] == 200


def test_process_vmas_detail_and_404(client):
    c, _ = client
    ok = c.get("/processes/2002/vmas")
    assert ok.status_code == 200
    assert ok.json()["anonymous_bytes"] == 2048 * 1024
    missing = c.get("/processes/9999/vmas")
    assert missing.status_code == 404


def test_pending_response_when_volatile(client, monkeypatch):
    c, _ = client
    calls = {"n": 0}
    real_inspect = api.procfs.inspect

    def flaky_inspect(settings):
        calls["n"] += 1
        result = real_inspect(settings)
        if calls["n"] == 1:
            result.status = "pending"
            result.note = "测试注入：待核"
            result.last_mismatch = "快照指纹不一致 aaa != bbb"
        return result

    monkeypatch.setattr(api.procfs, "inspect", flaky_inspect)
    body = c.get("/inspect").json()
    assert body["status"] == "pending"
    assert "待核" in body["note"]
    assert body["last_mismatch"].startswith("快照指纹不一致")


def test_load_status_missing_state_returns_503(client, monkeypatch, tmp_path):
    c, _ = client
    monkeypatch.setattr(api, "PID_DIR", str(tmp_path))
    monkeypatch.setattr(api, "LOAD_STATE_FILE", str(tmp_path / "load-state.json"))
    resp = c.get("/control/load-status")
    assert resp.status_code == 503


def test_load_status_reports_cooldown(client, monkeypatch, tmp_path):
    import json
    import time

    c, _ = client
    pids = tmp_path / "pids"
    pids.mkdir()
    state_file = pids / "load-state.json"
    retry_at = time.time() + 12.5
    state_file.write_text(json.dumps({
        "generated_at": time.time(),
        "max_loads": 3, "window_s": 30.0, "weight_path": "/data/weights/model.bin",
        "roles": {
            "reader": {"pid": 741, "state": "running", "cooled": False,
                       "retry_at": None, "attempts_in_window": 1,
                       "max_loads": 3, "window_s": 30.0, "weight_inode": 101,
                       "cooldown_fid_inode": None, "load_failures": 0,
                       "last_exit_code": None, "last_error": None},
            "restarted": {"pid": None, "state": "cooling", "cooled": True,
                          "retry_at": retry_at, "attempts_in_window": 3,
                          "max_loads": 3, "window_s": 30.0, "weight_inode": 202,
                          "cooldown_fid_inode": 202, "load_failures": 3,
                          "last_exit_code": 2, "last_error": "装载失败"},
        },
    }))
    monkeypatch.setattr(api, "PID_DIR", str(pids))
    monkeypatch.setattr(api, "LOAD_STATE_FILE", str(state_file))
    body = c.get("/control/load-status").json()
    assert body["cooled_roles"] == ["restarted"]
    assert body["roles"]["reader"]["cooled"] is False
    r = body["roles"]["restarted"]
    assert r["state"] == "cooling"
    assert 0 < r["cooldown_remaining_s"] <= 12.5
    assert r["cooldown_remaining_ms"] == int(r["cooldown_remaining_s"] * 1000) or \
        abs(r["cooldown_remaining_ms"] - r["cooldown_remaining_s"] * 1000) < 1000
    assert r["attempts_in_window"] == 3
    assert r["last_exit_code"] == 2


def test_swap_weight_empty_and_size(client, monkeypatch, tmp_path):
    c, weight = client
    monkeypatch.setattr(api, "WEIGHT_PATH", weight)
    before = os.stat(weight).st_ino
    empty = c.post("/control/swap-weight", params={"empty": True}).json()
    assert empty["empty"] is True and empty["size_bytes"] == 0
    assert empty["inode"] != before
    assert os.path.getsize(weight) == 0

    good = c.post("/control/swap-weight", params={"size_mb": 2}).json()
    assert good["size_bytes"] == 2 * 1024 * 1024
    assert os.path.getsize(weight) == 2 * 1024 * 1024
    assert good["inode"] == os.stat(weight).st_ino


def test_restart_conflict_when_role_not_running(client, monkeypatch, tmp_path):
    c, _ = client
    pids = tmp_path / "pids"
    pids.mkdir()
    (pids / "restarted.pid").write_text("0")
    monkeypatch.setattr(api, "PID_DIR", str(pids))
    resp = c.post("/control/restart")
    assert resp.status_code == 409
    assert "冷却" in resp.json()["detail"]
