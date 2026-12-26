# B站巡航插件（bili-scroll）

机器人自己刷 B 站的生活插件：按巡航间隔从候选池（热门 + 口味画像搜索 +
关注更新）挑片，看完打分（score/mood/挑片理由/tags）落足迹，更新口味画像；
高分（≥8）自动点赞收藏，分数够且限额内自动留一条评论；追番（搜索/时间线/
手动与高分自动追/更新检查/看一集写观后感，字幕拿不到时降级热评+弹幕并标注）；
周记（周日晚自动生成，也可手动）；私信回复（30秒轮询新私信、20–90秒随机延迟按人设回复、广告链接不回、限额去重、首跑只建基线）；说说同步动态（QQ空间说说成功后延迟3–10分钟同步同一内容到B站动态、带配图走图文动态、每天最多4条、存量不补发、非公开不发、防重账本不盲重试）；评论区回复（楼中楼回复/@提醒延迟1–5分钟按人设接话、广告不回、每人3/天全天10、夜间静默、首跑基线）；好片分享默认只预览，`auto_share_enabled`
不开就不往群里发。

## 安全边界（硬规则，改配置也绕不过）

- 点赞 5/天、收藏 3/天、自动评论 3/天（另有写操作总限额与冷却），
  限额/冷却/去重账本（actions）写前记账，结果不确定记 unknown 不盲重试，
  撞风控自动退避/熔断；不投币、不关注 UP 主。
- 低分（<5）不自动评论；同一视频不重复点赞/收藏/评论。
- 好片分享默认关（`auto_share_enabled: false`），只出预览。

## 宿主注入（插件不带账号/cookie/密钥）

- `ctx.services["bili_gateway"](action, params, timeout_s) -> dict`
  平台原始动作，账号 cookie 与 CSRF 留在宿主网关端。动作：
  `nav_status / write_auth / hot / search / inspect / following_feed /
  bangumi_search / bangumi_season / bangumi_timeline / episode_materials /
  resolve_video / post_comment / post_dynamic / like / fav / send_qq_group /
  dm_sessions / dm_msgs / dm_send / dm_ack / post_dynamic_image /
  msgfeed / reply_add`。
  写动作（post_comment/post_dynamic/like/fav/send_qq_group）非幂等，
  宿主不得盲重试。没注入网关时插件只加载不干活（on_schedule 直接返回）。
- `ctx.services["qzone_posts"](limit) -> [说说条目]` /
  `ctx.services["qzone_image"](image_file) -> {b64, ext}`
  QQ空间说说只读来源（动态同步用），没注入则不同步。
- `ctx.services["model_text"](system, user, timeout_s=28, cover_b64="") -> str`
  核心模型调用（打分/观后感/周记/评论生成），失败返回空串，插件如实降级标注。

## 数据

全部存 `ctx.data_dir`：`config.json`（巡航/限额/开关/账本计数）、
`history/records.json`（足迹，上限 500，封面在 `history/covers/`）、
`history/actions.json`（点赞/收藏/评论/动态账本）、`dm_state.json`（私信账本）、`dynsync_state.json`（动态同步账本）、`cmt_state.json`（评论回复账本）、`profile.json`（口味画像，
后台可手改）、`bangumi.json`（追番）、`weekly.json`（周记）。
宿主可把 data_dir 指到既有目录实现无损迁移；做梦日记的 `dream.json`
不在本插件数据范围，别混写。

## 调度与对外操作

核心每分钟调 `on_schedule`：巡航到点检查（含静默时段顺延）、
周日晚周记、每日追番更新检查与高分自动追。插件自己负责幂等与退避。

宿主 HTTP/工具层可调 `plugin.handle(action, params) -> dict`：
`status / history / history_delete / profile_get / profile_save /
bangumi_list / bangumi_search / bangumi_timeline / bangumi_add /
bangumi_check / bangumi_watch / bangumi_auto_pick / weekly_list /
weekly_generate / share_preview / auto_config_get / auto_config_save /
auto_run / browse / inspect / search / hot / comment / like / fav / dynamic /
  dm_list / dm_poll / dynsync_list / dynsync_poll / cmt_list / cmt_poll`。
限额/未登录等拒绝以 ValueError/PermissionError/RuntimeError 抛出，
宿主转成错误响应。
