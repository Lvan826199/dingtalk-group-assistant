"""安装包升级共用逻辑；仅固定程序可替换，个人资料不属于程序包。"""
import signal
import sys
# 12-07 Linux 实测：3.5 的 systemd 单元没有 KillMode=process，回「升级」时旧主进程一退出，systemd 给整个 cgroup 发 SIGTERM，
# 把这个升级辅助进程（--finish）也杀了，结果没升级也没重启。辅助进程忽略 SIGTERM，等旧主进程退出后照常替换、重启；起新后台前恢复默认。
if __name__=='__main__' and '--finish' in sys.argv and sys.platform.startswith('linux'):
    signal.signal(signal.SIGTERM,signal.SIG_IGN)
import argparse
import contextlib
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile

PROGRAMS = ('agent.py', 'console.py', 'bootstrap_memory.py', 'package_runtime.py')
TEMPLATES = {'工作手册模板.md': '工作手册.md', 'roles/角色职责库.json': '角色职责库.json'}
ALLOWED = set(PROGRAMS) | set(TEMPLATES) | {'install.py','install.sh','install.ps1','install.cmd','package.json'}


# 4.0 新增的模块（projects.py、package_tools.py、session_tool.py）和内置的岗位包 / 空白项目模板（packages/roles、packages/project-template）。
# 已经装好的 3.5 在升级时用的是它自己那份升级程序：只认上面 4 个程序文件，包里多一个文件就整包拒绝。
# 所以新增的文件不单独进升级包，由打包脚本压进下面这个常量，助手启动时再放回安装目录。源码仓库里这里是空的。
# 部门自己的项目资料（packages/ 下其他目录）不随包，由部门负责人另发、在操作台导入；已装用户磁盘上已有的不删。
BUNDLED = ""

BUNDLED_MODULES = ('projects.py', 'package_tools.py', 'session_tool.py')
BUNDLED_DIRS = ('packages/roles', 'packages/project-template')   # 和 build_docs.py 的 EXTRA_DIRS 一致
BUNDLED_MANIFEST = 'logs/bundled-manifest.json'   # 每个内置包文件上次解包时的 SHA-256：判断本人改没改过
BUNDLED_KEPT = 'logs/bundled-kept.json'           # 本人改过、新版另存为 .new 的文件（给提醒群 / 操作台提示用）
LAST_KEPT = []


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def decode_bundled(blob):
    """BUNDLED 常量 → (文件 {相对路径: 文本}, 历史哈希 {相对路径: [sha256…]})。兼容只有文件的旧格式。"""
    if not blob:
        return {}, {}
    import base64, zlib
    data = json.loads(zlib.decompress(base64.b64decode(blob)).decode('utf-8'))
    if isinstance(data.get('files'), dict):
        return data['files'], data.get('history') or {}
    return data, {}


def bundled_allowed(name):
    """只认程序模块和两个内置目录（岗位包、空白项目模板）下的直接文件；部门项目资料、绝对路径、..、反斜杠、盘符一律不认。"""
    name = str(name)
    if not name or '\\' in name or ':' in name or name.startswith('/'):
        return False
    parts = name.split('/')
    if '..' in parts or '' in parts or '.' in parts:
        return False
    if name in BUNDLED_MODULES:
        return True
    return len(parts) == 3 and '/'.join(parts[:2]) in BUNDLED_DIRS


def _read_json(path, default):
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
        return value if isinstance(value, type(default)) else default
    except (OSError, ValueError):
        return default


