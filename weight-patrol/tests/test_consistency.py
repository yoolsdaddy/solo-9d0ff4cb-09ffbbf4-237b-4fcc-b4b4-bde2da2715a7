"""有界一致性采样的单元测试。"""

from __future__ import annotations

import os

from weight_patrol import procfs

from .conftest import patch_inode, weight_smaps


def _make_three_processes(proc_root, weight, make_pid, anon_kbs):
    for pid, (comm, anon) in enumerate(anon_kbs, start=1000):
        text = patch_inode(weight_smaps(anon_kb=anon), weight)
        make_pid(pid, comm, text, f"python worker --role {comm}")


def test_stable_snapshot_is_ok(fake_proc, settings_factory):
    proc_root, weight, make_pid = fake_proc
    _make_three_processes(
        proc_root, weight, make_pid,
        [("reader", 0), ("rewriter", 4096), ("restarted", 4096)],
    )
    result = procfs.inspect(settings_factory(proc_root, weight, deadline_ms=500))
    assert result.status == "ok"
    assert result.process_count == 3
    assert result.attempts >= 1
    # 合计 = 三进程匿名页之和，单位字节
    assert result.total_anonymous_bytes == (0 + 4096 + 4096) * 1024
    pids = {p.pid for p in result.processes}
    assert pids == {1000, 1001, 1002}
    assert result.total_weight_bytes == 3 * 4096 * 1024


def test_volatile_snapshot_becomes_pending(fake_proc, settings_factory,
                                           monkeypatch):
    proc_root, weight, make_pid = fake_proc
    _make_three_processes(
        proc_root, weight, make_pid,
        [("reader", 0), ("rewriter", 1024), ("restarted", 4096)],
    )
    settings = settings_factory(proc_root, weight, deadline_ms=120)

    # 让每一轮快照的匿名值都变化，模拟持续改写窗口
    real_snapshot = procfs._snapshot
    counter = {"n": 0}

    def flaky_snapshot(proc_root_arg, ids, names, exclude_pid):
        counter["n"] += 1
        reports, transient = real_snapshot(proc_root_arg, ids, names, exclude_pid)
        for rep in reports:
            if rep.comm == "rewriter":
                for vma in rep.vmas:
                    vma.stats["Anonymous"] = 1024 + counter["n"]
        return reports, transient

    monkeypatch.setattr(procfs, "_snapshot", flaky_snapshot)
    result = procfs.inspect(settings)
    assert result.status == "pending"
    assert result.note is not None
    assert result.last_mismatch is not None and "指纹不一致" in result.last_mismatch
    # 待核仍带回最后一轮数据，但不能被当作核对结论
    assert result.process_count == 3
    assert result.window_ms >= settings.deadline_ms - 50


def test_transient_process_disappearance_retries_then_ok(fake_proc,
                                                         settings_factory,
                                                         monkeypatch):
    proc_root, weight, make_pid = fake_proc
    _make_three_processes(
        proc_root, weight, make_pid,
        [("reader", 0), ("rewriter", 2048), ("restarted", 4096)],
    )
    settings = settings_factory(proc_root, weight, deadline_ms=1000)
    real_snapshot = procfs._snapshot
    calls = {"n": 0}

    def first_round_blip(proc_root_arg, ids, names, exclude_pid):
        calls["n"] += 1
        reports, transient = real_snapshot(proc_root_arg, ids, names, exclude_pid)
        if calls["n"] == 1:
            return reports, "pid=1001: 进程在读取中消失"
        return reports, transient

    monkeypatch.setattr(procfs, "_snapshot", first_round_blip)
    result = procfs.inspect(settings)
    assert result.status == "ok"
    assert result.attempts == 2
    assert result.total_anonymous_bytes == (0 + 2048 + 4096) * 1024


def test_deadline_with_permanent_transient_is_pending(fake_proc,
                                                      settings_factory,
                                                      monkeypatch):
    proc_root, weight, make_pid = fake_proc
    _make_three_processes(proc_root, weight, make_pid,
                          [("reader", 0), ("rewriter", 0), ("restarted", 0)])
    settings = settings_factory(proc_root, weight, deadline_ms=80)
    real_snapshot = procfs._snapshot

    def always_blip(proc_root_arg, ids, names, exclude_pid):
        reports, _ = real_snapshot(proc_root_arg, ids, names, exclude_pid)
        return reports, "pid=1000: 重启中，smaps 暂时不可读"

    monkeypatch.setattr(procfs, "_snapshot", always_blip)
    result = procfs.inspect(settings)
    assert result.status == "pending"
    assert "重启中" in (result.last_mismatch or "")
