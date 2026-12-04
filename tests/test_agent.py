"""群消息助手回归测试：每个用例对应一条真实踩过的坑或定下的规则（见 CHANGELOG）。钉钉、AI 都用替身，不碰真实账号。
运行：python -m pytest -q tests"""
import importlib.util, json, os, re, subprocess, sys, time

import pytest

from conftest import R

GROUP = "cidG"


def msg(content, sender="同事", cid=GROUP, mid="m1"):
    return {"conversation_id": cid, "message_id": mid, "sender": sender, "content": content}


def sent(calls):
    """真正发到群里的回复（+messages-reply）"""
    return [c for c in calls if "+messages-reply" in c]


# ---------------- 回复格式（v2.6）
def test_tidy_blank_line_between_lines(make_agent):
    a, _, _ = make_agent()
    assert a.tidy("第一行\n第二行\\n第三行\n\n  ") == "第一行\n\n第二行\n\n第三行"


def drafts(a):
    d = os.path.join(a.HOME, "drafts")
    return sorted(os.listdir(d)) if os.path.isdir(d) else []


def mixed_run(a, calls):
    """AI 替身命令真跑，dws 等其他命令只记下来（不真发消息）。"""
    real = subprocess.run

    def run(args, **k):
        if args and args[0] == sys.executable:
            return real(args, capture_output=True, text=True, encoding="utf-8", **k)
        calls.append(args); return R(0, '{"success": true}')
    a.run = run


def confirm(a, no, how="可以发送"):
    a.relevant(msg(f"{no} {how}", sender="本人", cid="cidN", mid="c-" + no + how))


