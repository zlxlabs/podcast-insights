"""步骤 2 的重启与发布契约：真实 CLI、落盘字节和回环 HTTP。"""
import hashlib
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
    for name in ("_common.py", SCRIPT, "3_fetch_calibrated.py"):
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


def fetch_cli(project, base, *args):
    root, _ = project
    return dict(args=[sys.executable, "pipeline/3_fetch_calibrated.py", *args], cwd=root,
                env={"PODCAST": "stub", "VIEW_API_BASE": base}, capture_output=True, text=True, timeout=4)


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
                if isinstance(payload, bytes):
                    self.send_header("Content-Type", "text/plain")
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


def test_single_line_txt_titles_survive_restart_without_losing_json_title(project, api):
    _, data = project
    _, _, requests, _ = api
    multi = dict(episode("multi"), title="节目\r\n续行")
    separators = dict(episode("separators"), title="甲\t乙\u2028丙\u2029丁")
    empty = dict(episode("empty"), title="")
    state_path = write_episodes(project, multi, separators, empty)
    rows = [dict(task_record(ep["eid"], ep["eid"]), status="success", title=ep["title"],
                 view_url=f"https://fixture/view/{ep['eid']}") for ep in (multi, separators, empty)]
    original_state = json.dumps({row["eid"]: row for row in rows}).encode()
    state_path.write_bytes(original_state)
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    expected_txt = ("https://fixture/view/multi\t节目  续行\n"
                    "https://fixture/view/separators\t甲 乙 丙 丁\n"
                    "https://fixture/view/empty\t\n").encode()

    first = subprocess.run(**cli(project), capture_output=True, timeout=4)

    assert first.returncode == 0, first.stderr
    produced_json = view_json.read_bytes()
    assert json.loads(produced_json) == rows
    assert view_txt.read_bytes() == expected_txt

    restarted = subprocess.run(**cli(project), capture_output=True, timeout=4)

    assert restarted.returncode == 0, restarted.stderr
    assert view_json.read_bytes() == produced_json
    assert view_txt.read_bytes() == expected_txt
    assert state_path.read_bytes() == original_state
    assert requests == []


@pytest.mark.parametrize("has_json", [True, False], ids=["with-json", "txt-only"])
def test_upgrades_crlf_title_from_baseline_publisher(project, api, has_json):
    _, data = project
    base, _, requests, _ = api
    title = "旧标题\r\n续行｜VOL.236"
    ep = dict(episode("a"), title="节目单已改名" if has_json else title)
    state_path = write_episodes(project, ep)
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    # a5087e3 的真实 write_outputs 字节：JSON 保留转义，TXT 含物理 CRLF。
    legacy_json = ('[\n  {\n    "status": "success",\n    "task_id": "old",\n    "view_token": "old",\n'
                   '    "view_url": "https://fixture/view/old",\n    "attempts": 1,\n'
                   '    "title": "旧标题\\r\\n续行｜VOL.236",\n    "pubDate": "2026-01-01",\n'
                   '    "eid": "a"\n  }\n]').encode()
    view_txt.write_bytes("https://fixture/view/old\t旧标题\r\n续行｜VOL.236\n".encode())
    if has_json:
        view_json.write_bytes(legacy_json)

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert result.returncode == 0, result.stderr
    assert requests == [] and not state_path.exists()
    expected = json.loads(legacy_json) if has_json else [
        dict(eid="a", status="success", view_url="https://fixture/view/old", title=title)]
    assert json.loads(view_json.read_bytes()) == expected
    assert view_txt.read_bytes() == "https://fixture/view/old\t旧标题  续行｜VOL.236\n".encode()


@pytest.mark.parametrize("collision", [False, True], ids=["single-line-match", "exact-and-single-line-collide"])
def test_txt_only_recovers_single_line_title_published_by_step_two(project, api, collision):
    _, data = project
    base, replies, requests, _ = api
    ep = dict(episode("a", 2), title="甲\t乙｜VOL.236")
    state_path = write_episodes(project, ep)
    record = dict(ep, status="success", view_url="https://fixture/view/a")
    state_path.write_text(json.dumps({ep["eid"]: record}), encoding="utf-8")
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    produced = subprocess.run(**cli(project), capture_output=True, timeout=4)
    assert produced.returncode == 0, produced.stderr
    assert json.loads(view_json.read_bytes()) == [record]
    published_txt = "https://fixture/view/a\t甲 乙｜VOL.236\n".encode()
    assert view_txt.read_bytes() == published_txt
    view_json.unlink()
    state_path.unlink()
    expected = dict(eid="a", status="success", view_url=record["view_url"], title=ep["title"])
    if collision:
        write_episodes(project, ep, dict(episode("exact"), title="甲 乙｜VOL.236"))
        expected.update(eid=f"legacy-view:{record['view_url']}", title="甲 乙｜VOL.236")
        replies.extend([accepted("exact"), status("done"), accepted("a"), status("done")])

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert result.returncode == 0, result.stderr
    rows = json.loads(view_json.read_bytes())
    assert rows[0] == expected
    if collision:
        assert_posts(requests, "exact", "a")
        state = json.loads(state_path.read_bytes())
        assert state["a"]["view_url"] == f"{base}/view/view-a"
        assert state["exact"]["view_url"] == f"{base}/view/view-exact"
        assert state[expected["eid"]] == expected
        assert [row["eid"] for row in rows] == [expected["eid"], "exact", "a"]
        assert view_txt.read_bytes() == published_txt + (
            f"{base}/view/view-exact\t甲 乙｜VOL.236\n{base}/view/view-a\t甲 乙｜VOL.236\n").encode()
    else:
        assert requests == [] and not state_path.exists()
        assert rows == [expected]
        assert view_txt.read_bytes() == published_txt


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


