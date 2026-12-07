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
