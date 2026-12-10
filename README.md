# FMBot

**脱离单体框架的独立自主 Agent 运行时（Python 异步内核 × 原生 ReAct 工具循环 × Muse 式沙箱自造工具 × 后台自主意识心跳）**

## 核心特性

1. **零双层套娃**：原生 `asyncio` + OneBot v11 WebSocket 直连，结构化 `tool_calls` 驱动多轮自主推理，告别文本正则伪协议。
2. **Muse 式自主造工具（SkillForge）**：遇上没有现成函数的新需求时，Agent 可在隔离沙箱自行编写脚本、用 Playwright / Python 验证，经检查/审批后热注册为永久自定义技能。
3. **后台自主意识心跳（Autonomy Loop）**：定期结合当前作息、长期盯梢目标、群聊上下文与外挂数据源自主决定是否采取行动、探索并汇报。
4. **凭据与权限隔离（Credential Vault）**：所有 API Key、Token、Cookie 均隔离在内核网关层，大模型与沙箱子进程无法接触明文密钥；高危操作与新工具上线支持审批闸门与全链路审计轨迹。

## 快速运行与测试

```bash
.venv/bin/pytest -v
python3 ops/check_secrets.py
.venv/bin/python -m fmbot.main
```

## 处理器热加载

在受信任的部署目录中，可用 `FMBOT_HOT_RELOAD=1 .venv/bin/python -m fmbot.main` 启用热加载。
systemd 部署可在服务 drop-in 的 `[Service]` 下设置 `Environment=FMBOT_HOT_RELOAD=1`，
执行一次 `systemctl daemon-reload` 和 `systemctl restart fmbot.service`。已经运行的旧进程需要这次重启。
只有在目录内的代码编辑权限与运行服务代码的权限等价时才应启用，因为保存 Python 源码就会在服务进程内执行它。

启用后，进程每秒检查 `fmbot/tools.py`、`fmbot/react.py` 和 `fmbot/onebot.py`。
文件稳定后，三个模块作为一组切换，日志以 `[fmbot-reload]` 标记结果。正在处理的 QQ 事件和 ReAct 调用继续使用原版本，
SQLite、WebSocket、QQ 点赞去重状态和正在运行的编程子进程会保留。工具注册表在切换前重建。
语法错误、加载错误或不兼容的入口会保留当前版本。启动代码、构造器、状态结构及 WebSocket 连接循环的改动需要重启；
其他模块也通过重启更新。跨可热加载模块调用请使用注入的组件对象。


有现成会话或发送者身份的 `/v1/ask` 请求须带 `Authorization: Bearer <service_token>`。
使用 `runtime/config.json` 的 `secrets.service_token` 配置令牌。匿名问答仍可用，每次使用独立会话。
可在运行配置中用 `agy_fast_model`、`codex_fast_model`、`deepseek_fast_model` 单独设置快速档；
留空时沿用原有模型选择。AGY 继续用原生工具调用桥接模式。

群后台状态、功能开关与防机器人互答名单由 fm-domain 定时同步。设置
`inbound_delete_patterns` 可为已启用群或 Matrix 房间启用 POSIX 扩展正则撤回规则，默认空。
`*fix <编码>` 使用 `huma_decode_script` 指定的现有虎码解码器，引用同一会话消息后发 `fix` 可生成标注图。

`schedule` 默认保留原样提醒。主人可显式设 `mode=agent`，到点在原会话执行。
发起人权限或会话准入会重新检查。执行结果会先保存，投递重试沿用该结果。

### 长任务和模型

QQ 与 Matrix 可发 `/status` 或「任务进度」。普通群友只能查自己的任务，主人可查当前会话。
运行超过 5 秒会先发一次确认，之后每 60 秒最多补报四次，显示已运行时间、当前阶段和完成的工具调用数。

`chat_model_manage` 可验证、增删改查模型档案，再分别指定 `smart`、`fast` 或 `vision` 档。
运行配置里的供应商端点和凭据仍为档案的唯一连接来源。重置档位会恢复运行配置的默认选择。
旧 Codex 桥只接受 `fm-codex` 请求别名，其全局模型可通过 `codex_bridge_status` 与
`codex_bridge_set` 管理。全局桥接设置会影响所有使用该别名的档案。
`account_balance` 支持 Codex、DeepSeek、Tavily，以及配置 `secrets.weilai_api_key` 和
`secrets.botcf_api_key` 后的 WeiLai、BotCF。
后台可用 `GET /v1/models`、`POST /v1/models` 和 `GET /v1/models/quota`。
这些入口和原 `POST /v1/models/switch` 均须使用现有的 `service_token`。

`tool_enable` 为当前线程追加 `web`、`media`、`typing`、`memory`、`code`、`qq`
或 `tasks`。标签从下一次模型调用生效，仍受既有的主人权限与审批限制；重置会话时一并清除。
AGY 会话继续使用 `X-FM-Raw: 1`，由 fmbot 管理会话记忆、工具清单和进度消息。
