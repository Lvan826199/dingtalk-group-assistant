"""通过「AI测试平台调试通知群」的自定义机器人（加签）给用户发提醒。只发需要用户拍板 / 只有用户能做的事。

凭据：~/.config/dingtalk/aitest-webhook.json {"webhook": ..., "secret": "SEC..."}（本机，不进仓库、不发群）。
用法：python3 -I notify_user.py "<标题>" "<正文（markdown）>" [--btn "按钮文字=点了发出的话" ...]
（12-08 本人：要他选的事发成按钮卡片，点一下就以本人名义在调试群发出那句话）   （默认 @ 用户本人：要他拍板的事必须 @，用户 11-17 要求）
"""
import base64
import hashlib
import hmac
import json
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request


def format_text(text):
    """还原误传的字面换行，保留代码/路径，钉钉Markdown用空行分段。"""
    # 与安装包共用纯排版函数；导入不会启动操作台、读取助手配置或发送消息。
    from pathlib import Path
    import importlib.util
    source = next((x for x in (Path.home() / "qa-agent/console.py", Path(__file__).resolve().parent.parent / "qa-agent-windows/console.py") if x.exists()), Path("/nonexistent"))   # launchd 读不了桌面，先用已部署的那份（11-25）
    if source.exists():
        import sys
        sys.path.insert(0, str(source.parent))   # 4.0 的 console.py 会 import 同目录的 projects 等模块（11-30 升级后 -I 下找不到，机器人通知全失败）
        try:
            spec = importlib.util.spec_from_file_location("qa_notice_layout", source)
            layout = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(layout)
            if hasattr(layout, "notification_body"):
                return layout.notification_body(text)
        except Exception:
            pass   # 排版函数加载不了也要把通知发出去，走下面的本地排版
        finally:
            sys.path.remove(str(source.parent))
    parts = re.split(r"(```[\s\S]*?```|`[^`\n]+`)", str(text or ""))
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(r"\r\n?", "\n", parts[i].replace("\\r\\n", "\n").replace("\\n", "\n"))
        parts[i] = re.sub(r"\n+", "\n\n", parts[i])
    return "".join(parts).strip()


def mirror(title, text, delivered):
    """机器人结果同步操作台；网页离线由公共桥接落盘补记。"""
    from pathlib import Path
    import importlib.util
    source = next((x for x in (Path.home() / "qa-agent/console.py", Path(__file__).resolve().parent.parent / "qa-agent-windows/console.py") if x.exists()), Path("/nonexistent"))   # launchd 读不了桌面，先用已部署的那份（11-25）
    spec = importlib.util.spec_from_file_location("qa_notice_bridge", source)
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    return bridge.mirror_notification({"title": str(title), "text": str(text),
                                      "delivered": bool(delivered), "source": "duty", "group": "AI测试平台调试通知群",
                                      "time": time.strftime("%Y-%m-%dT%H:%M:%S")})


def send(title, text, at_me=True, buttons=None):
    cfg = json.load(open(os.path.expanduser("~/.config/dingtalk/aitest-webhook.json")))
    me = cfg.get("my_user_id") if at_me else None
    ts = str(int(time.time() * 1000))
    sign = base64.b64encode(hmac.new(cfg["secret"].encode(), f"{ts}\n{cfg['secret']}".encode(), hashlib.sha256).digest()).decode()
    url = f"{cfg['webhook']}&timestamp={ts}&sign={urllib.parse.quote_plus(sign)}"
    body = {"msgtype": "markdown", "markdown": {"title": title, "text": f"### {title}\n\n{format_text(text)}" + (f"\n\n---\n\n@{me}" if me else "")},
            "at": {"isAtAll": False, "atUserIds": [me] if me else []}}
    if buttons:   # actionCard：按钮是 dtmd://dingtalkclient/sendMessage 链接，点了以本人名义在本群发出这句话（和群消息助手同一做法）
        body = {"msgtype": "actionCard", "actionCard": {"title": title, "text": body["markdown"]["text"], "btnOrientation": "0",
                "btns": [{"title": b, "actionURL": "dtmd://dingtalkclient/sendMessage?content=" + urllib.parse.quote(c, safe="")} for b, c in buttons]},
                "at": body["at"]}   # 12-08：actionCard 也要带 at，否则正文末尾的 @工号 显示成一串数字（助手 4.1 早就这么做，12-04 真机验过）
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
    ctx = ssl.create_default_context(cafile="/etc/ssl/cert.pem")  # python.org 版 Python 不带根证书
    delivered = False
    try:
        with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
            res = json.loads(r.read().decode())
        delivered = res.get("errcode") == 0
        if not delivered:
            raise SystemExit(f"钉钉机器人返回错误: {res}")
    finally:
        try:
            synced = mirror(title, text, delivered)
            if not synced:
                print("操作台同步暂不可用，通知已排队补记。", file=sys.stderr)
        except (OSError, ValueError, ImportError):
            print("操作台通知补记失败，请检查桥接与本机写入权限。", file=sys.stderr)
    return res


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    btns, rest = [], sys.argv[3:]
    while rest:
        if rest[0] == "--btn" and len(rest) > 1 and "=" in rest[1]:
            b, c = rest[1].split("=", 1); btns.append((b.strip(), c.strip())); rest = rest[2:]
        else:
            raise SystemExit(__doc__)
    res = send(sys.argv[1], sys.argv[2], buttons=btns or None)
    if not sys.argv[1].startswith(("📡", "⚠️", "⏰")):   # 告警类不算「回了本人」
        # 值守用机器人回了本人：记一笔，群消息助手据此不再补「已收到」回执（3.4.3 降噪）
        try:
            import json, time
            with open(os.path.expanduser("~/qa-agent/logs/duty_robot.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": time.time(), "title": sys.argv[1]}, ensure_ascii=False) + "\n")
        except OSError:
            pass
    print(res)