# ---------------- 别人之间的对话不插话（v2.6）
@pytest.mark.parametrize("content,drafted", [("@另一位同事 看下这个", False), ("@本人 @另一位同事 看下", True), ("@所有人 通知", True), ("没有 at 的消息", True)])
def test_others_conversation_skipped(make_agent, content, drafted):
    a, _, calls = make_agent({"groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "low", "text": "好"}
    a.handle([msg(content)])
    assert bool(drafts(a)) is drafted and not sent(calls)


def test_raw_dingtalk_mention_and_name_in_body_are_not_treated_as_other_only(make_agent):
    a, _, _ = make_agent({"my_name": "示例用户", "groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "high", "text": "已收到，进入 QA 复核。"}
    e = msg("<@example-open-id> 请复核接口（示例用户）", sender="示例同事", mid="mMENTION")
    assert a.relevant(e)
    assert "草稿待确认" in a.handle([e])
    assert a.event_mentions_me(e)


def test_new_item_notification_contains_group_task_and_time(make_agent):
    a, notes, _ = make_agent({"my_name": "示例用户", "groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "high", "text": "已收到，进入 QA 复核。"}
    a.handle([msg("@示例用户 TICKET-845 请复核", sender="示例同事", mid="mNOTICE") | {"create_time": "2026-11-20 14:54:43"}])
    assert notes and "群：测试群" in notes[-1][1] and "TICKET-845" in notes[-1][1] and "2026-11-20 14:54:43" in notes[-1][1]


# ---------------- v2.8 决策权交给人：任何配置都不会自动发出
@pytest.mark.parametrize("cfg", [{}, {"mode": "auto"}, {"auto_reply_groups": [GROUP]}, {"mode": "auto", "auto_reply_groups": [GROUP], "emoji": True}])
def test_never_auto_send(make_agent, cfg):
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}, **cfg})
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "low", "text": "好", "emoji": "赞", "sticker": ""}
    a.handle([msg("@本人 在吗")])
    a.decide = lambda b: {"action": "escalate", "mine": True, "reason": "派活"}
    a.handle([msg("@本人 你来负责一下", mid="m2")])
    a.decide = lambda b: {"action": "ignore", "mine": True, "emoji": "赞"}
    a.handle([msg("@本人 谢谢", mid="m3")])
    assert calls == []                                                    # 没有发消息、没有回执、没有点表情
    assert any("草稿待你确认" in t for t, _ in notes) and any("需要你处理" in t for t, _ in notes)


def test_status_events_are_logged_and_announced(make_agent):
    a, notes, _ = make_agent({"status_notifications": True})
    a.status_event("收到消息", "测试群 / 同事：请核实版本", announce=True)
    a.status_event("处理完成", "已写入草稿", announce=True)
    rows = [json.loads(x) for x in open(a.STATUS_LOG, encoding="utf-8").read().splitlines()]
    assert [x["stage"] for x in rows[-2:]] == ["收到消息", "处理完成"]
    assert any("收到消息" in t for t, _ in notes) and any("处理完成" in t for t, _ in notes)


@pytest.mark.parametrize("decision,expected", [
    ({"action": "ignore", "reason": "只是版本公告"}, "不回复：只是版本公告"),
    ({"action": "escalate", "mine": True, "reason": "需要本人决定排期"}, "等待本人处理"),
    ({"action": "reply", "mine": True, "text": "当前测试服 abc123", "reason": "已核对发布记录"}, "草稿待确认，尚未发送"),
])
def test_worker_reports_actual_result_with_message_context(make_agent, decision, expected):
    a, _, calls = make_agent({"groups": {GROUP: "测试群"}, "status_notifications": False})
    a.decide = lambda b: decision
    a.READY.put([msg("@本人 帮看当前版本", mid="mREPORT")])
    window = iter([True, False]); a.in_window = lambda: next(window)
    a.worker()
    rows = [json.loads(x) for x in open(a.STATUS_LOG, encoding="utf-8")]
    assert [r["stage"] for r in rows] == ["开始处理", "处理完成"]
    assert expected in rows[-1]["detail"]
    assert rows[-1]["group"] == "测试群" and rows[-1]["sender"] == "同事" and rows[-1]["message_id"] == "mREPORT"
    assert not sent(calls)


@pytest.mark.parametrize("fail", [False, True])
def test_report_only_says_sent_after_successful_confirmation(make_agent, fail):
    a, _, calls = make_agent({"groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "text": "当前版本 abc123", "reason": "发布记录"}
    a.handle([msg("@本人 当前版本？", mid="mABCDE")])
    if fail:
        a.run = lambda *args, **kwargs: R(1, '{"success": false}', '服务不可用')
    confirm(a, "#ABCDE")
    rows = [json.loads(x) for x in open(a.STATUS_LOG, encoding="utf-8")]
    assert any(r["stage"] == ("发送失败" if fail else "已发送") for r in rows)
    assert bool(drafts(a)) is fail
    if fail:
        assert not any(r["stage"] == "已发送" for r in rows)












def test_same_task_from_second_group_gets_own_item_with_hint(make_agent):
    """12-02 起跨会话不归并（归并后确认会发回旧会话）：各出各的编号，新事项记下「可能是同一件事」。同一会话里照旧归并。"""
    a, notes, _ = make_agent({"groups": {GROUP: "测试群", "cidH": "协调群"}})
    first = msg("@本人 正式服按 Jira 24680 评论 135790 验 Go 推送", cid=GROUP, mid="msgTASK111")
    second = msg("@本人 已上线，继续按 24680 / 135790 验证", cid="cidH", mid="msgTASK222")
    n1 = a.open_add(first, "draft", "草稿")
    n2 = a.open_add(second, "draft", "重复安排")
    assert n1 != n2
    items = a._open_load()
    assert items[n1]["task_key"] == items[n2]["task_key"] == "comment:135790|jira:24680"
    assert items[n2]["maybe_same"] == n1 and n1 in a.same_task_hint(n2)
    third = msg("@本人 24680 / 135790 补一句", cid=GROUP, mid="msgTASK333")
    assert a.open_add(third, "draft", "同群补充") == n1
    assert a._open_load()[n1]["related_message_ids"] == ["msgTASK333"]


def test_task_key_keeps_issue_number(make_agent):
    a, _, _ = make_agent({})
    assert a.task_key(msg("OPS-1999-019 防刷验收")) == "issue:OPS-1999-019"
    assert a.task_key(msg("OPS-1999-018 R03 复测")) == "issue:OPS-1999-018"










def test_auto_reply_commands_rejected_and_readonly_toggle(make_agent):
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}})
    say = lambda t: a.relevant(msg(t, sender="本人", cid="cidN", mid=t))
    say("测试群 自动回复"); say("确认开启 测试群")
    assert all("自动回复在操作台按群设置" in t for t, _ in notes[-2:])         # 12-02：4.0 的说明（原来是过期的「不提供自动回复」）
    say("测试群 只看")
    assert not a.can_reply(GROUP)
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "low", "text": "好"}
    a.handle([msg("@本人 在吗")])
    assert not drafts(a) and any("需要你处理" in t for t, _ in notes)   # 只看的群连草稿都不出
    say("测试群 可发草稿")
    assert a.can_reply(GROUP)


def test_v28_notice_no_longer_sent(make_agent):
    """12-02：v2.8 的「不再自动回复」说明已过期（4.0 可按群开自动回复），从旧版升上来也不再发。"""
    a, notes, _ = make_agent({"groups": {GROUP: "测试群"}, "auto_reply_groups": [GROUP]})
    a.upgrade_ask(); a.upgrade_ask()
    assert not [t for t, _ in notes if "不再自动回复" in t]


