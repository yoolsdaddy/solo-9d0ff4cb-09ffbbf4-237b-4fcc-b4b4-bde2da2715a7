"""权重文件身份与原子换入辅助。

* 文件身份以 ``(设备号, inode)`` 表示，与巡检口径一致；
* 原子换入：先把完整的新文件写到临时文件并 ``fsync``，再 ``os.replace``
  覆盖目标路径。旧 inode 上仍映射的进程继续指向旧文件，新启动的进程
  打开路径时拿到新 inode —— 限频按实际交给子进程的文件身份记账。
"""

from __future__ import annotations

import os

from .procfs import FileId

CHUNK = 1024 * 1024


def file_id(path: str) -> FileId:
    """返回路径当前指向文件的 (设备号, inode)；文件不存在时抛 FileNotFoundError。"""
    st = os.stat(path)
    return FileId(dev=f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}", inode=st.st_ino)


def write_atomic(path: str, size_bytes: int, fill: bytes = b"\0") -> FileId:
    """原子地把 ``path`` 换成一个 ``size_bytes`` 的新文件，返回新文件身份。

    先写临时文件再 ``os.replace``；同目录保证 rename 原子性。
    """
    directory = os.path.dirname(path) or "."
    tmp = os.path.join(directory, f".{os.path.basename(path)}.tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        remaining = size_bytes
        block = fill * CHUNK  # fill 为单字节时即 1MiB 的零块
        while remaining > 0:
            n = min(len(block), remaining)
            os.write(fd, block[:n])
            remaining -= n
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    return file_id(path)
