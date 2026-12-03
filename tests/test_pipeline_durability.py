"""运行真实流水线脚本，检查发布到磁盘和 HTTP 边界的实际内容。"""
import ast
import hashlib
import json
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

PIPELINE = Path(__file__).resolve().parents[1] / "pipeline"


@pytest.fixture
def project(tmp_path):
    shutil.copytree(PIPELINE, tmp_path / "pipeline")
    config = tmp_path / "config"
    config.mkdir()
    (config / "stub.json").write_text(json.dumps({
        "key": "stub", "total_episodes": 3, "name_normalization": {"规范名": ["误写"]},
    }), encoding="utf-8")
    data = tmp_path / "data/stub"
    for sub in ("episodes", "extracted", "transcripts"):
        (data / sub).mkdir(parents=True)
    return data


def run(data, step, *args, **env):
    env = {key: value for key, value in {"PODCAST": "stub", **env}.items() if value is not None}
    return subprocess.run(
        [sys.executable, f"pipeline/{step}.py", *args], cwd=data.parents[1],
        env=env, capture_output=True, text=True, timeout=10,
    )


def extract(data, vol, *, quotes=("",)):
    (data / f"extracted/{vol:03d}.json").write_text(json.dumps({
        "episode": {"title": f"第 {vol} 集"},
        "product": [{"name": f"推荐 {vol}", "quote": quote} for quote in quotes],
    }), encoding="utf-8")


def test_load_config_reads_dotenv_without_python_dotenv(project):
    root = project.parents[1]
    (root / "config/other.json").write_text('{"key":"other"}', encoding="utf-8")
    (root / ".env").write_text(
        "export PODCAST=other # select a podcast\n"
        "DOUBLE=\"keep # this\" # discard this\n"
        "SINGLE='keep # this' # discard this\n"
        "BARE=keep#this # discard this\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-S", "-c", "import json, os, _common as C; "
         "print(json.dumps([C.load_config()['key'], C.load_config('stub')['key'], "
         "os.environ['DOUBLE'], os.environ['SINGLE'], os.environ['BARE']]))"],
        cwd=root, env={"PYTHONPATH": "pipeline"}, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ["other", "stub", "keep # this", "keep # this", "keep#this"]


@pytest.mark.parametrize("dotenv", ["PODCAST=other\n", "export PODCAST=other # select other\n"],
                         ids=["plain", "export-comment"])
def test_pipeline_uses_dotenv_podcast_unless_overridden(project, dotenv):
    root = project.parents[1]
    (root / ".env").write_text(dotenv, encoding="utf-8")
    for key in ("feihua", "other"):
        data = project.with_name(key)
        shutil.copytree(project, data)
        (root / f"config/{key}.json").write_text(json.dumps({
            "key": key, "total_episodes": 1, "name_normalization": {key: ["误写"]},
            "city_coords": {key: {"lat": 1, "lng": 2}},
        }), encoding="utf-8")
        (data / "transcripts/001_demo.txt").write_text("误写", encoding="utf-8")
        (data / "extracted/001.json").write_text(json.dumps({
            "episode": {"vol": 1}, "product": [{"name": key, "quote": key}],
        }), encoding="utf-8")

    for env_key, selected in [(None, "other"), ("feihua", "feihua")]:
        data = project.with_name(selected)
        for step, args in [("4_normalize_names", ["--apply"]), ("6_aggregate", []),
                           ("7_geocode", ["--limit", "0"]), ("8_proofread", ["--build-inputs"])]:
            result = run(data, step, *args, PODCAST=env_key)
            assert result.returncode == 0, (step, result.stderr)
        assert (data / "transcripts/001_demo.txt").read_text(encoding="utf-8") == selected
        aggregate = json.loads((data / "recommendations_all.json").read_bytes())
        assert aggregate["podcast"]["key"] == selected
        assert aggregate["items"][0]["quote_unverified"] is False
        geo = json.loads((data / "geo.json").read_bytes())
        assert geo[selected]["status"] == "override"
        proofread = json.loads((data / "proofread/001.json").read_bytes())
        assert proofread["items"] == [
            {"id": "1-product-0", "category": "product", "name": selected, "quote": selected},
        ]


@pytest.fixture
def published(project):
    data = project
    (data / "transcripts/001_demo.txt").write_text("有效转录稿\n", encoding="utf-8")
    extract(data, 1, quotes=("有效转录稿",))
    extract(data, 2)
    result = run(data, "6_aggregate")
    assert result.returncode == 0, result.stderr
    out_json, out_md = (data / f"recommendations_all.{ext}" for ext in ("json", "md"))
    assert [ep["vol"] for ep in json.loads(out_json.read_bytes())["episodes"]] == [1, 2]
    assert b"VOL.001" in out_md.read_bytes()
    return out_json, out_md


@pytest.mark.parametrize("contents", ["missing", "empty", "archive-only", "directory-only"])
@pytest.mark.parametrize("args", [(), ("--allow-shrink",), ("--list-bad",)],
                         ids=["publish", "allow-shrink", "list-bad"])
def test_aggregate_requires_active_transcripts_and_preserves_publication(project, published, contents, args):
    before = [p.read_bytes() for p in published]
    transcripts = project / "transcripts"
    active = transcripts / "001_demo.txt"
    if contents == "archive-only":
        archive = transcripts / "archive"
        archive.mkdir()
        active.rename(archive / active.name)
    else:
        active.unlink()
        if contents == "missing":
            transcripts.rmdir()
        elif contents == "directory-only":
            (transcripts / "002_not_a_file.txt").mkdir()
    extract(project, 3)  # 若错误地继续发布，JSON 和 Markdown 都会变化。

    result = run(project, "6_aggregate", *args)

    assert result.returncode != 0, result.stdout
    assert result.stderr == f"[fatal] missing_or_empty_transcripts_dir: {transcripts}\n"
    assert [p.read_bytes() for p in published] == before


