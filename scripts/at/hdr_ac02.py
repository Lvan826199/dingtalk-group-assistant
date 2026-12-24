"""OPS-018 / TR 003 AC-02：公参只放请求头的回归（12-22 合同维护人 定口径）。不改套件 72、不改现有生成脚本。

  build   复制套件 72 的用例到独立业务流 / 独立套件「003 AC-02 公参请求头传法」（code ac02-header），逐步转换：
          请求体里的 9 个公参 pf/appVersion/appBuild/uid/token/sid/ab/tz/lang 原名移到请求头（值原样，反向用例的缺/错值随之进头），
          体里一个不留，没有业务参数就发 {}；带 X-Internal-Key 的服务间接口（/api/open/*）不是 App 公参，原样保留；
          去掉路径以 /api/go/comment/ 开头的用例。可重复执行（按名称更新）。
          同时建两个环境：tac-android-1010400-hdr（at-sid-13）、tac-ios-1010401-hdr（at-sid-14），变量参照 173/174。
  prep    新环境的号补币、选剧（series_check 逻辑）、登录写 uid/token（env_tokens）。
用法：python3 -I hdr_ac02.py build|prep ；跑：见 qa-notes/runs/ac02-header-1222.md 里的重跑命令。
"""
import copy
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import series_check as sc  # noqa: E402

KEYS = ["pf", "appVersion", "appBuild", "uid", "token", "sid", "ab", "tz", "lang"]
FLOW = "003 AC-02 公参请求头传法"
SUITE = {"name": "003 AC-02 公参请求头传法", "code": "ac02-header",
         "description": "TR 003 AC-02：套件 72 全部用例（去掉 /api/go/comment/）改为 9 个公参只放请求头、请求体不带；由 scripts/at/hdr_ac02.py build 从套件 72 生成，勿手改。"}
NEW_ENVS = [  # name, sid, pf, appVersion, appBuild, 参照环境
    ("tac-android-1010400-hdr", "at-sid-13", "a", "1.1.4", "1010400", "173"),
    ("tac-ios-1010401-hdr", "at-sid-14", "i", "1.1.4", "1010401", "174"),
]
COPY_VARS = ["lang", "internal_key", "open_key", "other_uid", "series", "aa_ep4", "aa_sno4", "aa_series4b", "aa_ep4b", "aa_sno4b"]


def items(path):
    out, page = [], 1
    while True:
        d = sc.req("GET", path + ("&" if "?" in path else "?") + f"page={page}&page_size=100")["data"]
        if not isinstance(d, dict):
            return d
        out += d.get("items") or []
        if len(out) >= (d.get("total") or 0) or not d.get("items"):
            return out
        page += 1


def convert(step):
    s = copy.deepcopy(step)
    h = dict(s.get("headers") or {})
    if "X-Internal-Key" in h or s.get("method") != "POST":
        return s
    b = s.get("body")
    b = dict(b) if isinstance(b, dict) else {}
    for k in KEYS:
        if k in b:
            v = b.pop(k)
            h[k] = v if isinstance(v, str) else str(v)
    h.setdefault("Content-Type", "application/json")
    s["headers"] = h
    s["body"] = b
    return s


def env_ids():
    have = {e["name"]: e for e in items("/environments")}
    return [have[n[0]]["id"] for n in NEW_ENVS if n[0] in have]


