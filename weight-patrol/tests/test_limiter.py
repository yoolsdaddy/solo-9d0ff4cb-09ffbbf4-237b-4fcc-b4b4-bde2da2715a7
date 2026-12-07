"""装载限频器与权重换入辅助的单元测试(假时钟，无实际等待)。"""

from __future__ import annotations

import os

import pytest

from weight_patrol.limiter import LoadLimiter
from weight_patrol.procfs import FileId
from weight_patrol.weights import file_id, write_atomic


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


FID_A = FileId("8:1", 100)
FID_B = FileId("8:1", 200)


def test_three_loads_allowed_then_cooling():
    clock = FakeClock()
    lim = LoadLimiter(3, 30.0, clock=clock)
    assert [lim.allow("restarted", FID_A) for _ in range(3)] == [True, True, True]
    lim.record("restarted", FID_A)
    lim.record("restarted", FID_A)
    lim.record("restarted", FID_A)
    assert lim.allow("restarted", FID_A) is False
    # 第三次装载发生在 t=1000，需等到 t=1030 才腾出名额
    assert lim.retry_after("restarted", FID_A) == pytest.approx(30.0)
    clock.advance(29.9)
    assert lim.allow("restarted", FID_A) is False
    assert lim.retry_after("restarted", FID_A) == pytest.approx(0.1, abs=1e-6)
    clock.advance(0.1)
    assert lim.allow("restarted", FID_A) is True
    assert lim.retry_after("restarted", FID_A) == 0


def test_sliding_window_not_fixed_bucket():
    clock = FakeClock()
    lim = LoadLimiter(3, 30.0, clock=clock)
    for _ in range(3):
        lim.record("reader", FID_A)   # t=1000
        clock.advance(1)
    # t=1003：最早一次在 t=1000，尚未滑出
    assert lim.allow("reader", FID_A) is False
    clock.advance(27)               # t=1030，t=1000 的记录滑出
    assert lim.attempts("reader", FID_A) == [1001.0, 1002.0]
    assert lim.allow("reader", FID_A) is True
    assert lim.retry_after("reader", FID_A) == 0


def test_roles_and_file_identities_are_independent():
    clock = FakeClock()
    lim = LoadLimiter(3, 30.0, clock=clock)
    for _ in range(3):
        lim.record("restarted", FID_A)
    assert lim.allow("restarted", FID_A) is False
    assert lim.allow("reader", FID_A) is True       # 其他角色不受影响
    assert lim.allow("restarted", FID_B) is True    # 换入的新文件有新额度
    lim.record("restarted", FID_B)
    assert len(lim.attempts("restarted", FID_B)) == 1
    assert len(lim.attempts("restarted", FID_A)) == 3


def test_bad_parameters():
    with pytest.raises(ValueError):
        LoadLimiter(0, 30.0)
    with pytest.raises(ValueError):
        LoadLimiter(3, 0)


def test_write_atomic_replaces_inode(tmp_path):
    weight = tmp_path / "model.bin"
    weight.write_bytes(b"old")
    before = file_id(str(weight))
    assert before.inode == os.stat(weight).st_ino
    after = write_atomic(str(weight), 4096)
    assert after != before
    assert after.inode == os.stat(weight).st_ino
    assert os.path.getsize(weight) == 4096
    assert file_id(str(weight)) == after


def test_write_atomic_empty_file(tmp_path):
    weight = tmp_path / "model.bin"
    weight.write_bytes(b"x" * 1024)
    before = file_id(str(weight))
    after = write_atomic(str(weight), 0)
    assert after != before
    assert os.path.getsize(weight) == 0
    assert list(tmp_path.iterdir()) == [weight]  # 不残留临时文件
