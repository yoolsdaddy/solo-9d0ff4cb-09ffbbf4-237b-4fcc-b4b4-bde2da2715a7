"""supervisor 装载限频的集成测试：真实拉起 supervisor / worker，配合 API 路由。

用短窗口(2s)与 2MB 权重缩小耗时；核心断言：
* 空权重下被重启的角色连续装载失败，3 次后进入冷却；
* 冷却中 API 可见 cooled 与剩余等待时间；
* 原子换入有效文件后，冷却角色立即用新文件的额度恢复；
* 其余运行中角色 PID 与所映射的旧 inode 均不受影响。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest
from fastapi.testclient import TestClient

from weight_patrol import api
from weight_patrol.supervisor import RoleState, _spawn
from weight_patrol.limiter import LoadLimiter
from weight_patrol.weights import file_id as weight_file_id, write_atomic

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _wait(pred, timeout=10.0, interval=0.1, desc=""):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = pred()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"等待超时: {desc}")


@pytest.fixture()
def supervisor_stack(tmp_path):
    run = tmp_path / "run"
    pids = run / "pids"
    weight = run / "weights" / "model.bin"
    run.mkdir(parents=True)
    env = dict(
        os.environ,
        WP_WEIGHT_PATH=str(weight),
        WP_WEIGHT_MB="2",
        WP_REWRITE_MB="1",
        WP_PID_DIR=str(pids),
        WP_LOAD_MAX="3",
        WP_LOAD_WINDOW_S="2.0",
        PYTHONPATH=ROOT,
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "weight_patrol.supervisor"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        yield proc, str(weight), str(pids)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def _state(pids):
    try:
        with open(os.path.join(pids, "load-state.json")) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _client(pids, weight, monkeypatch):
    monkeypatch.setattr(api, "PID_DIR", pids)
    monkeypatch.setattr(api, "LOAD_STATE_FILE", os.path.join(pids, "load-state.json"))
    monkeypatch.setattr(api, "WEIGHT_PATH", weight)
    return TestClient(api.app)


def test_empty_weight_cooldown_then_swap_recovers(supervisor_stack, monkeypatch):
    sup, weight, pids = supervisor_stack
    client = _client(pids, weight, monkeypatch)

    # 1) 初始有效权重：三角色全部运行
    running = _wait(lambda: (lambda s: s if s and all(
        r["state"] == "running" for r in s["roles"].values()) else None)(_state(pids)),
        desc="三角色初始运行")
    old_inode = running["roles"]["reader"]["weight_inode"]
    old_pids = {n: running["roles"][n]["pid"] for n in ("reader", "rewriter", "restarted")}

    status = client.get("/control/load-status").json()
    assert status["cooled_roles"] == []
    assert all(r["attempts_in_window"] == 1 for r in status["roles"].values())

    # 2) 原子换入空文件 → 重启 restarted：装载失败并反复拉起，直到冷却
    swap = client.post("/control/swap-weight", params={"empty": "true"}).json()
    assert swap["size_bytes"] == 0 and swap["empty"] is True
    resp = client.post("/control/restart")
    assert resp.status_code == 200

    cooled = _wait(lambda: (lambda s: s if s and s["roles"]["restarted"]["cooled"]
                            else None)(_state(pids)),
                   desc="restarted 进入冷却")
    r = cooled["roles"]["restarted"]
    assert r["attempts_in_window"] == 3
    assert r["load_failures"] >= 3
    assert r["last_exit_code"] == 2
    assert 0 < r["cooldown_remaining_s"] <= 2.0
    assert r["pid"] is None

    status = client.get("/control/load-status").json()
    assert set(status["cooled_roles"]) == {"restarted"}
    assert status["roles"]["restarted"]["cooled"] is True
    assert status["roles"]["restarted"]["cooldown_remaining_ms"] > 0

    # 其余运行中角色照常工作：PID 不变、仍映射旧 inode
    for name in ("reader", "rewriter"):
        assert status["roles"][name]["pid"] == old_pids[name]
        assert status["roles"][name]["cooled"] is False
        assert status["roles"][name]["weight_inode"] == old_inode

    # 3) 原子换入有效文件：冷却角色立即按新文件额度恢复，其余角色不动
    good = client.post("/control/swap-weight", params={"size_mb": 2}).json()
    assert good["size_bytes"] == 2 * 1024 * 1024
    recovered = _wait(lambda: (lambda s: s if s and s["roles"]["restarted"]["state"] == "running"
                               and s["roles"]["restarted"]["weight_inode"] == good["inode"]
                               else None)(_state(pids)),
                      desc="restarted 用新文件恢复")
    r = recovered["roles"]["restarted"]
    assert r["pid"] != old_pids["restarted"]
    assert r["attempts_in_window"] == 1   # 只用了新文件的一次额度
    assert r["cooldown_fid_inode"] is None
    for name in ("reader", "rewriter"):
        assert recovered["roles"][name]["pid"] == old_pids[name]
        assert recovered["roles"][name]["weight_inode"] == old_inode

    # 冷却消除后 API 状态同步
    status = client.get("/control/load-status").json()
    assert status["cooled_roles"] == []

    # 4) 子进程实际映射的就是 supervisor 记账的那个 inode
    proc_pid = recovered["roles"]["restarted"]["pid"]

    def new_file_mapped():
        if not os.path.exists(f"/proc/{proc_pid}/maps"):
            return None
        with open(f"/proc/{proc_pid}/maps") as fh:
            maps = fh.read()
        return maps if f" {good['inode']} " in maps else None

    maps = _wait(new_file_mapped, desc="restarted 映射新文件")
    assert f" {old_inode} " not in maps


def test_auto_retry_after_cooldown(supervisor_stack, monkeypatch):
    """保持空文件：冷却结束后自动重试一次，再次失败又进入冷却。"""
    sup, weight, pids = supervisor_stack
    client = _client(pids, weight, monkeypatch)
    _wait(lambda: (lambda s: s if s and all(
        r["state"] == "running" for r in s["roles"].values()) else None)(_state(pids)),
        desc="三角色初始运行")
    client.post("/control/swap-weight", params={"empty": "true"})
    client.post("/control/restart")

    first = _wait(lambda: (lambda s: s if s and s["roles"]["restarted"]["cooled"]
                           else None)(_state(pids)),
                  desc="首次冷却")
    assert first["roles"]["restarted"]["attempts_in_window"] == 3
    failures_at_cooldown = first["roles"]["restarted"]["load_failures"]

    # 冷却结束后自动重试：失败计数继续增长（说明无需人工干预）
    _wait(lambda: (lambda s: s if s and s["roles"]["restarted"]["load_failures"]
                   >= failures_at_cooldown + 1 else None)(_state(pids)),
          timeout=8.0, desc="冷却结束后自动重试")
    # 再次失败后重新进入冷却，且任意时刻窗口内装载仍不超过 3 次
    again = _wait(lambda: (lambda s: s if s and s["roles"]["restarted"]["cooled"]
                           else None)(_state(pids)),
                  timeout=8.0, desc="自动重试后重新冷却")
    assert again["roles"]["restarted"]["attempts_in_window"] <= 3


def test_spawn_accounts_fd_not_path_after_swap(tmp_path, monkeypatch):
    """启动与换文件相撞：额度与状态都记在实际交给子进程装载的文件。"""
    import weight_patrol.supervisor as sup

    weight = tmp_path / "model.bin"
    write_atomic(str(weight), 1024 * 1024)
    monkeypatch.setattr(sup, "WEIGHT", str(weight))
    old_fid = weight_file_id(str(weight))
    # 模拟 supervisor 已打开旧文件，随后路径被原子换入新文件
    opened = sup._current_weight()
    assert opened is not None
    fd, fid, size = opened
    assert fid == old_fid
    new_fid = write_atomic(str(weight), 1024 * 1024)
    assert new_fid != old_fid

    role = RoleState("reader")
    limiter = LoadLimiter(3, 30.0)
    monkeypatch.setattr(sup, "WEIGHT", str(weight))
    monkeypatch.setattr(sup, "SIZE_MB", 1)
    monkeypatch.setattr(sup, "PID_DIR", str(tmp_path / "pids"))
    monkeypatch.setattr(sup, "limiter", limiter)
    monkeypatch.setattr(sup, "_current_weight", lambda: (fd, fid, size))
    try:
        assert sup._spawn(role) is True
        # 记账记在旧文件（实际交给子进程的那个），新文件额度未被消耗
        assert limiter.attempts("reader", old_fid) != []
        assert limiter.attempts("reader", new_fid) == []
        assert role.fid == old_fid
        child = role.proc

        def weight_mapped():
            if child.poll() is not None:
                raise AssertionError(f"reader 提前退出 rc={child.poll()}")
            with open(f"/proc/{child.pid}/maps") as fh:
                maps = fh.read()
            return maps if f" {old_fid.inode} " in maps else None

        maps = _wait(weight_mapped, desc="子进程映射旧文件")
        assert f" {new_fid.inode} " not in maps
    finally:
        if role.proc and role.proc.poll() is None:
            role.proc.terminate()
            role.proc.wait(timeout=5)