def test_confirm_sends_and_audits(make_agent):
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "low", "text": "测试服是 97f79eb", "reason": "发布通知 16:17"}
    a.handle([msg("@本人 测试服哪个版本", mid="mABCDE")])
    assert not sent(calls)
    confirm(a, "#ABCDE")
    assert len(sent(calls)) == 1 and not drafts(a)
    rec = [json.loads(l) for l in open(a.AUDIT, encoding="utf-8")]
    assert rec[-1]["发出内容"] == "测试服是 97f79eb" and rec[-1]["确认人"] == "本人" and rec[-1]["AI 依据"] == "发布通知 16:17"
    a.cleanup_old(); a.purge_now()
    assert os.path.exists(a.AUDIT)                                        # 留痕不随清理删除


def test_ask_ai_then_confirm(make_agent):
    stub = [sys.executable, "-c", "import sys,json; sys.stdin.read(); print(json.dumps({'answer':'依据是 16:17 的发布通知','new_draft':'您好，测试服现在是 97f79eb'}))"]
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}, "ai_cmd": stub, "ai_prompt": "stdin"})
    mixed_run(a, calls)
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "low", "text": "97f79eb"}
    a.handle([msg("@本人 测试服哪个版本", mid="mQWERT")])
    a.relevant(msg("#QWERT 问：依据是什么？顺便改得客气点", sender="本人", cid="cidN", mid="q1"))
    assert "AI 的回答" in notes[-1][0] and "16:17" in notes[-1][1]
    assert not sent(calls)                                                # 问 AI 不会发任何东西
    confirm(a, "#QWERT")
    rec = json.loads(open(a.AUDIT, encoding="utf-8").read().splitlines()[-1])
    assert rec["发出内容"] == "您好，测试服现在是 97f79eb" and rec["确认前问过 AI"][0]["问"].startswith("依据是什么")


def test_ask_ai_on_escalated_item(make_agent):
    stub = [sys.executable, "-c", "import sys,json; sys.stdin.read(); print(json.dumps({'answer':'这是派活，建议你自己回','new_draft':''}))"]
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}, "ai_cmd": stub, "ai_prompt": "stdin"})
    mixed_run(a, calls)
    a.decide = lambda b: {"action": "escalate", "mine": True, "reason": "派活"}
    a.handle([msg("@本人 这个你来负责", mid="mZXCVB")])
    a.relevant(msg("#ZXCVB 问：我该怎么回？", sender="本人", cid="cidN", mid="q2"))
    assert "建议你自己回" in notes[-1][1] and not sent(calls)


# ---------------- 表情（v2.6；v2.8 起只随确认发出）
def test_sticker_only_sent_on_confirm(make_agent):
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}, "emoji": True})
    os.makedirs(a.MEMDIR, exist_ok=True)
    json.dump({"鼓掌": "https://example.invalid/x.gif"}, open(a.STICKERS, "w", encoding="utf-8"), ensure_ascii=False)
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "low", "text": "辛苦啦", "sticker": "鼓掌"}
    a.handle([msg("@本人 今天上线了", mid="mSTICK")])
    assert calls == [] and "配表情包：鼓掌" in [x for t, x in notes if "草稿" in t][-1]
    confirm(a, "#STICK")
    assert len(sent(calls)) == 1 and any("--title" in c and "鼓掌" in c for c in calls)


def test_own_sticker_not_counted_as_my_reply(make_agent):
    a, _, _ = make_agent()
    closed = []; a.close_by_conversation = lambda cid: closed.append(cid)
    a.relevant(msg("[图片消息](mediaId=" + a.BQB_CDN + "x.gif)", sender="本人"))
    assert closed == []


# ---------------- 钉钉发不出去（v2.7）：确认发送时失败，草稿保留、只提醒一次
def test_send_failure_on_confirm_keeps_draft(make_agent):
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "low", "text": "改完了"}
    a.handle([msg("@本人 改完没", mid="mFAIL1")])
    a.run = lambda args, **k: R(1, '{"error": {"message": "请求参数不能为空"}}')
    confirm(a, "#FAIL1"); confirm(a, "#FAIL1", "发送")
    fails = [t for t, _ in notes if "没发出去" in t]
    assert len(fails) == 1 and len(drafts(a)) == 1 and not os.path.exists(a.AUDIT)


