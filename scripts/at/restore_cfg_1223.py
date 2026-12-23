"""12-23 一次性：换回 dev 后补回候选版误删的 abEnabled=1、legacySeriesSyncEnabled=0，其余项原样，写后逐项核对。"""
import sys
sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
from admin import Admin
from anti_abuse_switch import read, write
ADD = {"abEnabled": "1", "legacySeriesSyncEnabled": "0"}
a = Admin()
if not a.login().get("logged_in"): raise SystemExit("后台登录失败")
before = read(a)
if all(before.get(k) == v for k, v in ADD.items()): print("已是目标值", {k: before.get(k) for k in ADD}); sys.exit(0)
write(a, {**before, **ADD})
after = read(a)
bad = {k: (before.get(k), after.get(k)) for k in before if before[k] != after.get(k)}
miss = {k: after.get(k) for k in ADD if after.get(k) != ADD[k]}
if bad or miss: raise SystemExit(f"核对不一致 其余变化={bad} 未补上={miss}")
print("已补回", {k: after[k] for k in ADD}, f"其余 {len(before)} 项未变")
