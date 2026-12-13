"""FM 行为后台管理转发层：/api/v2/behavior/* -> fmbot /v1/behavior/*。

业务与存储全在 fmbot（behavior_admin.py），这里只做转发与错误透传，
避免后台与 bot 各存一份配置。app.py 只需一行路由分派到 dispatch()。
"""
from __future__ import annotations

from urllib.parse import urlencode

ROUTES = ("overview", "group", "sensitive", "blacklist", "schedule", "saved-images")


def dispatch(fmbot_req, method: str, route: str, payload: dict | None,
             query: dict, api_error) -> dict:
    """route 为 behavior 之后的部分，如 'overview' / 'group'。"""
    sub = (route or "overview").strip("/") or "overview"
    if sub not in ROUTES:
        raise api_error("未知的 behavior 接口：" + sub, 404)
    if method == "GET":
        if sub != "overview":
            raise api_error("该接口只接受 POST 请求。", 405)
        qs = urlencode({k: v for k, v in (query or {}).items() if v})
        data = fmbot_req("GET", "/v1/behavior/overview" + ("?" + qs if qs else ""), None, 10.0)
    elif method == "POST":
        if sub == "overview":
            raise api_error("该接口只接受 GET 请求。", 405)
        if not isinstance(payload, dict):
            raise api_error("请求体必须是 JSON 对象")
        data = fmbot_req("POST", "/v1/behavior/" + sub, payload, 10.0)
    else:
        raise api_error("该接口只接受 GET, POST 请求。", 405)
    if not isinstance(data, dict):
        raise api_error("FM 核心返回异常", 502)
    if data.get("ok") is False:
        raise api_error(str(data.get("error") or "FM 行为配置失败"), 400)
    return data