@pytest.mark.parametrize("legacy_eid", [None, "legacy-view:https://fixture/view/a"],
                         ids=["missing-eid-first", "synthetic-eid-first"])
def test_duplicate_view_url_recovers_explicit_eid_without_submitting(project, api, legacy_eid):
    _, data = project
    base, _, requests, _ = api
    ep = episode("a")
    state_path = write_episodes(project, ep)
    view_json = data / "episodes" / "view_urls.json"
    url = "https://fixture/view/a"
    first = dict(view_url=url, title=ep["title"], pubDate=ep["pubDate"], source="first")
    if legacy_eid is not None:
        first["eid"] = legacy_eid
    explicit = dict(view_url=url, eid=ep["eid"], title="另一标题", extra="retained")
    view_json.write_text(json.dumps([first, explicit]), encoding="utf-8")

    recovered = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert recovered.returncode == 0, recovered.stderr
    assert requests == [] and not state_path.exists()
    assert json.loads(view_json.read_bytes()) == [dict(first, eid="a", status="success", extra="retained")]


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
    old[0]["title"] = "旧\t标题\u2028后\u2029续"
    old[-1]["title"] = ""
    playlist = old[:-1] + ([episode("new")] if checkpoint else [])
    state_path = write_episodes(project, *playlist)
    original_state = json.dumps({"new": task_record("new", "t")}).encode()
    if checkpoint:
        state_path.write_bytes(original_state)
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    links = [(f"https://fixture/view/{ep['eid']}", ep["title"]) for ep in old]
    original_links = "".join(f"{url}\t{title}\n" for url, title in links).encode()
    expected_txt = original_links.replace("旧\t标题\u2028后\u2029续".encode(), "旧 标题 后 续".encode())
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
        assert before_poll == [(view_json.read_bytes(), expected_txt)]
    else:
        assert result.returncode == 0, result.stderr
        assert requests == [] and not state_path.exists()
    rows = json.loads(view_json.read_bytes())
    assert [(row["view_url"], row["title"], row["status"]) for row in rows] == [
        (url, title, "success") for url, title in links]
    assert [row["eid"] for row in rows[:-1]] == [ep["eid"] for ep in old[:-1]]
    assert view_txt.read_bytes() == expected_txt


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
    txt_only = [dict(eid=row["eid"], view_url=row["view_url"], title=row["title"], status="success")
                for row in published if row["view_url"] != structured["view_url"]]
    txt_only[-1]["eid"] = f"legacy-view:{txt_only[-1]['view_url']}"
    expected_urls = list(dict.fromkeys([structured["view_url"], *(row["view_url"] for row in published)]))
    assert len(expected_urls) == (235 if overlap == "episode" else 234)
    expected_rows = [structured, *txt_only]
    output = (view_json.read_bytes(), view_txt.read_bytes())
    assert [row["view_url"] for row in json.loads(output[0])] == expected_urls
    assert [line.split("\t", 1)[0] for line in output[1].decode().split("\n")[:-1]] == expected_urls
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
    old = dict(task_record("old", "o", day=3), status="success", view_url="https://fixture/view/o")
    older = dict(task_record("older", "earliest"), status="success", view_url="https://fixture/view/earliest")
    state_path.write_text(json.dumps({"inflight": task_record("inflight", "t"), "known": known}),
                          encoding="utf-8")
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    view_json.write_text(json.dumps([old, older, dict(old, source="history", title="另一个标题")]),
                         encoding="utf-8")
    view_txt.write_text(f"{older['view_url']}\t{older['title']}\n{old['view_url']}\t{old['title']}\n",
                        encoding="utf-8")
    before_poll = []

    def forbidden():
        before_poll.append((view_json.read_bytes(), view_txt.read_bytes()))
        return 403, {}

    replies.append(forbidden)
    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert result.returncode == 1 and "GET /api/task/ http=403" in result.stderr
    assert [(method, path) for method, path, *_ in requests] == [("GET", "/api/task/t")]
    [(published_json, published_txt)] = before_poll
    assert json.loads(published_json) == [dict(old, source="history"), older, known]
    assert published_txt == (
        "https://fixture/view/o\t节目 old\nhttps://fixture/view/earliest\t节目 older\n"
        "https://fixture/view/k\t节目 known\n").encode()