def test_aggregate_publishes_frontend_json_contract(project):
    (project / "transcripts/001_demo.txt").write_text("逐字推荐\n", encoding="utf-8")
    extract(project, 1, quotes=("逐字推荐",))
    (project / "extracted/002.json").write_text(json.dumps({"episode": {"title": "无推荐的单集"}}),
                                               encoding="utf-8")

    result = run(project, "6_aggregate")

    assert result.returncode == 0, result.stderr
    data = json.loads((project / "recommendations_all.json").read_bytes())
    assert {"podcast", "stats", "episodes", "items"} <= data.keys()
    assert data["podcast"]["key"] == "stub"
    assert data["episodes"] == [
        {"vol": 1, "title": "第 1 集", "pub_date": "", "description": "", "ep_url": ""},
        {"vol": 2, "title": "无推荐的单集", "pub_date": "", "description": "", "ep_url": ""},
    ]
    stats = data["stats"]
    assert stats["episodes_with_data"] == len(data["episodes"]) == 2
    assert stats["counts"] == {"place": 0, "product": 1, "media": 0}
    assert type(stats["total_items"]) is int
    assert stats["total_items"] == len(data["items"]) == 1
    row, = data["items"]
    expected = {
        "id": "1-product-0", "vol": 1, "ep_title": "第 1 集", "ep_url": "", "pub_date": "",
        "category": "product", "recommender": "", "verdict": "", "name": "推荐 1",
        "city_key": None, "display_city": None,
        "item": {"name": "推荐 1", "quote": "逐字推荐", "category": "未分类"},
    }
    assert type(row["vol"]) is int
    assert row["quote_unverified"] is False
    assert {key: row[key] for key in expected} == expected


def test_aggregate_rejects_lost_episode_at_same_count(project, published):
    before = [p.read_bytes() for p in published]
    (project / "extracted/001.json").unlink()
    extract(project, 3)
    rejected = run(project, "6_aggregate")
    assert rejected.returncode != 0
    assert "aggregate_shrink_rejected lost_vols=[1]" in rejected.stderr
    assert [p.read_bytes() for p in published] == before

    allowed = run(project, "6_aggregate", "--allow-shrink")
    assert allowed.returncode == 0, allowed.stderr
    out_json, out_md = published
    assert [ep["vol"] for ep in json.loads(out_json.read_bytes())["episodes"]] == [2, 3]
    assert b"VOL.001" not in out_md.read_bytes()
    assert b"VOL.003" in out_md.read_bytes()


