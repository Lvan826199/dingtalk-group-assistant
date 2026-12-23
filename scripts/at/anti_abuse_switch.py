"""测试服防刷总开关 antiAbuseSwitch：查看 / 打开 / 关闭（11-23 用户同意由我们自己在固定窗口开关，不再每次找研发A）。
只在测试服；后台 /business/globalconfig/save 会按请求参数重建「全部」配置项，漏传的项会被写成空——
所以先读出全部 14 项原值，只改这一项，原样写回，写完再读一遍逐项核对，别的项有任何变化立即用原值恢复并报错。
用法：python3 -I anti_abuse_switch.py status | on | off"""
import os
import sys

sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
from admin import Admin  # noqa: E402

KEY = "antiAbuseSwitch"


def read(a):
    r = a._send("/business/globalconfig/info/1", {}, form=True)
    if r.get("code") != 0:
        raise SystemExit(f"读配置失败：{r.get('msg')}")
    return {x["key"]: ("" if x.get("val") is None else str(x["val"])) for row in r.get("kvs") or [] for x in row if x.get("key")}


def write(a, conf):
    r = a._send("/business/globalconfig/save", {"cate": 1, **conf}, form=True)
    if r.get("code") != 0:
        raise SystemExit(f"保存失败：{r.get('msg')}（可能没有保存权限）")


def on_dev():
    """12-23：网页候选版的 globalconfig/save 按它自己的清单重建配置，删掉了 dev 才有的 abEnabled 等两项。只在测试服跑的是 dev 那一支时才写。"""
    import json, subprocess
    try:
        c = json.loads(subprocess.run(["curl", "-s", "-m", "10", "https://api-test.example.com/actuator/info"], capture_output=True, text=True, timeout=20).stdout)["git"]["commit"]["id"]
        c = c.get("abbrev") if isinstance(c, dict) else str(c)
        repo = "/Users/user/Desktop/xiaozai/MyProject/app-app/backend-server"
        subprocess.run(["git", "-C", repo, "fetch", "-q", "origin", "dev"], capture_output=True, timeout=60)
        r = subprocess.run(["git", "-C", repo, "branch", "-r", "--contains", c], capture_output=True, text=True, timeout=30)
        return "origin/dev" in r.stdout, c
    except Exception as e:  # noqa: BLE001
        return False, f"取不到（{e}）"


def main(cmd):
    a = Admin()
    if not a.login().get("logged_in"):
        raise SystemExit("后台登录失败")
    before = read(a)
    if KEY not in before:
        raise SystemExit("没找到 antiAbuseSwitch")
    if cmd == "status":
        print(f"{KEY}={before[KEY]}（1 开 / 0 关）"); return
    want = "1" if cmd == "on" else "0"
    if before[KEY] == want:
        print(f"{KEY} 已经是 {want}，不用改"); return
    ok, build = on_dev()
    if not ok:
        raise SystemExit(f"测试服版本 {build} 不在 backend-server origin/dev 上（可能是候选版），不改全局配置")
    write(a, {**before, KEY: want})
    after = read(a)
    changed = {k: (before[k], after.get(k)) for k in before if k != KEY and before[k] != after.get(k)}
    if changed or after.get(KEY) != want:
        write(a, before)
        raise SystemExit(f"写入后核对不一致，已用原值恢复：{changed or after.get(KEY)}")
    print(f"{KEY}: {before[KEY]} → {want}，其余 {len(before) - 1} 项核对未变")


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("status", "on", "off"):
        raise SystemExit(__doc__)
    main(sys.argv[1])
