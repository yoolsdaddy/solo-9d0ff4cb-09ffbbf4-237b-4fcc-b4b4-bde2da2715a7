"""读取 Linux procfs 真实内存映射，统计权重映射中的匿名页字节数。

设计要点
========
1. 一个文件的私有映射(``MAP_PRIVATE``)被进程改写后，对应物理页不再是
   与其他进程共享的干净文件页，而成为该进程私有的匿名页(COW,
   copy-on-write)。``/proc/<pid>/smaps`` 中该 VMA 的 ``Anonymous`` 字段
   正是这些页的体积(单位 kB)，这就是"改写权重页多占的内存"。
2. 权重 VMA 的判定以设备号+inode 为准(权重文件可能被删除后仍被映射，
   路径会带 ``(deleted)``)，路径串仅作回退。
3. 单次读取 procfs 不是原子的。本模块在一个有界时限内做两轮快照，
   两轮的 VMA 布局与匿名字节完全一致才视为同一采样时点；超时则报告
   状态为 ``pending``(待核)，不给出可能错位的合计。
"""

from __future__ import annotations

import glob
import hashlib
import os
import time
from dataclasses import dataclass, field

from .config import Settings

PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")

# smaps 中需要采集的字段(单位均为 kB)
_KB_FIELDS = ("Size", "Rss", "Pss", "Shared_Clean", "Shared_Dirty",
              "Private_Clean", "Private_Dirty", "Anonymous", "AnonHugePages",
              "Swap", "SwapPss")


@dataclass(frozen=True)
class FileId:
    """映射文件的身份：(主/次设备号, inode)。"""

    dev: str
    inode: int


@dataclass
class Vma:
    """一段虚拟内存区域(VMA)及其 smaps 统计。"""

    start: int
    end: int
    perms: str
    offset: int
    dev: str
    inode: int
    path: str
    is_private: bool
    stats: dict[str, int] = field(default_factory=dict)

    @property
    def size_bytes(self) -> int:
        return self.end - self.start

    @property
    def anonymous_bytes(self) -> int:
        """COW 匿名页字节数(含透明巨页，AnonHugePages 是其子集)。"""
        return self.stats.get("Anonymous", 0) * 1024

    @property
    def anonymous_huge_bytes(self) -> int:
        return self.stats.get("AnonHugePages", 0) * 1024

    @property
    def rss_bytes(self) -> int:
        return self.stats.get("Rss", 0) * 1024

    @property
    def pss_bytes(self) -> int:
        return self.stats.get("Pss", 0) * 1024

    @property
    def swapped_anon_bytes(self) -> int:
        """换出的匿名页(Swap 中属于私有匿名的部分)。

        smaps 没有单独的匿名 swap 字段；对文件私有映射而言，被换出的
        COW 页计入 ``Swap``，此处原值返回，作为匿名占用的补充口径。
        """
        return self.stats.get("Swap", 0) * 1024


@dataclass
class ProcessReport:
    pid: int
    comm: str
    cmdline: str
    vma_count: int
    weight_bytes: int          # 权重映射总大小(含未改写的干净页)
    anonymous_bytes: int       # 权重映射中的匿名(COW)字节
    anon_huge_bytes: int
    rss_bytes: int
    pss_bytes: int
    swap_bytes: int
    anon_pages: int
    vmas: list[Vma] = field(default_factory=list)
    transient: str | None = None  # 采样期间该进程出现的瞬时异常说明


@dataclass
class InspectionResult:
    status: str                # "ok" 或 "pending"
    sampled_at: float          # 采样时点(epoch 秒，取第二轮一致快照时刻)
    window_ms: int             # 实际耗时
    attempts: int              # 尝试的双轮次数
    deadline_ms: int
    weight_paths: list[str]
    process_count: int
    total_weight_bytes: int
    total_anonymous_bytes: int
    total_anon_huge_bytes: int
    total_rss_bytes: int
    total_pss_bytes: int
    total_swap_bytes: int
    processes: list[ProcessReport]
    note: str | None = None
    last_mismatch: str | None = None


class ProcUnavailable(Exception):
    """进程在读取过程中消失或权限不足。"""


# --------------------------------------------------------------------------
# 低层解析
# --------------------------------------------------------------------------

def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except (FileNotFoundError, ProcessLookupError) as exc:
        raise ProcUnavailable(f"{path} 不可读: {exc}") from exc
    except PermissionError as exc:
        raise ProcUnavailable(f"{path} 权限不足: {exc}") from exc


