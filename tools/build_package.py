"""生成「升级包」和 latest.json：只给已装好的助手在提醒群回「升级」时下载用（11-23 去掉安装包，首次安装只走部署文档）。
三个系统用同一个包（都是 Python 源码），清单里三个平台键都指向它，老版本助手也能照常升级。"""
import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PROGRAMS = ('agent.py', 'console.py', 'bootstrap_memory.py', 'package_runtime.py')


BUNDLED_MODULES = ('projects.py', 'package_tools.py', 'session_tool.py')
# 只带通用岗位包和空白项目模板；部门自己的项目资料（packages/ 下其他目录）不进升级包，由部门负责人另发、在操作台导入（和 build_docs.py 的 EXTRA_DIRS 一致）
BUNDLED_DIRS = ('packages/roles', 'packages/project-template')


def bundled(root=ROOT):
    """4.0 新增的模块和内置包 → {相对路径: 文本}。3.5 的升级程序只认 4 个程序文件，这些只能压进 package_runtime.py 带过去。"""
    out = {name: (root / name).read_text(encoding='utf-8') for name in BUNDLED_MODULES}
    for d in BUNDLED_DIRS:
        for p in sorted((root / d).iterdir()):
            if p.is_file() and p.suffix in ('.json', '.md'):
                out[p.relative_to(root).as_posix()] = p.read_text(encoding='utf-8')
    return out


def bundled_history(names, root=ROOT):
    """git 里这些内置包文件出现过的每个版本的 SHA-256 → {相对路径: [sha256…]}。
    已装用户（没有解包清单的早期 4.0）磁盘上的文件等于其中某一版，就说明本人没改过，可以直接换新版。不是 git 仓库就返回空（按「改过」处理，最多多一份 .new）。"""
    import subprocess
    names = [n for n in names if n.startswith('packages/')]
    out = {}
    try:
        git = lambda *a, **k: subprocess.run(['git', '-C', str(root), *a], capture_output=True, timeout=60, check=True, **k).stdout
        blobs = {}
        for rev in git('log', '--format=%H', '--', 'packages').decode().split():
            for line in git('ls-tree', '-r', '-z', rev, '--', 'packages').decode('utf-8').split('\0'):
                if '\t' in line:
                    meta, path = line.split('\t', 1)
                    if path in names:
                        blobs.setdefault(path, set()).add(meta.split()[2])
        for path, ids in blobs.items():
            out[path] = sorted({hashlib.sha256(git('cat-file', 'blob', i)).hexdigest() for i in ids})
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    return out


def wire_version(version):
    """VERSION「v4.0 2026-12-02」→ 升级清单 / package.json 里的「v4.0.20261202」：对外仍叫 v4.0，日期编成第三段。
    旧客户端只比 v 后面的数字，(4, 0, 20261202) > (4, 0)，所以早期 4.0 也收得到同为 v4.0 的新版；新客户端 agent._ver 对自己的 VERSION 同样编码。"""
    m = re.fullmatch(r'(v\d+\.\d+) (\d{4})-(\d{2})-(\d{2})(?:\.(\d+))?', str(version), re.A)   # 只认半角数字
    if not m:   # 只认「vX.Y YYYY-MM-DD」和同日再发的「vX.Y YYYY-MM-DD.N」；三段号（v4.0.1）会让新版比旧版小，打包时就拦下
        raise ValueError(f'VERSION「{version}」格式不对：只能是 vX.Y YYYY-MM-DD 或 vX.Y YYYY-MM-DD.N（同一天第二次发版）')
    return m.group(1) + '.' + ''.join(m.group(2, 3, 4)) + ('.' + m.group(5) if m.group(5) else '')


def contents(root=ROOT, update_base_url="", doc_source=""):
    import base64, zlib
    files = {name: (root / name).read_bytes() for name in PROGRAMS}
    bundle = bundled(root)
    payload = {'files': bundle, 'history': bundled_history(list(bundle), root)}
    blob = base64.b64encode(zlib.compress(json.dumps(payload, ensure_ascii=False).encode('utf-8'), 9)).decode()
    marker = b'BUNDLED = ""\n'
    if files['package_runtime.py'].count(marker) != 1:
        raise ValueError('package_runtime.py 里没找到唯一的 BUNDLED = ""，无法带上 4.0 新增文件')
    files['package_runtime.py'] = files['package_runtime.py'].replace(marker, ('BUNDLED = "' + blob + '"\n').encode())
    files['roles/角色职责库.json'] = (root / 'roles/角色职责库.json').read_bytes()
    doc = Path(doc_source).read_text(encoding='utf-8') if doc_source else next((root / 'docs').glob('分享-*.md')).read_text(encoding='utf-8')
    section = doc.split('## 四、工作手册', 1)[1].split('```markdown\n', 1)[1].split('```', 1)[0]
    general = section.split('## 按角色', 1)[0].rstrip() + '\n'
    files['工作手册模板.md'] = general.encode('utf-8')
    version = wire_version(re.search(r'VERSION = "([^"]+)"', files['agent.py'].decode()).group(1))
    files['package.json'] = (json.dumps({'version': version, 'programs': list(PROGRAMS)}, ensure_ascii=False, indent=2)+'\n').encode()
    if update_base_url:
        old = b"https://lvan826199.github.io/dingtalk-group-assistant/"
        new = update_base_url.rstrip("/").encode()
        files = {name: data.replace(old, new) for name, data in files.items()}
    return version, files


def build(out, root=ROOT, update_base_url="", doc_source=""):
    out = Path(out); out.mkdir(parents=True, exist_ok=True)
    version, files = contents(root, update_base_url=update_base_url, doc_source=doc_source)
    manifest = {'version': version, 'update_url': (update_base_url.rstrip('/') + '/files/latest.json') if update_base_url else 'https://lvan826199.github.io/dingtalk-group-assistant//files/latest.json', 'sha256': {}}
    name = f'群消息助手-{version}-升级包.zip'
    target = out / name; temp = out / (name+'.new')
    with zipfile.ZipFile(temp, 'w', zipfile.ZIP_DEFLATED) as archive:
        for k,v in sorted(files.items()):
            info=zipfile.ZipInfo(k); info.compress_type=zipfile.ZIP_DEFLATED; info.external_attr=0o100644<<16
            archive.writestr(info, v)
    temp.replace(target)
    for platform in ('windows', 'macos', 'linux'):
        manifest[platform]=name
    manifest['sha256'][name]=hashlib.sha256(target.read_bytes()).hexdigest()
    temp=out/'latest.json.new'; temp.write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');temp.replace(out/'latest.json')
    for old in out.glob('群消息助手-v*'):
        if old.name not in manifest.values(): old.unlink()
    return manifest


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',default=str(Path.home()/'qa-agent-site/files'));parser.add_argument('--doc-source',default='');parser.add_argument('--update-base-url',default='')
    args=parser.parse_args(); result=build(args.output, doc_source=args.doc_source, update_base_url=args.update_base_url)
    print('升级包已生成：'+result['version']+'，校验清单 latest.json 已更新（只供提醒群回「升级」使用）。')
