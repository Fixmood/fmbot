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
