#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
步骤3：把每集"校对过"的转录稿(?raw=calibrated)拉到本地为 TXT。
  data/<key>/episodes/view_urls.json  ->  data/<key>/transcripts/{vol:03d}_{title}.txt

命名用零填充的 VOL 号前缀，便于按集顺序排序；标题里若无 VOL 号则回退为序号。
view 路由是公开的，无需鉴权；只需 VIEW_API_BASE（缺省取 TRANSCRIBE_API_BASE）。

用法：  PODCAST=feihua python pipeline/3_fetch_calibrated.py [--force]
默认保留同源的有效转录稿（eid、原题、view_url 均相同；无 eid 时原题和链接均须非空）；
--force 强制刷新。
同编号、标题不匹配的旧稿会在确认当前稿有效后移入隐藏目录，不参与下游按编号匹配。
"""
import argparse
import json
import os
import re
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

import _common as C

C.load_dotenv()
CFG = C.load_config()
KEY = CFG["key"]
DD = C.ensure_dirs(KEY)
VIEW_JSON = DD / "episodes" / "view_urls.json"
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


def main():
    parser = argparse.ArgumentParser(description="拉取校对后的转录稿")
    parser.add_argument("--force", action="store_true", help="刷新已有有效稿")
    args = parser.parse_args()
    rows = json.loads(VIEW_JSON.read_text(encoding="utf-8"))
    by_vol = {}
    for i, row in enumerate(rows, 1):
        title = row.get("title", "")
        num = vol_num(title, i)
        if num in by_vol:
            raise SystemExit(f"[fatal] vol_num conflict: {num:03d}: "
                             f"{by_vol[num].get('title', '')!r} / {title!r}")
        by_vol[num] = row

    metadata = json.loads(META_JSON.read_text(encoding="utf-8")) if META_JSON.exists() else {}
    if not isinstance(metadata, dict):
        raise SystemExit(f"[fatal] {META_JSON}: expected an object keyed by transcript filename")

    saved = skipped = 0
    for num, row in by_vol.items():
        title = row.get("title", "")
        fpath = OUT_DIR / f"{num:03d}_{clean_title(title)}.txt"
        source = {key: row.get(key) for key in ("eid", "title", "view_url")}
        source["eid"] = source["eid"] or None
        view_url = source["view_url"]
        prior = metadata.get(fpath.name)
        same_source = (view_url and source["title"] is not None
                       and (source["eid"] is not None or source["title"])
                       and isinstance(prior, dict)
                       and (prior | {"eid": prior.get("eid") or None}) == source)
        # 无 VOL 的序号会漂移；编号相同不能证明是同一期。
        displaced = sorted(set(OUT_DIR.glob(f"{num:03d}_*.txt")) - {fpath})
        reuse = False
        if not args.force and same_source and fpath.exists():
            try:
                _, error = validate_transcript(fpath.read_bytes())
            except UnicodeDecodeError:
                pass  # 无效旧稿只有在拿到有效新稿后才替换。
            else:
                reuse = error is None

        if not reuse:
            if not API_BASE:
                raise SystemExit("[fatal] set VIEW_API_BASE or TRANSCRIBE_API_BASE (.env)")
            if not view_url:
                raise SystemExit(f"[fatal] {fpath.name}: no view_url")
            text = fetch_calibrated(token_from_url(view_url), fpath.name)
            C.atomic_write_text(fpath, text)
            metadata[fpath.name] = source
            C.atomic_write_text(META_JSON, json.dumps(metadata, ensure_ascii=False, indent=2))

        if displaced:
            # 步骤 5/6 按编号查稿：保留错名旧稿字节，但不留在活动文件集合。
            archive = Path(tempfile.mkdtemp(prefix=".displaced-", dir=OUT_DIR))
            for path in displaced:
                path.rename(archive / path.name)
            print(f"[archive] vol={num:03d} files={len(displaced)} -> {archive}")
        if reuse:
            skipped += 1
            continue
        saved += 1
        if saved % 20 == 0:
            print(f"  saved {saved}/{len(rows)} ... {fpath.name}")
        time.sleep(0.2)
    print(f"[done] saved={saved} skipped={skipped} -> {OUT_DIR}")


if __name__ == "__main__":
    main()
