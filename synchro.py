#!/usr/bin/env python3
"""
claude_synchro - remote control loop for Claude Code via Telegram.

When Claude Code finishes a response, a Stop hook runs `synchro.py hook`:
  1. it builds a short summary of what Claude just did,
  2. sends it to your Telegram bot (so it shows up on every device: phone, desktop, web),
  3. lets Claude finish its turn (your terminal stays free) while a background hook
     waits for your reply. The wait is a long poll that sits idle, so it uses no
     model tokens and almost no CPU,
  4. wakes Claude with your reply as its next instruction (Claude keeps working),
     or does nothing if you reply "stop" / tap Done / nobody answers in time.

Commands:
  python synchro.py setup       connect a Telegram bot (one time)
  python synchro.py install     add the Stop hook to ~/.claude/settings.json
  python synchro.py uninstall   remove the Stop hook
  python synchro.py on | off    pause / resume without uninstalling
  python synchro.py status      show configuration
  python synchro.py test        send a test notification and wait for a reply
  python synchro.py hook        (called by Claude Code, reads hook JSON on stdin)

Only the Python standard library is used.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

def set_home(path) -> None:
    """Point all local state at `path` (default ~/.claude-synchro)."""
    global HOME_DIR, CONFIG_PATH, STATE_PATH, INBOX_PATH, PENDING_DIR, CLAIMED_DIR, POLL_LOCK, \
        TOPICS_PATH, HOLD_DIR, CHANNEL_PATH
    HOME_DIR = Path(path)
    CONFIG_PATH = HOME_DIR / "config.json"   # bot token + your chat id (secret)
    STATE_PATH = HOME_DIR / "state.json"     # Telegram update offset
    INBOX_PATH = HOME_DIR / "inbox.jsonl"    # updates shared between concurrent sessions
    PENDING_DIR = HOME_DIR / "pending"       # one file per session currently waiting
    CLAIMED_DIR = HOME_DIR / "claimed"       # one file per update already taken
    POLL_LOCK = HOME_DIR / "poll.lock"
    TOPICS_PATH = HOME_DIR / "topics.json"   # project folder -> Telegram topic id
    HOLD_DIR = HOME_DIR / "holding"          # summaries being held or prepared, not yet waiting
    CHANNEL_PATH = HOME_DIR / "channel.json"  # where you last answered: "pc" or "phone"


set_home(os.environ.get("CLAUDE_SYNCHRO_HOME", Path.home() / ".claude-synchro"))
SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
SCRIPT_PATH = Path(__file__).resolve()

DEFAULT_CONFIG = {
    "enabled": True,
    "bot_token": "",
    "chat_id": None,
    # "background": Claude finishes its turn right away and the terminal stays free; a
    #               background hook waits for your reply and wakes Claude when it arrives.
    # "blocking":   Claude's turn stays open (terminal busy) until you reply.
    "mode": "background",
    "wait_seconds": 28800,         # how long a reply is accepted (8 hours)
    "summary_mode": "auto",       # "auto" | "claude" | "raw"
    "summary_max_chars": 1200,
    # One Telegram topic per project when the bot has topics turned on in BotFather;
    # otherwise everything goes to the one chat, each summary titled with its project.
    "topics": True,
    # "smart" (background mode): if you last answered from the phone, send at once.
    #     If you last answered in the terminal, wait `delay_minutes`; typing in that
    #     session meanwhile cancels it. After the wait it buzzes only if the PC had no
    #     input meanwhile, otherwise it arrives silently. Answering in the terminal
    #     later deletes the phone message.
    # "always": send every summary right away, with sound.
    "notify_when": "smart",
    "delay_minutes": 3,
    "stop_words": ["stop", "done", "/stop", "/done", "enough", "end", "ok stop"],
}

DONE_CB = "__synchro_done__"
PHONE_MARK = "The user sent this instruction from their phone (via claude_synchro)"
SUPERSEDED = object()  # a newer summary from the same session replaced this wait
CONTINUE_CB = "__synchro_continue__"


# --------------------------------------------------------------------------- utils

TOKEN_RE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{30,}")


def redact(text: str) -> str:
    """Remove anything that looks like a Telegram bot token."""
    return TOKEN_RE.sub("<redacted-token>", str(text))


def ensure_private_dir() -> None:
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":  # on Windows the home folder is already private to the user
        os.chmod(HOME_DIR, 0o700)


def log(msg: str) -> None:
    ensure_private_dir()
    with open(HOME_DIR / "synchro.log", "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{os.getpid()}] {redact(msg)}\n")


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    if os.name != "nt":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(load_json(CONFIG_PATH, {}))
    return cfg


# ------------------------------------------------------------------------ telegram

TELEGRAM_API = "https://api.telegram.org"


def allowed_api(url: str) -> bool:
    """The bot token may only ever be sent to Telegram (or a local test server)."""
    if url == TELEGRAM_API:
        return True
    p = urllib.parse.urlparse(url)
    return p.scheme == "http" and p.hostname in ("127.0.0.1", "localhost") and not p.path.strip("/")


class Telegram:
    def __init__(self, token: str):
        api = os.environ.get("CLAUDE_SYNCHRO_API", TELEGRAM_API)
        if not allowed_api(api):
            raise RuntimeError("CLAUDE_SYNCHRO_API must be Telegram or a localhost test server")
        self.base = f"{api}/bot{token}/"

    def call(self, method: str, timeout: float = 30, **params):
        data = json.dumps({k: v for k, v in params.items() if v is not None}).encode()
        req = urllib.request.Request(self.base + method, data=data,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode("utf-8") or "{}")
            except ValueError:
                body = {"description": f"HTTP {e.code}"}
        except Exception as e:
            raise RuntimeError(redact(f"Telegram {method} failed: {e}")) from None
        if not body.get("ok"):
            raise RuntimeError(redact(f"Telegram {method} failed: "
                                      f"{body.get('description', 'error')}"))
        return body["result"]

    def send(self, chat_id, text: str, buttons: bool = False, reply_to: int | None = None,
             thread: int | None = None, silent: bool = False):
        markup = None
        if buttons:
            markup = {"inline_keyboard": [[
                {"text": "▶️ Continue", "callback_data": CONTINUE_CB},
                {"text": "✅ Done", "callback_data": DONE_CB},
            ]]}
        return self.call("sendMessage", chat_id=chat_id, text=text[:4000],
                         reply_markup=markup, message_thread_id=thread,
                         disable_notification=True if silent else None,
                         reply_parameters={"message_id": reply_to} if reply_to else None)


# ----------------------------------------------------------- shared update polling
# Several Claude Code sessions may be waiting at once. Only one process talks to
# Telegram's getUpdates at a time (poll.lock); every update it receives is appended
# to inbox.jsonl, and each waiting session picks the ones addressed to it.

def pid_alive(pid) -> bool:
    """True if a process with this id is running. Unknown ids count as alive, so a
    lock is never broken on a guess. (On Windows os.kill would terminate it, so the
    check goes through OpenProcess instead.)"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return True
    if pid <= 0:
        return True
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def try_lock() -> bool:
    if try_lock_once():
        return True
    try:
        holder = POLL_LOCK.read_text(encoding="utf-8").strip()
        # A hook killed mid-poll (e.g. Claude Code cancelled it) leaves its lock
        # behind: take it over at once instead of stalling every other session.
        if (holder and not pid_alive(holder)) or \
                time.time() - POLL_LOCK.stat().st_mtime > 90:  # fallback: stale lock
            POLL_LOCK.unlink(missing_ok=True)
            return try_lock_once()
    except OSError:
        pass
    return False


