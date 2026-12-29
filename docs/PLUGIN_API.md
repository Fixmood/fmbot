# FM 插件 API 规范 v1

目标：功能从核心剥成独立插件包，别人下载放进 `plugins/` 就能用。核心只管消息进出、插件加载、模型调用、存储与配置；插件只管自己的逻辑，不 import 核心内部实现。

## 插件包结构

```
plugins/<plugin-id>/
  plugin.yaml   # 清单：id / name / version / api_version / author / description / config 默认值
  main.py       # 入口：def setup(ctx): return 插件对象
  README.md     # 用法说明
  config.yaml   # 可选：覆盖 plugin.yaml 里的 config 默认值
```

数据不放包里：核心给每个插件一个数据目录 `data/plugins/<plugin-id>/`，图库、状态都存那里。插件包里不许带任何人的账号、群号、历史数据；特制参数一律进 `config`，给通用默认值。

## 插件对象

```python
def setup(ctx):
    return MyPlugin(ctx)

class MyPlugin:
    def route(self, event, stage="late"): ...   # 同步、要快，只做判断不做 IO
    async def execute(self, event, payload): ... # 真正干活
```

`route` 返回 `RouteResult(action, payload)`：

- `pass`：不管，消息继续走核心其它逻辑
- `ignore`：吞掉，不响应不进模型（如本群该功能已关闭、要让给别的机器人）
- `handled`：我处理，`payload` 原样传给 `execute`

`stage` 分三轮：`early` 在核心其它指令之前（开关类指令用，保证关了也能开回来）；`late` 在普通指令位置；`observe` 是核心判定为普通群消息后给插件观察（如跟风复读），此时 `execute` 返回 `False` 表示没处理，核心继续原有逻辑，返回 `True` 表示已处理。只写 `route(self, event)` 也行，核心会自动适配。

守卫约定：`event.at_others_only` 为真（@ 了别人没 @ 机器人）时插件必须 `pass`，不抢别人的指令。

## MessageEvent

核心适配层（OneBot/Matrix/…）把平台消息翻译成统一事件：

| 字段 | 说明 |
|---|---|
| text | 去掉 @ 段的纯文本 |
| room | 会话键，如 `qq_group_123` / `qq_priv_456` |
| sender | 发送者 id（字符串） |
| is_group / is_owner | 群聊 / 主人 |
| mentioned_bot / at_others_only | @ 机器人 / 只 @ 了别人 |
| mentions / mention_leading | @ 的其他人 id 列表 / 消息以 @某人 开头（区分「@别人 赞我」与「赞 @某人」） |
| addressed / sender_name | 是否在对机器人说话（@机器人/喊名字/触发词/引用机器人/私聊）/ 发送者名片昵称 |
| image_urls | 本条消息带的图片 URL |
| reply_id / message_id | 引用消息 id / 本条 id |
| send_text(text) | async，回复文本（execute 阶段可用） |
| send_image(bytes) | async，回复图片 |
| send_record(bytes) | async，回复语音条（mp3 等音频 bytes，协议端转 QQ silk） |
| collect_images() | async 可选：核心帮忙收集同消息/引用/最近图片，返回 `{items:[(ref,sha256)], source, source_message_id, failed, found}` |
| send_like(user_id) | async 可选：给指定用户点名片赞并点满上限（好友 10 / 非好友 50，核心判定好友关系、批量点、剩余配额不足时逐个点），返回 `{liked, cap, is_friend, note}`；note 含上限类文案表示已点满 |
| resolve_name(user_id) | async 可选：用户 id 解析成群名片/昵称（已转义），解析不到返回 `QQ <id>` |
| recall_message(id) | async 可选：撤回机器人自己发的一条消息，返回是否成功 |
| list_sent(all, sender) | 可选：列机器人近期发出的消息 id；sender 非空只列该用户对话线程 |
| forget_sent(id) | 可选：撤回成功后忘掉一条已发记录 |

## PluginContext（ctx）

| 成员 | 说明 |
|---|---|
| ctx.config | 合并后的配置 dict（plugin.yaml 默认值 + config.yaml 覆盖） |
| ctx.data_dir | 插件专属数据目录 |
| ctx.kv | 键值存储：`get(key, default="")` / `set(key, value)`，重启不丢 |
| ctx.gallery | 图片库：`list(keyword)->[ref]`、`add(keyword, ref, sha256, room, sender, message_id)->bool（重复 False）`、`read(ref)->bytes`、`put_bytes(data)->(ref, sha256)` |
| ctx.services | 宿主注入的具名同步服务 dict（如 repeat_check/repeat_state/dream_store/qzone_gateway/bili_gateway/model_text/copy_chat/draw_image/resolve_image/life_context），插件用 `asyncio.to_thread` 调；没注入走插件默认实现。账号/cookie/密钥永远留在宿主，插件只拿能力 |
| ctx.llm | async `llm(system, user) -> str` 核心模型调用，插件不自己连供应商 |
| ctx.materials | `materials(date) -> (lines, summary)` 素材来源，宿主注入真实经历 |
| ctx.log(msg) | 打日志 |

宿主可以给特定插件注入自己的 kv/gallery（FM 本体把存图插件接到现有图库和开关状态，数据无损）；没注入时核心用数据目录下的 sqlite+文件默认实现。

## 定时与模型

- 定时任务：插件定义 `async def on_schedule(self)`，核心调度器每分钟调一次；
  插件自己负责幂等与退避（如做梦日记每天一篇、失败 30 分钟退避；
  QQ空间插件在 on_schedule 里判断到点时段与 10 分钟互动轮询）。
- 网关能力：平台动作（发说说/查列表/评论/点赞等）由宿主经
  `ctx.services["qzone_gateway"](action, params, timeout_s)` 注入，
  非幂等动作（send_qzone_msg）宿主不得盲重试、登录失效不重试；
  文案/生图/取图/生活素材同理走 copy_chat/draw_image/resolve_image/life_context。
  宿主可把插件 data_dir 指到既有数据目录实现无损迁移（QQ空间即如此）。
- B站网关同理：`ctx.services["bili_gateway"](action, params, timeout_s)`
  （nav_status/write_auth/hot/search/inspect/following_feed/bangumi_*/
  episode_materials/resolve_video/post_comment/post_dynamic/like/fav/
  send_qq_group），cookie/CSRF 留在桥端，写动作非幂等不得盲重试；
  文案模型走 `model_text(system, user, timeout_s, cover_b64)`。
  巡航/打分/画像/追番/周记/限额账本在插件内，data_dir 指既有目录无损；
  与做梦日记共用目录时 dream.json 只归 dream-diary，别混写。
- 模型调用：`await ctx.llm(system, user) -> str`，核心统一连供应商，插件不自己连。
- 素材来源：`ctx.materials(date) -> (lines, summary)` 由宿主注入真实经历，
  插件只负责拼 prompt；没注入时素材为空、如实降级。
- 群日报同理：`ctx.services["digest_gateway"](action, params, timeout_s)`
  （day_groups 归档读取已滤机器人/model 主备模型链原始文本/save 存档/
  auto_state/auto_mark 自动账本），群号解析、存档表与模型密钥留在核心；
  选群/精选片段/prompt/解析/23:59 自动与 00:00-00:30 补跑在插件内，
  宿主可把账本指回既有文件无损迁移。
- 工具注册：给模型调的工具走 `ctx.register_tool`，和技能系统合并考虑（未做）。

原则：新插件需要什么能力再往 ctx/event 上加，不预先堆接口；加字段只增不改，老插件不受影响。