def build():
    # 环境
    have = {e["name"]: e for e in items("/environments")}
    for name, sid, pf, ver, bld, ref in NEW_ENVS:
        e = have.get(name)
        if not e:
            e = sc.req("POST", "/environments", {"name": name, "base_url": "https://api-test.example.com", "is_default": False, "timeout": 30,
                                                 "description": f"TR 003 AC-02 公参请求头传法专用：测试服 {'Android' if pf == 'a' else 'iOS'} {ver}（appBuild {bld}），专用号 {sid}；变量参照 {ref}（12-22 建）"})["data"]
        cur = {v["name"] for v in sc.env_vars(e["id"])}
        refv = {v["name"]: v for v in sc.env_vars(ref)}
        want = [("sid", sid, "text"), ("pf", pf, "text"), ("appVersion", ver, "text"), ("appBuild", bld, "json"), ("antiAbuseSwitch", "0", "text")]
        want += [(n, refv[n]["value"], refv[n]["type"]) for n in COPY_VARS if n in refv]
        for n, v, t in want:
            if n not in cur:
                sc.req("POST", f"/environments/{e['id']}/variables", {"name": n, "value": str(v), "type": t})
        print("环境", e["id"], name, sid, flush=True)
    # 用例
    src = sc.req("GET", "/api-suites/72")["data"]["items"]
    flows = {f["name"]: f for f in items("/business-flows")}
    flow = flows.get(FLOW) or sc.req("POST", "/business-flows", {"name": FLOW, "description": SUITE["description"]})["data"]
    existing = {c["name"]: c for c in items(f"/api-test-cases?business_flow_id={flow['id']}")}
    order, dropped, keep_internal = [], [], 0
    for it in sorted(src, key=lambda x: x["sort_order"]):
        cd = sc.req("GET", f"/api-test-cases/{it['case_id']}/case-data")["data"]["case_data"]
        meta0 = sc.req("GET", f"/api-test-cases/{it['case_id']}")["data"]
        if os.environ.get("INCLUDE_GO_COMMENT") != "1" and (cd["request"].get("path") or "").startswith("/api/go/comment/"):   # 12-24 合同维护人：26 条也要跑请求头传法
            dropped.append(cd["name"])
            continue
        if "X-Internal-Key" in (cd["request"].get("headers") or {}):
            keep_internal += 1
        data = copy.deepcopy(cd)
        data["request"] = convert(cd["request"])
        data["preconditions"] = [convert(p) for p in (cd.get("preconditions") or [])]
        meta = {"name": cd["name"], "business_flow_id": flow["id"], "description": meta0.get("description"),
                "priority": meta0.get("priority") or "medium", "case_type": meta0.get("case_type") or "normal",
                "tags": ["OPS-018", "TR-003", "AC-02-header"]}
        c = existing.get(cd["name"])
        if c:
            sc.req("PUT", f"/api-test-cases/{c['id']}", meta)
        else:
            c = sc.req("POST", "/api-test-cases", meta)["data"]
        sc.req("PUT", f"/api-test-cases/{c['id']}/case-data", {"case_data": data})
        order.append(c["id"])
    suites = {s.get("code"): s for s in items("/api-suites")}
    suite = suites.get(SUITE["code"]) or sc.req("POST", "/api-suites", {**SUITE, "tags": ["OPS-018", "TR-003"]})["data"]
    sc.req("PUT", f"/api-suites/{suite['id']}/items",
           {"items": [{"case_id": cid, "sort_order": i, "enabled": True} for i, cid in enumerate(order)]})
    print(f"套件 {suite['id']}：源 {len(src)} 条，去掉 /api/go/comment/ {len(dropped)} 条，写入 {len(order)} 条（其中 X-Internal-Key 服务间接口原样 {keep_internal} 条）")


def prep():
    import topup
    ids = env_ids()
    topup.ACCOUNTS = [(sid, pf, ver, int(bld)) for _, sid, pf, ver, bld, _ in NEW_ENVS]
    topup.main()
    sc.ENVS = {str(i): (n[1], n[2], n[3], int(n[4])) for i, n in zip(ids, NEW_ENVS)}
    os.environ["ENVS"] = " ".join(map(str, ids))
    if sc.main():
        raise SystemExit("选剧失败")
    subprocess.run([sys.executable, "-I", os.path.join(HERE, "env_tokens.py"), *map(str, ids)], check=True)
    print("ENVS=" + " ".join(map(str, ids)))


if __name__ == "__main__":
    {"build": build, "prep": prep}[sys.argv[1]]()
