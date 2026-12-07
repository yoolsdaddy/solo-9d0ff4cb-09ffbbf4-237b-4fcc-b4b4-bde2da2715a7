"""FastAPI 巡检接口。

核心接口
========
* ``GET  /health``                存活检查
* ``GET  /inspect``               一致性采样巡检(主接口)
* ``GET  /inspect?deadline_ms=``  临时调整一致性时限
* ``GET  /processes/{pid}/vmas``  查看某进程命中权重的逐 VMA 明细
* ``POST /control/churn/on|off``  打开/关闭改写抖动(制造不一致窗口)
* ``POST /control/rewrite-step``  推进一轮单页改写
* ``POST /control/restart``       终止并重启 restarted 样例进程
"""

from __future__ import annotations

import os
import signal

from fastapi import FastAPI, HTTPException, Query

from . import procfs
from .config import Settings, settings as default_settings
from .procfs import InspectionResult, ProcessReport

app = FastAPI(
    title="weight-patrol",
    version="1.0.0",
    description="巡检共享模型权重映射中各进程匿名(COW 改写)页字节数与合计",
)


# --------------------------------------------------------------------------
# 序列化
# --------------------------------------------------------------------------

def _vma_dict(vma: procfs.Vma) -> dict:
    return {
        "start": f"0x{vma.start:x}",
        "end": f"0x{vma.end:x}",
        "perms": vma.perms,
        "offset": vma.offset,
        "dev": vma.dev,
        "inode": vma.inode,
        "path": vma.path,
        "size_bytes": vma.size_bytes,
        "anonymous_bytes": vma.anonymous_bytes,
        "anon_huge_bytes": vma.anonymous_huge_bytes,
        "rss_bytes": vma.rss_bytes,
        "pss_bytes": vma.pss_bytes,
        "swap_bytes": vma.swapped_anon_bytes,
    }


def _process_dict(rep: ProcessReport, include_vmas: bool) -> dict:
    data = {
        "pid": rep.pid,
        "comm": rep.comm,
        "cmdline": rep.cmdline,
        "weight_vma_count": rep.vma_count,
        "weight_mapped_bytes": rep.weight_bytes,
        "anonymous_bytes": rep.anonymous_bytes,
        "anon_huge_bytes": rep.anon_huge_bytes,
        "anon_pages": rep.anon_pages,
        "rss_bytes": rep.rss_bytes,
        "pss_bytes": rep.pss_bytes,
        "swap_bytes": rep.swap_bytes,
        "transient": rep.transient,
    }
    if include_vmas:
        data["vmas"] = [_vma_dict(v) for v in rep.vmas]
    return data


def _result_dict(result: InspectionResult, include_vmas: bool = False) -> dict:
    return {
        "status": result.status,
        "sampled_at": result.sampled_at,
        "sampled_at_iso": _iso(result.sampled_at),
        "window_ms": result.window_ms,
        "attempts": result.attempts,
        "deadline_ms": result.deadline_ms,
        "weight_paths": result.weight_paths,
        "process_count": result.process_count,
        "totals": {
            "weight_mapped_bytes": result.total_weight_bytes,
            "anonymous_bytes": result.total_anonymous_bytes,
            "anon_huge_bytes": result.total_anon_huge_bytes,
            "rss_bytes": result.total_rss_bytes,
            "pss_bytes": result.total_pss_bytes,
            "swap_bytes": result.total_swap_bytes,
        },
        "processes": [_process_dict(p, include_vmas) for p in result.processes],
        "note": result.note,
        "last_mismatch": result.last_mismatch,
    }


def _iso(epoch: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


# --------------------------------------------------------------------------
# 路由
# --------------------------------------------------------------------------

@app.get("/health")
def health() -> dict:
    return {"status": "ok", "proc_root": default_settings.proc_root}


@app.get("/inspect")
def inspect(deadline_ms: int | None = Query(default=None, ge=10, le=30000),
            include_vmas: bool = False) -> dict:
    cfg = default_settings
    if deadline_ms is not None:
        cfg = Settings(weight_paths=list(cfg.weight_paths),
                       deadline_ms=deadline_ms,
                       proc_root=cfg.proc_root,
                       exclude_self=cfg.exclude_self)
    result = procfs.inspect(cfg)
    return _result_dict(result, include_vmas=include_vmas)


@app.get("/processes/{pid}/vmas")
def process_vmas(pid: int) -> dict:
    ids, names = procfs.build_weight_index(default_settings.weight_paths)
    try:
        rep = procfs.collect_process(default_settings.proc_root, pid, ids, names)
    except procfs.ProcUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not rep.vma_count:
        raise HTTPException(
            status_code=404,
            detail=f"pid={pid} 没有命中权重 {default_settings.weight_paths} 的私有映射",
        )
    return _process_dict(rep, include_vmas=True)


# --------------------------------------------------------------------------
# 样例进程控制(通过 supervisor 写下的 pidfile)
# --------------------------------------------------------------------------

PID_DIR = os.environ.get("WP_PID_DIR", "/tmp/weight-patrol")


def _read_pid(role: str) -> int:
    path = os.path.join(PID_DIR, f"{role}.pid")
    try:
        with open(path) as fh:
            return int(fh.read().strip())
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409,
                            detail=f"样例进程 {role} 不可用: {exc}") from exc


def _churn_state() -> str:
    try:
        with open(os.path.join(PID_DIR, "rewriter.state")) as fh:
            return fh.read().strip()
    except OSError:
        return "unknown"


def _set_churn(want_on: bool) -> dict:
    state = _churn_state()
    target = "on" if want_on else "off"
    if state == target:
        return {"role": "rewriter", "churn": state, "signal": None,
                "sent": False, "note": "已是目标状态，无需信号"}
    info = _send("rewriter", signal.SIGUSR1)
    info["churn"] = target
    return info


@app.post("/control/churn/on")
def churn_on() -> dict:
    return _set_churn(True)


@app.post("/control/churn/off")
def churn_off() -> dict:
    return _set_churn(False)


def _send(role: str, sig: int) -> dict:
    pid = _read_pid(role)
    try:
        os.kill(pid, sig)
    except ProcessLookupError as exc:
        raise HTTPException(status_code=409,
                            detail=f"pid={pid} 已退出(可能正在重启)") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"role": role, "pid": pid, "signal": sig, "sent": True}


@app.post("/control/rewrite-step")
def rewrite_step() -> dict:
    return _send("rewriter", signal.SIGUSR2)


@app.post("/control/restart")
def restart_worker() -> dict:
    """终止 restarted 样例进程；supervisor 会立即重新拉起它。"""
    info = _send("restarted", signal.SIGTERM)
    info["restarting"] = True
    return info