# ---------------- 找不到命令 / 卡住都不崩（v2.7）
def test_run_missing_command_and_timeout(make_agent):
    a, _, _ = make_agent(fake_run=False)
    assert a.run(["no-such-command-xyz"]).returncode == 127
    r = a.run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=1)
    assert r.returncode == 124


# ---------------- 判断用的 AI（v2.7）
def test_custom_ai_command(make_agent):
    stub = [sys.executable, "-c", "import sys,json; d=sys.stdin.read(); print(json.dumps({'action':'ignore','reason':'收到 %d 字' % len(d)}))"]
    a, _, _ = make_agent({"ai": "Trae", "ai_cmd": stub, "ai_prompt": "stdin"}, fake_run=False)
    assert a.ai_engine()[0] == "Trae"
    assert a.decide([msg("hi")])["action"] == "ignore"


def test_dsh_preset_reads_task_from_stdin(make_agent):
    a, _, _ = make_agent()
    assert a.AI_PRESETS["dsh"]["args"] == ["--profile", "headless", "-"] and a.AI_PRESETS["dsh"]["prompt"] == "stdin"


@pytest.mark.skipif(os.name == "nt", reason="替身命令用 sh 脚本")
def test_ai_fallback_to_other_installed(make_agent, tmp_path, monkeypatch):
    bin_ = tmp_path / "bin"; bin_.mkdir()
    s = bin_ / "claude"
    s.write_text('#!/bin/sh\ncat >/dev/null\necho \'{"action":"ignore","reason":"备用 AI"}\'\n', encoding="utf-8"); s.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}/usr/bin{os.pathsep}/bin")
    a, notes, _ = make_agent({"ai": "qoder"}, fake_run=False)            # 指定的 qoder 没装
    d = a.decide([msg("hi")])
    assert d["reason"] == "备用 AI" and any("备用" in t for t, _ in notes)


def test_ai_fallback_can_be_disabled(make_agent, monkeypatch):
    monkeypatch.setenv("PATH", "")
    a, _, _ = make_agent({"ai": "qoder", "ai_fallback": False}, fake_run=False)
    assert a.ai_exec("hi") == ""


# ---------------- 版本检查（v2.7）
def test_dws_version_check(make_agent):
    a, notes, _ = make_agent()
    a.run = lambda args, **k: R(0, "  新版本可用:  v1.0.58 → v1.0.68\n")
    a.dws_version_check(); a.dws_version_check()
    assert len([t for t, _ in notes if "钉钉 CLI" in t]) == 1
    a2, notes2, _ = make_agent()
    a2.run = lambda args, **k: R(0, "  ✔ 已是最新版本 v1.0.68")
    a2.dws_version_check()
    assert not notes2


def test_self_update_check(make_agent, monkeypatch):
    a, notes, _ = make_agent()

    class Resp:
        def __init__(self, body): self.body = body.encode()
        def read(self, n=-1): return self.body
        def __enter__(self): return self
        def __exit__(self, *x): return False

    monkeypatch.setattr(a.urllib.request, "urlopen", lambda *x, **k: Resp(json.dumps({'version':'v99.1','windows':'package.zip','macos':'package.zip','linux':'package.zip','sha256':{'package.zip':'a'*64}})))
    a.self_update_check(); a.self_update_check()
    assert len([t for t, _ in notes if "新版本 v99.1" in t]) == 1
    monkeypatch.setattr(a.urllib.request, "urlopen", lambda *x, **k: Resp(json.dumps({'version':a.VERSION.split()[0],'windows':'package.zip','macos':'package.zip','linux':'package.zip','sha256':{'package.zip':'a'*64}})))
    n = len(notes); a.self_update_check()
    assert len(notes) == n
    assert a._ver("v2.10") > a._ver("v2.9") and a._ver("v2.7 2026-11-18") == (2, 7, 20261118)   # 发版候选：日期编成最后一段参与比较


# ---------------- 保留期（v2.7）
def test_cleanup_old_keeps_memory(make_agent):
    a, notes, _ = make_agent({"keep_days": 30})
    inbox = os.path.join(a.HOME, "inbox.jsonl")
    with open(inbox, "w", encoding="utf-8") as f:
        f.write(json.dumps({"content": "旧", "_t": int(time.time()) - 40 * 86400}, ensure_ascii=False) + "\n")
        f.write(json.dumps({"content": "新", "_t": int(time.time())}, ensure_ascii=False) + "\n")
        f.write("坏行\n")
    mem = os.path.join(a.MEMDIR, "负责人.md"); open(mem, "w", encoding="utf-8").write("# 负责人\n")
    os.makedirs(os.path.join(a.HOME, "history"), exist_ok=True)
    old = os.path.join(a.HOME, "history", "群.json"); open(old, "w").write("{}")
    os.utime(old, (time.time() - 40 * 86400,) * 2)
    a.cleanup_old()
    lines = open(inbox, encoding="utf-8").read()
    assert "新" in lines and "旧" not in lines and not os.path.exists(old) and os.path.exists(mem)


