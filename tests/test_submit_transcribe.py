"""步骤 2 的重启与发布契约：真实 CLI、落盘字节和回环 HTTP。"""
import importlib.util
import json
import os
import runpy
import shutil
import subprocess
import sys
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

PIPELINE = Path(__file__).resolve().parents[1] / "pipeline"
SCRIPT = "2_submit_transcribe.py"
POST = "/api/transcribe"


def episode(eid, day=1):
    return {"eid": eid, "title": f"节目 {eid}", "pubDate": f"2026-01-{day:02}",
            "episode_url": f"https://www.xiaoyuzhoufm.com/episode/{eid}"}


def task_record(eid, tid, attempts=1, day=1):
    ep = episode(eid, day)
    del ep["episode_url"]
    return {**ep, "status": "inflight", "task_id": tid, "view_token": f"view-{tid}",
            "attempts": attempts}


def accepted(tid):
    return 200, {"code": 202, "data": {"task_id": tid, "view_token": f"view-{tid}"}}


def status(value):
    return 200, {"data": {"status": value}}


@pytest.fixture
def project(tmp_path):
    scripts = tmp_path / "pipeline"
    scripts.mkdir()
    for name in ("_common.py", SCRIPT):
        shutil.copyfile(PIPELINE / name, scripts / name)
    config = tmp_path / "config"
    config.mkdir()
    (config / "stub.json").write_text('{"key": "stub"}', encoding="utf-8")
    data = tmp_path / "data" / "stub"
    (data / "episodes").mkdir(parents=True)
    (data / "state").mkdir()
    return tmp_path, data


def cli(project, base=None, **settings):
    root, _ = project
    env = {"PODCAST": "stub", "POLL_INTERVAL": "0.01", "CONCURRENCY": "1"}
    if base is not None:
        env.update(TRANSCRIBE_API_BASE=base, TRANSCRIBE_TOKEN="test-token")
    return {"args": [sys.executable, str(root / "pipeline" / SCRIPT)], "cwd": root,
            "env": {**env, **settings}, "text": True}


@pytest.fixture
def api(project):
    _, data = project
    state = data / "state" / "submit_state.json"
    replies = deque()
    requests = []
    polled = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def respond(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            requests.append((self.command, self.path, self.headers.get("Authorization"), body,
                             state.read_bytes() if state.exists() else None))
            if not replies:
                self.send_error(500, "unexpected request")
                return
            reply = replies.popleft()
            if reply is not None:
                code, payload = reply
                self.send_response(code)
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())
            else:
                self.close_connection = True  # 传输中断，没有 HTTP 响应
            if self.command == "GET":
                polled.set()

        do_POST = do_GET = respond

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", replies, requests, polled
        finally:
            server.shutdown()
            thread.join()


def write_episodes(project, *episodes):
    _, data = project
    (data / "episodes" / "episodes.json").write_text(json.dumps(episodes), encoding="utf-8")
    return data / "state" / "submit_state.json"


def assert_posts(requests, *eids):
    assert [(method, path, auth, json.loads(body)) for method, path, auth, body, _ in requests
            if method == "POST"] == [
        ("POST", POST, "Bearer test-token",
         {"url": episode(eid)["episode_url"], "use_speaker_recognition": True}) for eid in eids]


@pytest.mark.parametrize("complete", [True, False], ids=["all-success", "still-pending"])
def test_rebuilds_both_views_without_credentials(project, complete):
    _, data = project
    eps = [episode("late", 2), episode("early")]
    state_path = write_episodes(project, *(eps if complete else eps + [episode("pending", 3)]))
    late = dict(task_record("late", "t2", day=2), status="success", view_url="https://fixture/view/2")
    early = dict(task_record("early", "t1"), status="success", view_url="https://fixture/view/1")
    original = json.dumps({"late": late, "early": early}).encode()
    state_path.write_bytes(original)
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    assert not view_json.exists() and not view_txt.exists()

    result = subprocess.run(**cli(project), capture_output=True, timeout=4)

    assert view_json.read_bytes() == json.dumps([early, late], ensure_ascii=False, indent=2).encode()
    assert view_txt.read_bytes() == "https://fixture/view/1\t节目 early\nhttps://fixture/view/2\t节目 late\n".encode()
    assert state_path.read_bytes() == original
    assert result.returncode == (0 if complete else 1), result.stderr
    if not complete:
        assert "set TRANSCRIBE_API_BASE and TRANSCRIBE_TOKEN" in result.stderr


def test_views_are_published_by_atomic_replacement(project, monkeypatch):
    root, data = project
    scripts = root / "pipeline"
    spec = importlib.util.spec_from_file_location("_common", scripts / "_common.py")
    common = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(common)
    monkeypatch.setitem(sys.modules, "_common", common)
    monkeypatch.setenv("PODCAST", "stub")
    step = runpy.run_path(str(scripts / SCRIPT))
    published = {}
    replace = os.replace

    def observe(source, target):
        assert Path(source).parent == target.parent
        assert target.read_bytes() == b"previous"
        published[target.name] = Path(source).read_bytes()
        replace(source, target)

    monkeypatch.setattr(os, "replace", observe)
    for suffix in ("json", "txt"):
        (data / "episodes" / f"view_urls.{suffix}").write_bytes(b"previous")
    step["write_outputs"]({})
    assert published == {"view_urls.json": b"[]", "view_urls.txt": b""}