@pytest.mark.parametrize("same_url", [False, True], ids=["new-url", "same-url"])
@pytest.mark.parametrize(("checkpoint", "legacy"), [
    ("inflight", False), ("inflight", True), ("submitting", False), ("failed", False),
], ids=["inflight-with-eid", "inflight-legacy", "submitting", "failed"])
def test_success_updates_its_url_without_removing_same_episode_history(project, api, checkpoint, legacy, same_url):
    _, data = project
    base, replies, requests, _ = api
    state_path = write_episodes(project, episode("a"))
    task = task_record("a", "new")
    initial = task if checkpoint == "inflight" else dict(intent_record("a"), status=checkpoint)
    state_path.write_text(json.dumps({"a": initial}), encoding="utf-8")
    new_url = f"{base}/view/view-new"
    old = dict(task_record("a", "old"), status="success", source="history",
               view_url=new_url if same_url else "https://fixture/view/old")
    txt_only = dict(eid="a", status="success", view_url="https://fixture/view/txt", title=old["title"])
    row = dict(old)
    if legacy:
        del row["eid"]
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    view_json.write_text(json.dumps([row]), encoding="utf-8")
    original_txt = f"{old['view_url']}\t旧标题\n{txt_only['view_url']}\t{txt_only['title']}\n".encode()
    view_txt.write_bytes(original_txt)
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
    historical = [old, txt_only]
    assert [(json.loads(js), txt) for js, txt in observed] == [
        (historical, "".join(f"{row['view_url']}\t{row['title']}\n" for row in historical).encode())] * 2
    new = dict(task, status="success", view_url=new_url)
    final_state = state_path.read_bytes()
    assert json.loads(final_state) == {"a": new}
    expected = [{**old, **new}, txt_only] if same_url else [*historical, new]
    final_json, final_txt = view_json.read_bytes(), view_txt.read_bytes()
    assert json.loads(final_json) == expected
    assert final_txt == "".join(f"{row['view_url']}\t{row['title']}\n" for row in expected).encode()

    restarted = subprocess.run(**cli(project), capture_output=True, timeout=4)

    assert restarted.returncode == 0, restarted.stderr
    assert json.loads(view_json.read_bytes()) == expected
    assert view_txt.read_bytes() == final_txt
    assert state_path.read_bytes() == final_state


@pytest.mark.parametrize("checkpoint", ["missing", "empty", "unrelated"])
def test_missing_checkpoint_refuses_to_recover_one_of_multiple_explicit_urls(project, api, checkpoint):
    _, data = project
    base, replies, requests, _ = api
    ep = episode("a")
    state_path = write_episodes(project, ep)
    current_task = task_record("a", "current")
    state_path.write_text(json.dumps({"a": current_task}), encoding="utf-8")
    old = dict(task_record("a", "old"), status="success", view_url=f"{base}/view/view-old")
    current = dict(current_task, status="success", view_url=f"{base}/view/view-current")
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    view_json.write_text(json.dumps([old]), encoding="utf-8")
    replies.append(status("done"))

    produced = subprocess.run(**cli(project, base), capture_output=True, timeout=4)
    assert produced.returncode == 0, produced.stderr
    assert [(method, path) for method, path, *_ in requests] == [("GET", "/api/task/current")]
    state_bytes = state_path.read_bytes()
    assert json.loads(state_bytes) == {"a": current}
    projection = view_json.read_bytes(), view_txt.read_bytes()
    assert json.loads(projection[0]) == [old, current]
    assert projection[1] == "".join(f"{row['view_url']}\t{row['title']}\n" for row in (old, current)).encode()
    requests.clear()

    resumed = subprocess.run(**cli(project, base), capture_output=True, timeout=4)
    assert resumed.returncode == 0, resumed.stderr
    assert requests == [] and state_path.read_bytes() == state_bytes
    assert (view_json.read_bytes(), view_txt.read_bytes()) == projection
    if checkpoint == "missing":
        state_path.unlink()
        original = None
    else:
        partial = {} if checkpoint == "empty" else {"other": dict(intent_record("other"), status="failed")}
        original = json.dumps(partial, indent=4).encode() + b"\n"
        state_path.write_bytes(original)
    write_episodes(project, ep, episode("pending", 2))

    failed = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert failed.returncode == 1
    assert "ambiguous_transcribe_view_recovery: eid='a' has multiple view URLs" in failed.stderr
    diagnostic = "is missing" if checkpoint == "missing" else "has no record for that eid"
    assert f"submit_state.json {diagnostic}" in failed.stderr and "Traceback" not in failed.stderr
    assert requests == []
    if original is None:
        assert not state_path.exists()
    else:
        assert state_path.read_bytes() == original
    assert (view_json.read_bytes(), view_txt.read_bytes()) == projection


