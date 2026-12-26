# QQ空间说说与互动插件

自主营业 + 互动，逻辑全在插件里，账号与网关由核心注入。

## 行为

- 自动说说：每天四个生活时段（早起 07:35–09:40 / 午饭 11:40–15:20 /
  傍晚 16:50–19:30 / 睡前 22:15–23:45）各随机挑一个时间点发一条带配图
  说说。**硬上限每天 4 条、每时段 1 条**，强制/重试也绕不过。
- 防重复：发送前查真实说说列表，同文/同主题（共享词组≥6）已存在就不发；
  尝试账本 `attempts.json` 落盘，结果不确定（可能已发出但回执异常）锁定
  该时段当天不再重试，只有登录失效才冷却后重试。宁可少发，不重复。
- 互动：每 10 分钟轮询最近 10 条说说的评论/点赞。网关能读明细时按人
  回复/回赞；读不到时走计数模式（评论数/点赞数增量），在自己说说下回一句。
  每天最多回复 10 条、每条说说最多 3 条、回赞每天最多 10 个，
  7 天前的旧说说不互动，首跑只建基线不刷存量，写前记账、超时不盲重试，
  失败指数退避。
- 开关与计划在数据目录 `config.json`（auto_enabled / interact_enabled /
  with_selfie / ugc_right 等），后台可改；历史 `history.json`、
  互动状态 `interact_state.json`、每日穿搭 `daily_outfit.json`、配图 `imgs/`。

## 安装

放进核心 `plugins/`。核心须经 `ctx.services` 注入：

| 服务 | 签名 | 说明 |
|---|---|---|
| qzone_gateway | `(action, params, timeout_s) -> dict` | 网关动作（send_qzone_msg / get_qzone_msg_list / get_qzone_feeds / get_qzone_msg_detail / comment_qzone / like_qzone / unlike_qzone / delete_qzone_msg / get_login_info）；send 非幂等不得盲重试，登录失效不重试 |
| copy_chat | `(prompt, timeout_s=45, agy=False) -> str` | 文案模型，失败抛异常；agy=True 走宿主备用链 |
| draw_image | `(prompt, persona=False) -> (error, image_url)` | 生图；persona=True 带人物参考图 |
| resolve_image | `(ref) -> (bytes\|None, ext)` | 取图字节（可不注入，插件自带 http/本地文件实现） |
| life_context | `() -> {"world": {...}, "bili_titles": [...]}` | 生活素材（城市/餐食/最近视频），可空 |

没注入 `qzone_gateway` 时插件只加载不干活。插件包不带任何账号、
cookie、群号或历史数据；`config.persona_label` 决定文案里的人设称呼，
`config.image_url_base` 是配图对外 URL 前缀（空则只存文件名）。
核心每分钟调 `on_schedule`，插件自己判断到点时段与互动轮询间隔。
