"""4.0 多项目：项目 → 群 → 群规则。一个项目一个工作目录（规则、记忆、人员表、协作库、提醒机器人），AI 在项目目录里运行。

兼容 3.5：配置里没有 projects 时，把旧的 groups / readonly_groups 迁成一个「默认项目」，
工作手册和记忆直接指向原来的位置，不搬动任何文件；旧字段保留，仍是全部群的汇总视图。
"""
import os, re

PERSONAL = "personal"          # 私聊和没归属的会话进这里
RESERVED_IDS = {PERSONAL, "all"}   # 会话接入里 all = 全部项目、personal = 个人，项目 id 不能用
DEFAULT_PARALLEL = 3


def _slug(name, used):
    base = re.sub(r"[^0-9A-Za-z_-]+", "-", str(name or "")).strip("-").lower()
    if not base:                                   # 中文名：用名字的短哈希，目录名稳定、各项目不同（原来都叫 project）
        import hashlib
        base = "p-" + hashlib.sha1(str(name or "").encode("utf-8")).hexdigest()[:6]
    pid, n = base, 2
    while pid in used or pid in RESERVED_IDS:
        pid, n = f"{base}-{n}", n + 1
    return pid


LEGACY_KEYS = ("groups", "readonly_groups", "group_rules")


def is_legacy(cfg):
    """3.x 老配置：有监听群或群规则，且没在 4.0 向导里选过岗位 / 走完向导。
    只有提醒群 / 机器人 / 协作库这类、没有群的不算（12-03：4.0 先跑了 setup-notify 的新装用户，以前每次重启都建了又删 default 项目、写 bak-before-4.0）。"""
    if cfg.get("wizard_done") or cfg.get("role_packages"):
        return False
    return any(cfg.get(k) for k in LEGACY_KEYS)


def unused_default(cfg, home=""):
    """误建的空默认项目：带 migrated_from、没有群、没有协作库、人员表文件不存在（从没用过）。返回去掉它之后的配置和是否去掉了。"""
    projects = cfg.get("projects") or {}
    d = projects.get("default")
    if not (isinstance(d, dict) and d.get("migrated_from") and not d.get("groups") and not d.get("coordination_path")
            and not (d.get("people") and os.path.exists(d["people"]))):
        return cfg, False
    return {**cfg, "projects": {k: v for k, v in projects.items() if k != "default"}}, True


def migrate(cfg, home):
    """返回 (新配置, 是否改动)。只补 projects，不删旧字段；已经有 projects 的原样返回。"""
    if isinstance(cfg.get("projects"), dict) and cfg["projects"]:
        return cfg, False
    if not is_legacy(cfg):                         # 全新安装（只有部署文档第 3 步的最小配置）或 4.0 向导里配的：不迁移，项目由向导按需建（12-02 首次安装 F2）
        return cfg, False
    groups, readonly = cfg.get("groups") or {}, cfg.get("readonly_groups") or {}     # 老配置里可能写成 null
    cids = list(groups) + [c for c in readonly if c not in groups]
    name = cfg.get("project") or os.path.basename(str(cfg.get("coordination_path") or "").rstrip("/\\")) or "我的项目"
    pid = "default"
    project = {"name": name, "groups": cids, "dir": home, "handbook": os.path.join(home, "工作手册.md"),
               "memory": os.path.join(home, "memory"), "people": os.path.join(home, "people.json"),   # 直接写上人员表路径：之后不用再补这个键（12-02）
               "migrated_from": "3.5"}
    if cfg.get("coordination_path"):
        project["coordination_path"] = cfg["coordination_path"]
    return {**cfg, "projects": {pid: project}, "max_parallel_projects": cfg.get("max_parallel_projects", DEFAULT_PARALLEL)}, True


def new_project(cfg, home, name):
    """新建项目：目录 projects/<id>/，规则 / 记忆 / 人员表都在里面。返回 (新配置, pid)。"""
    projects = dict(cfg.get("projects") or {})
    base = os.path.join(home, "projects")
    taken = set(projects) | (set(os.listdir(base)) if os.path.isdir(base) else set())   # 删掉的项目文件还在：换个新目录，不沿用旧规则（12-02）
    pid = _slug(name, taken)
    root = os.path.join(base, pid)
    projects[pid] = {"name": name, "groups": [], "dir": root, "handbook": os.path.join(root, "工作手册.md"),
                     "memory": os.path.join(root, "memory"), "people": os.path.join(root, "people.json")}
    return {**cfg, "projects": projects}, pid


def project_of(cfg, cid):
    for pid, p in (cfg.get("projects") or {}).items():
        if cid in (p.get("groups") or []):
            return pid
    return PERSONAL


def projects_of(cfg, cid):
    """4.1 共用群：一个群可以挂在几个项目里，返回全部（按配置顺序）；没挂项目返回空列表。"""
    return [pid for pid, p in (cfg.get("projects") or {}).items() if cid in (p.get("groups") or [])]


def project_info(cfg, home, pid):
    """项目的工作目录和文件位置；personal 用本人目录（3.5 的位置）。"""
    p = (cfg.get("projects") or {}).get(pid)
    if not p:
        return {"id": PERSONAL, "name": "个人", "dir": home, "handbook": os.path.join(home, "工作手册.md"),
                "memory": os.path.join(home, "memory"), "groups": []}
    return {"id": pid, **p}


