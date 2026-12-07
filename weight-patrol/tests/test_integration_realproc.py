"""真实 procfs 集成测试：拉起样例 worker，验证内核 COW 记账。

这些测试直接读 /proc，需要环境允许 ptrace_may_access(同用户进程默认可读)。
"""

from __future__ import annotations

import mmap
import os
import signal
import subprocess
import sys
import time

import pytest

from weight_patrol import procfs
from weight_patrol.config import Settings

pytestmark = pytest.mark.skipif(
    not os.access("/proc/self/smaps", os.R_OK),
    reason="当前环境不可读 /proc smaps",
)


def _spawn(tmp_path, role, size_mb=4, rewrite_mb=1):
    weight = str(tmp_path / "model.bin")
    env = dict(os.environ, WP_PID_DIR=str(tmp_path / "pids"))
    proc = subprocess.Popen(
        [sys.executable, "-m", "weight_patrol.worker",
         "--role", role, "--weight", weight,
         "--size-mb", str(size_mb), "--rewrite-mb", str(rewrite_mb)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    # 等待权重文件与映射就绪
    deadline = time.time() + 10
    while time.time() < deadline:
        if os.path.exists(weight) and os.path.getsize(weight) > 0:
            try:
                ids, names = procfs.build_weight_index([weight])
                rep = procfs.collect_process("/proc", proc.pid, ids, names)
                if rep.vma_count:
                    return proc, weight
            except procfs.ProcUnavailable:
                pass
        time.sleep(0.05)
    proc.kill()
    raise AssertionError(f"worker {role} 未在时限内就绪")


def _settings(weight, deadline_ms=1000):
    return Settings(weight_paths=[weight], deadline_ms=deadline_ms,
                    proc_root="/proc", exclude_self=True)


@pytest.fixture()
def workers(tmp_path):
    procs = []

    def spawn(role, **kw):
        proc, weight = _spawn(tmp_path, role, **kw)
        procs.append(proc)
        return proc, weight

    yield spawn

    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
    for proc in procs:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_reader_has_no_anonymous_pages(workers):
    proc, weight = workers("reader", size_mb=4)
    time.sleep(0.3)  # 让只读触碰完成
    result = procfs.inspect(_settings(weight))
    assert result.status == "ok"
    assert result.process_count == 1
    rep = result.processes[0]
    assert rep.pid == proc.pid
    assert rep.anonymous_bytes == 0
    assert rep.weight_bytes == 4 * 1024 * 1024
    assert rep.rss_bytes > 0  # 只读页仍计入 RSS(共享干净页)


def test_rewriter_anonymous_matches_rewritten_bytes(workers):
    proc, weight = workers("rewriter", size_mb=4, rewrite_mb=1)
    time.sleep(0.3)
    result = procfs.inspect(_settings(weight))
    assert result.status == "ok"
    rep = result.processes[0]
    # 改写 1 MiB → 恰好 256 个 4KiB 匿名页
    assert rep.anonymous_bytes == 1024 * 1024
    assert rep.anon_pages == 1024 * 1024 // mmap.PAGESIZE


def test_full_cow_restarted_worker(workers):
    proc, weight = workers("restarted", size_mb=4)
    time.sleep(0.5)
    result = procfs.inspect(_settings(weight))
    assert result.status == "ok"
    rep = result.processes[0]
    assert rep.anonymous_bytes == 4 * 1024 * 1024
    assert rep.anon_pages == 4 * 1024 * 1024 // mmap.PAGESIZE


def test_three_workers_total_aggregation(workers):
    r_proc, weight = workers("reader", size_mb=4)
    w_proc, _ = workers("rewriter", size_mb=4, rewrite_mb=1)
    x_proc, _ = workers("restarted", size_mb=4)
    time.sleep(0.6)
    result = procfs.inspect(_settings(weight))
    assert result.status == "ok"
    assert result.process_count == 3
    by_pid = {p.pid: p for p in result.processes}
    assert by_pid[r_proc.pid].anonymous_bytes == 0
    assert by_pid[w_proc.pid].anonymous_bytes == 1024 * 1024
    assert by_pid[x_proc.pid].anonymous_bytes == 4 * 1024 * 1024
    assert result.total_anonymous_bytes == 5 * 1024 * 1024
    # 所有数字来自同一采样时点(双轮指纹一致)
    assert result.attempts >= 1


def test_churn_causes_pending_then_recovers(workers):
    proc, weight = workers("rewriter", size_mb=4, rewrite_mb=1)
    time.sleep(0.3)
    # 打开持续抖动：短时限内无法取得一致快照
    os.kill(proc.pid, signal.SIGUSR1)
    time.sleep(0.2)
    pending = procfs.inspect(_settings(weight, deadline_ms=150))
    assert pending.status == "pending"
    assert pending.note is not None

    # 关闭抖动后恢复一致采样
    os.kill(proc.pid, signal.SIGUSR1)
    time.sleep(0.2)
    ok = procfs.inspect(_settings(weight, deadline_ms=1000))
    assert ok.status == "ok"


def test_rewrite_step_grows_anonymous(workers):
    proc, weight = workers("rewriter", size_mb=4, rewrite_mb=1)
    time.sleep(0.3)
    before = procfs.inspect(_settings(weight))
    base = before.processes[0].anonymous_bytes
    os.kill(proc.pid, signal.SIGUSR2)
    time.sleep(0.2)
    after = procfs.inspect(_settings(weight))
    assert after.status == "ok"
    assert after.processes[0].anonymous_bytes >= base + mmap.PAGESIZE


def test_pid_gone_during_restart_is_pending_or_recovers(workers, tmp_path):
    proc, weight = workers("restarted", size_mb=2)
    time.sleep(0.3)
    # 模拟重启：杀掉旧进程，另起新进程。期间的巡检要么待核，要么恢复 ok
    proc.terminate()
    proc.wait(timeout=5)
    new_proc, _ = _spawn(tmp_path, "restarted", size_mb=2)
    try:
        result = procfs.inspect(_settings(weight, deadline_ms=800))
        assert result.status in ("ok", "pending")
        if result.status == "ok":
            assert result.processes[0].pid == new_proc.pid
    finally:
        new_proc.terminate()
        new_proc.wait(timeout=5)
