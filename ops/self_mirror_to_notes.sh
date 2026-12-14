#!/bin/bash
# 把夜间生成的 recurring.md / metrics.md 同步一份到 notes/ 下、按日期命名。
#
# 为什么这样做：fm_self_notes 工具读的是 /data/memory/self/notes 下所有 .md，
# 按文件名倒序取前 N 个。非日期名（metrics.md）会排在日期名之后，days 小的时候根本取不到。
# 所以同步成 _YYYY-MM-DD 形式，既保持日期排序、又用下划线前缀做标记。
#
# 为什么用复制而不是改生成脚本：生成脚本由另一个会话维护，改它风险大；
# 复制是幂等的，失败也不影响原件。
set -uo pipefail
SELF=/opt/fmbot/legacy-runtime/memory/self
D=$(date -d 'yesterday' +%Y-%m-%d 2>/dev/null || date -v-1d +%Y-%m-%d)
LOG=/var/log/fm-self-mirror-to-notes.log

log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

[ -f "$SELF/recurring.md" ] && cp "$SELF/recurring.md" "$SELF/notes/_${D}_recurring.md" && log "recurring -> notes/_${D}_recurring.md"
[ -f "$SELF/metrics.md" ] && cp "$SELF/metrics.md" "$SELF/notes/_${D}_metrics.md" && log "metrics -> notes/_${D}_metrics.md"
[ -f "$SELF/reminders.md" ] && cp "$SELF/reminders.md" "$SELF/notes/_reminders.md" && log "reminders -> notes/_reminders.md"

# 留痕（记忆仓库是 git 管理的，复制进来的也要可追溯）
cd /opt/fmbot/legacy-runtime/memory 2>/dev/null && git add self/notes 2>/dev/null && \
  printf '%s\n' "self: mirror recurring/metrics into notes ($D)" | \
  git -c user.name=fixmood -c user.email=fixmood@local commit -q -F - 2>/dev/null
log "完成"