@pytest.mark.parametrize("consumer_checkpoint", ["current", "missing", "no-url", "unlisted-url"])
def test_fetch_uses_current_success_without_overwriting_from_same_episode_history(project, api, consumer_checkpoint):
    _, data = project
    base, replies, requests, _ = api
    ep = dict(episode("a"), title="节目｜VOL.236")
    state_path = write_episodes(project, ep)
    task = dict(task_record("a", "current"), title=ep["title"])
    state_path.write_text(json.dumps({"a": task}), encoding="utf-8")
    current = dict(task, status="success", view_url=f"{base}/view/view-current")
    older = dict(current, task_id="older", view_token="view-older", view_url=f"{base}/view/view-older")
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    view_json.write_text(json.dumps([current, older]), encoding="utf-8")
    body_current, body_older = "当前校对稿\n".encode(), "旧校对稿\n".encode()
    replies.extend([status("completed"), (200, body_current), (200, body_older)])

    produced = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert produced.returncode == 0, produced.stderr
    assert json.loads(state_path.read_bytes()) == {"a": current}
    projection = view_json.read_bytes(), view_txt.read_bytes()
    assert json.loads(projection[0]) == [current, older]
    assert projection[1] == "".join(f"{row['view_url']}\t{row['title']}\n" for row in (current, older)).encode()
    if consumer_checkpoint == "missing":
        state_path.unlink()
    elif consumer_checkpoint == "no-url":
        state_path.write_text('{"a":{"status":"success"}}', encoding="utf-8")
    elif consumer_checkpoint == "unlisted-url":
        state_path.write_text(json.dumps({"a": dict(current, view_url=f"{base}/view/unlisted")}), encoding="utf-8")

    fetched = subprocess.run(**fetch_cli(project, base))

    transcripts = data / "transcripts"
    expected_paths = ["/api/task/current"]
    if consumer_checkpoint == "current":
        assert fetched.returncode == 0, fetched.stderr
        assert (transcripts / "236_节目.txt").read_bytes() == body_current
        assert json.loads((transcripts / ".transcript_meta.json").read_bytes()) == {
            "236_节目.txt": {key: current[key] for key in ("eid", "title", "view_url")},
        }
        expected_paths.append("/view/view-current?raw=calibrated")
    else:
        error = {
            "missing": "vol_num conflict: 236",
            "no-url": f"[fatal] invalid_submit_state: {state_path}",
            "unlisted-url": "stale_views_missing_success_url: eid='a'",
        }[consumer_checkpoint]
        assert fetched.returncode == 1 and error in fetched.stderr
        assert list(transcripts.iterdir()) == []
    assert [(method, path) for method, path, *_ in requests] == [("GET", path) for path in expected_paths]
    assert (view_json.read_bytes(), view_txt.read_bytes()) == projection


