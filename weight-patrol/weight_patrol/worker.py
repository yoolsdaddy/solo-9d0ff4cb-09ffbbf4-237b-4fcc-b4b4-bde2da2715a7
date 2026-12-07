"""样例推理进程。

三种角色(role)共用同一个权重文件，演示共享权重时的内存差异：

* ``reader``    —— 只读访问权重(``PROT_READ`` 私有映射)，不产生 COW 匿名页；
* ``rewriter``  —— 私有改写权重(``PROT_WRITE`` + ``MAP_PRIVATE``)，改写部分
  页形成匿名页；支持信号控制持续抖动，模拟"正在改写"窗口；
* ``restarted`` —— 独立重启后的进程：自行重新私有映射并把全部权重页
  COW 一遍(可理解为重启后加载/改写了整份权重)，匿名页约等于整份权重。

信号约定
========
* ``SIGUSR1``  rewriter: 打开/关闭持续改写抖动；restarted: 再做一遍全量 COW；
* ``SIGUSR2``  rewriter: 单轮改写推进；
* ``SIGTERM``  退出。

装载失败(例如权重文件是 0 字节)时打印原因并以退出码 ``2`` 结束，
supervisor 据此把这次尝试计为一次失败的装载。
"""

from __future__ import annotations

import argparse
import mmap
import os
import signal
import sys
import time

PAGE = mmap.PAGESIZE
stop = False
churn = False
wake = False
PID_DIR = os.environ.get("WP_PID_DIR", "/tmp/weight-patrol")


def _write_churn_state() -> None:
    try:
        os.makedirs(PID_DIR, exist_ok=True)
        tmp = os.path.join(PID_DIR, "rewriter.state.tmp")
        with open(tmp, "w") as fh:
            fh.write("on" if churn else "off")
        os.replace(tmp, os.path.join(PID_DIR, "rewriter.state"))
    except OSError:
        pass


class WeightLoadError(Exception):
    """权重文件不可装载(空文件、映射失败等)。"""


def _open_weight(path: str, size_mb: int, fd: int | None = None) -> tuple[int, int]:
    """确保权重文件存在并返回 (fd, 字节数)。

    ``fd`` 由 supervisor 预先打开并继承时直接使用该 fd：文件身份在
    supervisor 侧已固定(按设备号/inode 记账)，子进程装载的必然是同一个
    文件，不存在"检查后、装载前被原子换入"的错配窗口。
    """
    if fd is not None:
        size = os.fstat(fd).st_size
        if size <= 0:
            raise WeightLoadError(f"权重文件 {path} 为空(0 字节)，无法装载")
        return fd, size

    size = size_mb * 1024 * 1024
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        os.ftruncate(fd, size)
        os.close(fd)
        fd = os.open(path, os.O_RDONLY)
    else:
        fd = os.open(path, os.O_RDONLY)
    size = os.fstat(fd).st_size
    if size <= 0:
        os.close(fd)
        raise WeightLoadError(f"权重文件 {path} 为空(0 字节)，无法装载")
    return fd, size


def _cow_page(mapping: mmap.mmap, page_index: int) -> None:
    """写一个字节触发该页 COW；翻转两次，净内容保持不变。"""
    off = page_index * PAGE
    mapping[off] ^= 0x01
    mapping[off] ^= 0x01


def run_reader(weight: str, size_mb: int, inherited_fd: int | None = None) -> None:
    fd, size = _open_weight(weight, size_mb, inherited_fd)
    mapping = mmap.mmap(fd, size, flags=mmap.MAP_PRIVATE, prot=mmap.PROT_READ)
    os.close(fd)
    # 触碰一遍：只读访问，页面保持与文件/其他进程共享，不产生匿名页
    tmp = 0
    for off in range(0, size, PAGE):
        tmp ^= mapping[off]
    print(f"[reader] pid={os.getpid()} 只读映射 {size} 字节, 校验={tmp}", flush=True)
    while not stop:
        time.sleep(0.2)


def run_rewriter(weight: str, size_mb: int, rewrite_mb: int,
                 inherited_fd: int | None = None) -> None:
    fd, size = _open_weight(weight, size_mb, inherited_fd)
    mapping = mmap.mmap(fd, size, flags=mmap.MAP_PRIVATE,
                        prot=mmap.PROT_READ | mmap.PROT_WRITE)
    os.close(fd)
    pages = size // PAGE
    touched = min(rewrite_mb * 1024 * 1024 // PAGE, pages)
    for idx in range(touched):
        _cow_page(mapping, idx)
    _write_churn_state()
    print(f"[rewriter] pid={os.getpid()} 初始 COW {touched} 页 "
          f"({touched * PAGE} 字节)", flush=True)

    cursor = touched
    while not stop:
        global wake
        if churn:
            # 持续改写：循环 COW 与回收(MADV_DONTNEED 后页回归文件页)，
            # 使匿名占用在采样窗口内不断变化，制造一致性冲突
            idx = cursor % pages
            _cow_page(mapping, idx)
            if idx % 2 == 0:
                mapping.madvise(mmap.MADV_DONTNEED, idx * PAGE,
                                (idx + 1) * PAGE)
            cursor += 1
            time.sleep(0.002)
        else:
            if wake:
                idx = cursor % pages
                _cow_page(mapping, idx)
                cursor += 1
                wake = False
            time.sleep(0.05)


def run_restarted(weight: str, size_mb: int, inherited_fd: int | None = None) -> None:
    fd, size = _open_weight(weight, size_mb, inherited_fd)
    mapping = mmap.mmap(fd, size, flags=mmap.MAP_PRIVATE,
                        prot=mmap.PROT_READ | mmap.PROT_WRITE)
    os.close(fd)
    pages = size // PAGE

    def full_cow(*_args) -> None:
        for idx in range(pages):
            _cow_page(mapping, idx)
        print(f"[restarted] pid={os.getpid()} 全量 COW {pages} 页 "
              f"({size} 字节)，模拟独立重启后重新载入权重", flush=True)

    full_cow()
    signal.signal(signal.SIGUSR1, full_cow)
    while not stop:
        time.sleep(0.2)


def main() -> int:
    parser = argparse.ArgumentParser(description="weight-patrol 样例推理进程")
    parser.add_argument("--role", choices=("reader", "rewriter", "restarted"),
                        required=True)
    parser.add_argument("--weight", default="/data/weights/model.bin")
    parser.add_argument("--size-mb", type=int, default=64)
    parser.add_argument("--rewrite-mb", type=int, default=16)
    parser.add_argument("--weight-fd", type=int, default=None,
                        help="由 supervisor 继承的已打开权重 fd；装载失败退出码 2")
    args = parser.parse_args()

    def _term(*_args):
        global stop
        stop = True

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)

    try:
        if args.role == "reader":
            run_reader(args.weight, args.size_mb, args.weight_fd)
        elif args.role == "rewriter":
            def _toggle(*_args):
                global churn
                churn = not churn
                _write_churn_state()
                print(f"[rewriter] churn={'on' if churn else 'off'}", flush=True)

            def _step(*_args):
                global wake
                wake = True

            signal.signal(signal.SIGUSR1, _toggle)
            signal.signal(signal.SIGUSR2, _step)
            run_rewriter(args.weight, args.size_mb, args.rewrite_mb, args.weight_fd)
        else:
            run_restarted(args.weight, args.size_mb, args.weight_fd)
    except WeightLoadError as exc:
        print(f"[{args.role}] 装载失败: {exc}", file=sys.stderr, flush=True)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
