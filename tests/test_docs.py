"""发布文档保留字符串里的 Markdown 围栏，不截断程序，也不碰部署路径。"""
import importlib.util
import os
import pytest
from pathlib import Path


def test_render_preserves_embedded_backticks_and_json_boundary(tmp_path):
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location('docs_builder_test', root / 'build_docs.py')
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    template = tmp_path / 'template.md'
    template.write_text('版本：v1.0\n### agent\n```python\nold = True\n```\n### roles\n```json\n{\n}```\n### after\n保留\n', encoding='utf-8')
    source = {'agent.py': 'value = "```markdown\\n内容\\n```"', 'roles.json': '{}'}
    target = tmp_path / 'result.md'
    builder.render_doc(template, target, source, 'v3.1.2', {'agent.py': '### agent', 'roles.json': '### roles'})
    text = target.read_text(encoding='utf-8')
    assert source['agent.py'] + '\n```' in text
    assert '```json\n{}\n```' in text
    assert '### after\n保留' in text and '版本：v3.1\n' in text  # 文档只写大版本（11-24）
    assert template.read_text(encoding='utf-8').startswith('版本：v1.0')


def _builder():
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location('docs_builder_4', root / 'build_docs.py')
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return root, m


def test_doc_embeds_4_0_modules_and_packages(tmp_path):
    """部署文档要自给自足：projects.py、package_tools.py、packages/roles/*、packages/project-template/* 每个都按相对路径嵌进去；部门项目资料不嵌。"""
    root, b = _builder()
    src = b.source_files()
    expected = ['projects.py', 'package_tools.py'] + [f'packages/{d}/{f.name}' for d in ('roles', 'project-template') for f in sorted((root / 'packages' / d).iterdir()) if f.is_file()]
    assert len(expected) >= 12 and set(expected) <= set(src)
    out = tmp_path / 'doc.md'
    b.render_doc(root / 'docs' / '分享-可直接部署并运行AI监控钉钉群并自动处理.md', out, src, 'v4.0')
    text = out.read_text(encoding='utf-8')
    for n in expected:
        assert f'`{n}`' in text, n
        assert src[n].rstrip() in text, n                       # 全文原样在文档里
    assert not any(n.startswith('packages/') and n.split('/')[1] not in ('roles', 'project-template') for n in src)
    assert 'project-example' not in text and 'packages/project-example' not in text
    assert '项目资料不在本文件里' in text and '高级：同事发给我一个项目资料文件夹' in text and '选群时默认归在「个人」下' in text


def test_committed_doc_is_current(tmp_path):
    """仓库里的文档要和源码同步（改了源码忘了重新运行 build_docs.py --docs-only 就会红）。"""
    root, b = _builder()
    tpl = root / 'docs' / '分享-可直接部署并运行AI监控钉钉群并自动处理.md'
    out = tmp_path / 'doc.md'
    import re
    version = re.search(r'VERSION = "([^"]+)"', (root / 'agent.py').read_text(encoding='utf-8')).group(1)   # 和 build_docs.py main() 一样取 agent.py 的版本
    b.render_doc(tpl, out, b.source_files(), version)
    assert out.read_text(encoding='utf-8') == tpl.read_text(encoding='utf-8')


def _load_export(monkeypatch, tmp_path):
    import sys
    root = Path(__file__).resolve().parents[1]
    if not (root / 'tools' / 'export_public.py').is_file():
        pytest.skip('公开仓库里没有导出脚本')
    monkeypatch.setattr(sys, 'argv', ['x', str(tmp_path / 'nowhere')])
    spec = importlib.util.spec_from_file_location('export_public_t2', root / 'tools' / 'export_public.py')
    ep = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ep)
    return root, ep


def _hits(ep, f, s):
    import re
    s = ep.scrub(f, s)
    return [(f, k, m.group(0)) for k, p in ep.BAD.items() for m in re.finditer(p, s)]


def test_doc_passes_public_export_scan(tmp_path, monkeypatch):
    """按 tools/export_public.py 的替换规则和敏感词表扫一遍文档，必须 0 处（只读，不写任何公开仓库）。"""
    root, ep = _load_export(monkeypatch, tmp_path)
    f = 'docs/' + ep.DOC
    assert _hits(ep, f, (root / f).read_text(encoding='utf-8')) == []


def test_export_scan_catches_internal_project_names(tmp_path, monkeypatch):
    """项目名不分大小写：project-example、REQ 单号、project-app 都要替换掉，扫描也认得出漏网的（12-02 终审）。"""
    import re
    root, ep = _load_export(monkeypatch, tmp_path)
    assert 'REQ' not in ep.scrub('x.py', "'project-example' REQ-845 REQ-1999-092 project-app REQ").lower()
    for leak in ('project-example', 'REQ', 'REQ-1', 'packages/REQ'):
        assert re.search(ep.BAD['项目名'], leak), leak


def test_public_export_includes_40_files_and_excludes_project_packages(tmp_path, monkeypatch):
    root, ep = _load_export(monkeypatch, tmp_path)
    files = set(ep.FILES)
    for f in ('projects.py', 'package_tools.py', 'session_tool.py', 'package_runtime.py',
              'tests/test_projects.py', 'tests/test_session_tool.py'):
        assert f in files, f
    for d in ('roles', 'project-template'):
        names = sorted(n for n in os.listdir(root / 'packages' / d) if not n.startswith('.') and (root / 'packages' / d / n).is_file())
        assert names
        for n in names:
            assert f'packages/{d}/{n}' in files, n
    assert not any(f.startswith('packages/') and not f.startswith(('packages/roles/', 'packages/project-template/')) for f in files)
    assert not any('project-example' in f for f in files)
    assert 'tests/test_packages.py' not in files           # 依赖 project-example，不公开
    assert len(files) == len(set(files))
    for f in files:
        assert (root / f).is_file(), f


def test_public_export_new_files_pass_scan(tmp_path, monkeypatch):
    """4.0 新增文件按导出脚本同样的替换后再扫敏感词，必须 0 处。"""
    import re
    root, ep = _load_export(monkeypatch, tmp_path)
    new = [f for f in ep.FILES if f.startswith(('packages/', 'projects.py', 'package_tools.py', 'session_tool.py', 'tests/test_projects.py', 'tests/test_session_tool.py'))]
    assert new
    hits = []
    for f in new:
        hits += _hits(ep, f, (root / f).read_text(encoding='utf-8'))
    assert hits == []


def test_embedded_files_match_repo_byte_for_byte():
    """部署文档里内嵌的 4.0 新增文件和仓库里的逐字一致（差一个结尾空行也会让文档安装的用户下次升级被当成「改过」，12-02 终审 8c）。"""
    import re
    root = Path(__file__).resolve().parents[1]
    doc = (root / 'docs' / '分享-可直接部署并运行AI监控钉钉群并自动处理.md').read_text(encoding='utf-8')
    found = 0
    for m in re.finditer(r'#### 3\.8\.\d+ `([^`]+)`\n\n[^\n]*\n\n(`{3,4})\w*\n(.*?)\n\2\n', doc, re.S):
        found += 1
        assert m.group(3) + '\n' == (root / m.group(1)).read_text(encoding='utf-8'), m.group(1)
    assert found >= 10