def test_aggregate_rejects_truncated_transcript_and_reports_affected_episodes(project):
    extract(project, 1, quotes=("tail",))
    extract(project, 2, quotes=("other",) * 938)  # 无本地稿，不计入转录稿诊断。
    transcript = project / "transcripts/001_demo.txt"
    full = b"head\npart\npart\npart\ntail\n"
    transcript.write_bytes(full)
    published = [project / f"recommendations_all.{ext}" for ext in ("json", "md")]
    first = run(project, "6_aggregate")
    assert first.returncode == 0, first.stderr
    before = [p.read_bytes() for p in published]
    assert json.loads(before[0])["stats"]["quote_unverified"] == 938
    assert "transcript_unverified_episodes=" not in first.stderr

    truncated = full[:len(full) // 5]
    transcript.write_bytes(truncated)
    rejected = run(project, "6_aggregate")
    assert rejected.returncode != 0, rejected.stdout
    assert "aggregate_shrink_rejected" in rejected.stderr
    assert "quote_unverified=938->939" in rejected.stderr
    assert "quote_verified=1->0" in rejected.stderr
    assert "transcript_unverified_episodes=[1]" in rejected.stderr
    assert [p.read_bytes() for p in published] == before
    assert transcript.read_bytes() == truncated
    assert json.loads(before[0])["stats"]["transcript_unverified_episodes"] == []

    allowed = run(project, "6_aggregate", "--allow-shrink")
    assert allowed.returncode == 0, allowed.stderr
    assert "transcript_unverified_episodes=[1]" in allowed.stderr
    result = json.loads(published[0].read_bytes())
    assert result["stats"]["quote_unverified"] == 939
    assert result["stats"]["transcript_unverified_episodes"] == [1]
    assert result["items"][0]["quote_unverified"] is True
    assert published[1].read_bytes() != before[1]


@pytest.mark.parametrize("remaining, other", [(0, 935), (1, 934), (0, 939)],
                         ids=["939-to-935", "total-only", "episode-only"])
def test_aggregate_rejects_item_shrink_at_same_episode_set(project, remaining, other):
    (project / "transcripts/001_demo.txt").write_text("有效转录稿\n", encoding="utf-8")
    extract(project, 1, quotes=("",) * 4)
    extract(project, 2, quotes=("",) * 935)
    published = [project / f"recommendations_all.{ext}" for ext in ("json", "md")]
    first = run(project, "6_aggregate")
    assert first.returncode == 0, first.stderr
    before = [p.read_bytes() for p in published]
    old = json.loads(before[0])
    assert old["stats"]["total_items"] == 939
    assert sum(item["vol"] == 1 for item in old["items"]) == 4

    extract(project, 1, quotes=("",) * remaining)
    extract(project, 2, quotes=("",) * other)
    rejected = run(project, "6_aggregate")
    assert rejected.returncode != 0, rejected.stdout
    assert "aggregate_shrink_rejected lost_vols=[]" in rejected.stderr
    assert f"emptied_vols={[1] if remaining == 0 else []}" in rejected.stderr
    assert f"total_items=939->{remaining + other}" in rejected.stderr
    assert [p.read_bytes() for p in published] == before

    allowed = run(project, "6_aggregate", "--allow-shrink")
    assert allowed.returncode == 0, allowed.stderr
    result = json.loads(published[0].read_bytes())
    assert result["episodes"] == old["episodes"]
    assert result["stats"]["total_items"] == remaining + other
    assert sum(item["vol"] == 1 for item in result["items"]) == remaining
    assert published[1].read_bytes() != before[1]


@pytest.mark.parametrize("prior, current, unverified_vols, verified_vols", [
    ([(1, 0), (0, 2), (1, 0)], [(0, 1), (2, 0), (0, 1)], [1, 3], [1, 3]),
    ([(1, 0), (1, 2), (1, 0)], [(1, 1), (1, 0), (1, 1)], [1, 3], []),
    ([(2, 0), (1, 0), (1, 0)], [(1, 0), (2, 0), (1, 0)], [], [1]),
], ids=["cross-episode-cancellation", "unverified-increase-only", "verified-decrease-only"])
def test_aggregate_rejects_cross_episode_quote_cancellation(
    project, prior, current, unverified_vols, verified_vols,
):
    for vol, (verified, unverified) in enumerate(prior, 1):
        (project / f"transcripts/{vol:03d}_demo.txt").write_text("逐字引文\n", encoding="utf-8")
        extract(project, vol, quotes=("逐字引文",) * verified + ("复述引文",) * unverified)
    published = [project / f"recommendations_all.{ext}" for ext in ("json", "md")]
    first = run(project, "6_aggregate")
    assert first.returncode == 0, first.stderr
    before = [p.read_bytes() for p in published]
    old_stats = json.loads(before[0])["stats"]
    assert old_stats["quote_unverified"] == sum(unverified for _, unverified in prior)
    assert old_stats["transcript_unverified_episodes"] == [
        vol for vol, (_, unverified) in enumerate(prior, 1) if unverified
    ]

    for vol, (verified, unverified) in enumerate(current, 1):
        extract(project, vol, quotes=("逐字引文",) * verified + ("复述引文",) * unverified)
    rejected = run(project, "6_aggregate")
    assert rejected.returncode != 0, rejected.stdout
    assert "aggregate_shrink_rejected" in rejected.stderr
    assert f"quote_unverified_increased_vols={unverified_vols}" in rejected.stderr
    assert f"quote_verified_decreased_vols={verified_vols}" in rejected.stderr
    assert [p.read_bytes() for p in published] == before

    allowed = run(project, "6_aggregate", "--allow-shrink")
    assert allowed.returncode == 0, allowed.stderr
    result = json.loads(published[0].read_bytes())
    assert [ep["vol"] for ep in result["episodes"]] == [1, 2, 3]
    assert result["stats"]["total_items"] == old_stats["total_items"]
    assert result["stats"]["quote_unverified"] == old_stats["quote_unverified"]
    assert result["stats"]["transcript_unverified_episodes"] == unverified_vols


def test_aggregate_allows_unverified_quote_from_new_episode(project):
    for vol in (1, 2):
        (project / f"transcripts/{vol:03d}_demo.txt").write_text("逐字引文\n", encoding="utf-8")
    extract(project, 1, quotes=("逐字引文",))
    out_json = project / "recommendations_all.json"
    first = run(project, "6_aggregate")
    assert first.returncode == 0, first.stderr
    baseline = json.loads(out_json.read_bytes())
    assert [ep["vol"] for ep in baseline["episodes"]] == [1]
    assert baseline["stats"]["total_items"] == 1
    assert baseline["stats"]["quote_unverified"] == 0

    extract(project, 2, quotes=("逐字引文", "复述引文"))
    result = run(project, "6_aggregate")
    assert result.returncode == 0, result.stderr
    published = json.loads(out_json.read_bytes())
    assert [ep["vol"] for ep in published["episodes"]] == [1, 2]
    assert published["stats"]["total_items"] == 3
    assert published["stats"]["quote_unverified"] == 1
    assert published["stats"]["transcript_unverified_episodes"] == [2]
    assert [(row["vol"], row["quote_unverified"]) for row in published["items"]] == [
        (1, False), (2, False), (2, True),
    ]
    assert b"VOL.002" in (project / "recommendations_all.md").read_bytes()


def test_aggregate_preserves_corrupt_publish_but_list_bad_is_read_only(project, published):
    out_json, _ = published
    out_json.write_bytes(out_json.read_bytes()[:-1])
    before = [p.read_bytes() for p in published]
    listing = run(project, "6_aggregate", "--list-bad")
    assert listing.returncode == 0 and listing.stdout == "3\n", listing
    assert [p.read_bytes() for p in published] == before
    rejected = run(project, "6_aggregate", "--allow-shrink")
    assert rejected.returncode != 0
    assert "corrupt_existing_aggregate_json" in rejected.stderr
    assert str(out_json) in rejected.stderr
    assert [p.read_bytes() for p in published] == before


@pytest.mark.parametrize("args", [(), ("--allow-shrink",)], ids=["default", "allow-shrink"])
def test_aggregate_rejects_empty_existing_json(project, published, args):
    out_json, _ = published
    out_json.write_bytes(b"")
    before = [p.read_bytes() for p in published]
    extract(project, 3)  # 重新发布会改变 Markdown，而不是写回相同内容。

    rejected = run(project, "6_aggregate", *args)

    assert rejected.returncode != 0, rejected.stdout
    assert "corrupt_existing_aggregate_json" in rejected.stderr
    assert str(out_json) in rejected.stderr
    assert [p.read_bytes() for p in published] == before


@pytest.mark.parametrize("args", [(), ("--allow-shrink",)], ids=["default", "allow-shrink"])
@pytest.mark.parametrize("invalid", [
    [], {}, {"episodes": {}}, {"episodes": ""}, {"episodes": None},
    {"episodes": [None]}, {"episodes": [{}]}, {"episodes": [{"vol": "1"}]},
    {"episodes": [{"vol": True}]}, {"episodes": [{"vol": 1.0}]},
    {"episodes": [{"vol": 0}]},
])
def test_aggregate_rejects_invalid_existing_episodes(project, published, args, invalid):
    out_json, _ = published
    out_json.write_bytes(json.dumps(invalid).encode())
    before = [p.read_bytes() for p in published]
    extract(project, 3)

    rejected = run(project, "6_aggregate", *args)

    assert rejected.returncode != 0, rejected.stdout
    assert "invalid_existing_aggregate_episodes" in rejected.stderr
    assert str(out_json) in rejected.stderr
    assert [p.read_bytes() for p in published] == before


@pytest.mark.parametrize("args", [(), ("--allow-shrink",)], ids=["default", "allow-shrink"])
@pytest.mark.parametrize("invalid", [
    pytest.param({}, id="missing-items"),
    pytest.param({"items": None}, id="null-items"),
    pytest.param({"items": {}}, id="non-list-items"),
    pytest.param({"items": [None]}, id="non-object-row"),
    pytest.param({"items": [{"quote_unverified": False}]}, id="missing-vol"),
    pytest.param({"items": [{"vol": True, "quote_unverified": False}]}, id="boolean-vol"),
    pytest.param({"items": [{"vol": "1", "quote_unverified": False}]}, id="string-vol"),
    pytest.param({"items": [{"vol": 0, "quote_unverified": False}]}, id="nonpositive-vol"),
    pytest.param({"items": [{"vol": 1}]}, id="missing-quote-flag"),
    pytest.param({"items": [{"vol": 1, "quote_unverified": 0}]}, id="non-boolean-quote-flag"),
])
def test_aggregate_rejects_invalid_existing_items(project, published, args, invalid):
    out_json, _ = published
    previous = json.loads(out_json.read_bytes())
    del previous["items"]
    out_json.write_bytes(json.dumps(previous | invalid).encode())
    before = [p.read_bytes() for p in published]
    extract(project, 3)

    rejected = run(project, "6_aggregate", *args)

    assert rejected.returncode != 0, rejected.stdout
    assert rejected.stderr == f"[fatal] invalid_existing_aggregate_items: {out_json}\n"
    assert [p.read_bytes() for p in published] == before


@pytest.mark.parametrize("invalid, diagnostic", [
    (b"", "empty transcript"),
    (b" \n\t", "empty transcript"),
    (b"\xff", "invalid UTF-8 transcript"),
])
def test_aggregate_rejects_invalid_transcript(project, published, invalid, diagnostic):
    transcript = project / "transcripts/001_demo.txt"
    transcript.write_bytes(invalid)
    before = [p.read_bytes() for p in published]
    extract(project, 3)

    rejected = run(project, "6_aggregate")

    assert rejected.returncode != 0, rejected.stdout
    assert diagnostic in rejected.stderr and str(transcript) in rejected.stderr
    assert transcript.read_bytes() == invalid
    assert [p.read_bytes() for p in published] == before


@pytest.fixture
def http_transcript():
    payloads, paths = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            content_type, body = payloads.pop(0)
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", payloads, paths
        finally:
            server.shutdown()
            thread.join()


def views(data, *titles):
    (data / "episodes/view_urls.json").write_text(json.dumps([
        {"eid": f"ep-{i}", "title": title, "view_url": f"https://fixture.invalid/view/token-{i}"}
        for i, title in enumerate(titles, 1)
    ]), encoding="utf-8")


@pytest.fixture
def baseline_fetch(project):
    # a5087e3 的无侧车下载脚本原样留存；测试不依赖 Git 历史是否可用。
    script = project.parents[1] / "pipeline/3_fetch_calibrated_baseline.py"
    script.write_text(r'''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
步骤3：把每集"校对过"的转录稿(?raw=calibrated)拉到本地为 TXT。
  data/<key>/episodes/view_urls.json  ->  data/<key>/transcripts/{vol:03d}_{title}.txt

命名用零填充的 VOL 号前缀，便于按集顺序排序；标题里若无 VOL 号则回退为序号。
view 路由是公开的，无需鉴权；只需 VIEW_API_BASE（缺省取 TRANSCRIBE_API_BASE）。

用法：  PODCAST=feihua python pipeline/3_fetch_calibrated.py
"""
import json
import os
import re
import time
import urllib.parse
import urllib.request

import _common as C

C.load_dotenv()
CFG = C.load_config()
KEY = CFG["key"]
DD = C.ensure_dirs(KEY)
VIEW_JSON = DD / "episodes" / "view_urls.json"
OUT_DIR = DD / "transcripts"

API_BASE = (os.environ.get("VIEW_API_BASE")
            or os.environ.get("TRANSCRIBE_API_BASE", "")).rstrip("/")

ILLEGAL = re.compile(r'[\\/:*?"<>|\r\n\t]+')
VOL_RE = re.compile(r'VOL[._]?\s*0*(\d+)', re.IGNORECASE)


def vol_num(title, fallback):
    m = VOL_RE.search(title or "")
    return int(m.group(1)) if m else fallback


def clean_title(title):
    t = re.sub(r'[｜|]?\s*VOL[._]?\s*\d+\s*', '', title or '', flags=re.IGNORECASE)
    t = t.strip(' ：:｜|·-')
    return (ILLEGAL.sub('_', t)[:80]) or "untitled"


def token_from_url(view_url):
    return view_url.rstrip('/').split('/view/')[-1].split('?')[0]


def fetch_calibrated(token):
    url = f"{API_BASE}/view/{urllib.parse.quote(token)}?raw=calibrated"
    with urllib.request.urlopen(urllib.request.Request(url), timeout=60) as r:
        return r.status, r.read().decode("utf-8", "replace")


def main():
    if not API_BASE:
        raise SystemExit("[fatal] set VIEW_API_BASE or TRANSCRIBE_API_BASE (.env)")
    rows = json.load(open(VIEW_JSON, encoding="utf-8"))
    ok, fail = 0, []
    for i, row in enumerate(rows, 1):
        title = row.get("title", "")
        view_url = row.get("view_url", "")
        if not view_url:
            fail.append((title, "no view_url"))
            continue
        num = vol_num(title, i)
        fpath = OUT_DIR / f"{num:03d}_{clean_title(title)}.txt"
        try:
            code, text = fetch_calibrated(token_from_url(view_url))
        except Exception as e:
            fail.append((fpath.name, repr(e)[:80]))
        else:
            if code != 200 or not text.strip():
                fail.append((fpath.name, f"code={code} len={len(text)}"))
                continue
            C.atomic_write_text(fpath, text)
            ok += 1
            if i % 20 == 0:
                print(f"  {i}/{len(rows)} ... {fpath.name}")
        time.sleep(0.2)
    print(f"[done] saved={ok} failed={len(fail)} -> {OUT_DIR}")
    for f in fail[:20]:
        print("  FAIL", f)


if __name__ == "__main__":
    main()
''', encoding="utf-8")
    return script.stem


@pytest.mark.parametrize("bad, displaced", [
    (None, False), (b"<h1>503 Service Unavailable</h1>", False), (None, True),
], ids=["all-valid", "legacy-html", "local-number-collision"])
def test_fetch_migrates_normalized_transcripts_without_sidecar(
    project, http_transcript, baseline_fetch, bad, displaced,
):
    base, payloads, paths = http_transcript
    raw = "误写：推荐。\n".encode()
    normalized = "规范名：推荐。\n".encode()
    fresh = "已校对的新稿。\n".encode()
    views(project, "VOL.1 城市/散步", "VOL.2 节目")
    first = project / "transcripts/001_城市_散步.txt"
    second = first.with_name("002_节目.txt")
    meta = first.with_name(".transcript_meta.json")
    rows = json.loads((project / "episodes/view_urls.json").read_bytes())
    expected = {first.name: rows[0], second.name: rows[1]}
    requests = [f"/view/token-{i}?raw=calibrated" for i in (1, 2)]
    payloads.extend([("text/plain", bad if bad is not None else raw), ("text/plain", raw)])
    result = run(project, baseline_fetch, VIEW_API_BASE=base)
    assert result.returncode == 0, result.stderr
    assert paths == requests
    assert first.read_bytes() == (bad if bad is not None else raw)
    assert second.read_bytes() == raw
    assert not meta.exists()
    paths.clear()

    result = run(project, "4_normalize_names", "--apply")
    assert result.returncode == 0, result.stderr
    before = bad if bad is not None else normalized
    assert first.read_bytes() == before
    assert second.read_bytes() == normalized
    assert not meta.exists()

    sibling = first.with_name("001_旧标题.txt")
    refresh = bad is not None or displaced
    if displaced:
        sibling.write_bytes(raw)
    if refresh:
        payloads.append(("text/plain", b" "))
        rejected = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
        assert paths == requests[:1]
        assert rejected.returncode != 0 and "len=1" in rejected.stderr
        assert first.read_bytes() == before
        assert second.read_bytes() == normalized
        # 首条刷新失败也不能让后续可信稿在下一次执行时失去来源。
        assert json.loads(meta.read_bytes()) == {second.name: rows[1]}
        if displaced:
            assert sibling.read_bytes() == raw
        paths.clear()

    payloads.extend([("text/plain", fresh), ("text/plain", raw)])
    result = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
    assert result.returncode == 0, result.stderr
    assert paths == (requests[:1] if refresh else [])
    assert first.read_bytes() == (fresh if refresh else normalized)
    assert second.read_bytes() == normalized
    assert json.loads(meta.read_bytes()) == expected
    if displaced:
        assert not sibling.exists()
        archived, = first.parent.glob(f".displaced-*/{sibling.name}")
        assert archived.read_bytes() == raw

    persisted = meta.read_bytes()
    result = run(project, "3_fetch_calibrated")
    assert result.returncode == 0, result.stderr
    assert "saved=0 skipped=2" in result.stdout
    assert meta.read_bytes() == persisted


@pytest.mark.parametrize("change", ["unchanged", "empty-list", "edited", "collision", "force"])
def test_fetch_checks_unlisted_history_when_views_are_completed(project, http_transcript, change):
    base, payloads, paths = http_transcript
    titles = ("VOL.1 节目", "VOL.2 散步")
    first = project / "transcripts/001_节目.txt"
    second = first.with_name("002_散步.txt")
    meta = first.with_name(".transcript_meta.json")
    normalized = ["规范名：第一集。\n".encode(), "规范名：第二集。\r\n".encode()]
    for path, body in zip((first, second), normalized):
        path.write_bytes(body)
    first.with_name("003_异常.txt").write_bytes(b"<h1>503</h1>")
    first.with_name("004_同号甲.txt").write_bytes(normalized[0])
    first.with_name("004_同号乙.txt").write_bytes(normalized[1])
    archive = first.parent / "archive"
    archive.mkdir()
    (archive / "005_归档.txt").write_bytes(normalized[1])
    feed = project / "episodes/view_urls.json"
    listed = () if change == "empty-list" else titles[:1]
    views(project, *listed)
    assert not meta.exists()
    refreshed = "下载的新稿。\n".encode()
    payloads.extend([("text/plain", refreshed)] * 2)

    initial = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)

    assert initial.returncode == 0, initial.stderr
    assert paths == []
    assert [first.read_bytes(), second.read_bytes()] == normalized
    listed_sources = {first.name: json.loads(feed.read_bytes())[0]} if listed else {}
    assert json.loads(meta.read_bytes()) == listed_sources | {
        "legacy_unlisted": {
            path.name: {"sha256": hashlib.sha256(body).hexdigest()}
            for path, body in zip((first, second), normalized) if path.name not in listed_sources
        },
    }

    sibling = second.with_name("002_同号.txt")
    if change == "edited":
        second.write_bytes(normalized[1] + b"edited\n")
    if change == "collision":
        sibling.write_bytes(normalized[1])
    views(project, *titles)
    args = ("--force",) if change == "force" else ()
    completed = run(project, "3_fetch_calibrated", *args, VIEW_API_BASE=base)

    assert completed.returncode == 0, completed.stderr
    fetched = {1, 2} if change == "force" else {2} if change in ("edited", "collision") else set()
    assert paths == [f"/view/token-{i}?raw=calibrated" for i in sorted(fetched)]
    assert [first.read_bytes(), second.read_bytes()] == [
        refreshed if i in fetched else body for i, body in enumerate(normalized, 1)
    ]
    assert json.loads(meta.read_bytes()) == dict(zip(
        (first.name, second.name), json.loads(feed.read_bytes()),
    ))
    if change == "collision":
        archived, = first.parent.glob(f".displaced-*/{sibling.name}")
        assert not sibling.exists() and archived.read_bytes() == normalized[1]


