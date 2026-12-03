#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
步骤3：把每集"校对过"的转录稿(?raw=calibrated)拉到本地为 TXT。
  data/<key>/episodes/view_urls.json  ->  data/<key>/transcripts/{vol:03d}_{title}.txt

命名用零填充的 VOL 号前缀，便于按集顺序排序；标题里若无 VOL 号则回退为序号。
view 路由是公开的，无需鉴权；只需 VIEW_API_BASE（缺省取 TRANSCRIBE_API_BASE）。

用法：  PODCAST=feihua python pipeline/3_fetch_calibrated.py [--force]
默认保留同源的有效转录稿（eid、原题、view_url 均相同；无 eid 时原题和链接均须非空）；
首次升级没有侧车时，保留没有命名歧义的有效历史稿；未入列稿先登记摘要，入列时再回填来源。
--force 强制刷新。
同编号、标题不匹配的旧稿会在确认当前稿有效后移入隐藏目录；筛选空出的旧编号归档到 archive/。
两种归档均不参与下游按编号匹配。
"""
import argparse
import hashlib
import json
import os
import re
import tempfile
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from importlib import import_module
from pathlib import Path

import _common as C

SUBMIT = import_module("2_submit_transcribe")

C.load_dotenv()
CFG = C.load_config()
KEY = CFG["key"]
DD = C.data_dir(KEY)
VIEW_JSON = DD / "episodes" / "view_urls.json"
STATE = DD / "state" / "submit_state.json"
OUT_DIR = DD / "transcripts"
META_JSON = OUT_DIR / ".transcript_meta.json"

API_BASE = (os.environ.get("VIEW_API_BASE")
            or os.environ.get("TRANSCRIBE_API_BASE", "")).rstrip("/")

ILLEGAL = re.compile(r'[\\/:*?"<>|\r\n\t]+')
VOL_RE = re.compile(r'VOL[._]?\s*0*(\d+)', re.IGNORECASE)
IGNORABLE_PREFIX = re.compile(r'[\s\ufeff]*(?:<!--.*?-->[\s\ufeff]*)*', re.DOTALL)


def vol_num(title, fallback):
    m = VOL_RE.search(title or "")
    return int(m.group(1)) if m else fallback


def clean_title(title):
    t = re.sub(r'[｜|]?\s*VOL[._]?\s*\d+\s*', '', title or '', flags=re.IGNORECASE)
    t = t.strip(' ：:｜|·-')
    return (ILLEGAL.sub('_', t)[:80]) or "untitled"


def token_from_url(view_url):
    return view_url.rstrip('/').split('/view/')[-1].split('?')[0]


def validate_transcript(body):
    """解码正文，返回原始文本与拒绝原因（有效时为 None）。"""
    text = body.decode("utf-8")
    stripped = text[IGNORABLE_PREFIX.match(text).end():]
    if stripped.startswith("<") or (not stripped and "<!--" in text):
        return text, "HTML/XML response is not a transcript"
    if not stripped:
        return text, f"len={len(text)} (empty transcript)"
    return text, None


def read_valid_transcript(path):
    if not path.exists():
        return None
    body = path.read_bytes()
    try:
        _, error = validate_transcript(body)
    except UnicodeDecodeError:
        return None  # 无效旧稿只有在拿到有效新稿后才替换。
    return body if error is None else None


def has_source(source):
    return (source["view_url"] and source["title"] is not None
            and (source["eid"] is not None or source["title"]))


def displaced_transcripts(num, fpath):
    return sorted(set(OUT_DIR.glob(f"{num:03d}_*.txt")) - {fpath})


def fetch_calibrated(token, filename):
    url = f"{API_BASE}/view/{urllib.parse.quote(token)}?raw=calibrated"
    with urllib.request.urlopen(urllib.request.Request(url), timeout=60) as r:
        code = r.status
        if code != 200:
            raise SystemExit(f"[fatal] {filename}: code={code}")
        content_type = r.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        if content_type != "text/plain":
            raise SystemExit(f"[fatal] {filename}: unexpected content type {content_type!r}")
        body = r.read()
    text, error = validate_transcript(body)
    if error is not None:
        raise SystemExit(f"[fatal] {filename}: code={code} {error}")
    return text


def episode_ids_by_title(rows, state):
    # 公开节目清单可能只覆盖近期节目，不能替代两份本地历史来源。
    sources = [(row.get("eid"), row.get("title")) for row in rows]
    sources.extend((eid, record.get("title")) for eid, record in state.items())
    path = VIEW_JSON.with_name("episodes.json")
    if path.exists():
        episodes = SUBMIT.read_strict_json(path, "episodes")
        error = f"[fatal] corrupt_transcribe_episodes: {path}"
        if not isinstance(episodes, list):
            raise SystemExit(f"{error}: expected an array")
        for index, row in enumerate(episodes):
            if (not isinstance(row, dict) or not isinstance(row.get("eid"), str)
                    or not row["eid"].strip() or not isinstance(row.get("title"), str)):
                raise SystemExit(f"{error}: invalid record index={index}")
            sources.append((row["eid"], row["title"]))

    ids_by_title = defaultdict(set)
    for eid, title in sources:
        if eid and not eid.startswith("legacy-view:") and title:
            ids_by_title[title.translate(SUBMIT.SINGLE_LINE_TITLE)].add(eid)
    return ids_by_title


def main():
    parser = argparse.ArgumentParser(description="拉取校对后的转录稿")
    parser.add_argument("--force", action="store_true", help="刷新已有有效稿")
    args = parser.parse_args()
    state = {}
    if STATE.exists():
        try:
            state = SUBMIT.load_state(STATE) or {}
        except SystemExit as e:
            raise SystemExit(f"[fatal] invalid_submit_state: {STATE}") from e

    # load_state 已保证成功记录的 URL 非空。
    current_views = {eid: record["view_url"] for eid, record in state.items()
                     if record["status"] == "success"}
    if current_views and not VIEW_JSON.exists():
        raise SystemExit(f"[fatal] stale_views_missing_success_url: {VIEW_JSON}")

    rows = json.loads(VIEW_JSON.read_text(encoding="utf-8"))
    # 先保留历史来源歧义，再按成功检查点筛选；否则旧正文可能被误标为当前链接。
    urls_by_eid = defaultdict(set)
    listed_urls = set()
    for row in rows:
        eid, url = row.get("eid"), row.get("view_url")
        if isinstance(url, str) and url.strip():
            listed_urls.add(url)
            if eid:
                urls_by_eid[eid].add(url)
    for eid, url in current_views.items():
        if url not in listed_urls:
            raise SystemExit(f"[fatal] stale_views_missing_success_url: eid={eid!r} in {VIEW_JSON}")
    ambiguous_eids = {eid for eid, urls in urls_by_eid.items() if len(urls) > 1}
    ids_by_title = episode_ids_by_title(rows, state)
    current_sources = [
        (row["eid"], row["view_url"], (row.get("title") or "").translate(SUBMIT.SINGLE_LINE_TITLE),
         vol_num(row.get("title"), None))
        for row in rows if row.get("eid") in current_views
        and not row["eid"].startswith("legacy-view:") and row.get("view_url") == current_views[row["eid"]]
    ]
    active_rows = []
    superseded_numbers = defaultdict(set)
    for orig_idx, row in enumerate(rows, 1):
        eid, url = row.get("eid"), row.get("view_url")
        superseding_eids = set()
        if eid in current_views and url != current_views[eid]:
            superseding_eids.add(eid)
        elif (eid or "").startswith("legacy-view:"):
            title = (row.get("title") or "").translate(SUBMIT.SINGLE_LINE_TITLE)
            number = vol_num(title, None)  # 无 VOL 时不能用清单序号判断是否同一集。
            superseding_eids = {
                current_eid for current_eid, current_url, current_title, current_num in current_sources
                if url != current_url
                and ((number is not None and number == current_num)
                     or (number is None and title == current_title
                         and ids_by_title.get(title) == {current_eid}))
            }
        if superseding_eids:
            ambiguous_eids.update(superseding_eids)
            for current_eid in superseding_eids:
                superseded_numbers[current_eid].add(vol_num(row.get("title"), orig_idx))
            continue
        active_rows.append((orig_idx, row))

    by_vol = {}
    for orig_idx, row in active_rows:
        title = row.get("title", "")
        num = vol_num(title, orig_idx)
        # 文件名以编号开头，拒绝重复编号也就排除了清洗后同名。
        if num in by_vol:
            raise SystemExit(f"[fatal] vol_num conflict: {num:03d}: "
                             f"{by_vol[num][1]['title']!r} / {title!r}")
        fpath = OUT_DIR / f"{num:03d}_{clean_title(title)}.txt"
        source = {key: row.get(key) for key in ("eid", "title", "view_url")}
        source["eid"] = source["eid"] or None
        by_vol[num] = (fpath, source)

    C.ensure_dirs(KEY)
    if META_JSON.exists():
        metadata = json.loads(META_JSON.read_text(encoding="utf-8"))
        if not isinstance(metadata, dict):
            raise SystemExit(f"[fatal] {META_JSON}: expected an object keyed by transcript filename")
    else:
        metadata = {}
        if not args.force:
            # 整批回填后再下载，避免刷新中途失败留下只迁移了一部分的侧车。
            for num, (fpath, source) in by_vol.items():
                if (source["eid"] not in ambiguous_eids and has_source(source)
                        and not displaced_transcripts(num, fpath)
                        and read_valid_transcript(fpath) is not None):
                    metadata[fpath.name] = source
            # 只扫描能匹配清单命名的活动稿；同一集号已在清单中时不信任错名旧稿。
            legacy_unlisted = {}
            for path in sorted(OUT_DIR.glob("*.txt")):
                match = re.match(r"([0-9]{3,})_", path.name)
                if not match or not path.is_file():
                    continue
                num = int(match[1])
                if match[1] != f"{num:03d}" or num in by_vol or displaced_transcripts(num, path):
                    continue
                body = read_valid_transcript(path)
                if body is not None:
                    legacy_unlisted[path.name] = {"sha256": hashlib.sha256(body).hexdigest()}
            if legacy_unlisted:
                metadata["legacy_unlisted"] = legacy_unlisted
            if metadata:
                C.atomic_write_text(META_JSON, json.dumps(metadata, ensure_ascii=False, indent=2))

    legacy_unlisted = metadata.get("legacy_unlisted", {})
    if not isinstance(legacy_unlisted, dict):
        raise SystemExit(f"[fatal] {META_JSON}: expected legacy_unlisted to be an object")
    saved = skipped = 0
    for num, (fpath, source) in by_vol.items():
        view_url = source["view_url"]
        prior = metadata.get(fpath.name)
        same_source = (has_source(source) and isinstance(prior, dict)
                       and (prior | {"eid": prior.get("eid") or None}) == source)
        # 无 VOL 的序号会漂移；编号相同不能证明是同一期。
        displaced = displaced_transcripts(num, fpath)
        reuse = not args.force and same_source and read_valid_transcript(fpath) is not None
        promote = False
        if (not args.force and source["eid"] not in ambiguous_eids
                and fpath.name not in metadata and has_source(source)
                and not displaced and fpath.name in legacy_unlisted):
            body = read_valid_transcript(fpath)
            promote = (body is not None
                       and legacy_unlisted[fpath.name] == {"sha256": hashlib.sha256(body).hexdigest()})

        if not reuse:
            if not promote:
                if not API_BASE:
                    raise SystemExit("[fatal] set VIEW_API_BASE or TRANSCRIBE_API_BASE (.env)")
                if not view_url:
                    raise SystemExit(f"[fatal] {fpath.name}: no view_url")
                text = fetch_calibrated(token_from_url(view_url), fpath.name)
                C.atomic_write_text(fpath, text)
            metadata[fpath.name] = source
            if fpath.name in legacy_unlisted:
                del legacy_unlisted[fpath.name]
                if not legacy_unlisted:
                    del metadata["legacy_unlisted"]
            C.atomic_write_text(META_JSON, json.dumps(metadata, ensure_ascii=False, indent=2))

        # 已分配的编号由自己的有效稿处理；被筛掉且空出的编号也不能再被步骤 5/6 读到。
        retired = [path for old_num in sorted(superseded_numbers[source["eid"]] - by_vol.keys())
                   for path in sorted(OUT_DIR.glob(f"{old_num:03d}_*.txt"))]
        for paths, archive_root in ((displaced, OUT_DIR), (retired, OUT_DIR / "archive")):
            if not paths:
                continue
            archive_root.mkdir(exist_ok=True)
            archive = Path(tempfile.mkdtemp(prefix=".displaced-", dir=archive_root))
            for path in paths:
                path.rename(archive / path.name)
            print(f"[archive] vol={num:03d} files={len(paths)} -> {archive}")
        if reuse or promote:
            skipped += 1
            continue
        saved += 1
        if saved % 20 == 0:
            print(f"  saved {saved}/{len(active_rows)} ... {fpath.name}")
        time.sleep(0.2)
    print(f"[done] saved={saved} skipped={skipped} -> {OUT_DIR}")


if __name__ == "__main__":
    main()
