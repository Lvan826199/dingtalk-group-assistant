"""项目资料 / 岗位包工具：把项目资料复制进项目目录，读取岗位包。只做文件复制和配置合并，不联网、不起服务。"""
import json, os, shutil

ROOT = os.path.dirname(os.path.abspath(__file__))
ROLES_DIR = os.path.join(ROOT, "packages", "roles")
PACKAGE_FILES = ("工作手册.md", "people.json", "project.json")
BLANK_PACKAGE = "project-template"     # 空白模板：新建项目没选项目资料时用它；不出现在「项目资料」下拉里
# project.json 里合并进 cfg["projects"][pid] 的字段（空值不合并）。机器人地址、加签密钥是凭据，不从资料包合并（12-02：同事给的资料包
# 能把本项目的提醒连同草稿内容改发到任意地址）；要用项目机器人请在操作台「项目 → 单独的提醒机器人」里填，保存前会发测试提醒。
MERGE_FIELDS = ("coordination_path", "ticket_pattern", "defect_system", "defect_url")


# 已从通用岗位包拿掉、但老配置 / 协作库登记表里可能还在用的岗位 id（现在写在对应部门的项目资料里）：继续认，不报错
LEGACY_ROLES = {"vidstore": {"family": "研发", "detail": {"名称": "剧中台服务端", "关注": ["剧中台服务发布", "内容 / 剧集数据", "和业务服务端的对接"],
                "可以直接回答（有依据时）": ["剧数据从哪来、接口状态：按合同和发布记录回答"], "一律交给本人": ["数据修改", "数据导入"],
                "依赖的项目信息": ["协作库里的接口合同位置", "发布记录所在位置", "缺陷系统和单号写法"]}}}


def legacy_role_name(rid):
    """旧岗位 id 的中文名；不是旧岗位返回 None。"""
    return ((LEGACY_ROLES.get(rid) or {}).get("detail") or {}).get("名称")


def _empty(v):
    return v is None or v == "" or v == [] or v == {}


def apply_project_package(home, cfg, pid, package_dir):
    """把项目资料的三个文件复制进项目目录（已存在的不覆盖），并把 project.json 的字段合并进配置（已有值不覆盖）。

    返回 (新配置, 跳过的文件名列表)。项目目录取 cfg["projects"][pid]["dir"]，没有则 home/projects/pid。
    """
    projects = dict(cfg.get("projects") or {})
    if pid not in projects:
        raise ValueError(f"项目不存在：{pid}")
    proj = dict(projects[pid])
    info = read_project_json(package_dir)                  # 先检查 project.json，坏了就什么都不复制（12-02：原来留下半成品目录）
    dest = proj.get("dir") or os.path.join(home, "projects", pid)
    os.makedirs(dest, exist_ok=True)
    skipped = []
    for name in PACKAGE_FILES:
        src = os.path.join(package_dir, name)
        if not os.path.isfile(src):
            continue
        target = os.path.join(dest, name)
        if os.path.exists(target):
            skipped.append(name)
            continue
        shutil.copyfile(src, target)
    for k in MERGE_FIELDS:
        if _empty(proj.get(k)) and not _empty(info.get(k)):
            proj[k] = info[k]
    projects[pid] = proj
    return {**cfg, "projects": projects}, skipped


def read_project_json(package_dir):
    """资料包里的 project.json -> dict；没有返回 {}；不是 JSON 或不是 {…} 抛 ValueError（中文说明）。"""
    path = os.path.join(package_dir, "project.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            info = json.load(f)
    except ValueError:
        raise ValueError("资料里的 project.json 不是有效的 JSON，请检查文件内容")
    if not isinstance(info, dict):
        raise ValueError("资料里的 project.json 格式不对：应该是 {…} 形式的对象")
    return info


def list_project_packages(packages_dir=None, include_blank=False):
    """内置项目资料：packages/ 下除 roles 外、带 project.json 或 工作手册.md 的目录。返回 [{id, name, description}]。
    空白模板（project-template）默认不列：它是「没选项目资料」时用的，名字是占位文字。"""
    base = packages_dir or os.path.join(ROOT, "packages")
    out = []
    if not os.path.isdir(base):
        return out
    for d in sorted(os.listdir(base)):
        full = os.path.join(base, d)
        if d == "roles" or not os.path.isdir(full) or (d == BLANK_PACKAGE and not include_blank):
            continue
        info = {}
        try:
            with open(os.path.join(full, "project.json"), encoding="utf-8") as f:
                info = json.load(f)
        except (OSError, ValueError):
            pass
        if not isinstance(info, dict):                 # project.json 写成数组等：当没有，用目录名
            info = {}
        out.append({"id": d, "name": info.get("name") or d, "description": info.get("description", "")})
    return out


def resolve_package_dir(package=None, local_dir=None, packages_dir=None):
    """内置包名（packages/ 下的目录名）或本机目录 -> 绝对目录；找不到抛 ValueError。"""
    if local_dir:
        path = os.path.abspath(os.path.expanduser(str(local_dir)))
        if not os.path.isdir(path):
            raise ValueError(f"找不到这个资料文件夹：{local_dir}")
        return path
    name = str(package or "")
    if not name or os.path.basename(name) != name or name == "roles" or name.startswith("."):
        raise ValueError("请选一个现成的项目，或填写资料文件夹的位置")
    path = os.path.join(packages_dir or os.path.join(ROOT, "packages"), name)
    if not os.path.isdir(path):
        raise ValueError(f"没有这个现成的项目：{name}")
    return path


def list_role_packages(roles_dir=None):
    """岗位包列表：[{family, roles: [{id, name}]}]，按文件名排序。"""
    base = roles_dir or ROLES_DIR
    out = []
    for fn in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        if not fn.endswith(".json"):
            continue
        try:
            data = load_role_package(fn, base)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):                 # 顶层不是 {…}：这个岗位包不列，别让设置页 / 向导打不开
            continue
        roles = data.get("岗位") if isinstance(data.get("岗位"), list) else []
        out.append({"family": data.get("岗位族") or fn[:-5], "file": fn[:-5],
                    "roles": [{"id": r.get("id"), "name": r.get("名称") or r.get("id"), "detail": r} for r in roles if isinstance(r, dict) and r.get("id")]})
    return out


def load_role_package(name, roles_dir=None):
    """读岗位包，name 如「研发」「测试」（可带或不带 .json）；不存在抛 FileNotFoundError。"""
    fn = name if name.endswith(".json") else name + ".json"
    if os.path.basename(fn) != fn:
        raise ValueError("岗位包名不能带路径")
    with open(os.path.join(roles_dir or ROLES_DIR, fn), encoding="utf-8") as f:
        return json.load(f)
