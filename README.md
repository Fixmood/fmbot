# FMBot

[![FMBot CI](https://github.com/Fixmood/fmbot/actions/workflows/ci.yml/badge.svg)](https://github.com/Fixmood/fmbot/actions/workflows/ci.yml)

**基于 Python 异步内核的独立自主 AI Agent 平台（多模型智能分档 × 原生 ReAct 并发工具循环 × Plugin API v1 插件生态 × FM Studio 可视化控制台）**

FMBot 原生直连 OneBot v11（QQ）与 Matrix 协议，集对话智能体、长效分层记忆、沙箱自造工具、多媒体生成、跟打赛文数据引擎与一体化运维后台于单一 Monorepo。

## 核心特性

1. **多模型智能分档与高可用接力**
   - 原生 OpenAI 兼容路由，支持 `smart` / `deep` / `fast` / `vision` 四档动态调度与多供应商故障接力；
   - 纯寒暄走低思考快档秒回，工具决策轮保持均衡速度，拿到检索结果后的复杂分析收口轮自动升至高思考档，兼顾响应速度与推理深度。

2. **分层记忆、人物画像与实时能力卡**
   - 严格按会话与成员隔离的 Markdown + SQLite 记忆体系，支持中文 2-gram / 3-gram 精确召回；
   - 原生接入蒸馏群友互动画像（`sender_profiles.json`）与跨群黑话词典（`cross_group_slang.md`），让群聊理解上下文更自然；
   - 每次推理动态注入「FM 实时能力卡」，自动同步当前启用插件、生图通道与指令范围，杜绝旧记忆误导。

3. **并发 ReAct 循环、报错自愈与 SkillForge 沙箱**
   - 支持只读工具同轮并发调用，高频上下文工具与 `sender_memory` 常驻，降低无意义往返；
   - 工具失败时在模型侧自动附带分类 `recovery_hint`，引导模型修正参数或如实说明原因，避免死循环；
   - 现成工具不足时，可在隔离沙箱通过 `run_python` 验证并沉淀为自定义技能；配合每日自查简报（`ops/daily_self_audit.py`）自动汇总报错与慢对话。

4. **Plugin API v1 可插拔生态**
   - 核心与扩展功能解耦，插件统一声明在 `plugins/` 目录并通过宿主注入服务，不硬编码任何账号、密钥或私有数据；
   - 内置 9 个现役插件：B站冲浪、名片点赞、梦境日记、群日报、Minecraft 联动、QQ 空间、防撤回、复读机、图库收藏。

5. **多媒体创作与打字赛文领域引擎**
   - 多通道生图（`Gemini` 主力 + `BCF` / `WeiLai` / `Codex` 自动接力，兼容 Python 3.10+ 配置解析，支持 `b64_json` / URL 直发防截断）；
   - 集成 Fish Audio 语音合成、Typst 高清长图排版、表情包库与轻量 HTTP 优先的联网检索抓取；
   - 独立的 `fm-domain` 服务负责跟打文库、群赛文成绩收录、排行榜与趋势曲线渲染（单向拉取公开源，本地 SQLite 沉淀出图）。

6. **FM Studio 一体化控制台**
   - 配套 `admin/` 后端与 `fm-shadcn-ui/` 前端，覆盖群开关、拟人模式、成员档案、模型管理、日志诊断、代理节点筛选与配置审计。

## 仓库结构

```text
fmbot/
├── fmbot/            # 核心异步 Agent 运行时（ReAct、LLM 路由、记忆、工具、OneBot/Matrix 驱动）
├── plugins/          # Plugin API v1 插件目录（9 个独立扩展插件）
│   ├── bili-scroll/
│   ├── card-like/
│   ├── dream-diary/
│   ├── group-daily/
│   ├── minecraft-link/
│   ├── qzone/
│   ├── recall/
│   ├── repeat-follow/
│   └── saved-image/
├── fm-domain/        # 打字赛文、文库管理、排行榜与数据绘图微服务
├── admin/            # FM Studio 管理后台后端 API 与构建产物
├── fm-shadcn-ui/     # FM Studio 前端源码（React + Vite + shadcn/ui）
├── ops/              # 运维脚本、敏感信息扫描（check_secrets.py）、每日自查与备份工具
├── deploy/           # 部署参考配置
└── tests/            # 核心自动化单元测试套件
```

## 安全与凭据边界

- **凭据隔离（Credential Vault）**：所有 API Key、Token、Cookie 均留在受信任的宿主管道与运行配置中，大模型与沙箱子进程无法直接接触明文密钥，对外输出自动脱敏。
- **权限与记忆隔离**：写操作、代码执行与系统运维仅对 Owner 开放；普通成员仅可访问当前会话共享记忆与自身独立知识库；桥接的 QQ 群与 Matrix 房间按配置共享群记忆。
- **提交前门禁**：CI 与本地提交前强制运行 `python3 ops/check_secrets.py` 进行敏感信息扫描。

## 快速开始与测试

### 本地验证（与 CI 三合一检查一致）

```bash
# 1. 敏感信息扫描与核心单测（FMBot Core）
python3 ops/check_secrets.py
python3 -m py_compile $(find fmbot tests ops -name "*.py")
.venv/bin/pytest -q

# 2. 领域服务单测（FM Domain）
python3 -m unittest fm-domain/test_app.py

# 3. 后台服务单测（FM Studio Admin）
python3 -m unittest admin/test_app.py
```

### 运行服务

```bash
.venv/bin/python -m fmbot.main
```

### 处理器热加载（可选）

在代码目录与服务运行权限等价的受信任环境中，可设置环境变量 `FMBOT_HOT_RELOAD=1` 启用模块级热加载：

- 每秒监听 `fmbot/tools.py`、`fmbot/react.py`、`fmbot/onebot.py`，文件稳定后整组原子切换（日志前缀 `[fmbot-reload]`）；
- SQLite、WebSocket 连接、在途请求与运行中的子进程不受中断；语法或入口不兼容时自动保留上一版本；
- 涉及启动流程、构造器、数据结构或其他模块的修改需通过重启服务生效。

## 关键接口与指令说明

- **模型管理**：`GET /v1/models`、`POST /v1/models`、`GET /v1/models/quota` 与 `POST /v1/models/switch` 均需携带 `Authorization: Bearer <service_token>`；群内/私聊可用 `chat_model_manage` 管理 `smart`、`fast`、`vision` 档位档案。
- **进度查询**：长任务超过 5 秒会自动发送确认并定期补报，支持随时发 `/status` 或「任务进度」查看当前阶段与耗时。
- **动态工具加载**：`tool_enable` 支持按需解锁 `web`、`media`、`typing`、`memory`、`code`、`qq`、`tasks` 标签（受权限与审批策略约束）。
- **外部问答接口**：带现成会话或发送者身份的 `/v1/ask` 请求必须携带 `service_token`；匿名调用使用独立临时会话。
