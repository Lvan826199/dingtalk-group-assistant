"""本机操作台（v3.0）：助手在本机起一个网页，三列看「要你判断 / 草稿待发 / 已处理」，在页面上直接处理。
- 只监听 127.0.0.1，链接带密钥（~/.qa-agent/console_token，只本人可读），同局域网别人打不开。
- 页面上的每个操作都转成和提醒群一模一样的指令（「#编号 可以发送」等）交给 agent.command 执行：
  发出、留痕、提醒群里的「✅ 已处理」都走原来那套，所以页面 / 提醒群 / 桌面通知三处天然同步。
- 只用 Python 标准库。agent.py 启动时调用 console.start(globals())。
"""
import base64
import copy
import datetime as dt
import errno
import glob
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import uuid
import urllib.request
import urllib.parse
import ipaddress
import shutil
from concurrent.futures import ThreadPoolExecutor
import projects as PROJ
import package_tools as PT
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie, CookieError

A = {}                     # agent.py 的全局变量（start 时传进来）
TOKEN = ""
CLOSED_N = 20              # 「已处理」列只显示最近 20 条（11-19 梦无矶：3 天内为主，但始终保证 20 条）
POP = {"t": 0}             # 上次把操作台弹到前面的时间
GROUP_CANDIDATES = {}      # 只接受本次进程真实搜索出的群；不信任浏览器提交的群名
GROUP_SEARCH_LOCK = threading.Lock()
ACTION_LOCKS = {}
ACTION_LOCKS_GUARD = threading.Lock()
HELP_URL = "https://lvan826199.github.io/dingtalk-group-assistant//help.html"   # 顶栏「帮助」打开的使用帮助；打包 / 预览脚本会把 https://lvan826199.github.io/dingtalk-group-assistant/ 换成实际站点地址


def mirror_notification(value, config_dir=None):
    """供独立机器人发送脚本调用：只同步网页，离线落盘，不再次发送钉钉。"""
    from pathlib import Path
    from tempfile import NamedTemporaryFile
    root = Path(config_dir) if config_dir else Path(os.environ.get("QA_AGENT_CONFIG_DIR") or Path.home() / ".qa-agent")
    payload = {**value, "notification_id": value.get("notification_id") or uuid.uuid4().hex}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        cfg = json.loads((root / "config.json").read_text(encoding="utf-8"))
        token = (root / "console_token").read_text(encoding="utf-8").strip()
        port = int(cfg.get("console_port") or 8765)
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/notifications", data=data,
                                     headers={"Content-Type": "application/json", "X-Key": token})
        with urllib.request.urlopen(req, timeout=3) as response:
            if json.loads(response.read()).get("ok"):
                return True
    except (OSError, ValueError):
        pass
    outbox = root / "notification-outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=outbox, prefix=".", delete=False) as f:
        f.write(data)
        temp = f.name
    os.replace(temp, outbox / (uuid.uuid4().hex + ".json"))
    return False


META_LABELS = ("群", "任务", "时间", "消息时间", "处理时间")
QUOTE_LABELS = "原消息|草稿|新草稿|建议回复|要发的内容|你的问题|答复|已回复"
INLINE_LABELS = "结论|当前状态|状态|进度|已核实|已完成|待处理|下一步|需要你决定|需要你做|要你做|原因|错误|背景|依据|操作|验收完成"


def notification_body(text):
    """机器人卡片排版（3.4.5 改版：一眼看懂）。只整理格式，不删事实；代码、路径和 Markdown 链接保持原样。
    - 群 / 任务 / 时间 收成卡片底部一行灰字，任务和正文重复时不再写一遍；
    - 原消息、草稿、你的问题等放进引用块，一眼分清谁说的、要发什么；
    - 结论、状态、原因等写成「**标签：** 内容」一行；「回：…」「回「…」」类操作提示前加 👉。
    再排一次结果不变（幂等）。"""
    parts = re.split(r"(```[\s\S]*?```|`[^`\n]+`|\[[^\]\n]+\]\([^\s)]+\))", str(text or ""))
    meta = []
    for index in range(0, len(parts), 2):
        value = parts[index].replace("\\r\\n", "\n").replace("\\n", "\n")
        value = re.sub(r"\r\n?", "\n", value)
        lines = []
        pending_quote = False
        for line in value.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith(("> ", "<font", "👉", "📍", "🕒", "🏷")) or re.fullmatch(r"\*\*[^*\n]{1,20}\*\*", line):
                lines.append(line); pending_quote = line.startswith("**") and line.strip("*") in QUOTE_LABELS.split("|"); continue
            m = re.match(r"^(" + "|".join(META_LABELS) + r")[：:]\s*(.*)$", line)
            if m and index == 0 and len(m.group(2)) <= 120:
                meta.append((m.group(1), m.group(2))); continue
            if re.fullmatch(r"【[^\n]{1,100}】", line):
                lines.append("**" + line[1:-1] + "**"); continue
            m = re.match(r"^(" + QUOTE_LABELS + r")[：:]\s*(.*)$", line, re.S)
            if m:
                lines.append(f"**{m.group(1)}**")
                if m.group(2):
                    who = re.match(r"^([^：:\s>*]{1,20})[：:](.+)$", m.group(2), re.S) if m.group(1) == "原消息" else None
                    lines.append(_quote(f"**{who.group(1)}**：{who.group(2).strip()}" if who else m.group(2)))
                pending_quote = not m.group(2); continue
            m = re.match(r"^(" + INLINE_LABELS + r")[：:]\s*(.*)$", line, re.S)
            if m:
                lines.append(f"**{m.group(1)}：** {m.group(2)}".rstrip()); pending_quote = False; continue
            if re.match(r"^回[：:「]", line):
                lines.append("👉 " + line); continue
            if pending_quote:
                lines.append(_quote(line)); continue
            # 很长的自然段按完整中文句子分段，保留数字、URL和原有顺序。
            if len(line) > 180 and not re.match(r"^(?:[-*>#]|\d+[.)、）])", line):
                line = re.sub(r"([。；])(?=[^\n])", r"\1\n\n", line)
            lines.append(line)
        parts[index] = "\n\n".join(lines)
        # 保护片段前后的空白不能丢，否则代码/链接会粘到相邻文本。
        if value.startswith("\n"):
            parts[index] = "\n\n" + parts[index]
        if value.endswith("\n"):
            parts[index] += "\n\n"
        if value.startswith((" ", "\t")):
            parts[index] = " " + parts[index]
        if value.endswith((" ", "\t")):
            parts[index] += " "
    body = "".join(parts).strip()
    if meta:
        # 钉钉机器人不认 <font> 颜色标签，整行会被吞掉（11-25 本人：没带时间）：改成正文第一行、带图标的纯文本
        d = dict(meta)
        line = "  ".join(x for x in (
            ("📍 " + d["群"]) if d.get("群") else "",
            ("🕒 " + (d.get("时间") or d.get("消息时间") or d.get("处理时间"))) if (d.get("时间") or d.get("消息时间") or d.get("处理时间")) else "",
            ("🏷 " + d["任务"]) if d.get("任务") and d["任务"][:20] not in body else "") if x)
        if line:
            body = line + ("\n\n" + body if body else "")
    return body


def _quote(text):
    """引用块：每行都带 >；很长的按完整中文句子分段，不截断、不删字。"""
    out = []
    for x in text.strip().splitlines():
        x = x.strip()
        if not x:
            continue
        if len(x) > 180:
            out.extend(y for y in re.split(r"(?<=[。；])(?=[^\n])", x) if y)
        else:
            out.append(x)
    return "\n\n".join("> " + x for x in out)


def _p(*parts):
    return os.path.join(A["HOME"], *parts)


def _token(new=False):
    """操作台访问密钥：~/.qa-agent/console_token，只本人可读（0600，已有文件权限放宽了也收回来）。new=True 换一个新的。"""
    path = os.path.join(os.environ.get("QA_AGENT_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".qa-agent"), "console_token")
    if not new:
        try:
            t = open(path, encoding="utf-8").read().strip()
            if len(t) >= 16:
                _chmod600(path)
                return t
        except OSError:
            pass
    t = secrets.token_urlsafe(18)
    _write_private(path, t)
    return t


def _chmod600(path):
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _write_private(path, text):
    """原子写一个只本人可读的小文件（先以 0600 建临时文件再替换，中间没有别人可读的窗口）。"""
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"            # 加随机后缀：同一进程两个线程同时写也不共用临时文件
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    _chmod600(tmp)
    os.replace(tmp, path)


TOKEN_LOCK = threading.Lock()


def reset_token():
    """「重置访问密钥」：换新密钥，旧链接（含提醒群里以前的「打开操作台」链接、收藏的链接、旧 cookie）立即失效。
    加锁：两次同时重置，内存和文件里是同一个密钥。"""
    global TOKEN
    with TOKEN_LOCK:
        TOKEN = _token(new=True)
        return TOKEN


def _closed_log(no, why, x, reply_event=None):
    rec = {"no": no, "why": why, "who": x.get("who"), "what": x.get("what"), "kind": x.get("kind"), "at": x.get("at"),
           "done": time.strftime("%m-%d %H:%M"), "ts": time.time(), "cid": x.get("cid"),
           "event": x.get("event"), "reason": x.get("reason", ""), "qa": x.get("qa", []),
           "task_key": x.get("task_key", ""), "related_events": x.get("related_events", []),
           "reply": reply_event or {}}       # 点开「已处理」看详情用
    via = _via_label(reply_event)
    if via:
        rec["via"] = via                     # 会话接入：重复处理时告诉本人「已经在 XX 处理过了」
    with A["LOCK"], open(_p("logs", "closed.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _via_label(reply_event=None):
    """这次「处理完」发生在哪：本人在原会话回复 / 操作台 / Claude、Codex 会话 / 提醒群；看不出来返回空。"""
    if reply_event:
        return "钉钉原会话"
    ev = getattr(A.get("JOB_CONTEXT"), "event", None) or {}
    mid = str(ev.get("message_id") or "")
    if mid.startswith("session-"):
        return "Claude/Codex 会话"
    if mid.startswith("console-"):
        return "操作台"
    if ev.get("conversation_id") and ev.get("conversation_id") == A["CFG"].get("notify_group"):
        return "提醒群"
    return ""


def _wrap_open_close():
    """所有「处理完」都会经过 open_close（提醒群指令、页面、本人在原会话亲自回复），在这里顺手记一笔给「已处理」列。"""
    orig = A["open_close"]

    def open_close(no, why, reply_event=None):
        x = A["_open_load"]().get(no)
        r = orig(no, why, reply_event)
        if x and r:                              # 12-10：并发关同一件事，只有真正关掉的那次记一笔
            try:
                _closed_log(no, why, _message_context(no, x)["item"], reply_event)
            except OSError:
                pass
        return r                                 # 12-03：以前丢了返回值，开着操作台时「不归我 / 已处理」都当成没找到
    A["open_close"] = open_close


def popup(no=""):
    """有新的要处理 → 用系统默认浏览器打开操作台并定位到这件事（浏览器会切到最前面）。
    同一时间只留一个操作台标签页：新打开的页面会通知旧页面自己关掉。提醒群「弹出 关」可以关掉，默认 60 秒内最多弹一次。"""
    cfg = A["CFG"]
    if not cfg.get("popup", True) or not A["in_window"]() or time.time() - POP["t"] < int(cfg.get("popup_seconds") or 60):
        return False
    POP["t"] = time.time()
    u = url() + ("&focus=" + urllib.parse.quote(no) if no else "")
    try:
        if os.name == "nt":
            os.startfile(u)                                   # noqa: S606
        elif os.uname().sysname == "Darwin":
            A["popen"](["open", u])
        else:
            A["popen"](["xdg-open", u])
        A["log"]("操作台已弹出", no)
        return True
    except Exception as ex:
        A["log"]("操作台弹出失败", repr(ex)[:120])
        return False


def _wrap_open_add():
    orig = A["open_add"]

    def open_add(e, kind, why):
        no = orig(e, kind, why)
        threading.Thread(target=popup, args=(no,), daemon=True).start()
        return no
    A["open_add"] = open_add


def _wrap_group_command():
    orig = A["group_command"]

    def group_command(text, dry=False):                                   # dry：只判断认不认（agent.looks_like_command 用），不执行
        m = re.fullmatch(r"弹出\s*(开|关|打开|关闭)", text or "")
        if m and dry:
            return True
        if m:
            on = m.group(1) in ("开", "打开")
            A["save_cfg"]("popup", on)
            A["notify"]("🖥 操作台弹出已" + ("打开" if on else "关闭"), "有新的要处理时" + ("会自动把操作台弹到最前面（60 秒内最多一次）" if on else "不再弹出，只发桌面通知和提醒群消息") + "；发「弹出 开 / 关」切换。")
            return True
        return orig(text, dry) if dry else orig(text)
    A["group_command"] = group_command


def _drafts():
    out = {}
    for f in glob.glob(_p("drafts", "*.json")):
        try:
            d = json.load(open(f, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if d.get("todo"):
            out[d["todo"]] = d
    return out


def _groups():
    return {**A["CFG"].get("groups", {}), **A["CFG"].get("readonly_groups", {})}


def _where(cid, who, groups=None):
    """卡片上的位置：群名；私聊写「私聊 · 发来的人」。"""
    g = _shown_group(cid, groups)
    return f"私聊 · {who}" if g == "私聊" and who else g


def _shown_group(cid, groups=None):
    """卡片上显示的群名：钉钉真实群名 > 配置 group_names > 部署时起的简称（11-26 本人：卡片显示的是别名）。"""
    groups = _groups() if groups is None else groups
    if not cid:
        return ""
    if cid not in groups:
        return "私聊"
    return NAMES.get(cid) or A["CFG"].get("group_names", {}).get(cid) or groups[cid]   # 不在刷新时现查钉钉（state 每几秒一次）：用会话列表查过的缓存


STALE_SEARCH_MSG = "搜索结果已过期，请重新搜索"


def _candidate(cid):
    """这次进程里搜出来、10 分钟内的群；过期返回 None。"""
    with GROUP_SEARCH_LOCK:
        c = dict(GROUP_CANDIDATES.get(cid) or {})
    return c if c and time.time() - c.get("at", 0) <= 600 else None


def _stale(cid):
    """这个群搜到过、但已经超过 10 分钟：给「请重新搜索」的说明，而不是「请先搜索」。"""
    with GROUP_SEARCH_LOCK:
        c = GROUP_CANDIDATES.get(cid)
    return bool(c) and time.time() - c.get("at", 0) > 600


def search_monitor_groups(query):
    query = str(query or "").strip()
    if not query or len(query) > 100:
        raise ValueError("请填写群名关键词，最多100字")
    r = A["run"]([A["DWS"], "chat", "+chat-search", "--query", query, "--page-all", "--page-limit", "5", "--format", "json"], timeout=60)
    try:
        data = json.loads(r.stdout)
    except (ValueError, AttributeError):
        raise ValueError(_dws_hint("群搜索没有返回有效结果，请检查钉钉登录和网络"))
    if r.returncode or not isinstance(data, dict) or data.get("failures") or not isinstance(data.get("chats"), list):
        raise ValueError(_dws_hint("群搜索失败，请检查钉钉登录、权限和网络"))
    matches = {}
    for g in data["chats"]:
        cid, name = g.get("openConversationId"), g.get("title") or g.get("name")
        if not cid or not name or cid == A["CFG"].get("notify_group"):
            continue
        matches[cid] = {"cid": cid, "name": name, "members": g.get("memberCount"), "existing": cid in _groups(), "project_name": group_project_name(name)}
    with GROUP_SEARCH_LOCK:
        now = time.time()
        for cid in list(GROUP_CANDIDATES):
            if now - GROUP_CANDIDATES[cid]["at"] > 3600:                   # 10 分钟后不能再用，1 小时内还记得（好提示「已过期」）
                GROUP_CANDIDATES.pop(cid)
        GROUP_CANDIDATES.update({cid: {**g, "at": now} for cid, g in matches.items()})
    complete = data.get("complete") is True and data.get("hasMore") is False
    return {"matches": list(matches.values()), "complete": complete,
            "msg": "" if complete else "仅列出部分结果；找不到时请使用更完整的群名搜索"}


def _when(v):
    """会话的最近消息时间 -> 可排序的数字：毫秒 / 秒时间戳或「YYYY-MM-DD HH:MM:SS」；看不懂记 0。"""
    try:
        n = float(v)
        return n / 1000 if n > 1e11 else n
    except (TypeError, ValueError):
        pass
    try:
        return time.mktime(time.strptime(str(v)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return 0


def dm_recent():
    """最近 7 天有过私聊的人（对方在钉钉里显示的名字），新的在前，最多 100 个会话里取。失败抛带中文说明的 ValueError。"""
    fmt = "%Y-%m-%d %H:%M:%S"
    now = time.time()
    args = [A["DWS"], "chat", "+recent-conversations", "--limit", "100", "--page-limit", "2",
            "--start", time.strftime(fmt, time.localtime(now - 7 * 86400)), "--end", time.strftime(fmt, time.localtime(now)), "--format", "json"]
    try:
        r = A["run"](args, timeout=60)
        data = json.loads(r.stdout)
        failed = bool(r.returncode)
    except Exception:
        raise ValueError("读取最近的私聊失败，请检查钉钉登录和网络；也可以直接输入对方的名字。")
    convs = _unwrap(data, "conversations") if isinstance(data, dict) else None
    if failed or not isinstance(convs, list):
        raise ValueError("读取最近的私聊失败，请检查钉钉登录和网络；也可以直接输入对方的名字。")
    people, seen = [], set()
    for c in sorted((c for c in convs if isinstance(c, dict)), key=lambda c: _when(c.get("latestMessageTime")), reverse=True):
        name = str(c.get("name") or "").strip()
        if c.get("type") == "direct" and name and name not in seen:
            seen.add(name)
            people.append(name)
    return {"people": people}


def _records(path):
    try:
        with open(path, encoding="utf-8") as f:
            rows = []
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
            return rows
    except OSError:
        return []


def _task_history():
    try:
        with open(A.get("COMMITMENTS_PATH") or _p("logs", "commitments.json"), encoding="utf-8") as f:
            commits = json.load(f)
    except (OSError, ValueError):
        commits = {}
    return _records(A["AUDIT"]), _records(_p("logs", "closed.jsonl")), commits


def _message_context(no, item, history=None):
    """按原消息和会话关联历史；回复与执行进度分别返回，不能凭短编号串到别的消息。"""
    audits, closed, commits = history if history is not None else _task_history()
    x = dict(item)
    ev = dict(x.get("event") or {})
    mid, cid = ev.get("message_id"), x.get("cid") or ev.get("conversation_id")
    previous = [r for r in closed if r.get("no") == no and r.get("cid") == cid
                and mid and (r.get("event") or {}).get("message_id") == mid]
    audit = next((r for r in reversed(audits) if r.get("编号") == no and mid
                  and (r.get("原消息") or {}).get("消息ID") == mid
                  and (not r.get("群") or r.get("群") == _groups().get(cid))), {})
    source = (previous[0].get("event") or {}) if previous else {}
    if source:
        ev.update(source)
    original = audit.get("原消息") or {}
    if original.get("内容"):
        ev["content"] = original["内容"]
        ev["sender"] = original.get("谁") or ev.get("sender")
    x.update(event=ev, what=str(ev.get("content") or x.get("what") or "")[:60])
    commitment = commits.get(x.get("task_key")) or {}
    if mid and (not commitment or mid not in commitment.get("original_message_ids", [])):
        commitment = next((c for c in commits.values() if mid in c.get("original_message_ids", [])
                           and cid in c.get("conversation_ids", [])), {})
    if commitment:
        x["task_key"] = commitment.get("task_key", x.get("task_key", ""))
    reply = next((r.get("reply") for r in reversed(previous) if (r.get("reply") or {}).get("content")), {}) or {}
    sent = audit.get("发出内容") or reply.get("content", "")
    return {"item": x, "audit": audit, "sent": sent,
            "sent_at": audit.get("发出时间") or reply.get("create_time", ""),
            "reply_status": "已回复" if sent else "尚无回复记录", "commitment": commitment}


def _proj_of(cid):
    """会话属于哪个项目：私聊、没归属的会话都是「个人」。"""
    return PROJ.project_of(A["CFG"], cid) if cid else PROJ.PERSONAL


def _proj_name(pid):
    return PROJ.project_info(A["CFG"], A["HOME"], pid).get("name") or "个人"


def _multi_project():
    """配置里有 2 个以上项目才显示项目标签栏（3.5 升级后只有一个默认项目，界面不变）。"""
    return len(A["CFG"].get("projects") or {}) >= 2


PALETTE_N = 8              # 页面里 .pc0 … .pc7 八种颜色


def _color_index(p, pos):
    """项目颜色序号：配置里有 color（0～7 的整数）就用它，否则按项目在配置里的先后顺序轮流取。"""
    c = (p or {}).get("color")
    return c if isinstance(c, int) and not isinstance(c, bool) and 0 <= c < PALETTE_N else pos % PALETTE_N


def _project_color(pid):
    """某个项目的颜色序号；个人 / 不存在的项目没有颜色（None，页面里用中性灰）。"""
    projects = A["CFG"].get("projects") or {}
    if pid not in projects:
        return None
    return _color_index(projects[pid], list(projects).index(pid))


def _free_color(projects):
    """新项目用的颜色：别的项目没用过的最小序号；8 种都用过就取用得最少的那个。"""
    used = [_color_index(p, i) for i, p in enumerate(projects.values())]
    for i in range(PALETTE_N):
        if i not in used:
            return i
    return min(range(PALETTE_N), key=lambda i: (used.count(i), i))


def _tag_project(row, cid, event=None):
    pid = A["event_project"]({**(event or {}), "conversation_id": cid}) if event and event.get("_pid") else _proj_of(cid)
    row["project"], row["project_name"], row["project_color"] = pid, _proj_name(pid), _project_color(pid)
    return row


def _project_list(counts):
    rows = [{"id": pid, "name": p.get("name") or pid, "count": counts.get(pid, 0), "color": _project_color(pid)} for pid, p in (A["CFG"].get("projects") or {}).items()
            if counts.get(pid) or not is_placeholder_project(p)]                    # 没群、没事项的自动建空项目不进标签栏
    rows.append({"id": PROJ.PERSONAL, "name": "个人", "count": counts.get(PROJ.PERSONAL, 0), "color": None})
    return rows


def _save_cfg_keys(updates, remove=()):
    """把几个配置项原子写回 config.json（其余字段不动），并同步内存里的 CFG；remove 里的键从配置里删掉。
    updates 也可以是函数 f(最新配置的深拷贝) -> 要写的键：在锁里基于磁盘上的最新值改（12-02 审查：先读整份 projects、
    改完整体覆盖，会把别的线程 / 请求同时保存的改动冲掉）。函数里抛 ValueError 就什么都不写。返回实际写入的 updates。"""
    from package_runtime import atomic_write
    with A["LOCK"]:
        with open(A["CFG_PATH"], encoding="utf-8-sig") as f:
            stored = json.load(f)
        if callable(updates):
            updates = updates(copy.deepcopy({**A["CFG"], **stored})) or {}
        stored.update(updates)
        for k in remove:
            stored.pop(k, None)
        atomic_write(A["CFG_PATH"], json.dumps(stored, ensure_ascii=False, indent=1).encode("utf-8"), mode=0o600)
        A["CFG"].update(updates)
        for k in remove:
            A["CFG"].pop(k, None)
    return updates


def _update_projects(fn):
    """在锁里拿最新的 projects（深拷贝）交给 fn 原地修改，再整体写回；fn 的返回值原样返回。"""
    out = {}

    def f(cur):
        projects = cur.get("projects") or {}
        out["r"] = fn(projects)
        return {"projects": projects}
    _save_cfg_keys(f)
    return out.get("r")


def _mask_tail(text, n=4):
    text = str(text or "")
    return ("*" * 6 + text[-n:]) if text else ""


def projects_view():
    """设置页用：并行数 + 每个项目的群、目录、机器人（secret 只回显末 4 位，webhook 只回显末 6 位）。"""
    cfg, groups = A["CFG"], _groups()
    out = []
    for pid, p in (cfg.get("projects") or {}).items():
        out.append({"id": pid, "name": p.get("name") or pid, "dir": p.get("dir", ""), "color": _project_color(pid),
                    "groups": [{"cid": c, "name": _shown_group(c, groups) or c} for c in p.get("groups", [])],
                    "webhook_set": bool(p.get("webhook")), "webhook_tail": _mask_tail(p.get("webhook"), 6),
                    "secret_set": bool(p.get("secret")), "secret_tail": _mask_tail(p.get("secret")),
                    "mute": _clean_mute(p.get("mute"), strict=False), "code_dirs": PROJ.code_dirs(cfg, pid),
                    "dir_missing": bool(p.get("dir")) and not os.path.isdir(p["dir"])})
    unassigned = [{"cid": c, "name": _shown_group(c, groups) or c} for c in groups if _proj_of(c) == PROJ.PERSONAL]
    return {"max_parallel": PROJ.parallel_limit(cfg), "multi": _multi_project(), "projects": out, "personal_groups": unassigned,
            "personal_mute": _clean_mute(cfg.get("mute"), strict=False), "packages": PT.list_project_packages(),
            "personal_code_dirs": PROJ.code_dirs(cfg, PROJ.PERSONAL), "dir_suggestions": dir_suggestions()}


MUTE_KINDS = ("draft", "ask", "overdue", "done", "auto")   # 钉钉提醒可以单独关掉的类型；出错提醒、本人指令回复、日报不在其中，永远会发


def _clean_mute(kinds, strict=True):
    """提醒类型列表 -> 去重并按固定顺序排好的列表。strict：不是列表或有不认识的类型就报错；否则（读配置时）悄悄忽略不认识的。"""
    if kinds is None:
        kinds = []
    if not isinstance(kinds, list) or (strict and any(not isinstance(k, str) or k not in MUTE_KINDS for k in kinds)):
        raise ValueError("提醒类型不对，只能是：" + "、".join(MUTE_KINDS))
    return [k for k in MUTE_KINDS if k in kinds]


def set_project_mute(pid, kinds):
    """关掉某个项目（或「个人」= personal，存顶层 mute）的几类钉钉提醒；仍会出现在操作台里。"""
    kinds = _clean_mute(kinds)
    if pid == PROJ.PERSONAL:
        _save_cfg_keys({"mute": kinds} if kinds else {}, remove=() if kinds else ("mute",))
        return kinds
    def f(projects):
        if pid not in projects:
            raise ValueError("没有这个项目")
        if kinds:
            projects[pid]["mute"] = kinds
        else:
            projects[pid].pop("mute", None)
    _update_projects(f)
    return kinds


def set_parallel(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        raise ValueError("同时处理的项目数请选 1～5")
    n = PROJ.parallel_limit({"max_parallel_projects": n})        # 越界夹到 1～5
    _save_cfg_keys({"max_parallel_projects": n})
    return n


PEOPLE_TEMPLATE = {"说明": "本项目的人员表：姓名、角色、负责的事；助手判断「是不是归本人」时参考。", "人员": [{"姓名": "", "角色": "", "负责": ""}]}


def create_project(name, package_dir=None, ignore_pids=(), info=None):
    """新建项目：登记 + 建目录 projects/<id>/，空 memory/。给了 package_dir 就导入那份项目资料（手册 / 人员表 / project.json 合并）；
    没给就用空白模板包（只有填写说明的项目手册）。不复制本人手册：提示词里本人手册和项目手册是叠加的，复制一份会重复，
    还会把别的项目的规则带进新项目。包里没有的文件用最简模板补。"""
    name = re.sub(r"\s+", " ", str(name or "")).strip()
    if not name and package_dir:                # 导入现成资料没填名字：用 project.json 里的项目名
        try:
            j = json.load(open(os.path.join(package_dir, "project.json"), encoding="utf-8-sig"))
            name = re.sub(r"\s+", " ", str(j.get("name") or "")).strip() if isinstance(j, dict) else ""
        except (OSError, ValueError):
            name = ""
    if not name or len(name) > 40:
        raise ValueError("请填写项目名称（40 字以内）")
    names = {p.get("name") for k, p in (A["CFG"].get("projects") or {}).items() if k not in ignore_pids}
    base, n = name, 2
    while name in names:                       # 重名自动加后缀：名字 -> 名字（2）；目录 id 由 projects 模块另外去重
        name, n = f"{base}（{n}）", n + 1
    color = _free_color({k: v for k, v in (A["CFG"].get("projects") or {}).items() if k not in ignore_pids})
    cfg, pid = PROJ.new_project(A["CFG"], A["HOME"], name)
    cfg["projects"][pid]["color"] = color
    info = info if info is not None else {}
    plain = PROJ._slug(name, set(A["CFG"].get("projects") or {}))
    if plain != pid and os.path.exists(os.path.join(A["HOME"], "projects", plain)):
        info["note"] = f"文件夹 projects/{plain} 已经存在（可能是之前删掉的同名项目，里面的文件没动），这次用了新文件夹 projects/{pid}"
    blank = os.path.join(PT.ROOT, "packages", PT.BLANK_PACKAGE)
    if not package_dir and os.path.isdir(blank):
        package_dir = blank
    root = cfg["projects"][pid]["dir"]
    existed = os.path.exists(root)
    try:
        if package_dir:
            cfg, info["skipped"] = PT.apply_project_package(A["HOME"], cfg, pid, package_dir)
        p = cfg["projects"][pid]
        os.makedirs(p["memory"], exist_ok=True)
        if not os.path.exists(p["handbook"]):
            open(p["handbook"], "w", encoding="utf-8").write(f"# {name} 项目工作手册\n\n（这里写这个项目的规则：项目简介、群分工、单号写法、什么事找谁、不能做的事。）\n")
        if not os.path.exists(p["people"]):
            open(p["people"], "w", encoding="utf-8").write(json.dumps(PEOPLE_TEMPLATE, ensure_ascii=False, indent=1))
    except BaseException:
        if not existed:                        # 资料包坏了等：不留半成品目录（12-02）
            shutil.rmtree(root, ignore_errors=True)
        raise
    entry = cfg["projects"][pid]

    def f(projects):
        if pid in projects:                    # 别的请求刚好建了同 id 的项目：不覆盖
            raise ValueError("项目正在被同时创建，请刷新后再试")
        projects[pid] = entry
    _update_projects(f)
    return pid


def _create_msg(info):
    parts = ["已新建项目"]
    if info.get("note"):
        parts.append(info["note"])
    if info.get("skipped"):
        parts.append("已存在、未覆盖：" + "、".join(info["skipped"]))
    return "；".join(parts)


def import_project_package(pid, package=None, local_dir=None):
    """给已有项目导入项目资料：已存在的文件不覆盖，返回跳过的文件名；项目不存在抛 ValueError（接口回 400）。"""
    if pid not in (A["CFG"].get("projects") or {}):
        raise ValueError(f"项目不存在：{pid}")
    cfg, skipped = PT.apply_project_package(A["HOME"], A["CFG"], pid, PT.resolve_package_dir(package, local_dir))
    merged = cfg["projects"][pid]

    def f(projects):                           # 只补 project.json 合并进来的字段（最新值里已有的不覆盖），别的字段用最新的
        if pid not in projects:
            raise ValueError(f"项目不存在：{pid}")
        for k in PT.MERGE_FIELDS:
            if k in merged and PT._empty(projects[pid].get(k)):
                projects[pid][k] = merged[k]
    _update_projects(f)
    return skipped


def rename_project(pid, name):
    name = re.sub(r"\s+", " ", str(name or "")).strip()

    def f(projects):
        if pid not in projects:
            raise ValueError("没有这个项目")
        if not name or len(name) > 40:
            raise ValueError("请填写项目名（40 字以内）")
        if any(k != pid and v.get("name") == name for k, v in projects.items()):
            raise ValueError("已有同名项目")
        projects[pid]["name"] = name
    _update_projects(f)


def assign_group(cid, pid, join=False):
    """把群改挂到某个项目；pid 为 personal 表示不归任何项目。join=True（安装向导）：加入这个项目，别的项目里的保留（4.1 共用群）。"""
    if cid not in _groups():
        raise ValueError("没有这个监听群")
    def f(cur):
        if pid != PROJ.PERSONAL and pid not in (cur.get("projects") or {}):
            raise ValueError("没有这个项目")
        return {"projects": PROJ.assign_group(cur, cid, pid, join=join)["projects"]}
    _save_cfg_keys(f)


def _check_robot(webhook, secret, dingtalk=True):
    """机器人地址和加签密钥的通俗校验（项目机器人和提醒机器人共用）；返回去掉首尾空白的两项。
    地址必须是钉钉机器人的 ROBOT_PREFIX 开头（12-02：项目机器人原来不校验域名，提醒内容可能发到任意网站）。"""
    webhook, secret = str(webhook or "").strip(), str(secret or "").strip()
    if not webhook.startswith("https://"):
        raise ValueError("机器人地址要以 https:// 开头（在钉钉群的机器人设置里复制 Webhook 地址）")
    if dingtalk and not webhook.startswith(ROBOT_PREFIX + "?"):
        raise ValueError("机器人地址要以 " + ROBOT_PREFIX + " 开头（在钉钉群的机器人设置里复制 Webhook 地址）")
    if not secret:
        raise ValueError("请同时填写加签密钥（机器人安全设置里「加签」那一串，SEC 开头）")
    return webhook, secret


PROJECT_BOT_TEST_TITLE = "项目提醒机器人已接通"


def _robot_test(webhook, secret, title, text):
    """直接用给定的地址和加签密钥发一条测试提醒（不经过 notify，不回落到别的机器人）。发成功返回 True。"""
    ts = str(int(time.time() * 1000))
    sign = base64.b64encode(hmac.new(secret.encode(), f"{ts}\n{secret}".encode(), hashlib.sha256).digest()).decode()
    url = f"{webhook}&timestamp={ts}&sign={urllib.parse.quote_plus(sign)}"
    body = {"msgtype": "markdown", "markdown": {"title": title, "text": f"### {title}\n\n{text}"}}
    if callable(A.get("remember_notified")):          # 先记标题：监听收到这张卡片时认得是自己发的
        A["remember_notified"](title)
    try:
        req = urllib.request.Request(url, json.dumps(body).encode("utf-8"), {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15, context=A.get("SSLCTX")) as r:
            return json.loads(r.read().decode()).get("errcode") == 0
    except Exception as ex:
        A["log"]("机器人测试提醒没发出去", type(ex).__name__)
        return False


def set_project_bot(pid, webhook="", secret="", clear=False):
    """填 / 清项目机器人。secret 留空 = 沿用已存的；清除时两项一起删，回到用全局提醒机器人。
    填的时候先用新地址发一条测试提醒，发不出去就不保存（12-02）。"""
    if clear:
        def f(projects):
            if pid not in projects:
                raise ValueError("没有这个项目")
            projects[pid].pop("webhook", None); projects[pid].pop("secret", None)
        return _update_projects(f)
    p = (A["CFG"].get("projects") or {}).get(pid)
    if not p:
        raise ValueError("没有这个项目")
    w, k = _check_robot(webhook, secret or p.get("secret", ""))
    with ROBOT_LOCK:
        if not _robot_test(w, k, PROJECT_BOT_TEST_TITLE, f"项目「{p.get('name') or pid}」的提醒以后会发到这个群。"):
            raise ValueError("测试提醒没发出去，请核对机器人地址和加签密钥；这次没有保存")

        def g(projects):
            if pid not in projects:
                raise ValueError("没有这个项目")
            projects[pid]["webhook"], projects[pid]["secret"] = w, k
        _update_projects(g)


def is_placeholder_project(p):
    """3.5 升级时自动建的空项目：带 migrated_from、没有任何群。向导里不当作可选项目。"""
    return bool(p.get("migrated_from")) and not (p.get("groups") or [])


def delete_project(pid):
    """删除项目：只从配置里去掉，不动任何文件。默认项目、还有群的项目拒绝。"""
    def f(projects):
        if pid not in projects:
            raise ValueError("没有这个项目")
        name = projects[pid].get("name") or pid
        if pid == "default":
            raise ValueError(f"「{name}」是默认项目，不能删除")
        n = len(projects[pid].get("groups") or [])
        if n:
            raise ValueError(f"「{name}」下还有 {n} 个群，请先把这些群改挂到别的项目（或个人），再删除项目")
        del projects[pid]
        return name
    return _update_projects(f)


# ---------- 项目规则 / 人员表：页面内查看和编辑 ----------
PEOPLE_KEYS = ("姓名", "角色", "负责", "钉钉名")
HANDBOOK_MAX = 200000


def _proj_or_raise(pid):
    p = (A["CFG"].get("projects") or {}).get(pid)
    if not p:
        raise ValueError(f"项目不存在：{pid}")
    return p


def _people_path(p):
    return p.get("people") or os.path.join(p.get("dir") or A["HOME"], "people.json")


def _read_text(path):
    try:
        return open(path, encoding="utf-8").read()
    except FileNotFoundError:
        return ""


def project_file(pid, kind):
    p = _proj_or_raise(pid)
    name = p.get("name") or pid
    if kind == "handbook":
        return {"kind": kind, "name": name, "text": _read_text(p.get("handbook") or os.path.join(A["HOME"], "工作手册.md"))}
    if kind == "people":
        rows, note = [], ""
        raw = _read_text(_people_path(p))
        if raw.strip():
            try:
                data = json.loads(raw)
            except ValueError:
                raise ValueError("人员表文件格式不对，请先检查文件内容")
            if isinstance(data, dict):
                note = str(data.get("说明") or "")
            items = (data.get("人员") if isinstance(data, dict) else data) or []
            rows = [{k: str((r or {}).get(k) or "") for k in PEOPLE_KEYS} for r in items if isinstance(r, dict)]
        if not any("示例" in r.get("姓名", "") for r in rows):                 # 示例行已经没了，说明里那句「下面两行是示例」就不再显示
            note = re.sub(r"下面[^。]*示例[^。]*。", "", note).strip()
        return {"kind": kind, "name": name, "rows": rows, "note": note}
    raise ValueError("不认识的文件类型")


def _write_with_backup(path, data):
    from package_runtime import atomic_write
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    bak = path + ".bak"
    if os.path.exists(path) and not os.path.exists(bak):
        atomic_write(bak, open(path, "rb").read())
    atomic_write(path, data)


def save_project_file(body):
    pid, kind = str(body.get("id") or ""), body.get("kind")
    p = _proj_or_raise(pid)
    if kind == "handbook":
        text = body.get("text")
        if not isinstance(text, str):
            raise ValueError("规则内容格式不对")
        if len(text) > HANDBOOK_MAX:
            raise ValueError(f"规则太长了（最多 {HANDBOOK_MAX} 字）")
        mine = os.path.join(A["HOME"], "工作手册.md")
        path = p.get("handbook") or mine
        _write_with_backup(path, text.encode("utf-8"))
        if os.path.abspath(path) == os.path.abspath(mine):
            A["HANDBOOK"] = text                       # 本人手册在启动时读入内存，这里同步，提示词马上用新的
        return
    if kind == "people":
        rows = body.get("rows")
        if not isinstance(rows, list) or len(rows) > 500 or not all(isinstance(r, dict) for r in rows):
            raise ValueError("人员表格式不对（最多 500 行）")
        clean = []
        for r in rows:
            item = {k: str(r.get(k) or "").strip() for k in PEOPLE_KEYS}
            if any(len(v) > 200 for v in item.values()):
                raise ValueError("有一格内容太长了（每格最多 200 字）")
            if item["姓名"]:
                clean.append(item)
        _write_people(pid, p, clean)
        return
    raise ValueError("不认识的文件类型")


PEOPLE_LOCK = threading.Lock()


def _write_people(pid, p, clean):
    """把人员行写进项目的人员表（保留文件里的「说明」等其他字段，首次覆盖留 .bak）；项目还没登记人员表路径就补上。"""
    with PEOPLE_LOCK:
        path = _people_path(p)
        try:
            data = json.loads(_read_text(path) or "{}")
            old = data if isinstance(data, dict) else {}
        except ValueError:
            old = {}
        out = {k: v for k, v in old.items() if k != "人员"}
        out["人员"] = clean
        _write_with_backup(path, json.dumps(out, ensure_ascii=False, indent=1).encode("utf-8"))
    if not p.get("people"):
        def f(projects):                       # 只补 people 这一个键，其余用锁里读到的最新值（12-02：后台线程拿旧快照整体覆盖）
            if pid in projects and not projects[pid].get("people"):
                projects[pid]["people"] = path
        _update_projects(f)


def _real_people(rows):
    """人员表里真正有用的行：有姓名、且不是「示例」行。"""
    return [r for r in rows if str(r.get("姓名") or "").strip() and "示例" not in str(r.get("姓名"))]


def _unwrap(data, key):
    """钉钉命令的返回有时包在 data / result 里：往里找 key，找不到返回 None。"""
    if isinstance(data, dict):
        if key in data:
            return data[key]
        for w in ("data", "result"):
            if isinstance(data.get(w), (dict, list)):
                v = _unwrap(data[w], key) if isinstance(data[w], dict) else None
                if v is not None:
                    return v
    return None


def _dws_json(args, timeout=20):
    """跑一条钉钉命令并解析 JSON；失败、超时、不是 JSON 都返回 None，不抛错。"""
    try:
        r = A["run"](args, timeout=timeout)
        if getattr(r, "returncode", 1):
            return None
        return json.loads(r.stdout)
    except Exception:
        return None


MEMBERS_MAX = 150
LOOKUP_WORKERS = 6


def _org_models(data):
    """通讯录批量查询的返回 -> orgEmployeeModel 列表（可能是列表，也可能包在 result / data 里，或只有一个）。"""
    if isinstance(data, dict):
        if isinstance(data.get("orgEmployeeModel"), dict):
            return [data["orgEmployeeModel"]]
        for w in ("result", "data"):
            if isinstance(data.get(w), (list, dict)):
                got = _org_models(data[w])
                if got:
                    return got
        return []
    out = []
    for x in data if isinstance(data, list) else []:
        m = x.get("orgEmployeeModel") if isinstance(x, dict) else None
        if isinstance(m, dict):
            out.append(m)
        elif isinstance(x, dict) and x.get("orgUserId"):
            out.append(x)
    return out


def _title_of(m):
    """从通讯录资料里取（角色, 来源）：职位 > 部门 > 空。"""
    t = str(m.get("orgTitle") or "").strip()
    if not t:
        t = next((str(x.get("title")).strip() for x in (m.get("positions") or []) if isinstance(x, dict) and str(x.get("title") or "").strip()), "")
    if t:
        return t, "职位"
    d = next((str(x.get("deptName")).strip() for x in (m.get("depts") or []) if isinstance(x, dict) and str(x.get("deptName") or "").strip()), "")
    return (d, "部门") if d else ("", "")


def _lookup_titles(open_ids):
    """查一批人的职位 / 部门，尽力而为：{openDingtalkId: (角色, 来源)}，查不到的不在结果里。

    备用方案（按顺序）：
      1. dws contact user get-by-open-dingtalk-id --id <openDingtalkId> -> {"success":true,"user_id":"…"}；
         再按 20 个一批 dws contact user get --ids id1,id2,… -> 列表（可能在 result / data 下），
         每项 {"orgEmployeeModel": {"orgUserId","orgUserName","orgTitle","positions":[{"title"}],"depts":[{"deptName","deptPathName"}]}}。
         角色 = orgTitle，没有就取第一个非空的 positions[].title，来源记「职位」。
      2. 没有职位：角色 = 第一个 depts[].deptName，来源记「部门」（本公司职位字段多半是空的，但部门能读到，如「测试部」）。
      3. 两样都没有，或任何一步失败 / 超时：角色留空，来源留空，整个接口退化成「只填姓名」，不报错。
    每人一次查 user_id（最多 6 个线程并行，单次最长 20 秒）。"""
    open_ids = list(dict.fromkeys(i for i in open_ids if i))
    if not open_ids:
        return {}
    def uid(oid):
        d = _dws_json([A["DWS"], "contact", "user", "get-by-open-dingtalk-id", "--id", oid, "--format", "json"])
        v = _unwrap(d, "user_id") if isinstance(d, dict) else None
        return oid, (str(v) if v else "")
    with ThreadPoolExecutor(max_workers=LOOKUP_WORKERS) as pool:
        by_uid = {u: oid for oid, u in pool.map(uid, open_ids) if u}
        ids = list(by_uid)
        chunks = [ids[i:i + 20] for i in range(0, len(ids), 20)]
        def batch(chunk):
            return _org_models(_dws_json([A["DWS"], "contact", "user", "get", "--ids", ",".join(chunk), "--format", "json"]))
        out = {}
        for models in pool.map(batch, chunks):
            for m in models:
                oid = by_uid.get(str(m.get("orgUserId") or ""))
                if oid:
                    out[oid] = _title_of(m)
    return out


def _group_users(cid):
    d = _dws_json([A["DWS"], "chat", "+chat-members-list", "--conversation-id", cid, "--member-types", "user", "--format", "json"], timeout=60)
    if d is None:
        return None
    users = _unwrap(d, "users")
    return [u for u in users if isinstance(u, dict)] if isinstance(users, list) else []


def project_members(pid):
    """读项目所有群的成员，和项目现有的人员表合并（不写盘）。返回 {rows, added, note[, no_groups]}。

    现有行原样保留；成员的姓名 / 昵称 / 群昵称和某行的姓名或钉钉名相同就算已在表里。新成员追加在后面，
    带 _new=True 和 _from（职位 / 部门 / 空），角色按 _lookup_titles 的备用方案尽力填。本人不加；最多读 150 人。"""
    p = _proj_or_raise(pid)
    rows = project_file(pid, "people")["rows"]
    cids = list(p.get("groups") or [])
    if not cids:
        return {"rows": rows, "added": 0, "note": "这个项目还没有群，先在上面把群分到这个项目。", "no_groups": True}
    with ThreadPoolExecutor(max_workers=LOOKUP_WORKERS) as pool:
        lists = list(pool.map(_group_users, cids))
    if all(x is None for x in lists):
        raise ValueError("读取群成员失败，请检查钉钉登录和网络后再试；也可以先手动加人。")
    me = str(A["CFG"].get("my_name") or "").strip()
    seen, members, capped = set(), [], False
    for users in lists:
        for u in users or []:
            names = {str(u.get(k) or "").strip() for k in ("name", "nick", "memberGroupNick")} - {""}
            name = str(u.get("name") or u.get("nick") or u.get("memberGroupNick") or "").strip()
            key = str(u.get("openDingtalkId") or "") or name
            if not name or key in seen or (me and me in names):
                continue
            if len(members) >= MEMBERS_MAX:
                capped = True
                continue
            seen.add(key)
            members.append((key, name, names, u))
    have = {str(r.get(k) or "").strip() for r in _real_people(rows) for k in ("姓名", "钉钉名")} - {""}      # 「示例」行不算已在表里
    fresh = [m for m in members if not (m[2] & have)]
    titles = _lookup_titles([str(m[3].get("openDingtalkId") or "") for m in fresh])
    new = []
    for key, name, names, u in fresh:
        role, src = titles.get(str(u.get("openDingtalkId") or ""), ("", ""))
        alias = next((str(u.get(k)).strip() for k in ("memberGroupNick", "nick") if str(u.get(k) or "").strip() and str(u.get(k)).strip() != name), "")
        new.append({"姓名": name, "角色": role, "负责": "", "钉钉名": alias, "_new": True, "_from": src})
    notes = []
    if capped:
        notes.append(f"成员太多，只读取了前 {MEMBERS_MAX} 位。")
    if new and not any(x["_from"] for x in new):
        notes.append("没能读到大家的职位或部门，只填了姓名。")
    return {"rows": rows + new, "added": len(new), "note": "".join(notes)}


LAST_AUTOLOAD = {"thread": None}


def _autoload_people(pid):
    """向导选完群后在后台读群成员写进人员表。人员表已有真实人员（非示例）就一行也不动；出错只记日志。"""
    try:
        p = _proj_or_raise(pid)
        if _real_people(project_file(pid, "people")["rows"]):
            return
        new = [r for r in project_members(pid)["rows"] if r.get("_new")]
        if not new:
            return
        with PEOPLE_LOCK:
            if _real_people(project_file(pid, "people")["rows"]):          # 读成员期间本人已经填了：不覆盖
                return
        _write_people(pid, p, [{k: str(r.get(k) or "").strip() for k in PEOPLE_KEYS} for r in new])
    except Exception as ex:
        try:
            A["log"]("向导后台读群成员失败", repr(ex)[:120])
        except Exception:
            pass


def _spawn_people_autoload(pid):
    t = threading.Thread(target=_autoload_people, args=(pid,), daemon=True)
    LAST_AUTOLOAD["thread"] = t
    t.start()
    return t


def projects_action(body):
    act = body.get("action")
    if act == "parallel":
        return {"max_parallel": set_parallel(body.get("value"))}
    if act == "create":
        pkg, ldir = body.get("package"), body.get("local_dir")
        info = {}
        pid = create_project(body.get("name"), PT.resolve_package_dir(pkg, ldir) if (pkg or ldir) else None, info=info)
        return {"id": pid, "skipped": info.get("skipped") or [], "msg": _create_msg(info)}
    if act == "import_package":
        skipped = import_project_package(str(body.get("id") or ""), body.get("package"), body.get("local_dir"))
        return {"skipped": skipped, "msg": "已导入项目资料" + ("；已存在、未覆盖：" + "、".join(skipped) if skipped else "")}
    if act == "rename":
        rename_project(str(body.get("id") or ""), body.get("name")); return {}
    if act == "delete":
        name = delete_project(str(body.get("id") or "")); return {"msg": f"已删除项目「{name}」（项目文件夹里的文件没有动）"}
    if act == "assign":
        assign_group(str(body.get("cid") or ""), str(body.get("project") or "")); return {}
    if act == "bot":
        set_project_bot(str(body.get("id") or ""), body.get("webhook"), body.get("secret"), bool(body.get("clear"))); return {}
    if act == "mute":
        kinds = set_project_mute(str(body.get("id") or ""), body.get("mute")); return {"mute": kinds, "msg": "已保存提醒设置"}
    if act == "save_file":
        save_project_file(body); return {}
    if act == "regen_dir":
        name = regen_project_dir(str(body.get("id") or "")); return {"msg": f"已为「{name}」重新生成空白的项目资料（规则和人员表请重新填写）"}
    if act in ("add_dir", "accept_dir"):
        got = []
        path = bind_folder(str(body.get("id") or ""), body.get("path"), body.get("replace") is True, adopted=got)
        return {"msg": "已绑定文件夹：" + path + ("；已用上文件夹里的 " + "、".join(got) if got else ""), "adopted": got}
    if act == "approval_hook":
        return {"msg": set_approval_hook(body.get("on") is True), "hookup": hookup_status()}
    if act == "hookup_connect":
        return {"msg": hookup_connect(), "hookup": hookup_status()}
    if act == "remove_dir":
        unbind_folder(str(body.get("id") or ""), body.get("path")); return {"msg": "已移除文件夹（文件夹本身没有动）"}
    if act == "dismiss_dir":
        dismiss_suggestion(str(body.get("id") or ""), body.get("path")); return {"msg": "已忽略这条建议"}
    raise ValueError("不认识的项目操作")


# ---------- 安装向导（4.0）：岗位 -> 项目 -> 群 ----------
NON_PROJECT_NOTE = "该类岗位规则包另行提供"      # 旧的「非项目类岗位」勾选（现在由「职能」岗位族代替）；旧配置和旧请求仍然认
# 已从通用岗位包拿掉、但老配置的 role_packages 里可能还存着的岗位 id：继续认，不报错，原样保留
LEGACY_ROLES = PT.LEGACY_ROLES      # 定义在 package_tools（bootstrap_memory 也要用）


def _legacy_roles(ids, known):
    """已存的岗位 id 里，岗位包里已经没有的：[{id, name}]。有记录的用记录里的名字，没有就显示 id。"""
    return [{"id": i, "name": (LEGACY_ROLES.get(i) or {}).get("detail", {}).get("名称") or i} for i in ids if i not in known]
WIZARD_MARK = ("<!-- 安装向导：岗位 -->", "<!-- /安装向导：岗位 -->")


def wizard_needed():
    """首次没配置才弹：没确认职责范围、没有监听群、也没走过向导。3.5 老配置（已确认或已有群）不弹。"""
    cfg = A["CFG"]
    if cfg.get("scope_confirmed") or cfg.get("wizard_done"):
        return False
    return not (cfg.get("groups") or cfg.get("readonly_groups"))


def _robot_ok():
    cfg = A["CFG"]
    return bool(cfg.get("webhook") and cfg.get("secret"))


def _notify_name():
    """提醒群显示名：钉钉真实群名缓存 > group_names > 绑定时记的名字 > 「提醒群」。"""
    cfg = A["CFG"]
    cid = cfg.get("notify_group")
    if not cid:
        return ""
    return NAMES.get(cid) or (cfg.get("group_names") or {}).get(cid) or cfg.get("notify_group_name") or "提醒群"


FUNCTION_FAMILY = "职能"      # 岗位族名以此开头的是职能岗位（行政 / 财务 / 人事 / 法务）：不属于任何项目，向导选群时默认归「个人」


def _function_ids(packs=None):
    return {r["id"] for f in (packs if packs is not None else PT.list_role_packages()) if str(f["family"]).startswith(FUNCTION_FAMILY) for r in f["roles"]}


def _has_real_project():
    return any(not is_placeholder_project(p) for p in (A["CFG"].get("projects") or {}).values())


def setup_status():
    """还有哪些没设置（给顶栏红点、横幅和向导用）。向导 3 步：1 岗位、2 选群（每个群同时定项目）、3 提醒群和提醒机器人。
    项目不再单独算一步：选了群就有归属（新建同名项目 / 已有项目 / 个人）。3.5 升级来的老配置（已有监听群、没在向导里选过岗位）
    岗位是向导之外配的，不算缺。返回 {"missing": [(名称, 向导第几步)], "legacy": bool}。"""
    cfg = A["CFG"]
    monitored = bool(cfg.get("groups") or cfg.get("readonly_groups"))
    bound = bool(cfg.get("notify_group"))
    legacy = monitored and not cfg.get("role_packages") and not _custom_role()
    miss = []
    if not legacy:
        if not (cfg.get("role_packages") or _custom_role()):
            miss.append(("岗位", 1))
    if not monitored:
        miss.append(("监听群", 2))
    if not bound:
        miss.append(("提醒群", 3))
    if not _robot_ok():
        miss.append(("提醒机器人", 3))
    warn = [f"项目「{n}」的资料目录不存在" for _, n in _missing_dirs()]
    return {"missing": miss, "legacy": bool(legacy), "warnings": warn}


# ---------- 首次安装验收（12-02）：dws 状态、本人身份、职责范围、再次弹出、项目目录 ----------
DWS_STATE = {"t": 0, "v": None}
IDENTITY_TRY = {"t": 0}
REPOP_SECONDS = 86400


def dws_status(force=False):
    """钉钉命令行能不能用：ok / missing（没装）/ login（没登录）/ unknown（查不出来）。30 秒内复用上次结果。"""
    if not force and DWS_STATE["v"] and time.time() - DWS_STATE["t"] < 30:
        return DWS_STATE["v"]
    dws = str(A.get("DWS") or "dws")
    if not (shutil.which(dws) or os.path.isfile(dws)):
        v = {"state": "missing", "msg": "没找到 dws 命令，请先安装钉钉命令行 dws（按部署文档），装好后重新打开向导"}
    else:
        try:
            r = A["run"]([dws, "auth", "status", "--format", "json"], timeout=30)
            out = (getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")
            m = re.search(r'"authenticated"\s*:\s*(true|false)', out)
            if m and m.group(1) == "true":
                v = {"state": "ok", "msg": ""}
            elif m or re.search(r"未登录|not (logged|authenticated)|auth login", out, re.I):
                v = {"state": "login", "msg": "dws 未登录，请在终端运行 dws auth login 登录钉钉，登录后重新打开向导"}
            else:
                v = {"state": "unknown", "msg": "读不出 dws 的登录状态；如果下面搜群失败，请在终端运行 dws auth status 看看"}
        except Exception:
            v = {"state": "unknown", "msg": "读不出 dws 的登录状态；如果下面搜群失败，请在终端运行 dws auth status 看看"}
    DWS_STATE.update(t=time.time(), v=v)
    return v


def _dws_hint(default):
    """搜群、读成员等失败时：dws 没装 / 没登录就直说，否则用原来的说明。"""
    st = dws_status(force=True)
    return st["msg"] if st["state"] in ("missing", "login") else default


def _deep_find(data, key, depth=5):
    """在 dict / list 嵌套里找第一个名为 key 的值（广度优先，最多往下 depth 层）；找不到返回 None。"""
    level = [data]
    for _ in range(depth + 1):
        nxt = []
        for x in level:
            if isinstance(x, dict):
                if key in x and x[key] not in (None, ""):
                    return x[key]
                nxt.extend(v for v in x.values() if isinstance(v, (dict, list)))
            elif isinstance(x, list):
                nxt.extend(v for v in x if isinstance(v, (dict, list)))
        if not nxt:
            return None
        level = nxt
    return None


def _self_model(d):
    """dws contact user get-self 的本人信息那一层：真实形状 result[0].orgEmployeeModel；旧形状 result 是对象时用 result.orgEmployeeModel 或 result 本身。"""
    r = d.get("result") if isinstance(d, dict) else None
    if isinstance(r, list):
        r = r[0] if r and isinstance(r[0], dict) else {}
        r = r.get("orgEmployeeModel")
    elif isinstance(r, dict) and isinstance(r.get("orgEmployeeModel"), dict):
        r = r["orgEmployeeModel"]
    return r if isinstance(r, dict) else {}


def fill_identity(force=False):
    """用 dws 当前登录用户补上 my_user_id（提醒里 @ 本人要用）和 my_name（没填时）。已有的不改。
    返回 {"name", "user_id_set", "problem"}；取不到时 problem 写原因，向导里可以手填。1 分钟内不重复调 dws。"""
    cfg = A["CFG"]
    have_id, have_name = bool(str(cfg.get("my_user_id") or "").strip()), bool(str(cfg.get("my_name") or "").strip())
    have_oid = bool(str(cfg.get("open_dingtalk_id") or "").strip())
    problem = ""
    if not (have_id and have_name and have_oid) and (force or time.time() - IDENTITY_TRY["t"] > 60):
        IDENTITY_TRY["t"] = time.time()
        st = dws_status()
        if st["state"] in ("missing", "login"):
            problem = st["msg"] if not (have_id and have_name) else ""   # 只缺 openDingTalkId 时不打扰（按名字也能认出本人）
        else:
            d = _dws_json([A["DWS"], "contact", "user", "get-self", "--format", "json"], timeout=30)
            # 真实返回：{"success": true, "result": [{"orgEmployeeModel": {"userId", "orgUserName", "orgMasterDisplayName", …}}]}
            m = _self_model(d)                           # 只认 result[0].orgEmployeeModel 这一层，不到别的层级找 userId（12-02 终审）
            uid = next((str(v) for v in (m.get(k) for k in ("userId", "user_id", "orgUserId")) if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v).strip()), "")
            name = next((v.strip() for v in (m.get(k) for k in ("orgUserName", "orgMasterDisplayName", "name", "nick")) if isinstance(v, str) and v.strip()), "")
            oid = next((str(v) for v in (m.get(k) for k in ("openDingTalkId", "openDingtalkId", "open_dingtalk_id")) if isinstance(v, str) and v.strip()), "")
            up = {}
            if oid and not have_oid:                     # agent.py 按发送人 ID 认本人：群消息事件里带的是 openDingTalkId
                up["open_dingtalk_id"] = oid
            if uid and not have_id:
                up["my_user_id"] = uid
            if name and not have_name:
                up["my_name"] = name
            if up:
                _save_cfg_keys(up)
            if not (uid or have_id):
                problem = "没能从钉钉读到你的用户 ID，提醒里没法 @ 你；可以在下面手动填"
    elif not have_id:
        problem = "还没有你的钉钉用户 ID，提醒里没法 @ 你；可以在下面手动填"
    return {"name": str(cfg.get("my_name") or ""), "user_id_set": bool(str(cfg.get("my_user_id") or "").strip()), "problem": problem}


def set_identity(name=None, user_id=None):
    up = {}
    if name is not None:
        name = re.sub(r"\s+", " ", str(name)).strip()
        if not name or len(name) > 40:
            raise ValueError("请填写你在钉钉里的名字（40 字以内）")
        up["my_name"] = name
    if user_id is not None:
        user_id = str(user_id).strip()
        if not re.fullmatch(r"[A-Za-z0-9_\-$.]{1,64}", user_id):
            raise ValueError("钉钉用户 ID 格式不对（字母、数字，在钉钉管理后台或 dws contact user get-self 里能看到）")
        up["my_user_id"] = user_id
    if not up:
        raise ValueError("没有要保存的内容")
    _save_cfg_keys(up)


SCOPE_FILE = "职责范围.md"


def _finish_setup():
    """全部配完时：写 memory/职责范围.md（还没有才写，按向导里选的岗位生成，本人可以改）并记 scope_confirmed（agent.py check 看这两样）。"""
    if setup_status()["missing"]:
        return False
    cfg = A["CFG"]
    ids, custom = list(dict.fromkeys(cfg.get("role_packages") or [])), _custom_role()
    path = os.path.join(os.path.dirname(_role_path()), SCOPE_FILE)
    if not os.path.exists(path) and (ids or custom):
        from package_runtime import atomic_write
        details = _role_details(ids, custom)
        duty = [x for d in details for x in (d.get("负责") or d.get("关注") or [])]
        boss = list(dict.fromkeys(x for d in details for x in (d.get("一律交给本人") or [])))
        lines = [f"# 职责范围（安装向导 {time.strftime('%Y-%m-%d')} 按你选的岗位生成，可以直接改）", "",
                 f"- 我是：{cfg.get('my_name') or '（未填）'}；岗位：" + "、".join(d.get("名称", "") for d in details),
                 "- 我负责：" + ("；".join(duty) or "（见 角色.md）"),
                 "- 一律交给我本人：" + ("；".join(boss) or "需要拍板、承诺时间、涉及权限或费用的事"),
                 "- 回复规则：助手只写草稿，我确认后才发；只有我在「监听设置」里明确开了半自动 / 自动回复的群例外。",
                 "- 各岗位的详细说明见同目录的 角色.md。", ""]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        atomic_write(path, "\n".join(lines).encode("utf-8"))
    if not cfg.get("scope_confirmed") and os.path.exists(path):
        _save_cfg_keys({"scope_confirmed": True})
    return True


def finish_setup(ns):
    """agent.py 也能调（命令行 setup-notify 配好机器人、后台热读取到机器人配好时）：操作台没开时借 agent 的全局变量跑一次 _finish_setup，跑完还原。"""
    global A
    prev = A
    if not A:
        A = ns
    try:
        return _finish_setup()
    finally:
        A = prev


def wizard_repop():
    """「稍后再说」过、还没配完：24 小时后再自动弹一次（弹出时页面会回报，重新计时）。"""
    cfg = A["CFG"]
    t = cfg.get("wizard_dismissed_at")
    return bool(isinstance(t, (int, float)) and setup_status()["missing"] and time.time() - t > REPOP_SECONDS)


def _missing_dirs():
    """配置里引用的项目目录不存在的项目：[(pid, 名称)]。升级 / 首次启动自动建的空项目（比如只选职能岗时留下的「我的项目」）不报警。"""
    return [(pid, p.get("name") or pid) for pid, p in (A["CFG"].get("projects") or {}).items()
            if p.get("dir") and not os.path.isdir(p["dir"]) and not is_placeholder_project(p)]


def regen_project_dir(pid):
    """项目资料目录没了：重新建目录、空 memory/，补空白模板（手册 / 人员表）；已有的文件不动。"""
    p = _proj_or_raise(pid)
    if not p.get("dir"):
        raise ValueError("这个项目没有登记资料目录")
    blank = os.path.join(PT.ROOT, "packages", PT.BLANK_PACKAGE)
    os.makedirs(p["dir"], exist_ok=True)
    if os.path.isdir(blank):
        PT.apply_project_package(A["HOME"], {"projects": {pid: p}}, pid, blank)    # 只复制文件，配置不合并
    os.makedirs(p.get("memory") or os.path.join(p["dir"], "memory"), exist_ok=True)
    hb = p.get("handbook") or os.path.join(p["dir"], "工作手册.md")
    if not os.path.exists(hb):
        open(hb, "w", encoding="utf-8").write(f"# {p.get('name') or pid} 项目工作手册\n\n（这里写这个项目的规则：项目简介、群分工、单号写法、什么事找谁、不能做的事。）\n")
    pp = _people_path(p)
    if not os.path.exists(pp):
        open(pp, "w", encoding="utf-8").write(json.dumps(PEOPLE_TEMPLATE, ensure_ascii=False, indent=1))
    return p.get("name") or pid


def wizard_view():
    cfg = A["CFG"]
    packs = PT.list_role_packages()
    fams = [{"family": f["family"], "roles": [{"id": r["id"], "name": r["name"]} for r in f["roles"]]} for f in packs]
    legacy = _legacy_roles(list(cfg.get("role_packages") or []), {r["id"] for f in packs for r in f["roles"]})
    groups = _groups()
    projs = [{"id": pid, "name": p.get("name") or pid, "groups": len(p.get("groups") or []), "placeholder": is_placeholder_project(p),
              "group_names": [_shown_group(c, groups) for c in (p.get("groups") or []) if c in groups]}
             for pid, p in (cfg.get("projects") or {}).items()]
    real = _has_real_project()
    complete = not setup_status()["missing"]
    done = bool((cfg.get("role_packages") or _custom_role()) and (cfg.get("groups") or cfg.get("readonly_groups")))
    return {"needed": wizard_needed(), "families": fams, "function_roles": sorted(_function_ids(packs)), "legacy_roles": legacy, "non_project": {"id": "non_project", "name": "非项目类岗位（行政 / 财务等）", "note": NON_PROJECT_NOTE},
            "packages": PT.list_project_packages(), "projects": projs, "roles": list(cfg.get("roles") or []), "role_packages": list(cfg.get("role_packages") or []),
            "custom_role": _custom_role(),
            "has_groups": bool(groups),
            "role_block_missing": _role_block_missing(),
            "done": bool(cfg.get("wizard_done")),
            # 提醒机器人由第 3 步配置；本人是谁由部署步骤配置。缺了就在完成页说清楚，不能只写「设置好了」。
            "ready": {"name": bool(cfg.get("my_name")), "robot": _robot_ok()},
            "notify": {"bound": bool(cfg.get("notify_group")), "name": _notify_name(), "robot": _robot_ok()},   # 只给「配没配」，不回传地址和密钥
            # 第一次全部配完之前什么都不锁（返回上一步还能改）；全部配完后才「只增不改」（12-02 首次安装重跑）
            "locked": {"roles": list(cfg.get("role_packages") or []), "custom_role": _custom_role() or False, "projects": real, "notify": bool(cfg.get("notify_group"))} if complete
                       else {"roles": [], "custom_role": False, "projects": False, "notify": False},
            "setup": {"done": done},
            "my_name": str(cfg.get("my_name") or ""),
            "scope_confirmed": bool(cfg.get("scope_confirmed")),
            "complete": complete,                                      # 全部配完才显示「你已经设置过了，不能修改」
            "first_step": min([n for _, n in setup_status()["missing"]] or [1])}


def _custom_role():
    c = A["CFG"].get("custom_role")
    return {"name": str(c.get("name") or ""), "duty": str(c.get("duty") or "")} if isinstance(c, dict) and c.get("name") else None


def _custom_detail(c):
    """「其他岗位」写进角色文件的样子：负责 = 本人填的职责，关注和一律交给本人是固定的通用句子。"""
    return {"名称": c["name"], "负责": [c["duty"]] if c.get("duty") else [], "关注": ["和上述职责有关的提问、点名和待办"],
            "一律交给本人": ["需要拍板、承诺时间、涉及权限或费用的事"]}


def _role_block(details, cfg):
    lines = [WIZARD_MARK[0], f"- 我是：{cfg.get('my_name') or '（未填）'}，岗位：" + "、".join(d["名称"] for d in details) + (f"，负责 {cfg['project']}" if cfg.get("project") else "") + "。", ""]
    for d in details:
        lines.append(f"### {d['名称']}")
        for key in ("负责", "关注", "可以直接回答（有依据时）", "一律交给本人", "依赖的项目信息"):
            if d.get(key):
                lines.append(f"- {key}：" + "；".join(d[key]))
        lines.append("")
    lines.append(WIZARD_MARK[1])
    return "\n".join(lines) + "\n"


def _role_path():
    return os.path.join(A.get("MEMDIR") or os.path.join(A["HOME"], "memory"), "角色.md")


def _role_details(ids, custom):
    packs = PT.list_role_packages()
    known = {r["id"]: r["detail"] for f in packs for r in f["roles"]}
    return [known[i] if i in known else (LEGACY_ROLES.get(i) or {}).get("detail") or {"名称": i, "关注": ["和这个岗位有关的提问、点名和待办"], "一律交给本人": ["需要拍板、承诺时间、涉及权限或费用的事"]} for i in ids] + ([_custom_detail(custom)] if custom else [])


def _role_block_missing():
    """配置里有向导选的岗位，memory/角色.md 也在，但里面没有向导的岗位段落。"""
    cfg = A["CFG"]
    if not (cfg.get("role_packages") or _custom_role()):
        return False
    path = _role_path()
    try:
        return os.path.isfile(path) and WIZARD_MARK[0] not in open(path, encoding="utf-8").read()
    except OSError:
        return False


def fill_role_block():
    """本人在向导里点「补上」：把向导的岗位段落追加进已有的 memory/角色.md（标记以外的文字不动）。"""
    cfg = A["CFG"]
    ids, custom = list(dict.fromkeys(cfg.get("role_packages") or [])), _custom_role()
    if not ids and not custom:
        raise ValueError("还没有在向导里选过岗位")
    _write_role_file(_role_details(ids, custom))


def ensure_role_block():
    """向导选过岗位、但 memory/角色.md 不存在：按配置生成。打开向导和启动时调用。
    文件已在、只是没有向导的岗位段落时不擅自改本人的记忆文件（升级后会多出一段，12-02 覆盖升级重跑），由向导提示本人点「补上」。
    返回是否写了；写不了只记日志。"""
    cfg = A["CFG"]
    ids, custom = list(dict.fromkeys(cfg.get("role_packages") or [])), _custom_role()
    if not ids and not custom:
        return False
    path = _role_path()
    try:
        if os.path.exists(path):
            return False
        _write_role_file(_role_details(ids, custom))
        return True
    except OSError as ex:
        A["log"]("角色文件补写失败", type(ex).__name__)
        return False


def _write_role_file(details):
    """向导里选的岗位是本人自己的明确选择，直接写进 memory/角色.md 里向导自己的标记块：
    文件不存在就新建；已有标记就只替换标记块；已有文件但没有标记就追加在末尾。标记以外的文字一律不动。返回文件名。"""
    from package_runtime import atomic_write
    path = _role_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    block = _role_block(details, A["CFG"])
    old = open(path, encoding="utf-8").read() if os.path.exists(path) else f"# 角色（{time.strftime('%Y-%m-%d')}）\n\n"
    a, b = old.find(WIZARD_MARK[0]), old.find(WIZARD_MARK[1])
    new = old[:a] + block + old[b + len(WIZARD_MARK[1]):].lstrip("\n") if 0 <= a < b else old.rstrip("\n") + "\n\n" + block
    atomic_write(path, new.encode("utf-8"))
    return "角色.md"


def _clean_custom(custom):
    if not isinstance(custom, dict):
        return None
    name = re.sub(r"\s+", " ", str(custom.get("name") or "")).strip()
    duty = re.sub(r"[ \t]+", " ", str(custom.get("duty") or "")).strip()
    if not name:
        raise ValueError("请填写「岗位名称」")
    if len(name) > 20:
        raise ValueError("岗位名称请控制在 20 个字以内")
    if len(duty) > 200:
        raise ValueError("「主要负责什么」请控制在 200 个字以内")
    return {"name": name, "duty": duty}


def wizard_roles(role_ids, non_project=False, custom=None):
    """第 1 步：选岗位。选了非项目类岗位只给提示并跳过项目步；具体岗位写进 cfg["roles"]（沿用 3.5 的角色 id）并生成角色文件。
    custom = {name, duty}：上面列表里没有的「其他岗位」，存 cfg["custom_role"]，名字也进 cfg["roles"]；没传就把旧的去掉。"""
    packs = PT.list_role_packages()
    known = {r["id"]: r["detail"] for f in packs for r in f["roles"]}
    family = {r["id"]: f["family"] for f in packs for r in f["roles"]}      # roles 字段写岗位族的中文名（3.5 就是「测试」这样写的，会进提示词）
    if role_ids is not None and not isinstance(role_ids, list):
        raise ValueError("岗位格式不对")
    ids = list(dict.fromkeys(str(i) for i in (role_ids or [])))           # 去重（12-02：重复的岗位在角色文件里写两遍）
    have_ids0 = list(A["CFG"].get("role_packages") or [])
    bad = [i for i in ids if i not in known and i not in have_ids0]            # 已存的旧岗位 id（岗位包里已没有）仍然认
    if bad:
        raise ValueError("没有这个岗位：" + "、".join(bad))
    custom = _clean_custom(custom) if custom else None
    have_ids, have_custom = list(A["CFG"].get("role_packages") or []), _custom_role()
    if (have_ids or have_custom) and not setup_status()["missing"]:        # 全部配完后：只能再添加，不能改或删（服务端拦，不只靠页面）；第一次走完之前都能改
        if not set(have_ids) <= set(ids) or (have_custom and custom != have_custom):
            raise ValueError("已设置的岗位不能在向导里修改，只能再添加")
        ids = have_ids + [i for i in dict.fromkeys(ids) if i not in have_ids]
    if not ids and not non_project and not custom:
        raise ValueError("请至少选一个岗位")
    out = {"skip_project": bool(non_project) and not ids and not custom, "note": NON_PROJECT_NOTE if non_project else ""}
    if ids or custom:
        roles35 = []
        for i in ids:
            r = family.get(i) or (LEGACY_ROLES.get(i) or {}).get("family") or ""
            if r and r not in roles35:
                roles35.append(r)
        if custom and custom["name"] not in roles35:
            roles35.append(custom["name"])
        # 先写角色文件，成功了再存配置；存配置失败就把角色文件改回去（12-02：原来配置先落盘、文件没写成，之后岗位锁死改不了）
        path = _role_path()
        before = open(path, encoding="utf-8").read() if os.path.isfile(path) else None
        out["file"] = _write_role_file(_role_details(ids, custom))
        try:
            if custom:
                _save_cfg_keys({"roles": roles35, "role_packages": ids, "custom_role": custom})
            else:
                _save_cfg_keys({"roles": roles35, "role_packages": ids}, remove=("custom_role",))
        except BaseException:
            try:
                if before is None:
                    os.remove(path)
                else:
                    from package_runtime import atomic_write
                    atomic_write(path, before.encode("utf-8"))
            except OSError:
                pass
            raise
        out["roles"] = roles35
    elif A["CFG"].get("custom_role"):
        _save_cfg_keys({}, remove=("custom_role",))
    if out["skip_project"]:
        _save_cfg_keys({"wizard_done": True})
    return out


def wizard_project(name, package=None, local_dir=None):
    """向导里新建项目。如果现有项目全是 3.5 升级时自动建的空项目，建好后把它们从配置里去掉（不删文件），避免多出一个没人认识的「我的项目」。"""
    projects = A["CFG"].get("projects") or {}
    fresh = [k for k, p in projects.items() if is_placeholder_project(p)]
    only_placeholders = bool(projects) and len(fresh) == len(projects)
    pid = create_project(name, PT.resolve_package_dir(package, local_dir) if (package or local_dir) else None, ignore_pids=fresh if only_placeholders else ())
    if only_placeholders:
        def f(projects):
            for k in fresh:
                if k in projects and is_placeholder_project(projects[k]):
                    del projects[k]
        _update_projects(f)
    return pid


AUTO_CONFIRM_MSG = "开启自动回复前，请先勾选确认"
SEMI_CONFIRM_MSG = "开启半自动前，请先勾选确认（命中关键词时助手会直接在群里发言）"


def _need_auto_confirm(cid, mode, confirmed):
    """要把某个群改成自动回复或半自动（都会不经确认直接在群里发言）：本来就是这个方式（或从自动回复降到半自动）的不用再确认，
    否则必须带 auto_confirmed=True（12-02：半自动原来不校验）。"""
    if mode in ("auto", "semi") and confirmed is not True and A["group_mode"](cid) not in (mode, "auto"):
        raise ValueError(AUTO_CONFIRM_MSG if mode == "auto" else SEMI_CONFIRM_MSG)


KEYWORD_MIN = 2


def _clean_keywords(kws):
    """半自动关键词：去空白、去空、去重；每个至少 2 个字（「的」这种一个字的词几乎每条消息都有，等于全自动）。None 原样返回。"""
    if kws is None:
        return None
    if not isinstance(kws, list) or any(not isinstance(x, str) for x in kws):
        raise ValueError("关键词格式不对")
    out = list(dict.fromkeys(x.strip() for x in kws if x.strip()))
    short = [x for x in out if len(x) < KEYWORD_MIN]
    if short:
        raise ValueError(f"关键词至少 {KEYWORD_MIN} 个字，太短的词几乎每条消息都会碰上：" + "、".join(short))
    return out


GROUP_SUFFIXES = ("测试群", "协调群", "项目群", "工作群", "沟通群", "讨论群", "交流群", "群")
NEW_PROJECT = "new"              # 向导选群时「新建同名项目」


def group_project_name(title):
    """群名 -> 默认项目名：去掉结尾的「测试群 / 协调群 / 项目群 / 群」等和多余的分隔符；去完是空的就用整个群名。最多 40 字。"""
    t = re.sub(r"\s+", " ", str(title or "")).strip()
    name = t
    for suf in GROUP_SUFFIXES:
        if name.endswith(suf):
            name = name[:-len(suf)]
            break
    name = re.sub(r"[\s\-_·•|/｜、，,（(【\[]+$", "", name).strip()
    return (name or t)[:40]


def _same_name_project(name):
    return next((k for k, p in (A["CFG"].get("projects") or {}).items() if p.get("name") == name and not is_placeholder_project(p)), None)


def wizard_group(cids, pid, readonly=False, mode=None, scope=None, auto_keywords=None, auto_confirmed=False, assign=None):
    """第 2 步：选群，同时定每个群归哪个项目。mode：draft 出草稿 / readonly 只提醒 / record 只记录；scope：all 全部消息 / at 只看点名和关键词。
    老的 readonly 布尔仍然认（没传 mode 时用它）。mode 还有 semi 半自动（要 auto_keywords）和 auto 自动回复（要 auto_confirmed=True）；同一步选的群用同一个处理方式。
    assign = [{cid, project, name?}]：project 是已有项目 id / personal（个人）/ new（新建同名项目，名字按群名推，或用 name）；
    同名项目已存在就直接用它，不重复建。没传 assign 时按老写法：cids 一个或多个，都归 pid。选完群后后台读群成员填人员表（人员表已有真实人员就不动）。"""
    projects = A["CFG"].get("projects") or {}
    if assign is None:
        if isinstance(cids, str):
            cids = [cids]
        assign = [{"cid": c, "project": pid} for c in (cids or []) if c]
    if not isinstance(assign, list) or any(not isinstance(x, dict) for x in assign):
        raise ValueError("群和项目的格式不对")
    plan, seen = [], set()
    for x in assign:
        cid, target = str(x.get("cid") or ""), str(x.get("project") or "")
        if not cid or cid in seen:
            continue
        seen.add(cid)
        if target in ("", PROJ.PERSONAL):
            target = PROJ.PERSONAL
        elif target == NEW_PROJECT:
            raw = re.sub(r"\s+", " ", str(x.get("name") or "")).strip()
            title = (_candidate(cid) or {}).get("name") or _groups().get(cid) or ""
            name = raw[:40] if raw else group_project_name(title)
            if not name:
                raise ValueError("新建项目要有名字：请换成已有项目，或重新搜一下群")
            target = ("new", name)
        elif target not in projects:
            raise ValueError("没有这个项目")
        plan.append((cid, target))
    if not plan:
        raise ValueError("请至少勾选一个群")
    for cid, _ in plan:                                                     # 先全部检查一遍，免得改了一半才报错
        if cid == A["CFG"].get("notify_group"):
            raise ValueError("这个群是你的提醒群，不能同时当监听群。请换一个群")
        _need_auto_confirm(cid, mode, auto_confirmed)
    auto_keywords = _clean_keywords(auto_keywords)
    for cid, _ in plan:
        if cid not in _groups() and _stale(cid):
            raise ValueError(STALE_SEARCH_MSG)
    made, created = {}, []                                                  # 新建同名项目：同一个名字只建一次；已有同名项目就用它
    pkgs = {p["name"]: p["id"] for p in PT.list_project_packages()}
    for i, (cid, target) in enumerate(plan):
        if isinstance(target, tuple):
            name = target[1]
            if name not in made:
                made[name] = _same_name_project(name)
                if not made[name]:
                    made[name] = wizard_project(name, package=pkgs.get(name))   # 名字和内置项目资料一样：直接用那份资料
                    created.append(_proj_name(made[name]))
            plan[i] = (cid, made[name])
    for cid, target in plan:
        candidate = _candidate(cid)
        group = {"cid": cid, "mode": mode} if mode else {"cid": cid, "readonly": bool(readonly)}
        if scope:
            group["scope"] = scope
        if auto_keywords is not None:
            group["auto_keywords"] = auto_keywords
        A["save_monitor_settings"]({"group": group}, candidate)
        assign_group(cid, target, join=True)                               # 4.1：给第二个项目也选上同一个群 = 共用群（不再从第一个项目搬走）
    _save_cfg_keys({"wizard_done": True})
    loading = False
    for target in dict.fromkeys(t for _, t in plan):
        if target == PROJ.PERSONAL:
            continue
        try:
            need = not _real_people(project_file(target, "people")["rows"])
        except ValueError:                                                  # 人员表文件坏了：不碰它
            need = False
        if need:
            _spawn_people_autoload(target)
            loading = True
    return {"people_loading": loading, "created": created, "projects": {cid: t for cid, t in plan}}


def wizard_action(body):
    out = _wizard_action(body)
    try:
        _finish_setup()
    except OSError as ex:
        A["log"]("职责范围文件没写成", type(ex).__name__)
    return out


def _wizard_action(body):
    act = body.get("action")
    if act == "roles":
        return wizard_roles(body.get("roles"), bool(body.get("non_project")), body.get("custom"))
    if act == "group":
        return wizard_group(body.get("cids") or body.get("cid"), str(body.get("project") or ""), bool(body.get("readonly")), body.get("mode") or None, body.get("scope") or None, body.get("auto_keywords"), body.get("auto_confirmed") is True, body.get("assign"))
    if act == "project":                     # 老的「选项目」一步（3 步向导里不再用；接口保留）
        return {"id": wizard_project(body.get("name"), body.get("package") or None, body.get("local_dir") or None)}
    if act == "dismiss":                     # 「稍后再说」：记下时间，没配完的话 24 小时后再自动弹一次
        _save_cfg_keys({"wizard_done": True, "wizard_dismissed_at": time.time()}); return {}
    if act == "popped":                      # 页面因为「24 小时后再弹」自动打开了向导：重新计时
        _save_cfg_keys({"wizard_dismissed_at": time.time()}); return {}
    if act == "role_block":                 # 角色.md 里没有向导的岗位段落：本人点了「补上」
        fill_role_block(); return {}
    if act == "identity":
        set_identity(body.get("name") if "name" in body else None, body.get("user_id") if "user_id" in body else None)
        return {"identity": fill_identity()}
    if act == "notify_group":
        return wizard_notify_group(body.get("mode"), body.get("cid"), body.get("confirm") is True)
    if act == "robot":
        return wizard_robot(body.get("address"), body.get("key"))
    if act == "code_dirs":                   # 老向导的「项目在电脑上的文件夹」（3 步向导里不再用；接口保留）：只增不改，已绑到别的项目就报错
        dirs = body.get("dirs") or []
        if not isinstance(dirs, list):
            raise ValueError("文件夹格式不对")
        pid = str(body.get("project") or "")
        return {"added": [bind_folder(pid, d) for d in dirs if isinstance(d, str) and d.strip()]}
    raise ValueError("不认识的向导操作")


def wizard_notify_group(mode, cid=None, confirm=False):
    """第 3 步：绑定提醒群（必选：草稿、提醒和本人指令都靠它）。create 让助手建一个只有本人的群；existing 用搜索出来的已有群（不能是正在监听的群）。"""
    if mode not in ("create", "existing"):
        raise ValueError("请先选一种提醒群的设置方式")
    if A["CFG"].get("notify_group"):
        raise ValueError("提醒群已经绑定过了")
    if mode == "create":
        info = A["bind_notify_group"]()
    else:
        cid = str(cid or "")
        cand = _candidate(cid)
        if cid and not cand and _stale(cid):
            raise ValueError(STALE_SEARCH_MSG)
        if not cid or not cand:
            raise ValueError("请先搜索并选择真实的钉钉群")
        if cid in _groups():
            raise ValueError("这个群正在被监听，提醒群要单独用一个群")
        n = cand.get("members")
        known = isinstance(n, int) and not isinstance(n, bool)
        if not (known and n <= 1) and confirm is not True:   # 提醒里有草稿原文：多人群、人数不明的群先确认（12-02）
            return {"need_confirm": True, "members": n if known else None,
                    "msg": (f"这个群有 {n} 人。" if known else "没能确认这个群有几个人。") + "提醒群里会发草稿和原消息，只应该有你自己；确认没问题，再点一次「绑定」。"}
        info = A["bind_notify_group"](cid, cand.get("name") or "")
    return {"name": info["name"], "created": info["created"]}


ROBOT_TEST_TITLE = "提醒机器人已接通"
ROBOT_PREFIX = "https://oapi.dingtalk.com/robot/send"
_TITLE_ICONS = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u23E9-\u23FA\uFE0F\u200D]")


def _core_title(t):
    """标题的核心文字：去掉开头的 #、【标签】和图标（钉钉里显示的标题会被换成【已完成】这类文字标签、加项目标签）。"""
    t = str(t or "").strip().split("\n", 1)[0].lstrip("#").strip()
    t = re.sub(r"^(?:【[^】]*】\s*)+", "", _TITLE_ICONS.sub("", t).strip())
    return t.strip()


def _robot_in_group(cid, since, title):
    """测试提醒真的出现在提醒群里吗：最多等约 6 秒，读群里最近的消息，按每条第一行（机器人卡片是「### 标题」）的核心文字找。
    True / False；读不出来（命令失败、返回看不懂）返回 None。"""
    want, listed = _core_title(title), False
    for i in range(3):
        time.sleep(2)
        try:
            r = A["run"]([A["DWS"], "chat", "message", "list", "--group", cid, "--time", since, "--direction", "newer",
                          "--limit", "20", "--format", "json"], timeout=60)
            data = json.loads(r.stdout)
            if r.returncode:
                continue
            msgs = (data.get("result") or {}).get("messages") if isinstance(data.get("result"), dict) else None
            msgs = msgs if isinstance(msgs, list) else data.get("messages")
            if not isinstance(msgs, list):
                continue
        except (ValueError, AttributeError, TypeError, OSError):
            continue
        listed = True
        if any(want == _core_title(m.get("content") or m.get("text")) for m in msgs if isinstance(m, dict)):
            return True
    return False if listed else None


ROBOT_LOCK = threading.Lock()      # 两次提交同时测机器人：内存里临时换上的地址会互相覆盖、恢复成没验证过的值（12-02），串起来做


def wizard_robot(address=None, key=None):
    """保存提醒机器人并发一条测试提醒。已经配过且没同时给新地址和新密钥：只重发测试。
    测试没发出去就不保留新值（旧值原样）。发出去后再看这条提醒是不是真的在提醒群里：
    in_group=False（读到了提醒群消息、但没有这条）= 机器人在别的群，不保存；None（读不出来）照常保存，返回里说明没能核对。
    返回值里不带地址和密钥。"""
    with ROBOT_LOCK:
        return _wizard_robot(address, key)


def _wizard_robot(address, key):
    cfg = A["CFG"]
    cid = cfg.get("notify_group")
    if not cid:
        raise ValueError("请先设置提醒群，再配置提醒机器人")
    addr, sec = str(address or "").strip(), str(key or "").strip()
    new = bool(addr and sec)
    if not _robot_ok() or new:
        if not new and (addr or sec):
            raise ValueError("请把机器人地址和加签密钥都填上")
        if not new:
            raise ValueError("请填写机器人地址和加签密钥")
        addr, sec = _check_robot(addr, sec, dingtalk=True)
    if not new:
        addr, sec = cfg.get("webhook"), cfg.get("secret")
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 10))
    # 直接对这个地址发测试（不经过 notify）：核对通过前不写内存和磁盘，真实提醒不会发到没验证过的机器人（12-02 终审）
    if not _robot_test(addr, sec, ROBOT_TEST_TITLE, "助手的提醒机器人已经接通：以后需要你处理的事会发到这个群里。\n你可以在这里回「#编号 可以发送」这类指令。\n手机上别把这个群设成免打扰，以免错过提醒。"):
        raise ValueError("测试提醒没发出去，请核对机器人地址和加签密钥")
    in_group = _robot_in_group(cid, since, ROBOT_TEST_TITLE)
    if in_group is False and new:
        raise ValueError("测试提醒发出去了，但提醒群「" + (_notify_name() or "提醒群") + "」里没看到：这个机器人可能加在别的群。"
                         "请在提醒群的机器人设置里复制地址和加签密钥再试；这次没有保存")
    if new:
        _save_cfg_keys({"webhook": addr, "secret": sec})
        if callable(A.get("robot_ready_async")):     # 机器人刚配好：补发没送到的操作台链接和当天汇报
            A["robot_ready_async"]()
    out = {"in_group": in_group}
    if in_group is None:
        out["msg"] = "测试提醒已发出，但没能读取提醒群的消息来核对；请到提醒群看看有没有收到「" + ROBOT_TEST_TITLE + "」"
    return out


AT_ID_RE = re.compile(r"<@([^\s<>]+)>")


def _quote_of(m):
    """这条消息是引用回复时，被引用的那条（12-10 本人：回复的是哪条就标哪条，不按谁 @ 我去猜）。"""
    q = m.get("quotedMessage") or {}
    if not isinstance(q, dict):                                            # 12-10：偶尔给字符串 / 数字，当没引用
        return None
    mid = q.get("openMessageId") or q.get("messageId")
    return {"mid": mid, "who": q.get("sender") or "", "time": q.get("createTime", ""), "text": _msg_text(q)} if mid else None


def _msg_text(m):
    """钉钉拉回来的一条消息的正文。命令行（DWS）发的消息，正文里的 <@id> 是另一套加密 ID，群成员名单里查不到，
    操作台只能显示「@某人」；消息另带 atOpenDingTalkIds（按正文顺序的真实 ID），正文里的 ID 不在这份列表里时按顺序换过来（12-10 本人截图）。"""
    text = str(m.get("content") or m.get("text") or "")
    ids = [str(x) for x in (m.get("atOpenDingTalkIds") or []) if x]
    found = AT_ID_RE.findall(text)
    if not ids or not found or set(found) <= set(ids):
        return text
    unknown = list(dict.fromkeys(i for i in found if i not in ids))        # 12-10：只拿正文里没出现过的真实 ID 去换，数量对不上就不换（曾换成别人）
    rest = list(dict.fromkeys(i for i in ids if i not in found))
    if len(unknown) != len(rest):
        return text
    swap = dict(zip(unknown, rest))
    return AT_ID_RE.sub(lambda mm: "<@" + swap.get(mm.group(1), mm.group(1)) + ">", text)


def _at_names(pairs, groups):
    """<@id> → 名字表（操作台把提及显示成 @姓名，12-07）。pairs=[(cid, 文字)]：出现认不出的 id 时，后台拉一次那个群的成员名单补上，不等它。"""
    get = A.get("at_name_map")
    names = get() if get else {}
    want = {cid for cid, t in pairs if cid in groups and any(i not in names for i in AT_ID_RE.findall(str(t or "")))}
    if want and A.get("refresh_at_names"):
        try:
            A["refresh_at_names"](sorted(want))
        except Exception:
            pass
    return names


def state():
    items, drafts, groups, now = A["_open_load"](), _drafts(), _groups(), time.time()
    setup = setup_status()
    task_history = _task_history()
    remind = max(1, int(A["CFG"].get("remind_after_minutes") or 120)) * 60
    judge, send, at_pairs = [], [], []
    for no, x in sorted(items.items(), key=lambda kv: kv[1].get("ts", 0), reverse=True):
        if x.get("kind") == "execution":
            continue  # 本人明确的执行指令只在执行区显示，不再当作等待本人决定的消息
        context = _message_context(no, x, task_history)
        x = context["item"]
        d = drafts.get(no) or {}
        ev = x.get("event") or {}
        card = {"no": no, "who": x.get("who"), "group": _where(x.get("cid"), x.get("who"), groups),
                "text": str(ev.get("content") or x.get("what") or "")[:600], "at": str(ev.get("create_time") or "")[5:16] or x.get("at"), "reason": x.get("reason") or d.get("reason") or x.get("why", ""),
                "draft": d.get("draft", ""), "qa": x.get("qa", [])[-5:], "overdue": now - x.get("ts", now) > remind,
                "can_send": A["can_reply"](x.get("cid"), {**ev, "conversation_id": x.get("cid")} if ev or x.get("cid") else None), "sent": context["sent"],
                "sent_at": context["sent_at"], "reply_status": context["reply_status"],
                "commitment": context["commitment"], "task_key": x.get("task_key", ""),
                "by": "会话起草" if str(d.get("by") or "").startswith("session:") else ""}
        _tag_project(card, x.get("cid"), ev)
        at_pairs += [(x.get("cid"), card[k]) for k in ("text", "draft", "sent")]
        (send if card["draft"] else judge).append(card)
    done = []
    path = _p("logs", "closed.jsonl")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8").readlines()[-CLOSED_N:]:
            try:
                done.append(json.loads(line))
            except ValueError:
                pass
    done.reverse()
    commitments = {}
    cpath = A.get("COMMITMENTS_PATH") or _p("logs", "commitments.json")
    if os.path.exists(cpath):
        try:
            commitments = json.load(open(cpath, encoding="utf-8"))
        except (OSError, ValueError):
            commitments = {}
    sent = {}                                   # 发出留痕：编号 → 实际发出的内容（「已处理」里区分「已发送」）
    if os.path.exists(A["AUDIT"]):
        for line in open(A["AUDIT"], encoding="utf-8").readlines()[-500:]:
            try:
                r = json.loads(line); sent[r.get("编号")] = r.get("发出内容", "")
            except ValueError:
                pass
    for d in done:
        context = _message_context(d.get("no"), d, task_history)
        d["sent"] = context["sent"]
        d["result"] = "已发送" if d["sent"] else ("不发" if "不发" in d.get("why", "") else ("不归我" if re.search(r"不归[你我]", d.get("why", "")) else ("你已回复" if "回复" in d.get("why", "") else "已处理")))
        c = context["commitment"]
        d["commitment_status"] = c.get("status", "")
        d["commitment_text"] = c.get("commitment_text", "")
        _tag_project(d, d.get("cid"))
        d.setdefault("group", _where(d.get("cid"), d.get("who"), groups))   # 已处理记录没存群名，页面原来一律显示「私聊」（11-26）
    at_pairs += [(d.get("cid"), t) for d in done[:CLOSED_N] for t in (d.get("what"), d.get("sent"), (d.get("reply") or {}).get("content") if isinstance(d.get("reply"), dict) else None)]
    counts = {}
    for c in judge + send:
        counts[c["project"]] = counts.get(c["project"], 0) + 1
    alive = sum(1 for v in A["LISTENERS"].values() if v.get("alive") and v.get("ready"))
    total = max(len(A["LISTENERS"]), len(A.get("LISTENER_SPECS") or {}))
    beat = A.get("LAST_EVENT", {}).get("t") or 0
    fails = {k: v for k, v in A.get("FAILS", {}).items() if v and v != 0}
    # 还在连接（线程起了没就绪，或按间隔还没轮到）且没有出错：说「正在连接」，不说「断开」（各路间隔约 90 秒启动）
    connecting = sum(1 for v in A["LISTENERS"].values() if v.get("alive") and not v.get("ready")) + total - len(A["LISTENERS"])
    duty = (("ok", "值守中") if alive and alive == total and not fails else
            ("warn", f"正在连接 {alive}/{total}（每路约 1.5 分钟）") if connecting and not fails else
            ("warn", "部分监听断开") if alive else ("bad", "没在监听"))
    if not A["in_window"]():
        duty = ("off", "值守时间外：群监听已暂停，提醒群指令照常处理" if A["CFG"].get("notify_group") else "值守时间外")
    return {"version": A["VERSION"], "me": A["CFG"].get("my_name"), "listeners": f"{alive}/{total}",
            "duty": duty[0], "duty_text": duty[1], "last_event_t": time.strftime("%H:%M", time.localtime(beat)) if beat else "",
            "last_event": A["LAST_EVENT"].get("summary", ""), "judge": judge, "send": send, "done": done[:CLOSED_N],
            "projects": _project_list(counts), "multi_project": _multi_project(), "wizard_needed": wizard_needed(),
            "setup_missing": [m for m, _ in setup["missing"]], "setup_first_step": min([n for _, n in setup["missing"]] or [1]),
            "setup_warnings": setup["warnings"], "wizard_repop": wizard_repop(),
            "groups": [_tag_project({"cid": c, "name": _shown_group(c, groups)}, c) for c in groups],
            "today_done": sum(1 for x in done if x.get("done", "").startswith(time.strftime("%m-%d"))),
            "queue": A["Q"].qsize() + A["READY"].qsize() + len(A.get("WAITING") or []), "processing": A["BUSY"]["n"],
            "owner": A["owner_snapshot"](),
            "takeover": [x for x in A["takeover_status"]() if x["alive"]],
            "notifications": [{**x, "display_text": notification_body(x.get("text", ""))}
                              for x in A["notification_snapshot"]()],
            "at_names": _at_names(at_pairs, groups),
            "time": time.strftime("%H:%M:%S")}


def chat(limit=80):
    """提醒群对话（11-23 用户要求）：你在钉钉提醒群说的话 + 机器人的回复 / 通知，按时间排成一条对话，和钉钉里看到的一致。"""
    rows = []
    for r in (A["owner_snapshot"]().get("recent") or []):
        rows.append({"me": True, "t": r.get("received", 0), "text": r.get("question", ""), "stage": r.get("stage", ""),
                     "error": r.get("error", "")})
        if r.get("answer"):                     # 机器人对这条的答复（存在本人消息记录里），作为机器人一条接在后面
            rows.append({"me": False, "t": r.get("finished") or r.get("updated") or r.get("received", 0) + 1, "title": "答复", "text": r["answer"], "delivered": None, "_ans": r.get("message_id")})
    for n in A["notification_snapshot"](limit):
        try:
            t = time.mktime(time.strptime(str(n.get("time", ""))[:19], "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            t = n.get("recorded", 0)
        rows.append({"me": False, "t": t, "title": n.get("title", ""), "text": n.get("text", ""), "delivered": n.get("delivered")})
    answered = {r["text"].strip() for r in rows if r.get("_ans")}
    rows = [r for r in rows if r.get("_ans") or r["me"] or r["text"].strip() not in answered]   # 同一条答复在通知里也有一份时只留一条
    rows.sort(key=lambda x: x["t"])
    for r in rows:
        r["time"] = time.strftime("%m-%d %H:%M", time.localtime(r["t"])) if r["t"] else ""
    return rows[-limit:]


def say(text):
    """在操作台输入框发消息：以本人身份发到钉钉提醒群，再由监听收到、按提醒群里一样的流程处理——钉钉和网页看到的是同一段对话。"""
    text = (text or "").strip()
    if not text or not A["CFG"].get("notify_group"):
        return "内容为空或没配提醒群"
    body, stdin = A["dws_body"]("--text", text)                             # Windows 上多行 / 特殊字符走 stdin（12-09）
    r = A["run"]([A["DWS"], "chat", "+messages-send", "--group", A["CFG"]["notify_group"]] + body + ["--yes", "--format", "json"], timeout=60,
                 **({"input": stdin} if stdin is not None else {}))
    return "已发到提醒群" if re.search(r'"(success|ok)":\s*true', getattr(r, "stdout", "") or "") else "发送失败：" + (getattr(r, "stderr", "") or getattr(r, "stdout", ""))[:120]


def _ev_time(ev):
    """消息时间：create_time，没有就用毫秒时间戳换算；都没有返回空。断线补读来的事件只有 createTime（文字或时间戳，12-10）。"""
    if ev.get("create_time") or ev.get("time"):
        return str(ev.get("create_time") or ev.get("time"))
    ct = ev.get("createTime")
    if ct and not isinstance(ct, (int, float)) and not str(ct).strip().isdigit():
        return str(ct)
    try:
        n = int(ct or ev.get("timestamp") or ev.get("event_time"))
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(n / 1000 if n > 1e11 else n))
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _thread_start(created, minutes=10):
    """原消息时间往前 minutes 分钟，作为会话面板读消息的起点；时间认不出返回空（照旧读最新）。"""
    try:
        t = dt.datetime.strptime(str(created or "")[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""
    return (t - dt.timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


def _list_msgs(cid, t="", direction=""):
    """钉钉里这个会话的 20 条消息（群和私聊同一个命令）；读不了返回 None。"""
    args = [A["DWS"], "chat", "message", "list", "--group", cid, "--limit", "20", "--format", "json"] + (["--time", t, "--direction", direction] if t else [])
    r = A["run"](args, timeout=60)
    try:
        return json.loads(r.stdout).get("messages") or [], r
    except (ValueError, AttributeError, TypeError):
        return None, r


def thread(no, x=None, until="", mid="", info=None):
    """会话面板：这件事前后的消息（群和私聊都从钉钉拉）。从原消息前 10 分钟往后读；回复隔得久（读不到）时再按处理时刻往前读一段合起来。
    12-10 本人：前后文对不上、私聊把我的回复当成对方原消息。mid=发出的回复的消息 ID；info 是字典时，钉钉读不了会记 info["failed"]。"""
    x = x or A["_open_load"]().get(no) or {}
    x = _message_context(no, x)["item"]
    cid = x.get("cid")
    source = x.get("event") or {}
    only = ([{"who": source.get("sender"), "time": _ev_time(source) or str(x.get("at") or ""), "text": str(source.get("content") or ""), "anchor": True}]
            if source.get("content") else [])
    if not cid or not str(cid).startswith("cid"):
        return only
    st = _ev_time(source)
    start = _thread_start(st)
    windows = [(start, "newer")] if start else []
    if until and (not start or until[:16] > (_thread_start(st, -30) or "")[:16]):
        windows.append((until, "older"))
    msgs, seen, r, ok = [], set(), None, False
    for t, way in windows or [("", "")]:
        got, r = _list_msgs(cid, t, way)
        if got is None:
            continue
        ok = True
        for m in got:
            k = m.get("openMessageId") or m.get("messageId") or (m.get("createTime"), m.get("content"))
            if k not in seen:
                seen.add(k); msgs.append(m)
        if (until and way == "newer" and len(windows) == 1 and len(got) >= 20 and mid not in seen
                and max(str(m.get("createTime") or "") for m in got)[:19] < until[:19]):
            windows.append((until, "older"))                               # 12-10：第一段读满了还没到处理时刻，回复在后面，补读那一段
    if not ok:
        if info is not None:
            info["failed"] = True                                          # 读取失败：详情里不能当成「回复已撤回」
        if cid not in _groups():
            return only
        return [{"who": "（读取失败）", "time": "", "text": str(getattr(r, "stderr", "") or getattr(r, "stdout", ""))[:200]}]
    rows = [{"who": m.get("sender"), "time": m.get("createTime", ""), "text": _msg_text(m),
             "mid": m.get("openMessageId") or m.get("messageId"), "quote": _quote_of(m)} for m in msgs]
    rows = sorted(rows, key=lambda m: m["time"])
    source_id = source.get("message_id") or source.get("messageId")
    if source_id and not any(m.get("mid") == source_id for m in rows):       # 原消息不在读到的这段里：按时间插进去（12-10：曾一律插在最前面，顺序乱）
        row = {"who": source.get("sender"), "time": _ev_time(source), "text": str(source.get("content") or ""), "mid": source_id, "anchor": True}
        rows.insert(next((i for i, m in enumerate(rows) if row["time"] and m.get("time") and m["time"] > row["time"]), len(rows) if row["time"] else 0), row)
    elif source_id:
        for m in rows:
            if m.get("mid") == source_id:
                m["anchor"] = True
    _at_names([(cid, m["text"]) for m in rows], _groups())
    return rows


NAMES = {}                # cid → 钉钉里的群名（按需查一次，缓存）
HISTORY_N = 30            # 历史消息：每个群看最近 30 条（只为页面上翻看方便，全量去钉钉看）


def ding_name(cid, fallback):
    """群名按钉钉里的真实名字显示（11-19），查不到就用配置里的叫法。"""
    if cid not in NAMES:
        r = A["run"]([A["DWS"], "chat", "+conversation-info", "--group", cid, "--format", "json"], timeout=30)
        m = re.search(r'"title"\s*:\s*"([^"]+)"', getattr(r, "stdout", "") or "")
        NAMES[cid] = m.group(1) if m else ""
    return NAMES[cid] or fallback


def history(cid):
    """顶栏「值守中」点开：按群看最近 30 条消息（直接从钉钉拉，不存本地）。"""
    if cid not in _groups():
        return []
    r = A["run"]([A["DWS"], "chat", "message", "list", "--group", cid, "--limit", str(HISTORY_N), "--format", "json"], timeout=60)
    try:
        msgs = json.loads(r.stdout).get("messages") or []
    except (ValueError, AttributeError):
        return [{"who": "（读取失败）", "time": "", "text": str(getattr(r, "stderr", "") or "")[:200]}]
    return sorted(({"who": m.get("sender"), "time": m.get("createTime", ""), "text": _msg_text(m)} for m in msgs), key=lambda m: m["time"])


def _plain(s):
    """比对用：去掉 @ 提及和空白。"""
    return re.sub(r"\s+", "", re.sub(r"<@[^>\s]*>?|@\S+", "", str(s or "")))


def _core(s):
    """比对用：去掉 @、空白、「建议回复：」「（补发 hh:mm）」这类前缀。"""
    t = _plain(s)
    return re.sub(r"^(?:建议回复[:：]|（补发[^）]*）|\(补发[^)]*\))+", "", t)


def _mark_reply_and_source(th, reply):
    """已处理详情：会话里那条发出的回复标绿（不再在末尾另贴一份）；没记原消息 ID 的（值守自动回复的留痕），
    回复引用了哪条就把那条标黄并定位，没引用（主动发的）不标（12-08 本人：两种颜色、能跳转；12-10 本人：按引用关系，不按 @ 猜）。"""
    me = reply.get("sender") or A["CFG"].get("my_name")
    key = _core(reply.get("content"))[:24]
    def same(m):                                                           # 记录里存的和实际发出的可能差个前缀（「建议回复：」「（补发 14:55）」、标题）：去掉后互相包含就算同一条（12-10 历史核对）
        if m.get("mid") and m.get("mid") == reply.get("message_id"):
            return True
        t = _core(m.get("text"))
        return bool(key) and m.get("who") == me and (key in t or (len(t) >= 12 and t[:24] in _core(reply.get("content"))))
    def secs(t):
        try:
            return abs((dt.datetime.strptime(str(t)[:19], "%Y-%m-%d %H:%M:%S") - dt.datetime.strptime(str(reply.get("create_time"))[:19], "%Y-%m-%d %H:%M:%S")).total_seconds())
        except ValueError:
            return 1e9
    # 12-10：有消息 ID 先按 ID 找；按文字找时完全相等的优先，还有多条取离记录时间最近的（短回复「收到」曾标到后面另一条）
    idx = next((i for i, m in enumerate(th) if not m.get("anchor") and m.get("mid") and m.get("mid") == reply.get("message_id")), None)
    if idx is None:
        cand = [i for i in range(len(th) - 1, -1, -1) if not th[i].get("anchor") and same(th[i])]
        cand = [i for i in cand if _core(th[i].get("text")) == _core(reply.get("content"))] or cand
        idx = min(cand, key=lambda i: secs(th[i].get("time"))) if cand else None
    if idx is None and reply.get("create_time"):                         # 发出时改过字：记录时间前后 90 秒内我只发过一条，就是它
        near = [i for i, m in enumerate(th) if m.get("who") == me and not m.get("anchor") and secs(m.get("time")) <= 90]
        idx = near[0] if len(near) == 1 else None
    if idx is None:                                                        # 会话里没读到：按时间插进去（12-10：曾贴在最后、不带时间）
        row = {"who": me, "time": reply.get("create_time", ""), "text": str(reply.get("content") or ""),
               "mid": reply.get("message_id"), "reply": True, "unread" if reply.get("unread") else "missing": True}   # 钉钉会话里没找到（撤回 / 发出时改过）：页面上写明；会话读取失败的另标 unread，不说撤回
        idx = next((i for i, m in enumerate(th) if row["time"] and m.get("time") and m["time"] > row["time"]), len(th))
        th.insert(idx, row)
    else:
        th[idx]["reply"] = True
    if not any(m.get("anchor") for m in th) and not th[idx].get("missing"):   # 会话里没找到这条回复：没有依据，不猜原消息
        # 12-10 本人：被提及的原消息 = 我这条回复引用的那条；没引用（我主动发的）就不标黄，打开时定位到发出的这条
        q = th[idx].get("quote")
        if not q:                                                          # 没用引用回复、而是「@某人 收到…」：回的是这个人在我之前最近的一条；【标题】开头的是主动发起的新话题，不标
            text = str(th[idx].get("text") or reply.get("content") or "")
            get = A.get("at_name_map")
            names = get() if get else {}
            whos = [names.get(i) for i in AT_ID_RE.findall(text) if names.get(i)] + re.findall(r"(?<![\w<])@([^\s@<>，,：:]{2,12})", re.sub(AT_ID_RE, "", text))
            pick = None
            if reply.get("dm"):                                            # 私聊：对方的话都是对我说的，回的是我之前对方最近的一条
                pick = next((m for m in reversed(th[:idx]) if m.get("who") and m.get("who") != me and not m.get("reply")), None)
            elif not _core(re.sub(AT_ID_RE, "", text)).startswith("【"):
                if whos:
                    before = [m for m in reversed(th[:idx]) if not m.get("reply") and m.get("who")]
                    pick = next((m for m in before if m["who"] in whos), None)   # 12-10：全名相等优先（「@李明」曾落到李明亮）
                    if not pick:                                           # 「@项目助手」= 项目助手；简称对得上不止一个人就不标
                        pre = [m for m in before if any(m["who"].lower().startswith(w.lower()) for w in whos)]
                        pick = pre[0] if len({m["who"] for m in pre}) == 1 else None
                else:                                                      # 也没 @ 人（如「谢谢家佳，原因清楚了」）：回的是之前 30 分钟内最近一条 @ 我的（12-10 本人截图）
                    mine = {i for i, n in names.items() if me and n == me}
                    rt = str(th[idx].get("time") or "")
                    def near(t):
                        try:
                            return not rt or not t or (dt.datetime.strptime(rt[:19], "%Y-%m-%d %H:%M:%S") - dt.datetime.strptime(str(t)[:19], "%Y-%m-%d %H:%M:%S")).total_seconds() <= 1800
                        except ValueError:
                            return True
                    pick = next((m for m in reversed(th[:idx]) if m.get("who") != me and not m.get("reply") and near(m.get("time"))
                                 and (me and "@" + me in str(m.get("text")) or any("<@" + i + ">" in str(m.get("text")) for i in mine))), None)
            if pick:
                pick["anchor"] = True
        if q:
            hit = next((m for m in th if m.get("mid") == q["mid"]), None)
            if hit:
                hit["anchor"] = True
            else:                                                          # 被引用的那条不在读到的这段里：按时间插进去
                row = {"who": q["who"], "time": q["time"], "text": q["text"], "mid": q["mid"], "anchor": True}
                th.insert(next((i for i, m in enumerate(th) if row["time"] and m.get("time") and m["time"] > row["time"]), idx), row)


def done_detail(no):
    """点开「已处理」：只读详情——原会话、AI 依据、问过 AI 的、最后结果（发出的原文、确认时间和方式）。"""
    rec = None
    path = _p("logs", "closed.jsonl")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("no") == no:
                rec = r
    if not rec:
        return {}
    context = _message_context(no, rec)
    rec = context["item"]
    audit = {}
    if os.path.exists(A["AUDIT"]):
        for line in open(A["AUDIT"], encoding="utf-8"):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("编号") == no:
                audit = r
    reply = rec.get("reply") or {}
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(rec["ts"]))) if rec.get("ts") else ""
    until = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(rec["ts"]) + 60)) if rec.get("ts") else ""
    ev0 = rec.get("event") or ({} if rec.get("kind") == "auto" else {"sender": rec.get("who"), "content": rec.get("what")})   # 自动回复的留痕：what 是我发的话，不能当成对方原消息
    info = {}
    th = thread(no, {"cid": rec.get("cid"), "event": ev0}, until=until, mid=reply.get("message_id") or "", info=info)
    if reply.get("content") or context.get("sent"):                      # 自动回复的留痕没有 reply.content，用实际发出的原文标绿
        r0 = dict(reply) if reply.get("content") else {"content": context["sent"]}
        r0.setdefault("create_time", when) if not r0.get("create_time") else None
        r0["dm"] = bool(rec.get("cid")) and rec.get("cid") not in _groups()
        r0["unread"] = bool(info.get("failed"))
        _mark_reply_and_source(th, r0)
    commitment = context["commitment"]
    cpath = A.get("COMMITMENTS_PATH") or _p("logs", "commitments.json")
    if os.path.exists(cpath):
        try:
            commitment = json.load(open(cpath, encoding="utf-8")).get(rec.get("task_key"), {}) or commitment
        except (OSError, ValueError):
            commitment = {}
    return {"no": no, "who": rec.get("who"), "group": _where(rec.get("cid"), rec.get("who")), "at": rec.get("at"),
            "done": rec.get("done"), "why": rec.get("why"), "reason": rec.get("reason") or audit.get("AI 依据", ""),
            "qa": rec.get("qa") or audit.get("确认前问过 AI", []), "text": str((rec.get("event") or {}).get("content") or rec.get("what") or ""),
            "sent": context["sent"], "sent_at": context["sent_at"], "confirm": ("改过草稿后确认发送" if "改成" in audit.get("确认方式", "") else "命令行确认发送" if "命令行" in audit.get("确认方式", "")
                        else "直接确认发送" if audit else "") + (f"（{audit.get('确认人')}）" if audit.get("确认人") else ""),
            "task_key": rec.get("task_key", ""), "related_events": rec.get("related_events", []), "commitment": commitment,
            "thread": th, "thread_failed": bool(info.get("failed"))}        # 读取失败的结果页面不缓存，下次点开重读


def act(no, action, text="", via="console"):
    if not isinstance(no, str):
        return "编号不对"
    with ACTION_LOCKS_GUARD:
        lock = ACTION_LOCKS.setdefault(no, threading.Lock())
    if not lock.acquire(blocking=False):
        return "这条消息正在处理，请勿重复操作"
    try:
        r = _act(no, action, text, via=via)
        return "这条消息已在别处处理，请查看已处理记录" if r == "gone" else r
    finally:
        lock.release()


def _cant_send_text(no, cid, ev, kind=None):
    """只看群 / 私聊（只提醒）不能从操作台和会话里发：两个入口同一句话。
    kind：agent.confirm_draft 在发送锁里给的原因（"readonly" / "dm_remind"），有就按它说，不再自己猜。"""
    if kind == "dm_remind" or (kind != "readonly" and A["is_dm"]({**(ev or {}), "conversation_id": cid})):
        return f"{no} 是私聊，私聊没有开启草稿模式，不能从这里发；请在钉钉里回复，回完可以用 done 标记已处理"
    return f"{no} 所在的群「{_shown_group(cid) or cid}」设为只看，不能从这里发；请在钉钉里回复，回完可以用 done 标记已处理"


def _quiet_draft(no, text):
    """「自己写一段回复」：给没有草稿的事挂一份草稿（记 stashed，「全部发送」不带它），不发「已暂存」提醒。返回是否挂上了。"""
    x = A["_open_load"]().get(no)
    if not x or not x.get("event"):
        return False
    name = A["save_draft"](x["event"], text)
    path = _p("drafts", name)
    d = json.load(open(path, encoding="utf-8"))
    d["todo"], d["stashed"] = no, True
    A["save_json"](path, d, ensure_ascii=False, indent=1)
    return True


def _as_command(event, fn, *args):
    """按「这条指令」的身份做事：提醒、留痕、已处理记录里的「在哪处理的」都看 JOB_CONTEXT.event。"""
    ctx = A["JOB_CONTEXT"]
    before = getattr(ctx, "event", None)
    ctx.event = event
    try:
        return fn(*args)
    finally:
        ctx.event = before


def _act(no, action, text="", via="console", expect_hash=None):
    """页面按钮 → 提醒群同款指令，交给 agent.command（发出、留痕、提醒群「已处理」都走原逻辑）。
    发送 / 改了再发直接调 agent.confirm_draft 按编号发这一条，不拼成口令再解析（正文里的「全部发」「#编号」不会触发别的事，12-02）。
    via="session"：Claude / Codex 会话发来的，指令一样，只是来源标记不同（已处理记录里能看出在哪处理的）；
    expect_hash：会话看过的草稿版本，传到发送锁里核对，不一致返回 "changed"。"""
    if not re.fullmatch(r"#(?:\d{4}-\d+|[A-Za-z0-9]{3,8})", no or ""):
        return "编号不对"
    if no not in A["_open_load"]() and not A["draft_by_no"](no)[0]:
        return "这条消息已处理，请查看已处理记录"
    text = (text or "").strip() if isinstance(text, str) else ""
    if action in ("manual_done", "not_mine") and not text:
        return "请填写处理说明" if action == "manual_done" else "请填写不归我的原因"
    has_draft = bool(A["draft_by_no"](no)[0])
    if action == "drop" and not has_draft:          # 没有草稿的事「不发」= 跳过、不回复（和会话入口一致，12-02）
        action = "skip"
    if action == "send" and not has_draft:
        return "这条没有草稿，请用改后发送"
    if action == "edit_send" and not has_draft:     # 没有草稿的事「改后发」= 自己写一段回复
        action = "reply_new"
    if action in ("send", "edit_send", "reply_new"):   # 只看群、私聊（只提醒）不能从这里发：服务端拦，不只靠页面隐藏按钮（12-02 审查 M3）
        x = A["_open_load"]().get(no) or {}
        d = A["draft_by_no"](no)[1] or {}
        cid = x.get("cid") or (d.get("event") or {}).get("conversation_id")
        ev = x.get("event") or d.get("event") or {}
        if not _can_send({"cid": cid, "event": ev}):
            return _cant_send_text(no, cid, ev)
    if action == "reply_new" and A["draft_by_no"](no)[0]:   # 这时这件事刚好有了草稿：按「改后发送」换掉它，一件事只留一份草稿（12-02 终审）
        action = "edit_send"
        if not text:
            return "回复内容是空的"
    own_text = action in ("edit_send", "reply_new")  # 本人自己写的正文：按「改成」发，手打的 @姓名 换成真实提及（12-03）
    if action == "reply_new":                       # 要你判断的事，自己写一段回复：先挂成草稿再按确认发出（不另发「已暂存」提醒，只有发送结果那一条）
        if not text:
            return "回复内容是空的"
        if not _quiet_draft(no, text):
            return "这条消息已处理，请查看已处理记录"
        action = "send"
    cmd = {"send": f"{no} 可以发送", "drop": f"{no} 不发", "skip": f"{no} 跳过，不回复", "edit_send": f"{no} 改成：{text}", "stash": f"{no} 暂存：{text}",
           "ask": f"{no} 问：{text}", "not_mine": f"{no} 不归我：{text}",
           "manual_done": f"{no} 已处理：{text}"}.get(action)
    if not cmd or (action in ("edit_send", "stash", "ask") and not text):
        return "操作不对或内容为空"
    A["log"]("操作台" if via == "console" else "会话", cmd[:80])
    event = {"content": cmd, "sender": A["CFG"].get("my_name"), "conversation_id": A["CFG"].get("notify_group"), "message_id": f"{via}-{time.time_ns()}"}
    if action == "skip":                             # 会话里跳过没有草稿的事：记「跳过，不回复」，不算「不归我」
        if A["draft_by_no"](no)[0]:                  # 有草稿的不能「跳过」（会留下一份没人管的草稿）；不发请用「不发」（12-02）
            return "这条有草稿，不能跳过；不发请用「不发」"
        _as_command(event, A["open_close"], no, "跳过，不回复" + (f"：{text}" if text else ""))
        return "ok"
    if action not in ("send", "edit_send"):
        A["command"](event)
        return "ok"
    r = _as_command(event, A["confirm_draft"], no, text if own_text else None, expect_hash)
    if isinstance(r, str) and r.startswith("mention:"):   # 手打的 @ 对不上群成员 / 同名多人 / 成员没读全：说具体原因，不说「尚未确认发送成功」
        return r[len("mention:"):]
    if r in ("changed", "gone"):                     # gone：排队等发送锁时已在别处发出 / 作废（12-02）
        return r
    if r in ("readonly", "dm_remind"):               # 预检后、进发送锁前群切成只看 / 私聊只提醒：说具体原因，不说「尚未确认发送成功」
        x = A["_open_load"]().get(no) or {}
        d = A["draft_by_no"](no)[1] or {}
        return _cant_send_text(no, x.get("cid") or (d.get("event") or {}).get("conversation_id"), x.get("event") or d.get("event") or {}, r)
    if A["draft_by_no"](no)[0] or no in A["_open_load"]():
        return "尚未确认发送成功，草稿已保留；请查看失败通知后再处理"
    return "ok"


# ---------- 会话接入（Claude / Codex 会话里的 session_tool.py 通过下面这些接口读写，自己不碰数据文件）----------
SUGGEST_LOCK = threading.Lock()
SUGGEST_MIN = 2                    # 在没绑定的文件夹里处理同一项目的事项满 2 次，就建议绑定
SESSION_ACTIONS = ("send", "edit_send", "drop", "manual_done")


def _config_dir():
    return os.environ.get("QA_AGENT_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".qa-agent")


def _write_port_file(port):
    """把操作台端口写到配置目录（和 console_token 放一起），会话工具据此连接；写不了不影响操作台。"""
    try:
        _write_private(os.path.join(_config_dir(), "console_port"), str(port))
    except OSError:
        pass


def find_project(q):
    """项目 id 或名字（不分大小写）→ id；「个人」/ personal 也认。"""
    q = str(q or "").strip()
    projects = A["CFG"].get("projects") or {}
    if q in projects:
        return q
    if q.lower() in (PROJ.PERSONAL, "个人"):
        return PROJ.PERSONAL
    for pid, p in projects.items():
        if str(p.get("name") or "").strip().lower() == q.lower() and q:
            return pid
    names = [p.get("name") or pid for pid, p in projects.items()] + ["个人"]
    raise ValueError(f"没有这个项目：{q or '（空）'}；现有项目：" + "、".join(names))


def resolve_project(cwd):
    """会话所在文件夹 → 项目（规则见 projects.resolve_dir）。"""
    if not str(cwd or "").strip():
        raise ValueError("缺少文件夹路径 cwd")
    r = PROJ.resolve_dir(A["CFG"], cwd)
    return {"project_id": r["project_id"], "project_name": _proj_name(r["project_id"]) if r["project_id"] else "",
            "match": r["match"], "candidates": [{"id": c, "name": _proj_name(c)} for c in r["candidates"]]}


SESSION_HANDBOOK_MAX = 30000      # 会话里的工作手册最多给这么多字，多了截断并写明


def _session_read(path):
    """读项目资料文件（路径只来自配置）：(内容, 读不到的原因)。没有文件 → ("", "")；读失败不抛错，降级成「读不到」。"""
    if not path:
        return "", ""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read(), ""
    except FileNotFoundError:
        return "", ""
    except (OSError, UnicodeDecodeError):
        return "", "读不到"


def _session_people(path):
    """人员表 → (行, 说明)；没有配置人员表返回 (None, "")，读失败或格式不对返回 (None, 原因)。"""
    if not path or not os.path.exists(path):
        return None, ""
    raw, err = _session_read(path)
    if err:
        return None, err
    if not raw.strip():
        return [], ""
    try:
        data = json.loads(raw)
    except ValueError:
        return None, "读不到（格式不对）"
    items = (data.get("人员") if isinstance(data, dict) else data) or []
    if not isinstance(items, list):
        return None, "读不到（格式不对）"
    rows = [{k: str((r or {}).get(k) or "") for k in PEOPLE_KEYS} for r in items if isinstance(r, dict)]
    return _real_people(rows), ""


def session_project(project="", cwd=""):
    """project_info 用的只读项目资料：名字、id、群、绑定的文件夹、工作手册（超长截断）、人员表。
    project 省略时按 cwd 认项目；没绑定或有歧义不猜，返回可选项目。文件路径只取配置，不接受客户端传路径；记忆目录不返回。"""
    project = str(project or "").strip()
    cfg = A["CFG"]
    plist = [{"id": k, "name": v.get("name") or k} for k, v in (cfg.get("projects") or {}).items()] + [{"id": PROJ.PERSONAL, "name": "个人"}]
    if project:
        pid, match = find_project(project), "given"
    else:
        r = resolve_project(cwd)
        if r["match"] != "exact":
            return {"match": r["match"], "candidates": r["candidates"], "projects": plist}
        pid, match = r["project_id"], "exact"
    p = PROJ.project_info(cfg, A["HOME"], pid)
    groups, names = _groups(), {}
    if pid == PROJ.PERSONAL:                      # 个人：没分到项目的群 + 私聊
        cids = [c for c in groups if _proj_of(c) == PROJ.PERSONAL]
    else:
        cids = [c for c in (p.get("groups") or []) if isinstance(c, str)]
    shown = [_shown_group(c, groups) if c in groups else (cfg.get("group_names", {}).get(c) or c) for c in cids]
    text, err = _session_read(p.get("handbook") or "")
    people, perr = _session_people(p.get("people") or "")
    mem = p.get("memory") or ""
    return {"match": match, "project": {
        "id": pid, "name": p.get("name") or pid, "groups": shown, "dirs": PROJ.code_dirs(cfg, pid),
        "handbook": text[:SESSION_HANDBOOK_MAX], "handbook_len": len(text), "handbook_truncated": len(text) > SESSION_HANDBOOK_MAX,
        "handbook_error": err, "people": people, "people_error": perr,
        "has_memory": bool(mem) and os.path.isdir(mem)}}


def _check_dir(path):
    p = os.path.expanduser(str(path or "").strip())
    if not p:
        raise ValueError("请填写文件夹路径")
    if not os.path.isabs(p):
        raise ValueError("请填写完整路径（从盘符或 / 开始）：" + p)
    if not os.path.isdir(p):
        raise ValueError("文件夹不存在或不是文件夹：" + p)
    return p


def bind_folder(pid, path, replace=False, adopted=None):
    """把文件夹绑到项目（personal = 个人，存配置顶层 code_dirs）。返回保存的路径。
    文件夹最上层有 工作手册.md / people.json、项目自己的还是空白模板时顺手用上（见 adopt_folder_materials）；用上的文件名追加进 adopted。"""
    p = _check_dir(path)
    if pid != PROJ.PERSONAL and pid not in (A["CFG"].get("projects") or {}):
        raise ValueError("没有这个项目")
    _save_cfg_keys(lambda cur: _dir_keys(cur, PROJ.bind_dir(cur, pid, p, replace)))
    _drop_suggestions(p)
    real = PROJ.real_dir(p)
    try:
        got = adopt_folder_materials(pid, real)
    except (OSError, ValueError) as ex:                                     # 资料没用上不影响绑定
        A["log"]("文件夹里的项目资料没用上", type(ex).__name__)
        got = []
    if adopted is not None:
        adopted.extend(got)
    return real


BLANK_HANDBOOK_BODY = "（这里写这个项目的规则：项目简介、群分工、单号写法、什么事找谁、不能做的事。）"


def _blank_handbook(text):
    """项目手册还是空白模板吗：空的、和空白模板包一字不差、或者是建项目时补的最简模板。"""
    t = str(text or "").strip()
    if not t:
        return True
    try:
        if t == open(os.path.join(PT.ROOT, "packages", PT.BLANK_PACKAGE, "工作手册.md"), encoding="utf-8").read().strip():
            return True
    except OSError:
        pass
    lines = t.splitlines()
    return len(lines) >= 2 and lines[0].startswith("# ") and lines[0].endswith("项目工作手册") and "\n".join(lines[1:]).strip() == BLANK_HANDBOOK_BODY


def _people_rows(data):
    items = (data.get("人员") if isinstance(data, dict) else data) or []
    return [{k: str((r or {}).get(k) or "") for k in PEOPLE_KEYS} for r in items if isinstance(r, dict)] if isinstance(items, list) else []


def adopt_folder_materials(pid, folder):
    """绑定的文件夹最上层有 工作手册.md / people.json：项目自己的还是空白模板（人员表没有真实人员）时，复制过来当项目资料。
    本人改过的文件一律不动；覆盖前留 .bak。返回用上的文件名列表。「个人」没有项目资料，不做。"""
    if pid == PROJ.PERSONAL:
        return []
    p = (A["CFG"].get("projects") or {}).get(pid)
    if not p or not os.path.isdir(folder):
        return []
    out = []
    mine = os.path.abspath(os.path.join(A["HOME"], "工作手册.md"))
    src, hb = os.path.join(folder, "工作手册.md"), p.get("handbook")
    if hb and os.path.abspath(hb) != mine and os.path.abspath(src) != os.path.abspath(hb) and os.path.isfile(src):
        new = _read_text(src)
        if new.strip() and len(new) <= HANDBOOK_MAX and _blank_handbook(_read_text(hb)):
            _write_with_backup(hb, new.encode("utf-8"))
            out.append("工作手册.md")
    src = os.path.join(folder, "people.json")
    if os.path.isfile(src) and os.path.abspath(src) != os.path.abspath(_people_path(p)):
        raw = _read_text(src)
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if data is not None and _real_people(_people_rows(data)):
            with PEOPLE_LOCK:
                try:
                    have = _real_people(project_file(pid, "people")["rows"])
                except ValueError:                                          # 项目自己的人员表坏了：不碰它
                    have = True
                if not have:
                    _write_with_backup(_people_path(p), raw.encode("utf-8"))
                    out.append("people.json")
            if "people.json" in out and not p.get("people"):
                path = _people_path(p)
                def f(projects):
                    if pid in projects and not projects[pid].get("people"):
                        projects[pid]["people"] = path
                _update_projects(f)
    return out


def _dir_keys(cur, cfg):
    """绑定 / 解绑后要写回的键；「个人」的文件夹在配置顶层 code_dirs，没绑过就不往配置里多写一个空的。"""
    if cfg is cur:
        return {}
    keys = {"projects": cfg.get("projects") or {}}
    personal = PROJ.code_dirs(cfg, PROJ.PERSONAL)
    if personal or "code_dirs" in cur:
        keys["code_dirs"] = personal
    return keys


def unbind_folder(pid, path):
    if not str(path or "").strip():
        raise ValueError("请填写文件夹路径")
    path = os.path.expanduser(str(path).strip())
    _save_cfg_keys(lambda cur: _dir_keys(cur, PROJ.unbind_dir(cur, pid, path)))


# ---------- 会话接入状态（操作台「监听设置 → 项目」最上面一行）：Claude Code / Codex 登记没登记、「等你批准」提醒开没开 ----------
HOOKUP = {"t": 0, "v": None, "busy": False}
HOOKUP_TTL = 300                 # 5 分钟内复用上次查到的结果；查一次要跑 claude / codex mcp get，放后台，不拖慢页面
HOOKUP_LOCK = threading.Lock()


def _hookup_refresh():
    """跑一次检查（同步）：结果存进 HOOKUP。出错记成「查不出」。"""
    try:
        import session_tool
        v = session_tool.client_status()
    except Exception as ex:
        A["log"]("会话接入状态没查出来", type(ex).__name__)
        v = [{"name": "Claude Code", "state": "unknown"}, {"name": "Codex", "state": "unknown"}]
    with HOOKUP_LOCK:
        HOOKUP.update(t=time.time(), v=v, busy=False)
    return v


def hookup_status(refresh=False):
    """{clients: [{name, state}], checking, approval_hook}。clients 用缓存；过期或 refresh 时在后台重查，这次先回旧值（第一次是空表 + checking）。"""
    with HOOKUP_LOCK:
        stale = HOOKUP["v"] is None or refresh or time.time() - HOOKUP["t"] > HOOKUP_TTL
        start = stale and not HOOKUP["busy"]
        if start:
            HOOKUP["busy"] = True
        v, busy = HOOKUP["v"], HOOKUP["busy"]
    if start:
        threading.Thread(target=_hookup_refresh, daemon=True).start()
    try:
        import session_tool
        hook = session_tool.approval_hook_registered()
    except Exception:
        hook = False
    return {"clients": list(v or []), "checking": bool(busy), "approval_hook": bool(hook)}


def set_approval_hook(on):
    """和 session_tool.py --approval-hook on|off 同一段代码：只动 Claude 设置里自己这一条。设置文件读不了就报错、不改。"""
    import session_tool
    line = session_tool.approval_hook(bool(on))
    if not line.startswith(("已登记", "已去掉")):
        raise ValueError(line)
    return "已打开「会话在等你批准」提醒" if on else "已关掉「会话在等你批准」提醒"


def hookup_connect():
    """页面上点「接入」：和 agent.py session-setup 一样登记到本机的 Claude Code / Codex（登记到别处的换成这一份），然后重查状态。"""
    import session_tool
    line = session_tool.setup()
    _hookup_refresh()
    return line


# ---------- 4.1 会话接管（session_tool.py 的 take_over / next_event / submit 走这里；仅本机 + X-Key + 租约）----------
def _takeover_pid(project, cwd):
    """接管哪个项目：说了项目名按名字；没说按当前文件夹（绑定的项目）。"""
    if str(project or "").strip():
        pid = find_project(project)
    else:
        r = PROJ.resolve_dir(A["CFG"], cwd) if str(cwd or "").strip() else {"match": "none"}
        if r["match"] != "exact":
            raise ValueError("当前文件夹没有绑定项目：请说要接管哪个项目（如「这个会话接管 XX 项目」）；现有项目："
                             + "、".join(p.get("name") or k for k, p in (A["CFG"].get("projects") or {}).items()))
        pid = r["project_id"]
    if pid == PROJ.PERSONAL:
        raise ValueError("「个人」不是项目，不能接管；请说要接管哪个项目")
    return pid


def session_claim(body):
    """接管 / 替换 / 退出。当前文件夹还没绑项目时顺手绑到这个项目（用户只需要说一句「这个会话接管 XX 项目」）。"""
    cwd, lease = str(body.get("cwd") or "").strip(), str(body.get("lease") or "")
    pid = _takeover_pid(body.get("project"), cwd)
    name = _proj_name(pid)
    if body.get("release") is True:
        r = A["takeover_release"](pid, lease)
        return {"ok": True, "project_id": pid, "project_name": name, "released": True,
                "msg": f"已退出接管「{name}」：之后这个项目的消息由助手自己出草稿" + (f"；{r['returned']} 条没处理完的消息退回助手" if r["returned"] else "")
                       + (f"；你交代的 {r['tasks']} 件事没做完，要的话重新说" if r["tasks"] else "")}
    bound = False
    if cwd:
        hit = PROJ.resolve_dir(A["CFG"], cwd)
        if hit["match"] == "exact" and hit["project_id"] != pid:
            raise ValueError(f"这个文件夹绑定的是「{_proj_name(hit['project_id'])}」，不能在这里接管「{name}」；请到「{name}」的项目文件夹里接管")
        if hit["match"] == "ambiguous":
            raise ValueError("当前文件夹是几个项目文件夹的上层，请在具体的项目文件夹里接管")
        if hit["match"] == "none":
            if PROJ.too_broad(cwd):
                raise ValueError("当前文件夹范围太大（根目录、用户主目录或它的上层），请在具体的项目文件夹里接管")
            _check_dir(cwd)
            bound = True                                                   # 接管成功后再绑（审查中5：409 / 旧值守在岗时不留绑定）
    held = [str(x) for x in (body.get("leases") or []) if x][:20] + ([lease] if lease else [])   # 本会话已持有的：再说一次接管就是续上，不算冲突
    r = A["takeover_claim"](pid, cwd, str(body.get("client") or ""), str(body.get("host") or ""), body.get("replace") is True, held, body.get("hook") is True)
    if bound:
        try:
            bind_folder(pid, cwd)
        except (ValueError, OSError):
            A["takeover_release"](pid, r["lease"])                         # 绑不上就不算接管成功，退回原状
            raise
    p = PROJ.project_info(A["CFG"], A["HOME"], pid)
    groups = _groups()
    rows = [{"name": _shown_group(c, groups) if c in groups else c, "mode": A["MODE_LABEL"].get(A["group_mode"](c), ""),
             "shared": len(PROJ.projects_of(A["CFG"], c)) > 1} for c in p.get("groups") or []]
    pending = sum(1 for x in A["_open_load"]().values() if A["event_project"](x.get("event") or {"conversation_id": x.get("cid")}) == pid)
    return {"ok": True, "lease": r["lease"], "tid": r["tid"], "project_id": pid, "project_name": name, "groups": rows,
            "replaced": r["replaced"], "again": r["again"], "bound": bound, "pending_items": pending}


def _int(v, default=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _leases(body):
    leases = body.get("leases")
    if not isinstance(leases, dict) or not leases:
        raise ValueError("缺少接管凭据：请先说「这个会话接管 XX 项目」")
    return {str(k): str(v) for k, v in leases.items()}


def session_takeover_post(path, body):
    """POST /api/session/{claim,beat,take,submit} → (状态码, 返回体)。"""
    if A["UPDATE_EXIT"].is_set():
        return 503, {"msg": "助手正在升级，稍后再试"}
    try:
        if path == "/api/session/claim":
            return 200, session_claim(body)
        if path == "/api/session/beat":
            return 200, A["takeover_beat"](_leases(body))
        if path == "/api/session/take":
            return 200, A["takeover_take"](_leases(body), _int(body.get("wait")))
        if body.get("kind") == "approval":                    # Claude 等批准钩子：没有租约，按文件夹找接管中的项目
            return 200, {"ok": True, "told": A["takeover_approval"](str(body.get("cwd") or ""))}
        return 200, A["takeover_submit"](_leases(body), str(body.get("event_id") or ""), str(body.get("kind") or ""),
                                         text=str(body.get("text") or ""), basis=str(body.get("basis") or ""), suggest=str(body.get("suggest") or "draft"),
                                         summary=str(body.get("summary") or ""), files=body.get("files") or "", tests=body.get("tests") or "",
                                         need=str(body.get("need") or ""))
    except A["TakeoverError"] as ex:
        return ex.code, {"msg": str(ex), **({"conflict": True} if ex.code == 409 else {}), **({"lost": True} if ex.code == 410 else {})}
    except ValueError as ex:
        return 400, {"msg": str(ex)}


def _draft_hash(text):
    return A["draft_hash"](text)


def _can_send(x):
    """和操作台卡片上的「发送」按钮同一个判断：只看群（readonly_groups）不能从这里发。"""
    ev, cid = (x or {}).get("event") or {}, (x or {}).get("cid")
    return bool(A["can_reply"](cid, {**ev, "conversation_id": cid} if ev or cid else None))


def session_items(project=""):
    """list_items 用的精简数据：只回编号、项目、群、发送人、原话摘要、草稿、状态。project 省略或 all（不分大小写）= 全部。
    列全部时「个人」（含私聊）只给编号和状态（hidden），不给原文和草稿；明确要 personal 才给。"""
    project = str(project or "").strip()
    pid = None if project.lower() in ("", "all") else find_project(project)
    items, drafts, groups, now = A["_open_load"](), _drafts(), _groups(), time.time()
    remind = max(1, int(A["CFG"].get("remind_after_minutes") or 120)) * 60
    out = []
    for no, x in sorted(items.items(), key=lambda kv: kv[1].get("ts", 0), reverse=True):
        if x.get("kind") == "execution":
            continue
        p = _proj_of(x.get("cid"))
        if pid is not None and p != pid:
            continue
        ev, draft = x.get("event") or {}, (drafts.get(no) or {}).get("draft", "")
        if pid is None and p == PROJ.PERSONAL:
            out.append({"no": no, "project": p, "project_name": _proj_name(p), "hidden": True})
            continue
        can_send = _can_send(x)
        status = ("草稿待发" if draft else "要你判断") + ("" if can_send else "（只看，不能从这里发）")
        if now - x.get("ts", now) > remind:
            status += "（超时没处理）"
        out.append({"no": no, "project": p, "project_name": _proj_name(p), "group": _shown_group(x.get("cid"), groups) or "私聊",
                    "who": x.get("who") or ev.get("sender") or "", "text": str(ev.get("content") or x.get("what") or "")[:120],
                    "draft": draft, "draft_hash": _draft_hash(draft) if draft else "", "status": status, "can_send": can_send,
                    "at": str(ev.get("create_time") or "")[5:16] or x.get("at") or ""})
    plist = [{"id": k, "name": v.get("name") or k} for k, v in (A["CFG"].get("projects") or {}).items()] + [{"id": PROJ.PERSONAL, "name": "个人"}]
    return {"projects": plist if pid is None else [r for r in plist if r["id"] == pid], "items": out}


NO_RE = r"#(?:\d{4}-\d+|[A-Za-z0-9]{3,8})"


def _no_such(no):
    return f"没有这个编号：{no}（用 list_items 看现有的编号）"


def _session_no(no):
    """会话里的编号：1130-5 / #1130-5 都认；格式不对返回 None。"""
    no = str(no or "").strip() if isinstance(no, str) else ""
    no = no if no.startswith("#") else "#" + no
    return no if re.fullmatch(NO_RE, no) else None


def _handled_text(no):
    rec = next((r for r in reversed(A["console_closed_records"]()) if r.get("no") == no), None)
    if not rec:
        return _no_such(no)
    where = rec.get("via") or ("钉钉原会话" if str(rec.get("why", "")).startswith("你已在该会话回复") else "")
    return f"{no} 已经在{where or '别处'}处理过了（{str(rec.get('why') or '')[:60]}），没有重复发送。"


def _gone_text(no):
    rec = next((r for r in reversed(A["console_closed_records"]()) if r.get("no") == no), None) or {}
    return f"{no} 已在别处处理（{str(rec.get('why') or '已发出或已作废')[:60]}），这次没有发送，不要重复发。"


def _changed(no, draft, personal=False):
    if personal:
        return {"msg": f"{no} 的草稿在你看过之后改过了，没有发送。新的 draft_hash={_draft_hash(draft)}；"
                       '这是个人 / 私聊事项，这里不显示草稿内容，用户要看时用 list_items project="personal"。', "draft_hash": _draft_hash(draft)}
    return {"msg": f"{no} 的草稿在你看过之后改过了，没有发送。最新草稿如下，确认后带上新的 draft_hash 再发：",
            "draft": draft, "draft_hash": _draft_hash(draft)}


def session_act(no, action, text="", draft_hash="", cwd=""):
    """会话里处理一件事。和操作台同一把锁、同一套指令；另外：已处理过的说明在哪处理的，草稿被改过就不发并给出最新草稿。"""
    raw, no = no, _session_no(no)
    if not no:
        return {"msg": _no_such(str(raw or "").strip() or "（空）")}
    if action not in SESSION_ACTIONS:
        return {"msg": "操作不对，只能是：" + "、".join(SESSION_ACTIONS)}
    with ACTION_LOCKS_GUARD:
        lock = ACTION_LOCKS.setdefault(no, threading.Lock())
    if not lock.acquire(blocking=False):
        return {"msg": "这条消息正在处理，请勿重复操作"}
    try:
        x = A["_open_load"]().get(no)
        f, d = A["draft_by_no"](no)
        if not x and not f:
            return {"msg": _handled_text(no)}
        draft = (d or {}).get("draft", "")
        cid = (x or {}).get("cid") or ((d or {}).get("event") or {}).get("conversation_id")
        ev = (x or {}).get("event") or (d or {}).get("event") or {}
        if action in ("send", "edit_send") and not _can_send(x or {"cid": cid, "event": ev}):
            return {"msg": _cant_send_text(no, cid, ev)}
        personal = _proj_of(cid) == PROJ.PERSONAL
        if action == "send" and not f:
            return {"msg": f"{no} 还没有草稿，不能直接发送；要回复请用 edit_send 带上要发的内容"}
        if action == "send" and not draft_hash:
            if personal:                                 # 个人 / 私聊：不在拒绝里带草稿正文，要看用 project="personal"（12-02）
                return {"msg": f"{no} 没有发送：发送要带上 draft_hash（确认发的就是用户看过的这一版）。当前草稿的 draft_hash={_draft_hash(draft)}；"
                               '这是个人 / 私聊事项，这里不显示草稿内容，用户要看时用 list_items project="personal"，确认后再带上 draft_hash 发送。',
                        "draft_hash": _draft_hash(draft)}
            return {"msg": f"{no} 没有发送：发送要带上 draft_hash（确认发的就是用户看过的这一版）。当前草稿如下，用户确认后带上这个 draft_hash 再发：",
                    "draft": draft, "draft_hash": _draft_hash(draft)}
        if action == "send" and draft_hash != _draft_hash(draft):
            return _changed(no, draft, personal)
        if action == "drop" and not f:                # 没有草稿的事「跳过」：关掉、不发任何消息，记「跳过，不回复」
            action = "skip"
        if action == "edit_send" and not f:           # 没有草稿的事「改后发」= 操作台的「自己写一段回复」
            action = "reply_new"
        msg = _act(no, action, text, via="session", expect_hash=draft_hash if action == "send" else None)
        if msg == "changed":
            return _changed(no, (A["draft_by_no"](no)[1] or {}).get("draft", ""), personal)
        if msg == "gone":                             # 锁里发现已在别处发出 / 作废：说清楚，不说成「已处理」（12-02）
            return {"msg": _gone_text(no)}
    finally:
        lock.release()
    if msg == "ok":
        _note_session_use(cwd, cid)
    return {"msg": "已处理" if msg == "ok" else msg}


def _suggest_path():
    return _p("logs", "session_suggest.json")


def _suggest_load():
    try:
        d = json.load(open(_suggest_path(), encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _suggest_save(d):
    from package_runtime import atomic_write
    atomic_write(_suggest_path(), json.dumps(d, ensure_ascii=False, indent=1).encode("utf-8"))


def _note_session_use(cwd, cid):
    """在没绑定的文件夹里处理了某项目的事项：记一笔；满 SUGGEST_MIN 次就在项目设置里显示「建议绑定」。不自动绑定。"""
    if not cwd or not os.path.isdir(cwd) or PROJ.too_broad(cwd):     # 在根目录、home 里开的会话不算，不建议绑这么大的范围
        return
    try:
        if PROJ.resolve_dir(A["CFG"], cwd)["match"] != "none":
            return
        pid, path = _proj_of(cid), PROJ.real_dir(cwd)
        with SUGGEST_LOCK:
            d = _suggest_load()
            key = PROJ.norm_dir(path) + "\n" + pid
            rec = d.get(key) or {"path": path, "project": pid, "count": 0}
            rec["count"] = int(rec.get("count") or 0) + 1
            d[key] = rec
            _suggest_save(d)
    except (OSError, ValueError):
        pass


def dir_suggestions():
    out = []
    projects = A["CFG"].get("projects") or {}
    for rec in _suggest_load().values():
        pid = rec.get("project")
        if rec.get("dismissed") or int(rec.get("count") or 0) < SUGGEST_MIN or (pid != PROJ.PERSONAL and pid not in projects):
            continue
        if not os.path.isdir(str(rec.get("path") or "")) or PROJ.resolve_dir(A["CFG"], rec["path"])["match"] == "exact":
            continue
        out.append({"path": rec["path"], "project": pid, "project_name": _proj_name(pid), "count": int(rec["count"])})
    return out


def _drop_suggestions(path):
    n = PROJ.norm_dir(path)
    with SUGGEST_LOCK:
        d = _suggest_load()
        keep = {k: v for k, v in d.items() if PROJ.norm_dir(v.get("path") or "") != n}
        if len(keep) != len(d):
            _suggest_save(keep)


def dismiss_suggestion(pid, path):
    n = PROJ.norm_dir(str(path or ""))
    with SUGGEST_LOCK:
        d = _suggest_load()
        for v in d.values():
            if v.get("project") == pid and PROJ.norm_dir(v.get("path") or "") == n:
                v["dismissed"] = True
        _suggest_save(d)


# 所有响应都带的安全头；页面另加 CSP。
SEC_HEADERS = {"Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}
# 页面里有大量 onclick 等内联事件处理器（模板拼出来的，没法逐个算 hash），上 nonce 就得全部改成 addEventListener，
# 这次不动：脚本仍允许 'unsafe-inline'。能收紧的都收紧：只连本机接口（connect-src 'self'，注入的脚本也没法把数据发到别的网站）、
# 不加载插件、不允许改 <base>、不允许被别的页面用 iframe 套、表单不能提交到别处。
PAGE_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "font-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")


def _cookie_name(port):
    """按端口区分：正式实例和开发实例都在 127.0.0.1 上，cookie 不分端口，同名会互相覆盖。"""
    return f"qa_console_{int(port)}"


def _cookie_header(port, token):
    return f"{_cookie_name(port)}={token}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Strict"


LAN_IP_CACHE = {"ip": "", "t": 0}


def _allowed_hosts():
    """浏览器地址栏里允许出现的主机名（防 DNS 重绑定：别的网站把自己的域名解析到 127.0.0.1 来读接口）。"""
    cfg = A.get("CFG") or {}
    hosts = {"127.0.0.1", "localhost", "::1"}
    for k in ("console_host", "console_url_host"):
        v = str(cfg.get(k) or "").strip().lower()
        if v and v not in ("0.0.0.0", "::"):
            hosts.add(v)
    if lan():
        if time.time() - LAN_IP_CACHE["t"] > 60:
            LAN_IP_CACHE.update(ip=_lan_ip(), t=time.time())
        hosts.add(LAN_IP_CACHE["ip"])
    return hosts


def _host_only(h):
    h = str(h or "").strip().lower()
    if h.startswith("[") and "]" in h:
        return h[1:h.index("]")]
    return h.rsplit(":", 1)[0] if h.count(":") == 1 else h


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _cookie_key(self):
        try:
            c = SimpleCookie(self.headers.get("Cookie") or "")
        except CookieError:
            return ""
        m = c.get(_cookie_name(self.server.server_address[1]))
        return m.value if m else ""

    def _ok(self):
        """密钥三种带法都认：?k=（钉钉提醒里的旧链接、收藏的链接）、X-Key 头（页面和会话工具）、HttpOnly cookie（首次带 k 打开时下发）。
        先编码再比较（非 ASCII 的 k 不再让处理线程抛错）。cookie 只认同源 / 地址栏直接打开的请求，别的网站带不上来。"""
        tok = TOKEN.encode("utf-8")
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        for src, v in (("query", (q.get("k") or [""])[0]), ("header", self.headers.get("X-Key") or ""), ("cookie", self._cookie_key())):
            if v and tok and secrets.compare_digest(str(v).encode("utf-8"), tok):
                if src == "cookie" and (self.headers.get("Sec-Fetch-Site") or "none") not in ("same-origin", "none"):
                    continue
                self._auth = src
                return True
        return False

    def _host_ok(self):
        h = self.headers.get("Host")
        return not h or _host_only(h) in _allowed_hosts()

    def _origin_ok(self):
        """带 Origin 的请求（浏览器发的 POST 都带）必须和 Host 同源；别的网站、本机别的端口上的网页都不行。"""
        o = self.headers.get("Origin")
        return o is None or o.strip().lower() == "http://" + str(self.headers.get("Host") or "").strip().lower()

    def _post_guard(self):
        """所有 POST 的前置检查：返回错误 (状态码, 说明) 或 None。"""
        if not self._host_ok():
            return 403, "访问地址不对：请用提醒群里的链接打开操作台"
        if not (self.headers.get("Content-Type") or "").lower().split(";")[0].strip() == "application/json":
            return 415, "请求格式不对（要求 application/json）"
        if not self._origin_ok():
            return 403, "只接受操作台页面自己发来的请求"
        return None

    def _local(self):
        try:
            return ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            return False

    def _send(self, code, body, ctype="application/json; charset=utf-8", headers=None):
        b = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        for k, v in SEC_HEADERS.items():
            self.send_header(k, v)
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", PAGE_CSP)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _guarded(self, fn):
        """处理线程的最外层兜底：格式不对回 400，其他错回 500，都是 JSON、不带栈和密钥（12-02：原来连接直接断，页面只看到「连接失败」）。"""
        try:
            return fn()
        except (ValueError, TypeError, AttributeError, KeyError) as ex:
            code, msg, kind = 400, "请求内容格式不对", type(ex).__name__
        except Exception as ex:                                            # noqa: BLE001
            code, msg, kind = 500, "助手处理这个请求时出错了，请稍后重试", type(ex).__name__
        try:
            A["log"]("操作台请求出错", self.command, urllib.parse.urlparse(self.path).path, kind)
        except Exception:
            pass
        try:
            self._send(code, json.dumps({"msg": msg}, ensure_ascii=False))
        except OSError:
            pass

    def do_GET(self):
        return self._guarded(self._do_get)

    def do_POST(self):
        return self._guarded(self._do_post)

    def _do_get(self):
        if not self._host_ok():
            return self._send(403, "访问地址不对：请用提醒群里的链接打开操作台。", "text/plain; charset=utf-8")
        if not self._ok():
            return self._send(403, "需要带密钥的链接：在提醒群里找「打开操作台」那条。", "text/plain; charset=utf-8")
        u = urllib.parse.urlparse(self.path)
        if u.path == "/":
            # 带 k 打开（钉钉提醒里的链接、收藏的链接）：顺手下发 HttpOnly cookie，页面随后把地址栏里的 k 去掉，刷新也不用再带
            extra = {"Set-Cookie": _cookie_header(self.server.server_address[1], TOKEN)} if getattr(self, "_auth", "") == "query" else None
            return self._send(200, PAGE, "text/html; charset=utf-8", extra)
        if u.path == "/api/reports":
            rows = [n for n in A["notification_snapshot"](5000) if re.search(r"每日汇报|日报|每日总结|今日总结", str(n.get("title") or ""))]
            return self._send(200, json.dumps([{"time": str(n.get("time", ""))[:16].replace("T", " "), "title": n.get("title"), "text": n.get("text")} for n in rows[:60]], ensure_ascii=False))
        if u.path == "/api/chat":
            return self._send(200, json.dumps(chat(), ensure_ascii=False))
        if u.path == "/api/state":
            return self._send(200, json.dumps(state(), ensure_ascii=False))
        if u.path == "/api/groups":
            return self._send(200, json.dumps([_tag_project({"cid": c, "name": ding_name(c, n)}, c) for c, n in _groups().items()], ensure_ascii=False))
        if u.path == "/api/projects":
            return self._send(200, json.dumps(projects_view(), ensure_ascii=False))
        if u.path == "/api/hookup":                    # 会话接入状态：只读，查命令在后台跑，这里不等
            return self._send(200, json.dumps(hookup_status(), ensure_ascii=False))
        if u.path == "/api/projects/file":
            q = urllib.parse.parse_qs(u.query)
            try:
                r = project_file((q.get("id") or [""])[0], (q.get("kind") or [""])[0])
            except ValueError as ex:
                return self._send(400, json.dumps({"msg": str(ex)}, ensure_ascii=False))
            except OSError:
                return self._send(500, '{"msg":"读取失败，请检查文件权限"}')
            return self._send(200, json.dumps({"ok": True, **r}, ensure_ascii=False))
        if u.path == "/api/projects/members":
            try:
                r = project_members((urllib.parse.parse_qs(u.query).get("id") or [""])[0])
            except ValueError as ex:
                return self._send(400, json.dumps({"msg": str(ex)}, ensure_ascii=False))
            except OSError:
                return self._send(500, '{"msg":"读取失败，请检查文件权限"}')
            return self._send(200, json.dumps({"ok": True, **r}, ensure_ascii=False))
        if u.path == "/api/wizard":
            ensure_role_block()
            v = wizard_view()
            if not v["complete"] or not str(A["CFG"].get("my_user_id") or "").strip():
                v["dws"] = dws_status()
                v["identity"] = fill_identity()
                v["ready"]["name"] = bool(A["CFG"].get("my_name"))
                v["my_name"] = str(A["CFG"].get("my_name") or "")
            return self._send(200, json.dumps(v, ensure_ascii=False))
        if u.path == "/api/monitor":
            ms = A["monitor_settings"]()
            for g in ms.get("groups", []):
                _tag_project(g, g.get("cid"))
            return self._send(200, json.dumps(ms, ensure_ascii=False))
        if u.path == "/api/monitor/dm-recent":
            try:
                result = dm_recent()
            except ValueError as ex:
                return self._send(400, json.dumps({"msg": str(ex)}, ensure_ascii=False))
            return self._send(200, json.dumps(result, ensure_ascii=False))
        if u.path == "/api/monitor/search":
            try:
                result = search_monitor_groups((urllib.parse.parse_qs(u.query).get("q") or [""])[0])
            except ValueError as ex:
                return self._send(400, json.dumps({"msg": str(ex)}, ensure_ascii=False))
            return self._send(200, json.dumps(result, ensure_ascii=False))
        if u.path == "/api/history":
            return self._send(200, json.dumps(history((urllib.parse.parse_qs(u.query).get("cid") or [""])[0]), ensure_ascii=False))
        if u.path == "/api/done":
            return self._send(200, json.dumps(done_detail((urllib.parse.parse_qs(u.query).get("no") or [""])[0]), ensure_ascii=False))
        if u.path == "/api/thread":
            no = (urllib.parse.parse_qs(u.query).get("no") or [""])[0]
            return self._send(200, json.dumps(thread(no), ensure_ascii=False))
        if u.path in ("/api/session/resolve", "/api/session/items"):
            qs = urllib.parse.parse_qs(u.query)
            try:
                r = resolve_project((qs.get("cwd") or [""])[0]) if u.path.endswith("resolve") else session_items((qs.get("project") or [""])[0])
            except ValueError as ex:
                return self._send(400, json.dumps({"msg": str(ex)}, ensure_ascii=False))
            return self._send(200, json.dumps(r, ensure_ascii=False))
        if u.path in ("/api/takeover", "/api/session/events"):   # 4.1 会话接管：仅本机
            if not self._local():
                return self._send(403, '{"msg":"只允许本机调用"}')
            if u.path == "/api/takeover":
                return self._send(200, json.dumps({"projects": A["takeover_status"]()}, ensure_ascii=False))
            qs = urllib.parse.parse_qs(u.query)
            arg = lambda k: (qs.get(k) or [""])[0]
            r = A["takeover_summaries"](arg("project_id"), arg("tid"), _int(arg("after"), -1), _int(arg("wait")))
            return self._send(200, json.dumps(r, ensure_ascii=False))
        if u.path == "/api/session/project":           # 会话里的 project_info：只读，不改文件、不调 AI、不发消息
            qs = urllib.parse.parse_qs(u.query)
            try:
                r = session_project((qs.get("project") or [""])[0], (qs.get("cwd") or [""])[0])
            except ValueError as ex:
                return self._send(400, json.dumps({"msg": str(ex)}, ensure_ascii=False))
            return self._send(200, json.dumps(r, ensure_ascii=False))
        self._send(404, "{}")

    def _do_post(self):
        bad = self._post_guard()
        if bad:
            return self._send(bad[0], json.dumps({"msg": bad[1]}, ensure_ascii=False))
        if not self._ok():
            return self._send(403, "{}")
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n < 0:
                raise ValueError("负数长度")
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, '{"msg": "格式不对"}')
        if not isinstance(body, dict):                                      # 所有接口的请求体都是 {…}
            return self._send(400, '{"msg": "格式不对"}')
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/console/reset_key":
            try:
                new = reset_token()
            except OSError:
                return self._send(500, '{"msg":"重置失败，请检查配置目录权限；原密钥仍有效"}')
            A["log"]("操作台访问密钥已重置")
            return self._send(200, json.dumps({"ok": True, "key": new, "url": url(),
                                               "msg": "已重置。旧链接（包括提醒群里以前的「打开操作台」链接和收藏的旧链接）已经失效；这个页面已换成新密钥。要收藏请用这个新链接："},
                                              ensure_ascii=False), headers={"Set-Cookie": _cookie_header(self.server.server_address[1], new)})
        if path == "/api/notifications":
            if not self._local():
                return self._send(403, '{"msg":"只允许本机桥接调用"}')
            try:
                added = A["record_notification"](body)
            except (ValueError, TypeError) as ex:
                return self._send(400, json.dumps({"msg": str(ex)}, ensure_ascii=False))
            except OSError:
                return self._send(503, '{"msg":"通知尚未落盘，请保留离线记录"}')
            return self._send(200, json.dumps({"ok": True, "added": added}))
        if path == "/api/monitor":
            if not isinstance(body, dict):
                return self._send(400, '{"msg":"监听设置格式不对"}')
            group = body.get("group")
            cid = group.get("cid") if isinstance(group, dict) else None
            if isinstance(group, dict):
                confirmed = group.pop("auto_confirmed", None)               # 只给这里用，不交给 save_monitor_settings
                try:
                    _need_auto_confirm(str(cid or ""), group.get("mode"), confirmed)
                    if group.get("auto_keywords") is not None:
                        group["auto_keywords"] = _clean_keywords(group.get("auto_keywords"))
                except ValueError as ex:
                    return self._send(400, json.dumps({"msg": str(ex)}, ensure_ascii=False))
            candidate = _candidate(cid) if isinstance(cid, str) else None
            if isinstance(cid, str) and cid not in _groups() and not candidate and _stale(cid):
                return self._send(400, json.dumps({"msg": STALE_SEARCH_MSG}, ensure_ascii=False))
            try:
                settings = A["save_monitor_settings"](body, candidate)
                for g in settings.get("groups", []):
                    _tag_project(g, g.get("cid"))
            except (ValueError, TypeError) as ex:
                return self._send(400, json.dumps({"msg": str(ex)}, ensure_ascii=False))
            except OSError:
                return self._send(500, '{"msg":"保存失败，请检查配置目录权限；原设置保留"}')
            return self._send(200, json.dumps({"ok": True, "msg": "已保存，监听将在数秒内按新设置调整；已有任务和草稿保留", "settings": settings}, ensure_ascii=False))
        if path == "/api/projects":
            if not isinstance(body, dict):
                return self._send(400, '{"msg":"项目设置格式不对"}')
            try:
                result = projects_action(body)
            except ValueError as ex:
                return self._send(400, json.dumps({"msg": str(ex), **({"conflict": True} if isinstance(ex, PROJ.DirConflict) else {})}, ensure_ascii=False))
            except OSError:
                return self._send(500, '{"msg":"保存失败，请检查配置目录权限；原设置保留"}')
            return self._send(200, json.dumps({"ok": True, "msg": "已保存", **result, "view": projects_view()}, ensure_ascii=False))
        if path == "/api/wizard":
            if not isinstance(body, dict):
                return self._send(400, '{"msg":"向导格式不对"}')
            try:
                result = wizard_action(body)
            except (ValueError, TypeError) as ex:
                return self._send(400, json.dumps({"msg": str(ex)}, ensure_ascii=False))
            except OSError:
                return self._send(500, '{"msg":"保存失败，请检查配置目录权限；原设置保留"}')
            return self._send(200, json.dumps({"ok": True, **result, "view": wizard_view()}, ensure_ascii=False))
        if path == "/api/draft":
            if not self._local():
                return self._send(403, '{"msg":"只允许本机桥接调用"}')
            try:
                no = A["stage_draft"](body.get("event") or {}, str(body.get("draft") or ""),
                                      str(body.get("reason") or "后台已核查，请本人审核发送"))
            except ValueError as ex:
                return self._send(400, json.dumps({"msg": str(ex)}, ensure_ascii=False))
            return self._send(200, json.dumps({"ok": True, "no": no, "sent": False}, ensure_ascii=False))
        if path == "/api/escalate":
            if not self._local():
                return self._send(403, '{"msg":"只允许本机桥接调用"}')
            event = body.get("event") or {}
            message_id = str(body.get("message_id") or event.get("message_id") or "")
            reason = str(body.get("reason") or "需要本人拍板")[:1000]
            if not message_id or not event.get("conversation_id"):
                return self._send(400, '{"msg":"缺少 message_id 或 conversation_id"}')
            no_hint = A["no_for"](message_id)
            restored = _message_context(no_hint, {"cid": event["conversation_id"], "event": event})["item"]
            event = restored["event"]
            def refresh(items):                                   # 读-改-写在 open.json 的锁里做（12-02）
                existing = next((no for no, x in items.items() if (x.get("event") or {}).get("message_id") == message_id
                                 and x.get("cid") == event["conversation_id"]), None)
                if existing:
                    items[existing]["reason"] = reason
                    items[existing]["kind"] = "escalate"
                    items[existing]["event"] = event
                    items[existing]["what"] = str(event.get("content") or "")[:60]
                    if restored.get("task_key"):
                        items[existing]["task_key"] = restored["task_key"]
                return existing
            no = A["open_update"](refresh) or A["open_add"](event, "escalate", reason)
            brief = f"{event.get('sender', '未知发送人')}：{str(event.get('content') or '')[:240]}"
            A["notify"](f"🔔 {no} 需要你处理", f"{brief}\n原因：{reason}\n原消息 ID：{message_id}\n请在操作台或原会话完成决定。", True)
            return self._send(200, json.dumps({"ok": True, "no": no}, ensure_ascii=False))
        if path == "/api/session/bind":
            if not isinstance(body, dict):
                return self._send(400, '{"msg":"格式不对"}')
            try:
                pid = find_project(body.get("project"))
                got = []
                saved = bind_folder(pid, body.get("path"), body.get("replace") is True, adopted=got)
            except ValueError as ex:
                return self._send(400, json.dumps({"msg": str(ex), **({"conflict": True} if isinstance(ex, PROJ.DirConflict) else {})}, ensure_ascii=False))
            except OSError:
                return self._send(500, '{"msg":"保存失败，请检查配置目录权限；原设置保留"}')
            return self._send(200, json.dumps({"ok": True, "project_id": pid, "path": saved, "msg": f"已把 {saved} 绑定到「{_proj_name(pid)}」" + ("；已用上文件夹里的 " + "、".join(got) if got else "")}, ensure_ascii=False))
        if path in ("/api/session/claim", "/api/session/beat", "/api/session/take", "/api/session/submit"):   # 4.1 会话接管：仅本机 + 租约
            if not self._local():
                return self._send(403, '{"msg":"只允许本机调用"}')
            code, r = session_takeover_post(path, body)
            return self._send(code, json.dumps(r, ensure_ascii=False))
        if path in ("/api/session/ask", "/api/session/answer"):   # 12-08 会话的 ask_owner / owner_answer：仅本机 + X-Key
            if not self._local():
                return self._send(403, '{"msg":"只允许本机调用"}')
            if not isinstance(body, dict):
                return self._send(400, '{"msg":"格式不对"}')
            try:
                if path.endswith("/ask"):
                    r = A["ask_owner_create"](body.get("title"), body.get("text"), body.get("options"), str(body.get("cwd") or ""),
                                              body.get("leases") if isinstance(body.get("leases"), dict) else {}, str(body.get("client") or ""))
                else:
                    r = A["ask_owner_answer"](body.get("qid"), _int(body.get("wait")))
            except ValueError as ex:
                return self._send(400, json.dumps({"msg": str(ex)}, ensure_ascii=False))
            return self._send(200, json.dumps(r, ensure_ascii=False))
        if path == "/api/say":                       # 3.4：以前排在 404 判断后面，聊天框发出去一直没反应
            if not isinstance(body.get("text", ""), str):
                return self._send(400, '{"msg": "内容格式不对"}')
            return self._send(200, json.dumps({"msg": say(body.get("text", ""))}, ensure_ascii=False))
        if path != "/api/act":
            return self._send(404, "{}")
        no, action, text = body.get("no"), body.get("action"), body.get("text", "")
        session = isinstance(body, dict) and body.get("source") == "session"
        if action == "ask" and session:              # 会话里问：编号不存在就直说；来源记成会话
            sno = _session_no(no)
            if not sno or (sno not in A["_open_load"]() and not A["draft_by_no"](sno)[0]):
                return self._send(200, json.dumps({"msg": _handled_text(sno) if sno else _no_such(str(no or "").strip() or "（空）")}, ensure_ascii=False))
            threading.Thread(target=act, args=(sno, action, text, "session"), daemon=True).start()
            return self._send(200, '{"msg": "已经去问 AI 了，答案出来会显示在卡片里，提醒群也会收到"}')
        if action == "ask":                          # 问 AI 要几十秒，后台跑，答案回来后卡片自动更新
            if not isinstance(no, str) or (no not in A["_open_load"]() and not A["draft_by_no"](no)[0]):
                return self._send(200, json.dumps({"msg": "这条消息已处理或不存在，请查看已处理记录"}, ensure_ascii=False))
            threading.Thread(target=act, args=(no, action, text), daemon=True).start()
            return self._send(200, '{"msg": "已经去问 AI 了，答案出来会显示在卡片里，提醒群也会收到"}')
        if session:                                  # Claude / Codex 会话：多了防重复说明、草稿版本核对、绑定建议
            try:
                r = session_act(no, action, text, str(body.get("draft_hash") or ""), str(body.get("cwd") or ""))
            except Exception as ex:
                r = {"msg": "失败：" + type(ex).__name__}
            return self._send(200, json.dumps(r, ensure_ascii=False))
        try:
            msg = act(no, action, text)
        except Exception as ex:                      # 发送失败等：原逻辑已用机器人通知；页面只回通用提示，细节写日志（日志打码）
            A["log"]("操作台操作失败", repr(ex)[:300])
            msg = "操作没完成，请稍后再试；详细原因已写进日志"
        self._send(200, json.dumps({"msg": "已处理" if msg == "ok" else msg}, ensure_ascii=False))


def _quiet(fn):
    try:
        fn()
    except Exception as ex:                                            # noqa: BLE001
        try:
            A["log"]("后台读取本人信息失败", type(ex).__name__)
        except Exception:
            pass


def _lan_ip():
    import socket
    try:
        x = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); x.connect(("223.5.5.5", 80)); ip = x.getsockname()[0]; x.close(); return ip
    except OSError:
        return "127.0.0.1"


def lan():
    """console_host 设成 0.0.0.0（或本机内网 IP）= 允许内网其他电脑打开（比如助手装在 Mac、人在 Windows 上看）。"""
    return (A["CFG"].get("console_host") or "127.0.0.1") not in ("127.0.0.1", "localhost")


def url():
    host = A["CFG"].get("console_url_host") or (_lan_ip() if lan() else "127.0.0.1")
    return f"http://{host}:{int(A['CFG'].get('console_port') or 8765)}/?k={TOKEN}"


START_ERROR = ""


def _port_in_use(port):
    """127.0.0.1:端口 上是不是已经有服务在听（连得上就是被占了）。"""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def start(ns):
    """agent.py 启动时调用。端口被占用（比如开了两个助手）就不开，只记日志。"""
    global TOKEN, A
    if A or not ns.get("CFG", {}).get("console", True):
        return None
    A = ns                                       # 直接用 agent 的全局变量（不拷贝），之后的替换 / 更新都能看到
    TOKEN = _token()
    _wrap_open_close()
    _wrap_open_add()
    _wrap_group_command()
    global START_ERROR
    START_ERROR = ""
    port = int(A["CFG"].get("console_port") or 8765)
    busy = _port_in_use(port)
    host = A["CFG"].get("console_host") or "127.0.0.1"
    try:
        if busy:                                 # macOS 上别人占着 *:端口 时，带 SO_REUSEADDR 绑 127.0.0.1 也能成功：先探测，别悄悄抢
            raise OSError(errno.EADDRINUSE, "已有程序在听 127.0.0.1:%d" % port)
        srv = ThreadingHTTPServer((host, port), H)   # console_host 只给演示用，平时只本机
    except OSError as ex:
        if busy or getattr(ex, "errno", None) == errno.EADDRINUSE:
            START_ERROR = f"操作台端口 {port} 被占用，操作台没开（关掉占用这个端口的程序，或在 config.json 改 console_port 后重启助手）"
        else:                                    # 比如 console_host 填了 "::" 或写错：说真实原因，不说成端口被占用
            START_ERROR = f"操作台没开：监听地址 {host} 用不了（{getattr(ex, 'strerror', None) or type(ex).__name__}），请检查 config.json 里的 console_host 后重启助手"
        A["log"](START_ERROR, repr(ex)[:120])
        return None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    ensure_role_block()
    has_id = bool(str(A["CFG"].get("my_user_id") or "").strip())
    if (not has_id and (A["CFG"].get("role_packages") or _custom_role())) or (has_id and not str(A["CFG"].get("open_dingtalk_id") or "").strip()):
        # 走过向导的人启动时补上本人钉钉用户 ID（提醒要 @ 本人）；已装老用户有 my_user_id 没有 open_dingtalk_id 的也补上（认本人发的消息靠它）。
        # 后台跑，不拖慢启动；已有的值都不改
        threading.Thread(target=lambda: _quiet(fill_identity), daemon=True).start()
    _write_port_file(srv.server_address[1])
    A["log"]("操作台已开", url().split("?")[0])
    return srv


PAGE = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>群消息助手 · 操作台</title>
<meta name="color-scheme" content="light dark">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='8' fill='%233b5bdb'/%3E%3Ctext x='16' y='22' font-size='17' text-anchor='middle' fill='white' font-family='sans-serif'%3E群%3C/text%3E%3C/svg%3E">
<script>try{const t=localStorage.getItem('qa-theme');if(t==='light'||t==='dark')document.documentElement.dataset.theme=t}catch(e){}</script>
<style>
:root{--bg:#f4f5f8;--surface:#fff;--soft:#f7f8fa;--sunken:#eceff4;--border:#e1e5ec;--line:#eceff3;--text:#172033;--muted:#5b6577;--faint:#8a93a3;
--accent:#3b5bdb;--accent-soft:#eaf0ff;--accent-ink:#fff;--amber:#b45f06;--amber-soft:#fff3e0;--red:#c92a2a;--overdue:#e53935;--b-pri:#3b5bdb;--b-pri-h:#364fc7;--b-pri-a:#2f44ad;--b-pri-fg:#fff;--b-st-bg:#fff3e8;--b-st-fg:#9a4a10;--b-st-bd:#fbd5b5;--b-st-h:#ffe8d4;--b-mn-bg:#efeaff;--b-mn-fg:#5b3cc4;--b-mn-bd:#d0bfff;--b-mn-h:#e4dbff;--b-ai-bg:#e2f5fa;--b-ai-fg:#0a6a80;--b-ai-bd:#a5e0ee;--b-ai-h:#cdeef6;--b-dg-fg:#c92a2a;--b-dg-bd:#ffc9c9;--b-dg-h:#fff0f0;--dr-bg:#eef2ff;--dr-bg-f:#f5f7ff;--dr-bd:#c7d2fe;--dr-fg:#4338ca;--overdue-soft:#ffe5e5;--sb:#c7cdd6;--sb-h:#a0a9b7;--red-soft:#ffeded;--green:#2b8a3e;--green-soft:#e9f9ec;
--shadow:0 1px 2px rgba(16,24,40,.06);--shadow-h:0 4px 14px rgba(16,24,40,.10);--shadow-x:0 20px 60px rgba(16,24,40,.22);--mask:rgba(15,23,42,.32);--r:12px;--r-sm:8px;--toast:#172033;--toast-ink:#fff}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#0b0f15;--surface:#131922;--soft:#171e28;--sunken:#1c2430;--border:#283140;--line:#1f2732;--text:#e6eaf1;--muted:#a3adbd;--faint:#7b8698;
--accent:#91a7ff;--accent-soft:#1d2747;--accent-ink:#0b0f15;--amber:#ffc078;--amber-soft:#35270f;--red:#ff8787;--overdue:#ff4d4f;--b-pri:#91a7ff;--b-pri-h:#a5b8ff;--b-pri-a:#7d96f5;--b-pri-fg:#0b0f15;--b-st-bg:#3a2818;--b-st-fg:#ffc896;--b-st-bd:#5c3d22;--b-st-h:#44301d;--b-mn-bg:#2a2350;--b-mn-fg:#c9b8ff;--b-mn-bd:#3d3370;--b-mn-h:#342b63;--b-ai-bg:#0f3340;--b-ai-fg:#8fe3f5;--b-ai-bd:#1a4a5a;--b-ai-h:#144050;--b-dg-fg:#ff8787;--b-dg-bd:#6b2a2e;--b-dg-h:#3a1c20;--dr-bg:#1b2142;--dr-bg-f:#20284f;--dr-bd:#34407a;--dr-fg:#a5b4fc;--overdue-soft:#4a1517;--sb:#3b4555;--sb-h:#5b677b;--red-soft:#3a1c20;--green:#8ce99a;--green-soft:#142c1b;
--shadow:0 1px 2px rgba(0,0,0,.4);--shadow-h:0 6px 22px rgba(0,0,0,.5);--shadow-x:0 20px 60px rgba(0,0,0,.6);--mask:rgba(0,0,0,.5);--toast:#e6eaf1;--toast-ink:#0b0f15}}
:root[data-theme="dark"]{--bg:#0b0f15;--surface:#131922;--soft:#171e28;--sunken:#1c2430;--border:#283140;--line:#1f2732;--text:#e6eaf1;--muted:#a3adbd;--faint:#7b8698;
--accent:#91a7ff;--accent-soft:#1d2747;--accent-ink:#0b0f15;--amber:#ffc078;--amber-soft:#35270f;--red:#ff8787;--overdue:#ff4d4f;--b-pri:#91a7ff;--b-pri-h:#a5b8ff;--b-pri-a:#7d96f5;--b-pri-fg:#0b0f15;--b-st-bg:#3a2818;--b-st-fg:#ffc896;--b-st-bd:#5c3d22;--b-st-h:#44301d;--b-mn-bg:#2a2350;--b-mn-fg:#c9b8ff;--b-mn-bd:#3d3370;--b-mn-h:#342b63;--b-ai-bg:#0f3340;--b-ai-fg:#8fe3f5;--b-ai-bd:#1a4a5a;--b-ai-h:#144050;--b-dg-fg:#ff8787;--b-dg-bd:#6b2a2e;--b-dg-h:#3a1c20;--dr-bg:#1b2142;--dr-bg-f:#20284f;--dr-bd:#34407a;--dr-fg:#a5b4fc;--overdue-soft:#4a1517;--sb:#3b4555;--sb-h:#5b677b;--red-soft:#3a1c20;--green:#8ce99a;--green-soft:#142c1b;
--shadow:0 1px 2px rgba(0,0,0,.4);--shadow-h:0 6px 22px rgba(0,0,0,.5);--shadow-x:0 20px 60px rgba(0,0,0,.6);--mask:rgba(0,0,0,.5);--toast:#e6eaf1;--toast-ink:#0b0f15}
*{box-sizing:border-box;scrollbar-width:thin;scrollbar-color:var(--sb) transparent}
::-webkit-scrollbar{width:8px;height:8px}::-webkit-scrollbar-track,::-webkit-scrollbar-corner{background:transparent}::-webkit-scrollbar-thumb{background:var(--sb);border-radius:99px;border:2px solid transparent;background-clip:padding-box}::-webkit-scrollbar-thumb:hover{background-color:var(--sb-h)}
html,body{margin:0}
body{background:var(--bg);color:var(--text);font:14.5px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;height:100vh;display:flex;flex-direction:column;overflow:hidden;-webkit-font-smoothing:antialiased}
button{font:inherit;color:inherit}:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.sp{flex:1}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;border:1px solid var(--border);background:var(--surface);color:var(--text);border-radius:var(--r-sm);padding:6px 14px;font-size:13.5px;line-height:1.4;cursor:pointer;transition:background .15s,border-color .15s,color .15s;white-space:nowrap}
.btn:hover{border-color:var(--accent);color:var(--accent)}.btn:active{transform:translateY(1px)}
.btn.p{background:var(--accent);border-color:var(--accent);color:var(--accent-ink);font-weight:600;padding:6px 20px}.btn.p:hover{filter:brightness(1.08);color:var(--accent-ink)}
.btn.d{color:var(--red)}.btn.d:hover{border-color:var(--red);background:var(--red-soft)}.btn.dp{background:var(--red);border-color:var(--red);color:#fff}
.btn.g{border-color:transparent;background:transparent;color:var(--muted)}.btn.g:hover{background:var(--sunken);color:var(--text)}
.btn.sm{padding:4px 10px;font-size:13px}.btn:disabled{opacity:.5;cursor:progress}
.link{border:0;background:none;padding:0;color:var(--accent);cursor:pointer;font-size:13px}.link:hover{text-decoration:underline}
.badge{min-width:17px;height:17px;padding:0 5px;border-radius:9px;background:var(--accent);color:var(--accent-ink);font-size:11px;font-weight:700;display:inline-grid;place-items:center;line-height:1}.badge[hidden]{display:none}.badge.red{background:var(--red);color:#fff}
/* 顶栏一行 */
header{flex:none;z-index:5;height:50px;display:flex;align-items:center;gap:5px;padding:0 12px;background:var(--surface);border-bottom:1px solid var(--border)}
.brand{display:flex;align-items:center;gap:8px;font-weight:700;font-size:15px;white-space:nowrap}
.logo{width:26px;height:26px;border-radius:7px;background:var(--accent);color:var(--accent-ink);display:grid;place-items:center;font-size:13px;font-weight:700}
.pill{display:inline-flex;align-items:center;gap:4px;height:26px;padding:0 7px;border-radius:99px;font-size:12px;border:1px solid var(--border);background:var(--surface);color:var(--muted);cursor:pointer;white-space:nowrap;font-variant-numeric:tabular-nums}
.pill:hover{border-color:var(--accent)}.pill b{color:var(--text);font-weight:600}
.dot{width:8px;height:8px;border-radius:50%;background:var(--faint);flex:none}
.d-ok{background:var(--green-soft);color:var(--green);border-color:transparent}.d-ok b{color:var(--green)}.d-ok .dot{background:var(--green)}
.d-warn{background:var(--amber-soft);color:var(--amber);border-color:transparent}.d-warn b{color:var(--amber)}.d-warn .dot{background:var(--amber)}
.d-bad{background:var(--red-soft);color:var(--red);border-color:transparent}.d-bad b{color:var(--red)}.d-bad .dot{background:var(--red)}
.pill.hot{background:var(--overdue);color:#fff;border-color:transparent;font-weight:700}.pill.hot:hover{filter:brightness(1.08);border-color:transparent}.pill.hot[aria-pressed=true]{box-shadow:0 0 0 2px var(--surface),0 0 0 4px var(--overdue)}
#pills{display:flex;gap:3px;flex:none;white-space:nowrap}.pill.hot b{color:#fff}.pill.toggle[aria-pressed=true]{background:var(--overdue);color:#fff;border-color:transparent;font-weight:700}.search{position:relative;flex:none;width:34px;height:32px}.search input{position:absolute;right:0;top:0;width:34px;padding:0 0 0 8px!important;cursor:pointer;transition:width .15s;z-index:1;height:32px;border:1px solid var(--border);border-radius:var(--r-sm);padding:0 12px;font:inherit;font-size:13.5px;background:var(--soft);color:var(--text);outline:none}
.search .sicon{position:absolute;right:0;top:0;width:34px;height:32px;display:grid;place-items:center;font-size:13px;pointer-events:none;z-index:2}.search:not(.open) input:placeholder-shown::placeholder{color:transparent}.search.open .sicon,.search:has(input:not(:placeholder-shown)) .sicon{display:none}.search.open input,.search input:focus,.search input:not(:placeholder-shown){width:300px;z-index:6;padding:0 12px!important;cursor:text}.search input:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft);background:var(--surface)}
.hbtns{display:flex;gap:3px;align-items:center;flex:none}
@media(max-width:1440px){header .ver{display:none}}   /* 加了「安装向导」后顶栏放不下：版本号底部也有，窄了就不在顶栏显示 */
@media(max-width:900px){header{height:auto;min-height:50px;flex-wrap:wrap;padding:6px 12px;row-gap:6px}#pills,.hbtns{flex-wrap:wrap;white-space:normal;flex:1 1 100%;min-width:0}header .sp{display:none}}.hbtns .btn{padding:4px 7px!important;font-size:12.5px!important;gap:4px}.hbtns .btn.ic{padding:4px 7px!important}.hbtns a.btn{text-decoration:none}.hbtns .btn.help{margin-left:2px}.ver{font-size:11px!important;margin-left:2px!important}.hbtns .btn{border-radius:99px;padding:5px 13px;font-size:13px;background:var(--soft);border:1px solid var(--border);color:var(--text)}.hbtns .btn:hover{background:var(--accent-soft);border-color:var(--accent);color:var(--accent)}.hbtns .em{font-size:13px;line-height:1}.ver{color:var(--faint);font-size:12px;white-space:nowrap;margin-left:4px}
.conn{display:none;flex:none;padding:7px 16px;background:var(--red-soft);color:var(--red);font-size:13px}.conn.on{display:block}
/* 主区：三列并排，一眼看全；每列自己滚动 */
main{flex:1;min-height:0;display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;padding:14px 16px 8px}
.col{display:flex;flex-direction:column;min-height:0;background:var(--sunken);border:1px solid var(--line);border-radius:14px;overflow:hidden}
.colh{flex:none;display:flex;align-items:center;gap:8px;padding:11px 14px 9px;width:100%;border:0;background:none;text-align:left;font:inherit;color:inherit}
.colh h2{margin:0;font-size:15px}.colh .sub{color:var(--faint);font-size:12.5px;margin-left:auto;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.cnt{min-width:24px;text-align:center;padding:0 8px;border-radius:99px;font-size:12.5px;font-weight:700;background:var(--surface);color:var(--muted);font-variant-numeric:tabular-nums}
.cnt.hot{background:var(--amber-soft);color:var(--amber)}.cnt.send{background:var(--accent-soft);color:var(--accent)}.cnt.ok{background:var(--green-soft);color:var(--green)}
.colb{flex:1;min-height:0;overflow:auto;padding:2px 10px 10px}
.dtabs{display:flex;gap:2px;padding:2px;background:var(--surface);border-radius:8px;border:1px solid var(--line)}.dtabs button{border:0;background:none;padding:1px 9px;border-radius:6px;font-size:12px;color:var(--muted);cursor:pointer}.dtabs button[aria-pressed=true]{background:var(--green-soft);color:var(--green);font-weight:600}
.tabs{display:flex;align-items:center;gap:4px;border-bottom:1px solid var(--border);margin-bottom:16px}
.tab{border:0;background:none;padding:10px 14px;font-size:15px;color:var(--muted);cursor:pointer;border-bottom:2px solid transparent;margin-bottom:-1px;display:flex;align-items:center;gap:6px}
.tab:hover{color:var(--text)}.tab[aria-selected=true]{color:var(--text);font-weight:600;border-bottom-color:var(--accent)}
.tab .n{font-size:12.5px;font-weight:600;padding:0 7px;border-radius:99px;background:var(--sunken);color:var(--muted);font-variant-numeric:tabular-nums}
.tab[aria-selected=true] .n{background:var(--accent-soft);color:var(--accent)}.tab .n.hot{background:var(--amber-soft);color:var(--amber)}
.tabs .opt{margin-left:auto;font-size:13px;color:var(--muted);display:flex;align-items:center;gap:6px;cursor:pointer;user-select:none}
.hint{color:var(--faint);font-size:12.5px;margin:-6px 0 14px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:var(--r);padding:11px 14px 12px;margin-bottom:10px;box-shadow:var(--shadow);transition:opacity .3s,transform .3s,max-height .35s,margin .35s,padding .35s;overflow:hidden}
.card{border-left:4px solid var(--bar,var(--border))}.k-judge{--bar:var(--amber)}.k-send{--bar:var(--accent)}.k-done{--bar:var(--green)}.card.over{--bar:var(--overdue);border-left-width:5px}.col{border-top:3px solid var(--colbar)}.col-judge{--colbar:var(--amber)}.col-send{--colbar:var(--accent)}.col-done{--colbar:var(--green)}
.card.busy{opacity:.75}
.card.leaving{opacity:0;transform:translateX(16px);max-height:0!important;margin-bottom:0;padding-top:0;padding-bottom:0;border-width:0}
.card.flash{box-shadow:0 0 0 3px var(--accent-soft),var(--shadow-h);border-color:var(--accent)}
.c-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:13px;color:var(--muted)}.av{width:30px;height:30px;border-radius:50%;display:grid;place-items:center;color:#fff;font-weight:600;font-size:12px;flex:none}
.c-head .who{color:var(--text);font-weight:700;font-size:15.5px;letter-spacing:.01em}.c-head .age.late{color:var(--overdue);font-weight:700}.t-over{background:var(--overdue);color:#fff}.over-n{color:var(--overdue);font-weight:700}.c-head .no{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:var(--faint)}
.c-head .right{margin-left:auto;display:flex;gap:12px;align-items:baseline}
.tag{display:inline-flex;align-items:center;border-radius:99px;padding:0 8px;font-size:12px;font-weight:600;line-height:20px;white-space:nowrap}
.t-red{background:var(--red-soft);color:var(--red)}.t-ok{background:var(--green-soft);color:var(--green)}.t-gray{background:var(--sunken);color:var(--muted)}.t-wait{color:var(--amber);background:var(--amber-soft)}.t-blue{background:var(--accent-soft);color:var(--accent)}
.c-msg{margin-top:6px;font-size:14.5px}.clamp{display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.c-meta>div{margin-top:6px;font-size:12.5px;color:var(--muted)}.c-meta b{color:var(--text);font-weight:600}
.c-meta .qa{border-left:3px solid var(--accent);padding-left:10px}
.c-ctx{margin-top:10px;background:var(--soft);border:1px solid var(--line);border-radius:var(--r-sm);padding:8px 12px;max-height:280px;overflow:auto;font-size:13px}
.c-ctx .m{padding:4px 0;border-bottom:1px dashed var(--line)}.c-ctx .m:last-child{border-bottom:0}.c-ctx .m b{font-weight:600}.c-ctx .m .t{color:var(--faint);margin:0 6px;font-size:12px}
.c-ctx .m.anchor{background:var(--amber-soft);border-radius:6px;padding:4px 8px;margin:0 -8px}.c-ctx .m.reply{background:var(--green-soft);border-radius:6px;padding:4px 8px;margin:0 -8px}
.c-edit label{display:block;font-size:12px;color:var(--muted);margin:8px 0 3px}
textarea,input.q{width:100%;border:1px solid var(--border);border-radius:var(--r-sm);padding:8px 11px;font:inherit;font-size:14.5px;background:var(--soft);color:var(--text);outline:none;transition:border-color .15s,box-shadow .15s,background .15s}
textarea{min-height:64px;resize:vertical;line-height:1.6;display:block}textarea:focus,input.q:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft);background:var(--surface)}
.c-acts{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:10px}.c-ask .act{flex:none}.ailab{display:flex!important;align-items:center;gap:5px;font-size:12px!important;font-weight:600;color:var(--dr-fg)!important;margin:10px 0 4px!important}.ailab svg{width:13px;height:13px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}.ailab span{font-weight:400;color:var(--muted)}textarea.ai{background:var(--dr-bg)!important;border:1px solid var(--dr-bd)!important;color:var(--text);border-radius:8px}textarea.ai:hover{border-color:var(--dr-fg)!important}textarea.ai:focus{background:var(--dr-bg-f)!important;border-color:var(--accent)!important;box-shadow:0 0 0 3px var(--accent-soft)!important}.c-acts .ro{flex-basis:100%;font-size:12.5px;color:var(--muted)}.c-acts .sep{flex:1}
.act{display:inline-flex;align-items:center;justify-content:center;gap:5px;height:32px;padding:0 11px;border-radius:6px;border:1px solid transparent;font:inherit;font-size:13.5px;font-weight:500;line-height:1;cursor:pointer;white-space:nowrap;transition:background-color .15s,border-color .15s,color .15s,box-shadow .15s}
.act svg{width:14px;height:14px;flex:none;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.act:active:not(:disabled){transform:translateY(1px)}.act:disabled{opacity:.45;cursor:not-allowed}.act:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.act.send{background:var(--b-pri);border-color:var(--b-pri);color:var(--b-pri-fg);font-weight:600;padding:0 14px;box-shadow:0 1px 2px rgba(16,24,40,.14)}.act.send:hover:not(:disabled){background:var(--b-pri-h);border-color:var(--b-pri-h)}.act.send:active:not(:disabled){background:var(--b-pri-a)}
.act.stash{background:var(--b-st-bg);border-color:var(--b-st-bd);color:var(--b-st-fg)}.act.stash:hover:not(:disabled){background:var(--b-st-h);border-color:var(--b-st-fg)}
.act.done{background:var(--b-mn-bg);border-color:var(--b-mn-bd);color:var(--b-mn-fg)}.act.done:hover:not(:disabled){background:var(--b-mn-h);border-color:var(--b-mn-fg)}
.act.ai{background:var(--b-ai-bg);border-color:var(--b-ai-bd);color:var(--b-ai-fg)}.act.ai:hover:not(:disabled),.act.ai[aria-expanded=true]{background:var(--b-ai-h);border-color:var(--b-ai-fg)}
.act.no{background:transparent;border-color:var(--b-dg-bd);color:var(--b-dg-fg)}.act.no:hover:not(:disabled){background:var(--b-dg-h);border-color:var(--b-dg-fg)}
.c-ask{display:flex;gap:8px;margin-top:10px}.c-ask .q{flex:1}textarea.q.ask{min-height:38px;max-height:160px;resize:vertical;line-height:1.5}.c-ask[hidden],.c-ctx[hidden]{display:none}
.c-status{font-size:13px;margin-top:8px}.c-status:empty{display:none}.c-status.ok{color:var(--green);font-weight:600}.c-status.err{color:var(--red)}.c-status.info{color:var(--muted)}
.spin{width:12px;height:12px;border-radius:50%;border:2px solid currentColor;border-right-color:transparent;animation:spin .7s linear infinite;display:inline-block;vertical-align:-1px;margin-right:6px}@keyframes spin{to{transform:rotate(360deg)}}
.sent{margin-top:10px;background:var(--green-soft);border-radius:10px;padding:8px 10px;white-space:pre-wrap;word-break:break-word;font-size:13.5px;display:-webkit-box;-webkit-line-clamp:6;-webkit-box-orient:vertical;overflow:hidden}.sent .l{display:block;font-size:11px;color:var(--green);font-weight:600;margin-bottom:2px}
.note-card{padding:9px 13px}.note-card .c-msg{font-size:13.5px}.note-card .c-head .who{font-size:14px}
.empty{color:var(--faint);text-align:center;padding:40px 12px;font-size:14px}.empty b{display:block;color:var(--text);font-size:16px;margin-bottom:4px;font-weight:600}
.btn .hi{display:inline-flex;align-items:center;justify-content:center;width:15px;height:15px;margin-right:5px;border:1.5px solid currentColor;border-radius:50%;font-size:10px;font-weight:700;line-height:1;opacity:.75}   /* 帮助用中性色圆圈感叹号，不用红色问号（11-25 本人：红色像出了问题，忍不住点） */
.empty .big{display:block;font-size:40px;line-height:1;margin:8px 0 12px;opacity:.85}   /* 空状态大图标（11-25 本人：旧版有图案更友好） */
.sk{background:var(--surface);border:1px solid var(--border);border-radius:var(--r);padding:16px 18px;margin-bottom:12px}.skeleton{height:11px;border-radius:6px;background:var(--line);margin:8px 0;animation:fade 1.1s ease-in-out infinite alternate}.skeleton.short{width:45%}@keyframes fade{to{opacity:.4}}
.readable{overflow-wrap:anywhere}.readable p{margin:0 0 4px}.readable p:last-child{margin-bottom:0}.mdh{font-weight:700;margin:2px 0 4px}.mdl{margin:2px 0 4px;padding-left:18px}
.mention{color:var(--accent);font-weight:600}.readable a{color:inherit;text-decoration:underline}.readable code{font-size:.92em;background:var(--accent-soft);padding:1px 4px;border-radius:4px}
.foot{flex:none;text-align:center;color:var(--faint);font-size:12px;padding:0 0 8px}
/* 侧边抽屉：每日汇报 / 各群最近消息 / 提醒群对话（次要功能，不占主区） */
.mask{position:fixed;inset:0;background:var(--mask);opacity:0;pointer-events:none;transition:opacity .2s;z-index:9}.mask.on{opacity:1;pointer-events:auto}
aside{position:fixed;top:0;right:0;height:100%;width:min(540px,100%);background:var(--surface);transform:translateX(100%);transition:transform .24s ease;display:flex;flex-direction:column;z-index:10;visibility:hidden}aside.on{transform:none;box-shadow:var(--shadow-x);visibility:visible}
.ah{display:flex;align-items:center;gap:10px;padding:12px 18px;border-bottom:1px solid var(--border)}.ah .t{font-weight:700;font-size:15px}.ah .s{color:var(--muted);font-size:12.5px}
.ab{flex:1;overflow:auto;padding:14px 18px;background:var(--soft)}.af{border-top:1px solid var(--border);padding:12px 18px;display:flex;gap:8px}.af input{flex:1}
.ab .item{background:var(--surface);border:1px solid var(--border);border-radius:var(--r-sm);padding:9px 12px;margin-bottom:8px;font-size:13.5px}.ab .item .w{font-size:12px;color:var(--muted);margin-bottom:2px}
.ab .item.me{background:var(--accent-soft);border-color:transparent;margin-left:48px}.gtabs{display:flex;gap:6px;flex-wrap:wrap;margin:-14px -18px 14px;padding:10px 18px;position:sticky;top:-14px;background:var(--soft);border-bottom:1px solid var(--line);z-index:1}.bub{display:flex;gap:10px;margin-bottom:14px}.bub .av{width:28px;height:28px;font-size:11.5px}.bub .b{background:var(--surface);border:1px solid var(--border);border-radius:4px 12px 12px 12px;padding:8px 12px;max-width:100%;min-width:0}.bub .w{font-size:12px;color:var(--muted);margin-bottom:2px}.bub .w b{color:var(--text);font-weight:600}.bub .w span{color:var(--faint);margin-left:6px}.bub .tx{word-break:break-word;font-size:14px}
/* 会话抽屉：点卡片打开，不加遮罩，主看板照常可点 */
.card{cursor:pointer}.card:hover{box-shadow:0 0 0 1px color-mix(in srgb,var(--accent) 35%,transparent),var(--shadow-h);transform:translateY(-1px)}.card.sel{box-shadow:0 0 0 2px var(--accent),var(--shadow-h)}
#conv{width:min(500px,36vw);z-index:8;border-left:1px solid var(--border)}
@media(max-width:900px){main{grid-template-columns:1fr;grid-auto-rows:minmax(320px,auto);overflow:auto}#conv{width:100%}}
.cf{flex:none;border-top:1px solid var(--border);padding:10px 18px 14px;background:var(--surface)}.cf .cl{font-size:12px;color:var(--muted);margin:0 0 4px}.cf textarea{min-height:80px;max-height:30vh}
.cf .c-status{margin-top:6px}.cnote{margin-top:6px;font-size:12.5px;color:var(--muted);background:var(--surface);border:1px solid var(--border);border-radius:var(--r-sm);padding:8px 11px}.cnote b{color:var(--text)}
.bub .lab{display:inline-block;font-size:11.5px;font-weight:700;color:var(--amber);margin-bottom:2px}
.bub.anchor .b{background:var(--amber-soft);border-color:transparent;box-shadow:0 0 0 2px var(--amber-soft)}.bub.reply .b{background:var(--green-soft);border-color:transparent}.bub.reply .lab{color:var(--green)}
.bub.anchor.pulse .b{animation:pulse 1.6s ease-out 1}@keyframes pulse{0%{box-shadow:0 0 0 0 var(--amber)}100%{box-shadow:0 0 0 10px transparent}}
/* 提示与对话框 */
.toasts{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);display:flex;flex-direction:column;gap:8px;align-items:center;z-index:30;pointer-events:none;max-width:calc(100% - 32px)}
.toast{background:var(--toast);color:var(--toast-ink);padding:9px 16px;border-radius:9px;box-shadow:var(--shadow-h);font-size:13.5px;opacity:0;transform:translateY(10px);transition:opacity .2s,transform .2s}.toast.on{opacity:1;transform:none}.toast.err{background:var(--red);color:#fff}
dialog{max-width:520px;width:calc(100% - 32px);border:1px solid var(--border);border-radius:12px;background:var(--surface);color:var(--text);padding:18px 20px;box-shadow:var(--shadow-x)}dialog::backdrop{background:var(--mask)}
dialog h3{margin:0 0 8px;font-size:16px}dialog textarea{min-height:90px;margin:12px 0 4px}dialog .row{display:flex;gap:8px;justify-content:flex-end;margin-top:12px}
.dhint{color:var(--muted);font-size:13.5px}.preview{margin:12px 0 4px;max-height:220px;overflow:auto;background:var(--accent-soft);border-radius:var(--r-sm);padding:10px 12px;font-size:14px}
#monitorDialog{max-width:760px;max-height:90vh;overflow:auto}#monitorDialog label{display:block;margin:10px 0 6px;font-size:13px}#monitorDialog label.grow{display:flex;font-size:14px}#monitorDialog input[type=time],#monitorDialog select{padding:6px 9px;border:1px solid var(--border);border-radius:var(--r-sm);font:inherit;background:var(--soft);color:var(--text)}
#monitorDialog .btns{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.mhead{display:flex;align-items:center;gap:10px;margin-bottom:4px}.mhead h3{flex:1;margin:0}
.msec{margin-top:16px;padding-top:12px;border-top:1px solid var(--line)}.monitor-row{padding:10px 0;border-bottom:1px solid var(--line)}.monitor-row:last-child{border-bottom:0}.monitor-row .btns{margin-top:8px}.monitor-hint{font-size:12.5px;color:var(--muted);white-space:pre-wrap}.monitor-error{color:var(--red);margin:8px 0;white-space:pre-wrap;font-size:13px}.monitor-error:empty{display:none}
#monitorEditor{margin:14px 0;padding:14px;background:var(--soft);border:1px solid var(--line);border-radius:var(--r)}#monitorEditor h4{margin:0 0 6px}#monitorResults{max-height:190px;overflow:auto}#monitorResults button{display:block;width:100%;text-align:left;margin-top:6px}.askrow{display:flex;gap:8px}.askrow input{flex:1}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
.ptabs{flex:none;display:flex;gap:6px;padding:8px 16px 0;flex-wrap:wrap}.ptabs[hidden]{display:none}.ptabs button{border:1px solid var(--border);background:var(--surface);color:var(--muted);border-radius:99px;padding:3px 12px;font:inherit;font-size:13px;cursor:pointer}.ptabs button b{color:var(--text);margin-left:4px;font-variant-numeric:tabular-nums}.ptabs button[aria-pressed=true]{background:var(--accent-soft);border-color:var(--accent);color:var(--accent)}
.tag.t-proj{background:var(--pc-soft,var(--soft));color:var(--pc-ink,var(--muted))}
#projSec select,#projSec input[type=text],#projSec input[type=password]{padding:6px 9px;border:1px solid var(--border);border-radius:var(--r-sm);font:inherit;background:var(--soft);color:var(--text)}.proj-row{margin:12px 0;padding:12px 14px;border:1px solid var(--line);border-left:4px solid var(--pc,var(--border));border-radius:var(--r-sm);background:var(--surface)}.proj-row .btns{margin-top:8px}
dialog select,dialog input[type=text],dialog input[type=password],dialog input[type=search],dialog input[type=time]{height:32px;padding:0 10px;border:1px solid var(--border);border-radius:var(--r-sm);font:inherit;font-size:13.5px;background:var(--soft);color:var(--text);outline:none;min-width:0;transition:border-color .15s,box-shadow .15s,background .15s}
dialog select:focus,dialog input[type=text]:focus,dialog input[type=password]:focus,dialog input[type=search]:focus,dialog input[type=time]:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft);background:var(--surface)}
dialog .btn{height:32px;padding-top:0;padding-bottom:0}dialog .btn.sm{padding-left:12px;padding-right:12px}
.fld{display:flex;flex-direction:column;gap:6px;margin-top:14px}.fld>label,#monitorDialog .fld>label{margin:0;font-size:13px;font-weight:600;color:var(--muted)}.fld>label small{font-weight:400;color:var(--faint);margin-left:6px}.fld select,.fld input[type=text],.fld input[type=password],.fld input[type=search]{width:100%}
.inl{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:10px}.inl>input,.inl>select{flex:1;min-width:140px}.inl.warn{padding:10px 12px;background:var(--red-soft);border-radius:var(--r-sm);color:var(--text);font-size:13px}.inl.warn span{flex:1;min-width:200px}
.adv{margin-top:12px;font-size:13px;color:var(--muted)}.adv>summary{cursor:pointer;user-select:none;padding:2px 0}.adv>summary:hover{color:var(--accent)}.adv[open]>summary{margin-bottom:2px}
#wizardDialog{max-width:600px;max-height:92vh;overflow:auto;padding:20px 24px}#wizardDialog .mhead{margin-bottom:12px}
.wsteps{list-style:none;display:flex;gap:0;margin:0 0 6px;padding:0}.wsteps li{flex:1;display:flex}.wstep{flex:1;display:flex;align-items:center;gap:8px;border:0;background:none;padding:6px 0;font:inherit;font-size:13.5px;color:var(--faint);text-align:left;cursor:default;position:relative}
.wstep i{flex:none;width:24px;height:24px;border-radius:50%;display:grid;place-items:center;font-style:normal;font-size:12px;font-weight:700;border:1px solid var(--border);background:var(--surface);color:var(--faint)}
.wstep.cur{color:var(--text);font-weight:600}.wstep.cur i{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
.wstep.done{color:var(--muted);cursor:pointer}.wstep.done i{background:var(--accent-soft);border-color:var(--accent);color:var(--accent)}.wstep.done:hover{color:var(--accent)}
.wsteps li:not(:last-child) .wstep::after{content:"";flex:1;height:1px;background:var(--border);margin:0 10px}
.wlead{margin:0 0 4px;color:var(--muted);font-size:13.5px}
.wdone ul{margin:6px 0 14px;padding-left:20px;line-height:1.9;font-size:13.5px}.wdone-h{font-size:16px;font-weight:600}.wdone-h2{font-weight:600;font-size:13.5px}.wdone-warn{margin:0 0 12px;padding:10px 12px;border:1px solid var(--line);border-left:3px solid #d97706;border-radius:var(--r-sm);background:var(--soft);font-size:13.5px}.wdone-warn ul{margin:6px 0 0}
.rrow{display:grid;grid-template-columns:1fr 1fr;gap:8px}.rad{display:flex;align-items:center;gap:8px;padding:9px 12px;border:1px solid var(--border);border-radius:var(--r-sm);background:var(--soft);cursor:pointer;font-size:14px;color:var(--text);margin:0!important;font-weight:500!important}
.rad:has(input:checked){border-color:var(--accent);background:var(--accent-soft);color:var(--accent)}.rad.off{opacity:.5;cursor:not-allowed}.rad input,.chk input,.grow input{margin:0;accent-color:var(--accent)}
.chk{display:flex;align-items:center;gap:8px;padding:6px 10px;border-radius:var(--r-sm);cursor:pointer;font-size:14px}.chk:hover{background:var(--soft)}
.fam{margin-top:14px}.fam>b{font-size:13px;color:var(--muted)}.fam .g2{display:grid;grid-template-columns:1fr 1fr;gap:2px 8px;margin-top:4px}
.wlist{margin-top:10px;max-height:220px;overflow:auto;border:1px solid var(--border);border-radius:var(--r-sm);background:var(--soft)}.wlist:empty{display:none}
.grow{display:flex;align-items:center;gap:10px;padding:8px 12px;border-bottom:1px solid var(--line);cursor:pointer;font-size:14px;margin:0!important}.grow:last-child{border-bottom:0}.grow:hover{background:var(--surface)}.grow .gname{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.picked{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}.picked:empty{display:none}.picked .tag{gap:6px;line-height:24px;padding:0 6px 0 10px}.picked button{border:0;background:none;color:inherit;cursor:pointer;font-size:14px;padding:0 2px;line-height:1}
.wfoot{display:flex;gap:8px;align-items:center;margin-top:20px;padding-top:14px;border-top:1px solid var(--line)}
.ed-box{margin-top:10px;padding:12px;background:var(--soft);border:1px solid var(--line);border-radius:var(--r-sm)}.ed-ta{width:100%;box-sizing:border-box;min-height:320px;margin-top:8px;padding:8px 10px;border:1px solid var(--border);border-radius:var(--r-sm);font:inherit;font-size:13.5px;line-height:1.55;background:var(--surface);color:var(--text);outline:none;resize:vertical}.ed-ta:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}
.ed-wrap{margin-top:8px;overflow-x:auto;max-width:100%}.ed-tb{width:100%;min-width:620px;border-collapse:collapse;table-layout:fixed}.ed-tb th:nth-child(1){width:16%}.ed-tb th:nth-child(2){width:19%}.ed-tb th:nth-child(4){width:17%}.ed-tb th:nth-child(5){width:58px}.ed-tb th{text-align:left;font-size:12.5px;font-weight:600;color:var(--muted);padding:0 6px 4px 0;white-space:nowrap}.ed-tb td{padding:0 6px 6px 0;vertical-align:top}.ed-tb td:last-child,.ed-tb th:last-child{padding-right:0;white-space:nowrap}.ed-tb input[type=text]{width:100%;box-sizing:border-box}.ed-tb .tag{margin-top:6px;display:inline-block}.ed-demo{font-size:12px;color:var(--faint);margin:2px 0 0}
.prow-h{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.prow-h b{font-size:14.5px}.proj-add{margin-top:14px;padding:14px;background:var(--soft);border:1px solid var(--line);border-radius:var(--r)}.proj-add>b{font-size:14px}
.pe{margin:6px 0 0}.pgrp{display:flex;gap:8px;align-items:center;margin-top:8px}.pgrp span{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:13.5px}.pgrp select{width:190px;flex:none}
.ptabs button{height:32px;padding:0 14px}
/* 项目颜色：8 种色相（.pc0～.pc7），个人用中性灰（.pcn）。底色用 color-mix 跟着亮 / 暗主题走，文字色在项目色里掺一点正文色，两种主题都看得清 */
.pc0{--pc:#3b6fe0}.pc1{--pc:#1f9d55}.pc2{--pc:#e0780f}.pc3{--pc:#8a4fd8}.pc4{--pc:#dc3b4b}.pc5{--pc:#0e9bb5}.pc6{--pc:#d0449a}.pc7{--pc:#9a8a12}.pcn{--pc:var(--faint)}
.pc0,.pc1,.pc2,.pc3,.pc4,.pc5,.pc6,.pc7,.pcn{--pc-soft:color-mix(in srgb,var(--pc) 15%,var(--surface));--pc-ink:color-mix(in srgb,var(--pc) 62%,var(--text))}
.pdot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--pc,var(--faint));margin-right:6px;vertical-align:1px}
.ptabs button.pt[aria-pressed=true]{background:var(--pc-soft);border-color:var(--pc);color:var(--pc-ink)}
.card.pbar{position:relative}.card.pbar::before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--pc)}
.pchip{display:inline-block;padding:1px 11px;border-radius:99px;background:var(--pc-soft,var(--sunken));color:var(--pc-ink,var(--text));font-size:14px}
.rcs{display:flex;flex-direction:column;gap:8px;margin-top:2px}#monitorDialog .rad{display:flex}.rad.cd{align-items:flex-start;padding:10px 12px}.rad.cd input{margin-top:3px;flex:none}.rad.cd>span{display:flex;flex-direction:column;gap:2px;min-width:0}.rad.cd small{font-weight:400;color:var(--muted);font-size:12.5px}.rad.cd .tag{margin-left:6px;font-weight:500}
.q-h{font-weight:600;font-size:13px;color:var(--muted);margin:16px 0 6px}
.fld textarea{margin:0;min-height:72px}
[hidden]{display:none!important}   /* 带 display 的类（.fld 等）会盖掉 hidden 属性：半自动的关键词框没选也露出来 */
.sdot{width:7px;height:7px;border-radius:50%;background:var(--amber);flex:none}.sbar{flex:none;display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:6px 16px;background:var(--amber-soft);color:var(--amber);font-size:13px;font-weight:500}.sbar span{flex:1;min-width:200px}.sbar[hidden]{display:none}
.warnbox{margin-top:12px;padding:10px 12px;border-radius:var(--r-sm);background:var(--amber-soft);color:var(--amber);font-size:13px;font-weight:500}.warnbox .chk{color:var(--text);font-weight:400}
.t-todo{background:var(--amber-soft);color:var(--amber);font-weight:500}.ed-tb td{vertical-align:top}.ed-tb .ed-tags{display:flex;gap:6px;width:max-content;white-space:nowrap;margin:4px 0 2px}.ed-tb .ed-tags:empty{display:none}.ed-tb .ed-tags .tag{white-space:nowrap}
.ed-tags{display:flex;flex-wrap:wrap;gap:4px;margin-top:4px}.ed-tags:empty{display:none}.ed-tb .ed-tags .tag{margin-top:0;line-height:18px;font-size:11.5px;white-space:normal}
.ed-sum{margin-top:10px;padding:8px 11px;border-radius:var(--r-sm);background:var(--accent-soft);font-size:13px}.ed-sum:empty{display:none}
</style></head><body>
<header>
<div class="brand"><span class="logo">群</span>操作台</div>
<span id="pills"><span class="pill"><span class="dot"></span>连接中…</span></span>
<span class="sp"></span>
<label class="search"><span class="sicon" aria-hidden="true">🔍</span><input id="taskSearch" onfocus="this.parentNode.classList.add('open')" onblur="this.parentNode.classList.remove('open')" type="search" aria-label="搜索" placeholder="搜索人、群、编号、内容" title="搜索（点一下展开）" oninput="taskQuery=this.value;render()"></label>
<div class="hbtns">
<button class="btn" onclick="openChat()"><span class="em" aria-hidden="true">💬</span>提醒群对话 <span class="badge" id="chatBadge" hidden></span></button>
<button class="btn" onclick="openReports()"><span class="em" aria-hidden="true">📋</span>每日汇报</button>
<button class="btn" id="wzBtn" onclick="openSetup()"><span class="em" aria-hidden="true">🧭</span>安装向导<span class="sdot" id="wzDot" hidden></span></button>
<button class="btn" onclick="openMonitor()"><span class="em" aria-hidden="true">⚙️</span>监听设置</button>
<button class="btn ic" id="notif" style="display:none" title="开启桌面通知" aria-label="开启桌面通知"><span class="em" aria-hidden="true">🔔</span></button>
<button class="btn ic" id="themeBtn" onclick="cycleTheme()" aria-label="切换外观"></button>
<span class="ver" id="ver"></span>
<a class="btn help" href="__HELP_URL__" target="_blank" rel="noopener" title="使用帮助（新标签页打开）"><span class="hi" aria-hidden="true">!</span>帮助</a>
</div></header>
<div class="conn" id="conn" role="alert">连接中断，正在重试…</div>
<div class="sbar" id="setupBar" hidden><span id="setupTxt"></span><button class="btn p sm" onclick="openSetup()">继续设置</button><button class="btn g sm" onclick="setupHide()" aria-label="先隐藏这条提示" title="先隐藏（本次打开期间不再显示）">×</button></div>
<nav class="ptabs" id="ptabs" aria-label="项目" hidden></nav>
<main>
<section class="col col-judge" aria-labelledby="h-judge"><div class="colh"><h2 id="h-judge">要你判断</h2><span class="cnt" id="c-judge">0</span><span class="sub">拿不准、要你决定的</span></div><div class="colb" id="L-judge"><div class="sk"><div class="skeleton short"></div><div class="skeleton"></div><div class="skeleton"></div></div><div class="sk"><div class="skeleton short"></div><div class="skeleton"></div></div></div></section>
<section class="col col-send" aria-labelledby="h-send"><div class="colh"><h2 id="h-send">草稿待发</h2><span class="cnt" id="c-send">0</span><span class="sub">AI 写好了，你点头才发</span></div><div class="colb" id="L-send"><div class="sk"><div class="skeleton short"></div><div class="skeleton"></div><div class="skeleton"></div></div></div></section>
<section class="col col-done" aria-labelledby="h-done"><div class="colh"><h2 id="h-done">已处理</h2><span class="cnt ok" id="c-done">0</span><span class="dtabs" id="dtabs"></span><span class="sub" id="doneSub"></span></div><div class="colb" id="L-done"></div></section>
</main>
<div class="foot" id="foot">群消息助手 · 作者：梦无矶</div>
<div class="mask" id="mask" onclick="closeAll()"></div>
<aside id="conv" aria-labelledby="ctitle"><div class="ah"><span id="cav"></span><div><div class="t" id="ctitle"></div><div class="s" id="csub"></div></div><span class="sp"></span><button class="btn g" onclick="closeConv()">关闭</button></div><div class="ab" id="cbody"></div><div class="cf" id="cfoot"></div></aside>
<aside id="panel" role="dialog" aria-modal="true" aria-labelledby="ptitle"><div class="ah"><div><div class="t" id="ptitle"></div><div class="s" id="psub"></div></div><span class="sp"></span><button class="btn g" onclick="closeAll()">关闭</button></div><div class="ab" id="pbody"></div></aside>
<aside id="chatPanel" role="dialog" aria-modal="true" aria-labelledby="chatTitle"><div class="ah"><div><div class="t" id="chatTitle">提醒群对话</div><div class="s">和钉钉提醒群里看到的同一段对话。在这里发 = 以你的身份发到提醒群</div></div><span class="sp"></span><button class="btn g" onclick="closeAll()">关闭</button></div>
<div class="ab" id="chatBody"></div>
<div class="af"><input class="q" id="chatInput" placeholder="对助手说，例如「待回复」「#编号 已处理：在钉钉里回过了」" onkeydown="if(event.key==='Enter'&&!event.isComposing)sendChat()"><button class="btn p" id="chatSend" onclick="sendChat()">发送</button></div></aside>
<div class="toasts" id="toasts" role="status" aria-live="polite"></div>
<dialog id="actionDialog" aria-labelledby="actionTitle"><h3 id="actionTitle"></h3><div id="actionHint" class="dhint"></div><div id="actionPreview" class="preview readable" hidden></div><textarea id="actionNote" placeholder="例如：我已在群里回复，后续等待研发提供样本"></textarea><div class="row"><button class="btn" id="actionCancel">取消</button><button class="btn p" id="actionOK">确认</button></div></dialog>
<dialog id="wizardDialog" aria-labelledby="wzTitle"><div class="mhead"><h3 id="wzTitle">安装向导</h3><button class="btn g" onclick="wzClose()">稍后再说</button></div>
<ol class="wsteps" id="wzSteps"></ol><div id="wzError" class="monitor-error" role="alert"></div><div id="wzBody"></div><div class="wfoot" id="wzFoot"></div></dialog>
<dialog id="monitorDialog" aria-labelledby="monitorTitle"><div class="mhead"><h3 id="monitorTitle">监听设置</h3><button class="btn g" onclick="$('monitorDialog').close()">关闭</button></div>
<p class="monitor-hint">调整群消息助手的监听群和每日时段。群回复默认都要你确认后才发；只有你自己给某个群开了半自动或自动回复，助手才会直接发。你另外配置的值守脚本按各自规则运行。</p>
<div id="monitorError" class="monitor-error" role="status"></div>
<div><label>每日监听时间 <span id="monitorTimezone" class="monitor-hint"></span></label><div class="btns"><input type="time" id="monitorStart" aria-label="监听开始时间"> 至 <input type="time" id="monitorEnd" aria-label="监听结束时间"><label style="margin:0;display:flex;gap:6px;align-items:center"><input type="checkbox" id="monitorAllDay" onchange="monitorAllDayChanged()"> 全天监听</label><button class="btn p" id="monitorTimeSave" onclick="saveMonitorTime()">保存时段</button></div>
<p class="monitor-hint">结束早于开始表示跨午夜。时间外暂停监听群和私聊，提醒群里你的指令照常处理，操作台保持可用；已开始的任务继续完成，恢复后补读。电脑需保持开机，助手需保持运行。</p></div>
<div class="msec"><div class="btns"><b style="flex:1">监听的群</b><button class="btn p sm" onclick="newMonitorGroup()">新增监听群</button></div><div id="monitorGroups"></div></div>
<div class="msec" id="dmSec"><b>私聊</b><p class="monitor-hint" style="margin:4px 0 8px">要不要让助手也留意别人私聊你的消息。</p><div id="dmBody"></div></div>
<div class="msec" id="projSec"><div class="btns"><b style="flex:1">项目</b><button class="btn" onclick="reopenWizard()">打开安装向导（添加岗位、项目、群）</button></div>
<div id="projError" class="monitor-error" role="alert"></div>
<div id="hookup" class="monitor-hint" style="margin:6px 0 10px"></div>
<div id="projList"></div>
<div class="proj-add"><b>新建项目</b>
<div class="fld" style="margin-top:8px"><label for="projNew">项目名称</label><input type="text" id="projNew" maxlength="40" placeholder="例如：项目" onkeydown="onEnter(event,()=>createProject($('projCreate')))"></div>
<div class="fld"><label for="projPkg">项目资料<small>公司已整理好的规则和人员表</small></label><select id="projPkg"><option value="">空白（规则和人员表自己填）</option></select></div>
<details class="adv"><summary>高级：同事发给我一个项目资料文件夹</summary><div class="fld"><label for="projDir">文件夹位置<small>里面要有 工作手册.md 和 people.json；填了就用这个文件夹</small></label><input type="text" id="projDir"></div></details>
<div class="btns" style="margin-top:14px"><button class="btn p" id="projCreate" onclick="createProject(this)">新建项目</button></div></div>
<div class="btns" style="margin-top:16px"><label for="projParallel" style="margin:0">同时处理的项目数</label><select id="projParallel" aria-label="同时处理的项目数"><option>1</option><option>2</option><option>3</option><option>4</option><option>5</option></select><button class="btn sm" id="projParallelSave" onclick="saveParallel(this)">保存</button></div>
<p class="monitor-hint">不同项目的消息可以同时处理，同一项目内仍按顺序；可选 1～5。</p></div>
<div id="monitorEditor" hidden><h4 id="monitorEditorTitle">新增监听群</h4><div id="monitorSearchBox"><label for="monitorQuery">搜索钉钉群</label><div class="askrow"><input class="q" id="monitorQuery" placeholder="输入群名关键词" maxlength="100" onkeydown="if(event.key==='Enter')searchMonitorGroups()"><button class="btn" id="monitorSearch" onclick="searchMonitorGroups()">搜索</button></div><div id="monitorSearchHint" class="monitor-hint"></div><div id="monitorResults"></div></div>
<p id="monitorChosen" class="monitor-hint"></p><div id="monitorHandling"></div><label for="monitorRule" style="margin-top:16px">补充说明（选填）<small class="monitor-hint"> 这个群里特别要留意什么</small></label><textarea id="monitorRule" maxlength="2000" placeholder="例如：关注发版、接口变更，以及涉及我的验收安排。留空则沿用已有规则。"></textarea>
<label style="display:flex;gap:6px;align-items:center"><input type="checkbox" id="monitorPaused"> 暂停监听此群</label><div class="btns"><button class="btn p" id="monitorGroupSave" onclick="saveMonitorGroup()">保存监听群</button><button class="btn" onclick="$('monitorEditor').hidden=true">取消</button></div></div>
<div class="msec" id="keySec"><div class="btns"><b style="flex:1">访问密钥</b><button class="btn sm d" id="keyReset" onclick="resetKey(this)">重置访问密钥</button></div><div class="monitor-hint">操作台链接里带着访问密钥。怀疑链接被别人看到时可以重置：旧链接（包括提醒群里以前的「打开操作台」链接）立即失效，这个页面自动换成新密钥。</div><div id="keyMsg" class="monitor-hint" role="status"></div></div>
</dialog>
<script>
// 密钥：链接里带 k 就存进本标签页的 sessionStorage，然后从地址栏去掉（不留在历史记录、截图和 Referer 里）；之后接口都用 X-Key 头带。
let K=(()=>{const q=new URLSearchParams(location.search),k=q.get('k')||'';let s='';try{if(k)sessionStorage.setItem('qa-k',k);else s=sessionStorage.getItem('qa-k')||''}catch(e){}
if(k){q.delete('k');try{history.replaceState(null,'',location.pathname+(q.toString()?'?'+q.toString():'')+location.hash)}catch(e){}}return k||s})();
let S=null,tab=null,onlyOver=false,taskQuery='',seen=new Set(),first=true,lastFocus=null,hsel=null;
const notes={},pendingActions=new Set(),gone=new Set(),edits={},ui={},doneCache=new Map(),expanded=new Set();
const $=id=>document.getElementById(id);
const U=no=>ui[no]||(ui[no]={});
const COLORS=['#3360e6','#1c8a4a','#c27a00','#8a4fd8','#d23b3b','#0f8f9e','#c2477d','#5b6b86'];
function av(n){n=String(n||'?');let h=0;for(const ch of n)h=(h*31+ch.charCodeAt(0))>>>0;return `<span class="av" style="background:${COLORS[h%COLORS.length]}" aria-hidden="true">${esc(n.replace(/[-_ ].*/,'').slice(-2))}</span>`}
function toast(t,type){t=String(t||'');type=type||(/失败|错误|超时|未确认|没发出去|中断|不对|为空|请填写|已失效|没找到|勿重复/.test(t)?'err':'');
const box=$('toasts'),x=document.createElement('div');x.className='toast '+type;x.textContent=t;box.appendChild(x);while(box.children.length>3)box.firstChild.remove();
requestAnimationFrame(()=>x.classList.add('on'));setTimeout(()=>{x.classList.remove('on');setTimeout(()=>x.remove(),250)},type==='err'?5000:2800)}
async function api(p,b){const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),b?90000:15000);try{const h=K?{'X-Key':K}:{};const r=await fetch(p,b?{method:'POST',headers:{...h,'Content-Type':'application/json'},body:JSON.stringify(b),signal:controller.signal}:{cache:'no-store',headers:h,signal:controller.signal});if(!r.ok){let m='';try{m=(await r.json()).msg||''}catch(e){}throw Error(r.status===403?'操作台授权已失效，请重新打开本人链接':m||'助手返回错误 '+r.status)}return await r.json()}finally{clearTimeout(timer)}}
function errText(e){return e&&e.name==='AbortError'?'助手响应超时':(e&&e.message)||'连接失败'}
// 钉钉消息里的 Markdown 按人看的样子显示（标题、加粗、链接、代码、列表、换行），不显示 ### / ** / [](…) 原样符号
// <md-render>（tests/test_console_xss.py 把这一段抽出来在 node 里跑）
// 一遍扫完：代码、加粗、Markdown 链接、@某人、裸链接用同一个带分支的正则 + 回调，输出不再被二次扫描（12-02 审查：二次替换能打断 href 引号）。
// 链接只认 http(s)://，且还原实体后不能含空白、引号、尖括号；不合格的原样当文字显示。
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const unesc=s=>String(s).replace(/&(amp|lt|gt|quot|#39);/g,(m,k)=>({amp:'&',lt:'<',gt:'>',quot:'"','#39':"'"}[k]));
// 提及 <@openDingtalkId> 显示成 @姓名（名字表 AT 随 /api/state 下发，12-07）；认不出的才写 @某人。名字一律转义。
let AT={};
// 摘要截到 60 字时可能把末尾的 <@id 截断（没有 >）：按前缀认人（12-08 本人：操作台还是一串 ID）。
const atName=id=>{if(Object.prototype.hasOwnProperty.call(AT,id)&&AT[id])return AT[id];const k=id.length>=8&&Object.keys(AT).find(x=>x.startsWith(id));return (k&&AT[k])||'某人'};
const atText=s=>String(s??'').replace(/<@([^\s<>]+)(?:>|$)/g,(m,id)=>'@'+atName(id));
function safeUrl(u){u=unesc(u);return /^https?:\/\/[^\s"'<>\\`]+$/i.test(u)?u:''}
const mdLink=(u,label)=>`<a href="${esc(u)}" rel="noopener noreferrer" target="_blank">${label}</a>`;
const MD_SRC='`([^`\\n]+)`|\\*\\*([^*\\n]+)\\*\\*|\\[([^\\[\\]\\n]+)\\]\\(([^)\\s]+)\\)|&lt;@([^\\s&]+)&gt;|https?:\\/\\/(?:[^\\s<>"\'&]|&amp;)+';
function inline(t){return String(t).replace(new RegExp(MD_SRC,'g'),(m,code,bold,label,href,at)=>{
if(code!==undefined)return '<code>'+code+'</code>';
if(bold!==undefined)return '<strong>'+inline(bold)+'</strong>';
if(label!==undefined){const u=safeUrl(href);return u?mdLink(u,label):m}
if(at!==undefined)return '<span class="mention">@'+esc(atName(unesc(at)))+'</span>';
const u=safeUrl(m);return u?mdLink(u,m):m})}
const MD_MAX=20000;
function readable(text){let s=String(text||'');if(s.length>MD_MAX)s=s.slice(0,MD_MAX)+'\n（内容太长，只显示前 2 万字）';const L=esc(s.replace(/\r/g,'')).split('\n');let out='',list=false;
for(const raw of L){const l=raw.trim();if(!l){if(list){out+='</ul>';list=false}continue}
let m=l.match(/^#{1,6}\s+(.*)$/);if(m){if(list){out+='</ul>';list=false}out+='<div class="mdh">'+inline(m[1])+'</div>';continue}
m=l.match(/^(?:[-*•]|\d+[.、)])\s+(.*)$/);if(m){if(!list){out+='<ul class="mdl">';list=true}out+='<li>'+inline(m[1])+'</li>';continue}
if(list){out+='</ul>';list=false}out+='<p>'+inline(l)+'</p>'}
return out+(list?'</ul>':'')}
// </md-render>
function execLabel(status){return {committed:'待执行',starting:'正在启动',interrupted:'执行中断待核实',running:'执行中',waiting_resources:'等待前置',waiting_dependency:'等待配合',completed:'已完成',done:'已完成',failed:'执行异常',declined:'已拒接'}[status]||status||''}
function matches(c){return !taskQuery||[c.no,c.who,c.group,c.text,c.what,c.draft,c.sent,c.reason,c.why,c.title,c.display_text].some(x=>String(x||'').toLowerCase().includes(taskQuery.trim().toLowerCase()))}
function setHTML(el,h){if(el&&el._h!==h){el.innerHTML=h;el._h=h;return true}return false}
function parseAt(s){s=String(s||'');const n=new Date();let m=s.match(/(\d{4})-(\d{1,2})-(\d{1,2})[T ](\d{1,2}):(\d{2})/);if(m)return new Date(+m[1],m[2]-1,+m[3],+m[4],+m[5]);m=s.match(/(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})/);if(m)return new Date(n.getFullYear(),m[1]-1,+m[2],+m[3],+m[4]);m=s.match(/^(\d{1,2}):(\d{2})$/);return m?new Date(n.getFullYear(),n.getMonth(),n.getDate(),+m[1],+m[2]):null}
function rel(s){const d=parseAt(s);if(!d)return esc(s);const m=Math.round((Date.now()-d)/60000),p=x=>String(x).padStart(2,'0'),n=new Date();if(m<1)return '刚刚';if(m<60)return m+' 分钟前';if(d.toDateString()===n.toDateString())return Math.floor(m/60)+' 小时前';n.setDate(n.getDate()-1);if(d.toDateString()===n.toDateString())return '昨天 '+p(d.getHours())+':'+p(d.getMinutes());return (d.getMonth()+1)+'-'+d.getDate()+' '+p(d.getHours())+':'+p(d.getMinutes())}
const isLong=t=>String(t||'').length>150||String(t||'').split('\n').length>4;

let monitorState=null,monitorChoice=null,monitorMatches=[],monitorSearchSeq=0;
function monitorError(text){$('monitorError').textContent=text||''}
function monitorAllDayChanged(){for(const id of ['monitorStart','monitorEnd'])$(id).disabled=$('monitorAllDay').checked}
async function openMonitor(){const d=$('monitorDialog');if(!d.open)d.showModal();loadProjects();monitorError('正在读取设置…');$('monitorEditor').hidden=true;
try{const s=await api('/api/monitor');if(!s.groups)throw Error(s.msg||'无法读取监听设置');monitorState=s;$('monitorStart').value=s.window[0];$('monitorEnd').value=s.window[1];$('monitorAllDay').checked=s.all_day;$('monitorTimezone').textContent='（助手所在电脑：'+s.timezone+'）';monitorAllDayChanged();renderMonitorGroups();dmSync();monitorError('')}catch(e){monitorError(e.message||'连接失败，请稍后重试')}}
function stateTag(s){return /监听中/.test(s)?'t-ok':/暂停/.test(s)?'t-gray':/连接/.test(s)?'t-wait':'t-blue'}
const SC={all:'全部消息',at:'@我或提到我'},MD={draft:'草稿待发',semi:'半自动',auto:'自动回复',readonly:'只提醒',record:'只记录'};
const grpMode=g=>g.mode||(g.readonly?'readonly':'draft'),grpScope=g=>g.scope||'at',pcc=i=>i==null?'pcn':'pc'+i;
const radioVal=n=>(document.querySelector(`input[name="${n}"]:checked`)||{}).value;
const rcOpt=(name,val,cur,label,sub,rec,cb)=>`<label class="rad cd"><input type="radio" name="${name}" value="${val}" ${cur===val?'checked':''}${cb?` onchange="${cb}"`:''}><span><b>${label}${rec===1?'<span class="tag t-ok">推荐</span>':rec===2?'<span class="tag t-wait">不推荐</span>':rec===3?'<span class="tag t-ok">默认</span>':''}</b>${sub?`<small>${sub}</small>`:''}</span></label>`;
// 两个问题：什么时候看（scope）、看到后怎么办（mode）。p 是单选组名前缀，cb 是向导里的状态对象名（编辑器里不需要），full 为真时说明里多一句「以后可以逐个群改」
const AUTO_NOTE='自动发出有三道限制：消息或回复里出现合同、报价、人事、薪资、预算、付款、发票、离职等词时仍留草稿；每个群 10 分钟最多自动回复 3 条；需要你拍板、要承诺时间的事不会自动发。每次自动发出后都会提醒你发了什么。';
// 两个问题：什么时候看（scope）、看到后怎么办（mode，五种）。p 是单选组名前缀，cb 是向导里的状态对象名（编辑器里不需要），full 为真时说明里多一句「以后可以逐个群改」；kw 是半自动关键词文本，ok 是自动回复确认框是否已勾
function handlingH(p,scope,mode,cb,full,kw,ok){const c=k=>cb?`${cb}.${k}=this.value;`:'',m=k=>c(k)+`hdlSync('${p}')`;
return `<div class="q-h" style="margin-top:6px">助手什么时候看${full?'这些群':'这个群'}的消息</div><div class="rcs" role="radiogroup" aria-label="助手什么时候看这个群的消息">${rcOpt(p+'s','at',scope,'只看 @我 或提到我名字的消息（默认）','也包括 @所有人、带我关键词的消息；别人被 @ 的消息助手也会看一眼是否和我有关',0,c('gs').slice(0,-1))}${rcOpt(p+'s','all',scope,'全部消息都看，由助手判断和我有没有关系','普通聊天也会逐条判断，更费额度；消息很多的大群不建议',0,c('gs').slice(0,-1))}</div><div class="q-h">看到和我有关的消息后怎么办</div><div class="rcs" role="radiogroup" aria-label="看到和我有关的消息后怎么办">${rcOpt(p+'m','draft',mode,'草稿待发：写好回复草稿，我确认后才发送','',1,m('gm'))}${rcOpt(p+'m','semi',mode,'半自动：消息里有我指定的关键词才自动回复，其余写草稿等我确认','',0,m('gm'))}${rcOpt(p+'m','auto',mode,'自动回复：助手判断该回就直接发','',2,m('gm'))}${rcOpt(p+'m','readonly',mode,'只提醒我，不写草稿','',0,m('gm'))}${rcOpt(p+'m','record',mode,'只记在操作台里，不提醒','想留意但不想被打扰的群',0,m('gm'))}</div>
<div id="${p}-semi" class="fld" ${mode==='semi'?'':'hidden'}><label for="${p}kw">自动回复的关键词（一行一个）</label><textarea id="${p}kw" maxlength="2500" placeholder="在哪下载\n测试包地址" ${cb?`oninput="${cb}.gk=this.value"`:''}>${esc(kw||'')}</textarea><div class="monitor-hint">消息里出现其中任意一个词，助手才会不经确认直接回复</div></div>
<div id="${p}-auto" ${mode==='auto'||mode==='semi'?'':'hidden'}><div class="warnbox">助手会不经你确认，直接在群里用你的身份发言。半自动只在消息里有上面的关键词时这样做。<label class="chk" style="padding:6px 0 0"><input type="checkbox" id="${p}ok" ${ok?'checked':''} ${cb?`onchange="${cb}.gok=this.checked"`:''}> 我知道助手会直接在群里发言</label></div></div>
<div id="${p}-note" class="monitor-hint" style="margin-top:8px" ${mode==='semi'||mode==='auto'?'':'hidden'}>${AUTO_NOTE}</div><div class="monitor-hint" style="margin-top:8px">除非你选了半自动或自动回复，助手不会自己往群里发消息。${full?'这次勾选的群都用这个方式，之后可在「监听设置」里逐个改。':''}</div>`}
function hdlSync(p){const m=radioVal(p+'m');const t=(id,on)=>{const n=$(p+'-'+id);if(n)n.hidden=!on};t('semi',m==='semi');t('auto',m==='auto'||m==='semi');t('note',m==='semi'||m==='auto')}
// 读出这一组选择；半自动没填关键词、自动回复没勾确认时抛出中文错误（页面上拦一道，服务端还会再查）
function hdlRead(p){const mode=radioVal(p+'m')||'draft',scope=radioVal(p+'s')||'at',o={mode,scope};
if(mode==='semi'){o.auto_keywords=($(p+'kw').value||'').split('\n').map(x=>x.trim()).filter(Boolean);if(!o.auto_keywords.length)throw Error('半自动需要至少填一个关键词（一行一个）');if(o.auto_keywords.some(x=>x.length<2))throw Error('关键词至少 2 个字，太短的词几乎每条消息都会碰上');if(o.auto_keywords.length>50||o.auto_keywords.some(x=>x.length>50))throw Error('关键词最多 50 个，每个不超过 50 字')}
if(mode==='auto'||mode==='semi'){if(!$(p+'ok').checked)throw Error(mode==='semi'?'开启半自动前，请先勾选「我知道助手会直接在群里发言」':'开启自动回复前，请先勾选「我知道助手会直接在群里发言」');o.auto_confirmed=true}
return o}
function renderMonitorGroups(){$('monitorGroups').innerHTML=monitorState.groups.map((g,i)=>`<div class="monitor-row"><b>${esc(g.name)}</b> ${S&&S.multi_project?`<span class="tag t-proj ${pcc(g.project_color)}">${esc(g.project_name||'')}</span> `:''}<span class="tag ${stateTag(g.state)}">${esc(g.state)}</span>${grpMode(g)==='auto'?'<span class="tag t-wait">自动回复</span>':grpMode(g)==='semi'?'<span class="tag t-blue">半自动</span>':''}<div class="monitor-hint">${esc(SC[grpScope(g)]+' · '+MD[grpMode(g)]+(grpMode(g)==='semi'&&(g.auto_keywords||[]).length?'（关键词：'+g.auto_keywords.join('、')+'）':''))}${g.rule?'\n补充：'+esc(g.rule):''}</div><div class="btns"><button class="btn sm" onclick="editMonitorGroup(${i})">编辑</button><button class="btn sm" onclick="toggleMonitorGroup(${i},this)">${g.paused?'恢复监听':'暂停监听'}</button></div></div>`).join('')||'<p class="monitor-hint">还没有监听群，点击“新增监听群”添加。</p>'}
function newMonitorGroup(){monitorSearchSeq++;monitorChoice=null;monitorMatches=[];$('monitorEditor').hidden=false;$('monitorSearchBox').hidden=false;$('monitorEditorTitle').textContent='新增监听群';$('monitorQuery').value='';$('monitorResults').innerHTML='';$('monitorSearchHint').textContent='搜索后请选择一个真实群；同名群请核对群标识。';$('monitorChosen').textContent='尚未选择群';$('monitorRule').value='';$('monitorHandling').innerHTML=handlingH('mh','at','draft',null,false,'',false);$('monitorPaused').checked=false;monitorError('');$('monitorQuery').focus()}
function editMonitorGroup(i){monitorSearchSeq++;const g=monitorState.groups[i];monitorChoice={...g};$('monitorEditor').hidden=false;$('monitorSearchBox').hidden=true;$('monitorEditorTitle').textContent='编辑监听群';$('monitorChosen').textContent=g.name+' · '+g.cid;$('monitorRule').value=g.rule;$('monitorHandling').innerHTML=handlingH('mh',grpScope(g),grpMode(g),null,false,(g.auto_keywords||[]).join('\n'),grpMode(g)==='auto'||grpMode(g)==='semi');$('monitorPaused').checked=g.paused;monitorError('');$('monitorEditor').scrollIntoView({block:'nearest'})}
async function searchMonitorGroups(){const seq=++monitorSearchSeq,q=$('monitorQuery').value.trim();if(!q)return monitorError('请填写群名关键词');const b=$('monitorSearch');b.disabled=true;b.textContent='搜索中…';monitorChoice=null;$('monitorChosen').textContent='尚未选择群';$('monitorResults').innerHTML='';monitorError('');
try{const r=await api('/api/monitor/search?q='+encodeURIComponent(q));if(seq!==monitorSearchSeq)return;if(!r.matches)throw Error(r.msg||'群搜索失败');monitorMatches=r.matches;$('monitorSearchHint').textContent=r.msg||(!r.matches.length?'未找到群，请换一个关键词。':'请选择需要监听的群');$('monitorResults').innerHTML=r.matches.map((g,i)=>`<button class="btn sm" onclick="chooseMonitorGroup(${i})">${esc(g.name)}${g.existing?' · 已添加':''}<div class="monitor-hint">${esc(g.cid)}${g.members!=null?' · '+esc(g.members)+'人':''}</div></button>`).join('')}catch(e){if(seq===monitorSearchSeq)monitorError(e.message||'群搜索失败')}finally{b.disabled=false;b.textContent='搜索'}}
function chooseMonitorGroup(i){const g=monitorMatches[i],existing=monitorState.groups.findIndex(x=>x.cid===g.cid);if(existing>=0)return editMonitorGroup(existing);monitorChoice=g;$('monitorChosen').textContent='已选择：'+g.name+' · '+g.cid;$('monitorResults').innerHTML=''}
async function monitorSave(body,button){button.disabled=true;monitorError('正在保存…');try{const r=await api('/api/monitor',body);if(!r.ok)throw Error(r.msg||'保存失败');monitorState=r.settings;renderMonitorGroups();monitorError('');toast(r.msg);return true}catch(e){monitorError(e.message||'保存失败，请稍后重试');return false}finally{button.disabled=false}}
async function saveMonitorTime(){const b=$('monitorTimeSave');await monitorSave({window:[$('monitorStart').value,$('monitorEnd').value],all_day:$('monitorAllDay').checked},b)}
async function saveMonitorGroup(){if(!monitorChoice)return monitorError('请先搜索并选择一个群');let h;try{h=hdlRead('mh')}catch(e){return monitorError(e.message)}if(await monitorSave({group:{cid:monitorChoice.cid,rule:$('monitorRule').value,...h,paused:$('monitorPaused').checked}},$('monitorGroupSave')))$('monitorEditor').hidden=true}
// ---------- 私聊 ----------
let dmUI={scope:'off',people:[],mode:'remind',recent:null,loading:false,err:''};
function dmSync(){const d=(monitorState&&monitorState.dm)||{scope:'off',people:[]};dmUI={scope:d.scope||'off',mode:d.mode==='draft'?'draft':'remind',people:[...(d.people||[])],recent:null,loading:false,err:''};renderDm()}
function dmScope(v){dmUI.scope=v;dmUI.err='';renderDm()}
function dmAdd(){const i=$('dmName'),v=(i&&i.value||'').trim();if(!v)return;if(v.length>40){dmUI.err='名字太长了（最多 40 个字）';return renderDm()}if(dmUI.people.length>=100&&!dmUI.people.includes(v)){dmUI.err='最多只能加 100 个人';return renderDm()}if(!dmUI.people.includes(v))dmUI.people.push(v);dmUI.err='';renderDm('');const n=$('dmName');if(n)n.focus()}
function dmDel(i){dmUI.people.splice(i,1);renderDm()}
function dmTick(i,on){const n=dmUI.recent[i];if(on&&!dmUI.people.includes(n))dmUI.people.push(n);if(!on)dmUI.people=dmUI.people.filter(x=>x!==n);renderDm()}
async function dmLoadRecent(){dmUI.loading=true;dmUI.err='';renderDm();try{const r=await api('/api/monitor/dm-recent');if(!r.people)throw Error(r.msg||'读取失败');dmUI.recent=r.people}catch(e){dmUI.err=e.message||'读取最近的私聊失败，可以直接输入对方的名字'}dmUI.loading=false;renderDm()}
function renderDm(keep){const n=$('dmBody');if(!n)return;const u=dmUI,old=$('dmName');if(keep===undefined)keep=old?old.value:'';
const opt=(v,l)=>`<label class="rad"><input type="radio" name="dms" value="${v}" ${u.scope===v?'checked':''} onchange="dmScope('${v}')"> ${l}</label>`;
const chips=u.people.map((x,i)=>`<span class="tag t-blue">${esc(x)}<button aria-label="去掉 ${esc(x)}" onclick="dmDel(${i})">×</button></span>`).join('');
const list=u.recent?(u.recent.length?`<div class="wlist">${u.recent.map((x,i)=>`<label class="grow"><input type="checkbox" ${u.people.includes(x)?'checked':''} onchange="dmTick(${i},this.checked)"><span class="gname">${esc(x)}</span></label>`).join('')}</div>`:'<div class="monitor-hint" style="margin-top:6px">最近 7 天没有私聊记录，可以直接输入对方的名字。</div>'):'';
n.innerHTML=`<div class="rcs" role="radiogroup" aria-label="私聊监听范围">${u.scope==='legacy'?`<label class="rad"><input type="radio" name="dms" value="legacy" checked onchange="dmScope('legacy')"> 沿用旧设置：只看带关键词或我关注的人发来的私聊</label>`:''}${opt('off','不监听私聊')}${opt('some','只监听这几个人的私聊')}${opt('all','监听全部私聊')}</div>`+
(u.scope==='some'?`<div class="picked">${chips}</div><div class="inl"><input type="text" id="dmName" maxlength="40" aria-label="对方在钉钉里显示的名字" placeholder="输入对方在钉钉里显示的名字，回车添加" onkeydown="onEnter(event,dmAdd)"><button class="btn sm" onclick="dmAdd()">添加</button></div><div class="inl"><button class="btn sm" onclick="dmLoadRecent()" ${u.loading?'disabled':''}>${u.loading?'<span class="spin"></span>读取中…':'从最近的私聊里选'}</button></div>${list}`:'')+
`<div class="monitor-error" role="alert">${esc(u.err)}</div>${u.scope!=='off'?`<div class="fld" style="margin-top:10px"><label>看到和我有关的私聊后怎么办</label><div class="rcs" role="radiogroup" aria-label="私聊处理方式"><label class="rad"><input type="radio" name="dmm" value="remind" ${u.mode!=='draft'?'checked':''} onchange="dmUI.mode=this.value"> 只提醒我</label><label class="rad"><input type="radio" name="dmm" value="draft" ${u.mode==='draft'?'checked':''} onchange="dmUI.mode=this.value"> 写好回复草稿，我确认后才发</label></div></div>`:''}<div class="monitor-hint" style="margin-top:8px">私聊不会自动回复。</div><div class="btns" style="margin-top:8px"><button class="btn p" onclick="saveDm(this)">保存私聊设置</button></div>`;
const i=$('dmName');if(i)i.value=keep||''}
async function saveDm(b){if(dmUI.scope==='legacy')return monitorError('请先选一项：不监听、只监听几个人，或监听全部私聊');const i=$('dmName');if(dmUI.scope==='some'&&i&&i.value.trim()){dmAdd();if(dmUI.err)return}if(dmUI.scope==='some'&&!dmUI.people.length){dmUI.err='请至少选一个人：输入名字后回车，或点「从最近的私聊里选」';return renderDm()}if(await monitorSave({dm:{scope:dmUI.scope,people:dmUI.scope==='some'?dmUI.people:[],mode:dmUI.mode==='draft'?'draft':'remind'}},b))dmSync()}
let projView=null,projUI={};
function projErr(id,t){const n=$(id||'projError');if(n)n.textContent=t||''}
async function loadProjects(){try{projView=await api('/api/projects');if(!projView.projects)throw Error(projView.msg||'读取项目失败');$('projParallel').value=projView.max_parallel;renderProjects();if(!hookup||!hookupTries)loadHookup()}catch(e){projErr('projError',e.message||'读取项目失败')}}
async function projPost(body,button,errId){projErr(errId,'');projErr('projError','');let old='';if(button){old=button.textContent;button.disabled=true;button.textContent='保存中…'}try{const r=await api('/api/projects',body);if(!r.ok)throw Error(r.msg||'保存失败');projView=r.view;projUI={};$('projParallel').value=projView.max_parallel;renderProjects();toast(r.msg);tick();return true}catch(e){projErr(errId||'projError',e.message||'保存失败');return false}finally{if(button){button.disabled=false;button.textContent=old}}}
function saveParallel(b){projPost({action:'parallel',value:+$('projParallel').value},b)}
async function createProject(b){const n=$('projNew').value.trim(),d=$('projDir').value.trim(),k=$('projPkg').value;if(!n&&!d)return projErr('projError','请填写项目名称');const body={action:'create',name:n};if(d)body.local_dir=d;else if(k)body.package=k;if(await projPost(body,b)){$('projNew').value='';$('projDir').value='';$('projPkg').value=''}}
function projShow(kind,id){ed=null;projUI={};projUI[kind]=id;projErr('projError','');renderProjects();const f=$((kind==='ren'?'pn-':kind==='imp'?'pi-':'x-')+id);if(f)f.focus()}
let ed=null;
const edDirty=()=>ed&&!ed.loading&&(ed.kind==='handbook'?ed.text!==ed.orig:JSON.stringify(ed.rows)!==ed.orig);
async function projEdit(kind,id){projUI={edit:id};projErr('projError','');projErr('pe-'+id,'');const mine=ed={pid:id,kind,loading:true,warn:false};renderProjects();
try{const r=await api('/api/projects/file?id='+encodeURIComponent(id)+'&kind='+kind);if(ed!==mine)return;if(!r.ok)throw Error(r.msg||'读取失败');
if(kind==='handbook'){mine.text=r.text||'';mine.orig=mine.text}else{mine.rows=(r.rows||[]).map(x=>({姓名:x.姓名||'',角色:x.角色||'',负责:x.负责||'',钉钉名:x.钉钉名||''}));mine.note=r.note||'';mine.orig=JSON.stringify(mine.rows)}
mine.loading=false;renderEditor()}catch(e){if(ed!==mine)return;ed=null;projUI={};renderProjects();projErr('pe-'+id,e.message||'读取失败')}}
function edText(v){ed.text=v}
function edMarks(r){const t=[];if(r._new)t.push('<span class="tag t-blue">新读到</span>');if(r._new&&r._from==='部门')t.push('<span class="tag t-todo">按部门填的，请核对</span>');if((r.姓名||'').trim()&&!r.姓名.includes('示例')&&(!(r.角色||'').trim()||!(r.负责||'').trim()))t.push('<span class="tag t-todo">待补</span>');return t.join('')}
function edSumH(){if(!ed)return '';const nw=ed.rows.filter(r=>r._new),m=nw.filter(r=>!(r.角色||'').trim()||!(r.负责||'').trim()).length;let h='';
if(nw.length)h=`从群里读到 ${nw.length} 位新成员。请补上每个人的角色和负责什么，助手靠这个判断"这事该找谁"；不填也能用，只是不会帮你指人。${m?' 还有 '+m+' 人没填完。':''}`;
if(ed.hint)h+=(h?'<br>':'')+esc(ed.hint);if(ed.memberNote)h+=(h?'<br>':'')+esc(ed.memberNote);return h}
function edCell(i,k,v){const r=ed.rows[i];r[k]=v;if(k==='角色'&&r._from)r._from='';const t=document.getElementById('edd-'+i);if(t)t.hidden=!(r.姓名||'').includes('示例');const m=document.getElementById('edm-'+i);if(m)m.innerHTML=edMarks(r);const x=document.getElementById('edsum');if(x)x.innerHTML=edSumH()}
async function edMembers(){if(!ed||ed.loading||ed.busy)return;const mine=ed;mine.busy=true;mine.hint='';projErr('pe-'+mine.pid,'');renderEditor();
try{const r=await api('/api/projects/members?id='+encodeURIComponent(mine.pid));if(ed!==mine)return;if(!r.ok)throw Error(r.msg||'读取失败');
const have=new Set(mine.rows.flatMap(x=>[x.姓名,x.钉钉名]).filter(Boolean)),add=(r.rows||[]).filter(x=>x._new&&!have.has(x.姓名)&&!(x.钉钉名&&have.has(x.钉钉名)));
mine.rows.push(...add.map(x=>({姓名:x.姓名||'',角色:x.角色||'',负责:'',钉钉名:x.钉钉名||'',_new:true,_from:x._from||''})));
mine.hint=r.no_groups?r.note:(add.length?'':'群里的人都已经在表里了，没有新成员。');mine.memberNote=r.no_groups?'':(r.note||'')}
catch(e){if(ed===mine)projErr('pe-'+mine.pid,e.message||'读取失败，请稍后再试')}finally{if(ed===mine){mine.busy=false;renderEditor()}}}
function edAdd(){ed.rows.push({姓名:'',角色:'',负责:'',钉钉名:''});renderEditor();const f=document.querySelector('#ed-'+ed.pid+' tr:last-child input');if(f)f.focus()}
function edDel(i){ed.rows.splice(i,1);renderEditor()}
function edCancel(){if(edDirty()){ed.warn=true;renderEditor()}else edClose()}
function edKeep(){ed.warn=false;renderEditor()}
function edClose(){ed=null;projUI={};renderProjects()}
function edSave(b){const body={action:'save_file',id:ed.pid,kind:ed.kind};if(ed.kind==='handbook')body.text=ed.text;else body.rows=ed.rows;projPost(body,b,'pe-'+ed.pid)}
function renderEditor(){if(!ed)return;const n=$('ed-'+ed.pid);if(!n)return;const id=esc(ed.pid);
if(ed.loading){n.innerHTML='<div class="monitor-hint" style="margin-top:10px">读取中…</div>';return}
const foot=(ed.warn?`<div class="inl warn"><span>有改动还没保存</span><button class="btn dp sm" onclick="edClose()">放弃改动</button><button class="btn sm" onclick="edKeep()">继续编辑</button></div>`:`<div class="inl"><button class="btn p sm" onclick="edSave(this)">保存</button><button class="btn sm" onclick="edCancel()">取消</button></div>`);
if(ed.kind==='handbook'){n.innerHTML=`<div class="ed-box"><div class="monitor-hint">这里写这个项目的规则：项目简介、群分工、单号写法、什么事找谁、不能做的事。保存后马上生效。</div><textarea class="ed-ta" id="edt-${id}" aria-label="项目规则" oninput="edText(this.value)">${esc(ed.text)}</textarea>${foot}</div>`;return}
const rows=ed.rows.map((r,i)=>`<tr><td><input type="text" maxlength="200" aria-label="姓名" value="${esc(r.姓名)}" oninput="edCell(${i},'姓名',this.value)"><div class="ed-demo" id="edd-${i}"${(r.姓名||'').includes('示例')?'':' hidden'}>示例，不会被采用</div><div class="ed-tags" id="edm-${i}">${edMarks(r)}</div></td><td><input type="text" maxlength="200" aria-label="角色" value="${esc(r.角色)}" oninput="edCell(${i},'角色',this.value)"></td><td><input type="text" maxlength="200" aria-label="负责什么" value="${esc(r.负责)}" oninput="edCell(${i},'负责',this.value)"></td><td><input type="text" maxlength="200" aria-label="群里显示的名字" value="${esc(r.钉钉名)}" oninput="edCell(${i},'钉钉名',this.value)"></td><td><button class="btn sm" onclick="edDel(${i})">删除</button></td></tr>`).join('');
n.innerHTML=`<div class="ed-box"><div class="monitor-hint">助手靠这张表判断一件事归谁、该找谁。只填姓名、角色和负责范围，不要填手机号、邮箱。</div>${ed.note?`<div class="monitor-hint" style="margin-top:4px;color:var(--faint)">${esc(ed.note)}</div>`:''}<div class="ed-sum" id="edsum" role="status">${edSumH()}</div><div class="ed-wrap"><table class="ed-tb"><thead><tr><th>姓名</th><th>角色</th><th>负责什么</th><th title="钉钉群里显示的名字和姓名不一样时才填">群里显示名</th><th></th></tr></thead><tbody>${rows||'<tr><td colspan="5" class="monitor-hint">还没有人，点「加一行」</td></tr>'}</tbody></table></div><div class="inl"><button class="btn sm" onclick="edAdd()">加一行</button><button class="btn sm" onclick="edMembers()" ${ed.busy?'disabled':''}>${ed.busy?'<span class="spin"></span>正在读取成员…':'从群里读取成员'}</button></div>${foot}</div>`}
function projHide(){ed=null;projUI={};renderProjects()}
function renameProject(id,b){const n=$('pn-'+id).value.trim();if(!n)return projErr('pe-'+id,'请填写项目名称');projPost({action:'rename',id,name:n},b,'pe-'+id)}
function doImport(id,b){const k=($('pi-'+id)||{}).value,d=$('pd-'+id).value.trim();if(!d&&!k)return projErr('pe-'+id,'请选一个现成的项目资料，或在「高级」里填资料文件夹的位置');projPost(d?{action:'import_package',id,local_dir:d}:{action:'import_package',id,package:k},b,'pe-'+id)}
function assignGroup(cid,sel){projPost({action:'assign',cid,project:sel.value})}
function saveBot(id,b){const w=$('pw-'+id).value.trim(),s=$('ps-'+id).value.trim();if(!w)return projErr('pe-'+id,'请填写机器人地址');projPost({action:'bot',id,webhook:w,secret:s},b,'pe-'+id)}
function clearBot(id,b){projPost({action:'bot',id,clear:true},b,'pe-'+id)}
function delProject(id,b){projPost({action:'delete',id},b,'pe-'+id)}
const onEnter=(e,fn)=>{if(e.key==='Enter'&&!e.isComposing){e.preventDefault();fn()}};
const MUTE_K=[['draft','新草稿、建议回复待确认'],['ask','需要我处理 / 是不是归我'],['overdue','超时没处理的汇总'],['done','已处理的通知'],['auto','已自动回复的通知']];
const muteTag=m=>m&&m.length?`<span class="tag t-todo">已关 ${m.length} 类提醒</span>`:'';
const muteH=(id,m,t)=>`<details class="adv"><summary>${t||'这个项目的提醒'}${m.length?' · 已关 '+m.length+' 类':''}</summary><div class="monitor-hint" style="margin:6px 0">勾上的类型会发到钉钉。</div>${MUTE_K.map(k=>`<label class="chk"><input type="checkbox" id="pm-${id}-${k[0]}" ${m.includes(k[0])?'':'checked'}> ${k[1]}</label>`).join('')}<div class="monitor-hint" style="margin-top:6px">不勾的类型不发到钉钉，仍会出现在操作台里。出错提醒和日报一直会发。</div><div class="inl"><button class="btn p sm" onclick="saveMute('${id}',this)">保存提醒设置</button></div></details>`;
function saveMute(id,b){projPost({action:'mute',id:id,mute:MUTE_K.map(k=>k[0]).filter(k=>!$('pm-'+id+'-'+k).checked)},b,'pe-'+id)}
function renderProjects(){const P=projView.projects,pk=projView.packages||[],pm=projView.personal_mute||[];
const opts=cur=>P.map(p=>`<option value="${esc(p.id)}"${p.id===cur?' selected':''}>${esc(p.name)}</option>`).join('')+`<option value="personal"${cur==='personal'?' selected':''}>个人（不归项目）</option>`;
const grp=(g,cur)=>`<div class="pgrp"><span>${esc(g.name)}</span><small class="monitor-hint" style="margin-left:auto;margin-right:8px">所属项目</small><select aria-label="所属项目" onchange="assignGroup('${esc(g.cid)}',this)">${opts(cur)}</select></div>`;
const pkOpts='<option value="">空白（规则和人员表自己填）</option>'+pk.map(x=>`<option value="${esc(x.id)}">${esc(x.name)}</option>`).join('');
$('projPkg').innerHTML=pkOpts;
$('projList').innerHTML=P.map(p=>{const id=esc(p.id);let ui='';
if(projUI.ren===p.id)ui=`<div class="inl"><input type="text" id="pn-${id}" maxlength="40" value="${esc(p.name)}" aria-label="新的项目名称" onkeydown="onEnter(event,()=>renameProject('${id}',this.parentNode.querySelector('.p')))"><button class="btn p sm" onclick="renameProject('${id}',this)">保存</button><button class="btn sm" onclick="projHide()">取消</button></div>`;
else if(projUI.imp===p.id)ui=`<div class="inl">${pk.length?`<select id="pi-${id}" aria-label="项目资料">${pk.map(x=>`<option value="${esc(x.id)}">${esc(x.name)}</option>`).join('')}</select>`:''}<button class="btn p sm" onclick="doImport('${id}',this)">导入</button><button class="btn sm" onclick="projHide()">取消</button></div><div class="monitor-hint" style="margin-top:6px">已有的文件不会被覆盖。</div><details class="adv"><summary>高级：同事发给我一个项目资料文件夹</summary><div class="fld"><label for="pd-${id}">文件夹位置<small>里面要有 工作手册.md 和 people.json</small></label><input type="text" id="pd-${id}"></div></details>`;
else if(projUI.del===p.id)ui=`<div class="inl warn"><span>确定删除项目「${esc(p.name)}」？只是从列表里去掉，不会删除任何文件。</span><button class="btn dp sm" onclick="delProject('${id}',this)">确定删除</button><button class="btn sm" onclick="projHide()">取消</button></div>`;
else if(projUI.edit===p.id)ui=`<div id="ed-${id}"></div>`;
else if(projUI.clr===p.id)ui=`<div class="inl warn"><span>清除后，这个项目的提醒回到全局提醒机器人。确定？</span><button class="btn dp sm" onclick="clearBot('${id}',this)">确定清除</button><button class="btn sm" onclick="projHide()">取消</button></div>`;
const imp=projUI.imp===p.id;
return `<div class="proj-row ${pcc(p.color)}"><div class="prow-h"><b class="pchip">${esc(p.name)}</b><span class="tag t-gray">${p.groups.length} 个群</span>${muteTag(p.mute)}<span class="sp"></span><button class="btn sm" onclick="projEdit('handbook','${id}')">项目规则</button><button class="btn sm" onclick="projEdit('people','${id}')">人员表</button><button class="btn sm" onclick="projShow('ren','${id}')">改名</button><button class="btn sm d" onclick="projShow('del','${id}')">删除项目</button></div>${ui}${p.dir_missing?`<div class="inl warn"><span>项目资料目录不存在：${esc(p.dir)}</span><button class="btn sm" onclick="projPost({action:'regen_dir',id:'${id}'},this,'pe-${id}')">重新生成空白模板</button></div>`:''}<div class="monitor-error pe" id="pe-${id}" role="alert"></div>${p.groups.map(g=>grp(g,p.id)).join('')||'<div class="monitor-hint" style="margin-top:6px">还没有群</div>'}
${muteH(id,p.mute||[])}
${dirsH(id)}
<details class="adv"><summary>这个项目单独的提醒机器人（选填）${p.webhook_set?' · 已设置':''}</summary><div class="monitor-hint" style="margin:6px 0">不填就用你原来的提醒群。填了以后，这个项目的提醒改发到这个机器人所在的群；那个群只用来看提醒，要操作（发送、不发、改写）请在操作台或原来的提醒群里做。</div><div class="fld"><label for="pw-${id}">机器人地址<small>钉钉群 → 机器人设置里的 Webhook 地址</small></label><input type="text" id="pw-${id}" placeholder="${p.webhook_set?'已设置 '+esc(p.webhook_tail)+'，要换再填':'https://…'}"></div><div class="fld"><label for="ps-${id}">加签密钥<small>机器人安全设置里「加签」那一串，SEC 开头</small></label><input type="password" id="ps-${id}" autocomplete="off" placeholder="${p.secret_set?'已设置 '+esc(p.secret_tail)+'（留空沿用）':'SEC…'}"></div><div class="inl"><button class="btn p sm" onclick="saveBot('${id}',this)">保存机器人</button>${p.webhook_set?`<button class="btn sm" onclick="projShow('clr','${id}')">清除机器人</button>`:''}</div></details>
<details class="adv"${imp||projUI.adv===p.id?' open':''}><summary>高级</summary><div class="monitor-hint" style="margin-top:4px">项目资料目录：${esc(p.dir)}</div><div class="inl"><button class="btn sm" onclick="projShow('imp','${id}')">导入项目资料</button></div>${dirAddH(id)}</details></div>`}).join('')+`<div class="proj-row"><div class="prow-h"><b>${projView.personal_groups.length?'还没归项目的群（个人）':'个人（不归项目）'}</b>${muteTag(pm)}</div><div class="monitor-error pe" id="pe-personal" role="alert"></div>${projView.personal_groups.map(g=>grp(g,'personal')).join('')}${muteH('personal',pm,'个人（不归项目）的提醒')}${dirsH('personal')}<details class="adv"${projUI.adv==='personal'?' open':''}><summary>高级</summary>${dirAddH('personal')}</details></div>`;renderEditor();hookupH()}
// 会话接入：项目在电脑上的文件夹（在这些文件夹里打开 Claude Code / Codex 会话，只看这个项目）
const pdirs=id=>id==='personal'?(projView.personal_code_dirs||[]):((projView.projects.find(p=>p.id===id)||{}).code_dirs||[]);
const psug=id=>(projView.dir_suggestions||[]).filter(x=>x.project===id);
function dirsH(id){const ds=pdirs(id),sg=psug(id),cf=projUI.dirc===id;
return `<div class="pdirs"><div class="monitor-hint" style="margin-top:8px">电脑上的文件夹${ds.length?'':'：还没有。在项目文件夹里打开 Claude Code / Codex，说「这个会话接管'+(id==='personal'?'':'这个项目')+'」或「把这个文件夹绑定到这个项目」，就会自动绑上'}</div>${ds.map((d,i)=>`<div class="pgrp"><span>${esc(d)}</span><button class="btn sm d" style="margin-left:auto" onclick="removeDir('${id}',${i},this)">移除</button></div>`).join('')}${sg.map((x,i)=>`<div class="pgrp"><span>建议绑定：${esc(x.path)}<small class="monitor-hint">（会话里在这里处理过本项目 ${x.count} 次）</small></span><button class="btn p sm" style="margin-left:auto" onclick="acceptDir('${id}',${i},this)">绑定</button><button class="btn sm" onclick="dismissDir('${id}',${i},this)">忽略</button></div>`).join('')}${cf?`<div class="inl warn"><span>${esc(projUI.dmsg)}</span><button class="btn dp sm" onclick="dirReplace('${id}',this)">改绑到这个项目</button><button class="btn sm" onclick="projHide()">取消</button></div>`:''}</div>`}
// 高级：手动填文件夹路径。文件夹最上层有 工作手册.md / people.json、项目的还是空白模板时，绑定后自动用上
const dirAddH=id=>`<div class="fld" style="margin-top:8px"><label for="pdir-${id}">手动添加文件夹<small>粘贴完整路径；在这个文件夹（含子文件夹）里打开会话只看这个项目</small></label><div class="inl" style="margin-top:0"><input type="text" id="pdir-${id}" placeholder="粘贴文件夹的完整路径" onkeydown="onEnter(event,()=>addDir('${id}',this.nextElementSibling))"><button class="btn sm" onclick="addDir('${id}',this)">添加</button></div></div>`;
// 会话接入：Claude Code / Codex 登记没登记、「会话在等你批准」提醒开关（查命令在后台跑，页面不等）
const HK_S={ok:'已接入',missing:'没装',off:'没接入',other:'接到了别的位置',unknown:'查不出'};let hookup=null,hookupTries=0;
async function loadHookup(){try{hookup=await api('/api/hookup');hookupH();if(hookup.checking&&hookupTries++<10)setTimeout(loadHookup,3000)}catch(e){}}
function hookupH(){const n=$('hookup');if(!n)return;if(!hookup){n.textContent='会话接入：检查中…';return}const C=hookup.clients||[],fix=C.some(c=>c.state==='off'||c.state==='other'),cl=C.find(c=>c.name==='Claude Code');
n.innerHTML=`<div class="inl" style="margin-top:0;flex-wrap:wrap"><span>会话接入：${C.length?C.map(c=>esc(c.name)+' '+esc(HK_S[c.state]||c.state)).join(' · '):'检查中…'}</span>${fix?'<button class="btn sm" onclick="hookupConnect(this)">接入</button>':''}<label class="chk" style="margin:0"><input type="checkbox" ${hookup.approval_hook?'checked':''} ${cl&&cl.state==='missing'?'disabled':''} onchange="hookupApproval(this)"> 会话等你批准时，提醒群说一声（Claude Code）</label></div>`}
async function hookupApproval(c){c.disabled=true;try{const r=await api('/api/projects',{action:'approval_hook',on:c.checked});hookup=r.hookup||hookup;toast(r.msg)}catch(e){c.checked=!c.checked;projErr('projError',e.message||'保存失败')}hookupH()}
async function hookupConnect(b){b.disabled=true;b.textContent='接入中…';try{const r=await api('/api/projects',{action:'hookup_connect'});hookup=r.hookup||hookup;toast(r.msg)}catch(e){projErr('projError',e.message||'接入失败')}hookupH()}
async function dirPost(body,b){const errId='pe-'+body.id;projErr(errId,'');try{const r=await api('/api/projects',body);projView=r.view;projUI={};renderProjects();toast(r.msg||'已保存')}catch(e){const m=e.message||'保存失败';if(!body.replace&&/已经绑定到/.test(m)){projUI={dirc:body.id,dpath:body.path,dmsg:m.split('；')[0]+'。要改绑到这个项目吗？'};return renderProjects()}projErr(errId,m)}}
function dirReplace(id,b){projPost({action:'add_dir',id,path:projUI.dpath,replace:true},b,'pe-'+id)}
function addDir(id,b){const v=$('pdir-'+id).value.trim();projUI.adv=id;if(!v)return projErr('pe-'+id,'请粘贴文件夹的完整路径');dirPost({action:'add_dir',id,path:v},b)}
function removeDir(id,i,b){dirPost({action:'remove_dir',id,path:pdirs(id)[i]},b)}
function acceptDir(id,i,b){dirPost({action:'accept_dir',id,path:psug(id)[i].path},b)}
function dismissDir(id,i,b){dirPost({action:'dismiss_dir',id,path:psug(id)[i].path},b)}
async function toggleMonitorGroup(i,button){const g=monitorState.groups[i];await monitorSave({group:{cid:g.cid,paused:!g.paused}},button)}

// ---------- 数据 ----------
let projTab='all';try{projTab=localStorage.getItem('qa-proj')||'all'}catch(e){}
const inProj=c=>!(S&&S.multi_project)||projTab==='all'||c.project===projTab;
function pend(k){if(!S)return[];return S[k].filter(c=>!gone.has(c.no)&&inProj(c))}
function setProj(id){projTab=id;try{localStorage.setItem('qa-proj',id)}catch(e){}render()}
function renderProjTabs(){const n=$('ptabs');if(!S||!S.multi_project){n.hidden=true;return}n.hidden=false;const L=S.projects||[];if(projTab!=='all'&&!L.some(p=>p.id===projTab))projTab='all';
const all=L.reduce((a,p)=>a+p.count,0);setHTML(n,`<button aria-pressed="${projTab==='all'}" onclick="setProj('all')">全部<b>${all}</b></button>`+L.map(p=>`<button class="pt ${pcc(p.color)}" aria-pressed="${projTab===p.id}" onclick="setProj('${esc(p.id)}')"><i class="pdot"></i>${esc(p.name)}<b>${p.count}</b></button>`).join(''))}
function findItem(no){if(!S)return null;const j=S.judge.find(c=>c.no===no);if(j)return {...j,_k:'judge'};const d=S.send.find(c=>c.no===no);return d?{...d,_k:'send'}:null}
function toggleOver(){onlyOver=!onlyOver;render()}
let dfilter='all';

// ---------- 待处理卡片：每张卡自带原消息、草稿和按钮 ----------
function head(c){return `${av(c.who)}<span class="who">${esc(c.who)}</span><span>${esc(c.group||'私聊')}</span>${S&&S.multi_project&&projTab==='all'?`<span class="tag t-proj ${pcc(c.project_color)}">${esc(c.project_name||'')}</span>`:''}<span class="age${c.overdue?' late':''}" title="${esc(c.at)}">${rel(c.at)}</span>${c.overdue?'<span class="tag t-over">超时</span>':''}${c.sent?'<span class="tag t-ok">已回复过</span>':''}<span class="right"><span class="no">${esc(c.no)}</span></span>`}
function meta(c){const x=c.commitment||{};let h=c.by?`<div class="by"><small>${esc(c.by)}</small></div>`:'';
if(c.sent)h+=`<div><b>已回复（${esc(c.sent_at||'')}）：</b>${esc(atText(c.sent))}</div>`;
if(x.status)h+=`<div><b>执行进度：</b>${esc(execLabel(x.status))}${x.next_action?' · '+esc(x.next_action):''}</div>`;
if(c.reason)h+=`<div><b>AI 判断：</b>${esc(c.reason)}</div>`;
for(const q of (c.qa||[]))h+=`<div class="qa"><b>问 AI：</b>${esc(q['问'])}<div class="readable">${readable(q['答'])}</div></div>`;return h}
const SV=d=>`<svg viewBox="0 0 24 24" aria-hidden="true">${d}</svg>`,IC={send:SV('<path d="M22 2L11 13M22 2l-7 20-4-9-9-4z"/>'),reply:SV('<path d="M9 17l-5-5 5-5"/><path d="M20 18v-2a4 4 0 0 0-4-4H4"/>'),stash:SV('<path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/>'),ai:SV('<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/><path d="M19 3v4M17 5h4"/>')};
const B=(cls,on,label,dis,extra='')=>`<button class="act ${cls}" onclick="${on}" ${dis} ${extra}>${label}</button>`;
function acts(c){const u=U(c.no),busy=pendingActions.has(c.no),dis=busy?'disabled':'',no=c.no,RO='<span class="ro">这个群设为只看，请在钉钉里回复；这里可以标记处理结果</span>';
// 按钮顺序（本人 11-25 定）：主按钮（实心蓝）→ 暂存（石板蓝）→ 已手动处理（紫）→ 不发/不归我（红色描边）→ 问 AI（青）放最后，同一组不留空隙
const AI=B('ai',`toggleAsk('${no}')`,IC.ai+'问 AI',dis,`aria-expanded="${!!u.ask}"`),DONE=B('done',`go('${no}','manual_done')`,'已手动处理',dis);
if(c._k==='send'){const edited=(edits[no]??c.draft).trim()!==String(c.draft||'').trim();
return (c.can_send?B('send',`sendCard('${no}')`,IC.send+(edited?'改了再发':'发送'),dis,'data-primary')+B('stash',`stashCard('${no}')`,IC.stash+'暂存',dis):RO)+DONE+B('no',`go('${no}','drop')`,'不发',dis)+AI}
if(u.reply&&c.can_send)return B('send',`sendCard('${no}')`,IC.send+'发送回复',dis)+B('stash',`stashCard('${no}')`,IC.stash+'暂存',dis)+B('stash',`U('${no}').reply=false;render()`,'取消',dis);
return (c.can_send?B('send',`openReply('${no}')`,IC.reply+'回复',dis):RO)+DONE+B('no',`go('${no}','not_mine')`,'不归我',dis)+AI}
function buildCard(no){const el=document.createElement('article');el.className='card';el.dataset.no=no;el.tabIndex=0;el.setAttribute('aria-label','卡片：点开查看原会话');el.onclick=e=>cardClick(e,no);el.onkeydown=e=>{if(e.key==='Enter'&&e.target===el)openConv(no)};el.id='card-'+no.replace(/[^A-Za-z0-9-]/g,'');
el.innerHTML=`<div class="c-head"></div><div class="c-msg readable"></div><div class="c-more"></div><div class="c-meta"></div><div class="c-edit"></div><div class="c-acts"></div><div class="c-ask" hidden><textarea class="q ask" rows="1" aria-label="问 AI" placeholder="问 AI：依据是什么？帮我改得客气点…（Shift+Enter 换行）" onkeydown="if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){event.preventDefault();askCard('${no}')}"></textarea><button class="act ai" onclick="askCard('${no}')">提问</button></div><div class="c-status" role="status"></div>`;return el}
function updCard(el,c){const u=U(c.no),q=s=>el.querySelector(s);el.classList.toggle('over',!!c.overdue);el.classList.toggle('sel',convNo===c.no);el.classList.toggle('k-judge',c._k==='judge');el.classList.toggle('k-send',c._k==='send');el.classList.toggle('busy',pendingActions.has(c.no));[...el.classList].filter(x=>/^pc[\dn]$/.test(x)||x==='pbar').forEach(x=>el.classList.remove(x));if(S&&S.multi_project)el.classList.add('pbar',pcc(c.project_color));
setHTML(q('.c-head'),head(c));const m=q('.c-msg');setHTML(m,readable(c.text));m.classList.toggle('clamp',!expanded.has(c.no));
setHTML(q('.c-more'),isLong(c.text)?`<button class="link" onclick="toggleExp('${c.no}')">${expanded.has(c.no)?'收起':'展开全文'}</button>`:'');
setHTML(q('.c-meta'),meta(c));
const wantEdit=c._k==='send'||(u.reply&&c.can_send),box=q('.c-edit');
if(wantEdit&&!box.querySelector('textarea')){box.innerHTML=c._k==='send'?`<label class="ailab">${IC.ai}AI 草稿 <span>可以直接改</span></label><textarea class="ai" aria-label="AI 草稿，可以直接改" placeholder="写回复内容；Ctrl+Enter 也可以发送"></textarea>`:`<label>你的回复</label><textarea aria-label="回复内容" placeholder="写回复内容；Ctrl+Enter 也可以发送"></textarea>`;const ta=box.querySelector('textarea');ta.value=edits[c.no]??(c.draft||'');
const fit=()=>{ta.style.height='auto';ta.style.height=Math.min(ta.scrollHeight+2,260)+'px'};requestAnimationFrame(fit);ta.oninput=()=>{fit();edits[c.no]=ta.value;const p=el.querySelector('[data-primary]');if(p)p.innerHTML=IC.send+(ta.value.trim()!==String(c.draft||'').trim()?'改了再发':'发送')};ta.onkeydown=e=>{if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)&&!e.isComposing){e.preventDefault();sendCard(c.no)}};if(u.reply&&u.focusReply){u.focusReply=false;setTimeout(()=>ta.focus(),30)}}
else if(!wantEdit&&box.innerHTML)box.innerHTML='';
else if(wantEdit){const ta=box.querySelector('textarea');if(document.activeElement!==ta){const want=edits[c.no]??(c.draft||'');if(ta.value!==want)ta.value=want}}
setHTML(q('.c-acts'),acts(c));q('.c-ask').hidden=!u.ask;
const st=q('.c-status');st.className='c-status'+(u.st?' '+u.st[0]:'');setHTML(st,u.st?u.st[1]:'')}
function syncList(box,list){const want=list.map(c=>c.no),have=new Map([...box.querySelectorAll(':scope>article.card')].map(e=>[e.dataset.no,e]));
[...box.children].forEach(e=>{if(!e.classList.contains('card')||!want.includes(e.dataset.no)&&!e.dataset.keep)e.remove()});
let prev=null;for(const c of list){let el=have.get(c.no);if(el&&el.dataset.keep){prev=el;continue}if(!el)el=buildCard(c.no);const at=prev?prev.nextSibling:box.firstChild;if(el!==at)box.insertBefore(el,at);updCard(el,c);prev=el}
if(!list.length&&!box.querySelector('.card[data-keep]'))box.innerHTML=emptyFor(box.id)}
function emptyFor(id){const f=taskQuery||onlyOver;return f?'<div class="empty"><span class="big">🔍</span><b>没有符合条件的消息</b><button class="btn sm" onclick="clearFilters()">清除筛选</button></div>':id==='L-judge'?'<div class="empty"><span class="big">☕</span><b>没有要你判断的消息</b>新的会自动出现在这里</div>':'<div class="empty"><span class="big">📝</span><b>没有待发的草稿</b>AI 写好的回复会放在这里等你确认</div>'}
function clearFilters(){onlyOver=false;taskQuery='';$('taskSearch').value='';render()}
function toggleExp(no){expanded.has(no)?expanded.delete(no):expanded.add(no);render()}
function openReply(no){const u=U(no);u.reply=true;u.focusReply=true;render()}
function toggleAsk(no){const u=U(no);u.ask=!u.ask;render();if(u.ask){const el=document.querySelector(`.card[data-no="${CSS.escape(no)}"] .c-ask .q`);el&&el.focus()}}
async function toggleCtx(no){const u=U(no),el=document.querySelector(`.card[data-no="${CSS.escape(no)}"]`);if(!el)return;u.ctx=!u.ctx;const box=el.querySelector('.c-ctx');box.hidden=!u.ctx;render();if(!u.ctx)return;
box.innerHTML='<div class="skeleton short"></div><div class="skeleton"></div><div class="skeleton"></div>';
try{const t=await api('/api/thread?no='+encodeURIComponent(no)),c=findItem(no),src=c?c.text:'';
box.innerHTML=t.map(m=>{const a=m.anchor||(!m.reply&&m.text&&src&&src.startsWith(String(m.text).slice(0,30)));return `<div class="m${a?' anchor':''}"${a?' data-a':''}><b>${esc(m.who)}</b><span class="t">${esc((m.time||'').slice(5,16))}</span>${esc(atText(m.text))}</div>`}).join('')||'没有读到上下文';
const a=box.querySelector('[data-a]');if(a)box.scrollTop=a.offsetTop-box.clientHeight/2}catch(e){box.textContent='读取失败：'+errText(e)}}
function curText(no){if(convNo===no&&$('convTa'))return $('convTa').value;const el=document.querySelector(`.card[data-no="${CSS.escape(no)}"] textarea`);return el?el.value:(edits[no]??'')}
function sendCard(no){const c=findItem(no);if(!c)return;const text=curText(no);if(!text.trim())return setStatus(no,'err','回复内容是空的');
if(c._k==='send'){const edited=text.trim()!==String(c.draft||'').trim();return go(no,edited?'edit_send':'send',edited?text:'')}return go(no,'reply_new',text)}
function stashCard(no){const text=curText(no);if(!text.trim())return setStatus(no,'err','草稿是空的，写点内容再暂存');go(no,'stash',text)}
function askCard(no){const el=document.querySelector(`.card[data-no="${CSS.escape(no)}"] .c-ask .q`),t=el?el.value.trim():'';if(!t)return setStatus(no,'err','先写下要问 AI 的问题');go(no,'ask',t).then(()=>{if(el)el.value=''})}
function setStatus(no,kind,html){U(no).st=html?[kind,html]:null;render()}

// ---------- 通知、已处理 ----------
function noteCard(n,i){const id='n'+i+(n.notification_id||n.time||''),open=expanded.has(id),body=n.display_text||n.text||'';return `<article class="card note-card"><div class="c-head"><span class="who">${esc(String(n.title||'').replace(/^[^\w一-龥#]+/,''))}</span>${n.delivered===false?'<span class="tag t-red">钉钉没送达</span>':''}<span class="right"><span title="${esc(n.time)}">${rel(n.time)}</span></span></div><div class="c-msg readable${open?'':' clamp'}" style="font-size:14px">${readable(body)}</div>${isLong(body)?`<button class="link" onclick="toggleExp('${esc(id)}')">${open?'收起':'展开全文'}</button>`:''}</article>`}
function doneCardH(d){const open=expanded.has('d'+d.no),det=doneCache.get(d.no);return `<article class="card k-done${convNo===d.no?' sel':''}${S&&S.multi_project?' pbar '+pcc(d.project_color):''}" tabindex="0" data-no="${esc(d.no)}" onclick="cardClick(event,'${d.no}')" onkeydown="if(event.key==='Enter'&&event.target===this)openConv('${d.no}')"><div class="c-head">${av(convTitle(d))}<span class="who">${esc(convTitle(d))}</span>${convWho(d)?`<span>${esc(convWho(d))}</span>`:''}<span class="tag ${d.result==='已发送'?'t-ok':'t-gray'}">${esc(d.result)}</span>${d.commitment_status?`<span class="tag t-wait">${esc(execLabel(d.commitment_status))}</span>`:''}<span title="${esc(d.done)}">${rel(d.done)} 处理</span><span class="right"><span class="no">${esc(d.no)}</span></span></div>
<div class="c-msg clamp" style="-webkit-line-clamp:2">${esc(atText(d.what))}</div>${d.sent?`<div class="sent"><div class="l">已发出</div>${esc(atText(d.sent))}</div>`:`<div class="c-meta"><div><b>处理说明：</b>${esc(d.why)}</div></div>`}
${open?`<div class="c-meta">${det?`${det.group?`<div><b>群：</b>${esc(det.group)} · 收到 ${esc(det.at||'')}</div>`:''}<div><b>原消息：</b>${esc(atText(det.text))}</div>${det.reason?`<div><b>AI 判断：</b>${esc(det.reason)}</div>`:''}${det.confirm?`<div><b>确认方式：</b>${esc(det.confirm)}${det.sent_at?' · '+esc(det.sent_at):''}</div>`:''}${(det.qa||[]).map(q=>`<div class="qa"><b>问 AI：</b>${esc(q['问'])}<div class="readable">${readable(q['答'])}</div></div>`).join('')}`:'<div>正在读取…</div>'}</div>`:''}</article>`}
async function toggleDone(no){const k='d'+no;if(expanded.has(k)){expanded.delete(k);return render()}expanded.add(k);render();if(!doneCache.has(no)){try{const d=await api('/api/done?no='+encodeURIComponent(no));if(d.no&&!d.thread_failed)doneCache.set(no,d)}catch(e){toast('读取失败：'+errText(e))}render()}}

// ---------- 总渲染 ----------
function render(){if(!S)return;renderProjTabs();setupUI();const s=S,J=pend('judge'),D=pend('send'),over=[...J,...D].filter(c=>c.overdue).length,o=s.owner||{},oq=(o.queued||0)+(o.running||0),N=s.notifications||[];
const oj=J.filter(c=>c.overdue).length,od=D.filter(c=>c.overdue).length;
// 顶栏信息与线上 / v1 一致：值守 · 监听 · 最近、要你判断、草稿待发、队列 · 处理中、今天已处理、本人 · 时间；外加「只看超时」
setHTML($('pills'),`<button class="pill d-${s.duty}" onclick="openH()" title="${esc('点开按群看最近消息\n最近收到：'+(s.last_event_t||'无')+(s.last_event?'\n'+s.last_event:''))}"><span class="dot"></span><b>${esc(s.duty_text)}</b> · 监听 ${esc(s.listeners)}${s.last_event_t?' · 最近 '+esc(s.last_event_t):''}</button>`+(s.takeover||[]).map(t=>`<span class="pill" title="${esc('会话接管：'+t.cwd)}">${esc(t.name)} · 会话接管中（${esc(t.client)}，${t.beat_ago<60?'刚刚':Math.floor(t.beat_ago/60)+' 分钟前'}在线）</span>`).join('')+
(oj?`<button class="pill hot" aria-pressed="${onlyOver}" onclick="toggleOver()" title="有 ${oj} 件超时，点一下只看超时的，再点取消">要你判断 <b>${J.length}</b> · ${oj} 超时</button>`:`<span class="pill">要你判断 <b>${J.length}</b></span>`)+
(od?`<button class="pill hot" aria-pressed="${onlyOver}" onclick="toggleOver()" title="有 ${od} 件超时，点一下只看超时的，再点取消">草稿待发 <b>${D.length}</b> · ${od} 超时</button>`:`<span class="pill">草稿待发 <b>${D.length}</b></span>`)+
`<span class="pill">队列 <b>${s.queue||0}</b> · 处理中 <b>${s.processing||0}</b></span>`+
`<span class="pill">今天已处理 <b>${s.today_done}</b></span>`+
`<span class="pill">${esc(s.me||'')} · ${esc(s.time)}</span>`+
(onlyOver&&!oj&&!od?`<button class="pill toggle" aria-pressed="true" onclick="toggleOver()" title="正在只看超时的，点一下看全部">只看超时 ✕</button>`:''));
const b=$('chatBadge');b.hidden=!(oq||o.needs_attention);b.textContent=o.needs_attention?'!':oq;b.classList.toggle('red',!!o.needs_attention);
setHTML($('c-judge'),J.length+(oj?` · <span class="over-n">${oj} 超时</span>`:''));$('c-judge').className='cnt hot';
setHTML($('c-send'),D.length+(od?` · <span class="over-n">${od} 超时</span>`:''));$('c-send').className='cnt send';
const DN=s.done.filter(inProj);$('c-done').textContent=DN.length;$('doneSub').textContent='今天 '+s.today_done+' 件';const sentN=DN.filter(d=>d.result==='已发送').length;
setHTML($('dtabs'),`<button aria-pressed="${dfilter==='all'}" onclick="dfilter='all';render()">全部</button><button aria-pressed="${dfilter==='sent'}" onclick="dfilter='sent';render()">已发送 ${sentN}</button>`);
const f=c=>matches(c)&&(!onlyOver||c.overdue),sortO=L=>[...L.filter(c=>c.overdue),...L.filter(c=>!c.overdue)];
syncList($('L-judge'),sortO(J.filter(f)).map(c=>({...c,_k:'judge'})));syncList($('L-send'),sortO(D.filter(f)).map(c=>({...c,_k:'send'})));
setHTML($('L-done'),DN.filter(matches).filter(d=>dfilter==='all'||d.result==='已发送').map(doneCardH).join('')||(taskQuery?'<div class="empty">没有符合条件的记录</div>':(dfilter==='sent'?'<div class="empty"><span class="big">📭</span><b>还没有发出去的消息</b></div>':'<div class="empty"><span class="big">🗂️</span><b>还没有处理记录</b></div>')));
$('ver').textContent=s.version;setHTML($('foot'),`${esc(s.me||'')} · 今天已处理 ${s.today_done} · ${esc(s.version)} · ${esc(s.time)} 更新 · 作者：梦无矶`);
if($('chatPanel').classList.contains('on'))loadChat().catch(()=>{});
const open=[...s.judge,...s.send],now=new Set(open.map(c=>c.no));document.title=(J.length+D.length?'('+(J.length+D.length)+') ':'')+'群消息助手 · 操作台';
open.forEach(c=>{if(!seen.has(c.no)&&!first&&window.Notification&&Notification.permission==='granted'){const x=new Notification(`${c.draft?'草稿待发':'要你判断'} · ${c.who}`,{body:c.text.slice(0,90),tag:c.no});x.onclick=()=>{window.focus();focusCard(c.no)};notes[c.no]=x}});
Object.keys(notes).forEach(no=>{if(!now.has(no)){notes[no].close();delete notes[no]}});seen=now;first=false;for(const no of [...gone])if(!now.has(no))setTimeout(()=>gone.delete(no),400);
if(convNo&&convKind!=='done'){if(!findItem(convNo)){const was=convNo;closeConv(true);if(!gone.has(was))toast(was+' 已在别处处理')}else convFoot()}}

// ---------- 安装向导 ----------
async function rawPost(p,b){return api(p,b)}
let wz={step:1,reach:0,view:null,busy:false};
function wzErr(t){$('wzError').textContent=t||''}
const wzReal=()=>((wz.view&&wz.view.projects)||[]).filter(p=>!p.placeholder);
// 选的岗位全是职能岗位（行政 / 财务 / 人事 / 法务）：选群时每个群默认归「个人」（可以改成项目）
const wzFn=()=>{const F=(wz.view&&wz.view.function_roles)||[];return !!wz.view&&!wz.custom.on&&wz.roles.size>0&&[...wz.roles].every(i=>F.includes(i))};
function wzNew(v,step){const L=v.locked||{},lk=!!((L.roles||[]).length||L.custom_role||L.projects||L.notify),cr=v.custom_role||{};
return {step:step,reach:step-1,roles:new Set(v.role_packages||[]),custom:{on:!!v.custom_role,name:cr.name||'',duty:cr.duty||''},nonProject:false,query:'',view:v,matches:[],picked:new Map(),gproj:new Map(),gs:'at',gm:'draft',gk:'',gok:false,busy:false,searched:false,
lk:lk,add:{roles:[],projects:[],groups:[]},gd:null,skipRoles:'',nm:'create',nq:'',nr:[],ns:false,np:null,ra:'',rk:'',rt:null,how:false}}
async function openWizard(step){try{const v=await api('/api/wizard');if(!v.families)throw Error(v.msg||'读取失败');const n=Math.min(Math.max(step||1,1),3);
wz=wzNew(v,n);wzErr('');if(!$('wizardDialog').open)$('wizardDialog').showModal();wzRender()}catch(e){toast('读取安装向导失败：'+(e.message||''))}}
async function resetKey(b,sure){const m=$('keyMsg');if(!sure){m.innerHTML='确定重置？旧链接会立即失效。 <button class="btn dp sm" onclick="resetKey(this,1)">确定重置</button>';return}
b.disabled=true;try{const r=await api('/api/console/reset_key',{});K=r.key;try{sessionStorage.setItem('qa-k',K)}catch(e){}m.textContent=r.msg+' '+r.url;toast('已重置访问密钥')}catch(e){m.textContent='重置失败：'+errText(e)}finally{b.disabled=false}}
function reopenWizard(){$('monitorDialog').close();openWizard(wzFirst())}
function openSetup(){openWizard(wzFirst())}
async function wzClose(dismiss=true){if(wz.step===4)return wzFinish();if(dismiss){try{await api('/api/wizard',{action:'dismiss'})}catch(e){}toast('已先关掉。想再打开：点右上角「安装向导」')}$('wizardDialog').close();tick()}
function wzBusy(on,label){wz.busy=on;const d=$('wizardDialog');d.querySelectorAll('.wfoot button,.wsteps button,#wzSearchBtn,#wzNSearchBtn,#wzRobotBtn').forEach(b=>{if(on){b.dataset.t=b.textContent;b.disabled=true}else{b.disabled=false}});const p=d.querySelector('.wfoot .p');if(p){if(on)p.textContent=label||'保存中…';else if(p.dataset.t)p.textContent=p.dataset.t}}
function wzGo(n){if(wz.busy||wz.step===4||n>wz.reach+1||n<1)return;wzErr('');wz.step=n;wzRender()}
function wzBack(){wzGo(wz.step-1)}
function wzFinish(){$('wizardDialog').close();tick()}
function wzJump(n){if(wz.busy)return;wzErr('');wz.step=n;wz.reach=Math.max(wz.reach,n-1);wzRender()}
function wzToDone(){wz.busy=false;wz.reach=Math.max(wz.reach,3);wz.step=4;wzRender()}
function wzMissing(){const v=wz.view||{},r=v.ready||{name:true,robot:true},n=v.notify||{bound:true,robot:true},m=[];if(!r.name)m.push({t:'助手还不知道你是谁（姓名和钉钉身份）。请按部署文档，让 AI 助手完成「配置」这一步；配好后助手自动开始监听。'});
if(!n.bound)m.push({t:'还没有设置提醒群：现在只能在操作台里看，钉钉里收不到提醒，也不能在钉钉里回指令。',step:3});else if(!n.robot)m.push({t:'还没有配提醒机器人（必须配）：现在只能在操作台里看，钉钉里收不到提醒，也不能在钉钉里回指令。',step:3});return m}
function wzRN(){const m={};(wz.view.families||[]).forEach(f=>f.roles.forEach(r=>{m[r.id]=r.name}));(wz.view.legacy_roles||[]).forEach(r=>{m[r.id]=r.name});return m}
function wzRoleNames(){const m=wzRN();return [...wz.roles].map(i=>m[i]||i).concat(wz.custom.on&&wz.custom.name.trim()?[wz.custom.name.trim()]:[]).join('、')}
function wzSteps(){const L=['选岗位','选群','提醒群'];$('wzSteps').innerHTML=L.map((t,i)=>{const n=i+1,done=n<wz.step||(n<=wz.reach&&n!==wz.step),cur=n===wz.step;return `<li><button class="wstep ${cur?'cur':done?'done':''}" ${done?`onclick="wzGo(${n})"`:'tabindex="-1"'} ${cur?'aria-current="step"':''}><i>${done?'✓':n}</i>${t}</button></li>`}).join('')}
const WZ_LK='<div class="ed-sum" style="margin:0 0 10px">你已经设置过了。已设置的内容在这里不能修改，只能继续添加岗位、项目和监听群。要调整已有的群、项目或人员表，请到「监听设置」。</div>';
const WZ_TAG=' <span class="tag t-ok" style="margin-left:6px">已设置</span>';
const WZ_H=t=>`<div class="wdone-h2" style="margin:14px 0 6px">${t}</div>`;
const wzBlock=()=>{const n=(wz.view&&wz.view.notify)||{};return wz.step===3&&!!n.bound&&(!n.robot||!!wz.rnew)};
// 首次安装验收（12-02）：dws 没装 / 没登录分开说；读不到本人钉钉用户 ID 时可以手填
function wzDwsBox(){const d=wz.view&&wz.view.dws;return d&&(d.state==='missing'||d.state==='login')&&wz.step<4?`<div class="warnbox" role="alert" style="margin:0 0 10px">${esc(d.msg)}</div>`:''}
function wzRoleBox(){return wz.view&&wz.view.role_block_missing?'<div class="ed-box" style="margin:0 0 10px">角色.md 里没有向导的岗位段落。 <button class="btn sm" onclick="wzRoleFill(this)">点这里补上</button></div>':''}
async function wzRoleFill(b){b.disabled=true;try{const r=await api('/api/wizard',{action:'role_block'});wz.view=r.view||wz.view;toast('已补上岗位段落')}catch(e){wzErr(e.message||'补写失败')}wzRender()}
function wzIdBox(){const v=wz.view||{},i=v.identity;if(!i||!i.problem)return '';return `<div class="ed-box" style="margin:0 0 10px"><div class="monitor-hint">${esc(i.problem)}</div>${v.my_name?'':`<div class="fld"><label for="wzMe">你在钉钉里的名字</label><input type="text" id="wzMe" maxlength="40"></div>`}<div class="fld"><label for="wzUid">钉钉用户 ID<small>选填；终端运行 dws contact user get-self 能看到 userId</small></label><input type="text" id="wzUid" maxlength="64" autocomplete="off"></div><div class="inl"><button class="btn sm" onclick="wzSaveId(this)">保存</button></div></div>`}
async function wzSaveId(b){const n=$('wzMe'),u=$('wzUid'),body={action:'identity'};if(n&&n.value.trim())body.name=n.value.trim();if(u&&u.value.trim())body.user_id=u.value.trim();if(!body.name&&!body.user_id)return wzErr('请先填写名字或钉钉用户 ID');b.disabled=true;try{const r=await api('/api/wizard',body);wz.view={...r.view,identity:r.identity,dws:wz.view.dws};wzErr('');toast('已保存')}catch(e){wzErr(e.message||'保存失败')}b.disabled=false;wzRender()}
function wzRender(){const v=wz.view;wzSteps();const b=$('wzBody'),f=$('wzFoot');let main='',back=wz.step>1&&wz.step<4?'<button class="btn" onclick="wzBack()">上一步</button>':'';const box=(wz.lk&&v.complete&&wz.step<4?WZ_LK:'')+wzDwsBox()+(wz.step===1?wzIdBox()+wzRoleBox():'');
if(wz.step===1){const cu=wz.custom,L=v.locked||{},have=L.roles||[],hasLk=have.length||L.custom_role,newIds=[...wz.roles].filter(i=>!have.includes(i)),newCu=cu.on&&!L.custom_role;main=hasLk&&!newIds.length&&!newCu&&!wz.nonProject?'下一步（不加岗位）':'下一步';
const legacy=(v.legacy_roles||[]).map(r=>`<div class="fam"><label class="chk"><input type="checkbox" checked disabled> ${esc(r.name)}${WZ_TAG}</label></div>`).join('');
const custom=L.custom_role?`<div class="fam"><label class="chk"><input type="checkbox" checked disabled> 其他岗位：${esc(L.custom_role.name)}${WZ_TAG}</label>${L.custom_role.duty?`<div class="monitor-hint" style="padding-left:10px">负责：${esc(L.custom_role.duty)}</div>`:''}</div>`:
`<div class="fam"><label class="chk"><input type="checkbox" id="wzCustomOn" ${cu.on?'checked':''} onchange="wzCustomToggle(this.checked)"> 其他岗位（上面没有我的岗位）</label>${cu.on?`<div class="fld" style="margin-left:10px"><label for="wzCName">岗位名称<small>必填</small></label><input type="text" id="wzCName" maxlength="20" placeholder="例如：数据分析" value="${esc(cu.name)}" oninput="wz.custom.name=this.value"></div><div class="fld" style="margin-left:10px"><label for="wzCDuty">主要负责什么<small>选填</small></label><textarea id="wzCDuty" maxlength="200" placeholder="例如：负责数据报表和埋点，回答指标口径的问题" oninput="wz.custom.duty=this.value">${esc(cu.duty)}</textarea><div class="monitor-hint">写得越具体，助手越清楚哪些消息和你有关</div></div>`:''}</div>`;
b.innerHTML=box+`<p class="wlead">${hasLk?'先告诉助手你的岗位（可多选）。已设置的岗位不能改，可以再加。':'先告诉助手你的岗位（可多选）。'}它靠这个判断群里哪些消息和你有关、哪些可以直接答、哪些必须交给你。</p>`+v.families.map(f=>`<div class="fam"><b>${esc(f.family)}</b><div class="g2">`+f.roles.map(r=>{const lkd=have.includes(r.id);return `<label class="chk"><input type="checkbox" ${wz.roles.has(r.id)||lkd?'checked':''} ${lkd?'disabled':''} onchange="wzToggle('${esc(r.id)}',this.checked)"> ${esc(r.name)}${lkd?WZ_TAG:''}</label>`}).join('')+`</div></div>`).join('')+legacy+custom}
else if(wz.step===2){main=wz.picked.size?'下一步':'下一步（先不加群）';
b.innerHTML=box+`<p class="wlead">选要监听的群，每个群选好归哪个项目：默认新建一个和群同名的项目，也可以归到已有项目或「个人」。可以搜几次、勾几个；不选也行，以后在「监听设置」里加。</p><div class="fld"><label for="wzQuery">搜索钉钉群</label><div class="askrow"><input type="text" id="wzQuery" maxlength="100" placeholder="输入群名关键词" value="${esc(wz.query)}" oninput="wz.query=this.value"><button class="btn" id="wzSearchBtn" onclick="wzSearch()">搜索</button></div></div><div id="wzHint" class="monitor-hint" style="margin-top:6px"></div><div class="wlist" id="wzResults"></div><div class="picked" id="wzPicked"></div>${v.has_groups?'<div class="monitor-hint" style="margin-top:10px">下面选的处理方式只对这次新加的群生效，已有的群不变。</div>':''}${handlingH('wz',wz.gs,wz.gm,'wz',true,wz.gk,wz.gok)}`;wzList()}
else if(wz.step===3){const n=v.notify||{};let p1,p2='';
if(n.bound){main='下一步';p1=WZ_H('① 提醒群')+`<div>已绑定提醒群：${esc(n.name||'提醒群')}${WZ_TAG}</div><div class="monitor-hint" style="margin-top:6px">要换提醒群：在助手安装目录运行 python3 agent.py setup-notify --group 新群名 --webhook 新机器人地址 --secret 新加签密钥（Windows 用 python）。</div>`;
const rt=wz.rt;if(rt&&rt.g===false)wz.rnew=true;const res=rt?(rt.g===false?'<div class="warnbox">测试提醒发出去了，但没出现在提醒群里：这个机器人可能建在了别的群。请到提醒群里重新添加机器人，把新的机器人地址和加签密钥填到上面。</div>':rt.g===true?'<div class="monitor-hint" style="margin-top:8px;color:var(--green)">测试提醒已发出，在提醒群里看到了。</div>':'<div class="monitor-hint" style="margin-top:8px">测试提醒已发出。请到提醒群里看一眼有没有收到。</div>'):'';
p2=WZ_H('② 提醒机器人')+(n.robot&&!wz.rnew?`<div class="inl" style="margin-top:0"><span>提醒机器人：已配置</span><button class="btn sm" id="wzRobotBtn" onclick="wzRobot()">发一条测试提醒</button><button class="btn sm g" onclick="wz.rnew=true;wz.rt=null;wzRender()">换一个机器人</button></div>`:
`<div class="monitor-hint">提醒群建好后，要在群里添加一个机器人，助手才能把提醒发到钉钉。这一步必须完成。</div><div class="fld"><label for="wzRAddr">机器人地址</label><input type="text" id="wzRAddr" autocomplete="off" placeholder="https://oapi.dingtalk.com/robot/send?access_token=…" value="${esc(wz.ra)}" oninput="wz.ra=this.value"></div><div class="fld"><label for="wzRKey">加签密钥</label><input type="password" id="wzRKey" autocomplete="off" value="${esc(wz.rk)}" oninput="wz.rk=this.value"></div><details class="adv" ${wz.how?'open':''} ontoggle="wz.how=this.open"><summary>怎么拿到这两项？</summary><div class="monitor-hint" style="margin-top:6px">1. 打开提醒群 → 右上角群设置 → 机器人 → 添加机器人 → 自定义。\n2. 安全设置选「加签」，复制加签密钥。\n3. 完成后复制机器人地址（以 https://oapi.dingtalk.com/robot/send 开头）。</div></details><div class="inl"><button class="btn sm" id="wzRobotBtn" onclick="wzRobot()">保存机器人并发测试提醒</button></div><div class="warnbox" id="wzRobotNeed" style="margin-top:8px">要先把机器人填好，并成功发出一条测试提醒，才能点「下一步」。</div>`)+res}
else{main=wz.nm==='create'?'建群':wz.nm==='existing'?'绑定':'下一步';const nm=esc(v.my_name||'提醒');
p1=WZ_H('① 提醒群')+`<div class="rcs" role="radiogroup" aria-label="提醒群怎么设置">${rcOpt('wznm','create',wz.nm,'让助手帮我建一个提醒群','群名「群消息助手·'+nm+'」，里面只有你自己',3,"wzNM(this.value)")}${rcOpt('wznm','existing',wz.nm,'用我已经建好的群','搜出来选一个只有你自己的群，不能是正在监听的群',0,"wzNM(this.value)")}</div>`+
(wz.nm==='existing'?`<div class="fld"><label for="wzNQuery">搜索你的提醒群</label><div class="askrow"><input type="text" id="wzNQuery" maxlength="100" placeholder="输入群名关键词" value="${esc(wz.nq)}" oninput="wz.nq=this.value"><button class="btn" id="wzNSearchBtn" onclick="wzNSearch()">搜索</button></div></div><div id="wzNHint" class="monitor-hint" style="margin-top:6px"></div><div class="wlist" id="wzNResults"></div><div class="picked" id="wzNPicked"></div>`:'')}
b.innerHTML=box+`<p class="wlead">提醒群是只有你自己的群。助手把需要你处理的事发到这里，你也在这里回「#编号 可以发送」这类指令。不要用有同事在的群，更不要用上一步选的监听群。</p>`+p1+p2;if(wz.nm==='existing'&&!n.bound)wzNList()}
else{const n=v.notify||{},g=wz.gd||{},ad=wz.add,miss=wzMissing(),lst=[];
const grp=ad.groups.length||g.names&&g.names.length?`<li><b>${wz.lk?'新加的监听群':'监听的群'}：</b>${esc((g.rows&&g.rows.length?g.rows:wz.lk?ad.groups:g.names||[]).join('、'))}（${esc(g.mode||'')}）</li>${g.send?`<li><b>处理方式：</b>${esc(g.send)}</li>`:''}${g.pl?'<li><b>人员表：</b>助手正在从你选的群里读取成员。稍后到「监听设置 → 项目 → 人员表」给每个人补上角色和负责什么。</li>':''}`:'';
const made=ad.projects.length?`<li><b>新建的项目：</b>${esc(ad.projects.join('、'))}</li>`:'';
let top;if(wz.lk){const any=ad.roles.length||ad.projects.length||ad.groups.length;top=`<div class="wdone-h2">${any?'已添加':'没有新增内容'}</div>`+(any?`<ul>${ad.roles.length?`<li><b>岗位：</b>${esc(ad.roles.join('、'))}</li>`:''}${made}${grp}</ul>`:'')}
else{top=`<ul><li><b>岗位：</b>${esc(wz.skipRoles||wzRoleNames()||'（没选）')}</li>${made}${!(g.names&&g.names.length)?'<li><b>监听的群：</b>还没加，以后在「监听设置」里加</li>':''}${grp}</ul>`}
const hasGroups=g.names&&g.names.length,liveN=((S&&S.groups)||[]).length;
b.innerHTML=`<div class="wdone"><div class="wdone-h">${miss.length?'已保存，还有内容没设置完':'✅ 设置好了'}</div>${top}<div class="wdone-h2">提醒</div><ul><li><b>提醒群：</b>${n.bound?esc(n.name||'提醒群'):'还没设置'}</li><li><b>提醒机器人：</b>${!n.robot?'还没配置':wz.rt&&wz.rt.g==null?'已保存，未能核对是否在提醒群，请到提醒群确认收到测试提醒':wz.rt&&wz.rt.g===true?'已接通':'已配置'}</li></ul>${miss.length?`<div class="wdone-warn"><b>还差一步，助手才能开始工作：</b><ul>${miss.map(x=>`<li>${esc(x.t)}${x.step?` <button class="btn sm" onclick="wzJump(${x.step})">去设置提醒</button>`:''}</li>`).join('')}</ul></div>`:''}<div class="wdone-h2">接下来</div><ul>${hasGroups?'<li>群里有人找你时，要你判断的消息和写好的草稿会出现在操作台的三栏里；'+(g.auto?'你开了'+esc((g.send||'').split('（')[0])+'，符合条件的回复助手会直接发出，并提醒你发了什么。':'助手不会自己往群里发消息。')+'</li>':liveN?'<li>已有 '+liveN+' 个群在监听，这次没有新加群；群里有人找你时，要你判断的消息和草稿会出现在操作台的三栏里。要再加群，点右上角「安装向导」或「监听设置」。</li>':'<li>要监听的群，请点右上角「安装向导」或「监听设置」添加，助手才会开始工作。</li>'}${wzFn()?'':'<li>项目的规则和人员表如果是现成的，请到「监听设置」→ 项目 里核对、补全，助手才判断得准。</li>'}<li>还可以让助手留意私聊：到「监听设置 → 私聊」里打开。</li><li>想再加岗位、项目或群：点右上角「安装向导」。</li></ul></div>`;
f.innerHTML='<span class="sp"></span><button class="btn p" onclick="wzFinish()">开始使用</button>';$('wzSteps').querySelectorAll('button').forEach(x=>{x.disabled=true});setTimeout(()=>{const p=f.querySelector('.p');if(p)p.focus()},30);return}
f.innerHTML=back+'<span class="sp"></span><button class="btn p" onclick="wzNext()"'+(wzBlock()?' disabled title="先把提醒机器人配好并发出测试提醒"':'')+'>'+main+'</button>';wzFocus()}
function wzFocus(){setTimeout(()=>{const B=$('wzBody'),n=(wz.view&&wz.view.notify)||{};let t;if(wz.step===1)t=B.querySelector('input[type=checkbox]:not(:disabled)');else if(wz.step===2)t=$('wzQuery');else t=n.bound?(n.robot?null:$('wzRAddr')):(wz.nm==='existing'?$('wzNQuery'):B.querySelector('input[name=wznm]:checked'));if(t)t.focus()},30)}
function wzNM(m){wz.nm=m;wzErr('');wzRender()}
function wzCustomToggle(on){wz.custom.on=on;wzRender();setTimeout(()=>{const t=on?$('wzCName'):$('wzCustomOn');if(t)t.focus()},50)}
function wzToggle(id,on){on?wz.roles.add(id):wz.roles.delete(id);wzRender();const c=[...$('wzBody').querySelectorAll('input[type=checkbox]')].find(x=>(x.getAttribute('onchange')||'').includes("'"+id+"'"));if(c)c.focus()}
function wzList(){const r=$('wzResults');if(!r)return;r.innerHTML=wz.matches.map((g,i)=>`<label class="grow"><input type="checkbox" ${wz.picked.has(g.cid)?'checked':''} ${g.existing?'disabled':''} onchange="wzPick(${i},this.checked)"><span class="gname">${esc(g.name)}</span>${g.members!=null?`<span class="monitor-hint">${esc(g.members)} 人</span>`:''}${g.existing?'<span class="tag t-ok">已在监听</span>':''}</label>`).join('');
$('wzPicked').innerHTML=[...wz.picked.values()].map(g=>`<div class="pgrp"><span class="gname">${esc(g.name)}</span><small class="monitor-hint" style="margin-left:auto;margin-right:8px">归到</small><select aria-label="${esc(g.name)} 归到哪个项目" onchange="wz.gproj.set('${esc(g.cid)}',this.value)">${wzPOpts(g)}</select><button class="btn sm g" aria-label="取消选择" onclick="wzUnpick('${esc(g.cid)}')">×</button></div>`).join('');
$('wzHint').textContent=wz.searched&&!wz.matches.length?'没有搜到群，换个关键词试试。':wz.matches.length?'勾选要监听的群：':'';const p=$('wzFoot').querySelector('.p');if(p&&wz.step===2)p.textContent=wz.picked.size?'下一步（'+wz.picked.size+' 个群）':'下一步（先不加群）'}
// 每个群归哪个项目：默认新建同名项目（已有同名项目就用它）；职能岗位默认「个人」
const wzPName=g=>g.project_name||g.name;
function wzPDef(g){if(wzFn())return 'personal';const same=wzReal().find(p=>p.name===wzPName(g));return same?same.id:'new'}
function wzPOpts(g){const nm=wzPName(g),same=wzReal().some(p=>p.name===nm),cur=wz.gproj.get(g.cid)||wzPDef(g);return (same?'':`<option value="new"${cur==='new'?' selected':''}>新建同名项目「${esc(nm)}」</option>`)+wzReal().map(p=>`<option value="${esc(p.id)}"${cur===p.id?' selected':''}>${esc(p.name)}</option>`).join('')+`<option value="personal"${cur==='personal'?' selected':''}>个人（不归项目）</option>`}
function wzPick(i,on){const g=wz.matches[i];if(on){wz.picked.set(g.cid,g);wz.gproj.set(g.cid,wzPDef(g))}else{wz.picked.delete(g.cid);wz.gproj.delete(g.cid)}wzList()}
function wzUnpick(cid){wz.picked.delete(cid);wz.gproj.delete(cid);wzList()}
async function wzSearch(){const q=wz.query.trim();if(!q)return wzErr('请先输入群名关键词');if(wz.busy)return;wzErr('');const b=$('wzSearchBtn');b.disabled=true;b.textContent='搜索中…';try{const r=await api('/api/monitor/search?q='+encodeURIComponent(q));if(!r.matches)throw Error(r.msg||'群搜索失败');wz.matches=r.matches;wz.searched=true;wzList();if(r.msg)$('wzHint').textContent=r.msg+(wz.matches.length?'':'')}catch(e){wzErr(e.message||'群搜索失败，请检查钉钉登录和网络')}finally{b.disabled=false;b.textContent='搜索'}}
function wzNList(){const r=$('wzNResults');if(!r)return;r.innerHTML=wz.nr.map((g,i)=>`<label class="grow"><input type="radio" name="wznp" ${wz.np&&wz.np.cid===g.cid?'checked':''} ${g.existing?'disabled':''} onchange="wzNPick(${i})"><span class="gname">${esc(g.name)}</span>${g.members!=null?`<span class="monitor-hint">${esc(g.members)} 人</span>`:''}${g.existing?'<span class="tag t-ok">已在监听</span>':''}</label>`).join('');
$('wzNPicked').innerHTML=wz.np?`<span class="tag t-blue">${esc(wz.np.name)}<button aria-label="取消选择" onclick="wzNPick(-1)">×</button></span>`:'';
$('wzNHint').textContent=wz.np&&wz.np.members>1?'这个群有 '+wz.np.members+' 人。提醒群里只应该有你自己，确认没问题再绑定。':wz.ns&&!wz.nr.length?'没有搜到群，换个关键词试试。':wz.nr.length?'选一个只有你自己的群：':''}
function wzNPick(i){wz.np=i<0?null:wz.nr[i];wz.nok=false;wzNList()}
async function wzNSearch(){const q=wz.nq.trim();if(!q)return wzErr('请先输入群名关键词');if(wz.busy)return;wzErr('');const b=$('wzNSearchBtn');b.disabled=true;b.textContent='搜索中…';try{const r=await api('/api/monitor/search?q='+encodeURIComponent(q));if(!r.matches)throw Error(r.msg||'群搜索失败');wz.nr=r.matches;wz.ns=true;wzNList();if(r.msg)$('wzNHint').textContent=r.msg}catch(e){wzErr(e.message||'群搜索失败，请检查钉钉登录和网络')}finally{b.disabled=false;b.textContent='搜索'}}
async function wzRobot(){if(wz.busy)return;wzErr('');const n=wz.view.notify||{},a=wz.ra.trim(),k=wz.rk.trim();if((!n.robot||wz.rnew)&&!(a&&k))return wzErr('请把机器人地址和加签密钥都填上');
wzBusy(true,'发测试提醒中…');try{const r=await api('/api/wizard',{action:'robot',address:a,key:k});wz.view=r.view;wz.ra='';wz.rk='';wz.rnew=false;wz.rt={g:r.in_group};toast('测试提醒已发出')}catch(e){wzErr(e.message||'保存失败，请重试')}wzBusy(false);wzRender()}
async function wzNext(){if(wz.busy)return;if(wz.step===4)return wzFinish();wzErr('');wzBusy(true);try{
if(wz.step===1){const cu=wz.custom,L=wz.view.locked||{},have=L.roles||[],hasLk=have.length||L.custom_role;if(cu.on&&!cu.name.trim())throw Error('请填写岗位名称');
const newIds=[...wz.roles].filter(i=>!have.includes(i)),newCu=cu.on&&!L.custom_role;
if(hasLk&&!newIds.length&&!newCu&&!wz.nonProject){wz.reach=Math.max(wz.reach,1);wz.step=2}
else{const r=await api('/api/wizard',{action:'roles',roles:[...wz.roles],non_project:wz.nonProject,custom:cu.on?{name:cu.name.trim(),duty:cu.duty.trim()}:undefined});wz.view=r.view;const m=wzRN();wz.add.roles=wz.add.roles.concat(newIds.map(i=>m[i]||i).filter(x=>!wz.add.roles.includes(x)),newCu?[cu.name.trim()]:[]);
if(r.skip_project){wz.skipRoles=wz.view.non_project.name+'（'+(r.note||'')+'）';wz.reach=2;wz.step=3;wz.busy=false;wzRender();return}wz.skipRoles='';wz.reach=Math.max(wz.reach,1);wz.step=2}}
else if(wz.step===2){let h=null,pl=false,made=[],rows=[];if(wz.picked.size){h=hdlRead('wz');const G=[...wz.picked.values()],gr=await api('/api/wizard',{action:'group',assign:G.map(g=>({cid:g.cid,project:wz.gproj.get(g.cid)||wzPDef(g)})),...h});wz.view=gr.view||wz.view;pl=!!(gr&&gr.people_loading);made=(gr&&gr.created)||[];const pm=(gr&&gr.projects)||{},PN=id=>id==='personal'?'个人':((wz.view.projects||[]).find(p=>p.id===id)||{}).name||id;rows=G.map(g=>g.name+' → '+PN(pm[g.cid]))}else{await api('/api/wizard',{action:'dismiss'})}
const names=[...wz.picked.values()].map(g=>g.name);wz.gd={names:names,rows:rows,mode:SC[wz.gs]+' · '+MD[wz.gm],send:h&&h.mode==='semi'?'半自动（关键词：'+h.auto_keywords.join('、')+'）':h&&h.mode==='auto'?'自动回复（助手会不经你确认直接在群里发言）':'',auto:!!(h&&(h.mode==='semi'||h.mode==='auto')),pl:pl};wz.add.groups=wz.add.groups.concat(names);wz.add.projects=wz.add.projects.concat(made.filter(x=>!wz.add.projects.includes(x)));wz.picked=new Map();wz.gproj=new Map();wz.reach=Math.max(wz.reach,2);wz.step=3;tick()}
else{const n=wz.view.notify||{};
if(n.bound){if(wzBlock()){if(wz.ra.trim()&&wz.rk.trim()){wz.busy=false;wzBusy(false);return wzRobot()}throw Error('提醒机器人必须配好：填上机器人地址和加签密钥，点「保存机器人并发测试提醒」，发出去后再点「下一步」')}if(wz.ra.trim()||wz.rk.trim()){wz.busy=false;wzBusy(false);return wzRobot()}return wzToDone()}
if(wz.nm==='existing'&&!wz.np)throw Error('请先搜索并选一个群');
const r=await api('/api/wizard',{action:'notify_group',mode:wz.nm,cid:wz.nm==='existing'?wz.np.cid:undefined,confirm:!!(wz.nm==='existing'&&wz.nok)});if(r.need_confirm){wz.nok=true;throw Error(r.msg)}wz.nok=false;wz.view=r.view;wz.np=null;toast(r.created?'提醒群已建好':'提醒群已绑定');tick()}
}catch(e){wzErr(e.message||'保存失败，请重试')}wzBusy(false);wzRender()}
$('wizardDialog').addEventListener('cancel',e=>{e.preventDefault();if(!wz.busy)wzClose()});
$('wizardDialog').addEventListener('keydown',e=>{if(e.key!=='Enter'||e.isComposing)return;const t=e.target;if(t.tagName==='BUTTON'||t.tagName==='SUMMARY'||t.tagName==='TEXTAREA')return;e.preventDefault();if(t.id==='wzQuery')wzSearch();else if(t.id==='wzNQuery')wzNSearch();else wzNext()});
let setupHid=false;function setupUI(){const m=S.setup_missing||[],t=m.length?'还没设置：'+m.join('、'):'安装向导';$('wzDot').hidden=!m.length;$('wzBtn').title=t;$('wzBtn').setAttribute('aria-label',m.length?'安装向导，'+t:'安装向导');
let h=setupHid;try{h=h||!!sessionStorage.getItem('qa-wzbar')}catch(e){}const w=S.setup_warnings||[],bar=$('setupBar');bar.hidden=!(m.length||w.length)||h;if(!bar.hidden)$('setupTxt').textContent=(m.length?'还有 '+m.length+' 项没设置：'+m.join('、'):'')+(w.length?(m.length?'；':'')+w.join('；')+'（到「监听设置 → 项目」重新生成）':'')}
function setupHide(){setupHid=true;try{sessionStorage.setItem('qa-wzbar','1')}catch(e){}$('setupBar').hidden=true}
let wzAuto=false;function wzMaybe(){if(wzAuto||!S||!(S.wizard_needed||S.wizard_repop))return;wzAuto=true;try{if(sessionStorage.getItem('qa-wz'))return;sessionStorage.setItem('qa-wz','1')}catch(e){}
if(S.wizard_repop)api('/api/wizard',{action:'popped'}).catch(()=>{});openWizard(wzFirst())}
// 没配完的人从第一个没配的步骤开始（中途刷新、重启后也一样）；全部配完才从第 1 步开始看
function wzFirst(){return S&&(S.setup_missing||[]).length?(S.setup_first_step||1):1}
let ticking=false;async function tick(){if(ticking)return;ticking=true;try{const value=await api('/api/state');if(!value.judge)throw Error(value.msg||'无法读取状态');S=value;AT=value.at_names||{};$('conn').classList.remove('on');render();wzMaybe()}catch(e){$('conn').textContent='连接中断 · '+errText(e)+' · 正在重试（下面是最后一次读到的内容）';$('conn').classList.add('on')}finally{ticking=false}}
function focusCard(no){const c=findItem(no);if(!c)return;requestAnimationFrame(()=>{const el=document.querySelector(`.card[data-no="${CSS.escape(no)}"]`);if(!el)return;el.scrollIntoView({block:'nearest'});el.classList.add('flash');setTimeout(()=>el.classList.remove('flash'),2200)})}

// ---------- 操作：确认 → 卡片内显示进度和结果 → 处理完卡片收起 ----------
function confirmAction(action,c,text){return new Promise(resolve=>{const d=$('actionDialog'),note=$('actionNote'),manual=action==='manual_done',explain=manual||action==='not_mine',drop=action==='drop',ok=$('actionOK'),pv=$('actionPreview');
const where=c&&c.group?'「'+c.group+'」':'原会话',body=action==='send'?(c&&c.draft):text;
$('actionTitle').textContent=manual?'已手动处理':explain?'不归我':drop?'这条草稿不发':'发送到'+where;
$('actionHint').textContent=manual?'请说明你在哪里、如何处理了这条消息。已有验证任务会继续保留执行进度，不会据此标成验收通过。':explain?'请填写这件事不归你的原因。':drop?'草稿不会发出去，这件事会移到「已处理」。':'确认将下面这段回复以你的身份发到'+where+'？';
pv.hidden=explain||drop||!body;pv.innerHTML=body?readable(body):'';note.hidden=!explain;note.required=explain;note.value='';ok.className='btn '+(drop?'dp':'p');ok.textContent=manual||explain?'确认':drop?'确认不发':'确认发送';
let settled=false;const finish=value=>{if(settled)return;settled=true;d.close();resolve(value)};$('actionCancel').onclick=()=>finish(null);d.oncancel=e=>{e.preventDefault();finish(null)};ok.onclick=()=>{if(explain&&!note.value.trim()){note.setCustomValidity('请填写处理说明');note.reportValidity();return}finish(explain?note.value.trim():true)};
note.oninput=()=>note.setCustomValidity('');note.onkeydown=e=>{if(e.key==='Enter'&&(e.metaKey||e.ctrlKey)){e.preventDefault();ok.click()}};note.setCustomValidity('');d.showModal();if(explain)note.focus();else ok.focus()})}
const DOING={send:'正在发送…',edit_send:'正在发送…',reply_new:'正在发送…',drop:'正在标记不发…',stash:'正在暂存…',ask:'正在提交问题…',not_mine:'正在标记不归我…',manual_done:'正在标记已处理…'};
const DONE={send:'已发送',edit_send:'已发送',reply_new:'已发送',drop:'已标记不发',not_mine:'已标记不归我',manual_done:'已标记已处理'};
async function go(no,action,text){if(pendingActions.has(no))return toast('这条消息正在处理，请稍候');const c=findItem(no);
if(['send','edit_send','reply_new','manual_done','not_mine','drop'].includes(action)){const answer=await confirmAction(action,c,text);if(answer===null)return;if(['manual_done','not_mine'].includes(action))text=answer}
pendingActions.add(no);U(no).st=['info','<span class="spin"></span>'+DOING[action]];render();
try{const r=await api('/api/act',{no,action,text:text||''}),msg=r.msg||'请查看处理结果',ok=msg==='已处理';
if(ok&&DONE[action]){U(no).st=['ok','✓ '+DONE[action]+'，这张卡片会移到「已处理」'];delete edits[no];doneCache.delete(no);pendingActions.delete(no);render();
const el=document.querySelector(`.card[data-no="${CSS.escape(no)}"]`);if(el)el.dataset.keep='1';toast(no+' '+DONE[action]);gone.add(no);setTimeout(()=>gone.delete(no),15000);
setTimeout(()=>{if(el){el.style.maxHeight=el.scrollHeight+'px';void el.offsetHeight;el.classList.add('leaving');setTimeout(()=>{el.remove();delete ui[no];render()},380)}},900);return}
if(ok&&action==='stash'){U(no).st=['ok','✓ 已暂存，没有发出'];delete edits[no]}
else if(action==='ask'){U(no).st=['info',esc(msg)];U(no).ask=false}
else U(no).st=['err',esc(msg)];if(!ok&&action!=='ask')toast(msg,'err')}
catch(e){U(no).st=['err',esc(e.name==='AbortError'?'等待结果超时，请先到「已处理」里确认，勿重复发送':'操作未确认：'+e.message)]}
finally{pendingActions.delete(no);render();tick()}}

// ---------- 会话抽屉：点卡片打开，像 v1 一样直接看原会话并定位到被提及的那条 ----------
let convNo=null,convKind='',convReq=0;
function cardClick(e,no){if(e.target.closest('button,a,input,textarea,select,label,summary,.c-ask'))return;openConv(no)}
function markSel(){document.querySelectorAll('main .card').forEach(e=>e.classList.toggle('sel',e.dataset.no===convNo))}
function bubbles(rows,source){const guess=!rows.some(r=>r.anchor||r.reply);return rows.map(m=>{const a=m.anchor||(guess&&m.text&&source&&String(source).startsWith(String(m.text||'').slice(0,30)));return `<div class="bub${m.reply?' reply':a?' anchor':''}"${a?' data-anchor="1"':''}>${av(m.who)}<div class="b">${m.reply?(m.missing?'<div class="lab">已发送回复（会话里没找到这条，可能已撤回或发出时改过）</div>':m.unread?'<div class="lab">已发送回复（这次没读到会话消息，稍后再打开看）</div>':'<div class="lab">已发送回复</div>'):a?'<div class="lab">被提及的原消息</div>':''}<div class="w"><b>${esc(m.who)}</b><span>${esc((m.time||'').slice(5,16))}</span></div><div class="tx readable">${readable(m.text)}</div></div></div>`}).join('')}
function isGroup(x){return !!(x&&x.group&&!String(x.group).startsWith('私聊'))}   // 12-10 本人：群消息标题写人名，像私聊
function convTitle(x){return isGroup(x)?x.group:(x&&x.who)||''}
function convWho(x){return isGroup(x)&&x.kind!=='auto'&&x.who?x.who:''}   // 群里的事：发消息的人写在群名后面（值守自动回复的留痕没有发消息的人）
function scrollAnchor(){requestAnimationFrame(()=>{const b=$('cbody'),a=b.querySelector('[data-anchor]')||b.querySelector('.bub.reply');if(a){a.scrollIntoView({block:'center'});a.classList.add('pulse')}else b.scrollTop=1e9})}
function showConv(){for(const x of ['panel','chatPanel'])$(x).classList.remove('on');$('mask').classList.remove('on');$('conv').classList.add('on');markSel()}
function closeConv(silent){if(!$('conv').classList.contains('on')&&!convNo)return;$('conv').classList.remove('on');convNo=null;convKind='';convReq++;markSel()}
async function openConv(no){if(!S)return;const c=findItem(no);if(!c)return openDoneConv(no);convNo=no;convKind=c._k;const r=++convReq;showConv();
$('cav').innerHTML=av(convTitle(c));$('ctitle').textContent=convTitle(c);$('csub').textContent=`${convWho(c)?convWho(c)+' · ':isGroup(c)?'':(c.group||'私聊')+' · '}${no} · ${c.at}`;
$('cbody').innerHTML='<div class="skeleton short"></div><div class="skeleton"></div><div class="skeleton"></div>';$('cfoot').innerHTML='';$('cfoot')._h=null;convFoot();
try{const t=await api('/api/thread?no='+encodeURIComponent(no));if(r!==convReq)return;$('cbody').innerHTML=bubbles(t,c.text)+(c.reason?`<div class="cnote"><b>AI 判断：</b>${esc(c.reason)}</div>`:'');scrollAnchor()}
catch(e){if(r===convReq)$('cbody').innerHTML='<div class="empty">读取会话失败：'+esc(errText(e))+'<br>卡片上的按钮照常可用</div>'}}
function convFoot(){const c=findItem(convNo);if(!c)return;const f=$('cfoot'),no=c.no;
if(c.can_send&&!f.querySelector('textarea')){f.innerHTML=`${c._k==='send'?`<label class="ailab">${IC.ai}AI 草稿 <span>可以直接改，和卡片上同步</span></label>`:'<div class="cl">回复内容</div>'}<textarea id="convTa"${c._k==='send'?' class="ai"':''} aria-label="${c._k==='send'?'AI 草稿，可以直接改':'回复内容'}" placeholder="写回复内容；Ctrl+Enter 也可以发送"></textarea><div class="c-acts" id="convActs"></div><div class="c-ask" id="convAsk" hidden><textarea class="q ask" rows="1" id="convAskQ" aria-label="问 AI" placeholder="问 AI：依据是什么？帮我改得客气点…（Shift+Enter 换行）" onkeydown="if(event.key===\'Enter\'&&!event.shiftKey&&!event.isComposing){event.preventDefault();askConv()}"></textarea><button class="act ai" onclick="askConv()">提问</button></div><div class="c-status" id="convSt"></div>`;
const ta=$('convTa');ta.value=edits[no]??(c.draft||'');ta.oninput=()=>{edits[no]=ta.value;render()};ta.onkeydown=e=>{if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)&&!e.isComposing){e.preventDefault();sendCard(no)}}}
else if(!c.can_send&&!$('convActs')){f.innerHTML='<div class="cl">这个群设为只看，请在钉钉里回复</div><div class="c-acts" id="convActs"></div><div class="c-ask" id="convAsk" hidden><textarea class="q ask" rows="1" id="convAskQ" aria-label="问 AI" placeholder="问 AI：依据是什么？帮我改得客气点…（Shift+Enter 换行）" onkeydown="if(event.key===\'Enter\'&&!event.shiftKey&&!event.isComposing){event.preventDefault();askConv()}"></textarea><button class="act ai" onclick="askConv()">提问</button></div><div class="c-status" id="convSt"></div>'}
const ta=$('convTa');if(ta&&document.activeElement!==ta){const want=edits[no]??(c.draft||'');if(ta.value!==want)ta.value=want}
const busy=pendingActions.has(no),dis=busy?'disabled':'',edited=c._k==='send'&&curText(no).trim()!==String(c.draft||'').trim();
setHTML($('convActs'),(c.can_send?B('send',`sendCard('${no}')`,IC.send+(c._k==='send'?(edited?'改了再发':'发送'):'发送回复'),dis)+B('stash',`stashCard('${no}')`,IC.stash+'暂存',dis):'')+
B('done',`go('${no}','manual_done')`,'已手动处理',dis)+(c._k==='send'?B('no',`go('${no}','drop')`,'不发',dis):B('no',`go('${no}','not_mine')`,'不归我',dis))+B('ai','toggleConvAsk()',IC.ai+'问 AI',dis,`aria-expanded="${!$('convAsk').hidden}"`));
const u=U(no),st=$('convSt');st.className='c-status'+(u.st?' '+u.st[0]:'');setHTML(st,u.st?u.st[1]:'')}
function toggleConvAsk(){const a=$('convAsk');a.hidden=!a.hidden;convFoot();if(!a.hidden)$('convAskQ').focus()}
function askConv(){const no=convNo,q=$('convAskQ'),t=q?q.value.trim():'';if(!t)return setStatus(no,'err','先写下要问 AI 的问题');go(no,'ask',t).then(()=>{if(q)q.value='';if($('convAsk'))$('convAsk').hidden=true;convFoot()})}
async function openDoneConv(no){const d0=S.done.find(x=>x.no===no);if(!d0)return;convNo=no;convKind='done';const r=++convReq;showConv();
$('cav').innerHTML=av(convTitle(d0));$('ctitle').textContent=convTitle(d0);$('csub').textContent=`${no} · ${d0.done} 处理`;$('cbody').innerHTML='<div class="skeleton short"></div><div class="skeleton"></div>';$('cfoot').innerHTML='';$('cfoot')._h=null;
try{const d=doneCache.get(no)||await api('/api/done?no='+encodeURIComponent(no));if(r!==convReq)return;if(!d.no)throw Error('没找到这条记录');if(!d.thread_failed)doneCache.set(no,d);
$('ctitle').textContent=convTitle({...d0,...d});$('csub').textContent=`${convWho({...d0,...d})?convWho({...d0,...d})+' · ':''}${no} · 收到 ${d.at||''} · 处理 ${d.done||''}`;$('cbody').innerHTML=bubbles(d.thread||[],d.text)+(d.reason?`<div class="cnote"><b>AI 判断：</b>${esc(d.reason)}</div>`:'')+(d.qa||[]).map(q=>`<div class="cnote"><b>问 AI：</b>${esc(q['问'])}<div class="readable">${readable(q['答'])}</div></div>`).join('');
$('cfoot').innerHTML=d.sent?`<div class="sent"><div class="l">已发出${d.sent_at?' · '+esc(d.sent_at):''}</div>${esc(atText(d.sent))}</div>${d.confirm?`<div class="cl" style="margin-top:6px">确认方式：${esc(d.confirm)}</div>`:''}`:`<div class="cl">处理说明</div><div class="readable">${readable(d.why)}</div>`;scrollAnchor()}
catch(e){if(r===convReq)$('cbody').innerHTML='<div class="empty">读取失败：'+esc(errText(e))+'</div>'}}

// ---------- 抽屉：每日汇报 / 各群最近消息 / 提醒群对话 ----------
function openDrawer(id){lastFocus=document.activeElement;for(const x of ['panel','chatPanel'])$(x).classList.toggle('on',x===id);closeConv(true);$('mask').classList.add('on')}
function closeAll(){const was=$('panel').classList.contains('on')||$('chatPanel').classList.contains('on');$('panel').classList.remove('on');$('chatPanel').classList.remove('on');$('mask').classList.remove('on');if(was&&lastFocus&&document.contains(lastFocus))lastFocus.focus({preventScroll:true})}
let preq=0;
// 每日汇报：和提醒群机器人发的「每日汇报」同一份内容，只读本机记录，不另外发钉钉
async function openReports(){const r=++preq;openDrawer('panel');$('ptitle').textContent='每日汇报';$('psub').textContent='和提醒群里机器人发的汇报一致，只存在本机';$('pbody').innerHTML='<div class="skeleton"></div><div class="skeleton short"></div>';
try{const rows=await api('/api/reports');if(r!==preq)return;$('pbody').innerHTML=rows.map(x=>`<div class="item"><div class="w">${esc(x.time)} · ${esc(x.title)}</div><div class="readable">${readable(x.text)}</div></div>`).join('')||'<div class="empty">还没有汇报记录（每天上岗时会发一份）</div>'}catch(e){if(r===preq)$('pbody').textContent='读取失败：'+errText(e)}}
// 顶栏「值守中」点开：按群看最近消息
let hgroups=null;
function htabs(gs){return '<div class="gtabs" role="group" aria-label="选择群">'+gs.map(g=>`<button class="btn sm${g.cid===hsel?' p':''}" aria-pressed="${g.cid===hsel}" onclick="openH('${g.cid}')">${esc(g.name)}</button>`).join('')+'</div>'}
async function openH(cid){const r=++preq;if(!$('panel').classList.contains('on'))openDrawer('panel');$('ptitle').textContent='最近消息';$('psub').textContent='按群看，每个群最近 30 条 · 只读，要回复请在卡片或钉钉里处理';
if(!hgroups||!cid){$('pbody').innerHTML='<div class="skeleton"></div><div class="skeleton short"></div><div class="skeleton"></div>';try{hgroups=await api('/api/groups')}catch(e){if(r===preq)$('pbody').textContent='读取失败：'+errText(e);return}if(r!==preq)return}
const gs=hgroups;if(!gs.length){$('pbody').innerHTML='<div class="empty">没有监听的群</div>';return}hsel=cid||hsel||gs[0].cid;
$('pbody').innerHTML=htabs(gs)+'<div class="skeleton"></div><div class="skeleton short"></div><div class="skeleton"></div>';
let t;try{t=await api('/api/history?cid='+encodeURIComponent(hsel))}catch(e){if(r===preq)$('pbody').innerHTML=htabs(gs)+'<div class="empty">读取失败：'+esc(errText(e))+'</div>';return}if(r!==preq||!$('panel').classList.contains('on'))return;
$('pbody').innerHTML=htabs(gs)+(t.map(m=>`<div class="bub">${av(m.who)}<div class="b"><div class="w"><b>${esc(m.who)}</b><span>${esc((m.time||'').slice(5,16))}</span></div><div class="tx readable">${readable(m.text)}</div></div></div>`).join('')||'<div class="empty">没有消息</div>');$('pbody').scrollTop=1e9}
// 提醒群对话：钉钉提醒群里你和机器人的对话原样搬到这里；在这里发 = 以你的身份发到提醒群，两边始终一致
const STAGE={queued:'已排队',running:'处理中',replied:'已回复',answered:'已回复',done:'已处理',failed:'处理失败',interrupted:'中断了'};
async function loadChat(){const rows=await api('/api/chat');const b=$('chatBody'),atEnd=b.scrollTop+b.clientHeight>=b.scrollHeight-40;
const h=rows.map(r=>r.me?`<div class="item me"><div class="w">你 · ${esc(r.time)}${r.stage?' · '+esc(STAGE[r.stage]||r.stage):''}</div><div class="readable">${readable(r.text)}</div>${r.error?`<div class="w" style="color:var(--red)">${esc(r.error)}</div>`:''}</div>`
:`<div class="item"><div class="w">机器人 · ${esc(r.time)}${r.delivered===false?' · <span class="tag t-red">钉钉没送达</span>':''}</div><div class="readable"><b>${esc(r.title||'')}</b></div><div class="readable">${readable(r.text)}</div></div>`).join('')||'<div class="empty">还没有对话</div>';if(setHTML(b,h)&&atEnd)b.scrollTop=1e9}
function openChat(){openDrawer('chatPanel');if(!$('chatBody').innerHTML)$('chatBody').innerHTML='<div class="skeleton"></div><div class="skeleton short"></div>';loadChat().then(()=>{$('chatBody').scrollTop=1e9;$('chatInput').focus()}).catch(e=>{$('chatBody').textContent='读取失败：'+errText(e)})}
async function sendChat(){const t=$('chatInput').value.trim();if(!t)return;const btn=$('chatSend');$('chatInput').value='';btn.disabled=true;let r=null;try{r=await api('/api/say',{text:t})}catch(e){}finally{btn.disabled=false}
if(!r||!r.msg){$('chatInput').value=t;return toast('没发出去，内容已放回输入框','err')}toast(r.msg);loadChat().catch(()=>{});setTimeout(()=>loadChat().catch(()=>{}),3000)}

// 外观：跟随系统 / 浅色 / 深色（只记在这个浏览器里）
let theme='auto';try{theme=localStorage.getItem('qa-theme')||'auto'}catch(e){}
const THEME={auto:'跟随系统',light:'浅色',dark:'深色'};
function applyTheme(){if(theme==='auto')delete document.documentElement.dataset.theme;else document.documentElement.dataset.theme=theme;$('themeBtn').innerHTML='<span class="em" aria-hidden="true">🌓</span>';$('themeBtn').setAttribute('aria-label','外观：'+THEME[theme]);$('themeBtn').title='外观：'+THEME[theme]+'（点一下切换）'}
function cycleTheme(){theme={auto:'light',light:'dark',dark:'auto'}[theme]||'auto';try{localStorage.setItem('qa-theme',theme)}catch(e){}applyTheme()}
applyTheme();
// 键盘只保留通用习惯：Esc 关闭抽屉 / 清空搜索；回复框里 Ctrl(⌘)+Enter 发送；单行输入框回车提交
document.addEventListener('keydown',e=>{if(e.key!=='Escape'||document.querySelector('dialog[open]'))return;if($('panel').classList.contains('on')||$('chatPanel').classList.contains('on')){e.preventDefault();return closeAll()}if($('conv').classList.contains('on')&&!/^(INPUT|TEXTAREA)$/.test(e.target.tagName)){e.preventDefault();return closeConv()}
if(e.target.id==='taskSearch'&&e.target.value){e.target.value='';taskQuery='';render()}});
if(window.Notification&&Notification.permission==='default'){$('notif').style.display='';$('notif').onclick=()=>Notification.requestPermission().then(()=>$('notif').style.display='none')}
// 有新事件时助手会用浏览器打开带 focus 的链接（弹到最前面）；新页面打开后通知旧页面关掉，始终只留一个操作台
const FOCUS=new URLSearchParams(location.search).get('focus'),PJ=new URLSearchParams(location.search).get('p');let alive=true;
try{const bc=new BroadcastChannel('qa-console');const me=Date.now()+Math.random();bc.postMessage({t:'new',me});
bc.onmessage=m=>{if(m.data&&m.data.t==='new'&&m.data.me!==me){alive=false;window.close();setTimeout(()=>{document.body.innerHTML='<div class="empty" style="margin-top:20vh">操作台已在新标签页打开，这一页可以关掉了。</div>'},300)}}}catch(e){}
tick().then(()=>{if(PJ&&S&&(S.projects||[]).some(p=>p.id===PJ))setProj(PJ);if(FOCUS)focusCard(FOCUS);if(FOCUS||PJ){const q=new URLSearchParams(location.search);q.delete('focus');q.delete('p');history.replaceState(null,'',location.pathname+(q.toString()?'?'+q.toString():'')+location.hash)}});setInterval(()=>{if(alive)tick()},3000);
</script></body></html>"""
PAGE = PAGE.replace("__HELP_URL__", HELP_URL)
