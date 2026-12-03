"""步骤 1、2、3 落盘保护：只使用临时产物与本地输入。"""
import importlib.util
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

PIPELINE = Path(__file__).resolve().parents[1] / "pipeline"


@pytest.fixture
def project(tmp_path):
    """复制实际脚本，隔离 .env、配置和全部产物。"""
    scripts = tmp_path / "pipeline"
    scripts.mkdir()
    for name in ("_common.py", "1_fetch_episodes.py", "2_submit_transcribe.py", "3_fetch_calibrated.py"):
        shutil.copyfile(PIPELINE / name, scripts / name)
    config = tmp_path / "config"
    config.mkdir()
    (config / "stub.json").write_text('{"key": "stub", "xyz_pid": "fixture"}', encoding="utf-8")
    data = tmp_path / "data" / "stub"
    (data / "episodes").mkdir(parents=True)
    return tmp_path, data


@pytest.fixture
def public_page():
    """在回环地址提供一集公开页，并记录实际请求路径。"""
    requests = []
    episode = {"eid": "new", "title": "VOL.999 新集", "pubDate": "2026-01-01", "pid": "fixture"}
    body = ('<script id="__NEXT_DATA__" type="application/json">'
            + json.dumps({"props": {"episodes": [episode]}}) + '</script>').encode()

    class Handler(BaseHTTPRequestHandler):
        """仅提供测试用公开页。"""

        def do_GET(self):
            """返回公开页并记录请求。"""
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/podcast/fixture", requests
        finally:
            server.shutdown()
            thread.join()


def run_public(root, page):
    """执行原样脚本的 CLI，只在子进程将公开页 GET 改指本地。"""
    (root / "sitecustomize.py").write_text(
        'import os, requests\n'
        'get = requests.get\n'
        'def local_page(url, **kwargs):\n'
        '    """将公开页请求送到测试服务器。"""\n'
        '    assert url == "https://www.xiaoyuzhoufm.com/podcast/fixture"\n'
        '    return get(os.environ["PODCAST_PAGE"], **kwargs)\n'
        'requests.get = local_page\n',
        encoding="utf-8",
    )
    url, paths = page
    result = subprocess.run(
        [sys.executable, "pipeline/1_fetch_episodes.py", "--public"], cwd=root,
        env={"PYTHONPATH": str(root), "PODCAST": "stub", "PODCAST_PAGE": url},
        capture_output=True, text=True, timeout=10,
    )
    assert paths == ["/podcast/fixture"], result.stdout + result.stderr
    return result


@pytest.mark.parametrize("damaged", [b'[{"eid":"old"},', b'[\xff]'], ids=["truncated-json", "bad-utf8"])
def test_public_preserves_damaged_episodes(project, public_page, damaged):
    """已取到新集时，读坏节目单也必须退出，并保持落盘字节不变。"""
    root, data = project
    target = data / "episodes" / "episodes.json"
    target.write_bytes(damaged)
    result = run_public(root, public_page)
    assert target.read_bytes() == damaged
    assert result.returncode != 0
    assert str(target) in result.stderr
    assert {p for p in data.rglob("*") if p.is_file()} == {target}


def test_public_creates_missing_episodes(project, public_page):
    """首次运行没有节目单仍可创建，发布真实页面中的一集。"""
    root, data = project
    target = data / "episodes" / "episodes.json"
    result = run_public(root, public_page)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(target.read_bytes()) == [{
        "eid": "new", "title": "VOL.999 新集", "pubDate": "2026-01-01", "description": "",
        "duration": None, "isPrivateMedia": False, "audio_url": "",
        "episode_url": "https://www.xiaoyuzhoufm.com/episode/new",
        "playCount": None, "commentCount": None,
    }]


@pytest.fixture
def isolated_scripts(project, monkeypatch):
    """在进程内运行脚本时，同样从临时项目加载共享模块。"""
    root, data = project
    spec = importlib.util.spec_from_file_location("_common", root / "pipeline" / "_common.py")
    common = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(common)
    monkeypatch.setitem(sys.modules, "_common", common)
    monkeypatch.setenv("PODCAST", "stub")
    return root / "pipeline", data


def test_submit_state_does_not_reuse_fixed_temp(isolated_scripts):
    """状态写入发布正确的 UTF-8 字节，不抢占旧实现的固定临时路径。"""
    scripts, data = isolated_scripts
    step = runpy.run_path(str(scripts / "2_submit_transcribe.py"))
    target = data / "state" / "submit_state.json"
    stale = target.with_suffix(".json.tmp")
    stale.write_bytes(b"another write")
    step["save_state"]({"fixture": {"title": "新集"}})
    assert target.read_bytes() == '{\n  "fixture": {\n    "title": "新集"\n  }\n}'.encode()
    assert stale.read_bytes() == b"another write"
    assert set(target.parent.iterdir()) == {target, stale}


@pytest.mark.parametrize("sync_fails", [True, False], ids=["sync-fails", "sync-ok"])
def test_transcript_publishes_only_after_fsync(isolated_scripts, monkeypatch, sync_fails):
    """同步时仍可读旧稿，成功后先发布新稿再发布其来源，失败清理临时文件。"""
    scripts, data = isolated_scripts
    monkeypatch.setenv("VIEW_API_BASE", "http://127.0.0.1")
    (data / "episodes" / "view_urls.json").write_text(
        '[{"eid": "ep-1", "title": "VOL.1 demo", "view_url": "http://127.0.0.1/view/new"}]',
        encoding="utf-8",
    )
    target = data / "transcripts" / "001_demo.txt"
    meta = target.with_name(".transcript_meta.json")
    expected_meta = (
        b'{\n  "001_demo.txt": {\n    "eid": "ep-1",\n    "title": "VOL.1 demo",\n'
        b'    "view_url": "http://127.0.0.1/view/new"\n  }\n}'
    )
    target.parent.mkdir()
    old, new = "旧稿\n".encode(), "已校对新稿\n".encode()
    target.write_bytes(old)
    response = io.BytesIO(new)
    response.status = 200
    response.headers = {"Content-Type": "text/plain"}
    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: response)

    error = OSError("injected fsync failure")
    sync = os.fsync
    sync_calls = []

    def observe_sync(fd):
        """检查两份产物同步前的实际字节和发布顺序。"""
        staged, = set(target.parent.iterdir()) - {target}
        assert os.path.samestat(os.fstat(fd), staged.stat())
        assert not meta.exists()
        payload = staged.read_bytes()
        if not sync_calls:
            assert payload == new
            assert target.read_bytes() == old
        else:
            assert payload == expected_meta
            assert target.read_bytes() == new
        sync_calls.append(payload)
        if sync_fails:
            raise error
        sync(fd)

    monkeypatch.setattr(os, "fsync", observe_sync)
    script = scripts / "3_fetch_calibrated.py"
    monkeypatch.setattr(sys, "argv", [str(script), "--force"])
    if sync_fails:
        with pytest.raises(OSError) as raised:
            runpy.run_path(str(script), run_name="__main__")
        assert raised.value is error
        assert sync_calls == [new]
        assert target.read_bytes() == old
        assert set(target.parent.iterdir()) == {target}
    else:
        runpy.run_path(str(script), run_name="__main__")
        assert sync_calls == [new, expected_meta]
        assert target.read_bytes() == new
        assert meta.read_bytes() == expected_meta
        assert set(target.parent.iterdir()) == {target, meta}