def unpack_bundled(home, blob=None):
    """把随包带的 4.0 新增文件放到安装目录，返回这次写了的文件名。本人的配置、记忆、各项目目录（projects/）一概不碰。
    - 程序模块（projects.py 等 .py）不属于本人可改的内容，内容不同就更新；
    - packages/ 下的内置包本人可以增删改（见 packages/roles/README.md）：没有→写入；和上次解包的一样（本人没改）→ 换新版；
      本人改过→保留本人版本，新版另存为同目录「文件名.new」（新版和上次解包的一样就不写），记进 logs/bundled-kept.json。
      没有清单（从旧版升级上来）时，内容等于某个历史内置版本就当没改过，否则按改过处理。
    blob 不给时是助手启动：先把上次中途被打断的升级收尾（recover_upgrade），再清掉一天前留下的升级临时目录。"""
    global LAST_KEPT
    home = Path(home)
    if blob is None:                                  # 助手启动：先给上次中途被打断的升级收尾
        rec = None
        with contextlib.suppress(Exception):
            rec = recover_upgrade(home)
            cleanup_upgrade_temp(home)
        if rec == 'rolled-back':                      # 刚回滚到旧版：内存里这份是新版的 BUNDLED，不能再拿它解包，这次运行保持完整旧版
            return []
        if (home / UPGRADE_MARKER).exists():          # 另一个升级正在替换程序：这次不动
            return []
        blob = BUNDLED
    files, history = decode_bundled(blob)
    if not files:
        return []
    known = _read_json(home / BUNDLED_MANIFEST, {})
    manifest, written, kept = dict(known), [], []
    for name, text in files.items():
        if not bundled_allowed(name):
            continue
        target = home / name
        data = text.encode('utf-8')
        new = _sha(data)
        if name in BUNDLED_MODULES:
            if not (target.is_file() and target.read_bytes() == data):
                atomic_write(target, data)
                written.append(name)
            continue
        if target.exists() and not target.is_file():
            continue
        if not target.is_file():
            atomic_write(target, data)
            written.append(name)
            manifest[name] = new
            continue
        cur = _sha(target.read_bytes())
        last = known.get(name)
        if cur == new:
            manifest[name] = new
        elif cur == last or (last is None and cur in (history.get(name) or ())):
            atomic_write(target, data)                # 本人没改过：换成新版
            written.append(name)
            manifest[name] = new
        else:
            if last != new:                           # 本人改过且新版确实变了：新版另存，不覆盖
                side = target.with_name(target.name + '.new')
                if not (side.is_file() and side.read_bytes() == data):
                    atomic_write(side, data)
                    written.append(name + '.new')
                kept.append(name)
            manifest[name] = new
    if manifest != known:
        atomic_write(home / BUNDLED_MANIFEST, (json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True) + '\n').encode('utf-8'))
    LAST_KEPT = kept
    if kept:
        note = {'time': time.strftime('%Y-%m-%d %H:%M:%S'), 'files': kept,
                'message': '以下内置文件你改过，保留了你的版本，新版另存为同目录的 .new，需要时自己对比合并：' + '、'.join(kept)}
        atomic_write(home / BUNDLED_KEPT, (json.dumps(note, ensure_ascii=False, indent=1) + '\n').encode('utf-8'))
    return written


def bundled_kept_notice(home, consume=True):
    """给 agent.py 提醒本人用：返回「以下内置文件你改过…」这句话（没有就空串）；consume=True 时读完即删。"""
    path = Path(home) / BUNDLED_KEPT
    note = _read_json(path, {})
    if note and consume:
        with contextlib.suppress(OSError):
            path.unlink()
    return note.get('message', '')


def coordination_root(home, config):
    """通用默认目录；旧安装只有一个协作库时继续使用，不搬动或改写个人配置。"""
    if config.get('coordination_path'):
        return os.path.expanduser(config['coordination_path'])
    root = Path(home)
    default = root / 'project-coordination'
    if default.is_dir():
        return str(default)
    existing = [p for p in root.iterdir() if p.is_dir() and (p / 'registry/identities.json').is_file()]
    return str(existing[0]) if len(existing) == 1 else str(default)


def platform_name():
    return 'windows' if sys.platform == 'win32' else 'macos' if sys.platform == 'darwin' else 'linux'