def test_fetch_preserves_normalized_transcript_until_forced(project, http_transcript):
    base, payloads, paths = http_transcript
    raw, refreshed = "误写：推荐。\n".encode(), "已校对。\n".encode()
    payloads.extend([("text/plain; charset=utf-8", raw), ("text/plain", refreshed)])
    views(project, "VOL.1 节目")
    target = project / "transcripts/001_节目.txt"
    meta = target.parent / ".transcript_meta.json"
    assert run(project, "3_fetch_calibrated", VIEW_API_BASE=base).returncode == 0
    metadata = meta.read_bytes()
    assert target.read_bytes() == raw
    assert run(project, "4_normalize_names", "--apply").returncode == 0
    normalized = "规范名：推荐。\n".encode()
    assert target.read_bytes() == normalized

    assert run(project, "3_fetch_calibrated", VIEW_API_BASE=base).returncode == 0
    assert run(project, "3_fetch_calibrated").returncode == 0
    without_base = run(project, "3_fetch_calibrated", "--force")
    assert without_base.returncode != 0 and "set VIEW_API_BASE" in without_base.stderr
    assert paths == ["/view/token-1?raw=calibrated"]
    assert target.read_bytes() == normalized
    assert meta.read_bytes() == metadata

    assert run(project, "3_fetch_calibrated", "--force", VIEW_API_BASE=base).returncode == 0
    assert paths == ["/view/token-1?raw=calibrated"] * 2
    assert set(target.parent.iterdir()) == {target, meta}
    assert target.read_bytes() == refreshed


