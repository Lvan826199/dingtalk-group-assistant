"""12-25 合同维护人 b51df762 改合同四处（play/list titbit、episode/detail & recommend/list subtitleUrl、index/tab padIcon）。
把套件 72/78 这四个接口正向用例的 json_schema 断言换成新合同里的 schema（取代 fix_titbit_1225 的临时放宽）。"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["CONTRACT_REF"] = "b51df762"
import series_check as sc
import platform_p0 as p0
PATHS = ["/api/series/play/list", "/api/episode/detail", "/api/recommend/list", "/api/drama/index/tab"]
spec = p0.contract()
dry = "--apply" not in sys.argv
for sid in (72, 78):
    for i in sc.req("GET", f"/api-suites/{sid}")["data"]["items"]:
        nm = str(i.get("case_name") or "")
        p = next((x for x in PATHS if nm.startswith(x + " ")), None)
        if not p:
            continue
        cd = sc.req("GET", f"/api-test-cases/{i['case_id']}/case-data")["data"]
        data = cd.get("case_data") or cd
        new = spec["paths"][p]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
        n = 0
        def walk(o):
            global n
            if isinstance(o, dict):
                if o.get("type") == "json_schema":
                    o["expected"] = new; n += 1
                for v in o.values(): walk(v)
            elif isinstance(o, list):
                for v in o: walk(v)
        walk(data)
        print(sid, i["case_id"], nm, "schema 断言", n)
        if n and not dry:
            sc.req("PUT", f"/api-test-cases/{i['case_id']}/case-data", {"case_data": data})