def test_purge_command(make_agent):
    a, notes, _ = make_agent()
    open(os.path.join(a.HOME, "inbox.jsonl"), "w", encoding="utf-8").write('{"x":1}\n{"x":2}\n')
    a.relevant(msg("清理记录", sender="本人", cid="cidN", mid="p"))
    assert "已清理" in notes[-1][0] and os.path.getsize(os.path.join(a.HOME, "inbox.jsonl")) == 0


# ---------------- 停掉助手时连同子进程一起结束（v2.7；CI 在 Windows / macOS / Linux 都跑）
def test_stop_children_kills_grandchild(make_agent):
    a, _, _ = make_agent(fake_run=False)
    code = ("import subprocess,sys,time;"
            "g=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
            "print(g.pid,flush=True);time.sleep(60)")
    p = a.popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
    gpid = int(p.stdout.readline())
    a._stop_children()
    time.sleep(2)

    def alive(pid):
        if os.name == "nt":
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True).stdout
            return str(pid) in out
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        try:                                                              # 僵尸进程也算已结束
            return "Z" not in subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
        except Exception:
            return True
    assert not alive(gpid)


# ---------------- 超时再提醒（v2.8）
def test_remind_after_two_hours_and_configurable(make_agent):
    a, notes, _ = make_agent({"groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "escalate", "mine": True, "reason": "派活"}
    a.handle([msg("@本人 这个你来负责", mid="mREMIN")])
    t0 = time.time()
    assert a.remind_due(t0 + 119 * 60) == []
    assert [no for no, _ in a.remind_due(t0 + 121 * 60)] == ["#REMIN"] and "超过 2 小时" in notes[-1][0]
    assert a.remind_due(t0 + 150 * 60) == []                             # 刚提醒过，不连着刷
    a.relevant(msg("提醒间隔 30分钟", sender="本人", cid="cidN", mid="i1"))
    assert json.load(open(a.CFG_PATH, encoding="utf-8"))["remind_after_minutes"] == 30
    assert a.remind_due(t0 + 152 * 60)                                    # 距上次提醒超过 30 分钟
    a.relevant(msg("提醒间隔 关", sender="本人", cid="cidN", mid="i2"))
    assert a.remind_due(t0 + 999 * 60) == []


def test_backfill_catches_filtered_and_missed(make_agent, monkeypatch):
    """11-19：实时监听漏掉的消息（续期间隙 / 过滤器没留 @所有人）由兜底补读捡回；见过的、和我无关的不重复交给 AI。"""
    import json as _j
    from conftest import R
    a, _, _ = make_agent({"groups": {"cidG": "测试群"}, "backfill_minutes": 5})
    msgs = [{"sender": "同事甲", "content": "@所有人 安卓 1.1.1 已提审", "openConversationId": "cidG", "openMessageId": "m1"},
            {"sender": "同事乙", "content": "@本人 帮看下合同", "openConversationId": "cidG", "openMessageId": "m2"},
            {"sender": "同事丙", "content": "@同事丁 午饭吃啥", "openConversationId": "cidG", "openMessageId": "m3"}]
    a.SEEN.add("m2")                                     # 实时监听已经收过
    a.run = lambda args, **k: R(0, _j.dumps({"messages": msgs}))
    rounds = iter([True, False])
    a.in_window = lambda: next(rounds)
    monkeypatch.setattr(a.time, "sleep", lambda s: None)
    a.backfill_loop()
    got = []
    while not a.Q.empty():
        got.append(a.Q.get()["message_id"])
    assert got == ["m1"]


def test_mention_metadata_and_unresolved_raw_mention_enter_judgment(make_agent):
    a, _, _ = make_agent({"user_id": "user-me"})
    assert a.relevant(msg("请复核", mid="meta") | {"atUserIds": ["user-me"]})
    assert a.relevant(msg("<@unknown-app-id> 请复核", mid="raw"))
    assert not a.event_mentions_me(msg("<@unknown-app-id> 请复核"))
    assert not a.event_mentions_me(msg("@另一人 查一下") | {"sender_open_dingtalk_id": "user-me"})


def test_robot_new_item_is_not_suppressed_and_actually_mentions_owner(make_agent, monkeypatch):
    import urllib.request
    a, _, _ = make_agent({"quiet_new_items": True, "webhook": "https://example.invalid/robot?x=1", "secret": "fixture-signing-key", "my_user_id": "owner-user-id"})
    captured = []
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return b'{"errcode":0}'
    def opening(req, **kwargs):
        captured.append(json.loads(req.data)); return Response()
    monkeypatch.setattr(urllib.request, "urlopen", opening)
    # Restore real function; fixture normally replaces notify to avoid network.
    import types
    real = next(n for n in __import__('ast').parse(open(a.__file__, encoding="utf-8").read()).body if isinstance(n, __import__('ast').FunctionDef) and n.name == "notify")
    namespace = dict(a.__dict__)
    exec(compile(__import__('ast').Module(body=[real], type_ignores=[]), a.__file__, "exec"), namespace)
    assert namespace["notify"]("📝 #TASK 草稿待确认", "群：测试群\n任务：845\n时间：14:54")
    assert captured[0]["at"]["atUserIds"] == ["owner-user-id"]
    assert "@owner-user-id" in captured[0]["markdown"]["text"]


def test_ai_parse_failure_notifies_with_context_and_keeps_manual_decision(make_agent):
    a, notes, _ = make_agent({"groups": {GROUP: "测试群"}})
    a.ai_exec = lambda *args, **kwargs: "invalid output"
    result = a.decide([msg("@本人 核合同", mid="mPARSE") | {"create_time": "2026-11-20 15:00:00"}])
    assert result["action"] == "escalate"
    assert "无法解析" in notes[-1][0] and "群：测试群" in notes[-1][1] and "15:00:00" in notes[-1][1]


@pytest.mark.parametrize("line", ['[event] ready event_key=x', '[event] bus state=connected', '[event] transport {"state":"connected"}'])
def test_normal_dws_connection_diagnostics_are_not_parse_failures(make_agent, line):
    a, _, _ = make_agent()
    assert not a.looks_like_json_event(line)


def test_malformed_json_event_is_still_alertable(make_agent):
    a, _, _ = make_agent()
    assert a.looks_like_json_event('{"message_id": invalid')


def test_runtime_alert_retries_failed_delivery_and_does_not_hide_other_tasks(make_agent):
    a, _, _ = make_agent()
    results = iter([False, True, True])
    calls = []
    a.notify = lambda title, body: calls.append((title, body)) or next(results)
    a.JOB_CONTEXT.event = msg("核验", mid="first")
    assert not a.runtime_alert("timeout", "超时", "背景")
    assert a.runtime_alert("timeout", "超时", "背景")
    assert not a.runtime_alert("timeout", "超时", "背景")
    a.JOB_CONTEXT.event = msg("另一任务", mid="second")
    assert a.runtime_alert("timeout", "超时", "另一任务背景")
    assert len(calls) == 3


def test_worker_exception_preserves_task_and_notifies_owner(make_agent):
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}})
    a.READY.put([msg("@本人 核验 TICKET-845", mid="mERROR")])
    def fail(_):
        raise TypeError("decision parser failed")
    a.handle = fail
    window = iter([True, False]); a.in_window = lambda: next(window)
    a.worker()
    pending = a._open_load()
    assert pending["#ERROR"]["kind"] == "error"
    assert "需要你指导" in notes[-1][0]
    assert "群：测试群" in notes[-1][1] and "TICKET-845" in notes[-1][1]
    assert "没有标成完成" in notes[-1][1]
    rows = [json.loads(x) for x in open(a.STATUS_LOG, encoding="utf-8")]
    assert rows[-1]["stage"] == "处理失败"
    assert not sent(calls)