@pytest.mark.parametrize("damaged", [b'{"old":', b'{"\xff":{}}', b'{"old":{"status":"inflight"}}'],
                         ids=["truncated", "invalid-utf8", "invalid-inflight"])
def test_corrupt_state_preserves_authority_and_views(project, api, damaged):
    _, data = project
    base, _, requests, _ = api
    state_path = write_episodes(project)
    state_path.write_bytes(damaged)
    views = {data / "episodes" / "view_urls.json": b"[{}]",
             data / "episodes" / "view_urls.txt": b"previous view\n"}
    for path, content in views.items():
        path.write_bytes(content)

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert result.returncode != 0
    assert "corrupt_transcribe_state" in result.stderr and str(state_path) in result.stderr
    assert state_path.read_bytes() == damaged
    assert {path: path.read_bytes() for path in views} == views
    assert requests == []


def test_acceptance_is_durable_before_poll_and_restart_does_not_post(project, api):
    state_path = write_episodes(project, episode("a"))
    base, replies, requests, polled = api
    replies.extend([accepted("original"), status("running")])
    with subprocess.Popen(**cli(project, base, POLL_INTERVAL="0.5"),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        try:
            assert polled.wait(timeout=4), requests
        finally:
            child.kill()
            child.communicate(timeout=4)

    assert_posts(requests, "a")
    _, first_poll, auth, _, before_poll = requests[1]
    assert (first_poll, auth) == ("/api/task/original", "Bearer test-token")
    assert before_poll == state_path.read_bytes()
    assert json.loads(before_poll) == {"a": task_record("a", "original")}

    requests.clear()
    replies.extend([status("running"), status("completed")])
    result = subprocess.run(**cli(project, base, POLL_TIMEOUT="1"), capture_output=True, timeout=4)

    assert result.returncode == 0, result.stdout + result.stderr
    assert [(method, path) for method, path, *_ in requests] == [("GET", "/api/task/original")] * 2
    assert json.loads(state_path.read_bytes()) == {
        "a": dict(task_record("a", "original"), status="success", view_url=f"{base}/view/view-original")}


def test_rejected_first_episode_does_not_block_next(project, api):
    state_path = write_episodes(project, episode("a"), episode("b", 2))
    base, replies, requests, _ = api
    replies.extend([(200, {"code": 422}), accepted("next"), status("done")])

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert_posts(requests, "a", "b")
    assert json.loads(requests[1][-1])["a"]["status"] == "failed"
    state = json.loads(state_path.read_bytes())
    assert state["a"]["status"] == "failed" and state["b"]["status"] == "success"
    assert result.returncode == 1 and "failed_eids=['a']" in result.stdout


@pytest.mark.parametrize("backpressure", [(200, {"code": 503}), (503, {}), None],
                         ids=["business-503", "http-503", "transport"])
def test_backpressure_retries_same_episode_without_marking_failed(project, api, backpressure):
    state_path = write_episodes(project, episode("a"), episode("b", 2))
    base, replies, requests, _ = api
    replies.extend([backpressure, accepted("first"), status("done"), accepted("next"), status("done")])

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert_posts(requests, "a", "a", "b")
    assert requests[0][-1] is None and requests[1][-1] is None
    assert result.returncode == 0, result.stdout + result.stderr
    assert {eid: record["status"] for eid, record in json.loads(state_path.read_bytes()).items()} == {
        "a": "success", "b": "success"}


def test_persistent_backpressure_exits_with_episode_unadvanced(project, api):
    state_path = write_episodes(project, episode("a"), episode("b", 2))
    base, replies, requests, _ = api
    replies.extend([(200, {"code": 503})] * 3)

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert_posts(requests, "a", "a", "a")
    assert not state_path.exists()
    assert result.returncode == 1
    assert "eid=a consecutive=3/3" in result.stdout and "failed_eids=[]" in result.stdout


@pytest.mark.parametrize("replacement", [True, False], ids=["accepted", "retries-exhausted"])
def test_retry_preserves_old_task_until_replacement_or_exhaustion(project, api, replacement):
    state_path = write_episodes(project, episode("a"))
    base, replies, requests, _ = api
    rejected = (200, {"code": 422})
    replies.extend([accepted("old"), status("failed"), rejected, status("failed"),
                    (200, {"code": 503}), status("failed"), accepted("new") if replacement else rejected])
    if replacement:
        replies.append(status("done"))

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert_posts(requests, "a", "a", "a", "a")
    old_snapshot = requests[1][-1]
    assert json.loads(old_snapshot) == {"a": task_record("a", "old")}
    assert [(method, path, snapshot) for method, path, _, _, snapshot in requests[1:7]] == [
        (method, path, old_snapshot) for method, path in [("GET", "/api/task/old"), ("POST", POST)] * 3]
    if replacement:
        method, path, _, _, snapshot = requests[7]
        assert (method, path) == ("GET", "/api/task/new")
        assert json.loads(snapshot) == {"a": task_record("a", "new", attempts=3)}
        assert json.loads(state_path.read_bytes())["a"]["status"] == "success"
        assert result.returncode == 0, result.stdout + result.stderr
    else:
        assert json.loads(state_path.read_bytes()) == {"a": dict(task_record("a", "old", 3), status="failed")}
        assert result.returncode == 1 and "failed_eids=['a']" in result.stdout