@pytest.mark.parametrize("identity", [{}, {"eid": None}, {"eid": ""}],
                         ids=["missing-eid", "null-eid", "empty-eid"])
def test_fetch_reuses_normalized_transcript_for_legacy_source(project, http_transcript, identity):
    base, payloads, paths = http_transcript
    raw = "误写：推荐。\n".encode()
    payloads.extend([("text/plain", raw)] * 3)
    source = {"title": "VOL.1 节目", "view_url": "https://fixture.invalid/view/token-1"}
    (project / "episodes/view_urls.json").write_text(json.dumps([source | identity]), encoding="utf-8")
    target = project / "transcripts/001_节目.txt"
    meta = target.parent / ".transcript_meta.json"
    result = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
    assert result.returncode == 0, result.stderr
    assert target.read_bytes() == raw
    metadata = meta.read_bytes()
    assert json.loads(metadata) == {target.name: source | {"eid": None}}

    result = run(project, "4_normalize_names", "--apply")
    assert result.returncode == 0, result.stderr
    normalized = "规范名：推荐。\n".encode()
    assert target.read_bytes() == normalized

    for env in ({"VIEW_API_BASE": base}, {}):
        result = run(project, "3_fetch_calibrated", **env)
        assert result.returncode == 0, result.stderr
        assert paths == ["/view/token-1?raw=calibrated"]
        assert target.read_bytes() == normalized
        assert meta.read_bytes() == metadata
        assert set(target.parent.iterdir()) == {target, meta}


