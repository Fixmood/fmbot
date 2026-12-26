# 群日报插件（group-daily）

每天 23:59（配置时区，默认 UTC+8）自动为当日 Top 3 活跃群提炼 AI 话题
摘要并存档，打开后台日报页直接看；00:00–00:30 补跑前一天（自动账本
防重复，生成过不再跑）。后台手动按钮走同一条生成路径：已有摘要时
「重新提炼」带 `force` 覆盖，没有时提炼本群 / Top3。

生成逻辑全在插件里：选群（单群或当日 Top N）、已有摘要不覆盖
（除非 force）、精选片段（过滤长赛文、单条截 130 字、超过 100 条
抽样保留尾部 50 条、少于 5 条跳过）、拼 prompt、解析模型 JSON
（summary/topics/pending 截断规则）、主模型无摘要时切备用模型、
存档。插件不带任何群号、账号或密钥，不发群消息。

## 宿主注入（核心能力，插件只拿能力）

`ctx.services["digest_gateway"](action, params, timeout_s) -> dict`：

| action | params | 返回 |
|---|---|---|
| `day_groups` | `{date, group_id}` | `{ok, date, groups:[{group_id, group_name, existing, rows:[{occurred_at, sender_id, sender_name, text}]}]}` 归档读取（已滤机器人、群名已解析、existing 为已有摘要或 null） |
| `model` | `{prompt, stage}` | `{ok, content, model}`；stage=`primary` 主模型链，失败抛异常由插件切 `fallback` 备用链；密钥留在宿主 |
| `save` | `{date, group_id, group_name, summary, topics, pending, msg_count, char_count, model}` | `{ok, digest}` 存档（同群同日覆盖） |
| `auto_state` | `{}` | `{date, at}` 自动生成账本（宿主可指回既有账本文件无损迁移） |
| `auto_mark` | `{date, at}` | `{ok}` 写账本 |

没注入 `digest_gateway` 时插件只加载不干活（on_schedule 直接返回，
generate 抛 RuntimeError）。

## 调度与对外操作

核心每分钟调 `on_schedule`：23:59 起生成当日，00:00–00:30 补跑
昨日，账本里已是目标日期就跳过；生成失败不写账本，窗口内下个
周期重试。宿主 HTTP/工具层可调：

- `plugin.generate({date, group_id, force}) -> {ok, date, count, digests}`
- `plugin.handle("generate"|"status", params) -> dict`
- `plugin.status() -> {ok, plugin, auto_state, config}`

配置（plugin.yaml `config`）：`chat_label`（prompt 里的群称呼）、
`timezone_offset_hours`、`auto_hour`/`auto_minute`、
`catchup_end_minute`、`top_groups`、`min_lines`。
