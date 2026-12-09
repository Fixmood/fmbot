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