def test_quoted_confirmation_without_number_sends_the_quoted_draft(make_agent):
    a, _, calls = make_agent({"groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "text": "核对后的结果"}
    a.handle([msg("@本人 核验", mid="mQUOTE")])
    e = msg("@通知助手 可以发送", sender="本人", cid="cidN", mid="confirm-quoted")
    e["quoted_message"] = {"content": "### 📝 #QUOTE 草稿待你确认。回 #QUOTE 可以发送。"}
    a.relevant(e)
    assert len(sent(calls)) == 1
    assert "--content" in sent(calls)[0] and "--wait-delivery" in sent(calls)[0]
    assert not a._open_load()


def test_ambiguous_quoted_confirmation_does_not_guess_and_notifies(make_agent):
    a, notes, calls = make_agent()
    a.command(msg("可以发送") | {"quoted_message": {"text": "#FIRST / #OTHER"}})
    assert not sent(calls)
    assert "没能确定" in notes[-1][0]


def test_extra_send_instructions_rewrite_for_review_not_send(make_agent):
    """12-02 终审：「可以发送 + 附加要求」不再改写后直接发，按「问：」让 AI 改草稿，新草稿发回提醒群等本人确认。"""
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "text": "保留验证待办"}
    a.handle([msg("@本人 验证", mid="mEXTRA")])
    a.ai_exec = lambda *args, **kwargs: json.dumps({"answer": "按要求改好了", "new_draft": "请 项目助手 确定返修范围，保留验证待办。"})
    e = msg("@通知助手 可以发送，并且艾特项目助手，让它定", sender="本人", cid="cidN", mid="confirm-extra")
    e["quoted_message"] = {"content": "### #EXTRA 草稿待你确认"}
    a.relevant(e)
    assert not sent(calls) and "#EXTRA" in a._open_load()
    assert a.draft_by_no("#EXTRA")[1]["draft"] == "请 项目助手 确定返修范围，保留验证待办。"
    title, body = notes[-1]
    assert "AI 的回答" in title and "没有发出" in body and "回「#EXTRA 可以发送」" in body
    a.command(msg("#EXTRA 可以发送", sender="本人", cid="cidN", mid="confirm-2"))
    assert len(sent(calls)) == 1 and not a._open_load()


def test_extra_send_requirements_failure_keeps_draft_and_notifies(make_agent):
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "text": "保留验证待办"}
    a.handle([msg("@本人 验证", mid="mEXTRA")])
    a.ai_exec = lambda *args, **kwargs: "bad JSON"
    a.command(msg("#EXTRA 可以发送，并且艾特项目助手，让它定"))
    assert drafts(a) and a._open_load() and not sent(calls)
    assert "尚未回答" in notes[-1][0]