def test_fetch_preserves_normalized_transcript_with_legacy_empty_eid_sidecar(project, http_transcript):
    base, payloads, paths = http_transcript
    target = project / "transcripts/001_demo.txt"
    meta = target.parent / ".transcript_meta.json"
    # 682b9c0 步骤 3 写出的侧车字节：旧版没有把空 eid 转为 null。
    legacy = b'''{
  "001_demo.txt": {
    "eid": "",
    "title": "VOL.1 demo",
    "view_url": "https://fixture.invalid/view/token-1"
  }
}'''
    meta.write_bytes(legacy)
    (project / "episodes/view_urls.json").write_text(json.dumps([
        json.loads(legacy)[target.name],
    ]), encoding="utf-8")
    raw = "误写：推荐。\n".encode()
    target.write_bytes(raw)
    normalized = "规范名：推荐。\n".encode()
    result = run(project, "4_normalize_names", "--apply")
    assert result.returncode == 0, result.stderr
    assert target.read_bytes() == normalized
    payloads.append(("text/plain", raw))  # 若发生误下载，返回旧原稿，暴露覆写。

    for env in ({"VIEW_API_BASE": base}, {}):
        result = run(project, "3_fetch_calibrated", **env)
        assert result.returncode == 0, result.stderr
        assert paths == []
        assert target.read_bytes() == normalized
        assert meta.read_bytes() == legacy
        assert set(target.parent.iterdir()) == {target, meta}


@pytest.mark.parametrize("title", ["补齐节目", "VOL.1 补齐节目"], ids=["unnumbered", "vol-1"])
def test_fetch_does_not_skip_after_unnumbered_episode_order_shifts(project, http_transcript, title):
    base, payloads, paths = http_transcript
    late, early = "较晚的稿\n".encode(), "补齐的稿\n".encode()
    payloads.extend(("text/plain", body) for body in (late, b" ", early, late))
    views(project, "较晚节目")
    initial = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
    assert initial.returncode == 0, initial.stderr
    old = project / "transcripts/001_较晚节目.txt"
    assert old.read_bytes() == late
    meta = old.parent / ".transcript_meta.json"
    metadata = meta.read_bytes()

    feed = project / "episodes/view_urls.json"
    rows = json.loads(feed.read_bytes())
    rows.insert(0, {"eid": "ep-early", "title": title, "view_url": "https://fixture.invalid/view/token-early"})
    feed.write_text(json.dumps(rows), encoding="utf-8")
    rejected = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
    assert rejected.returncode != 0 and "001_补齐节目.txt: code=200 len=1" in rejected.stderr
    assert paths == ["/view/token-1?raw=calibrated", "/view/token-early?raw=calibrated"]
    assert old.read_bytes() == late
    assert meta.read_bytes() == metadata
    assert set(old.parent.iterdir()) == {old, meta}

    shifted = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
    assert shifted.returncode == 0, shifted.stderr
    assert paths == ["/view/token-1?raw=calibrated", "/view/token-early?raw=calibrated",
                     "/view/token-early?raw=calibrated", "/view/token-1?raw=calibrated"]
    archived, = old.parent.glob(f".displaced-*/{old.name}")
    assert archived.read_bytes() == late
    target = old.parent / "001_补齐节目.txt"
    assert list(old.parent.glob("001_*.txt")) == [target]
    assert target.read_bytes() == early
    assert (old.parent / "002_较晚节目.txt").read_bytes() == late

    reused = run(project, "3_fetch_calibrated")
    assert reused.returncode == 0, reused.stderr
    assert "saved=0 skipped=2" in reused.stdout


