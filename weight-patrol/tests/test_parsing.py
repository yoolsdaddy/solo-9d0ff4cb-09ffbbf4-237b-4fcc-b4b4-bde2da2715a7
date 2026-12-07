"""smaps/maps 解析与权重匹配的单元测试。"""

from __future__ import annotations

import os

import pytest

from weight_patrol import procfs
from weight_patrol.procfs import FileId

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def test_parse_maps_basic():
    vmas = procfs.parse_maps(open(os.path.join(FIX, "sample.maps")).read())
    assert len(vmas) == 3
    assert vmas[0].perms == "r--p"
    assert vmas[0].is_private is True
    assert vmas[0].inode == 12345
    assert vmas[0].path == "/data/weights/model.bin"
    assert vmas[0].size_bytes == 0x400000
    assert vmas[2].perms == "r--s"
    assert vmas[2].is_private is False  # 共享映射不参与 COW 统计


def test_parse_smaps_fields():
    vmas = procfs.parse_smaps(open(os.path.join(FIX, "sample.smaps")).read())
    assert len(vmas) == 3
    weight_vma = vmas[0]
    assert weight_vma.stats["Anonymous"] == 512
    assert weight_vma.anonymous_bytes == 512 * 1024
    assert weight_vma.swapped_anon_bytes == 64 * 1024
    assert weight_vma.rss_bytes == 4096 * 1024
    # 纯匿名 VMA 与共享 VMA 的匿名字段也能正确解析
    assert vmas[1].anonymous_bytes == 1024 * 1024
    assert vmas[2].anonymous_bytes == 0


def test_weight_index_and_match_by_inode(tmp_path):
    weight = tmp_path / "model.bin"
    weight.write_bytes(b"x")
    ids, names = procfs.build_weight_index([str(weight)])
    st = weight.stat()
    fid = FileId(f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}", st.st_ino)
    assert fid in ids

    vma = procfs.Vma(0, 4096, "r--p", 0, fid.dev, fid.inode,
                     "/some/other/path (deleted)", True)
    assert procfs.vma_matches_weight(vma, ids, names) is True

    foreign = procfs.Vma(0, 4096, "r--p", 0, "0:0", 999, "/lib/libc.so", True)
    assert procfs.vma_matches_weight(foreign, ids, names) is False


def test_match_falls_back_to_path(tmp_path):
    weight = tmp_path / "model.bin"
    weight.write_bytes(b"x")
    # 身份集合为空(模拟文件已被删除、无法 stat)，路径串仍可匹配
    vma = procfs.Vma(0, 4096, "r--p", 0, "0:0", 0,
                     f"{weight} (deleted)", True)
    assert procfs.vma_matches_weight(vma, set(), {str(weight)}) is True


def test_collect_process_filters_and_sums(fake_proc, settings_factory):
    proc_root, weight, make_pid = fake_proc
    smaps = (
        "7f0000000000-7f0000100000 r--p 00000000 __DEV__ __INO__ "
        f"{weight}\n"
        "Size:               1024 kB\nRss:               1024 kB\n"
        "Pss:                512 kB\nAnonymous:          256 kB\n"
        "AnonHugePages:         0 kB\nSwap:                 0 kB\n"
        "7f0000100000-7f0000200000 rw-p 00000000 00:00 0\n"
        "Size:               1024 kB\nRss:               1024 kB\n"
        "Pss:               1024 kB\nAnonymous:         1024 kB\n"
        "AnonHugePages:         0 kB\nSwap:                 0 kB\n"
    )
    st = os.stat(weight)
    dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
    smaps = smaps.replace("__DEV__", dev).replace("__INO__", str(st.st_ino))
    make_pid(4242, "infer-worker", smaps, "python worker --role reader")

    ids, names = procfs.build_weight_index([weight])
    rep = procfs.collect_process(proc_root, 4242, ids, names)
    assert rep.vma_count == 1            # 纯匿名 VMA 不算权重映射
    assert rep.anonymous_bytes == 256 * 1024
    assert rep.anon_pages == 256 * 1024 // procfs.PAGE_SIZE
    assert rep.weight_bytes == 1024 * 1024
    assert rep.comm == "infer-worker"
    assert "reader" in rep.cmdline


def test_collect_missing_process_raises(fake_proc):
    proc_root, _, _ = fake_proc
    with pytest.raises(procfs.ProcUnavailable):
        procfs.collect_process(proc_root, 999999, set(), set())
