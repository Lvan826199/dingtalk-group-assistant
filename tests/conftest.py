import re
"""测试夹具：在临时目录里放一份 agent.py + 配置，按需加载成一个全新的模块；钉钉 / AI 命令全部替身，不碰真实账号。"""
import importlib.util, json, os, shutil, sys, urllib.request, uuid
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class R:
    def __init__(self, code=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = code, out, err


class _Resp:
    def __init__(self, b): self.b = b
    def read(self): return self.b
    def __enter__(self): return self
    def __exit__(self, *x): return False


class RobotHTTP:
    """钉钉机器人 HTTP 的替身：posts 是收到的请求体，errcode 是回给调用方的结果（0 = 发出去了）。"""
    def __init__(self):
        self.posts, self.errcode = [], 0

    def titles(self):
        return [(p.get("markdown") or {}).get("title") for p in self.posts]

    def group_messages(self):
        """把机器人发出的卡片按真实 dws 返回的形状放进「提醒群」：content 是「### 标题\n\n正文」，sendType=robot。"""
        return [{"content": (p.get("markdown") or {}).get("text", ""), "text": (p.get("markdown") or {}).get("text", ""),
                 "sendType": "robot", "sender": "助手", "senderId": "robotId", "createTime": "2026-12-02 17:05:04",
                 "messageId": f"m{i}", "openMessageId": f"om{i}", "conversationId": "cidN", "openConversationId": "cidN"}
                for i, p in enumerate(self.posts)]


@pytest.fixture(autouse=True)
def robot_http(monkeypatch):
    """所有测试里发往钉钉机器人的 HTTP 都不出本机（测试自己再换 urlopen 的，以测试的为准）。"""
    h, real = RobotHTTP(), urllib.request.urlopen

    def fake(req, *a, **k):
        u = getattr(req, "full_url", str(req))
        if u.startswith("https://oapi.dingtalk.com/"):
            h.posts.append(json.loads(req.data.decode("utf-8")))
            return _Resp(json.dumps({"errcode": h.errcode}).encode())
        return real(req, *a, **k)
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return h


@pytest.fixture
def make_agent(tmp_path, monkeypatch):
    """make_agent(cfg) -> (agent 模块, 提醒列表, 命令调用列表)。run / notify 都换成替身；需要真跑命令的测试自己再 monkeypatch。"""
    def _make(cfg=None, fake_run=True):
        home = tmp_path / "home"; app = tmp_path / "app"
        (home / ".qa-agent").mkdir(parents=True, exist_ok=True); app.mkdir(exist_ok=True)
        shutil.copy(os.path.join(ROOT, "agent.py"), app / "agent.py")
        shutil.copy(os.path.join(ROOT, "package_runtime.py"), app / "package_runtime.py")
        if os.path.exists(os.path.join(ROOT, "console.py")):
            shutil.copy(os.path.join(ROOT, "console.py"), app / "console.py")
        (app / "工作手册.md").write_text("# 手册\n", encoding="utf-8")
        base = {"my_name": "本人", "groups": {}, "readonly_groups": {}, "notify_group": "cidN", "scope_confirmed": True, "popup": False, "subscribe_gap_seconds": 0}   # 订阅间隔在专门的测试里验
        (home / ".qa-agent" / "config.json").write_text(json.dumps({**base, **(cfg or {})}, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setenv("HOME", str(home)); monkeypatch.setenv("USERPROFILE", str(home))
        name = "agent_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(name, app / "agent.py")
        a = importlib.util.module_from_spec(spec); sys.modules[name] = a; spec.loader.exec_module(a)
        a.persist_migration()                                              # 后台启动拿到实例锁后写回迁移（发版候选 G），这里按已启动的后台来
        notes, calls = [], []
        a._real_notify = a.notify                                          # 4.0 多项目：测项目机器人路由要用真身
        a.notify = lambda t, x: notes.append((t, x)) or True
        a.RECEIPT_WAIT = 0                                                 # 回执等待（3.4.3 降噪）在测试里不等
        # 老用例按消息 ID 末五位写死编号（mABCDE → #ABCDE）；日期编号本身另有用例（test_no_for_date_sequence）
        a.no_for = lambda mid: "#" + re.sub(r"[^A-Za-z0-9]", "", mid or "")[-5:]
        if fake_run:
            a.run = lambda args, **k: calls.append(args) or R(0, '{"success": true}')
        return a, notes, calls
    return _make