def assign_group(cfg, cid, pid, join=False):
    """把群挂到某个项目。默认「搬过去」（从别的项目拿掉）；join=True 是 4.1 的「加入」：本人自建的别的项目里的保留，
    同一个群在两个自建项目里都选上就是共用群（安装向导用）。3.5 迁移来的默认项目（migrated_from）里的群照旧搬过去——
    老用户没想要共用群，不能悄悄变成共用（审查高1）。pid 不是项目（如 personal）时一律从所有项目拿掉。"""
    projects = {k: dict(v) for k, v in (cfg.get("projects") or {}).items()}
    for k, v in projects.items():
        if not join or pid not in projects or k == pid or v.get("migrated_from"):
            v["groups"] = [c for c in v.get("groups", []) if c != cid]
    if pid in projects:
        projects[pid]["groups"] = list(projects[pid].get("groups", [])) + [cid]
    return {**cfg, "projects": projects}


def parallel_limit(cfg):
    try:
        n = int(cfg.get("max_parallel_projects", DEFAULT_PARALLEL))
    except (TypeError, ValueError):
        n = DEFAULT_PARALLEL
    return min(5, max(1, n))


# ---------- 会话接入：项目在电脑上的文件夹（code_dirs）----------
# 项目的存在 projects[pid].code_dirs；「个人」没有 projects 条目，和提醒开关 mute 一样存在配置顶层 code_dirs。
# 一个文件夹只属于一个项目；会话在哪个文件夹里打开，就按「等于或位于其下的最长前缀」认项目。不调用 AI、不扫描磁盘。
PATH = os.path                 # 测试里换成 ntpath 验证 Windows 不区分大小写


class DirConflict(ValueError):
    """文件夹已绑到别的项目（接口据此提示「要不要改绑」）。"""


def code_dirs(cfg, pid):
    src = cfg if pid == PERSONAL else (cfg.get("projects") or {}).get(pid) or {}
    return [d for d in (src.get("code_dirs") or []) if isinstance(d, str) and d]


def _all_dirs(cfg):
    for pid in list(cfg.get("projects") or {}) + [PERSONAL]:
        for d in code_dirs(cfg, pid):
            yield pid, d


def _true_case(path):
    """macOS 默认文件系统不分大小写：粘贴的 …/code/proj 和真实的 …/Code/Proj 是同一个文件夹。
    逐级按目录里的真实名字改成磁盘上的大小写；路径不存在、或本来就分大小写（Linux）时原样返回。Windows 交给 normcase。"""
    if PATH is not os.path or os.name == "nt" or not os.path.isabs(path) or not os.path.exists(path):
        return path
    cur = os.sep
    for name in [x for x in path.split(os.sep) if x]:
        try:
            names = os.listdir(cur)
        except OSError:
            return path
        if name not in names:
            hits = [n for n in names if n.casefold() == name.casefold()]
            if len(hits) != 1:
                return path
            name = hits[0]
        cur = os.path.join(cur, name)
    return cur


def real_dir(path):
    """保存用的路径：realpath + 磁盘上的真实大小写。"""
    return _true_case(PATH.realpath(PATH.expanduser(str(path))))


def too_broad(path):
    """/、盘符根、home 及 home 的上层：绑了几乎到处都会认成这个项目，不让绑、也不建议绑。"""
    n = norm_dir(path)
    if PATH.dirname(n) == n:
        return True
    home = norm_dir("~")
    return _inside(home, n)


def norm_dir(path):
    """比较用的规范路径：realpath；Windows 再统一大小写和斜杠。"""
    return PATH.normcase(real_dir(path))


def _inside(child, parent):
    if child == parent:
        return True
    return child.startswith(parent if parent.endswith(PATH.sep) else parent + PATH.sep)


def resolve_dir(cfg, cwd):
    """cwd 属于哪个项目：exact（等于或在某个绑定文件夹下，取最长的）/ ambiguous（是几个绑定文件夹的上层，不猜）/ none。"""
    c = norm_dir(cwd)
    best, below = None, []
    for pid, d in _all_dirs(cfg):
        n = norm_dir(d)
        if _inside(c, n):
            if best is None or len(n) > len(best[1]):
                best = (pid, n)
        elif _inside(n, c) and pid not in below:
            below.append(pid)
    if best:
        return {"project_id": best[0], "match": "exact", "candidates": []}
    if below:
        return {"project_id": "", "match": "ambiguous", "candidates": below}
    return {"project_id": "", "match": "none", "candidates": []}


def _with_dirs(cfg, pid, dirs):
    if pid == PERSONAL:
        return {**cfg, "code_dirs": dirs}
    projects = {k: dict(v) for k, v in (cfg.get("projects") or {}).items()}
    projects[pid]["code_dirs"] = dirs
    return {**cfg, "projects": projects}


def bind_dir(cfg, pid, path, replace=False):
    """把文件夹绑到项目，返回新配置（不改传入的）。已绑到别的项目：replace=True 才改绑，否则 ValueError。"""
    if pid != PERSONAL and pid not in (cfg.get("projects") or {}):
        raise ValueError("没有这个项目")
    if too_broad(path):
        raise ValueError("这个文件夹范围太大（根目录、用户主目录或它的上层），会把几乎所有会话都认成这个项目；请绑定具体的项目文件夹")
    n = norm_dir(path)
    owner = next((k for k, d in _all_dirs(cfg) if norm_dir(d) == n), None)
    if owner == pid:
        return cfg
    if owner is not None:
        if not replace:
            name = project_info(cfg, "", owner).get("name") or owner
            raise DirConflict(f"这个文件夹已经绑定到「{name}」；一个文件夹只能属于一个项目，要改绑请确认替换（replace=true）")
        cfg = unbind_dir(cfg, owner, path)
    return _with_dirs(cfg, pid, code_dirs(cfg, pid) + [real_dir(path)])


def unbind_dir(cfg, pid, path):
    if pid != PERSONAL and pid not in (cfg.get("projects") or {}):
        raise ValueError("没有这个项目")
    n = norm_dir(path)
    return _with_dirs(cfg, pid, [d for d in code_dirs(cfg, pid) if norm_dir(d) != n])