@pytest.mark.parametrize("legacy", [False, True], ids=["explicit-eid", "legacy-view-eid"])
def test_fetch_refuses_single_stale_link_when_success_checkpoint_is_ahead(project, api, legacy):
    _, data = project
    base, replies, requests, _ = api
    ep = dict(episode("a"), title="节目｜VOL.236")
    state_path = write_episodes(project, *([] if legacy else [ep]))
    old = dict(task_record("a", "old"), title=ep["title"], status="success", view_url=f"{base}/view/view-old")
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    old_line = f"{old['view_url']}\t{old['title']}\n".encode()
    if legacy:
        # 真实发布者无法从旧 TXT 恢复集 ID 时，会发布合成 ID。
        view_txt.write_bytes(old_line)
        old_row = {key: old[key] for key in ("title", "status", "view_url")}
        old_row["eid"] = f"legacy-view:{old['view_url']}"
    else:
        state_path.write_text(json.dumps({"a": old}), encoding="utf-8")
        old_row = old
    produced = subprocess.run(**cli(project), capture_output=True, timeout=4)
    assert produced.returncode == 0, produced.stderr
    old_projection = view_json.read_bytes(), view_txt.read_bytes()
    assert json.loads(old_projection[0]) == [old_row]
    assert old_projection[1] == old_line
    if legacy:
        write_episodes(project, ep)
        # 同一 URL 已列入旧清单时，真实 ID 与合成 ID 不同也不算过期。
        state_path.write_text(json.dumps({"a": old}), encoding="utf-8")

    old_body = "现有校对稿\n".encode()
    replies.append((200, old_body))
    fetched_old = subprocess.run(**fetch_cli(project, base))
    assert fetched_old.returncode == 0, fetched_old.stderr
    transcript = data / "transcripts" / "236_节目.txt"
    meta = transcript.with_name(".transcript_meta.json")
    assert transcript.read_bytes() == old_body
    original_meta = meta.read_bytes()

    task = dict(task_record("a", "current"), title=ep["title"])
    state_path.write_text(json.dumps({"a": task}), encoding="utf-8")
    replies.append(status("done"))
    produced = subprocess.run(**cli(project, base), capture_output=True, timeout=4)
    assert produced.returncode == 0, produced.stderr
    checkpoint = state_path.read_bytes()
    current = dict(task, status="success", view_url=f"{base}/view/view-current")
    expected_state = {"a": current}
    if legacy:
        expected_state[old_row["eid"]] = old_row
    assert json.loads(checkpoint) == expected_state
    assert json.loads(view_json.read_bytes()) == [old_row, current]
    # 模拟步骤 2 在新检查点落盘后、旧清单被替换前退出。
    view_json.write_bytes(old_projection[0])
    view_txt.write_bytes(old_projection[1])
    replies.append((200, "不应下载的旧稿\n".encode()))

    failed = subprocess.run(**fetch_cli(project, base, "--force"))

    assert failed.returncode == 1 and "stale_views_missing_success_url: eid='a'" in failed.stderr
    assert "Traceback" not in failed.stderr
    assert [(method, path) for method, path, *_ in requests] == [
        ("GET", "/view/view-old?raw=calibrated"), ("GET", "/api/task/current"),
    ]
    assert state_path.read_bytes() == checkpoint
    assert (view_json.read_bytes(), view_txt.read_bytes()) == old_projection
    assert transcript.read_bytes() == old_body and meta.read_bytes() == original_meta
    assert set(transcript.parent.iterdir()) == {transcript, meta}


@pytest.mark.parametrize(("title", "filename"), [("节目｜VOL.236", "236_节目.txt"), ("节目", "001_节目.txt")],
                         ids=["vol-title", "unnumbered-title"])
@pytest.mark.parametrize("legacy_unlisted", [False, True], ids=["first-migration", "legacy-unlisted"])
def test_fetch_does_not_assign_ambiguous_legacy_transcript_to_current_link(project, api, legacy_unlisted, title, filename):
    _, data = project
    base, replies, requests, _ = api
    ep = dict(episode("a"), title=title)
    state_path = write_episodes(project, ep)
    old = dict(task_record("a", "old"), title=ep["title"], status="success", view_url=f"{base}/view/view-old")
    state_path.write_text(json.dumps({"a": old}), encoding="utf-8")
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    transcripts = data / "transcripts"
    transcript, meta = transcripts / filename, transcripts / ".transcript_meta.json"
    fetch = fetch_cli(project, base)
    submitted = subprocess.run(**cli(project), capture_output=True, timeout=4)
    assert submitted.returncode == 0, submitted.stderr
    old_projection = view_json.read_bytes()
    assert json.loads(old_projection) == [old]
    old_body, current_body = "旧校对稿\n".encode(), "当前校对稿\n".encode()
    replies.append((200, old_body))
    fetched_old = subprocess.run(**fetch)
    assert fetched_old.returncode == 0, fetched_old.stderr
    assert transcript.read_bytes() == old_body
    meta.unlink()  # 模拟仍有真实旧稿、但缺少来源侧车的旧版本工作目录。

    if legacy_unlisted:
        # 模拟还没有步骤 2 检查点的旧目录；保留成功检查点时空清单会被判过期。
        state_path.unlink()
        view_json.write_bytes(b"[]")
        migrated = subprocess.run(**fetch)
        assert migrated.returncode == 0, migrated.stderr
        assert json.loads(meta.read_bytes()) == {
            "legacy_unlisted": {transcript.name: {"sha256": hashlib.sha256(old_body).hexdigest()}},
        }
        assert transcript.read_bytes() == old_body
        view_json.write_bytes(old_projection)

    current_task = dict(task_record("a", "current"), title=ep["title"])
    state_path.write_text(json.dumps({"a": current_task}), encoding="utf-8")
    replies.extend([status("done"), (200, current_body)])
    produced = subprocess.run(**cli(project, base), capture_output=True, timeout=4)
    assert produced.returncode == 0, produced.stderr
    current = dict(current_task, status="success", view_url=f"{base}/view/view-current")
    assert json.loads(state_path.read_bytes()) == {"a": current}
    assert json.loads(view_json.read_bytes()) == [old, current]
    assert view_txt.read_bytes() == "".join(f"{row['view_url']}\t{row['title']}\n" for row in (old, current)).encode()

    fetched_current = subprocess.run(**fetch)
    assert fetched_current.returncode == 0, fetched_current.stderr
    assert transcript.read_bytes() == current_body
    assert set(transcripts.glob("*.txt")) == {transcript}
    current_source = {key: current[key] for key in ("eid", "title", "view_url")}
    assert json.loads(meta.read_bytes()) == {transcript.name: current_source}

    reused_current = subprocess.run(**fetch)
    assert reused_current.returncode == 0, reused_current.stderr
    assert [(method, path) for method, path, *_ in requests] == [
        ("GET", "/view/view-old?raw=calibrated"), ("GET", "/api/task/current"),
        ("GET", "/view/view-current?raw=calibrated"),
    ]


