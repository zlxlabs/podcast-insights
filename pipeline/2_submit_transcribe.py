#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
步骤2：把节目单每一集提交到 VideoTranscriptAPI 做"分说话人转录"，收集 view url。
  data/<key>/episodes/episodes.json  ->  data/<key>/episodes/view_urls.{json,txt}

设计：
- 直接提交小宇宙原始链接(episode_url)，由 VideoTranscriptAPI 自行下载，无需本地下音频。
- 有界并发(默认2，匹配后端并发能力)，轮询到终态再补位 —— 不打爆后端（后端转录是低并发的，
  突发提交会触发 300s 接收超时雪崩，故必须控速）。
- 断点续跑：state 记录每集状态，已 success 的跳过，inflight 恢复轮询。
- 敏感信息走环境变量：TRANSCRIBE_API_BASE、TRANSCRIBE_TOKEN（Bearer）。

用法：  PODCAST=feihua python pipeline/2_submit_transcribe.py
可调环境变量：CONCURRENCY/POLL_INTERVAL/POLL_TIMEOUT/MAX_RETRY/LIMIT
"""
import json
import os
import time
import urllib.request
import urllib.error
from http.client import IncompleteRead

import _common as C

C.load_dotenv()
CFG = C.load_config()
KEY = CFG["key"]
DD = C.ensure_dirs(KEY)
EPISODES = DD / "episodes" / "episodes.json"
VIEW_JSON = DD / "episodes" / "view_urls.json"
VIEW_TXT = DD / "episodes" / "view_urls.txt"
STATE = DD / "state" / "submit_state.json"

API_BASE = os.environ.get("TRANSCRIBE_API_BASE", "").rstrip("/")
TOKEN = os.environ.get("TRANSCRIBE_TOKEN", "")
VIEW_BASE = (os.environ.get("VIEW_API_BASE") or API_BASE).rstrip("/")
CONCURRENCY = int(os.environ.get("CONCURRENCY", "2"))
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "15"))
POLL_TIMEOUT = float(os.environ.get("POLL_TIMEOUT", "1800"))
MAX_RETRY = int(os.environ.get("MAX_RETRY", "2"))
LIMIT = int(os.environ.get("LIMIT", "0"))
MAX_BACKPRESSURE = 3

TERMINAL_OK = {"success", "completed", "done"}
TERMINAL_BAD = {"failed", "error"}
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def api_post(path, body):
    req = urllib.request.Request(
        API_BASE + path, data=json.dumps(body).encode(), method="POST",
        headers={**AUTH, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, None
    except (OSError, IncompleteRead):
        return 0, None


def api_status(task_id):
    req = urllib.request.Request(API_BASE + f"/api/task/{task_id}", headers=AUTH)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.loads(r.read().decode())
            return d.get("data", d).get("status", "?")
    except Exception:
        return "poll_err"


def load_state():
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise SystemExit(f"[fatal] corrupt_transcribe_state: {STATE}: {e}") from e
    if not isinstance(state, dict):
        raise SystemExit(f"[fatal] corrupt_transcribe_state: {STATE}: expected an object")
    for eid, record in state.items():
        status = record.get("status") if isinstance(record, dict) else None
        valid = status in ("success", "inflight", "failed") and all(
            isinstance(record.get(key, ""), str) for key in ("pubDate", "title"))
        if status == "inflight":
            valid = valid and all(isinstance(record.get(key), str) and record[key]
                                  for key in ("task_id", "view_token")) and (
                type(record.get("attempts")) is int and record["attempts"] > 0)
        if not valid:
            raise SystemExit(f"[fatal] corrupt_transcribe_state: {STATE}: invalid record eid={eid!r}")
    return state


def save_state(state):
    C.atomic_write_text(STATE, json.dumps(state, ensure_ascii=False, indent=2))


def submit(ep):
    """提交一集。注意：API 返回 HTTP 200，业务码在 body.code（200/202 为受理）。"""
    code, payload = api_post("/api/transcribe", {
        "url": ep["episode_url"], "use_speaker_recognition": True})
    biz = payload.get("code") if isinstance(payload, dict) else None
    if code in (0, 503) or biz == 503:
        return "backpressure", None
    if 400 <= code < 500 or (type(biz) is int and biz not in (200, 202)):
        print(f"    submit rejected: eid={ep['eid']} http={code} biz={biz}")
        return "rejected", None
    if 200 <= code < 300 and biz in (200, 202):
        data = payload["data"]
        task_id, view_token = data["task_id"], data["view_token"]
        if all(isinstance(value, str) and value for value in (task_id, view_token)):
            return "accepted", (task_id, view_token)
    raise RuntimeError(f"unexpected transcribe response: http={code} biz={biz}")


def write_outputs(state):
    ok = [v for v in state.values() if v.get("status") == "success"]
    ok.sort(key=lambda x: x.get("pubDate", ""))
    C.atomic_write_text(VIEW_JSON, json.dumps(ok, ensure_ascii=False, indent=2))
    C.atomic_write_text(VIEW_TXT, "".join(f"{v.get('view_url','')}\t{v.get('title','')}\n" for v in ok))


def main():
    state = load_state()
    write_outputs(state)
    eps = sorted(json.loads(EPISODES.read_text(encoding="utf-8")),
                 key=lambda x: x.get("pubDate", ""))
    episodes = {ep["eid"]: ep for ep in eps}
    pending = [ep for ep in (eps[:LIMIT] if LIMIT else eps)
               if state.get(ep["eid"], {}).get("status") not in ("success", "inflight")]
    restored_at = time.time()
    inflight = {eid: {"started": restored_at, "attempts": record["attempts"]}
                for eid, record in state.items() if record["status"] == "inflight"}
    if (pending or inflight) and (not API_BASE or not TOKEN):
        raise SystemExit("[fatal] set TRANSCRIBE_API_BASE and TRANSCRIBE_TOKEN (.env)")
    print(f"[init] podcast={KEY} concurrency={CONCURRENCY} pending={len(pending)} "
          f"resumed={len(inflight)}")

    pi = backpressure = 0

    def start(ep, attempts):
        nonlocal backpressure
        outcome, task = submit(ep)
        eid = ep["eid"]
        if outcome == "backpressure":
            backpressure += 1
            print(f"[backpressure] eid={eid} consecutive={backpressure}/{MAX_BACKPRESSURE}")
            return outcome
        backpressure = 0
        if outcome == "accepted":
            tid, vt = task
            state[eid] = {"status": "inflight", "task_id": tid, "view_token": vt,
                          "attempts": attempts, "title": ep.get("title", ""),
                          "pubDate": ep.get("pubDate", ""), "eid": eid}
            save_state(state)
            inflight[eid] = {"started": time.time(), "attempts": attempts}
            print(f"[start] eid={eid} task={tid[:12]} (inflight={len(inflight)})")
        return outcome

    while inflight or pi < len(pending):
        paused = False
        for eid, info in list(inflight.items()):
            record = state[eid]
            st = api_status(record["task_id"])
            if st in TERMINAL_OK:
                record.update(status="success", view_url=f"{VIEW_BASE}/view/{record['view_token']}")
            elif st in TERMINAL_BAD or time.time() - info["started"] > POLL_TIMEOUT:
                if info["attempts"] <= MAX_RETRY and eid in episodes:
                    if paused:
                        continue
                    outcome = start(episodes[eid], info["attempts"] + 1)
                    if outcome == "accepted":
                        continue
                    if outcome == "backpressure":
                        paused = True
                        if backpressure >= MAX_BACKPRESSURE:
                            break
                        continue
                    # 不用拒绝响应覆盖仍可恢复的任务；仅在本轮重试耗尽时持久化失败。
                    info["attempts"] += 1
                    if info["attempts"] <= MAX_RETRY:
                        continue
                record.update(status="failed", attempts=info["attempts"])
            else:
                continue
            del inflight[eid]
            save_state(state)
            if record["status"] == "success":
                write_outputs(state)
            print(f"[{record['status']}] eid={eid} (inflight={len(inflight)})")

        while not paused and pi < len(pending) and len(inflight) < CONCURRENCY:
            ep = pending[pi]
            outcome = start(ep, 1)
            if outcome == "backpressure":
                break
            if outcome == "rejected":
                eid = ep["eid"]
                state[eid] = {"status": "failed", "attempts": 1, "eid": eid,
                              "title": ep.get("title", ""), "pubDate": ep.get("pubDate", "")}
                save_state(state)
            pi += 1
        if backpressure >= MAX_BACKPRESSURE:
            break
        if inflight or pi < len(pending):
            time.sleep(POLL_INTERVAL)

    n_ok = sum(1 for record in state.values() if record["status"] == "success")
    failed = sorted(eid for eid, record in state.items() if record["status"] == "failed")
    print(f"[done] success={n_ok} failed={len(failed)} failed_eids={failed} -> {VIEW_JSON}")
    return int(bool(failed) or backpressure >= MAX_BACKPRESSURE)


if __name__ == "__main__":
    raise SystemExit(main())
