"""安装包及升级验证：隔离个人目录，不使用真实账号和服务。"""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sys
import zipfile

import pytest

ROOT=Path(__file__).resolve().parents[1]


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path);mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod);return mod


packages=load('package_builder_tests',ROOT/'tools/build_package.py')
runtime=load('package_runtime_tests',ROOT/'package_runtime.py')


@pytest.fixture
def built(tmp_path):
    out=tmp_path/'dist';manifest=packages.build(out)
    return out,manifest


def test_upgrade_bundle_has_programs_and_templates_only(built,tmp_path):
    out,m=built
    assert json.loads((out/'latest.json').read_text(encoding="utf-8"))==m
    for platform in ('windows','macos','linux'):
        archive=out/m[platform]
        assert hashlib.sha256(archive.read_bytes()).hexdigest()==m['sha256'][archive.name]
        extracted=tmp_path/platform
        assert runtime.extract_verified(archive,m['sha256'][archive.name],extracted)['version']==m['version']
        assert all((extracted/n).is_file() for n in runtime.PROGRAMS)
        assert not any((extracted/n).exists() for n in ('install.cmd','install.ps1','install.sh','install.py'))   # 11-23 去掉安装包，只留升级包
        assert '## 通用' in (extracted/'工作手册模板.md').read_text(encoding='utf-8')
        assert '## 按角色' not in (extracted/'工作手册模板.md').read_text(encoding='utf-8')
        assert not (extracted/'config.json').exists()


def test_upgrade_preserves_all_personal_files(built,tmp_path):
    out,m=built;src=tmp_path/'src';root=tmp_path/'install'
    runtime.extract_verified(out/m['windows'],m['sha256'][m['windows']],src)
    saved={}
    for name in ('config.json','memory/角色.md','drafts/one.json','工作手册.md','角色职责库.json','audit/发出留痕.jsonl','logs/状态.log'):
        p=root/name;p.parent.mkdir(parents=True,exist_ok=True);saved[name]=('个人资料：'+name).encode();p.write_bytes(saved[name])
    (root/'agent.py').write_text('OLD', encoding="utf-8")
    runtime.apply_programs(src,root)
    assert (root/'agent.py').read_bytes()==(ROOT/'agent.py').read_bytes()
    for name,data in saved.items(): assert (root/name).read_bytes()==data
    assert not (root/'install.sh').exists()  # 不用安装器覆盖日常运行文件


def test_first_install_creates_templates_once(built,tmp_path):
    out,m=built;src=tmp_path/'source';root=tmp_path/'app'
    runtime.extract_verified(out/m['windows'],m['sha256'][m['windows']],src)
    runtime.apply_programs(src,root)
    assert (root/'工作手册.md').read_bytes()==(src/'工作手册模板.md').read_bytes()
    (root/'工作手册.md').write_text('本人修改',encoding='utf-8')
    runtime.apply_programs(src,root)
    assert (root/'工作手册.md').read_text(encoding='utf-8')=='本人修改'


def test_bad_sha_rejects_before_extracting(built,tmp_path):
    out,m=built;dest=tmp_path/'unpack'
    with pytest.raises(ValueError,match='SHA-256'):
        runtime.extract_verified(out/m['windows'],'0'*64,dest)
    assert not dest.exists()


def test_archive_cannot_write_outside_program_list(tmp_path):
    p=tmp_path/'bad.zip'
    with zipfile.ZipFile(p,'w') as z:z.writestr('../config.json','overwrite')
    with pytest.raises(ValueError,match='清单'):
        runtime.extract_verified(p,hashlib.sha256(p.read_bytes()).hexdigest(),tmp_path/'out')
    assert not (tmp_path/'config.json').exists()


def test_program_replace_failure_rolls_back(built,tmp_path,monkeypatch):
    out,m=built;src=tmp_path/'source';root=tmp_path/'app';root.mkdir()
    runtime.extract_verified(out/m['windows'],m['sha256'][m['windows']],src)
    for n in runtime.PROGRAMS:(root/n).write_text('OLD:'+n, encoding="utf-8")
    real=runtime.atomic_write
    def fail(path,data,*args):
        if Path(path).name=='console.py' and data!=(b'OLD:console.py'):raise OSError('disk full')
        real(path,data,*args)
    monkeypatch.setattr(runtime,'atomic_write',fail)
    with pytest.raises(OSError):runtime.apply_programs(src,root)
    for n in runtime.PROGRAMS:assert (root/n).read_text(encoding="utf-8")=='OLD:'+n


