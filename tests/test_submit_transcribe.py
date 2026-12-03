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


def intent_record(eid, attempts=1, day=1):
    ep = episode(eid, day)
    del ep["episode_url"]
    return {**ep, "status": "submitting", "attempts": attempts}


def task_record(eid, tid, attempts=1, day=1):
    return dict(intent_record(eid, attempts, day), status="inflight", task_id=tid,
                view_token=f"view-{tid}")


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


def cli(project, base=None, *args, **settings):
    root, _ = project
    env = {"PODCAST": "stub", "POLL_INTERVAL": "0.01", "CONCURRENCY": "1"}
    if base is not None:
        env.update(TRANSCRIBE_API_BASE=base, TRANSCRIBE_TOKEN="test-token")
    return {"args": [sys.executable, str(root / "pipeline" / SCRIPT), *args], "cwd": root,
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
            if callable(reply):
                reply = reply()
            if reply is not None:
                code, payload = reply
                self.send_response(code)
                self.end_headers()
                self.wfile.write(payload if isinstance(payload, bytes) else json.dumps(payload).encode())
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
    step["write_outputs"]({}, {})
    assert published == {"view_urls.json": b"[]", "view_urls.txt": b""}


def test_missing_state_keeps_existing_views(project):
    _, data = project
    state_path = write_episodes(project)
    views = {data / "episodes" / "view_urls.json": b'[{"view_url":"https://old/view"}]\n',
             data / "episodes" / "view_urls.txt": b"https://old/view\told\n"}
    for path, content in views.items():
        path.write_bytes(content)

    result = subprocess.run(**cli(project), capture_output=True, timeout=4)

    assert result.returncode == 0, result.stderr
    assert not state_path.exists()
    assert {path: path.read_bytes() for path in views} == views


@pytest.mark.parametrize("legacy", [False, True], ids=["with-eids", "legacy-without-eids"])
def test_existing_views_survive_first_acceptance_and_restart(project, api, legacy):
    _, data = project
    base, replies, requests, _ = api
    old = [episode(f"old-{i:03}") for i in range(234)]
    state_path = write_episodes(project, *old[:-1], episode("new", 2))
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    rows = [dict(status="success", title=ep["title"], pubDate=ep["pubDate"],
                 view_url=f"https://fixture/view/{ep['eid']}") for ep in old]
    if not legacy:
        for ep, row in zip(old, rows, strict=True):
            row["eid"] = ep["eid"]
    original_json = json.dumps(rows, ensure_ascii=False).encode()
    original_txt = "".join(f"{row['view_url']}\t{row['title']}\n" for row in rows).encode()
    view_json.write_bytes(original_json)
    view_txt.write_bytes(original_txt)
    replies.extend([accepted("new"), (403, {})])

    first = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert first.returncode == 1 and "GET /api/task/ http=403" in first.stderr
    assert view_json.read_bytes() == original_json and view_txt.read_bytes() == original_txt
    checkpoint = json.loads(state_path.read_bytes())
    assert requests[1][-1] == state_path.read_bytes()
    assert checkpoint.pop("new") == task_record("new", "new", day=2)
    assert set(checkpoint) >= {ep["eid"] for ep in old[:-1]}
    assert [(row["view_url"], row["status"]) for row in checkpoint.values()] == [
        (row["view_url"], "success") for row in rows]

    replies.append((403, {}))
    restarted = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert restarted.returncode == 1 and "GET /api/task/ http=403" in restarted.stderr
    assert_posts(requests, "new")
    assert [(method, path) for method, path, *_ in requests[1:]] == [
        ("GET", "/api/task/new"), ("GET", "/api/task/new")]
    assert [row["view_url"] for row in json.loads(view_json.read_bytes())] == [
        row["view_url"] for row in rows]
    assert view_txt.read_bytes() == original_txt


@pytest.mark.parametrize("checkpoint", [True, False], ids=["inflight-checkpoint", "no-checkpoint"])
def test_txt_only_recovers_234_links_before_polling_inflight(project, api, checkpoint):
    _, data = project
    base, replies, requests, _ = api
    old = [episode(f"old-{i:03}", day=1 + i % 28) for i in range(234)]
    playlist = old[:-1] + ([episode("new")] if checkpoint else [])
    state_path = write_episodes(project, *playlist)
    original_state = json.dumps({"new": task_record("new", "t")}).encode()
    if checkpoint:
        state_path.write_bytes(original_state)
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    links = [(f"https://fixture/view/{ep['eid']}", ep["title"]) for ep in old]
    original_links = "".join(f"{url}\t{title}\n" for url, title in links).encode()
    view_txt.write_bytes(b"\n \t\n" + original_links)
    assert not view_json.exists()
    before_poll = []

    def forbidden():
        before_poll.append((view_json.read_bytes(), view_txt.read_bytes()))
        return 403, {}

    if checkpoint:
        replies.append(forbidden)
    result = subprocess.run(**cli(project, base if checkpoint else None), capture_output=True, timeout=4)

    if checkpoint:
        assert result.returncode == 1 and "GET /api/task/ http=403" in result.stderr
        assert [(method, path) for method, path, *_ in requests] == [("GET", "/api/task/t")]
        assert requests[0][-1] == state_path.read_bytes() == original_state
        assert before_poll == [(view_json.read_bytes(), original_links)]
    else:
        assert result.returncode == 0, result.stderr
        assert requests == [] and not state_path.exists()
    rows = json.loads(view_json.read_bytes())
    assert [(row["view_url"], row["title"], row["status"]) for row in rows] == [
        (url, title, "success") for url, title in links]
    assert [row["eid"] for row in rows[:-1]] == [ep["eid"] for ep in old[:-1]]
    assert view_txt.read_bytes() == original_links


@pytest.mark.parametrize("checkpoint", [True, False], ids=["inflight-checkpoint", "no-checkpoint"])
@pytest.mark.parametrize("overlap", ["url", "episode"])
def test_partial_json_recovers_txt_history_before_polling(project, api, checkpoint, overlap):
    _, data = project
    base, replies, requests, _ = api
    old = [episode(f"old-{i:03}") for i in range(234)]
    state_path = write_episodes(project, *old[:-1])
    published = [dict(task_record(ep["eid"], ep["eid"]), status="success",
                      view_url=f"https://fixture/view/{ep['eid']}") for ep in old]
    if overlap == "url":
        published[0] = dict(published[0], title="旧标题")
    state_path.write_text(json.dumps({row["eid"]: row for row in published}), encoding="utf-8")
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    produced = subprocess.run(**cli(project), capture_output=True, timeout=4)
    assert produced.returncode == 0, produced.stderr
    assert view_txt.read_bytes() == "".join(f"{row['view_url']}\t{row['title']}\n" for row in published).encode()

    # 模拟两份投影来自不同发布时刻；TXT 保留真实发布器写出的历史字节。
    if checkpoint:
        write_episodes(project, *old[:-1], episode("new", 2))
    structured = dict(published[0], title=old[0]["title"])
    if overlap == "episode":
        structured["view_url"] = "https://fixture/view/replacement"
    legacy = dict(structured)
    del legacy["eid"]
    view_json.write_text(json.dumps([legacy]), encoding="utf-8")
    original_state = json.dumps({"new": task_record("new", "t", day=2)}).encode()
    if checkpoint:
        state_path.write_bytes(original_state)
    else:
        state_path.unlink()
    before_poll = []

    def forbidden():
        before_poll.append((view_json.read_bytes(), view_txt.read_bytes()))
        return 403, {}

    if checkpoint:
        replies.append(forbidden)
    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    if checkpoint:
        assert result.returncode == 1 and "GET /api/task/ http=403" in result.stderr
        assert [(method, path) for method, path, *_ in requests] == [("GET", "/api/task/t")]
        assert requests[0][-1] == state_path.read_bytes() == original_state
    else:
        assert result.returncode == 0, result.stderr
        assert requests == [] and not state_path.exists()
    expected_rows = [dict(eid=row["eid"], view_url=row["view_url"], title=row["title"], status="success")
                     for row in published[1:]]
    expected_rows[-1]["eid"] = f"legacy-view:{expected_rows[-1]['view_url']}"
    expected_rows.append(structured)
    output = (view_json.read_bytes(), view_txt.read_bytes())
    assert json.loads(output[0]) == expected_rows
    assert output[1] == "".join(f"{row['view_url']}\t{row['title']}\n" for row in expected_rows).encode()
    if checkpoint:
        assert before_poll == [output]


@pytest.mark.parametrize("has_json", [True, False], ids=["with-json", "txt-only"])
@pytest.mark.parametrize("terminator", [b"", b"\r"], ids=["no-newline", "bare-cr"])
def test_truncated_txt_halts_without_mutating_projection_or_state(project, api, has_json, terminator):
    _, data = project
    base, _, requests, _ = api
    state_path = write_episodes(project, episode("old"), episode("new", 2))
    original_state = json.dumps({"new": task_record("new", "t", day=2)}).encode()
    state_path.write_bytes(original_state)
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    snapshots = {state_path: original_state, view_txt: (
        "https://fixture/view/valid\t保留\nhttps://fixture/view/old\t节目 o".encode() + terminator)}
    if has_json:
        snapshots[view_json] = b'[{"view_url":"https://fixture/view/valid"}]\n'
    for path, content in snapshots.items():
        path.write_bytes(content)

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert result.returncode == 1
    assert f"corrupt_transcribe_views: {view_txt}: missing final newline" in result.stderr
    assert requests == []
    assert {path: path.read_bytes() for path in snapshots} == snapshots
    assert view_json.exists() == has_json


@pytest.mark.parametrize("damaged", [b"not-a-url\tbad\n", b"https:///view\tbad\n",
                                      b"https://fixture/view/no-tab\n", b"\xff"],
                         ids=["no-scheme", "no-host", "no-tab", "invalid-utf8"])
def test_corrupt_txt_only_halts_without_mutating_projection_or_state(project, api, damaged):
    _, data = project
    base, _, requests, _ = api
    state_path = write_episodes(project, episode("a"))
    original_state = json.dumps({"a": task_record("a", "t")}).encode()
    state_path.write_bytes(original_state)
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    original_txt = b"https://fixture/view/valid\tvalid\n" + damaged
    view_txt.write_bytes(original_txt)

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert result.returncode == 1
    assert f"corrupt_transcribe_views: {view_txt}:" in result.stderr
    assert requests == []
    assert state_path.read_bytes() == original_state
    assert not view_json.exists()
    assert view_txt.read_bytes() == original_txt


def test_partial_checkpoint_merges_view_only_and_state_only_successes(project, api):
    _, data = project
    base, replies, requests, _ = api
    state_path = write_episodes(project, episode("inflight"))
    known = dict(task_record("known", "k", day=2), status="success", view_url="https://fixture/view/k")
    old = dict(task_record("old", "o"), status="success", view_url="https://fixture/view/o")
    state_path.write_text(json.dumps({"inflight": task_record("inflight", "t"), "known": known}),
                          encoding="utf-8")
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    view_json.write_text(json.dumps([old]), encoding="utf-8")
    view_txt.write_text(f"{old['view_url']}\t{old['title']}\n", encoding="utf-8")
    before_poll = []

    def forbidden():
        before_poll.append((view_json.read_bytes(), view_txt.read_bytes()))
        return 403, {}

    replies.append(forbidden)
    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert result.returncode == 1 and "GET /api/task/ http=403" in result.stderr
    assert [(method, path) for method, path, *_ in requests] == [("GET", "/api/task/t")]
    assert before_poll == [(json.dumps([old, known], ensure_ascii=False, indent=2).encode(),
                            "https://fixture/view/o\t节目 old\nhttps://fixture/view/k\t节目 known\n".encode())]


@pytest.mark.parametrize(("checkpoint", "legacy"), [
    ("inflight", False), ("inflight", True), ("submitting", False), ("failed", False),
], ids=["inflight-with-eid", "inflight-legacy", "submitting", "failed"])
def test_existing_link_remains_until_same_episode_succeeds(project, api, checkpoint, legacy):
    _, data = project
    base, replies, requests, _ = api
    state_path = write_episodes(project, episode("a"))
    task = task_record("a", "new")
    initial = task if checkpoint == "inflight" else dict(intent_record("a"), status=checkpoint)
    state_path.write_text(json.dumps({"a": initial}), encoding="utf-8")
    old = dict(task_record("a", "old"), status="success", view_url="https://fixture/view/old")
    row = dict(old)
    if legacy:
        del row["eid"]
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    view_json.write_text(json.dumps([row]), encoding="utf-8")
    view_txt.write_text(f"{old['view_url']}\t{old['title']}\n", encoding="utf-8")
    observed = []

    def reply_with_views(reply):
        def respond():
            observed.append((view_json.read_bytes(), view_txt.read_bytes()))
            return reply
        return respond

    replies.extend(map(reply_with_views, [status("running") if checkpoint == "inflight" else accepted("new"),
                                         status("completed")]))
    args = ("--retry-unknown",) if checkpoint == "submitting" else ()
    result = subprocess.run(**cli(project, base, *args), capture_output=True, timeout=4)

    assert result.returncode == 0, result.stdout + result.stderr
    if checkpoint != "inflight":
        assert_posts(requests, "a")
    assert [(method, path) for method, path, *_ in requests] == [
        ("GET", "/api/task/new") if checkpoint == "inflight" else ("POST", POST),
        ("GET", "/api/task/new"),
    ]
    assert json.loads(requests[-1][-1]) == {"a": task}
    assert [(json.loads(js), txt) for js, txt in observed] == [
        ([old], f"{old['view_url']}\t{old['title']}\n".encode())] * 2
    new = dict(task, status="success", view_url=f"{base}/view/view-new")
    assert json.loads(state_path.read_bytes()) == {"a": new}
    assert json.loads(view_json.read_bytes()) == [new]
    assert view_txt.read_bytes() == f"{new['view_url']}\t{new['title']}\n".encode()


@pytest.mark.parametrize(("damaged", "key"), [
    (b'[{"eid":"a","view_url":"https://first","view_url":"https://second"}]', "view_url"),
    (b'[{"eid":"a","view_url":"https://first","metadata":{"key":1,"key":2}}]', "key"),
], ids=["duplicate-row-field", "duplicate-nested-field"])
def test_duplicate_view_keys_preserve_state_and_views(project, api, damaged, key):
    _, data = project
    base, _, requests, _ = api
    state_path = write_episodes(project, episode("a"))
    original = b"{}\n"
    state_path.write_bytes(original)
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    view_json.write_bytes(damaged)
    view_txt.write_bytes(b"previous view\n")

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert result.returncode == 1
    assert f"corrupt_transcribe_views: {view_json}: duplicate_json_key_in_views: key={key!r}" in result.stderr
    assert requests == []
    assert state_path.read_bytes() == original
    assert view_json.read_bytes() == damaged and view_txt.read_bytes() == b"previous view\n"


@pytest.mark.parametrize("checkpoint", [False, True], ids=["no-checkpoint", "with-checkpoint"])
@pytest.mark.parametrize("damaged", [b"[", b"[\xff]", b"{}", b"[{}]", b'[{"view_url":"  "}]',
                                     b'[{"eid":42,"view_url":"https://fixture/view/old"}]'],
                         ids=["truncated", "invalid-utf8", "not-array", "missing-url", "blank-url", "bad-eid"])
def test_corrupt_views_halt_without_mutating_projection_or_state(project, api, checkpoint, damaged):
    _, data = project
    base, _, requests, _ = api
    state_path = write_episodes(project, episode("pending"))
    if checkpoint:
        state_path.write_bytes(b"{}\n")
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    view_json.write_bytes(damaged)
    view_txt.write_bytes(b"previous view\n")

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert result.returncode == 1
    assert f"corrupt_transcribe_views: {view_json}:" in result.stderr
    assert requests == []
    assert view_json.read_bytes() == damaged and view_txt.read_bytes() == b"previous view\n"
    if checkpoint:
        assert state_path.read_bytes() == b"{}\n"
    else:
        assert not state_path.exists()


@pytest.mark.parametrize("damaged", [
    b'{"old":', b'{"\xff":{}}', b'{"old":{"status":"inflight"}}',
    b'{"old":{"status":"success"}}', b'{"old":{"status":"success","view_url":""}}',
    b'{"old":{"status":"success","view_url":"   "}}',
    b'{"old":{"status":"success","view_url":123}}',
], ids=["truncated", "invalid-utf8", "invalid-inflight", "missing-url", "empty-url",
        "blank-url", "non-string-url"])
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


@pytest.mark.parametrize(("damaged", "key"), [
    (b'{"a":{"status":"success","view_url":"https://first"},'
     b'"a":{"status":"success","view_url":"https://second"}}', "a"),
    (b'{"a":{"status":"success","view_url":"https://first","view_url":"https://second"}}', "view_url"),
], ids=["duplicate-eid", "duplicate-record-field"])
def test_duplicate_state_key_preserves_state_and_views(project, damaged, key):
    _, data = project
    state_path = write_episodes(project)
    state_path.write_bytes(damaged)
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    view_json.write_bytes(b"[{}]")
    view_txt.write_bytes(b"previous view\n")

    result = subprocess.run(**cli(project), capture_output=True, timeout=4)

    assert result.returncode == 1
    assert f"corrupt_transcribe_state: {state_path}: duplicate_json_key_in_state: key={key!r}" in result.stderr
    assert state_path.read_bytes() == damaged
    assert view_json.read_bytes() == b"[{}]"
    assert view_txt.read_bytes() == b"previous view\n"


@pytest.mark.parametrize("checkpoint", [False, True], ids=["no-checkpoint", "with-checkpoint"])
@pytest.mark.parametrize("bad_base", ["not-a-url", "ftp://fixture", "https:///path", "https://fixture:bad",
                                     "https://<your-transcribe-host>", "#view", "#"],
                         ids=["not-url", "wrong-scheme", "no-host", "invalid-port",
                              "placeholder-host", "fragment", "empty-fragment"])
def test_invalid_api_base_halts_before_writing_intent_or_views(project, api, checkpoint, bad_base):
    _, data = project
    base, _, requests, _ = api
    if bad_base.startswith("#"):
        bad_base = base + bad_base
    state_path = write_episodes(project, episode("a"))
    if checkpoint:
        state_path.write_bytes(b"{}\n")
    views = {data / "episodes" / "view_urls.json": b'[{"view_url":"https://fixture/view/old"}]\n',
             data / "episodes" / "view_urls.txt": b"https://fixture/view/old\t\n"}
    for path, content in views.items():
        path.write_bytes(content)

    result = subprocess.run(**cli(project, bad_base, https_proxy=base), capture_output=True, timeout=4)

    assert result.returncode == 1
    assert "invalid TRANSCRIBE_API_BASE" in result.stderr
    assert requests == []
    if checkpoint:
        assert state_path.read_bytes() == b"{}\n"
    else:
        assert not state_path.exists()
    assert {path: path.read_bytes() for path in views} == views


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


def test_resumed_running_task_times_out_without_resubmitting(project, api):
    state_path = write_episodes(project, episode("a"))
    base, replies, requests, _ = api
    replies.extend([accepted("original"), (403, {})])

    first = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert first.returncode == 1 and "transcribe_global_http_error" in first.stderr
    original = state_path.read_bytes()
    assert json.loads(original) == {"a": task_record("a", "original")}
    assert requests[-1] == ("GET", "/api/task/original", "Bearer test-token", b"", original)
    request_count = len(requests)
    write_episodes(project, episode("a"), episode("b", 2))
    replies.append(status("running"))

    timed_out = subprocess.run(**cli(project, base, POLL_TIMEOUT="0"), capture_output=True, timeout=4)

    assert requests[request_count:] == [("GET", "/api/task/original", "Bearer test-token", b"", original)]
    assert_posts(requests, "a")
    assert state_path.read_bytes() == original
    assert timed_out.returncode == 1 and "timed_out_eids=['a']" in timed_out.stdout

    replies.append(status("completed"))
    resumed = subprocess.run(**cli(project, base, LIMIT="1"), capture_output=True, timeout=4)

    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert requests[request_count:] == [("GET", "/api/task/original", "Bearer test-token", b"", original)] * 2
    assert json.loads(state_path.read_bytes())["a"] == dict(
        task_record("a", "original"), status="success", view_url=f"{base}/view/view-original")


def test_crash_before_receipt_leaves_durable_intent_and_restart_never_posts(project, api):
    state_path = write_episodes(project, episode("a"))
    base, replies, requests, _ = api
    received = threading.Event()
    release = threading.Event()

    def hold_receipt():
        received.set()
        release.wait(timeout=5)
        return None

    replies.append(hold_receipt)
    with subprocess.Popen(**cli(project, base), stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        try:
            assert received.wait(timeout=4), requests
        finally:
            child.kill()
            release.set()
            child.communicate(timeout=4)

    assert_posts(requests, "a")
    before_receipt = requests[0][-1]
    assert before_receipt == state_path.read_bytes()
    assert json.loads(before_receipt) == {"a": intent_record("a")}

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert result.returncode != 0
    assert "submitting_state_requires_confirm: eids=['a']" in result.stderr
    assert "--retry-unknown" in result.stderr
    assert len(requests) == 1
    assert state_path.read_bytes() == before_receipt


def test_explicit_retry_unknown_submits_after_manual_confirmation(project, api):
    state_path = write_episodes(project, episode("a"))
    state_path.write_text(json.dumps({"a": intent_record("a")}), encoding="utf-8")
    base, replies, requests, _ = api
    replies.extend([accepted("confirmed"), status("done")])

    result = subprocess.run(**cli(project, base, "--retry-unknown"), capture_output=True, timeout=4)

    assert result.returncode == 0, result.stderr
    assert_posts(requests, "a")
    assert json.loads(requests[0][-1]) == {"a": intent_record("a")}
    assert json.loads(state_path.read_bytes())["a"]["status"] == "success"


def test_transport_without_receipt_does_not_retry_or_advance(project, api):
    state_path = write_episodes(project, episode("a"), episode("b", 2))
    base, replies, requests, _ = api
    replies.append(None)

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert result.returncode != 0
    assert "submitting_state_requires_confirm: eids=['a']" in result.stderr
    assert_posts(requests, "a")
    assert json.loads(state_path.read_bytes()) == {"a": intent_record("a")}


@pytest.mark.parametrize(("code", "payload"), [
    (401, {}), (403, {}), (404, {"error_code": "route_not_found"}),
    (404, b""), (404, b"<html>not found</html>"), (405, {}),
], ids=["401", "403", "404-other-code", "404-empty", "404-non-json", "405"])
@pytest.mark.parametrize("method", ["POST", "GET"])
def test_global_http_error_stops_without_marking_episode_failed(project, api, code, payload, method):
    state_path = write_episodes(project, episode("a"), episode("b", 2))
    base, replies, requests, _ = api
    expected_path = POST
    if method == "GET":
        expected_path = "/api/task/original"
        original = json.dumps({"a": task_record("a", "original")}).encode()
        state_path.write_bytes(original)
    replies.append((code, payload))

    result = subprocess.run(**cli(project, base, POLL_TIMEOUT="0"), capture_output=True, timeout=4)

    assert result.returncode != 0
    assert "transcribe_global_http_error" in result.stderr and f"http={code}" in result.stderr
    assert [(verb, path) for verb, path, *_ in requests] == [(method, expected_path)]
    if method == "GET":
        assert requests[0][-1] == state_path.read_bytes() == original
    else:
        assert_posts(requests, "a")
        assert json.loads(requests[0][-1]) == {"a": intent_record("a")}
        assert not state_path.exists()


def test_task_id_not_found_marks_only_that_task_failed_and_continues(project, api):
    state_path = write_episodes(project, episode("missing"), episode("healthy", 2), episode("pending", 3))
    missing = task_record("missing", "gone")
    healthy = task_record("healthy", "h", day=2)
    state_path.write_text(json.dumps({"missing": missing, "healthy": healthy}), encoding="utf-8")
    base, replies, requests, _ = api
    replies.extend([(404, {"detail": "No such task", "error_code": "task_id_not_found"}),
                    status("done"), accepted("p"), status("completed")])

    result = subprocess.run(**cli(project, base, CONCURRENCY="2"), capture_output=True, timeout=4)

    assert [(method, path) for method, path, *_ in requests] == [
        ("GET", "/api/task/gone"), ("GET", "/api/task/h"), ("POST", POST), ("GET", "/api/task/p")]
    assert_posts(requests, "pending")
    failure = dict(missing, status="failed", error_code="task_id_not_found")
    assert json.loads(requests[1][-1]) == {"missing": failure, "healthy": healthy}
    assert json.loads(state_path.read_bytes()) == {
        "missing": failure,
        "healthy": dict(healthy, status="success", view_url=f"{base}/view/view-h"),
        "pending": dict(task_record("pending", "p", day=3), status="success", view_url=f"{base}/view/view-p"),
    }
    assert result.returncode == 1 and "failed_eids=['missing']" in result.stdout
    assert "transcribe_global_http_error" not in result.stderr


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


@pytest.mark.parametrize("backpressure", [(200, {"code": 503}), (503, {})],
                         ids=["business-503", "http-503"])
def test_backpressure_retries_same_episode_without_marking_failed(project, api, backpressure):
    state_path = write_episodes(project, episode("a"), episode("b", 2))
    base, replies, requests, _ = api
    replies.extend([backpressure, accepted("first"), status("done"), accepted("next"), status("done")])

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert_posts(requests, "a", "a", "b")
    assert all(json.loads(snapshot) == {"a": intent_record("a")} for *_, snapshot in requests[:2])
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


def test_saturated_pending_submit_waits_for_healthy_task_and_refills(project, api):
    _, data = project
    state_path = write_episodes(project, episode("a"), episode("b", 2))
    base, replies, requests, _ = api
    busy = (503, {})
    replies.extend([accepted("a"), busy, status("running"), busy, status("running"), busy,
                    status("running"), status("completed"), accepted("b"), status("done")])

    result = subprocess.run(**cli(project, base, CONCURRENCY="2"), capture_output=True, timeout=4)

    assert [(method, path) for method, path, *_ in requests] == [
        ("POST", POST), ("POST", POST), ("GET", "/api/task/a"), ("POST", POST),
        ("GET", "/api/task/a"), ("POST", POST), ("GET", "/api/task/a"), ("GET", "/api/task/a"),
        ("POST", POST), ("GET", "/api/task/b"),
    ]
    assert_posts(requests, "a", "b", "b", "b", "b")
    a, b = task_record("a", "a"), task_record("b", "b", day=2)
    for n in (2, 4, 6, 7):
        assert json.loads(requests[n][-1]) == {"a": a}
    a = dict(a, status="success", view_url=f"{base}/view/view-a")
    assert json.loads(requests[8][-1]) == {"a": a, "b": intent_record("b", day=2)}
    assert json.loads(requests[9][-1]) == {"a": a, "b": b}
    b = dict(b, status="success", view_url=f"{base}/view/view-b")
    assert json.loads(state_path.read_bytes()) == {"a": a, "b": b}
    assert json.loads((data / "episodes" / "view_urls.json").read_bytes()) == [a, b]
    assert (data / "episodes" / "view_urls.txt").read_bytes() == (
        f"{a['view_url']}\t{a['title']}\n{b['view_url']}\t{b['title']}\n".encode())
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("b_completes", [True, False], ids=["slot-freed", "slot-still-occupied"])
def test_retry_after_lowering_concurrency_waits_for_a_free_slot(project, api, b_completes):
    state_path = write_episodes(project, episode("a"), episode("b", 2))
    base, replies, requests, _ = api
    replies.extend([accepted("a"), accepted("b"), (403, {})])
    first = subprocess.run(**cli(project, base, CONCURRENCY="2"), capture_output=True, timeout=4)

    assert first.returncode == 1 and "GET /api/task/ http=403" in first.stderr
    a, b = task_record("a", "a"), task_record("b", "b", day=2)
    original = state_path.read_bytes()
    assert json.loads(original) == {"a": a, "b": b}
    assert_posts(requests, "a", "b")
    assert requests[2][-1] == original
    requests.clear()
    replies.extend([status("failed"), status("running")])
    if b_completes:
        replies.extend([status("done"), accepted("new-a"), status("done")])

    result = subprocess.run(**cli(project, base, CONCURRENCY="1", POLL_TIMEOUT="1" if b_completes else "0"),
                            capture_output=True, timeout=4)

    observed = [(method, path) for method, path, *_ in requests]
    assert observed[:2] == [("GET", "/api/task/a"), ("GET", "/api/task/b")]
    assert requests[0][-1] == requests[1][-1] == original
    if not b_completes:
        assert len(observed) == 2
        assert result.returncode == 1 and "timed_out_eids=['b']" in result.stdout
        assert state_path.read_bytes() == original
        return
    assert observed[2:] == [("GET", "/api/task/b"), ("POST", POST), ("GET", "/api/task/new-a")]
    assert_posts(requests, "a")
    b = dict(b, status="success", view_url=f"{base}/view/view-b")
    assert json.loads(requests[3][-1]) == {"a": intent_record("a", attempts=2), "b": b}
    new_a = task_record("a", "new-a", attempts=2)
    assert json.loads(requests[4][-1]) == {"a": new_a, "b": b}
    assert json.loads(state_path.read_bytes()) == {
        "a": dict(new_a, status="success", view_url=f"{base}/view/view-new-a"), "b": b}
    assert result.returncode == 0, result.stdout + result.stderr


def test_saturated_retry_polls_later_healthy_task_then_exits_bounded(project, api):
    a, b = task_record("a", "a"), task_record("b", "b", day=2)
    state_path = write_episodes(project, episode("a"), episode("b", 2))
    state_path.write_text(json.dumps({"a": a, "b": b}), encoding="utf-8")
    base, replies, requests, _ = api
    failed, busy = status("failed"), (200, {"code": 503})
    replies.extend([failed, busy, status("running")] * 3
                   + [failed, status("done")] + [failed, busy] * 3)

    result = subprocess.run(**cli(project, base, CONCURRENCY="2"), capture_output=True, timeout=4)

    get_a, get_b, post = ("GET", "/api/task/a"), ("GET", "/api/task/b"), ("POST", POST)
    assert [(method, path) for method, path, *_ in requests] == (
        [get_a, post, get_b] * 3 + [get_a, get_b] + [get_a, post] * 3)
    assert_posts(requests, *(["a"] * 6))
    assert json.loads(requests[12][-1]) == {
        "a": intent_record("a", attempts=2),
        "b": dict(b, status="success", view_url=f"{base}/view/view-b"),
    }
    assert json.loads(state_path.read_bytes()) == {
        "a": a, "b": dict(b, status="success", view_url=f"{base}/view/view-b"),
    }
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
    for attempt, old_poll, retry_post in zip((2, 3, 3), requests[1:7:2], requests[2:7:2], strict=True):
        assert (old_poll[0], old_poll[1], old_poll[-1]) == ("GET", "/api/task/old", old_snapshot)
        assert json.loads(retry_post[-1]) == {"a": intent_record("a", attempt)}
    if replacement:
        method, path, _, _, snapshot = requests[7]
        assert (method, path) == ("GET", "/api/task/new")
        assert json.loads(snapshot) == {"a": task_record("a", "new", attempts=3)}
        assert json.loads(state_path.read_bytes())["a"]["status"] == "success"
        assert result.returncode == 0, result.stdout + result.stderr
    else:
        assert json.loads(state_path.read_bytes()) == {"a": dict(task_record("a", "old", 3), status="failed")}
        assert result.returncode == 1 and "failed_eids=['a']" in result.stdout
