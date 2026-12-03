#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
步骤6：对结构化提取结果做确定性收尾（不调用 LLM）。
  data/<key>/extracted/{vol:03d}.json  ->  data/<key>/recommendations_all.{json,md}

三件事：
  1) 合法性/完整性校验：列出缺失或 JSON 非法的集数（供回炉重跑）。
  2) quote 反查：每条推荐的 quote 必须能在对应转录稿里逐字命中，否则标 quote_unverified=true。
     （经验：约两成 quote 是 agent 复述/精简而非逐字，内容多属实，仅作存疑标注。）
  3) 聚合：汇总成 recommendations_all.json + 可读的 recommendations_all.md
     （按 类别 -> verdict 分组，标注集数/主播/是否存疑）。

用法：
  PODCAST=feihua python pipeline/6_aggregate.py            # 校验 + 聚合
  PODCAST=feihua python pipeline/6_aggregate.py --list-bad # 只吐缺失/非法集号（逗号分隔，喂回 workflow 的 vols）
  --allow-shrink 允许集数/推荐条数缩水或引文验证退化（不跳过旧 JSON 校验）。
  所有模式都要求 transcripts/ 中至少有一份在用的编号转录稿。
"""
from collections import Counter
import glob
import json
import os
import re
import sys

import _aggregate as A
import _common as C

CFG = C.load_config()
KEY = CFG["key"]
DD = C.data_dir(KEY)
EXTRACTED = DD / "extracted"
TRANS = DD / "transcripts"
EPISODES_META = DD / "episodes" / "episodes.json"
TOTAL = int(os.environ.get("TOTAL", str(CFG.get("total_episodes", 234))))

CATS = ["place", "product", "media"]
CAT_CN = {"place": "实地/出行推荐", "product": "好物推荐", "media": "影视剧推荐"}
VERDICT_ORDER = {"重点推荐": 0, "推荐": 1, "一般": 2, "避雷": 3}
NAME_KEY = A.NAME_KEY
KNOWN_REC = set(CFG.get("hosts", [])) | {"共同"}

# 归一/规范化映射（来自 config），统一传给纯函数 _aggregate.build_row。
MAPS = {
    "prod_norm": CFG.get("category_normalization", {}),
    "media_map": CFG.get("media_type_map", {}),
    "city_overrides": CFG.get("city_canonical", {}).get("overrides", {}),
}


def load_episode_meta():
    """episodes.json -> {eid: {pubDate, description, ...}}（缺失则空表，不阻断聚合）。"""
    if not EPISODES_META.exists():
        print(f"[meta] {EPISODES_META} 不存在，pub_date/description 将留空")
        return {}
    try:
        eps = json.loads(EPISODES_META.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[meta] 读取失败({exc})，pub_date/description 将留空")
        return {}
    return {e.get("eid"): e for e in eps if e.get("eid")}


def transcript_path(vol):
    hits = glob.glob(str(TRANS / f"{vol:03d}_*.txt"))
    return hits[0] if hits else None


def load_transcript(vol, cache):
    if vol not in cache:
        p = transcript_path(vol)
        text = ""
        if p:
            try:
                with open(p, encoding="utf-8") as transcript:
                    text = transcript.read()
            except UnicodeDecodeError as exc:
                raise SystemExit(f"[fatal] invalid UTF-8 transcript: {p}: {exc}") from exc
            if not text.strip():
                raise SystemExit(f"[fatal] empty transcript: {p}")
        cache[vol] = text
    return cache[vol]


def norm(s):
    return re.sub(r"\s+", "", s or "")


def quote_hit(quote, text, ntext):
    if not quote:
        return False
    return quote in text or norm(quote) in ntext


def main():
    if not any(p.is_file() and re.fullmatch(r"[0-9]{3,}_.*\.txt", p.name) for p in TRANS.glob("*.txt")):
        raise SystemExit(f"[fatal] missing_or_empty_transcripts_dir: {TRANS}")

    list_bad = "--list-bad" in sys.argv
    present, missing, invalid = {}, [], []
    for vol in range(1, TOTAL + 1):
        fp = EXTRACTED / f"{vol:03d}.json"
        if not fp.exists():
            missing.append(vol)
            continue
        try:
            present[vol] = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            invalid.append(vol)

    bad = sorted(missing + invalid)
    if list_bad:
        print(",".join(str(v) for v in bad))
        return

    print(f"[check] total={TOTAL} present={len(present)} missing={len(missing)} invalid={len(invalid)}")
    if missing:
        print(f"  missing vols: {missing}")
    if invalid:
        print(f"  invalid vols: {invalid}")

    ep_meta = load_episode_meta()

    tcache, rows = {}, []
    counts = {c: 0 for c in CATS}
    unverified = 0
    transcript_unverified_episodes = set()
    place_unlocated = 0
    by_rec = {}

    for vol in sorted(present):
        d = present[vol]
        ep = d.get("episode", {})
        title = ep.get("title", "")
        ep_url = ep.get("source_url", "")
        pub_date = A.pub_date_of(ep_meta.get(ep.get("eid"), {}).get("pubDate", ""))
        text = load_transcript(vol, tcache)
        ntext = norm(text)
        for cat in CATS:
            for idx, item in enumerate(d.get(cat, []) or []):
                verified = quote_hit(item.get("quote", ""), text, ntext)
                if not verified:
                    unverified += 1
                    if text:
                        transcript_unverified_episodes.add(vol)
                rec = item.get("recommender", "")
                key = rec if rec in KNOWN_REC else "其他"
                by_rec[key] = by_rec.get(key, 0) + 1
                counts[cat] += 1
                row = A.build_row(vol, title, cat, idx, item, verified, MAPS,
                                  ep_url=ep_url, pub_date=pub_date)
                if cat == "place" and row["city_key"] is None:
                    place_unlocated += 1
                rows.append(row)

    distinct_cities = sorted({r["city_key"] for r in rows
                              if r["category"] == "place" and r["city_key"]})

    episodes = A.build_episodes(present, ep_meta)
    transcript_unverified_episodes = sorted(transcript_unverified_episodes)
    if transcript_unverified_episodes:
        print(f"[warn] transcript_unverified_episodes={transcript_unverified_episodes}", file=sys.stderr)

    out_json = DD / "recommendations_all.json"
    if out_json.exists():
        try:
            previous = json.loads(out_json.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SystemExit(f"[fatal] corrupt_existing_aggregate_json: {out_json}: {exc}") from exc
        if not (isinstance(previous, dict) and isinstance(previous.get("episodes"), list)) or any(
            not isinstance(ep, dict) or type(ep.get("vol")) is not int or ep["vol"] < 1
            for ep in previous["episodes"]
        ):
            raise SystemExit(f"[fatal] invalid_existing_aggregate_episodes: {out_json}")
        old_rows = previous.get("items")
        if not isinstance(old_rows, list) or any(
            not isinstance(row, dict) or type(row.get("vol")) is not int or row["vol"] < 1
            or not isinstance(row.get("quote_unverified"), bool)
            for row in old_rows
        ):
            raise SystemExit(f"[fatal] invalid_existing_aggregate_items: {out_json}")
        if "--allow-shrink" not in sys.argv:
            old_vols = {ep["vol"] for ep in previous["episodes"]}
            lost = sorted(old_vols - present.keys())
            old_counts = Counter(row["vol"] for row in old_rows)
            new_counts = Counter(row["vol"] for row in rows)
            emptied = sorted((old_counts.keys() & present.keys()) - new_counts.keys())
            # 只比较既有集号，避免不同集互相抵消或新增集被算作退化。
            old_unverified_by_vol = Counter(row["vol"] for row in old_rows if row["quote_unverified"])
            new_unverified_by_vol = Counter(row["vol"] for row in rows if row["quote_unverified"])
            unverified_increased = sorted(vol for vol in old_vols
                                          if new_unverified_by_vol[vol] > old_unverified_by_vol[vol])
            verified_decreased = sorted(vol for vol in old_vols
                                        if new_counts[vol] - new_unverified_by_vol[vol]
                                        < old_counts[vol] - old_unverified_by_vol[vol])
            if lost or emptied or len(rows) < len(old_rows) or unverified_increased or verified_decreased:
                old_unverified = old_unverified_by_vol.total()
                old_verified = len(old_rows) - old_unverified
                new_verified = len(rows) - unverified
                raise SystemExit(f"[fatal] aggregate_shrink_rejected lost_vols={lost} "
                                 f"emptied_vols={emptied} total_items={len(old_rows)}->{len(rows)} "
                                 f"quote_unverified={old_unverified}->{unverified} "
                                 f"quote_verified={old_verified}->{new_verified} "
                                 f"quote_unverified_increased_vols={unverified_increased} "
                                 f"quote_verified_decreased_vols={verified_decreased}; "
                                 "use --allow-shrink to publish anyway")

    json_text = json.dumps({
        "podcast": {"key": KEY, "name": CFG.get("name", "")},
        "stats": {"episodes_with_data": len(present), "missing": missing,
                  "invalid": invalid, "counts": counts, "total_items": len(rows),
                  "quote_unverified": unverified, "by_recommender": by_rec,
                  "transcript_unverified_episodes": transcript_unverified_episodes,
                  "place_unlocated": place_unlocated,
                  "distinct_cities": len(distinct_cities)},
        "episodes": episodes,
        "items": rows,
    }, ensure_ascii=False, indent=2)

    lines = [f"# 《{CFG.get('name','')}》推荐总清单\n"]
    lines.append(f"- 覆盖集数：{len(present)}/{TOTAL}　推荐总条数：{len(rows)}"
                 f"（实地 {counts['place']} / 好物 {counts['product']} / 影视剧 {counts['media']}）")
    rec_summary = " / ".join(f"{k} {v}" for k, v in by_rec.items())
    lines.append(f"- 推荐人分布：{rec_summary}　|　quote 存疑 {unverified} 条（⚠ 标注）\n")

    def fmt(r):
        it, cat = r["item"], r["category"]
        flag = " ⚠" if r["quote_unverified"] else ""
        head = f"- **{r['name']}**（VOL.{r['vol']:03d}·{r['recommender']}·{r['verdict']}{flag}）"
        if cat == "place":
            extra = f"　{it.get('city','')}｜{it.get('category','')}｜{it.get('what','')}"
            reason = it.get("reason", "")
        elif cat == "product":
            price = it.get("price_hint", "")
            extra = f"　{it.get('category','')}" + (f"｜{price}" if price else "")
            reason = it.get("why_good", "")
        else:
            extra = f"　{it.get('type','')}｜{it.get('synopsis','')}"
            reason = it.get("why_recommended", "")
        return f"{head}{extra}\n  - 理由：{reason}\n  - 原文：「{it.get('quote','')}」"

    for cat in CATS:
        sub = sorted([r for r in rows if r["category"] == cat],
                     key=lambda r: (VERDICT_ORDER.get(r["verdict"], 9), r["vol"]))
        lines.append(f"\n## {CAT_CN[cat]}（{len(sub)} 条）\n")
        cur = None
        for r in sub:
            if r["verdict"] != cur:
                cur = r["verdict"]
                lines.append(f"\n### {cur}\n")
            lines.append(fmt(r))

    C.atomic_write_text(out_json, json_text)
    C.atomic_write_text(DD / "recommendations_all.md", "\n".join(lines) + "\n")
    print(f"[aggregate] items={len(rows)} unverified={unverified}")
    print(f"  -> {out_json}")
    print(f"  -> {DD/'recommendations_all.md'}")
    if bad:
        print(f"[!] {len(bad)} 集缺失/非法，建议回炉：{bad}")


if __name__ == "__main__":
    main()
