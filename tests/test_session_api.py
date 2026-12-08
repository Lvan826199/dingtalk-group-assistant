"""会话接入的后台接口：/api/session/resolve、/api/session/bind、/api/session/items，以及会话发来的 /api/act（防重复、草稿版本、绑定建议）。"""
import importlib, json, os, socket, sys, threading, time, urllib.error, urllib.request
from conftest import R


def _port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def boot(make_agent, tmp_path):
    root = tmp_path / "ws"
    cfg = {"groups": {"cidA": "A群", "cidB": "B群"}, "console_port": _port(),
           "projects": {pid: {"name": name, "groups": [cid], "dir": str(root / pid), "handbook": str(root / pid / "h.md"), "memory": str(root / pid / "m")}
                        for pid, name, cid in (("pa", "项目A", "cidA"), ("pb", "项目B", "cidB"))}}
    a, notes, calls = make_agent(cfg)
    sys.path.insert(0, a.HOME)
    console = importlib.import_module("console"); importlib.reload(console)
    assert console.start(vars(a))
    nos = {}
    for key, cid, mid, draft in (("a1", "cidA", "msgAAAAA11111", "A 的草稿"), ("a2", "cidA", "msgAAAAA22222", ""),
                                 ("b1", "cidB", "msgBBBBB33333", "B 的草稿"), ("b2", "cidB", "msgBBBBB44444", "")):
        e = {"sender": "同事" + key, "content": f"@本人 {key} " + "很长的原话" * 40, "conversation_id": cid, "message_id": mid}
        no = a.open_add(e, "draft" if draft else "escalate", "原因")
        if draft:
            f = a.save_draft(e, draft); p = os.path.join(a.HOME, "drafts", f)
            d = json.load(open(p, encoding="utf-8")); d["todo"] = no; json.dump(d, open(p, "w", encoding="utf-8"))
        nos[key] = no
    return a, console, notes, calls, nos


def call(console, method, path, body=None, key=True):
    u = console.url().split("?")[0].rstrip("/") + path
    headers = {"Content-Type": "application/json"}
    if key:
        headers["X-Key"] = console.TOKEN
    r = urllib.request.Request(u, data=json.dumps(body).encode() if body is not None else None, headers=headers, method=method)
    try:
        resp = urllib.request.urlopen(r, timeout=10)
        return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as ex:
        raw = ex.read()
        try:
            return ex.code, json.loads(raw)
        except ValueError:
            return ex.code, {"raw": raw.decode("utf-8", "replace")}


def q(s):
    return urllib.request.quote(s, safe="")


def test_requires_key(make_agent, tmp_path):
    a, console, *_ = boot(make_agent, tmp_path)
    assert call(console, "GET", "/api/session/items", key=False)[0] == 403
    assert call(console, "POST", "/api/session/bind", {"project": "pa", "path": str(tmp_path)}, key=False)[0] == 403


def test_bind_and_resolve(make_agent, tmp_path):
    a, console, *_ = boot(make_agent, tmp_path)
    x = tmp_path / "code" / "x"; (x / "sub").mkdir(parents=True)
    code, r = call(console, "GET", "/api/session/resolve?cwd=" + q(str(x / "sub")))
    assert code == 200 and r["match"] == "none" and r["project_id"] == ""
    code, r = call(console, "POST", "/api/session/bind", {"project": "项目A", "path": str(x)})   # 名字或 id 都认
    assert code == 200 and r["ok"] and "项目A" in r["msg"]
    assert a.CFG["projects"]["pa"]["code_dirs"] == [os.path.realpath(str(x))]
    assert json.load(open(a.CFG_PATH, encoding="utf-8"))["projects"]["pa"]["code_dirs"] == [os.path.realpath(str(x))]   # 落盘
    code, r = call(console, "GET", "/api/session/resolve?cwd=" + q(str(x / "sub")))
    assert r == {"project_id": "pa", "project_name": "项目A", "match": "exact", "candidates": []}
    code, r = call(console, "GET", "/api/session/resolve?cwd=" + q(str(tmp_path / "code")))
    assert r["match"] == "ambiguous" and r["candidates"] == [{"id": "pa", "name": "项目A"}]
    code, r = call(console, "POST", "/api/session/bind", {"project": "pb", "path": str(x)})
    assert code == 400 and "项目A" in r["msg"]                                            # 重复绑定到别的项目：报错
    code, r = call(console, "POST", "/api/session/bind", {"project": "pb", "path": str(x), "replace": True})
    assert code == 200 and call(console, "GET", "/api/session/resolve?cwd=" + q(str(x)))[1]["project_id"] == "pb"
    assert call(console, "POST", "/api/session/bind", {"project": "pa", "path": str(tmp_path / "nope")})[0] == 400   # 不存在
    f = tmp_path / "file.txt"; f.write_text("x")
    assert call(console, "POST", "/api/session/bind", {"project": "pa", "path": str(f)})[0] == 400                   # 不是目录
    assert call(console, "POST", "/api/session/bind", {"project": "没有的项目", "path": str(x)})[0] == 400
    code, r = call(console, "POST", "/api/session/bind", {"project": "个人", "path": str(tmp_path / "code")})
    assert code == 200 and a.CFG["code_dirs"] == [os.path.realpath(str(tmp_path / "code"))]