def try_lock_once() -> bool:
    try:
        fd = os.open(POLL_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        return False


def poll_once(tg: Telegram, long_poll: int = 50) -> None:
    """One long poll: the request sits idle on Telegram's side until a message
    arrives or `long_poll` seconds pass, so waiting costs almost nothing."""
    if not try_lock():
        time.sleep(1.5)
        return
    try:
        state = load_json(STATE_PATH, {})
        if time.time() - state.get("pruned", 0) > 3600:
            prune_inbox()
            state["pruned"] = time.time()
            save_json(STATE_PATH, state)
        updates = _get_updates(tg, state.get("offset"), long_poll)
        if updates:
            now = time.time()
            with open(INBOX_PATH, "a", encoding="utf-8") as f:
                for u in updates:
                    u["_received"] = now
                    f.write(json.dumps(u, ensure_ascii=False) + "\n")
            state["offset"] = updates[-1]["update_id"] + 1
            save_json(STATE_PATH, state)
    except Exception as e:  # network hiccup: back off a little
        log(f"poll error: {e}")
        time.sleep(3)
    finally:
        POLL_LOCK.unlink(missing_ok=True)


def _get_updates(tg: Telegram, offset, long_poll: int):
    params = {"allowed_updates": ["message", "callback_query"], "timeout": long_poll}
    if offset is not None:
        params["offset"] = offset
    data = json.dumps(params).encode()
    req = urllib.request.Request(tg.base + "getUpdates", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=long_poll + 15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        raise RuntimeError(redact(f"getUpdates failed: {e}")) from None
    if not body.get("ok"):
        raise RuntimeError(redact(str(body.get("description"))))
    return body["result"]


def read_inbox() -> list[dict]:
    out = []
    try:
        with open(INBOX_PATH, encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    except FileNotFoundError:
        pass
    return out


def prune_inbox() -> None:
    """Drop inbox entries older than a day (best effort)."""
    items = read_inbox()
    cutoff = time.time() - 86400
    keep = [u for u in items if u.get("_received", 0) >= cutoff]
    if len(keep) != len(items):
        with open(INBOX_PATH, "w", encoding="utf-8") as f:
            for u in keep:
                f.write(json.dumps(u, ensure_ascii=False) + "\n")
    for p in CLAIMED_DIR.glob("*"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass


def is_owner(chat: dict | None, sender: dict | None, owner_chat_id) -> bool:
    """True only for a private chat with the owner, sent by the owner.

    Strangers who find the bot, groups the bot is added to, channels and
    messages without a sender are all rejected.
    """
    if owner_chat_id in (None, "") or not chat or not sender:
        return False
    if chat.get("type") != "private" or sender.get("is_bot"):
        return False
    return str(chat.get("id")) == str(owner_chat_id) == str(sender.get("id"))


def claim(update_id: int) -> bool:
    CLAIMED_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.close(os.open(CLAIMED_DIR / str(update_id), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return True
    except FileExistsError:
        return False


def newest_pending_msg_id(thread: int | None = None) -> int | None:
    """The newest waiting summary, or the newest one in topic `thread` if given."""
    best = None
    for p in PENDING_DIR.glob("*.json"):
        d = load_json(p, {})
        if d and "pid" in d and not pid_alive(d["pid"]):
            p.unlink(missing_ok=True)  # left behind by a killed hook
            continue
        if thread is not None and d.get("thread") != thread:
            continue
        if d and (best is None or d.get("sent_at", 0) > best.get("sent_at", 0)):
            best = d
    return best.get("message_id") if best else None


# When this hook process started. Each Stop hook is its own process, so this orders
# the summaries of one session: a newer one replaces older ones, never the reverse.
STARTED = time.time()


def _session_entries(session_id: str):
    """(path, data) of the live hold and pending entries of a session. Entries left
    by killed hooks are deleted on the way."""
    for p in [*PENDING_DIR.glob("*.json"), *HOLD_DIR.glob("*.json")]:
        d = load_json(p, {})
        if "pid" in d and not pid_alive(d["pid"]):
            p.unlink(missing_ok=True)
            continue
        if session_id and d.get("session_id") == session_id:
            yield p, d


def supersede_session(session_id: str) -> None:
    """End older waits from the same Claude session (e.g. you typed in the terminal
    meanwhile and Claude has finished again): only the newest summary takes replies."""
    for p, d in list(_session_entries(session_id)):
        if d.get("started", 0) < STARTED:
            p.unlink(missing_ok=True)


def newer_summary_exists(session_id: str) -> bool:
    """True if a hook that started after this one, in the same session, is already
    holding or waiting: then this summary is out of date and must not be sent."""
    return any(d.get("started", 0) > STARTED for _, d in _session_entries(session_id))


def _delete_message(tg: Telegram, cfg: dict, message_id: int) -> None:
    try:
        tg.call("deleteMessage", timeout=5, chat_id=cfg["chat_id"], message_id=message_id)
        log(f"answered in the terminal: deleted phone message {message_id}")
    except Exception as e:
        log(f"could not delete message {message_id}: {e}")


def wait_for_reply(tg: Telegram, cfg: dict, message_id: int, sent_at: float,
                   session_id: str = "", thread: int | None = None,
                   hold: Path | None = None, silent: bool = False):
    """Return the reply text, DONE_CB, SUPERSEDED, or None on timeout.
    `hold` is this hook's hold entry: if it is gone, you answered in the terminal
    while the summary was being sent, so the message is deleted. If the summary went
    out `silent`ly, a loud reminder follows once you leave or lock the PC."""
    chat_id = cfg["chat_id"]
    deadline = time.time() + cfg["wait_seconds"]
    supersede_session(session_id)
    pending_file = PENDING_DIR / f"{os.getpid()}-{message_id}.json"
    save_json(pending_file, {"message_id": message_id, "sent_at": sent_at, "pid": os.getpid(),
                             "session_id": session_id, "thread": thread,
                             "started": STARTED})
    # The pending entry is written before the hold is checked, so a prompt hook
    # running at any moment sees one of the two.
    if hold is not None:
        if not hold.exists():
            pending_file.unlink(missing_ok=True)
            _delete_message(tg, cfg, message_id)
            return SUPERSEDED
        hold.unlink(missing_ok=True)
    away_after = float(cfg.get("delay_minutes", 3)) * 60
    try:
        while time.time() < deadline:
            if not pending_file.exists():
                return SUPERSEDED
            if silent:
                idle, locked = presence()
                if locked or idle >= away_after:  # you left the PC: buzz once
                    silent = False
                    log("you left the PC: sending a loud reminder")
                    _safe_send(tg, cfg, "🔔 Claude is waiting for your reply.",
                               message_id, thread)
            for u in read_inbox():
                if u.get("_received", 0) < sent_at - 1:
                    continue
                uid = u["update_id"]
                cq = u.get("callback_query")
                if cq:
                    m = cq.get("message") or {}
                    if not is_owner(m.get("chat"), cq.get("from"), chat_id):
                        continue
                    if m.get("message_id") != message_id or not claim(uid):
                        continue
                    try:
                        tg.call("answerCallbackQuery", callback_query_id=cq["id"])
                    except Exception:
                        pass
                    return cq.get("data")
                msg = u.get("message")
                if not msg or not is_owner(msg.get("chat"), msg.get("from"), chat_id):
                    continue
                if msg.get("date", 0) < int(sent_at) - 1:  # written before we asked
                    continue
                text = (msg.get("text") or msg.get("caption") or "").strip()
                if not text:
                    continue
                target = reply_target(msg)
                if target != message_id or not claim(uid):
                    continue
                return text
            poll_once(tg)
        return None
    finally:
        pending_file.unlink(missing_ok=True)


def reply_target(msg: dict) -> int | None:
    """Which summary a message answers: the one it replies to; else the newest
    waiting summary in the topic it was written in; else the newest overall."""
    replied = msg.get("reply_to_message") or {}
    reply_to = replied.get("message_id")
    thread = msg.get("message_thread_id")
    # Inside a topic, Telegram marks plain messages as replies to the topic's start.
    if reply_to and (reply_to == thread or "forum_topic_created" in replied):
        reply_to = None
    if reply_to:
        return reply_to
    if thread:
        return newest_pending_msg_id(thread)
    return newest_pending_msg_id()


# -------------------------------------------------------------------------- topics

def project_topic(tg: Telegram, cfg: dict, key: str, name: str, fresh: bool = False):
    """The Telegram topic for this project, created on first use. None when the bot
    has no topics (turn on Threaded Mode in BotFather) or anything goes wrong."""
    if not cfg.get("topics", True):
        return None
    try:
        topics = load_json(TOPICS_PATH, {})
        if not fresh and key in topics:
            return topics[key]
        if not tg.call("getMe").get("has_topics_enabled"):
            return None
        t = tg.call("createForumTopic", chat_id=cfg["chat_id"], name=name[:128] or "Claude")
        topics[key] = t["message_thread_id"]
        save_json(TOPICS_PATH, topics)
        return topics[key]
    except Exception as e:
        log(f"topics unavailable: {e}")
        return None


def send_summary(tg: Telegram, cfg: dict, text: str, key: str, name: str,
                 silent: bool = False):
    """Send to the project's topic; if that topic is gone, make a new one; if topics
    do not work at all, send to the plain chat. Returns (message, thread)."""
    thread = project_topic(tg, cfg, key, name)
    if thread:
        try:
            return tg.send(cfg["chat_id"], text, buttons=True, thread=thread,
                               silent=silent), thread
        except Exception as e:
            log(f"topic send failed, recreating: {e}")
            thread = project_topic(tg, cfg, key, name, fresh=True)
            if thread:
                try:
                    return tg.send(cfg["chat_id"], text, buttons=True, thread=thread,
                               silent=silent), thread
                except Exception as e:
                    log(f"topic send failed again: {e}")
    return tg.send(cfg["chat_id"], text, buttons=True, silent=silent), None


# ------------------------------------------------------------------------ presence

def _windows_presence() -> tuple[float, bool]:
    """(seconds since the last mouse/keyboard input, whether the PC is locked)."""
    import ctypes
    from ctypes import wintypes

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    u32, k32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
    idle = 0.0
    if u32.GetLastInputInfo(ctypes.byref(info)):
        k32.GetTickCount.restype = wintypes.DWORD
        idle = ((k32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0
    # While locked, the secure desktop has the input and it can't be switched to.
    u32.OpenInputDesktop.restype = wintypes.HANDLE
    desk = u32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
    if not desk:
        return idle, True
    try:
        locked = not u32.SwitchDesktop(wintypes.HANDLE(desk))
    finally:
        u32.CloseDesktop(wintypes.HANDLE(desk))
    return idle, locked


def presence() -> tuple[float, bool]:
    """(seconds since the last mouse/keyboard input, whether the PC is locked).
    Where this can't be told (not Windows, or the check fails) the PC counts as
    unused, so a summary is never kept quiet by mistake."""
    fake = os.environ.get("CLAUDE_SYNCHRO_PRESENCE_FILE")  # tests only
    try:
        if fake:
            d = load_json(Path(fake), {})
            return float(d.get("idle", 0)), bool(d.get("locked"))
        if os.name == "nt":
            return _windows_presence()
    except Exception as e:
        log(f"presence check failed: {e}")
    return float("inf"), False


def get_channel() -> str:
    return load_json(CHANNEL_PATH, {}).get("channel", "pc")


def set_channel(channel: str) -> None:
    if get_channel() != channel:
        save_json(CHANNEL_PATH, {"channel": channel, "at": time.time()})


def hold_before_send(cfg: dict, hold: Path, prompt_hook: bool = True):
    """Decide how this summary goes out. None: don't send it (you answered in the
    terminal, or a newer summary replaced it: either removes `hold`). True: send with
    sound. False: send silently (you're using the PC, just not answering Claude).
    Without the prompt hook (installed before it existed) the channel can't switch
    back to "pc", so it is not trusted and every summary is held."""
    def phone() -> bool:
        return prompt_hook and get_channel() == "phone"
    if cfg.get("notify_when", "smart") == "always" or phone():
        return True
    if presence()[1]:  # locked
        return True
    delay = float(cfg.get("delay_minutes", 3)) * 60
    log(f"holding the summary {delay:.0f}s in case you answer in the terminal")
    deadline = time.time() + delay
    while time.time() < deadline:
        if not hold.exists():
            return None
        if phone():  # you answered from the phone meanwhile
            return True
        time.sleep(1)
    if not hold.exists():
        return None
    idle, locked = presence()
    return locked or idle >= delay  # no input during the whole wait


# ------------------------------------------------------------------------- summary

def last_assistant_text(hook: dict) -> str:
    text = hook.get("last_assistant_message")
    if isinstance(text, str) and text.strip():
        return text.strip()
    path = hook.get("transcript_path")
    if not path:
        return ""
    # Fallback: read the transcript and take the last assistant text block(s).
    for _ in range(3):  # the transcript may still be flushing
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except OSError:
            return ""
        for line in reversed(lines):
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("type") != "assistant":
                continue
            content = (entry.get("message") or {}).get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
            if isinstance(content, list):
                parts = [c.get("text", "") for c in content if c.get("type") == "text"]
                if any(p.strip() for p in parts):
                    return "\n".join(parts).strip()
        time.sleep(0.5)
    return ""


def clean_markdown(text: str) -> str:
    text = re.sub(r"```.*?```", "[code]", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"^#+\s*", "", text, flags=re.M)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def summarize_with_claude(text: str) -> str | None:
    exe = shutil.which("claude")
    if not exe:
        return None
    prompt = ("Summarize this message from a coding assistant in 1-3 short sentences for a "
              "phone notification. Say what was done and whether it needs anything from the "
              "user. Plain text only, no preamble.\n\n---\n" + text[:20000])
    env = dict(os.environ, CLAUDE_SYNCHRO_CHILD="1")  # our own hook must not fire inside
    try:
        r = subprocess.run([exe, "-p", "--model", "haiku"], input=prompt, capture_output=True,
                           text=True, encoding="utf-8", timeout=90, env=env)
        out = r.stdout.strip()
        return out or None
    except Exception as e:
        log(f"claude summary failed: {e}")
        return None


def build_summary(hook: dict, cfg: dict) -> str:
    raw = clean_markdown(last_assistant_text(hook)) or "(Claude finished without a text reply.)"
    limit = cfg["summary_max_chars"]
    mode = cfg["summary_mode"]
    if mode == "claude" or (mode == "auto" and len(raw) > 600):
        s = summarize_with_claude(raw)
        if s:
            return truncate(s, limit)
    return truncate(raw, limit)


# ------------------------------------------------------------------------- the hook

def run_hook(rewake: bool = False, prompt_hook: bool = False) -> int:
    """Stop hook. With rewake=True it runs as a Claude Code `asyncRewake` hook:
    Claude's turn has already ended, and exiting with code 2 wakes Claude with
    the text written to stderr."""
    if os.environ.get("CLAUDE_SYNCHRO_CHILD"):
        return 0
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    try:
        hook = json.loads(raw or "{}")
    except json.JSONDecodeError:
        hook = {}
    cfg = load_config()
    if not cfg["enabled"] or not cfg["bot_token"] or not cfg["chat_id"]:
        return 0

    ensure_private_dir()
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    project_dir = str(Path(hook.get("cwd") or os.getcwd()))
    project = Path(project_dir).name
    session_id = hook.get("session_id") or ""
    session = session_id[:6]
    if not prompt_hook:
        log("the terminal-prompt hook is not installed: run `synchro.py install` again")

    # This hook's entry from the start: typing in the terminal at any point (while
    # held, summarized or sent) removes it, and the summary is dropped or deleted.
    supersede_session(session_id)
    HOLD_DIR.mkdir(parents=True, exist_ok=True)
    hold = HOLD_DIR / f"{os.getpid()}.json"
    save_json(hold, {"session_id": session_id, "pid": os.getpid(), "started": STARTED})
    try:
        tg = Telegram(cfg["bot_token"])
        loud = hold_before_send(cfg, hold, prompt_hook) if rewake else True
        if loud is None:
            log("summary dropped: answered in the terminal, or replaced by a newer one")
            return 0
        summary = build_summary(hook, cfg)  # may take a while (claude -p)
        if not hold.exists():
            log("summary dropped: answered in the terminal, or replaced by a newer one")
            return 0
        if newer_summary_exists(session_id):
            log("summary dropped: a newer one from the same session is on its way")
            return 0
        header = f"🤖 Claude finished — {project}" + (f" [{session}]" if session else "")
        footer = "\n\n↩️ Reply to give the next instruction, or tap Done."
        sent_at = time.time()
        msg, thread = send_summary(tg, cfg, f"{header}\n\n{summary}{footer}",
                                   project_dir, project, silent=not loud)
        message_id = msg["message_id"]
        log(f"sent summary for {project} (msg {message_id})")

        reply = wait_for_reply(tg, cfg, message_id, sent_at, session_id, thread,
                               hold=hold, silent=not loud)
    except Exception as e:
        log(f"hook error: {e}")
        return 0  # never break Claude Code because of a notification problem
    finally:
        hold.unlink(missing_ok=True)

    if reply is not SUPERSEDED and reply is not None and prompt_hook:
        set_channel("phone")
    if reply is SUPERSEDED:
        log("superseded by a newer summary from the same session")
        return 0
    if reply is None:
        _safe_send(tg, cfg, "⏱ No reply in time — replies to this message are no longer "
                            "picked up. Continue at the computer.", message_id, thread)
        log("timeout")
        return 0
    if reply == DONE_CB or reply.lower().strip() in cfg["stop_words"]:
        _safe_send(tg, cfg, "✅ OK, Claude is done.", message_id, thread)
        log("user ended the loop")
        return 0
    if reply == CONTINUE_CB:
        reply = "Continue with the next step."

    _safe_send(tg, cfg, "👍 Got it, Claude is working on it…", message_id, thread)
    log(f"forwarding reply: {reply[:80]!r}")
    reason = (f"{PHONE_MARK}:\n\n"
              f"{reply}\n\nCarry it out. Your final message should briefly say what you did, "
              f"since it will be sent to the user's phone.")
    if rewake:
        sys.stderr.write(reason)
        sys.stderr.flush()
        return 2  # wakes Claude with the reply
    sys.stdout.write(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
    sys.stdout.flush()
    return 0


def run_prompt_hook() -> int:
    """UserPromptSubmit hook: you typed in the terminal, so you're at the PC. This
    session's held summary is cancelled and its phone message deleted. Prints
    nothing, since its output would be added to Claude's context."""
    if os.environ.get("CLAUDE_SYNCHRO_CHILD"):
        return 0
    try:
        hook = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace") or "{}")
    except json.JSONDecodeError:
        return 0
    cfg = load_config()
    if not cfg["enabled"] or not cfg["bot_token"] or not cfg["chat_id"]:
        return 0
    if PHONE_MARK in str(hook.get("prompt", "")):
        return 0  # Claude woken by a phone reply, not you typing
    try:
        ensure_private_dir()
        set_channel("pc")
        stale = []
        for p, d in list(_session_entries(hook.get("session_id") or "")):
            p.unlink(missing_ok=True)  # ends that hold or wait
            if p.parent == PENDING_DIR and d.get("message_id"):
                stale.append(d["message_id"])
        if stale:
            tg = Telegram(cfg["bot_token"])
            for mid in stale:
                _delete_message(tg, cfg, mid)
    except Exception as e:
        log(f"prompt hook error: {e}")
    return 0


def _safe_send(tg: Telegram, cfg: dict, text: str, reply_to: int | None = None,
               thread: int | None = None) -> None:
    try:
        tg.send(cfg["chat_id"], text, reply_to=reply_to, thread=thread)
    except Exception as e:
        log(f"send failed: {e}")


# --------------------------------------------------------------------- CLI commands

def cmd_setup() -> int:
    cfg = load_config()
    print("1. In Telegram, open @BotFather, send /newbot and follow the steps.")
    print("2. Paste the bot token it gives you here.\n")
    token = input(f"Bot token{' [keep current]' if cfg['bot_token'] else ''}: ").strip() \
        or cfg["bot_token"]
    if not token:
        print("No token given.")
        return 1
    tg = Telegram(token)
    try:
        me = tg.call("getMe")
    except Exception as e:
        print(f"That token did not work: {e}")
        return 1
    code = make_pairing_code()
    print(f"\nConnected to @{me['username']}.")
    print(f"3. Open https://t.me/{me['username']} on your phone and send it this code:\n")
    print(f"      {code}\n")
    print("   Only the chat that sends this exact code is linked. Waiting…")
    # skip anything older than now
    try:
        old = tg.call("getUpdates", offset=-1, timeout=0)
        offset = old[-1]["update_id"] + 1 if old else None
    except Exception:
        offset = None
    chat_id = None
    deadline = time.time() + 300
    while time.time() < deadline and chat_id is None:
        ups = _get_updates(tg, offset, 20)
        for u in ups:
            offset = u["update_id"] + 1
            chat_id = pairing_chat(u, code)
            if chat_id is not None:
                break
    if chat_id is None:
        print("The code was not received within 5 minutes. Run setup again.")
        return 1
    if offset is not None:
        _get_updates(tg, offset, 0)  # acknowledge
        save_json(STATE_PATH, {"offset": offset})
    cfg.update(bot_token=token, chat_id=chat_id, enabled=True)
    save_json(CONFIG_PATH, cfg)
    tg.send(chat_id, "✅ claude_synchro is connected. You'll get Claude's summaries here.")
    print(f"\nSaved to {CONFIG_PATH}. Next: python \"{SCRIPT_PATH}\" install")
    return 0


def make_pairing_code() -> str:
    import secrets
    return "-".join(secrets.token_hex(2).upper() for _ in range(3))  # e.g. 3F9A-11C0-B7D2


def pairing_chat(update: dict, code: str):
    """The chat id if this update is the pairing code sent in a private chat."""
    m = update.get("message") or {}
    chat, sender = m.get("chat") or {}, m.get("from") or {}
    if chat.get("type") != "private" or sender.get("is_bot") or not sender.get("id"):
        return None
    if str(chat.get("id")) != str(sender.get("id")):
        return None
    if (m.get("text") or "").strip().upper() != code.upper():
        return None
    return chat["id"]


def hook_command(background: bool) -> str:
    py = Path(sys.executable).as_posix()
    # --prompt-hook: installed together with the UserPromptSubmit hook below
    return (f'"{py}" "{SCRIPT_PATH.as_posix()}" hook' + (" --rewake" if background else "")
            + " --prompt-hook")


def _remove_our_hooks(settings: dict) -> None:
    hooks = settings.get("hooks", {})
    for event in ("Stop", "UserPromptSubmit"):
        groups = hooks.get(event, [])
        for group in groups:
            group["hooks"] = [h for h in group.get("hooks", [])
                              if "synchro.py" not in h.get("command", "")]
        groups[:] = [g for g in groups if g.get("hooks")]
        if event in hooks and not groups:
            hooks.pop(event)
    if "hooks" in settings and not settings["hooks"]:
        settings.pop("hooks")


def cmd_install() -> int:
    settings = load_json(SETTINGS_PATH, {})
    if SETTINGS_PATH.exists():
        shutil.copy2(SETTINGS_PATH, SETTINGS_PATH.with_name("settings.json.synchro-backup"))
    cfg = load_config()
    _remove_our_hooks(settings)
    hooks = settings.setdefault("hooks", {})
    background = cfg.get("mode", "background") != "blocking"
    entry = {"type": "command", "command": hook_command(background),
             "timeout": int(cfg["wait_seconds"]) + 120}
    if background:
        entry["asyncRewake"] = True
    hooks.setdefault("Stop", []).append({"hooks": [entry]})
    # Tells the Stop hook you're at the PC; cancels the phone message you no longer need.
    prompt = f'"{Path(sys.executable).as_posix()}" "{SCRIPT_PATH.as_posix()}" prompt'
    hooks.setdefault("UserPromptSubmit", []).append(
        {"hooks": [{"type": "command", "command": prompt, "timeout": 15}]})
    save_json(SETTINGS_PATH, settings)
    print(f"Hooks installed in {SETTINGS_PATH} ({'background' if background else 'blocking'} mode)")
    print("They apply to Claude Code sessions started from now on.")
    return 0


def cmd_uninstall() -> int:
    settings = load_json(SETTINGS_PATH, {})
    _remove_our_hooks(settings)
    save_json(SETTINGS_PATH, settings)
    print("Hooks removed.")
    return 0


def cmd_toggle(on: bool) -> int:
    cfg = load_config()
    cfg["enabled"] = on
    save_json(CONFIG_PATH, cfg)
    print("claude_synchro is " + ("ON" if on else "OFF (paused)"))
    return 0


def cmd_status() -> int:
    cfg = load_config()
    settings = load_json(SETTINGS_PATH, {})
    def ours(event):
        return [h.get("command", "") for g in settings.get("hooks", {}).get(event, [])
                for h in g.get("hooks", []) if "synchro.py" in h.get("command", "")]
    stop, prompt = ours("Stop"), ours("UserPromptSubmit")
    current = bool(stop and prompt and all("--prompt-hook" in c for c in stop))
    print(f"enabled:      {cfg['enabled']}")
    print(f"bot linked:   {bool(cfg['bot_token'] and cfg['chat_id'])}")
    print(f"hook installed: {bool(stop)}" + ("" if current or not stop else
                                            "  (outdated: run `synchro.py install` again)"))
    print(f"mode:         {cfg.get('mode')}")
    print(f"wait_seconds: {cfg['wait_seconds']}")
    print(f"summary_mode: {cfg['summary_mode']}")
    print(f"config:       {CONFIG_PATH}")
    return 0


def cmd_test() -> int:
    fake = {"cwd": os.getcwd(), "session_id": "test00",
            "last_assistant_message": "This is a test from claude_synchro. "
                                      "Reply with any text, or tap Done."}
    cfg = load_config()
    if not cfg["bot_token"] or not cfg["chat_id"]:
        print("Run setup first.")
        return 1
    cfg["wait_seconds"] = 120
    save_cfg = load_config()
    try:
        save_json(CONFIG_PATH, cfg)
        sys.stdin = _StdinShim(json.dumps(fake))
        print("Sent. Reply on your phone within 2 minutes…")
        run_hook(prompt_hook=True)
        print()
    finally:
        save_json(CONFIG_PATH, save_cfg)
    return 0


class _StdinShim:
    def __init__(self, s: str):
        self.buffer = type("B", (), {"read": lambda _self: s.encode()})()


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    if cmd == "hook":
        return run_hook(rewake="--rewake" in sys.argv[2:],
                        prompt_hook="--prompt-hook" in sys.argv[2:])
    if cmd == "prompt":
        return run_prompt_hook()
    if cmd == "setup":
        return cmd_setup()
    if cmd == "install":
        return cmd_install()
    if cmd == "uninstall":
        return cmd_uninstall()
    if cmd in ("on", "off"):
        return cmd_toggle(cmd == "on")
    if cmd == "status":
        return cmd_status()
    if cmd == "test":
        return cmd_test()
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