def test_rebuild_only_keeps_latest_package(built,tmp_path):
    out,m=built
    old=out/'群消息助手-v0.1-windows.zip';old.write_bytes(b'old')
    (out/'doc0.md').write_text('guide', encoding="utf-8")
    packages.build(out)
    assert not old.exists() and (out/'doc0.md').read_text(encoding="utf-8")=='guide'


def test_manifest_resolves_legacy_url_without_editing_config(monkeypatch):
    name='assistant.zip';data={'version':'v9.0','windows':name,'macos':name,'linux':name,'sha256':{name:'a'*64}}
    urls=[]
    class Response(io.BytesIO):pass
    monkeypatch.setattr(runtime.urllib.request,'urlopen',lambda u,**kw:urls.append(u) or Response(json.dumps(data).encode()))
    m,url=runtime.read_manifest('http://10.0.0.1:8090/version.json')
    assert urls==['http://10.0.0.1:8090/files/latest.json']
    assert url=='http://10.0.0.1:8090/files/assistant.zip'
    assert m==data


def test_upgrade_is_only_triggered_by_owner_in_notify_group(make_agent,monkeypatch):
    a,_,_=make_agent({'groups':{'cidG':'测试群'}})
    called=[];monkeypatch.setattr(a,'perform_update',lambda:called.append(True))
    import threading
    class Immediate:
        def __init__(self,target,**kw):self.target=target
        def start(self):self.target()
    monkeypatch.setattr(a.threading,'Thread',Immediate)
    a.relevant({'sender':'别人','conversation_id':'cidN','content':'升级','message_id':'other'})
    a.relevant({'sender':'本人','conversation_id':'cidG','content':'升级','message_id':'ownelsewhere'})
    assert not called
    a.relevant({'sender':'本人','conversation_id':'cidN','content':'升级','message_id':'own'})
    assert called==[True]


def test_failed_update_keeps_current_program(make_agent,monkeypatch):
    a,notes,_=make_agent()
    before=Path(a.HOME,'agent.py').read_bytes()
    import package_runtime
    monkeypatch.setattr(package_runtime,'read_manifest',lambda *x:({'version':'v99.0'},'http://10.0.0.1/package.zip'))
    monkeypatch.setattr(package_runtime,'download_stage',lambda *x:(_ for _ in ()).throw(ValueError('SHA-256')))
    a.perform_update()
    assert not a.UPDATE_EXIT.is_set() and Path(a.HOME,'agent.py').read_bytes()==before
    assert any('升级未完成' in title for title,_ in notes)


def test_update_receipt_not_deleted_until_notified(make_agent):
    a,notes,_=make_agent();p=Path(a.HOME,'.update-receipt.json')
    import sys; sys.path.insert(0, str(ROOT / 'tools')); import build_package
    p.write_text(json.dumps({'version':build_package.wire_version(a.VERSION)}), encoding="utf-8")   # 回执里是升级包的版本（日期编成第三段）
    a.notify=lambda *x:False;a.update_receipt();assert p.exists()
    a.notify=lambda *x:notes.append(x) or True;a.update_receipt()
    assert not p.exists() and notes[-1][0]=='已升级到 '+a.ver_label(a.VERSION)




def test_install_lock_prevents_two_writers(tmp_path):
    with runtime.install_lock(tmp_path):
        with pytest.raises(ValueError,match='另一个'):
            with runtime.install_lock(tmp_path):pass


def test_upgrade_waits_for_finished_worker_and_preserves_unstarted_batch(make_agent):
    a,_,_=make_agent();batch=[{'sender':'同事','conversation_id':'cidG','message_id':'batch1','content':'@本人 看看'}]
    running=[True]
    a.in_window=lambda:running[0]
    def handle(b):
        assert a.BUSY['n']==1
        running[0]=False
        return 'done'
    a.handle=handle;a.READY.put(batch);a.worker()
    assert a.BUSY['n']==0 and a.ACTIVE['n']==0
    a.UPDATE_EXIT.set();a.READY.put(batch);running[0]=True;a.worker()
    assert a.READY.get_nowait()==batch




def test_coordination_path_is_generic_and_preserves_existing(tmp_path):
    coordination_root = runtime.coordination_root
    assert coordination_root(tmp_path, {}) == str(tmp_path / 'project-coordination')
    assert coordination_root(tmp_path, {'coordination_path': str(tmp_path / 'chosen')}) == str(tmp_path / 'chosen')
    legacy = tmp_path / 'legacy-project' / 'registry'
    legacy.mkdir(parents=True)
    (legacy / 'identities.json').write_text('{}', encoding="utf-8")
    assert coordination_root(tmp_path, {}) == str(legacy.parent)
    another = tmp_path / 'another' / 'registry'
    another.mkdir(parents=True)
    (another / 'identities.json').write_text('{}', encoding="utf-8")
    assert coordination_root(tmp_path, {}) == str(tmp_path / 'project-coordination')


