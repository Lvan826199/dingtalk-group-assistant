import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import projects as P


OLD = {"my_name": "本人", "project": "甲项目", "groups": {"cidA": "测试群"}, "readonly_groups": {"cidB": "协调群"}, "notify_group": "cidN"}


def test_migrate_35_keeps_files_in_place():
    cfg, changed = P.migrate(OLD, "/h")
    assert changed
    p = cfg["projects"]["default"]
    assert p["name"] == "甲项目" and p["groups"] == ["cidA", "cidB"]
    assert p["handbook"] == os.path.join("/h", "工作手册.md") and p["memory"] == os.path.join("/h", "memory")
    assert cfg["groups"] == OLD["groups"] and cfg["readonly_groups"] == OLD["readonly_groups"]   # 旧字段保留
    assert cfg["max_parallel_projects"] == 3


def test_migrate_is_idempotent():
    cfg, _ = P.migrate(OLD, "/h")
    again, changed = P.migrate(cfg, "/h")
    assert not changed and again is cfg


def test_project_of_and_personal():
    cfg, _ = P.migrate(OLD, "/h")
    assert P.project_of(cfg, "cidB") == "default"
    assert P.project_of(cfg, "cidDM") == P.PERSONAL
    assert P.project_info(cfg, "/h", P.PERSONAL)["name"] == "个人"


def test_new_project_and_assign():
    cfg, _ = P.migrate(OLD, "/h")
    cfg, pid = P.new_project(cfg, "/h", "Project B")
    assert pid == "project-b" and cfg["projects"][pid]["dir"] == os.path.join("/h", "projects", "project-b")
    cfg = P.assign_group(cfg, "cidB", pid)
    assert P.project_of(cfg, "cidB") == pid and "cidB" not in cfg["projects"]["default"]["groups"]
    cfg, pid2 = P.new_project(cfg, "/h", "Project B")
    assert pid2 == "project-b-2"


def test_parallel_limit_is_user_choice_1_to_5():
    assert P.parallel_limit({}) == 3
    assert P.parallel_limit({"max_parallel_projects": 1}) == 1
    assert P.parallel_limit({"max_parallel_projects": 9}) == 5
    assert P.parallel_limit({"max_parallel_projects": "x"}) == 3


def test_chinese_names_get_distinct_dirs():
    cfg, _ = P.migrate(OLD, "/h")
    cfg, a = P.new_project(cfg, "/h", "支付中台")
    cfg, b = P.new_project(cfg, "/h", "推荐系统")
    cfg, c = P.new_project(cfg, "/h", "支付中台")
    assert a.startswith("p-") and a != b and c == a + "-2"
