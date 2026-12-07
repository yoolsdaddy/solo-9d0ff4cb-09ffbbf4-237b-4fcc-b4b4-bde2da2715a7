# weight-patrol — 共享权重匿名(COW)页巡检 API

多个推理进程以 `MAP_PRIVATE` 映射同一份模型权重文件时，干净页由内核按文件页
共享、几乎不额外占内存；一旦某进程改写权重页，该页触发 **copy-on-write**
变成该进程私有的**匿名页**，这就是"改写权重多占的内存"。本服务直接读取
Linux `/proc/<pid>/smaps` 的真实内存映射，按进程列出权重映射中的匿名页字节数
并给出合计；为保证报告里所有数字对应**同一采样时点**，采用有界双轮一致性
采样，改写/重启期间在时限内拿不到一致结果时报告 **待核(pending)**。

## 口径

| 指标 | procfs 来源 | 含义 |
| --- | --- | --- |
| `anonymous_bytes` | 权重 VMA 的 `Anonymous` kB | 私有改写产生的 COW 匿名页字节（主口径） |
| `anon_huge_bytes` | `AnonHugePages` kB | 其中透明巨页部分（Anonymous 的子集） |
| `rss_bytes` / `pss_bytes` | `Rss` / `Pss` kB | 权重映射常驻 / 按比例分摊占用 |
| `swap_bytes` | `Swap` kB | 被换出的私有页（补充口径） |
| `weight_mapped_bytes` | VMA 地址范围 | 权重映射总大小（含未改写的共享干净页） |

- 权重命中以 **(设备号, inode)** 为准，文件被删除后仍被映射（路径带
  `(deleted)`）也能识别；无法 stat 时回退到路径名匹配。
- 只统计**私有映射**（权限位含 `p`）的 VMA；`MAP_SHARED`（`s`）不产生
  进程私有 COW，不纳入。
- 纯匿名 VMA（堆、栈等，inode=0 且无路径）不计入权重占用。

## 一致性采样

单次遍历 `/proc` 不具备原子性。`inspect()` 在 `WP_DEADLINE_MS`（默认 1500ms）
时限内反复执行两轮紧凑快照，对每个命中 VMA 的地址/权限/inode 及
`Anonymous/Rss/Pss/Swap` 做 SHA-256 指纹：

- 两轮指纹一致且无进程读取异常 → `status="ok"`，报告数字均来自同一时点；
- 进程在读取中消失（重启）→ 记瞬时原因并重试；
- 到达时限仍不一致 → `status="pending"`，附 `note` 与 `last_mismatch`，
  返回最后一轮瞬时值仅供参考，**不得作为核对结论**。

## 目录

```
weight_patrol/
  config.py      环境变量配置
  procfs.py      smaps 解析、权重匹配、有界一致性采样（核心）
  worker.py      三类样例推理进程：reader / rewriter / restarted
  supervisor.py  容器内进程主管，自动重新拉起被重启的样例进程
  api.py         FastAPI 路由
tests/           单元测试(假 /proc 夹具) + 真实 procfs 集成测试 + API 测试
scripts/         本地启停、演示、自测脚本
Dockerfile, docker-compose.yml
```

## 用 Docker Compose 启动（推荐）

```bash
docker compose up --build -d
docker compose ps
bash scripts/demo.sh            # 完整 API 演示
docker compose logs -f workers  # 观察样例进程与重启
```

compose 中 `api` 通过 `pid: "container:wp-workers"` 与样例进程共享 PID 命名空间，
权重文件放在共享卷 `wp-data`，三个进程映射同一 inode。

## 无 Docker 时本地运行

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
scripts/run_local.sh start      # 拉起 supervisor(3 个样例进程) + uvicorn
scripts/run_local.sh demo       # 端到端演示
scripts/run_local.sh stop
```

## API

| 方法/路径 | 说明 |
| --- | --- |
| `GET /health` | 存活检查 |
| `GET /inspect` | 主接口：同一点的逐进程匿名页字节与合计 |
| `GET /inspect?deadline_ms=200&include_vmas=true` | 临时时限 / 逐 VMA 明细 |
| `GET /processes/{pid}/vmas` | 单进程权重 VMA 明细 |
| `POST /control/churn/on` `/off` | 打开/关闭持续改写（制造不一致窗口） |
| `POST /control/rewrite-step` | 推进单页 COW |
| `POST /control/restart` | 终止并由 supervisor 重新拉起 restarted 进程 |

响应关键字段：`status`(ok/pending)、`sampled_at_iso`、`attempts`、
`window_ms`、`totals.anonymous_bytes`、`processes[].anonymous_bytes`。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `WP_WEIGHT_PATHS` | `/data/weights/model.bin` | 权重路径，逗号分隔，支持 glob |
| `WP_DEADLINE_MS` | `1500` | 一致性采样最长时限 |
| `WP_PROC_ROOT` | `/proc` | procfs 根（测试指向夹具） |
| `WP_EXCLUDE_SELF` | `1` | 排除巡检 API 自身进程 |
| `WP_PID_DIR` | `/tmp/weight-patrol` | 样例进程 pidfile/状态目录 |

## 自测

```bash
scripts/selftest.sh             # 23 个用例：解析/匹配/一致性/API/真实 COW
```

真实 procfs 集成测试会实际 `mmap` 权重并改写，断言内核 `Anonymous` 记账：
reader=0、rewriter=改写量、restarted=全量、合计为三者之和，并验证抖动期
pending、停止后恢复 ok。
