"""生成群消息助手部署文档。

默认模式更新正式文档、共享盘和指南站；--docs-only 仅更新仓库文档，
--preview 仅生成隔离预览站。均以仓库中的公共部署文档为底稿。
"""
import argparse, json, os, re, shutil, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__)); QA = os.path.join(HERE, "docs")
DOCS = {"分享-可直接部署并运行AI监控钉钉群并自动处理.md": {"agent.py": "### 3.2 agent.py", "bootstrap_memory.py": "### 3.3 bootstrap_memory.py", "roles/角色职责库.json": "### 3.5 角色职责库.json", "console.py": "### 3.6 console.py", "package_runtime.py": "### 3.7 package_runtime.py"}}   # 只维护内网一份部署文档（11-19 用户：不再单独出一位同事的升级说明）
SHARE = os.path.expanduser(os.environ.get("DOCS_SHARE_DIR", ""))
PROGRAM_NAMES = ("agent.py", "bootstrap_memory.py", "roles/角色职责库.json", "console.py", "package_runtime.py")
# 4.0 新增：两个模块 + 内置岗位包 / 空白项目模板。部门自己的项目资料（packages/ 下其他目录）不进部署文档，由各部门负责人另发，在操作台导入。
EXTRA_MODULES = ("projects.py", "package_tools.py", "session_tool.py")
EXTRA_DIRS = ("packages/roles", "packages/project-template")
EMBED_BEGIN, EMBED_END = "<!-- 4.0-新增文件：开始（build_docs.py 自动生成，别手改） -->", "<!-- 4.0-新增文件：结束 -->"


HELP_BEGIN, HELP_END = "<!-- 常用指令：开始（build_docs.py 按 agent.py 的 COMMAND_FORMS 生成，别手改） -->", "<!-- 常用指令：结束 -->"


def command_rows(agent_src):
    """从 agent.py 的写法表 COMMAND_FORMS 取（帮助页写法, 说明）：用 ast 读字面量，不导入 agent.py（导入会读配置）。"""
    import ast
    node = next(n for n in ast.parse(agent_src).body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "COMMAND_FORMS")
    return [(ast.literal_eval(t.elts[2]), ast.literal_eval(t.elts[3])) for t in node.value.elts if ast.literal_eval(t.elts[2])]


def help_table(agent_src):
    import html
    rows = "".join(f'    <tr><td><code class="cp">{html.escape(a)}</code></td><td>{html.escape(b)}</td></tr>\n' for a, b in command_rows(agent_src))
    return '\n  <table class="tbl">\n    <tr><th>你说</th><th>它做</th></tr>\n' + rows + "  </table>\n  "


def render_help(agent_src, path=os.path.join(HERE, "site", "help.html")):
    """帮助页「常用指令」表跟写法表同步（单一事实来源，测试也从同一张表生成正例）。"""
    s = open(path, encoding="utf-8").read()
    a, b = s.find(HELP_BEGIN), s.find(HELP_END)
    if a < 0 or b < a:
        raise SystemExit("help.html 里缺少常用指令表的标记")
    out = s[:a + len(HELP_BEGIN)] + help_table(agent_src) + s[b:]
    if out != s:
        open(path, "w", encoding="utf-8").write(out)


def extra_names():
    out = list(EXTRA_MODULES)
    for d in EXTRA_DIRS:
        out += [f"{d}/{n}" for n in sorted(os.listdir(os.path.join(HERE, d))) if os.path.isfile(os.path.join(HERE, d, n))]
    return out


def source_files(preview=False):
    src = {n: open(os.path.join(HERE, n), encoding="utf-8").read() for n in PROGRAM_NAMES + tuple(extra_names())}
    if preview:
        # 包内默认升级地址必须指向预览服务；正式源码仍保持 8090。
        src = {n: code.replace("https://lvan826199.github.io/dingtalk-group-assistant/", "http://127.0.0.1:8091") for n, code in src.items()}
    for n, code in src.items():
        json.loads(code) if n.endswith(".json") else compile(code, n, "exec") if n.endswith(".py") else None
    return src


def embed_extra(s, src, heads):
    """把 4.0 新增文件按「相对路径 + 全文」生成到模板的标记之间；模板里没有标记就报错（防止悄悄漏嵌）。"""
    extras = [n for n in src if n not in heads and n not in PROGRAM_NAMES]
    if not extras:
        return s
    a, b = s.find(EMBED_BEGIN), s.find(EMBED_END)
    if a < 0 or b < a:
        raise SystemExit("模板里缺少 4.0 新增文件的嵌入标记")
    parts = []
    for i, n in enumerate(extras):
        lang = "python" if n.endswith(".py") else "json" if n.endswith(".json") else "markdown"
        fence = "````" if "```" in src[n] else "```"
        parts.append(f"#### 3.8.{i + 1} `{n}`\n\n写入安装目录下的 `{n}`（相对路径，两边斜杠都是 `/`，目录不存在就先建）：\n\n{fence}{lang}\n{src[n].rstrip()}\n{fence}\n")
    return s[:a + len(EMBED_BEGIN)] + "\n\n" + "\n".join(parts) + "\n" + s[b:]