def test_jira_issue_number_creates_a_durable_task_key(make_agent):
    a, _, _ = make_agent()
    assert a.task_key(msg("TICKET-845 交易历史验证")) == "jira:TICKET-845"


def test_no_for_date_sequence(make_agent):
    a, _, _ = make_agent({})
    real = importlib.util.spec_from_file_location("agent_real_no", a.__file__)
    m = importlib.util.module_from_spec(real); real.loader.exec_module(m)
    day = m.time.strftime("%m%d")
    assert m.no_for("msgA") == f"#{day}-1" and m.no_for("msgB") == f"#{day}-2"
    assert m.no_for("msgA") == f"#{day}-1"                       # 同一条消息永远同一个号
    assert re.findall(r"#(?:\d{4}-\d{1,3}|[A-Za-z0-9]{3,8})", f"#{day}-12 已处理 #ABCDE") == [f"#{day}-12", "#ABCDE"]


def test_cleanup_old_keeps_state_files(make_agent):
    a, notes, _ = make_agent({"keep_days": 30})
    logs = os.path.join(a.HOME, "logs"); os.makedirs(logs, exist_ok=True)
    old = time.time() - 40 * 86400
    names = ["open.json", "commitments.json", "no_map.json", "replied.json", "2026-01-01.log", "morning-2026-01-01.sent", "ai-1-2.txt"]
    for name in names:
        p = os.path.join(logs, name); open(p, "w").write("{}"); os.utime(p, (old, old))
    big = os.path.join(logs, "status.jsonl")
    open(big, "w", encoding="utf-8").write("".join('{"i": %d}\n' % i for i in range(45000)))
    a.cleanup_old()
    left = set(os.listdir(logs))
    assert {"open.json", "commitments.json", "no_map.json", "replied.json"} <= left
    assert not {"2026-01-01.log", "morning-2026-01-01.sent", "ai-1-2.txt"} & left
    rows = open(big, encoding="utf-8").read().splitlines()
    assert len(rows) == 20000 and rows[-1] == '{"i": 44999}'


def test_edit_with_delete_word_still_sends(make_agent):
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "low", "text": "旧草稿", "reason": "r"}
    a.handle([msg("@本人 测试数据清了吗", mid="mDELW1")])
    no = next(iter(a._open_load()))
    a.command({"content": f"{no} 改成：已删除测试数据，请复测", "sender": "本人", "conversation_id": "cidN", "message_id": "c1"})
    assert any("已删除测试数据" in str(c) for c in sent(calls)) and not drafts(a)


def test_drop_still_works(make_agent):
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "low", "text": "草稿", "reason": "r"}
    a.handle([msg("@本人 在吗", mid="mDROP1")])
    no = next(iter(a._open_load()))
    a.command({"content": f"{no} 不发", "sender": "本人", "conversation_id": "cidN", "message_id": "c2"})
    assert not sent(calls) and not drafts(a)


