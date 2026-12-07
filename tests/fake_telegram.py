"""A tiny in-process fake of the Telegram Bot API, for tests.

It records every request and, each time the bot sends a message *with buttons*
(a Claude summary), it injects the next scripted batch of updates. Placeholders
in a script: "$MID" is replaced by that summary's message_id, "$NOW" by the
current unix time.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeTelegram:
    def __init__(self, token: str, scripts: list[list[dict]] | None = None):
        self.token = token
        self.scripts = list(scripts or [])
        self.updates: list[dict] = []
        self.requests: list[tuple[str, str, dict]] = []  # (path, method, body)
        self.sent: list[dict] = []
        self.lock = threading.Lock()
        self._uid = 1000
        self._mid = 1
        self.fail_with: dict | None = None  # e.g. {"ok": False, "description": "..."}
        self.deleted: list[int] = []
        self.topics_enabled = False  # BotFather "Threaded Mode"
        self.topics: dict[int, str] = {}  # live topic id -> name
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                method = self.path.rsplit("/", 1)[-1]
                with fake.lock:
                    fake.requests.append((self.path, method, body))
                out = fake.handle(self.path, method, body)
                data = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    # -- helpers for building updates
    def add_update(self, update: dict) -> None:
        with self.lock:
            self._uid += 1
            self.updates.append({"update_id": self._uid, **update})

    def _fill(self, obj, mid):
        if isinstance(obj, dict):
            return {k: self._fill(v, mid) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self._fill(v, mid) for v in obj]
        if obj == "$MID":
            return mid
        if obj == "$NOW":
            return int(time.time())
        return obj

    # -- request handling
    def handle(self, path: str, method: str, body: dict):
        if not path.startswith(f"/bot{self.token}/"):
            return {"ok": False, "error_code": 401, "description": "Unauthorized"}
        if self.fail_with:
            return self.fail_with
        if method == "getMe":
            return {"ok": True, "result": {"id": 1, "is_bot": True, "username": "test_bot",
                                           "has_topics_enabled": self.topics_enabled}}
        if method == "createForumTopic":
            if not self.topics_enabled:
                return {"ok": False, "description": "Bad Request: the chat is not a forum"}
            with self.lock:
                self._mid += 1
                self.topics[self._mid] = body["name"]
                return {"ok": True, "result": {"message_thread_id": self._mid,
                                               "name": body["name"]}}
        if method == "sendMessage":
            thread = body.get("message_thread_id")
            if thread is not None and thread not in self.topics:
                return {"ok": False, "description": "Bad Request: message thread not found"}
            with self.lock:
                self._mid += 1
                mid = self._mid
                self.sent.append({**body, "message_id": mid})
                script = self.scripts.pop(0) if body.get("reply_markup") and self.scripts else []
            for upd in script:
                self.add_update(self._fill(upd, mid))
            return {"ok": True, "result": {"message_id": mid, "chat": {"id": body["chat_id"]},
                                           "date": int(time.time()), "text": body.get("text")}}
        if method == "getUpdates":
            offset = body.get("offset") or 0
            if offset < 0:
                with self.lock:
                    return {"ok": True, "result": self.updates[offset:]}
            deadline = time.time() + min(float(body.get("timeout") or 0), 1.0)
            while True:
                with self.lock:
                    res = [u for u in self.updates if u["update_id"] >= offset]
                if res or time.time() >= deadline:
                    return {"ok": True, "result": res}
                time.sleep(0.05)
        if method == "deleteMessage":
            with self.lock:
                self.deleted.append(body["message_id"])
            return {"ok": True, "result": True}
        if method == "answerCallbackQuery":
            return {"ok": True, "result": True}
        return {"ok": False, "description": f"unknown method {method}"}


# -- update factories -------------------------------------------------------

def private_msg(user_id: int, text: str, date="$NOW", reply_to=None, thread=None) -> dict:
    m = {"message_id": 5000, "date": date, "text": text,
         "chat": {"id": user_id, "type": "private"},
         "from": {"id": user_id, "is_bot": False, "first_name": "x"}}
    if reply_to is not None:
        m["reply_to_message"] = {"message_id": reply_to}
    if thread is not None:  # a plain message written inside a topic
        m["message_thread_id"] = thread
        m["is_topic_message"] = True
        m.setdefault("reply_to_message", {"message_id": thread, "forum_topic_created": {}})
    return {"message": m}


def group_msg(group_id: int, user_id: int, text: str) -> dict:
    return {"message": {"message_id": 5001, "date": "$NOW", "text": text,
                        "chat": {"id": group_id, "type": "group"},
                        "from": {"id": user_id, "is_bot": False}}}


def button(user_id: int, chat_id: int, data: str, mid="$MID") -> dict:
    return {"callback_query": {"id": "cb1", "data": data,
                               "from": {"id": user_id, "is_bot": False},
                               "message": {"message_id": mid,
                                           "chat": {"id": chat_id, "type": "private"}}}}