@pytest.mark.parametrize("titles, existing", [
    (("无集号（序号为 1）", "VOL.001 同号"), None),
    (("VOL.1 城市/散步", "VOL.001 城市:散步"), "001_城市_散步.txt"),
], ids=["same-volume", "same-sanitized-filename"])
def test_fetch_rejects_collision_before_first_request(project, http_transcript, titles, existing):
    base, payloads, paths = http_transcript
    payloads.extend([("text/plain", b"first"), ("text/plain", b"second")])
    views(project, *titles)
    directory = project / "transcripts"
    if existing:
        (directory / existing).write_bytes(b"historical transcript\n")
    result = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
    assert result.returncode != 0 and "vol_num conflict: 001" in result.stderr
    assert paths == []
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == (
        {existing: b"historical transcript\n"} if existing else {}
    )


@pytest.mark.parametrize("bad, diagnostic", [(b"\xff", "UnicodeDecodeError"), (b" \n", "len=2"), (b"", "len=0")])
def test_fetch_rejects_invalid_response_and_preserves_old_bytes(project, http_transcript, bad, diagnostic):
    base, payloads, paths = http_transcript
    payloads.append(("text/plain", bad))
    views(project, "VOL.1 demo")
    target = project / "transcripts/001_demo.txt"
    old = "旧稿\n".encode()
    target.write_bytes(old)
    result = run(project, "3_fetch_calibrated", "--force", VIEW_API_BASE=base)
    assert paths == ["/view/token-1?raw=calibrated"]
    assert result.returncode != 0 and diagnostic in result.stderr
    assert target.read_bytes() == old
    assert set(target.parent.iterdir()) == {target}


@pytest.mark.parametrize("identity", [{"eid": "ep-1"}, {}], ids=["with-eid", "legacy"])
@pytest.mark.parametrize("change", [
    {"eid": "ep-2", "title": "城市:散步", "view_url": "https://fixture.invalid/view/token-2"},
    {"title": "城市:散步"},
    {"eid": "ep-2"},
    {"view_url": "https://fixture.invalid/view/token-2"},
    None,
], ids=["sanitized-collision", "title-only", "eid-only", "view-url-only", "missing-metadata"])
def test_fetch_refreshes_same_filename_without_matching_source(project, http_transcript, change, identity):
    base, payloads, paths = http_transcript
    feed = project / "episodes/view_urls.json"
    target = project / "transcripts/001_城市_散步.txt"
    meta = target.parent / ".transcript_meta.json"
    old, new = "旧稿\n".encode(), "新稿\n".encode()
    first = {"title": "城市/散步", "view_url": "https://fixture.invalid/view/token-1"} | identity
    if change is None:
        target.write_bytes(old)
        meta.write_text("{}", encoding="utf-8")  # 已升级，但此文件没有来源记录。
    else:
        feed.write_text(json.dumps([first]), encoding="utf-8")
        payloads.append(("text/plain", old))
        result = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
        assert result.returncode == 0, result.stderr
        assert paths == ["/view/token-1?raw=calibrated"]
    before = meta.read_bytes()

    current = first | (change or {})
    feed.write_text(json.dumps([current]), encoding="utf-8")
    token = current["view_url"].rsplit("/", 1)[1]
    request = f"/view/{token}?raw=calibrated"
    initial_paths = paths.copy()
    payloads.extend([("text/plain", b" "), ("text/plain", new)])
    rejected = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
    assert paths == initial_paths + [request]
    assert rejected.returncode != 0 and "len=1" in rejected.stderr
    assert target.read_bytes() == old
    assert meta.read_bytes() == before

    refreshed = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
    assert refreshed.returncode == 0, refreshed.stderr
    assert paths == initial_paths + [request, request]
    assert target.read_bytes() == new
    assert json.loads(meta.read_bytes()) == {target.name: {"eid": None} | current}
    assert set(target.parent.iterdir()) == {target, meta}


@pytest.mark.parametrize("content_type, body, diagnostic", [
    ("text/html", b"<title>Bad gateway</title>", "unexpected content type 'text/html'"),
    ("application/xhtml+xml", b"upstream error", "unexpected content type 'application/xhtml+xml'"),
    ("application/json", b'{"error":"upstream error"}', "unexpected content type 'application/json'"),
    pytest.param("text/plain", b"<title>502 Bad Gateway</title>", "HTML/XML response", id="title"),
    pytest.param("text/plain", b"<h1>502 Bad Gateway</h1><hr>", "HTML/XML response", id="h1"),
    pytest.param("text/plain", b"<main><h1>503 Service Unavailable</h1></main>",
                 "HTML/XML response", id="main-503"),
    pytest.param("text/plain", b"\xef\xbb\xbf \n<!-- cached --> <!-- second -->\n<gateway:error />",
                 "HTML/XML response", id="comment-xml-tag"),
    pytest.param("text/plain", "<故障>503 Service Unavailable</故障>".encode(),
                 "HTML/XML response", id="non-ascii-xml-tag"),
    pytest.param("text/plain", b"<!-- 503 Service Unavailable -->",
                 "HTML/XML response", id="comment-only"),
    pytest.param("text/plain", b"\xef\xbb\xbf \n<!-- cached -->\n<!-- 503 -->\t",
                 "HTML/XML response", id="multiple-comments-only"),
    pytest.param("text/plain", b"<!-- comment -->\n<!DOCTYPE html><html>error</html>",
                 "HTML/XML response", id="comment-doctype"),
    pytest.param("text/plain", b"\xef\xbb\xbf \n<!-- cached\nerror -->  <!-- another -->\n<PRE>error</PRE>",
                 "HTML/XML response", id="multiple-comments"),
    *[pytest.param("text/plain", marker + b">error", "HTML/XML response", id=tag) for tag, marker in (
        ("doctype", b" \n<!DOCtype HTML"), ("html", b"\t<HtMl"), ("head", b" <HeAd"),
        ("body", b" <BoDy"), ("xml", b"\xef\xbb\xbf <?XML"), ("error", b" <Error"),
        ("h6", b"<H6"), ("div", b"<div id='error'"), ("paragraph", b"<p"), ("center", b"<center"),
        ("script", b"<script"), ("style", b"<style"), ("meta", b"<meta"),
    )],
])
def test_fetch_rejects_error_page_before_publishing_or_archiving(project, http_transcript,
                                                               content_type, body, diagnostic):
    base, payloads, paths = http_transcript
    old, new = "旧有效稿\n".encode(), "新有效稿\n".encode()
    payloads.extend([("text/plain", old), (content_type, body), ("text/plain", new)])
    views(project, "VOL.1 旧标题")
    result = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
    assert result.returncode == 0, result.stderr
    old_path = project / "transcripts/001_旧标题.txt"
    new_path = old_path.with_name("001_新标题.txt")
    meta = old_path.with_name(".transcript_meta.json")
    before = meta.read_bytes() if meta.exists() else None
    current = {"eid": "ep-2", "title": "VOL.1 新标题", "view_url": "https://fixture.invalid/view/token-2"}
    (project / "episodes/view_urls.json").write_text(json.dumps([current]), encoding="utf-8")

    rejected = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
    assert rejected.returncode != 0 and diagnostic in rejected.stderr
    assert paths == ["/view/token-1?raw=calibrated", "/view/token-2?raw=calibrated"]
    assert old_path.read_bytes() == old
    assert meta.read_bytes() == before
    assert set(old_path.parent.iterdir()) == {old_path, meta}

    recovered = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
    assert recovered.returncode == 0, recovered.stderr
    assert paths[-2:] == ["/view/token-2?raw=calibrated"] * 2
    assert new_path.read_bytes() == new
    assert json.loads(meta.read_bytes())[new_path.name] == current
    assert list(old_path.parent.glob("001_*.txt")) == [new_path]
    archived, = old_path.parent.glob(f".displaced-*/{old_path.name}")
    assert archived.read_bytes() == old