def render_doc(template, target, src, version, heads=None):
    heads = heads or DOCS["分享-可直接部署并运行AI监控钉钉群并自动处理.md"]
    s = open(template, encoding="utf-8").read()
    s = re.sub(r"(?m)^}```[ \t]*$", "}\n```", s)  # 修复旧版 JSON 末尾缺换行的围栏
    s = embed_extra(s, src, heads)
    for n, h in heads.items():
        fence = "```json\n" if n.endswith(".json") else "```python\n"
        a = s.index(h); b = s.index(fence, a) + len(fence)
        c = re.search(r"^```\s*$", s[b:], re.M).start() + b
        s = s[:b] + src[n].rstrip() + "\n" + s[c:]
    # 文档头部的版本和日期都取自 agent.py 的 VERSION（如 "v4.0 2026-11-27"），不手写；小版本号只留大版本（11-24）
    parts = version.split()
    shown = re.sub(r"^(v\d+\.\d+)\.\d+", r"\1", parts[0]) + ("".join(" " + p for p in parts[1:2] if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:\.\d+)?", p)))   # 同一天再发带 .N（12-09）
    s = re.sub(r"(版本：|当前版本：)v[0-9][^\s　（]*(?:[ 　]\d{4}-\d{2}-\d{2}(?:\.\d+)?)?", lambda m: m.group(1) + shown, s, count=1)
    for i, bk in enumerate(re.findall(r"^```python\n(.*?)^```\s*$", s, re.S | re.M)):
        compile(bk, f"{os.path.basename(target)}#{i}", "exec")
    open(target, "w", encoding="utf-8").write(s)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true", help="只生成 ~/qa-agent-site-preview，不改正式文档和 8090")
    parser.add_argument("--docs-only", action="store_true", help="只更新仓库 docs，不部署站点、根目录文档或共享盘")
    parser.add_argument("--approved", default="", help="正式上线必填：梦无矶在调试群批准上线的那条消息 ID（scripts/guard.py 核对）")
    args = parser.parse_args()
    if args.preview and args.docs_only:
        parser.error("--preview 与 --docs-only 不能同时使用")
    guard = os.path.join(os.path.dirname(HERE), "scripts", "guard.py")
    if not args.preview and not args.docs_only and os.path.exists(guard):   # 正式更新内网 / 共享盘必须有本人批准（11-23）
        if not args.approved or subprocess.run([sys.executable, "-I", guard, "正式更新内网和共享盘", args.approved]).returncode:
            parser.error("正式上线要先在调试群拿到梦无矶批准，并用 --approved <消息ID> 运行；只想看效果用 --preview")
    src = source_files(preview=args.preview)
    render_help(open(os.path.join(HERE, "agent.py"), encoding="utf-8").read())
    ver = re.search(r'VERSION = "([^"]+)"', src["agent.py"]).group(1)
    if not args.preview and not args.docs_only and re.match(r"v\d+\.\d+\.\d+", ver):   # 对外只发大版本（11-24）
        parser.error(f"当前是本地小版本 {ver}，正式上线前先把 VERSION 升成大版本（如 v3.4），并把 CHANGELOG-本地.md 汇总进 CHANGELOG.md")
    if args.preview:
        out = os.path.expanduser("~/qa-agent-site-preview")
        template = os.path.join(HERE, "docs", "分享-可直接部署并运行AI监控钉钉群并自动处理.md")
        with tempfile.TemporaryDirectory(prefix="qa-agent-preview-") as td:
            doc = os.path.join(td, "分享-可直接部署并运行AI监控钉钉群并自动处理.md")
            render_doc(template, doc, src, ver)
            env = {**os.environ, "SITE_DIR": out, "PREVIEW": "1", "DOC_SOURCE": doc,
                   "UPDATE_BASE_URL": "http://127.0.0.1:8091"}
            subprocess.run([sys.executable, "-I", os.path.join(HERE, "site", "build_site.py")], env=env, check=True)
        print("预览已生成", out, ver, "（8091；正式 8090、共享盘和根目录文档未修改）")
        return

    for doc, heads in DOCS.items():
        template = os.path.join(HERE, "docs", doc)
        p = template if args.docs_only else os.path.join(QA, doc)
        render_doc(template, p, src, ver, heads)
        if args.docs_only:
            print("已更新仓库文档", doc, "版本", ver)
            continue
        if SHARE and os.path.isdir(SHARE) and doc.startswith("分享-"):
            shutil.copy(p, SHARE)
        os.makedirs(os.path.join(HERE, "docs"), exist_ok=True)
        if os.path.abspath(p) != os.path.abspath(template):
            shutil.copy(p, template)
        print("已生成", doc, "版本", ver)
    if not args.docs_only:
        subprocess.run([sys.executable, "-I", os.path.join(HERE, "site", "build_site.py")], env={**os.environ, "SITE_PUBLISH": "1"}, check=True)


if __name__ == "__main__":
    main()
