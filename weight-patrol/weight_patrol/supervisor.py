"""容器内进程主管：拉起三类样例推理进程并维持运行。

* 各角色 PID 写入 ``/tmp/weight-patrol/<role>.pid``，巡检 API 据此发信号；
* ``restarted`` 角色被信号终止后会被自动重新拉起，演示"单独重启"；
* 主管收到 SIGTERM 时终止全部子进程后退出。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

PID_DIR = os.environ.get("WP_PID_DIR", "/tmp/weight-patrol")
WEIGHT = os.environ.get("WP_WEIGHT_PATH", "/data/weights/model.bin")
SIZE_MB = os.environ.get("WP_WEIGHT_MB", "64")
REWRITE_MB = os.environ.get("WP_REWRITE_MB", "16")
ROLES = ("reader", "rewriter", "restarted")

children: dict[str, subprocess.Popen] = {}
stopping = False


def _spawn(role: str) -> subprocess.Popen:
    cmd = [sys.executable, "-m", "weight_patrol.worker",
           "--role", role, "--weight", WEIGHT, "--size-mb", SIZE_MB]
    if role == "rewriter":
        cmd += ["--rewrite-mb", REWRITE_MB]
    proc = subprocess.Popen(cmd)
    os.makedirs(PID_DIR, exist_ok=True)
    with open(os.path.join(PID_DIR, f"{role}.pid"), "w") as fh:
        fh.write(str(proc.pid))
    print(f"[supervisor] 启动 {role} pid={proc.pid}", flush=True)
    return proc


def _shutdown(*_args) -> None:
    global stopping
    stopping = True
    for role, proc in children.items():
        proc.terminate()
    deadline = time.time() + 5
    for role, proc in children.items():
        remaining = max(0.0, deadline - time.time())
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            proc.kill()
    sys.exit(0)


def main() -> int:
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    for role in ROLES:
        children[role] = _spawn(role)

    while not stopping:
        time.sleep(0.5)
        for role, proc in list(children.items()):
            ret = proc.poll()
            if ret is not None and not stopping:
                print(f"[supervisor] {role}(pid={proc.pid}) 退出 rc={ret}，重新拉起",
                      flush=True)
                children[role] = _spawn(role)
    return 0


if __name__ == "__main__":
    sys.exit(main())
