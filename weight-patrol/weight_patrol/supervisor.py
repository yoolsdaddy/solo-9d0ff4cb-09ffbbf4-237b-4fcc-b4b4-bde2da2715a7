"""容器内进程主管：拉起三类样例推理进程并维持运行，带装载限频。

* 各角色 PID 写入 ``/tmp/weight-patrol/<role>.pid``，巡检 API 据此发信号；
* 同一角色对同一权重文件(按设备号+inode)在任意 ``WP_LOAD_WINDOW_S`` 秒内
  最多发起 ``WP_LOAD_MAX`` 次装载；首次启动与装载失败都计一次；
* 额度用尽进入冷却，额度恢复后自动重试，无需人工干预；
* 权重文件被原子换入新文件(新 inode)且可装载时，冷却中的角色立即改用
  新文件的额度恢复，其余运行中的角色不受影响；
* 每次装载都先由 supervisor 打开 fd、按该 fd 的身份记账，再把同一个 fd
  交给子进程装载，因此"启动/重启"与"换文件"并发时，额度记到实际交给
  子进程的文件；
* 主管把各角色冷却状态原子写入 ``<PID_DIR>/load-state.json``，供 API 查询；
* 主管收到 SIGTERM 时终止全部子进程后退出。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

from .limiter import DEFAULT_MAX_LOADS, DEFAULT_WINDOW_S, LoadLimiter
from .procfs import FileId
from .weights import write_atomic

PID_DIR = os.environ.get("WP_PID_DIR", "/tmp/weight-patrol")
WEIGHT = os.environ.get("WP_WEIGHT_PATH", "/data/weights/model.bin")
SIZE_MB = int(os.environ.get("WP_WEIGHT_MB", "64"))
REWRITE_MB = int(os.environ.get("WP_REWRITE_MB", "16"))
MAX_LOADS = int(os.environ.get("WP_LOAD_MAX", str(DEFAULT_MAX_LOADS)))
WINDOW_S = float(os.environ.get("WP_LOAD_WINDOW_S", str(DEFAULT_WINDOW_S)))
ROLES = ("reader", "rewriter", "restarted")
STATE_FILE = os.path.join(PID_DIR, "load-state.json")

limiter = LoadLimiter(max_loads=MAX_LOADS, window_s=WINDOW_S)


class RoleState:
    def __init__(self, name: str) -> None:
        self.name = name
        self.proc: subprocess.Popen | None = None
        self.fid: FileId | None = None          # 当前运行进程装载的文件身份
        self.cooled_until: float | None = None  # None 表示不在冷却
        self.cooldown_fid: FileId | None = None  # 耗尽额度、触发冷却的文件
        self.last_exit_code: int | None = None
        self.last_error: str | None = None
        self.load_failures = 0


roles: dict[str, RoleState] = {name: RoleState(name) for name in ROLES}
stopping = False


# --------------------------------------------------------------------------
# 权重文件与 fd
# --------------------------------------------------------------------------

def _ensure_weight_exists() -> None:
    """仅当权重路径完全不存在时创建一个有效初始文件；已存在的空文件保持原样。"""
    if os.path.exists(WEIGHT):
        return
    os.makedirs(os.path.dirname(WEIGHT) or ".", exist_ok=True)
    write_atomic(WEIGHT, SIZE_MB * 1024 * 1024, fill=b"\0")


def _current_weight() -> tuple[int, FileId, int] | None:
    """打开当前路径上的权重文件，返回 (fd, 身份, 字节数)。"""
    try:
        fd = os.open(WEIGHT, os.O_RDONLY)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None
    fid = FileId(dev=f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}",
                 inode=st.st_ino)
    return fd, fid, st.st_size


# --------------------------------------------------------------------------
# 拉起与冷却
# --------------------------------------------------------------------------

def _write_pidfile(role: str, pid: int | None) -> None:
    os.makedirs(PID_DIR, exist_ok=True)
    path = os.path.join(PID_DIR, f"{role}.pid")
    if pid is None:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        fh.write(str(pid))
    os.replace(tmp, path)


def _start_cooldown(role: RoleState, fid: FileId) -> None:
    wait = limiter.retry_after(role.name, fid)
    if wait > 0:
        role.cooled_until = time.time() + wait
        role.cooldown_fid = fid
        print(f"[supervisor] {role.name} 装载额度已满({MAX_LOADS} 次/{WINDOW_S:g}s，"
              f"文件 inode={fid.inode})，冷却 {wait:.1f}s", flush=True)


def _spawn(role: RoleState) -> bool:
    """尝试一次装载；true 表示已发起(成功与否由子进程退出码体现)。"""
    opened = _current_weight()
    if opened is None:
        role.last_error = f"权重文件 {WEIGHT} 无法打开"
        print(f"[supervisor] {role.name} 无法打开权重文件 {WEIGHT}，稍后重试",
              flush=True)
        role.cooled_until = time.time() + 1.0
        role.cooldown_fid = None
        return False
    fd, fid, _size = opened

    if not limiter.allow(role.name, fid):
        os.close(fd)
        _start_cooldown(role, fid)
        return False

    # 先记账，再拉起：额度记到 fd 指向的文件，也就是子进程实际拿到的文件
    limiter.record(role.name, fid)
    cmd = [sys.executable, "-m", "weight_patrol.worker",
           "--role", role.name, "--weight", WEIGHT,
           "--size-mb", str(SIZE_MB), "--weight-fd", str(fd)]
    if role.name == "rewriter":
        cmd += ["--rewrite-mb", str(REWRITE_MB)]
    try:
        proc = subprocess.Popen(cmd, pass_fds=(fd,))
    except OSError as exc:
        os.close(fd)
        role.last_error = f"启动子进程失败: {exc}"
        role.load_failures += 1
        _write_pidfile(role.name, None)
        return False
    os.close(fd)  # 子进程已继承自己的副本
    role.proc = proc
    role.fid = fid
    role.cooled_until = None
    role.cooldown_fid = None
    role.last_exit_code = None
    _write_pidfile(role.name, proc.pid)
    print(f"[supervisor] 启动 {role.name} pid={proc.pid} "
          f"inode={fid.inode} 窗口内第 "
          f"{len(limiter.attempts(role.name, fid))}/{MAX_LOADS} 次", flush=True)
    return True


def _recover_with_new_file(role: RoleState) -> bool:
    """冷却中的角色检测到可装载的新文件(身份不同且有内容)时立即恢复。"""
    opened = _current_weight()
    if opened is None:
        return False
    fd, fid, size = opened
    changed = role.cooldown_fid is not None and fid != role.cooldown_fid
    if not changed or size <= 0 or not limiter.allow(role.name, fid):
        os.close(fd)
        return False
    os.close(fd)
    print(f"[supervisor] {role.name} 检测到新权重文件 inode={fid.inode}，"
          f"使用新文件额度恢复", flush=True)
    role.cooled_until = None
    role.cooldown_fid = None
    return _spawn(role)


# --------------------------------------------------------------------------
# 状态文件（供 API 查询冷却情况）
# --------------------------------------------------------------------------

def _write_state() -> None:
    now = time.time()
    data = {
        "generated_at": now,
        "max_loads": MAX_LOADS,
        "window_s": WINDOW_S,
        "weight_path": WEIGHT,
        "roles": {},
    }
    for name, role in roles.items():
        fid = role.fid or role.cooldown_fid
        attempts = limiter.attempts(name, fid, now) if fid else []
        cooled = role.cooled_until is not None and role.cooled_until > now
        remaining = max(0.0, role.cooled_until - now) if role.cooled_until else 0.0
        data["roles"][name] = {
            "pid": role.proc.pid if role.proc and role.proc.poll() is None else None,
            "state": ("cooling" if cooled else
                      ("running" if role.proc and role.proc.poll() is None else
                       "retrying")),
            "cooled": cooled,
            "cooldown_remaining_s": round(remaining, 3),
            "retry_at": role.cooled_until,
            "weight_dev": fid.dev if fid else None,
            "weight_inode": fid.inode if fid else None,
            "cooldown_fid_inode": (role.cooldown_fid.inode
                                   if role.cooldown_fid else None),
            "attempts_in_window": len(attempts),
            "max_loads": MAX_LOADS,
            "window_s": WINDOW_S,
            "load_failures": role.load_failures,
            "last_exit_code": role.last_exit_code,
            "last_error": role.last_error,
        }
    os.makedirs(PID_DIR, exist_ok=True)
    tmp = f"{STATE_FILE}.tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


# --------------------------------------------------------------------------
# 主循环
# --------------------------------------------------------------------------

def _shutdown(*_args) -> None:
    global stopping
    stopping = True
    for role in roles.values():
        if role.proc is not None:
            role.proc.terminate()
    deadline = time.time() + 5
    for role in roles.values():
        if role.proc is None:
            continue
        remaining = max(0.0, deadline - time.time())
        try:
            role.proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            role.proc.kill()
    sys.exit(0)


def _handle_exit(role: RoleState) -> None:
    """子进程已退出：记录退出码并清空句柄，等待下一轮重试。"""
    proc = role.proc
    if proc is None:
        return
    rc = proc.poll()
    if rc is None:
        return
    role.last_exit_code = rc
    if rc == 2:
        role.load_failures += 1
        role.last_error = "权重装载失败(空文件或映射失败)"
    else:
        role.last_error = f"进程退出 rc={rc}"
    print(f"[supervisor] {role.name}(pid={proc.pid}) 退出 rc={rc}，"
          f"将按装载额度重试", flush=True)
    role.proc = None
    role.fid = None
    _write_pidfile(role.name, None)


def main() -> int:
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    _ensure_weight_exists()
    for role in roles.values():
        _spawn(role)
    _write_state()

    while not stopping:
        time.sleep(0.2)
        for role in roles.values():
            if role.proc is not None and role.proc.poll() is None:
                continue
            if role.proc is not None:
                _handle_exit(role)
            now = time.time()
            if role.cooled_until is not None and role.cooled_until > now:
                # 冷却期内：若路径换成了另一个可装载文件，立即用新额度恢复
                if role.cooldown_fid is not None and _recover_with_new_file(role):
                    continue
                continue
            if role.cooled_until is not None:
                print(f"[supervisor] {role.name} 冷却结束，自动重试", flush=True)
                role.cooled_until = None
                role.cooldown_fid = None
            _spawn(role)
        _write_state()
    return 0


if __name__ == "__main__":
    sys.exit(main())
