#!/usr/bin/env python3
"""FM 告警看门狗：独立于 fmbot/admin，QQ 私聊提醒主人。"""
import base64, hashlib, json, os, socket, ssl, struct, sys, time, urllib.request, urllib.error
try:
    import tomllib
except ImportError:
    tomllib = None

STATE_PATH = os.environ.get("FM_ALERT_STATE", "/alert/state.json")
CONFIG_PATH = os.environ.get("FM_ALERT_CONFIG", "/runtime/config.toml")
FAIL_THRESHOLD = int(os.environ.get("FM_ALERT_FAIL_THRESHOLD", "2"))
REMIND_SECONDS = int(os.environ.get("FM_ALERT_REMIND_SECONDS", "3600"))

CHECKS = [
    ("fmbot", "FM 核心", "http://172.20.0.1:18800/health"),
    ("agy", "Gemini 桥", "http://172.20.0.1:18788/health"),
    ("bili", "B站桥", "http://172.20.0.1:18790/health"),
    ("douyin", "抖音桥", "http://172.20.0.1:18789/health"),
    ("world", "世界桥", "http://172.20.0.1:18791/health"),
    ("codex", "Codex 桥", "tcp://172.20.0.1:18787"),
    ("admin", "后台", "http://fm-admin:8090/login"),
    ("domain", "文库服务", "http://fm-domain:8077/health"),
]

def http_check(url, timeout=4):
    if url.startswith("tcp://"):
        host, port = url[6:].rsplit(":", 1)
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True, ""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read(4096)
            if r.status >= 400:
                return False, f"HTTP {r.status}"
            if url.endswith("/health"):
                try:
                    d = json.loads(body.decode("utf-8", "ignore") or "{}")
                    if d.get("ok") is False:
                        return False, str(d.get("error") or d.get("status") or "ok=false")[:120]
                except Exception:
                    pass
            return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"[:160]

class OneBot:
    def __init__(self, cfg):
        q = ((cfg.get("driver") or {}).get("qq") or {})
        self.host = os.environ.get("FM_ALERT_ONEBOT_HOST") or "fm-snowluma"
        self.port = int(os.environ.get("FM_ALERT_ONEBOT_PORT") or 3001)
        self.path = str(q.get("path") or "/")
        self.token = str(q.get("token") or "")
        owners = q.get("superusers") or cfg.get("superusers") or []
        self.owner = int(owners[0]) if owners else None
        self.sock = None
    def connect(self, timeout=5):
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        headers = [f"GET {self.path} HTTP/1.1", f"Host: {self.host}:{self.port}",
                   "Upgrade: websocket", "Connection: Upgrade",
                   f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
        if self.token:
            headers.append(f"Authorization: Bearer {self.token}")
        self.sock.sendall(("\r\n".join(headers) + "\r\n\r\n").encode())
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("websocket handshake closed")
            data += chunk
        if b" 101 " not in data.split(b"\r\n", 1)[0]:
            raise ConnectionError("websocket handshake failed: " + data.split(b"\r\n",1)[0].decode("utf-8","ignore")[:120])
        self._buf = data.split(b"\r\n\r\n", 1)[1]
    def _read_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("websocket closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out
    def _send_frame(self, payload, opcode=1):
        data = payload if isinstance(payload, bytes) else payload.encode()
        mask = os.urandom(4)
        header = bytes([0x80 | opcode])
        ln = len(data)
        if ln < 126:
            header += bytes([0x80 | ln])
        elif ln < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", ln)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", ln)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(header + mask + masked)
    def _recv_frame(self):
        payload = b""
        while True:
            h = self._read_exact(2)
            fin, opcode = bool(h[0] & 0x80), h[0] & 0x0f
            ln = h[1] & 0x7f
            if ln == 126:
                ln = struct.unpack(">H", self._read_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read_exact(8))[0]
            if h[1] & 0x80:
                mask = self._read_exact(4)
                raw = self._read_exact(ln)
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(raw))
            else:
                data = self._read_exact(ln)
            if opcode == 9:
                self._send_frame(data, opcode=10); continue
            if opcode == 8:
                raise ConnectionError("websocket close frame")
            payload += data
            if fin:
                return payload
    def call(self, action, params=None, timeout=6):
        if self.sock is None:
            self.connect(timeout)
        echo = "fm-alert-" + base64.b16encode(os.urandom(6)).decode().lower()
        self._send_frame(json.dumps({"action": action, "params": params or {}, "echo": echo}, ensure_ascii=False))
        deadline = time.time() + timeout
        while time.time() < deadline:
            msg = json.loads(self._recv_frame().decode("utf-8", "ignore"))
            if isinstance(msg, dict) and msg.get("echo") == echo:
                return msg
        raise TimeoutError(action + " timeout")
    def close(self):
        try:
            if self.sock: self.sock.close()
        except Exception:
            pass