def test_backfill_includes_owner_group_and_keeps_cursor_on_failure(make_agent, monkeypatch):
    import json as _j
    from conftest import R
    a, _, _ = make_agent({"groups": {"cidG": "测试群"}, "notify_group": "cidN", "backfill_minutes": 5})
    asked, owner = [], []
    def fake_run(args, **k):
        cid = args[args.index("--group") + 1]
        asked.append(cid)
        if cid == "cidG":
            return R(1, '{"error": "boom"}')
        return R(0, _j.dumps({"messages": [{"sender": a.CFG["my_name"], "content": "草稿", "openConversationId": "cidN", "openMessageId": "own1"}]}))
    a.run = fake_run
    monkeypatch.setattr(a, "enqueue_owner_command", lambda e: owner.append(e["message_id"]))
    monkeypatch.setattr(a, "process_owner_command", lambda e: owner.append(e["message_id"]))
    rounds = iter([True, False])
    a.in_window = lambda: next(rounds)
    monkeypatch.setattr(a.time, "sleep", lambda s: None)
    a.backfill_loop()
    assert "cidN" in asked and owner == ["own1"]


def test_task_key_ignores_non_ticket_words(make_agent):
    a, _, _ = make_agent()
    assert a.task_key(msg("编码用 UTF-8，Android-14 上复现")) == ""
    assert a.task_key(msg("utf-8 乱码")) == ""
    assert a.task_key(msg("TICKET-845 复测")) == "jira:TICKET-845"


def _outbox(a, rows):
    p = os.path.join(a.HOME, "logs", "duty_outbox.jsonl"); os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, "w", encoding="utf-8").write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def test_no_draft_when_duty_already_replied(make_agent):
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "low", "text": "另一种说法", "reason": "r"}
    now = time.time()
    _outbox(a, [{"ts": now + 1, "cid": GROUP, "text": "<@DIDX>\n\n已经回过了"}])
    e = msg("@本人 合同按哪份核", mid="mDUTY1") | {"sender_open_dingtalk_id": "DIDX", "_t": now}
    a.handle([e])
    assert not drafts(a) and not sent(calls)


def test_unrelated_duty_message_does_not_block_draft(make_agent):
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "low", "text": "草稿", "reason": "r"}
    now = time.time()
    _outbox(a, [{"ts": now + 1, "cid": GROUP, "text": "<@OTHER>\n\n说别的事"}])
    a.handle([msg("@本人 在吗", mid="mDUTY2") | {"sender_open_dingtalk_id": "DIDX", "_t": now}])
    assert drafts(a)


def test_confirm_skips_when_duty_replied_after_draft(make_agent):
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "low", "text": "草稿", "reason": "r"}
    a.handle([msg("@本人 在吗", mid="mDUTY3") | {"sender_open_dingtalk_id": "DIDX", "_t": time.time() - 60}])
    no = next(iter(a._open_load()))
    _outbox(a, [{"ts": time.time() + 1, "cid": GROUP, "text": "x", "reply_to": "mDUTY3"}])
    a.command({"content": f"{no} 可以发送", "sender": "本人", "conversation_id": "cidN", "message_id": "c9"})
    assert not sent(calls) and drafts(a) and any("值守已回复" in t for t, _ in notes)


def test_group_to_duty_skips_ai_when_on_duty(make_agent):
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}, "group_to_duty": True})
    asked = []
    a.decide = lambda b: asked.append(1) or {"action": "reply", "mine": True, "risk": "low", "text": "x", "reason": "r"}
    flag = os.path.join(a.HOME, "logs", "duty_on"); os.makedirs(os.path.dirname(flag), exist_ok=True); open(flag, "w").close()
    a.handle([msg("@本人 在吗", mid="mG2D1")])
    assert not asked and not drafts(a)
    os.remove(flag)
    a.handle([msg("@本人 在吗", mid="mG2D2")])
    assert asked and drafts(a)


def test_quiet_close_skips_card(make_agent):
    a, notes, calls = make_agent({"groups": {GROUP: "测试群"}})
    a.decide = lambda b: {"action": "reply", "mine": True, "risk": "low", "text": "草稿", "reason": "r"}
    a.handle([msg("@本人 在吗", mid="mQUIET1")])
    no = next(iter(a._open_load()))
    n = len(notes)
    a.command({"content": f"{no} 不发", "sender": "本人", "conversation_id": "cidN", "message_id": "cq"})
    assert not any("已处理" in t for t, _ in notes[n:])
