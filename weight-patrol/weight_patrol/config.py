"""运行期配置，全部可用环境变量覆盖。"""

from __future__ import annotations

import glob as _glob
import os
from dataclasses import dataclass, field


def _split_paths(raw: str) -> list[str]:
    """逗号/分号/空白分隔的路径列表，支持 glob，展开后去重保序。"""
    tokens = [p.strip() for p in raw.replace(";", ",").replace(":", ",").split(",")]
    out: list[str] = []
    for token in tokens:
        if not token:
            continue
        matches = sorted(_glob.glob(token)) or [token]
        for path in matches:
            if path not in out:
                out.append(path)
    return out


@dataclass
class Settings:
    """巡检 API 配置。

    weight_paths: 权重文件(支持 glob 与多条)。命中这些文件的 VMA 才参与统计。
    deadline_ms:  一致性采样最长重试时限，超时即报 ``pending``(待核)。
    proc_root:    procfs 根，测试时可指向夹具目录。
    exclude_self: 采集时排除巡检 API 自身进程。
    """

    weight_paths: list[str] = field(
        default_factory=lambda: _split_paths(os.environ.get("WP_WEIGHT_PATHS", "/data/weights/model.bin"))
    )
    deadline_ms: int = int(os.environ.get("WP_DEADLINE_MS", "1500"))
    proc_root: str = os.environ.get("WP_PROC_ROOT", "/proc")
    exclude_self: bool = os.environ.get("WP_EXCLUDE_SELF", "1") != "0"


settings = Settings()