def _parse_maps_line(line: str) -> Vma:
    # 地址            权限     偏移      设备     inode   路径(可缺省)
    head, _, rest = line.strip().partition(" ")
    start_s, _, end_s = head.partition("-")
    fields = rest.split(None, 5)
    perms = fields[0]
    offset = int(fields[1], 16)
    dev = fields[2]
    inode = int(fields[3])
    path = fields[4].strip() if len(fields) > 4 else ""
    return Vma(
        start=int(start_s, 16),
        end=int(end_s, 16),
        perms=perms,
        offset=offset,
        dev=dev,
        inode=inode,
        path=path,
        is_private=("p" in perms),
    )


def parse_maps(text: str) -> list[Vma]:
    return [_parse_maps_line(line) for line in text.splitlines() if line.strip()]


def parse_smaps(text: str) -> list[Vma]:
    """解析 smaps 全文，返回带统计字段的 VMA 列表。"""
    vmas: list[Vma] = []
    current: Vma | None = None
    for raw in text.splitlines():
        if not raw.strip():
            continue
        # VMA 头行以十六进制地址范围开头(str 没有 isxdigit，用显式集合)
        if raw[0] in "0123456789abcdefABCDEF" and "-" in raw.split()[0]:
            current = _parse_maps_line(raw)
            vmas.append(current)
            continue
        if current is None:
            continue
        key, _, value = raw.partition(":")
        key = key.strip()
        if key in _KB_FIELDS:
            try:
                current.stats[key] = int(value.strip().split()[0])
            except (ValueError, IndexError):
                current.stats[key] = 0
    return vmas


# --------------------------------------------------------------------------
# 权重身份匹配
# --------------------------------------------------------------------------

def _file_id(path: str) -> FileId | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return FileId(dev=f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}", inode=st.st_ino)


def build_weight_index(weight_paths: list[str]) -> tuple[set[FileId], set[str]]:
    """返回 (设备/inode 身份集合, 规范化路径集合)。"""
    ids: set[FileId] = set()
    names: set[str] = set()
    for path in weight_paths:
        fid = _file_id(path)
        if fid is not None:
            ids.add(fid)
        names.add(_normalize_path(path))
    return ids, names


def _normalize_path(path: str) -> str:
    return path.removesuffix(" (deleted)").strip()


def vma_matches_weight(vma: Vma, ids: set[FileId], names: set[str]) -> bool:
    if vma.inode and FileId(vma.dev, vma.inode) in ids:
        return True
    if vma.path and _normalize_path(vma.path) in names:
        return True
    return False


# --------------------------------------------------------------------------
# 进程枚举与单进程采集
# --------------------------------------------------------------------------

def list_pids(proc_root: str) -> list[int]:
    pids: list[int] = []
    for entry in glob.glob(os.path.join(proc_root, "[0-9]*")):
        try:
            pids.append(int(os.path.basename(entry)))
        except ValueError:
            continue
    return sorted(pids)


def read_comm(proc_root: str, pid: int) -> str:
    try:
        return _read_text(os.path.join(proc_root, str(pid), "comm")).strip()
    except ProcUnavailable:
        return "?"


def read_cmdline(proc_root: str, pid: int) -> str:
    try:
        raw = _read_text(os.path.join(proc_root, str(pid), "cmdline"))
        return raw.replace("\x00", " ").strip()
    except ProcUnavailable:
        return ""


def collect_process(proc_root: str, pid: int,
                    ids: set[FileId], names: set[str]) -> ProcessReport:
    """采集一个进程中所有命中权重文件的私有 VMA。"""
    smaps = _read_text(os.path.join(proc_root, str(pid), "smaps"))
    vmas = [v for v in parse_smaps(smaps)
            if vma_matches_weight(v, ids, names)]
    weight_vmas = [v for v in vmas if v.is_private]
    rep = ProcessReport(
        pid=pid,
        comm=read_comm(proc_root, pid),
        cmdline=read_cmdline(proc_root, pid),
        vma_count=len(weight_vmas),
        weight_bytes=sum(v.size_bytes for v in weight_vmas),
        anonymous_bytes=sum(v.anonymous_bytes for v in weight_vmas),
        anon_huge_bytes=sum(v.anonymous_huge_bytes for v in weight_vmas),
        rss_bytes=sum(v.rss_bytes for v in weight_vmas),
        pss_bytes=sum(v.pss_bytes for v in weight_vmas),
        swap_bytes=sum(v.swapped_anon_bytes for v in weight_vmas),
        anon_pages=sum(v.anonymous_bytes for v in weight_vmas) // PAGE_SIZE,
        vmas=weight_vmas,
    )
    return rep


