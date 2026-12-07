"""测试夹具：在临时目录里构造假的 /proc 树。"""

from __future__ import annotations

import os
import sys

import pytest


@pytest.fixture()
def fake_proc(tmp_path):
    """返回 (proc_root, weight_path)；weight 的 inode 与 VMA 里的一致。"""
    proc = tmp_path / "proc"
    proc.mkdir()
    weight = tmp_path / "model.bin"
    weight.write_bytes(b"\0" * 4096)

    def make_pid(pid: int, comm: str, smaps: str, cmdline: str | None = None):
        pdir = proc / str(pid)
        pdir.mkdir()
        (pdir / "smaps").write_text(smaps)
        (pdir / "comm").write_text(comm + "\n")
        (pdir / "cmdline").write_text((cmdline or comm) + "\0")

    return str(proc), str(weight), make_pid


def weight_smaps(anon_kb: int, size_kb: int = 4096, rss_kb: int | None = None,
                 swap_kb: int = 0, perms: str = "r--p",
                 path_suffix: str = "") -> str:
    """生成一段只含单个权重 VMA 的 smaps 文本。"""
    inode = os.stat(os.path.abspath(__file__)).st_ino  # 占位，调用方可替换
    rss_kb = rss_kb if rss_kb is not None else size_kb
    end_off = f"{size_kb * 1024:x}"  # KiB -> 字节 -> 十六进制地址增量
    return (
        f"7f0000000000-7f0000{end_off:>06s} {perms} 00000000 08:01 "
        f"__INODE__  /data/weights/model.bin{path_suffix}\n"
        f"Size:              {size_kb} kB\n"
        f"Rss:               {rss_kb} kB\n"
        f"Pss:               {rss_kb // 2} kB\n"
        f"Shared_Clean:          0 kB\n"
        f"Shared_Dirty:          0 kB\n"
        f"Private_Clean:         0 kB\n"
        f"Private_Dirty:      {anon_kb} kB\n"
        f"Anonymous:         {anon_kb} kB\n"
        f"AnonHugePages:         0 kB\n"
        f"Swap:              {swap_kb} kB\n"
        f"SwapPss:           {swap_kb // 2} kB\n"
    )


def patch_inode(smaps_text: str, weight_path: str) -> str:
    """把占位 __INODE__ 换成权重文件真实 inode，dev 保持 08:01。

    测试环境权重文件所在设备未必是 08:01，因此同时把 dev 也替换成真实值。
    """
    st = os.stat(weight_path)
    dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
    return (smaps_text.replace("__INODE__", str(st.st_ino))
                      .replace("08:01", dev))


@pytest.fixture()
def settings_factory():
    from weight_patrol.config import Settings

    def _make(proc_root: str, weight_path: str, deadline_ms: int = 500):
        return Settings(weight_paths=[weight_path],
                        deadline_ms=deadline_ms,
                        proc_root=proc_root,
                        exclude_self=False)
    return _make


@pytest.fixture(autouse=True)
def _isolate_sys_path():
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    yield