@pytest.mark.parametrize("damaged", [
    pytest.param(b"[]", id="top-level-array"),
    pytest.param(b'{"a":"bad"}', id="record-string"),
    pytest.param(b'{"a":{"status":7}}', id="status-number"),
    pytest.param(b'{"a":{"status":"success","view_url":null}}', id="url-null"),
    pytest.param(b'{"a":{"status":"failed"},"a":{"status":"failed"}}', id="duplicate-eid"),
    pytest.param(b'{"a":{"status":"failed","status":"failed"}}', id="duplicate-status"),
    pytest.param(b'{"a":{}}', id="status-missing"),
    pytest.param(b'{"a":{"status":"typo"}}', id="status-unknown"),
    pytest.param(b'{"a":{"status":"success"}}', id="success-url-missing"),
    pytest.param(b'{"a":{"status":"success","view_url":"  "}}', id="success-url-blank"),
    pytest.param(b'{"a":{"status":"inflight","task_id":"task","view_token":"view","attempts":0}}',
                 id="inflight-attempts-invalid"),
    pytest.param(b'{"a":{"status":"inflight","task_id":"bad id","view_token":"view","attempts":1}}',
                 id="inflight-identifier-invalid"),
    pytest.param(b"{", id="invalid-json"),
    pytest.param(b"\xff", id="invalid-utf8"),
])
def test_fetch_rejects_invalid_submit_state_before_touching_outputs(project, api, damaged):
    _, data = project
    base, replies, requests, _ = api
    ep = dict(episode("a"), title="节目｜VOL.236")
    state_path = write_episodes(project, ep)
    old = dict(task_record("a", "old"), title=ep["title"], status="success", view_url=f"{base}/view/view-old")
    state_path.write_text(json.dumps({"a": old}), encoding="utf-8")
    produced = subprocess.run(**cli(project), capture_output=True, timeout=4)
    assert produced.returncode == 0, produced.stderr
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    projection = view_json.read_bytes(), view_txt.read_bytes()
    assert json.loads(projection[0]) == [old]
    assert projection[1] == f"{old['view_url']}\t{old['title']}\n".encode()
    transcript = data / "transcripts" / "236_节目.txt"
    original = "保留现有稿件\n".encode()
    transcript.write_bytes(original)
    state_path.write_bytes(damaged)
    replies.append((200, "不应下载的稿件\n".encode()))

    failed = subprocess.run(**fetch_cli(project, base, "--force"))

    assert failed.returncode == 1 and failed.stderr.strip() == f"[fatal] invalid_submit_state: {state_path}"
    assert requests == []
    assert state_path.read_bytes() == damaged
    assert (view_json.read_bytes(), view_txt.read_bytes()) == projection
    assert transcript.read_bytes() == original and set(transcript.parent.iterdir()) == {transcript}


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


@pytest.mark.parametrize("checkpoint", [None, b"{}\n", b'{"truncated":'],
                         ids=["no-checkpoint", "with-checkpoint", "unreadable-checkpoint"])
@pytest.mark.parametrize("bad_base", ["not-a-url", "ftp://fixture", "https:///path", "https://:80",
                                     "https://fixture:bad", "https://fixture:65536", "https://fixture:",
                                     "http://127.0.0.1%3Abad",
                                     "https://<your-transcribe-host>", "{base}/path>", " {base}",
                                     "{base}#view", "{base}#", "{base}?", "{base}?tenant=demo"],
                         ids=["not-url", "wrong-scheme", "no-host", "empty-host-with-port",
                              "invalid-port", "out-of-range-port", "empty-port", "encoded-invalid-port",
                              "placeholder-host", "angle-in-path", "leading-space", "fragment", "empty-fragment",
                              "empty-query", "tenant-query"])