def agent_wire(version):
    import sys; sys.path.insert(0, str(ROOT / 'tools')); import build_package
    return build_package.wire_version(version)


def test_35_install_upgrades_to_40_with_its_own_updater(built, tmp_path):
    """已经装好的 3.5 回「升级」时，跑的是 3.5 自己那份升级程序（tests/fixtures/package_runtime_35.py）：
    只认 4 个程序文件，包里多一个文件就拒绝。4.0 新增的模块和内置包必须能跟着这 4 个文件过去，升级后能正常启动。"""
    import subprocess
    out, m = built
    old = load('package_runtime_35', ROOT / 'tests/fixtures/package_runtime_35.py')
    src, root, home = tmp_path / 'src', tmp_path / 'install', tmp_path / 'home'
    assert old.extract_verified(out / m['macos'], m['sha256'][m['macos']], src)['version'] == m['version']   # 3.5 的校验认这个包
    saved = {}
    for name in ('memory/角色.md', 'drafts/one.json', '工作手册.md', '角色职责库.json', 'logs/状态.log'):
        p = root / name; p.parent.mkdir(parents=True, exist_ok=True); saved[name] = ('# 个人资料：' + name).encode(); p.write_bytes(saved[name])
    for name in old.PROGRAMS:
        (root / name).write_text('OLD', encoding='utf-8')
    (home / '.qa-agent').mkdir(parents=True)
    cfg35 = {"my_name": "本人", "project": "甲项目", "groups": {"cidA": "测试群"}, "readonly_groups": {"cidB": "协调群"}, "notify_group": "cidN", "scope_confirmed": True}
    (home / '.qa-agent' / 'config.json').write_text(json.dumps(cfg35, ensure_ascii=False), encoding='utf-8')
    old.apply_programs(src, root)                                           # 3.5 的升级程序把 4 个程序换掉
    assert not (root / 'projects.py').exists()                              # 它不会多放别的文件
    env = {**os.environ, 'HOME': str(home), 'USERPROFILE': str(home), 'PYTHONIOENCODING': 'utf-8'}
    env.pop('QA_AGENT_CONFIG_DIR', None)
    code = "import agent, console, json; agent.persist_migration(); print(json.dumps([agent.VERSION, sorted(agent.CFG['projects']), agent.CFG['projects']['default']['groups'], len(console.PT.list_role_packages()), [p['id'] for p in console.PT.list_project_packages()]]))"
    r = subprocess.run([sys.executable, '-c', code], cwd=root, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-800:]
    version, pids, groups, families, pkgs = json.loads(r.stdout.strip().splitlines()[-1])
    assert agent_wire(version) == m['version'] and pids == ['default'] and groups == ['cidA', 'cidB']
    assert families >= 5 and 'project-example' not in pkgs                     # 岗位包跟过去了；部门项目资料不随升级包（另发）
    assert (root / 'projects.py').is_file() and (root / 'package_tools.py').is_file() and (root / 'packages/project-template/工作手册.md').is_file()
    for name, data in saved.items():
        assert (root / name).read_bytes() == data                           # 个人资料一个字没动
    disk = json.loads((home / '.qa-agent' / 'config.json').read_text(encoding='utf-8'))
    assert disk['groups'] == cfg35['groups'] and disk['projects']['default']['name'] == "甲项目"
    assert json.loads((home / '.qa-agent' / 'config.json.bak-before-4.0').read_text(encoding='utf-8')) == cfg35


def test_source_tree_has_nothing_bundled_and_unpack_only_writes_program_files(tmp_path):
    import base64, zlib
    assert runtime.BUNDLED == "" and runtime.unpack_bundled(tmp_path) == []
    blob = {"projects.py": "X = 1\n", "packages/roles/a.json": "{}", "config.json": "{}", "../evil.py": "", "memory/角色.md": "x", "projects/p1/工作手册.md": "x"}
    runtime.BUNDLED = base64.b64encode(zlib.compress(json.dumps(blob).encode())).decode()
    try:
        assert sorted(runtime.unpack_bundled(tmp_path)) == ["packages/roles/a.json", "projects.py"]   # 配置、记忆、各项目目录都不碰
        assert runtime.unpack_bundled(tmp_path) == []                                                 # 内容没变不重写
    finally:
        runtime.BUNDLED = ""
    assert not (tmp_path / 'config.json').exists() and not (tmp_path.parent / 'evil.py').exists()