@pytest.mark.parametrize("invalid", [b" \n", b"\xff"])
def test_fetch_repairs_invalid_local_transcript_without_duplicate(project, http_transcript, invalid):
    base, payloads, paths = http_transcript
    fresh = "有效新稿\n".encode()
    payloads.extend([("text/plain", b"old"), ("text/plain", fresh)])
    views(project, "VOL.1 节目")
    target = project / "transcripts/001_节目.txt"
    meta = target.parent / ".transcript_meta.json"
    assert run(project, "3_fetch_calibrated", VIEW_API_BASE=base).returncode == 0
    target.write_bytes(invalid)
    result = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
    assert result.returncode == 0, result.stderr
    assert paths == ["/view/token-1?raw=calibrated"] * 2
    assert set(target.parent.iterdir()) == {target, meta}
    assert target.read_bytes() == fresh


@pytest.mark.parametrize("invalid", [
    pytest.param(b"<main><h1>503 Service Unavailable</h1></main>", id="legacy-html"),
    pytest.param("<故障>503 Service Unavailable</故障>".encode(), id="legacy-xml"),
    pytest.param(b"<!-- 503 Service Unavailable -->", id="legacy-comment"),
])
def test_fetch_refreshes_legacy_error_page_but_keeps_normalized_transcript(project, http_transcript, invalid):
    base, payloads, paths = http_transcript
    stale = project / "transcripts/001_demo.txt"
    good = project / "transcripts/002_demo.txt"
    meta = stale.with_name(".transcript_meta.json")
    # 保留 682b9c0 步骤 3 可写出的旧侧车形状和正文；旧版不会规范空 eid。
    legacy = {path.name: {"eid": "", "title": f"VOL.{vol} demo",
                         "view_url": f"https://fixture.invalid/view/token-{vol}"}
              for vol, path in enumerate((stale, good), 1)}
    meta.write_bytes(json.dumps(legacy, ensure_ascii=False, indent=2).encode())
    (project / "episodes/view_urls.json").write_text(json.dumps(list(legacy.values())), encoding="utf-8")
    raw = "误写：推荐。\n".encode()
    good.write_bytes(raw)
    result = run(project, "4_normalize_names", "--apply")
    assert result.returncode == 0, result.stderr
    normalized = "规范名：推荐。\n".encode()
    assert good.read_bytes() == normalized
    stale.write_bytes(invalid)

    fresh = "已校对的新稿。\n".encode()
    payloads.extend([("text/plain", fresh), ("text/plain", raw)])
    result = run(project, "3_fetch_calibrated", VIEW_API_BASE=base)
    assert result.returncode == 0, result.stderr
    assert "saved=1 skipped=1" in result.stdout
    assert paths == ["/view/token-1?raw=calibrated"]
    assert stale.read_bytes() == fresh
    assert good.read_bytes() == normalized
    assert set(stale.parent.iterdir()) == {stale, good, meta}
    assert json.loads(meta.read_bytes()) == legacy | {stale.name: legacy[stale.name] | {"eid": None}}


@pytest.mark.parametrize("blank", [b"", b" \n"])
def test_normalize_rejects_blank_transcript(project, blank):
    target = project / "transcripts/001_demo.txt"
    target.write_bytes(blank)
    result = run(project, "4_normalize_names", "--apply")
    assert result.returncode != 0 and "empty transcript" in result.stderr
    assert target.read_bytes() == blank


def test_normalize_rejects_bad_utf8(project):
    target = project / "transcripts/001_demo.txt"
    target.write_bytes(b"\xff")
    result = run(project, "4_normalize_names", "--apply")
    assert result.returncode != 0 and "UnicodeDecodeError" in result.stderr
    assert target.read_bytes() == b"\xff"


def test_pipeline_has_no_direct_text_writes():
    violations = []
    for path in sorted(PIPELINE.glob("*.py")):
        if path.name == "_common.py":
            continue
        for call in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if not isinstance(call, ast.Call):
                continue
            func = call.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            modes = [kw.value for kw in call.keywords if kw.arg == "mode"]
            modes.extend(call.args[1:2] if isinstance(func, ast.Name) else call.args[:2])
            if name == "write_text" or (name == "open" and any(
                isinstance(mode, ast.Constant) and isinstance(mode.value, str)
                and mode.value in {"w", "wt", "wb", "w+", "wt+", "wb+", "w+t", "w+b"}
                for mode in modes
            )):
                violations.append(f"{path.name}:{call.lineno}")
    assert not violations, f"请使用 _common.atomic_write_text: {violations}"