def test_invalid_api_base_halts_before_writing_intent_or_views(project, api, checkpoint, bad_base):
    _, data = project
    base, _, requests, _ = api
    bad_base = bad_base.format(base=base)
    state_path = write_episodes(project, episode("a"))
    if checkpoint is not None:
        state_path.write_bytes(checkpoint)
    views = {data / "episodes" / "view_urls.json": b'[{"view_url":"https://fixture/view/old"}]\n',
             data / "episodes" / "view_urls.txt": b"https://fixture/view/old\t\n"}
    for path, content in views.items():
        path.write_bytes(content)

    result = subprocess.run(**cli(project, bad_base, http_proxy=base, https_proxy=base),
                            capture_output=True, timeout=4)

    assert result.returncode == 1
    assert "invalid TRANSCRIBE_API_BASE" in result.stderr
    assert requests == []
    if checkpoint is not None:
        assert state_path.read_bytes() == checkpoint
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


@pytest.mark.parametrize(("method", "payload", "diagnostic"), [
    pytest.param("POST", b"not JSON", "expected valid JSON", id="post-invalid-json"),
    pytest.param("POST", [], "expected a JSON object", id="post-not-object"),
    pytest.param("POST", {"code": 202.0}, "expected an integer code", id="post-invalid-code"),
    pytest.param("POST", {"code": 202}, "expected a data object", id="post-no-data"),
    pytest.param("POST", {"code": 202, "data": []}, "expected a data object", id="post-invalid-data"),
    pytest.param("POST", {"code": 202, "data": {"view_token": "view"}}, "data.task_id", id="post-no-task-id"),
    pytest.param("POST", {"code": 202, "data": {"task_id": 42, "view_token": "view"}}, "data.task_id",
                 id="post-invalid-task-id"),
    pytest.param("POST", {"code": 202, "data": {"task_id": "", "view_token": "view"}}, "data.task_id",
                 id="post-empty-task-id"),
    pytest.param("POST", {"code": 202, "data": {"task_id": "task"}}, "data.view_token", id="post-no-view-token"),
    pytest.param("GET", b"not JSON", "expected valid JSON", id="get-invalid-json"),
    pytest.param("GET", [], "expected a JSON object", id="get-not-object"),
    pytest.param("GET", {"status": "done"}, "expected a data object", id="get-no-data"),
    pytest.param("GET", {"data": []}, "expected a data object", id="get-invalid-data"),
    pytest.param("GET", {"data": {}}, "data.status", id="get-no-status"),
    pytest.param("GET", {"data": {"status": []}}, "data.status", id="get-invalid-status"),
    pytest.param("GET", {"data": {"status": ""}}, "data.status", id="get-empty-status"),
])
def test_malformed_success_response_preserves_checkpoint_and_outputs(project, api, method, payload, diagnostic):
    _, data = project
    base, replies, requests, _ = api
    previous = dict(task_record("previous", "old"), status="success", view_url=f"{base}/view/view-old")
    state_path = write_episodes(project, episode("previous"))
    state = {"previous": previous}
    state_path.write_text(json.dumps(state), encoding="utf-8")
    produced = subprocess.run(**cli(project), capture_output=True, timeout=4)
    assert produced.returncode == 0, produced.stderr
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    projection = view_json.read_bytes(), view_txt.read_bytes()
    assert json.loads(projection[0]) == [previous]
    assert projection[1] == f"{previous['view_url']}\t{previous['title']}\n".encode()
    write_episodes(project, episode("previous"), episode("a"), episode("b", 2))
    if method == "GET":
        state["a"] = task_record("a", "original")
        original = json.dumps(state).encode()
        state_path.write_bytes(original)
        path, endpoint = "/api/task/original", "/api/task/"
    else:
        state["a"] = intent_record("a")
        path = endpoint = POST
    replies.append((200, payload))

    result = subprocess.run(**cli(project, base, POLL_TIMEOUT="0"), capture_output=True, timeout=4)

    assert result.returncode == 1
    assert f"invalid_transcribe_response: {method} {endpoint}:" in result.stderr
    assert diagnostic in result.stderr and "Traceback" not in result.stderr
    assert [(verb, route) for verb, route, *_ in requests] == [(method, path)]
    assert requests[0][-1] == state_path.read_bytes()
    assert json.loads(state_path.read_bytes()) == state
    if method == "GET":
        assert state_path.read_bytes() == original
    else:
        assert_posts(requests, "a")
    assert (view_json.read_bytes(), view_txt.read_bytes()) == projection