def load_config():
    with open(CONFIG_PATH, "rb") as f:
        return tomllib.load(f)

def check_qq(bot):
    try:
        r = bot.call("get_login_info", {}, timeout=5)
        ok = r.get("status") == "ok" and int(r.get("retcode") or 0) == 0
        return ok, "" if ok else str(r.get("message") or r.get("wording") or r.get("status") or "login check failed")[:120]
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"[:160]

def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_PATH)

def evaluate(results, state, now):
    """返回 (messages, new_state)。results: [(key,label,ok,detail)]"""
    messages = []
    for key, label, ok, detail in results:
        s = state.setdefault(key, {"fails": 0, "down": False, "last_alert": 0, "since": 0})
        if ok:
            if s.get("down"):
                mins = max(1, round((now - s.get("since", now)) / 60))
                messages.append(f"✅ FM 告警恢复：{label} 已恢复（约 {mins} 分钟）")
            s.update({"fails": 0, "down": False, "since": 0, "detail": ""})
        else:
            s["fails"] = int(s.get("fails") or 0) + 1
            s["detail"] = detail
            if not s.get("down") and s["fails"] >= FAIL_THRESHOLD:
                s["down"] = True; s["since"] = now; s["last_alert"] = now
                messages.append(f"🚨 FM 告警：{label} 连续 {s['fails']} 次检查失败。{detail}")
            elif s.get("down") and now - float(s.get("last_alert") or 0) >= REMIND_SECONDS:
                s["last_alert"] = now
                mins = max(1, round((now - s.get("since", now)) / 60))
                messages.append(f"🚨 FM 告警仍未恢复：{label} 已异常约 {mins} 分钟。{detail}")
    return messages, state

def run_once(simulate=False):
    now = time.time()
    state = load_state()
    pending = state.pop("_pending", [])
    if simulate:
        results = [("fmbot", "FM 核心", False, "simulated down"), ("qq", "QQ 登录", True, "")]
        msgs, state = evaluate(results, state, now)
        results = [("fmbot", "FM 核心", False, "simulated down"), ("qq", "QQ 登录", True, "")]
        msgs2, state = evaluate(results, state, now + 10)
        results = [("fmbot", "FM 核心", False, "simulated down"), ("qq", "QQ 登录", True, "")]
        msgs3, state = evaluate(results, state, now + 20)
        results = [("fmbot", "FM 核心", True, ""), ("qq", "QQ 登录", True, "")]
        msgs4, state = evaluate(results, state, now + 80)
        print(json.dumps({"first": msgs, "second": msgs2, "third_no_repeat": msgs3, "recovery": msgs4}, ensure_ascii=False))
        assert not msgs and len(msgs2) == 1 and not msgs3 and len(msgs4) == 1
        print("simulate ok")
        return 0
    bot = None
    qq_ok, qq_detail = False, ""
    try:
        bot = OneBot(load_config())
        qq_ok, qq_detail = check_qq(bot)
    except Exception as e:
        qq_detail = f"{type(e).__name__}: {e}"[:160]
    results = []
    for key, label, url in CHECKS:
        ok, detail = http_check(url)
        results.append((key, label, ok, detail))
    results.append(("qq", "QQ 登录", qq_ok, qq_detail))
    messages, state = evaluate(results, state, now)
    messages = pending + messages
    sent = []
    if messages and qq_ok and bot and bot.owner:
        for msg in messages:
            try:
                r = bot.call("send_private_msg", {"user_id": bot.owner, "message": msg}, timeout=8)
                if r.get("status") == "ok" and int(r.get("retcode") or 0) == 0:
                    sent.append(msg)
                else:
                    print("send failed", r.get("status"), r.get("retcode"), flush=True)
            except Exception as e:
                print("send error", type(e).__name__, str(e)[:120], flush=True)
                break
    unsent = [m for m in messages if m not in sent]
    # QQ 本身掉线时无法私聊，留待恢复后补发；上限防堆积
    state["_pending"] = unsent[-10:]
    state["_last_run"] = now
    state["_last_results"] = {k: {"ok": ok, "detail": d} for k, _, ok, d in results}
    save_state(state)
    print(time.strftime("%F %T"), " ".join(f"{k}={'ok' if ok else 'DOWN'}" for k, _, ok, _ in results),
          f"alerts={len(messages)} sent={len(sent)} pending={len(state['_pending'])}", flush=True)
    if bot: bot.close()
    return 0

if __name__ == "__main__":
    raise SystemExit(run_once(simulate="--simulate" in sys.argv))
