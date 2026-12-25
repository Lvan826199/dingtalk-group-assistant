"""12-25：合同 play/list 的 seriesData.titbit 写成 type 'null'（别的接口都是 object），剧配了花絮就返回对象。
用例 schema 先放宽为 object|null，等 合同维护人 改合同。只改 json_schema 断言里 titbit 的 type。"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import series_check as sc

def fix(n):
    c = 0
    if isinstance(n, dict):
        for k, v in n.items():
            if k == "titbit" and isinstance(v, dict) and v.get("type") == "null":
                v["type"] = ["object", "null"]; c += 1
            else:
                c += fix(v)
    elif isinstance(n, list):
        for v in n: c += fix(v)
    return c

dry = "--apply" not in sys.argv
for sid in (72, 78):
    for i in sc.req("GET", f"/api-suites/{sid}")["data"]["items"]:
        cd = sc.req("GET", f"/api-test-cases/{i['case_id']}/case-data")["data"]
        data = cd.get("case_data") or cd
        n = fix(data)
        if n:
            print(sid, i["case_id"], i.get("case_name"), "改", n, "处")
            if not dry:
                sc.req("PUT", f"/api-test-cases/{i['case_id']}/case-data", {"case_data": data})