def atomic_write(path, data, mode=0o644):
    path=Path(path); path.parent.mkdir(parents=True,exist_ok=True)
    fd, temp=tempfile.mkstemp(prefix='.'+path.name+'.',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f: f.write(data)
        os.chmod(temp,mode);os.replace(temp,path)
    finally:
        if os.path.exists(temp): os.unlink(temp)


@contextlib.contextmanager
def install_lock(root):
    path=Path(root)/'.install.lock';path.parent.mkdir(parents=True,exist_ok=True)
    f=path.open('a+b');f.seek(0);f.write(b'0');f.flush();f.seek(0)
    try:
        if os.name=='nt':
            import msvcrt
            msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except OSError:
        f.close();raise ValueError('另一个安装或升级正在进行，请稍后再试。') from None
    try: yield
    finally: f.close()


def validate_source(source):
    source=Path(source)
    meta=json.loads((source/'package.json').read_text(encoding='utf-8'))
    if set(meta.get('programs',[]))!=set(PROGRAMS) or not re.fullmatch(r'v\d+(?:\.\d+)+',meta.get('version',''),re.A):
        raise ValueError('安装包程序清单或版本不正确。')
    m=re.search(r'^VERSION = "([^"]*)"',(source/'agent.py').read_text(encoding='utf-8'),re.M)
    v=m.group(1) if m else ''
    if re.fullmatch(r'v[0-3]\.\d+(?:\.\d+)?(?: \d{4}-\d{2}-\d{2})?',v,re.A):   # 3.x 旧包（降级用，带不带日期都行，如 3.5 的「v3.5 2026-11-26」）照旧
        pass
    elif re.fullmatch(r'v\d+\.\d+ \d{4}-\d{2}-\d{2}(?:\.\d+)?',v,re.A):   # 4.0 起：版本号和清单版本要对得上（日期编成第三段，同日再发加 .N）
        d=re.fullmatch(r'(v\d+\.\d+) (\d{4})-(\d{2})-(\d{2})(?:\.(\d+))?',v,re.A)
        if meta['version']!=d.group(1)+'.'+''.join(d.group(2,3,4))+('.'+d.group(5) if d.group(5) else ''):
            raise ValueError('安装包版本和程序里的版本号对不上。')
    else:                                                                   # 其他写法（如 v4.0.1、全角数字）不认
        raise ValueError('安装包里的程序版本号格式不对。')
    for name in PROGRAMS:
        compile((source/name).read_text(encoding='utf-8'),name,'exec')
    json.loads((source/'roles/角色职责库.json').read_text(encoding='utf-8'))
    (source/'工作手册模板.md').read_text(encoding='utf-8')
    return meta


# 替换顺序：升级程序自己和 4.0 新模块先换，主程序 agent.py 最后换。中途被杀时 agent.py 还是旧的，
# 下次启动（或下次升级）看到 logs/upgrade-in-progress 就按备份回滚；agent.py 已换好说明全部换完，只做收尾。
UPGRADE_MARKER = 'logs/upgrade-in-progress'
UPGRADE_ORDER = ('package_runtime.py',) + BUNDLED_MODULES + ('bootstrap_memory.py', 'console.py', '工作手册模板.md', 'agent.py')


def source_bundled(source):
    """升级包里 package_runtime.py 带的 BUNDLED 常量（新模块和内置包）；读不到就空串。"""
    try:
        text = (Path(source) / 'package_runtime.py').read_text(encoding='utf-8')
    except OSError:
        return ''
    m = re.search(r'^BUNDLED = "([^"\n]*)"$', text, re.M)
    return m.group(1) if m else ''


def _begin_upgrade(target, version, names, new):
    """先把要替换的旧文件备份进 logs/upgrade-in-progress.tmp，备齐后整个目录改名成 upgrade-in-progress：有这个目录就说明备份是完整的。"""
    marker = target / UPGRADE_MARKER
    temp = marker.with_name(marker.name + '.tmp')
    shutil.rmtree(temp, ignore_errors=True)
    (temp / 'backup').mkdir(parents=True)
    existed = {}
    for name in names:
        old = target / name
        existed[name] = old.is_file()
        if existed[name]:
            dest = temp / 'backup' / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(old.read_bytes())
    state = {'version': version, 'files': names, 'existed': existed, 'new': {n: _sha(new[n]) for n in names}}
    (temp / 'state.json').write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(temp, marker)
    return marker


def _rollback(target, marker):
    state = _read_json(marker / 'state.json', {})
    for name in reversed(state.get('files') or []):
        if state.get('existed', {}).get(name):
            backup = marker / 'backup' / name
            if not backup.is_file():                  # 备份是整目录改名生成的，一定完整；少了只能是上次回滚完、删备份时被打断：这个文件已经还原过
                continue
            atomic_write(target / name, backup.read_bytes())
        else:
            with contextlib.suppress(FileNotFoundError):
                (target / name).unlink()


def _recover(target, notice=True):
    """在安装锁里调用：上次升级中途被打断时收尾。返回 None（没有要收尾的）/ 'done'（其实已全部换好）/ 'rolled-back'。
    notice=True 时写回执 / 异常文件，助手启动后在提醒群告诉本人；紧接着要重新升级时不写。"""
    target = Path(target)
    marker = target / UPGRADE_MARKER
    shutil.rmtree(marker.with_name(marker.name + '.tmp'), ignore_errors=True)   # 备份没做完就被杀：旧文件一个没动，直接丢掉
    if not marker.is_dir():
        return None
    state = _read_json(marker / 'state.json', {})
    names, want = state.get('files') or [], state.get('new') or {}
    if not names:                                     # state.json 已删（上次收尾删目录时被打断）：程序文件早已处理完，只清掉残留
        shutil.rmtree(marker, ignore_errors=True)
        return None
    current = lambda n: _sha((target / n).read_bytes()) if (target / n).is_file() else None
    if names and all(current(n) == want.get(n) for n in names):
        result = 'done'
        if notice: atomic_write(target / '.update-receipt.json', json.dumps({'version': state.get('version', '')}, ensure_ascii=False).encode())
    else:
        _rollback(target, marker)
        result = 'rolled-back'
        if notice: atomic_write(target / '.update-error.json', json.dumps({'message': '上次升级中途被打断，已恢复到升级前的程序，配置和记忆没动；需要时在提醒群再回「升级」。'}, ensure_ascii=False).encode())
    shutil.rmtree(marker, ignore_errors=True)
    return result


def recover_upgrade(home):
    """助手启动时调用：发现上次升级没做完就收尾（拿不到安装锁说明另一个升级正在进行，这次不动）。"""
    home = Path(home)
    marker = home / UPGRADE_MARKER
    if not marker.exists() and not marker.with_name(marker.name + '.tmp').exists():
        return None
    try:
        with install_lock(home):
            return _recover(home)
    except ValueError:
        return None


def apply_programs(source, target):
    """在安装锁里调用。替换前先备份（logs/upgrade-in-progress），按 UPGRADE_ORDER 逐个「临时文件 + os.replace」替换，agent.py 最后；
    出错就按备份回滚，被杀则下次启动 / 下次升级回滚。首次模板使用独占创建，不覆盖个人资料；内置包按解包清单处理（见 unpack_bundled）。"""
    source=Path(source);target=Path(target);meta=validate_source(source);target.mkdir(parents=True,exist_ok=True)
    _recover(target,notice=False)
    blob=source_bundled(source)
    bundle,_=decode_bundled(blob)
    new={name:(source/name).read_bytes() for name in PROGRAMS}
    new['工作手册模板.md']=(source/'工作手册模板.md').read_bytes()
    for name in BUNDLED_MODULES:
        if name in bundle: new[name]=bundle[name].encode('utf-8')
    names=[n for n in UPGRADE_ORDER if n in new]
    marker=_begin_upgrade(target,meta['version'],names,new)
    try:
        for name in names:
            if name=='agent.py':
                if blob: unpack_bundled(target,blob)       # 内置包在 agent.py 之前放好
                for tpl,dest in TEMPLATES.items():
                    try:
                        with (target/dest).open('xb') as f: f.write((source/tpl).read_bytes())
                    except FileExistsError: pass
            atomic_write(target/name,new[name])
    except Exception:
        _rollback(target,marker)
        shutil.rmtree(marker,ignore_errors=True)
        raise
    shutil.rmtree(marker,ignore_errors=True)
    return meta['version']


def read_manifest(url, context=None):
    parts=urllib.parse.urlsplit(url)
    if parts.scheme not in ('http','https') or parts.username or parts.password:
        raise ValueError('升级地址必须是 HTTP(S) 清单地址。')
    # 老配置保留原值；兼容原来的 version.json 和公开版源码检查地址。
    if parts.path.endswith('/version.json'):
        url=urllib.parse.urlunsplit(parts._replace(path=parts.path[:-12]+'files/latest.json'))
    elif parts.netloc=='raw.githubusercontent.com' and parts.path.endswith('/agent.py'):
        url='https://lvan826199.github.io/dingtalk-group-assistant/files/latest.json'
    with urllib.request.urlopen(url,timeout=30,context=context) as r:
        raw=r.read(65537)
    if len(raw)>65536: raise ValueError('升级清单过大。')
    data=json.loads(raw)
    if not re.fullmatch(r'v\d+(?:\.\d+)+',data.get('version','')): raise ValueError('升级清单版本无效。')
    name=data.get(platform_name(),'')
    if not name or '/' in name or '\\' in name or name in ('.','..'):
        raise ValueError('升级清单缺少本系统安装包。')
    digest=data.get('sha256',{}).get(name,'')
    if not re.fullmatch('[0-9a-fA-F]{64}',digest): raise ValueError('升级清单缺少有效 SHA-256。')
    return data, urllib.parse.urljoin(url,urllib.parse.quote(name))


def extract_verified(archive, digest, output):
    """校验在解压前完成；拒绝路径穿越、链接、非预期文件及解压炸弹。"""
    archive=Path(archive);output=Path(output)
    if hashlib.sha256(archive.read_bytes()).hexdigest().lower()!=digest.lower():
        raise ValueError('SHA-256 校验不一致，拒绝升级，旧版未改动。')
    members=[]
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            for i in z.infolist():
                if i.is_dir(): continue
                if stat.S_ISLNK(i.external_attr>>16): raise ValueError('安装包包含链接。')
                members.append((i.filename,i.file_size,lambda i=i:z.read(i)))
            _extract_members(members,output)
    else:
        with tarfile.open(archive,'r:gz') as z:
            for i in z.getmembers():
                if i.isdir(): continue
                if not i.isfile(): raise ValueError('安装包包含非普通文件。')
                members.append((i.name,i.size,lambda i=i:z.extractfile(i).read()))
            _extract_members(members,output)
    return validate_source(output)


def _extract_members(members, output):
    names=[n for n,_,_ in members]
    if len(names)!=len(set(names)) or any(n not in ALLOWED for n in names) or sum(s for _,s,_ in members)>20000000:
        raise ValueError('安装包文件清单不正确。')
    output.mkdir(parents=True,exist_ok=True)
    for name,_,read in members:
        p=output/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(read())


def download_stage(manifest, url, target, context=None):
    root=Path(target)/'logs';root.mkdir(parents=True,exist_ok=True)
    stage=Path(tempfile.mkdtemp(prefix='.upgrade-',dir=root))
    try:
        archive=stage/'download'
        with urllib.request.urlopen(url,timeout=60,context=context) as r, archive.open('wb') as f:
            size=0
            while True:
                block=r.read(65536)
                if not block: break
                size+=len(block)
                if size>20000000: raise ValueError('安装包过大。')
                f.write(block)
        meta=extract_verified(archive,manifest['sha256'][manifest[platform_name()]],stage/'files')
        if meta['version']!=manifest['version']: raise ValueError('安装包版本与清单不一致。')
        archive.unlink();return stage
    except Exception:
        shutil.rmtree(stage);raise


def discard_stage(stage, target):
    """删掉一个升级临时目录（logs/.upgrade-*）；不是这个格式的路径一概不删。"""
    stage = Path(stage)
    if stage.name.startswith('.upgrade-') and stage.parent.resolve() == (Path(target) / 'logs').resolve():
        shutil.rmtree(stage, ignore_errors=True)


def cleanup_upgrade_temp(home, max_age=86400):
    """清掉超过 max_age 秒的升级临时目录（logs/.upgrade-*，上次升级失败、被杀或锁被占留下的）。
    刚建的不动：辅助进程可能还在等旧后台退出（最长 15 分钟）。返回删掉的个数。"""
    logs = Path(home) / 'logs'
    removed = 0
    if not logs.is_dir():
        return 0
    now = time.time()
    for p in logs.glob('.upgrade-*'):
        try:
            if p.is_dir() and now - p.stat().st_mtime > max_age:
                shutil.rmtree(p, ignore_errors=True); removed += 1
        except OSError:
            continue
    return removed


def alive(pid):
    if os.name=='nt':
        k=ctypes.windll.kernel32;k.OpenProcess.restype=ctypes.c_void_p
        handle=k.OpenProcess(0x100000,False,pid)
        if not handle: return False
        try: return k.WaitForSingleObject(ctypes.c_void_p(handle),0)==258
        finally: k.CloseHandle(ctypes.c_void_p(handle))
    try: os.kill(pid,0)
    except ProcessLookupError: return False
    return not _zombie(pid)


def _zombie(pid):
    """POSIX：进程已退出但还没被回收（僵尸）也算已退出，不让辅助进程白等。读不出来按活着处理。"""
    try:
        stat=Path(f'/proc/{pid}/stat').read_text()
        return stat.rsplit(')',1)[1].split()[0]=='Z'
    except (OSError,IndexError):
        pass
    try:
        r=subprocess.run(['ps','-o','stat=','-p',str(pid)],capture_output=True,text=True,timeout=5)
        return r.returncode==0 and r.stdout.strip().startswith('Z')
    except (OSError,subprocess.SubprocessError):
        return False


def _default_sigterm():
    signal.signal(signal.SIGTERM,signal.SIG_DFL)


def restart(target, python):
    root=Path(target)
    if sys.platform=='darwin' and (Path.home()/'Library/LaunchAgents/com.group-assistant.agent.plist').exists():
        args=['launchctl','kickstart',f'gui/{os.getuid()}/com.group-assistant.agent']
    elif sys.platform.startswith('linux') and (Path.home()/'.config/systemd/user/group-assistant.service').exists():
        args=['systemctl','--user','--no-block','restart','group-assistant.service']   # 不加 --no-block 实测会卡到 90 秒超时
    elif os.name=='nt':
        query=subprocess.run(['schtasks','/Query','/TN','QA-群消息助手'],capture_output=True)
        args=['schtasks','/Run','/TN','QA-群消息助手'] if query.returncode==0 else None
    else: args=None
    if args:
        try: ok=subprocess.run(args,capture_output=True).returncode==0
        except OSError: ok=False
        if ok: return
    # 没有服务管理器，或它起不来（如 macOS 有 plist 但服务没加载）：直接起后台，别让助手停着没人拉
    options={'creationflags':0x08000000} if os.name=='nt' else {'start_new_session':True,'preexec_fn':_default_sigterm}   # 新后台别继承忽略 SIGTERM
    try:
        with (root/'logs/后台.log').open('ab') as log:
            subprocess.Popen([python,str(root/'agent.py')],cwd=root,stdout=log,stderr=log,**options)
    except OSError:
        raise ValueError('重新启动后台失败：请把最新的部署文档交给 AI 按「覆盖升级」处理，或在提醒群回「升级」。') from None


def finish_upgrade(stage, target, parent, python):
    stage=Path(stage);target=Path(target)
    for _ in range(900):
        if not alive(parent): break
        time.sleep(1)
    else: raise ValueError('旧后台未结束，未替换程序，请稍后重试。')
    with install_lock(target):
        version=apply_programs(stage/'files',target)
        atomic_write(target/'.update-receipt.json',json.dumps({'version':version},ensure_ascii=False).encode())
    restart(target,python)
    discard_stage(stage,target)


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--finish',required=True);p.add_argument('--target',required=True);p.add_argument('--parent',type=int,required=True);p.add_argument('--python',required=True)
    args=p.parse_args()
    try: finish_upgrade(args.finish,args.target,args.parent,args.python)
    except Exception as ex:
        discard_stage(args.finish,args.target)   # 失败 / 安装锁被占：下载的临时目录不再有用
        # 不回显 URL / 配置 / 子进程输出，避免泄露个人资料。
        atomic_write(Path(args.target)/'.update-error.json',json.dumps({'message':str(ex) if isinstance(ex,ValueError) else '程序替换或重新启动失败：请把最新的部署文档交给 AI 按「覆盖升级」处理，或在提醒群回「升级」。'},ensure_ascii=False).encode())
        try: restart(args.target,args.python)
        except Exception: pass
        raise SystemExit(1)