def test_items_filter_and_fields(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    code, r = call(console, "GET", "/api/session/items?project=pa")
    assert code == 200 and sorted(i["no"] for i in r["items"]) == sorted([nos["a1"], nos["a2"]])
    it = next(i for i in r["items"] if i["no"] == nos["a1"])
    assert it["project"] == "pa" and it["project_name"] == "项目A" and it["group"] == "A群" and it["who"] == "同事a1"
    assert it["draft"] == "A 的草稿" and it["status"] == "草稿待发" and len(it["draft_hash"]) == 12
    assert len(it["text"]) <= 120
    assert next(i for i in r["items"] if i["no"] == nos["a2"])["status"] == "要你判断"
    assert set(it) == {"no", "project", "project_name", "group", "who", "text", "draft", "draft_hash", "status", "at", "can_send"}
    assert it["can_send"] is True
    code, r = call(console, "GET", "/api/session/items?project=" + q("项目B"))
    assert sorted(i["no"] for i in r["items"]) == sorted([nos["b1"], nos["b2"]])
    code, r = call(console, "GET", "/api/session/items?project=all")
    assert len(r["items"]) == 4 and [p["id"] for p in r["projects"]] == ["pa", "pb", "personal"]
    assert len(call(console, "GET", "/api/session/items")[1]["items"]) == 4
    assert call(console, "GET", "/api/session/items?project=nope")[0] == 400
    assert console.TOKEN not in json.dumps(r, ensure_ascii=False)


def test_stale_draft_hash_refused(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    no = nos["a1"]
    old = next(i for i in call(console, "GET", "/api/session/items?project=pa")[1]["items"] if i["no"] == no)["draft_hash"]
    f, d = a.draft_by_no(no); d["draft"] = "AI 重写后的草稿"; json.dump(d, open(f, "w", encoding="utf-8"))   # 看过之后被改了
    code, r = call(console, "POST", "/api/act", {"no": no, "action": "send", "source": "session", "draft_hash": old})
    assert code == 200 and "没有发送" in r["msg"] and r["draft"] == "AI 重写后的草稿" and r["draft_hash"] != old
    assert not [c for c in calls if "+messages-reply" in c]
    code, r = call(console, "POST", "/api/act", {"no": no, "action": "send", "source": "session", "draft_hash": r["draft_hash"]})
    assert r["msg"] == "已处理"
    sent = [c for c in calls if "+messages-reply" in c]
    assert len(sent) == 1 and "AI 重写后的草稿" in " ".join(sent[0])


def test_concurrent_send_only_once(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    a.run = lambda args, **k: (time.sleep(0.4), calls.append(args), R(0, '{"success": true}'))[-1]
    no, out = nos["a1"].lstrip("#"), []                                                 # 会话里写 1130-5 这种不带 # 的也认
    h = console._draft_hash("A 的草稿")
    ts = [threading.Thread(target=lambda: out.append(call(console, "POST", "/api/act", {"no": no, "action": "send", "source": "session", "draft_hash": h})[1]["msg"])) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len([c for c in calls if "+messages-reply" in c]) == 1
    assert out.count("已处理") == 1
    again = call(console, "POST", "/api/act", {"no": no, "action": "send", "source": "session", "draft_hash": h})[1]["msg"]
    assert "已经在" in again and "会话" in again and "处理过了" in again
    assert len([c for c in calls if "+messages-reply" in c]) == 1


def test_handled_elsewhere_says_where(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    assert call(console, "POST", "/api/act", {"no": nos["a1"], "action": "send"})[1]["msg"] == "已处理"     # 操作台按钮（原接口不变）
    r = call(console, "POST", "/api/act", {"no": nos["a1"], "action": "send", "source": "session"})[1]["msg"]
    assert "已经在操作台处理过了" in r
    assert call(console, "POST", "/api/act", {"no": nos["a1"], "action": "send"})[1]["msg"] == "这条消息已处理，请查看已处理记录"   # 操作台原话不变


def test_session_actions_map_to_console(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    r = call(console, "POST", "/api/act", {"no": nos["b2"], "action": "manual_done", "text": "已在会话里处理", "source": "session"})[1]
    assert r["msg"] == "已处理" and nos["b2"] not in a._open_load()
    r = call(console, "POST", "/api/act", {"no": nos["b1"], "action": "drop", "source": "session"})[1]
    assert r["msg"] == "已处理" and not [c for c in calls if "+messages-reply" in c]
    r = call(console, "POST", "/api/act", {"no": nos["a2"], "action": "send", "source": "session"})[1]
    assert "没有草稿" in r["msg"]
    r = call(console, "POST", "/api/act", {"no": nos["a2"], "action": "edit_send", "text": "我来看", "source": "session"})[1]
    assert r["msg"] == "已处理" and any("我来看" in " ".join(c) for c in calls if "+messages-reply" in c)
    assert "操作不对" in call(console, "POST", "/api/act", {"no": nos["a1"], "action": "reply_new", "text": "x", "source": "session"})[1]["msg"]


def test_suggest_binding_after_two_uses(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    folder = tmp_path / "unbound"; folder.mkdir()
    for key in ("a1", "a2"):
        body = {"no": nos[key], "action": "manual_done", "text": "处理了", "source": "session", "cwd": str(folder)}
        assert call(console, "POST", "/api/act", body)[1]["msg"] == "已处理"
        if key == "a1":
            assert console.projects_view()["dir_suggestions"] == []                     # 一次还不建议
    sug = console.projects_view()["dir_suggestions"]
    assert sug == [{"path": os.path.realpath(str(folder)), "project": "pa", "project_name": "项目A", "count": 2}]
    assert "code_dirs" not in a.CFG["projects"]["pa"]                                    # 只建议，不自动绑定
    code, r = call(console, "POST", "/api/projects", {"action": "accept_dir", "id": "pa", "path": sug[0]["path"]})
    assert code == 200 and r["view"]["dir_suggestions"] == []
    assert r["view"]["projects"][0]["code_dirs"] == [os.path.realpath(str(folder))]


def test_dismiss_suggestion_and_project_dir_actions(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    folder = tmp_path / "unbound"; folder.mkdir()
    for key in ("b1", "b2"):
        call(console, "POST", "/api/act", {"no": nos[key], "action": "drop", "source": "session", "cwd": str(folder)})
    assert console.projects_view()["dir_suggestions"][0]["project"] == "pb"
    code, r = call(console, "POST", "/api/projects", {"action": "dismiss_dir", "id": "pb", "path": str(folder)})
    assert code == 200 and r["view"]["dir_suggestions"] == []
    d2 = tmp_path / "d2"; d2.mkdir()
    code, r = call(console, "POST", "/api/projects", {"action": "add_dir", "id": "personal", "path": str(d2)})
    assert code == 200 and r["view"]["personal_code_dirs"] == [os.path.realpath(str(d2))]
    code, r = call(console, "POST", "/api/projects", {"action": "add_dir", "id": "pa", "path": str(d2)})
    assert code == 400 and r.get("conflict") is True and "个人" in r["msg"]
    code, r = call(console, "POST", "/api/projects", {"action": "remove_dir", "id": "personal", "path": str(d2)})
    assert code == 200 and r["view"]["personal_code_dirs"] == []


def test_wizard_adds_code_dirs(make_agent, tmp_path):
    a, console, *_ = boot(make_agent, tmp_path)
    d1, d2 = tmp_path / "w1", tmp_path / "w2"; d1.mkdir(); d2.mkdir()
    code, r = call(console, "POST", "/api/wizard", {"action": "code_dirs", "project": "pa", "dirs": [str(d1), " ", str(d2)]})
    assert code == 200 and r["added"] == [os.path.realpath(str(d1)), os.path.realpath(str(d2))]
    assert console.PROJ.code_dirs(a.CFG, "pa") == r["added"]
    code, r = call(console, "POST", "/api/wizard", {"action": "code_dirs", "project": "pb", "dirs": [str(d1)]})
    assert code == 400                                                                   # 只增不改：不会把别的项目的文件夹抢过来
    assert call(console, "POST", "/api/wizard", {"action": "code_dirs", "project": "pb", "dirs": []})[0] == 200   # 不填不影响


def test_console_port_file_for_session_tool(make_agent, tmp_path):
    a, console, *_ = boot(make_agent, tmp_path)
    cfg_dir = os.path.dirname(a.CFG_PATH)
    assert open(os.path.join(cfg_dir, "console_port"), encoding="utf-8").read().strip() == str(a.CFG["console_port"])


def test_page_has_folder_settings(make_agent, tmp_path):
    a, console, *_ = boot(make_agent, tmp_path)
    page = console.PAGE
    assert "电脑上的文件夹" in page and "手动添加文件夹" in page                   # 12-08：向导里不再填文件夹；项目设置里一键绑定，手动填在「高级」
    for s in ("action:'add_dir'", "action:'remove_dir'", "action:'accept_dir'", "action:'dismiss_dir'", "${dirsH('personal')}", "${dirAddH('personal')}"):
        assert s in page, s
    assert "await wzSaveDirs()" not in page and "action:'code_dirs'" not in page
    v = console.projects_view()
    assert v["projects"][0]["code_dirs"] == [] and v["personal_code_dirs"] == [] and v["dir_suggestions"] == []


def _boot_readonly(make_agent, tmp_path):
    cfg = {"groups": {"cidA": "A群"}, "readonly_groups": {"cidRO": "只看群"}, "console_port": _port(),
           "projects": {"pa": {"name": "项目A", "groups": ["cidA", "cidRO"], "dir": str(tmp_path / "pa"), "handbook": str(tmp_path / "pa/h.md"), "memory": str(tmp_path / "pa/m")}}}
    a, notes, calls = make_agent(cfg)
    sys.path.insert(0, a.HOME)
    console = importlib.import_module("console"); importlib.reload(console)
    assert console.start(vars(a))
    e = {"sender": "同事", "content": "@本人 看一下", "conversation_id": "cidRO", "message_id": "msgRORORO99999"}
    no = a.open_add(e, "escalate", "原因")
    f = a.save_draft(e, "只看群的草稿"); p = os.path.join(a.HOME, "drafts", f)
    d = json.load(open(p, encoding="utf-8")); d["todo"] = no; json.dump(d, open(p, "w", encoding="utf-8"))
    return a, console, calls, no


def test_readonly_group_cannot_send_from_session(make_agent, tmp_path):
    """「只看」群（readonly_groups）：操作台不给发送按钮，会话里也不能发；list_items 标出来。"""
    a, console, calls, no = _boot_readonly(make_agent, tmp_path)
    it = call(console, "GET", "/api/session/items?project=all")[1]["items"][0]
    assert it["no"] == no and it["can_send"] is False and "只看" in it["status"]
    for body in ({"action": "edit_send", "text": "我来处理"}, {"action": "send", "draft_hash": it["draft_hash"]}):
        r = call(console, "POST", "/api/act", {"no": no, "source": "session", **body})[1]
        assert "只看" in r["msg"] and "钉钉" in r["msg"]
    assert not [c for c in calls if "+messages-reply" in c or "+messages-send" in c]
    assert no in a._open_load() and a.draft_by_no(no)[0]                                # 原样留着
    r = call(console, "POST", "/api/act", {"no": no, "action": "manual_done", "text": "钉钉里回过了", "source": "session"})[1]
    assert r["msg"] == "已处理"                                                         # 标记已处理不受影响


def test_readonly_group_without_draft_cannot_reply_from_session(make_agent, tmp_path):
    a, console, calls, no = _boot_readonly(make_agent, tmp_path)
    os.remove(a.draft_by_no(no)[0])
    r = call(console, "POST", "/api/act", {"no": no, "action": "edit_send", "text": "我来处理", "source": "session"})[1]
    assert "只看" in r["msg"] and not [c for c in calls if "+messages-reply" in c or "+messages-send" in c]
    assert not a.draft_by_no(no)[0]                                                    # 也没偷偷挂成草稿


def test_bind_and_suggest_refuse_too_broad(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    home = os.path.expanduser("~")
    for bad in ("/", home, os.path.dirname(home)):
        code, r = call(console, "POST", "/api/session/bind", {"project": "pa", "path": bad})
        assert code == 400 and "范围太大" in r["msg"], bad
    assert call(console, "POST", "/api/projects", {"action": "add_dir", "id": "pa", "path": "/"})[0] == 400
    for key in ("a1", "a2"):
        call(console, "POST", "/api/act", {"no": nos[key], "action": "manual_done", "text": "x", "source": "session", "cwd": "/"})
    for key in ("b1", "b2"):
        call(console, "POST", "/api/act", {"no": nos[key], "action": "drop", "source": "session", "cwd": home})
    assert console.projects_view()["dir_suggestions"] == [] and console._suggest_load() == {}   # 不计数、不建议


def test_bind_case_mismatch_via_api(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    d = tmp_path / "Code" / "Proj"; d.mkdir(parents=True)
    typed = str(tmp_path / "code" / "proj")
    if not os.path.isdir(typed):
        import pytest
        pytest.skip("文件系统区分大小写")
    code, r = call(console, "POST", "/api/session/bind", {"project": "pa", "path": typed})
    assert code == 200 and r["path"].endswith(os.path.join("Code", "Proj"))
    assert call(console, "GET", "/api/session/resolve?cwd=" + q(str(d)))[1]["project_id"] == "pa"


def test_session_send_requires_draft_hash(make_agent, tmp_path):
    """会话里 send 必须带 list_items 给的 draft_hash：不带就不发，返回当前草稿和 hash。"""
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    r = call(console, "POST", "/api/act", {"no": nos["a1"], "action": "send", "source": "session"})[1]
    assert "draft_hash" in r["msg"] and r["draft"] == "A 的草稿" and r["draft_hash"] == console._draft_hash("A 的草稿")
    assert not [c for c in calls if "+messages-reply" in c]
    assert call(console, "POST", "/api/act", {"no": nos["a1"], "action": "send", "source": "session", "draft_hash": r["draft_hash"]})[1]["msg"] == "已处理"
    assert call(console, "POST", "/api/act", {"no": nos["b1"], "action": "send"})[1]["msg"] == "已处理"   # 操作台按钮不受影响


def test_draft_hash_checked_inside_send_lock(make_agent, tmp_path):
    """期望的 hash 一直传到真正发送处，在 EXECUTION_LOCK 里核对：核对之后、发送之前草稿被改，也不会发出旧版本以外的内容。"""
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    no = nos["a1"]
    old = a.draft_hash("A 的草稿")
    assert old == console._draft_hash("A 的草稿")
    seen = []
    real = a.confirm_draft
    def spy(n, new_text=None, expect_hash=None):
        seen.append((n, new_text, expect_hash))
        f, d = a.draft_by_no(n); d["draft"] = "刚被 AI 改写"; json.dump(d, open(f, "w", encoding="utf-8"))   # 模拟在前面的检查之后被改
        return real(n, new_text, expect_hash)
    a.confirm_draft = spy
    r = call(console, "POST", "/api/act", {"no": no, "action": "send", "source": "session", "draft_hash": old})[1]
    assert seen == [(no, None, old)]
    assert "没有发送" in r["msg"] and r["draft"] == "刚被 AI 改写" and r["draft_hash"] == a.draft_hash("刚被 AI 改写")
    assert not [c for c in calls if "+messages-reply" in c] and a.draft_by_no(no)[0]
    assert a.confirm_draft(no, None, "000000000000") == "changed"


def test_console_edit_send_does_not_go_through_command_parsing(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    cmds = []
    real = a.command
    a.command = lambda e: cmds.append(e["content"]) or real(e)
    assert call(console, "POST", "/api/act", {"no": nos["a1"], "action": "edit_send", "text": "全部发 " + nos["b1"]})[1]["msg"] == "已处理"
    assert call(console, "POST", "/api/act", {"no": nos["b1"], "action": "send"})[1]["msg"] == "已处理"
    assert cmds == []                                                                    # 发送类直接按编号发，不拼成提醒群口令
    sent = [" ".join(c) for c in calls if "+messages-reply" in c]
    assert len(sent) == 2 and ("全部发 " + nos["b1"]) in sent[0] and "cidA" in sent[0] and "B 的草稿" in sent[1]


def test_all_listing_hides_personal_text(make_agent, tmp_path):
    """列全部（没绑定的文件夹 / project=all）时，个人和私聊只给编号；明确 project=personal 才给原文和草稿。"""
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    e = {"sender": "老同学", "content": "私事：周末一起吃饭", "conversation_id": "cidDM", "message_id": "msgDMDMDM55555"}
    no = a.open_add(e, "escalate", "私聊")
    f = a.save_draft(e, "好呀周六见"); p = os.path.join(a.HOME, "drafts", f)
    d = json.load(open(p, encoding="utf-8")); d["todo"] = no; json.dump(d, open(p, "w", encoding="utf-8"))
    for proj in ("all", "ALL", ""):
        r = call(console, "GET", "/api/session/items?project=" + proj)[1]
        it = next(i for i in r["items"] if i["no"] == no)
        assert it["hidden"] is True and it["project"] == "personal"
        raw = json.dumps(r, ensure_ascii=False)
        assert "周末一起吃饭" not in raw and "好呀周六见" not in raw and "老同学" not in raw
        assert "很长的原话" in raw                                                     # 项目里的事照常给
    it = call(console, "GET", "/api/session/items?project=personal")[1]["items"][0]
    assert it["no"] == no and "周末一起吃饭" in it["text"] and it["draft"] == "好呀周六见" and not it.get("hidden")


def test_unknown_or_bad_no_says_no_such_item(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    for bad in ("9999-99", "#9999-99", "abc def!!", "#"):
        for body in ({"action": "send", "draft_hash": "x"}, {"action": "manual_done", "text": "x"}, {"action": "ask", "text": "为什么"}):
            r = call(console, "POST", "/api/act", {"no": bad, "source": "session", **body})[1]
            assert r["msg"].startswith("没有这个编号"), (bad, body, r)
    call(console, "POST", "/api/act", {"no": nos["a2"], "action": "manual_done", "text": "x", "source": "session"})
    assert "处理过了" in call(console, "POST", "/api/act", {"no": nos["a2"], "action": "manual_done", "text": "x", "source": "session"})[1]["msg"]   # 处理过的照旧说在哪处理的


def test_session_ask_marks_source(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    seen = []
    a.ask_ai = lambda no, q: seen.append((no, q, (getattr(a.JOB_CONTEXT, "event", None) or {}).get("message_id", "")))
    r = call(console, "POST", "/api/act", {"no": nos["a1"].lstrip("#"), "action": "ask", "text": "依据是什么", "source": "session"})[1]
    assert "已经去问 AI" in r["msg"]
    for _ in range(50):
        if seen:
            break
        time.sleep(0.05)
    assert seen and seen[0][0] == nos["a1"] and seen[0][1] == "依据是什么" and seen[0][2].startswith("session-")


def test_skip_without_draft_is_recorded_as_skip(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    assert call(console, "POST", "/api/act", {"no": nos["a2"], "action": "drop", "source": "session"})[1]["msg"] == "已处理"
    rec = next(r for r in a.console_closed_records() if r.get("no") == nos["a2"])
    assert rec["why"].startswith("跳过，不回复") and "不归我" not in rec["why"] and rec.get("via") == "Claude/Codex 会话"
    assert not [c for c in calls if "+messages-reply" in c]


def test_project_all_any_case_and_reserved_ids(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    for p in ("all", "ALL", "All"):
        code, r = call(console, "GET", "/api/session/items?project=" + p)
        assert code == 200 and len(r["items"]) == 4
    import projects as P
    for name in ("all", "ALL", "Personal"):
        cfg, pid = P.new_project({"projects": {}}, str(tmp_path), name)
        assert pid not in ("all", "personal"), pid


def test_binding_project_dir_does_not_add_empty_top_level_code_dirs(make_agent, tmp_path):
    a, console, notes, calls, nos = boot(make_agent, tmp_path)
    d = tmp_path / "pdir"; d.mkdir()
    assert call(console, "POST", "/api/session/bind", {"project": "pa", "path": str(d)})[0] == 200
    call(console, "POST", "/api/projects", {"action": "remove_dir", "id": "pa", "path": str(d)})
    assert "code_dirs" not in json.load(open(a.CFG_PATH, encoding="utf-8"))