def _layout_digest(reports: list[ProcessReport]) -> str:
    """对快照做指纹：VMA 布局 + 各项字节数，任一变化都会改变指纹。"""
    h = hashlib.sha256()
    for rep in sorted(reports, key=lambda r: r.pid):
        h.update(str(rep.pid).encode())
        for v in rep.vmas:
            h.update(f"|{v.start:x}-{v.end:x}:{v.perms}:{v.inode}:"
                     f"{v.anonymous_bytes}:{v.rss_bytes}:{v.pss_bytes}:"
                     f"{v.swapped_anon_bytes}".encode())
    return h.hexdigest()


# --------------------------------------------------------------------------
# 有界一致性采样
# --------------------------------------------------------------------------

def _snapshot(proc_root: str, ids: set[FileId], names: set[str],
              exclude_pid: int | None) -> tuple[list[ProcessReport], str | None]:
    """一轮全量快照；某进程读取失败时记录瞬时原因并继续。"""
    reports: list[ProcessReport] = []
    transient: str | None = None
    for pid in list_pids(proc_root):
        if exclude_pid is not None and pid == exclude_pid:
            continue
        try:
            rep = collect_process(proc_root, pid, ids, names)
        except ProcUnavailable as exc:
            transient = f"pid={pid}: {exc}"
            continue
        if rep.vma_count:
            reports.append(rep)
    return reports, transient


def inspect(settings: Settings) -> InspectionResult:
    """在 ``deadline_ms`` 内取两轮一致的快照，否则报待核。"""
    started = time.monotonic()
    deadline = started + settings.deadline_ms / 1000.0
    ids, names = build_weight_index(settings.weight_paths)
    exclude = os.getpid() if settings.exclude_self else None
    attempts = 0
    last_mismatch: str | None = None

    while True:
        attempts += 1
        first, t1 = _snapshot(settings.proc_root, ids, names, exclude)
        # 紧凑的第二轮，尽量落在同一稳定窗口
        second, t2 = _snapshot(settings.proc_root, ids, names, exclude)
        d1, d2 = _layout_digest(first), _layout_digest(second)
        if d1 == d2 and not t1 and not t2:
            reports = second
            window_ms = int((time.monotonic() - started) * 1000)
            return InspectionResult(
                status="ok",
                sampled_at=time.time(),
                window_ms=window_ms,
                attempts=attempts,
                deadline_ms=settings.deadline_ms,
                weight_paths=settings.weight_paths,
                process_count=len(reports),
                total_weight_bytes=sum(r.weight_bytes for r in reports),
                total_anonymous_bytes=sum(r.anonymous_bytes for r in reports),
                total_anon_huge_bytes=sum(r.anon_huge_bytes for r in reports),
                total_rss_bytes=sum(r.rss_bytes for r in reports),
                total_pss_bytes=sum(r.pss_bytes for r in reports),
                total_swap_bytes=sum(r.swap_bytes for r in reports),
                processes=reports,
            )
        last_mismatch = t1 or t2 or (
            f"快照指纹不一致 {d1[:10]} != {d2[:10]}，映射在采样窗口内发生变化"
        )
        if time.monotonic() >= deadline:
            window_ms = int((time.monotonic() - started) * 1000)
            # 待核：返回最后一轮数据供参考，但明确标记不可作为核对结论
            fallback = second
            return InspectionResult(
                status="pending",
                sampled_at=time.time(),
                window_ms=window_ms,
                attempts=attempts,
                deadline_ms=settings.deadline_ms,
                weight_paths=settings.weight_paths,
                process_count=len(fallback),
                total_weight_bytes=sum(r.weight_bytes for r in fallback),
                total_anonymous_bytes=sum(r.anonymous_bytes for r in fallback),
                total_anon_huge_bytes=sum(r.anon_huge_bytes for r in fallback),
                total_rss_bytes=sum(r.rss_bytes for r in fallback),
                total_pss_bytes=sum(r.pss_bytes for r in fallback),
                total_swap_bytes=sum(r.swap_bytes for r in fallback),
                processes=fallback,
                note=("在时限内未取得同一时点的一致快照(进程正在改写或重启)，"
                      "下列数字为最后一轮瞬时值，仅供参考、不得作为核对结论"),
                last_mismatch=last_mismatch,
            )
        time.sleep(0.02)
