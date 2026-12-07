"""单次 supervisor 运行期内的"拉起/装载"限频器。

规则
====
* 键为 ``(角色, 权重文件身份)``，文件身份按 ``(设备号, inode)`` 区分；
* 任意 ``window_s`` 秒滑动窗口内，同一角色对同一文件最多发起 ``max_loads``
  次装载(首次启动、正常重启、装载失败都计一次)；
* 额度用尽后必须等到窗口内足以腾出一个名额的最早一次装载过期，才可重试。

本模块只做纯计数，不产生等待/睡眠；supervisor 根据 :meth:`retry_after`
的返回值决定何时自动重试。
"""

from __future__ import annotations

import time
from typing import Callable

from .procfs import FileId

AttemptKey = tuple[str, FileId]


class LoadLimiter:
    """按 (角色, 文件身份) 的滑动窗口装载限频器。"""

    def __init__(self, max_loads: int, window_s: float,
                 clock: Callable[[], float] = time.time) -> None:
        if max_loads < 1:
            raise ValueError("max_loads 必须 >= 1")
        if window_s <= 0:
            raise ValueError("window_s 必须 > 0")
        self.max_loads = max_loads
        self.window_s = window_s
        self.clock = clock
        self._log: dict[AttemptKey, list[float]] = {}

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    @staticmethod
    def _key(role: str, fid: FileId) -> AttemptKey:
        return role, fid

    def _prune(self, key: AttemptKey, now: float) -> list[float]:
        times = [t for t in self._log.get(key, []) if now - t < self.window_s]
        if times:
            self._log[key] = times
        else:
            self._log.pop(key, None)
        return times

    def _now(self, now: float | None) -> float:
        return self.clock() if now is None else now

    # ------------------------------------------------------------------
    # 查询与记录
    # ------------------------------------------------------------------

    def allow(self, role: str, fid: FileId, now: float | None = None) -> bool:
        """此刻是否还能再发起一次装载(不记录)。"""
        times = self._prune(self._key(role, fid), self._now(now))
        return len(times) < self.max_loads

    def record(self, role: str, fid: FileId, now: float | None = None) -> None:
        """记录一次已发起的装载。"""
        at = self._now(now)
        key = self._key(role, fid)
        self._prune(key, at)
        self._log.setdefault(key, []).append(at)

    def attempts(self, role: str, fid: FileId,
                 now: float | None = None) -> list[float]:
        """返回窗口内该角色对该文件的装载时间戳(epoch 秒)。"""
        return list(self._prune(self._key(role, fid), self._now(now)))

    def retry_after(self, role: str, fid: FileId,
                    now: float | None = None) -> float:
        """额度用尽时距下一次可发起装载的秒数；尚有名额时返回 0。"""
        at = self._now(now)
        times = self._prune(self._key(role, fid), at)
        if len(times) < self.max_loads:
            return 0.0
        # 需要让 len - max_loads + 1 个最早的记录滑出窗口。
        # 正常情况下 len == max_loads，即等最早的一条过期。
        drop = len(times) - self.max_loads + 1
        return max(0.0, times[drop - 1] + self.window_s - at)

# 环境默认值：30 秒内最多 3 次
DEFAULT_MAX_LOADS = 3
DEFAULT_WINDOW_S = 30.0
