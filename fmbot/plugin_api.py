"""FM 插件 API v1 —— 核心与插件之间的最小契约。

插件只依赖本模块的类型（或等价的鸭子类型），不 import 核心内部实现。
规范见 docs/PLUGIN_API.md。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

API_VERSION = 1


@dataclass
class MessageEvent:
    """平台无关的消息事件，由核心适配层（OneBot/Matrix/…）构造。"""

    text: str = ""                      # 去掉 @ 段后的纯文本
    room: str = ""                      # 会话键，如 qq_group_123 / qq_priv_456
    sender: str = ""                    # 发送者 id（字符串）
    is_group: bool = False
    is_owner: bool = False
    mentioned_bot: bool = False         # 是否 @ 了机器人
    at_others_only: bool = False        # @ 了别人且没 @ 机器人（守卫：插件应放行）
    mentions: list = field(default_factory=list)  # @ 的其他人 id（不含机器人）
    mention_leading: bool = False       # 消息以 @某人 开头（区分"@别人 赞我"与"赞 @某人"）
    addressed: bool = False             # 是否在对机器人说话（@机器人/喊名字/触发词/引用机器人/私聊）
    sender_name: str = ""               # 发送者群名片/昵称
    image_urls: list = field(default_factory=list)   # 本条消息带的图片 URL
    reply_id: str = ""                  # 引用的消息 id（无则空）
    message_id: str = ""
    raw: Any = None                     # 平台原始事件（插件一般不用）
    # 核心注入的发送回调（route 阶段为 None，execute 阶段可用）
    send_text: Optional[Callable[[str], Awaitable[None]]] = None
    send_image: Optional[Callable[[bytes], Awaitable[None]]] = None
    # 核心注入：发语音条（mp3 等音频 bytes，协议端转 QQ silk 格式）。
    send_record: Optional[Callable[[bytes], Awaitable[None]]] = None
    # 核心注入：收集本条要存的图片（同消息/引用/最近一张），返回
    # {"items": [(ref, sha256), ...], "source": str, "source_message_id": str, "failed": int}
    # 核心没提供时插件自行下载 image_urls。
    collect_images: Optional[Callable[[], Awaitable[dict]]] = None
    # 核心注入：给指定用户点名片赞并点满上限（好友 10 / 非好友 50，核心判定），
    # 返回 {"liked": int, "cap": int, "is_friend": bool, "note": str}。
    send_like: Optional[Callable[[str], Awaitable[dict]]] = None
    # 核心注入：把用户 id 解析成群名片/昵称（已转义），解析不到返回 "QQ <id>"。
    resolve_name: Optional[Callable[[str], Awaitable[str]]] = None
    # 核心注入：撤回机器人自己发的一条消息，返回是否成功。
    recall_message: Optional[Callable[[str], Awaitable[bool]]] = None
    # 核心注入：列机器人近期发出的消息 id。list_sent(all, sender)，
    # sender 非空时只列该用户对话线程里的（撤回插件用）。
    list_sent: Optional[Callable[[bool, str], list]] = None
    # 核心注入：撤回成功后忘掉一条已发记录。
    forget_sent: Optional[Callable[[str], None]] = None


@dataclass
class RouteResult:
    """插件 route() 的返回值。

    action: "pass" 不管（消息继续走核心其它逻辑）
            "ignore" 吞掉（不响应、不进模型，如本群功能已关闭）
            "handled" 我来处理，payload 原样传给 execute()
    """

    action: str = "pass"
    payload: Any = None


class PluginContext:
    """核心给插件的运行环境。插件在 setup(ctx) 时拿到，之后一直持有。"""

    def __init__(self, *, plugin_id: str, config: dict, data_dir: Path,
                 kv=None, gallery=None, logger=None, services=None,
                 llm=None, materials=None):
        self.plugin_id = plugin_id
        self.config = config or {}
        self.data_dir = Path(data_dir)
        self.kv = kv            # get(key, default="") / set(key, value)
        self.gallery = gallery  # 图片库：list/add/read/put_bytes（见规范）
        self.logger = logger
        # 宿主注入的具名服务（同步 callable，插件用 asyncio.to_thread 调），
        # 如 repeat_check / dream_store；没注入时插件走自带默认实现。
        self.services = services or {}
        # 核心模型调用：async llm(system, user) -> str，插件不自己连供应商。
        self.llm = llm
        # 素材来源：materials(date) -> (lines, summary)，宿主注入真实经历。
        self.materials = materials

    def log(self, message: str) -> None:
        if self.logger:
            self.logger(f"[plugin:{self.plugin_id}] {message}")
        else:
            print(f"[plugin:{self.plugin_id}] {message}", flush=True)
