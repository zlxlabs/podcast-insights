#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
步骤3：把每集"校对过"的转录稿(?raw=calibrated)拉到本地为 TXT。
  data/<key>/episodes/view_urls.json  ->  data/<key>/transcripts/{vol:03d}_{title}.txt

命名用零填充的 VOL 号前缀，便于按集顺序排序；标题里若无 VOL 号则回退为序号。
view 路由是公开的，无需鉴权；只需 VIEW_API_BASE（缺省取 TRANSCRIBE_API_BASE）。

用法：  PODCAST=feihua python pipeline/3_fetch_calibrated.py [--force]
默认保留已存在的有效转录稿；--force 才刷新有效稿。
"""
import argparse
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
        return r.status, r.read().decode("utf-8")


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

    saved = skipped = 0
    for num, row in by_vol.items():
        title = row.get("title", "")
        fpath = OUT_DIR / f"{num:03d}_{clean_title(title)}.txt"
        # 无 VOL 的序号会随列表补齐而漂移，不能据前缀复用其他节目的稿。
        if VOL_RE.search(title or ""):
            matches = list(OUT_DIR.glob(f"{num:03d}_*.txt"))
            if len(matches) > 1:
                raise SystemExit(f"[fatal] multiple transcripts for {num:03d}")
            if matches:
                fpath = matches[0]
        if fpath.exists() and not args.force:
            try:
                local = fpath.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                pass  # 无效旧稿只有在拿到有效新稿后才替换。
            else:
                if local.strip():
                    skipped += 1
                    continue
        if not API_BASE:
            raise SystemExit("[fatal] set VIEW_API_BASE or TRANSCRIBE_API_BASE (.env)")
        view_url = row.get("view_url", "")
        if not view_url:
            raise SystemExit(f"[fatal] {fpath.name}: no view_url")
        code, text = fetch_calibrated(token_from_url(view_url))
        if code != 200 or not text.strip():
            raise SystemExit(f"[fatal] {fpath.name}: code={code} len={len(text)}")
        C.atomic_write_text(fpath, text)
        saved += 1
        if saved % 20 == 0:
            print(f"  saved {saved}/{len(rows)} ... {fpath.name}")
        time.sleep(0.2)
    print(f"[done] saved={saved} skipped={skipped} -> {OUT_DIR}")


if __name__ == "__main__":
    main()
