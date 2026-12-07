#!/usr/bin/env bash
# Docker Compose 环境下的 API 演示脚本（需 curl 与 jq，无 jq 时自动降级）。
set -euo pipefail

BASE="${WP_BASE_URL:-http://127.0.0.1:8080}"
if command -v jq >/dev/null 2>&1; then
  jqf() { jq -r "$1"; }
else
  jqf() { cat; }
fi

say() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }

say "1. 健康检查"
curl -fsS "$BASE/health" | jqf .

say "2. 稳定态巡检：各进程权重映射匿名页字节数与合计（同一采样时点）"
curl -fsS "$BASE/inspect?include_vmas=true" | jqf .

say "3. 单步改写一页后再巡检（匿名页应增加一个页大小）"
curl -fsS -X POST "$BASE/control/rewrite-step" | jqf .
curl -fsS "$BASE/inspect" | jqf '.totals, [.processes[] | {pid, comm, anonymous_bytes, anon_pages}]'

say "4. 打开持续改写抖动，短时限内拿不到一致结果 -> 待核(pending)"
curl -fsS -X POST "$BASE/control/churn/on" | jqf .
sleep 1
curl -fsS "$BASE/inspect?deadline_ms=200" | jqf '{status, note, last_mismatch, attempts, window_ms, totals}'

say "5. 关闭抖动，恢复一致采样 -> ok"
curl -fsS -X POST "$BASE/control/churn/off" | jqf .
sleep 1
curl -fsS "$BASE/inspect" | jqf '{status, sampled_at_iso, attempts, totals, processes: [.processes[] | {pid, comm, anonymous_bytes}]}'

say "6. 单独重启 restarted 进程后巡检（PID 变化、全量 COW 恢复）"
curl -fsS -X POST "$BASE/control/restart" | jqf .
sleep 2
curl -fsS "$BASE/inspect" | jqf '{status, processes: [.processes[] | {pid, comm, anonymous_bytes}], totals}'

say "7. 装载限频：原子换入空权重后重启 restarted"
curl -fsS -X POST "$BASE/control/swap-weight?empty=true" | jqf .
sleep 0.5
curl -fsS -X POST "$BASE/control/restart" | jqf .
# 首次启动已计 1 次；装载失败再计 2 次即满额，进入冷却（30s 窗口）
sleep 2
curl -fsS "$BASE/control/load-status" \
  | jqf '{cooled_roles, roles: (.roles | map_values({state, cooled, cooldown_remaining_ms, attempts_in_window, load_failures, last_exit_code}))}'

say "8. 冷却中：剩余等待时间递减，巡检接口照常可用"
for _ in 1 2; do
  curl -fsS "$BASE/control/load-status" \
    | jqf '{cooled_roles, restarted: (.roles.restarted | {state, cooled, cooldown_remaining_ms, attempts_in_window, load_failures})}'
  curl -fsS "$BASE/inspect?deadline_ms=800" \
    | jqf '{status, processes: [.processes[] | {pid, comm, anonymous_bytes}]}'
  sleep 2
done

say "9. 原子换入有效权重，冷却角色用新文件额度恢复，其余角色照常"
curl -fsS -X POST "$BASE/control/swap-weight?size_mb=64" | jqf .
sleep 2
curl -fsS "$BASE/control/load-status" \
  | jqf '{cooled_roles, roles: (.roles | map_values({state, cooled, pid, attempts_in_window, weight_inode}))}'
curl -fsS "$BASE/inspect" | jqf '{status, processes: [.processes[] | {pid, comm, anonymous_bytes}], totals}'

say "演示完成"