@pytest.mark.parametrize(("field", "value"), [
    ("task_id", "bad id"), ("task_id", "  "), ("view_token", "x\nbad"), ("task_id", "a\rb"),
    ("view_token", "a\tb"), ("view_token", "a\u2003b"), ("view_token", "a\x7fb"), ("task_id", "a\x00b"),
    ("task_id", "a/b"), ("view_token", "a?b"), ("view_token", "a#b"), ("task_id", "a%2Fb"),
    ("view_token", "a\\b"), ("task_id", ".."),
], ids=["space", "blank", "lf", "cr", "tab", "unicode-space", "del", "nul",
        "slash", "query", "fragment", "percent", "backslash", "dot-segment"])
@pytest.mark.parametrize("source", ["post", "get", "checkpoint"])
def test_unsafe_identifiers_preserve_views_and_keep_post_intent(project, api, source, field, value):
    _, data = project
    base, replies, requests, _ = api
    previous = dict(task_record("previous", "old"), status="success", view_url=f"{base}/view/view-old")
    state_path = write_episodes(project, episode("previous"))
    state = {"previous": previous}
    state_path.write_text(json.dumps(state), encoding="utf-8")
    produced = subprocess.run(**cli(project), capture_output=True, timeout=4)
    assert produced.returncode == 0, produced.stderr
    view_json, view_txt = (data / "episodes" / f"view_urls.{suffix}" for suffix in ("json", "txt"))
    original_view = view_json.read_bytes() + b"\n"
    assert json.loads(original_view) == [previous]
    assert view_txt.read_bytes() == f"{previous['view_url']}\t{previous['title']}\n".encode()
    view_json.write_bytes(original_view)
    view_txt.unlink()  # 步骤 2 会先修复投影；非法回执不能把修复留在盘上。

    write_episodes(project, episode("previous"), episode("a"), episode("b", 2))
    task = task_record("a", "original")
    if source == "post":
        state["a"] = dict(intent_record("a"), status="failed")
        _, payload = accepted("new")
        payload["data"][field] = value
        replies.extend([(200, payload), status("done")])
        expected = [("POST", POST)]
    elif source == "get":
        state["a"] = task
        replies.append((200, {"data": {"status": "done", field: value}}))
        expected = [("GET", "/api/task/original")]
    else:
        state["a"] = dict(task, **{field: value})
        expected = []
    original_state = json.dumps(state, indent=4).encode() + b"\n"
    state_path.write_bytes(original_state)

    result = subprocess.run(**cli(project, base, POLL_TIMEOUT="0"), capture_output=True, timeout=4)

    assert result.returncode == 1 and "invalid_transcribe_response:" in result.stderr
    assert f"data.{field}" in result.stderr and "Traceback" not in result.stderr
    assert [(method, path) for method, path, *_ in requests] == expected
    assert view_json.read_bytes() == original_view and not view_txt.exists()
    if source == "post":
        assert_posts(requests, "a")
        checkpoint = requests[0][-1]
        assert json.loads(checkpoint) == {**state, "a": intent_record("a")}
        assert state_path.read_bytes() == checkpoint

        restarted = subprocess.run(**cli(project, base, POLL_TIMEOUT="0"), capture_output=True, timeout=4)

        assert restarted.returncode == 1 and "submitting_state_requires_confirm: eids=['a']" in restarted.stderr
        assert "--retry-unknown" in restarted.stderr
        assert [(method, path) for method, path, *_ in requests] == expected
        assert state_path.read_bytes() == checkpoint
    else:
        if source == "get":
            assert requests[0][-1] == original_state
        assert state_path.read_bytes() == original_state


@pytest.mark.parametrize("code", [200, 202])
def test_unsafe_post_identifier_creates_only_intent_and_blocks_restart(project, api, code):
    _, data = project
    base, replies, requests, _ = api
    state_path = write_episodes(project, episode("a"))
    _, payload = accepted("bad id")
    replies.extend([(code, dict(payload, code=code)), accepted("unexpected"), status("done")])

    result = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert result.returncode == 1 and "invalid_transcribe_response: POST /api/transcribe:" in result.stderr
    assert "data.task_id" in result.stderr and "Traceback" not in result.stderr
    assert_posts(requests, "a")
    assert len(requests) == 1
    checkpoint = requests[0][-1]
    assert json.loads(checkpoint) == {"a": intent_record("a")}
    assert state_path.read_bytes() == checkpoint
    assert not any((data / "episodes").glob("view_urls.*"))

    restarted = subprocess.run(**cli(project, base), capture_output=True, timeout=4)

    assert restarted.returncode == 1 and "submitting_state_requires_confirm: eids=['a']" in restarted.stderr
    assert "--retry-unknown" in restarted.stderr
    assert len(requests) == 1
    assert state_path.read_bytes() == checkpoint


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
