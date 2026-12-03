#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
步骤2：把节目单每一集提交到 VideoTranscriptAPI 做"分说话人转录"，收集 view url。
  data/<key>/episodes/episodes.json  ->  data/<key>/episodes/view_urls.{json,txt}

设计：
- 直接提交小宇宙原始链接(episode_url)，由 VideoTranscriptAPI 自行下载，无需本地下音频。
- 有界并发(默认2，匹配后端并发能力)，轮询到终态再补位 —— 不打爆后端（后端转录是低并发的，
  突发提交会触发 300s 接收超时雪崩，故必须控速）。
- 断点续跑：已 success 的跳过，inflight 恢复轮询，submitting 须核对是否已受理。
- 敏感信息走环境变量：TRANSCRIBE_API_BASE、TRANSCRIBE_TOKEN（Bearer）。

用法：  PODCAST=feihua python pipeline/2_submit_transcribe.py
可调环境变量：CONCURRENCY/POLL_INTERVAL/POLL_TIMEOUT/MAX_RETRY/LIMIT
"""
import argparse
import json
import os
import re
import time
import urllib.request
import urllib.error
from collections import Counter, defaultdict
from http.client import IncompleteRead
from urllib.parse import urlsplit

import _common as C

C.load_dotenv()
CFG = C.load_config()
KEY = CFG["key"]
DD = C.ensure_dirs(KEY)
EPISODES = DD / "episodes" / "episodes.json"
VIEW_JSON = DD / "episodes" / "view_urls.json"
VIEW_TXT = DD / "episodes" / "view_urls.txt"
STATE = DD / "state" / "submit_state.json"

API_BASE_SETTING = os.environ.get("TRANSCRIBE_API_BASE")
API_BASE = (API_BASE_SETTING or "").rstrip("/")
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
TASK_ID_NOT_FOUND = object()  # 区分 HTTP 错误码和正常响应中的 status 字符串。
GLOBAL_HTTP_ERRORS = {401, 403, 404, 405}
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SINGLE_LINE_TITLE = str.maketrans("\r\n\t\u2028\u2029", "     ")
# RFC 3986 单个路径段中的 ASCII 字符，不允许百分号转义。
PATH_IDENTIFIER = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:@-]+")


class UnsafeTranscribeIdentifier(SystemExit):
    """收到不能放入 URL 路径段的标识，不能提交本次回执。"""


def validate_identifier(value, field, error):
    if not isinstance(value, str) or not value:
        raise SystemExit(f"{error}: expected a non-empty data.{field} string")
    if not PATH_IDENTIFIER.fullmatch(value) or value in (".", ".."):
        raise UnsafeTranscribeIdentifier(f"{error}: unsafe data.{field} path segment")


def is_http_url(url):
    if any(char.isspace() or ord(char) < 32 or char in "\\\x7f" for char in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port  # urlsplit 本身不检查端口格式和范围。
        return (parts.scheme in ("http", "https") and bool(parts.hostname)
                and (port is not None or not parts.netloc.endswith(":")))
    except ValueError:
        return False


def read_api_json(response, endpoint):
    error = f"[fatal] invalid_transcribe_response: {endpoint}"
    try:
        payload = json.loads(response.read())
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise SystemExit(f"{error}: expected valid JSON") from e
    if not isinstance(payload, dict):
        raise SystemExit(f"{error}: expected a JSON object")
    return payload


def api_post(path, body):
    req = urllib.request.Request(
        API_BASE + path, data=json.dumps(body).encode(), method="POST",
        headers={**AUTH, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, read_api_json(r, f"POST {path}")
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, None
    except (OSError, IncompleteRead):
        return 0, None


def api_status(task_id):
    req = urllib.request.Request(API_BASE + f"/api/task/{task_id}", headers=AUTH)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            payload = read_api_json(r, "GET /api/task/")
    except urllib.error.HTTPError as e:
        with e:
            if e.code == 404:
                try:
                    body = json.loads(e.read())
                except (json.JSONDecodeError, UnicodeDecodeError):
                    body = None
                if isinstance(body, dict) and body.get("error_code") == "task_id_not_found":
                    return TASK_ID_NOT_FOUND
        if e.code in GLOBAL_HTTP_ERRORS:
            raise SystemExit(f"[fatal] transcribe_global_http_error: GET /api/task/ http={e.code}") from e
        return "poll_err"
    except (OSError, IncompleteRead):
        return "poll_err"

    error = "[fatal] invalid_transcribe_response: GET /api/task/"
    data = payload.get("data")
    if not isinstance(data, dict):
        raise SystemExit(f"{error}: expected a data object")
    status = data.get("status")
    if not isinstance(status, str) or not status.strip():
        raise SystemExit(f"{error}: expected a non-empty data.status string")
    for field in ("task_id", "view_token"):
        if field in data:
            validate_identifier(data[field], field, error)
    return status


def read_strict_json(path, kind):
    error = f"[fatal] corrupt_transcribe_{kind}: {path}"

    def reject_duplicate_keys(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise SystemExit(f"{error}: duplicate_json_key_in_{kind}: key={key!r}")
            obj[key] = value
        return obj

    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=reject_duplicate_keys)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise SystemExit(f"{error}: {e}") from e


def load_state():
    try:
        state = read_strict_json(STATE, "state")
    except FileNotFoundError:
        return None
    if not isinstance(state, dict):
        raise SystemExit(f"[fatal] corrupt_transcribe_state: {STATE}: expected an object")
    for eid, record in state.items():
        status = record.get("status") if isinstance(record, dict) else None
        valid = status in ("success", "inflight", "failed", "submitting") and all(
            isinstance(record.get(key, ""), str) for key in ("pubDate", "title"))
        if status == "success":
            url = record.get("view_url")
            valid = valid and isinstance(url, str) and bool(url.strip())
        if status == "inflight":
            valid = valid and all(isinstance(record.get(key), str) and record[key]
                                  for key in ("task_id", "view_token")) and (
                type(record.get("attempts")) is int and record["attempts"] > 0)
        if not valid:
            raise SystemExit(f"[fatal] corrupt_transcribe_state: {STATE}: invalid record eid={eid!r}")
        if status == "inflight":
            error = f"[fatal] invalid_transcribe_response: {STATE}: eid={eid!r}"
            for field in ("task_id", "view_token"):
                validate_identifier(record[field], field, error)
    return state


def read_txt_views(json_rows, episodes):
    error = f"[fatal] corrupt_transcribe_views: {VIEW_TXT}"
    try:
        with VIEW_TXT.open(encoding="utf-8", newline="") as stream:
            text = stream.read()
    except FileNotFoundError:
        return []
    except UnicodeDecodeError as e:
        raise SystemExit(f"{error}: {e}") from e
    if text and not text.endswith("\n"):
        raise SystemExit(f"{error}: missing final newline")

    # 旧写入器未转义标题。只接纳有原始标题佐证的物理续行，不能把坏记录当作标题。
    legacy_titles = defaultdict(list)
    for url, source in ((None, episodes), ("view_url", json_rows)):
        for row in source:
            first, *rest = row.get("title", "").split("\n")
            if rest:
                legacy_titles[row[url] if url else None, first].append(rest)
    lines = text.split("\n")[:-1]
    rows = []
    until = 0
    for index, physical in enumerate(lines):
        if index < until:
            continue
        line = physical.removesuffix("\r")
        if not line.strip():
            continue
        fields = line.split("\t", 1)
        if len(fields) != 2 or not is_http_url(fields[0]):
            raise SystemExit(f"{error}: invalid record line={index + 1}")
        url, title = fields
        raw_title = physical.split("\t", 1)[1]
        candidates = legacy_titles.get((url, raw_title), []) + legacy_titles.get((None, raw_title), [])
        extra = max((len(rest) for rest in candidates
                     if rest == lines[index + 1:index + 1 + len(rest)]), default=0)
        if extra:
            until = index + 1 + extra
            title = "\n".join([raw_title, *lines[index + 1:until]])
        rows.append({"view_url": url, "title": title})
    return rows


def recover_view_eids(rows, episodes, explicit_eids, *fields, single_line_titles=False):
    def metadata(row):
        return tuple(row.get(field, "") for field in fields)

    episodes_by_metadata = defaultdict(dict)
    for episode in episodes:
        key = metadata(episode)
        episodes_by_metadata[key][episode["eid"]] = episode
        if single_line_titles:
            # TXT 只有标题：精确标题和单行化标题必须共享候选集合。
            normalized = (key[0].translate(SINGLE_LINE_TITLE),)
            episodes_by_metadata[normalized][episode["eid"]] = episode
    view_counts = Counter(map(metadata, rows))
    for row in rows:
        eid = row.get("eid")
        if eid is None:
            key = metadata(row)
            candidates = episodes_by_metadata.get(key, {})
            if all(key) and len(candidates) == view_counts[key] == 1:
                eid, episode = next(iter(candidates.items()))
                if single_line_titles and eid not in explicit_eids:
                    row = dict(row, title=episode["title"])
            if eid is None or eid in explicit_eids:
                eid = f"legacy-view:{row['view_url']}"
        yield dict(row, eid=eid, status="success")


def merge_existing_views(episodes, state):
    try:
        rows = read_strict_json(VIEW_JSON, "views")
    except FileNotFoundError:
        rows = []
    error = f"[fatal] corrupt_transcribe_views: {VIEW_JSON}"
    if not isinstance(rows, list):
        raise SystemExit(f"{error}: expected an array")
    explicit_urls = {}
    by_url = {}
    for index, row in enumerate(rows):
        if (not isinstance(row, dict)
                or not isinstance(row.get("view_url"), str) or not row["view_url"].strip()
                or not all(isinstance(row.get(key, ""), str) for key in ("title", "pubDate"))):
            raise SystemExit(f"{error}: invalid record index={index}")
        eid = row.get("eid", "")
        if "eid" in row and (not isinstance(eid, str) or not eid.strip()):
            raise SystemExit(f"{error}: invalid eid at index={index}")
        url = row["view_url"]
        first = by_url.get(url, {})
        merged = {**row, **first}
        if eid and not eid.startswith("legacy-view:"):
            if explicit_urls.setdefault(eid, url) != url and (state is None or eid not in state):
                reason = f"{STATE} is missing" if state is None else f"{STATE} has no record for that eid"
                raise SystemExit(f"[fatal] ambiguous_transcribe_view_recovery: eid={eid!r} has multiple "
                                 f"view URLs in {VIEW_JSON}, but {reason}")
            if not first.get("eid") or first["eid"].startswith("legacy-view:"):
                merged["eid"] = eid
        by_url[url] = merged

    txt_rows = read_txt_views(rows, episodes)
    # URL 是投影的身份，eid 只用于恢复检查点。先保留 JSON 顺序和字段，再补 TXT。
    existing_views = {view["view_url"]: view for view in
                      recover_view_eids(by_url.values(), episodes, explicit_urls.keys(), "title", "pubDate")}
    for view in recover_view_eids(txt_rows, episodes, set(), "title", single_line_titles=True):
        existing_views.setdefault(view["view_url"], view).setdefault("title", view["title"])
    needs_rewrite = len(existing_views) > len(by_url) or len(by_url) < len(rows) or any(
        "\n" in view["title"] for view in txt_rows)
    return existing_views, needs_rewrite


def save_state(state):
    C.atomic_write_text(STATE, json.dumps(state, ensure_ascii=False, indent=2))


def submit(ep):
    """提交一集。注意：API 返回 HTTP 200，业务码在 body.code（200/202 为受理）。"""
    code, payload = api_post("/api/transcribe", {
        "url": ep["episode_url"], "use_speaker_recognition": True})
    if code in GLOBAL_HTTP_ERRORS:
        return "global_error", code
    if code == 0:
        require_submit_confirmation({ep["eid"]})
    error = "[fatal] invalid_transcribe_response: POST /api/transcribe"
    biz = payload.get("code") if 200 <= code < 300 else None
    if 200 <= code < 300 and type(biz) is not int:
        raise SystemExit(f"{error}: expected an integer code")
    if code == 503 or biz == 503:
        return "backpressure", None
    if 400 <= code < 500 or (biz is not None and biz not in (200, 202)):
        print(f"    submit rejected: eid={ep['eid']} http={code} biz={biz}")
        return "rejected", None
    if biz not in (200, 202):
        raise SystemExit(f"{error}: unexpected HTTP status {code}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise SystemExit(f"{error}: expected a data object")
    task_id, view_token = data.get("task_id"), data.get("view_token")
    for field, value in (("task_id", task_id), ("view_token", view_token)):
        validate_identifier(value, field, error)
    return "accepted", (task_id, view_token)


def write_outputs(state, existing_views):
    # 成功回执只更新同一 URL；本轮已发布的链接也留在原位置。
    successes = (record for record in state.values() if record["status"] == "success")
    for record in sorted(successes, key=lambda x: x.get("pubDate", "")):
        url = record["view_url"]
        existing_views[url] = {**existing_views.get(url, {}), **record}
    ok = list(existing_views.values())
    C.atomic_write_text(VIEW_JSON, json.dumps(ok, ensure_ascii=False, indent=2))
    C.atomic_write_text(VIEW_TXT, "".join(
        f"{v['view_url']}\t{v.get('title', '').translate(SINGLE_LINE_TITLE)}\n" for v in ok))


def require_submit_confirmation(eids):
    if eids:
        raise SystemExit(f"[fatal] submitting_state_requires_confirm: eids={sorted(eids)}; "
                         "verify remote acceptance before using --retry-unknown")


def main():
    parser = argparse.ArgumentParser(description="Submit podcast episodes for transcription")
    parser.add_argument("--retry-unknown", action="store_true",
                        help="after manual verification, retry episodes left in submitting")
    retry_unknown = parser.parse_args().retry_unknown
    if API_BASE_SETTING is not None and (
            any(char in API_BASE_SETTING for char in "?#<>") or not is_http_url(API_BASE_SETTING)
            or "%" in urlsplit(API_BASE_SETTING).netloc):
        raise SystemExit("[fatal] invalid TRANSCRIBE_API_BASE: expected an http(s) URL with a valid host and port, "
                         "without encoded authority, query, fragment, angle brackets or whitespace")
    loaded_state = load_state()
    state = {} if loaded_state is None else loaded_state
    eps = sorted(json.loads(EPISODES.read_text(encoding="utf-8")),
                 key=lambda x: x.get("pubDate", ""))
    existing_views, needs_rewrite = merge_existing_views(eps, loaded_state)
    for view in existing_views.values():
        state.setdefault(view["eid"], view)
    startup_views = {}
    if loaded_state is not None or needs_rewrite or (not VIEW_JSON.exists() and VIEW_TXT.exists()):
        startup_views = {path: path.read_bytes() if path.exists() else None for path in (VIEW_JSON, VIEW_TXT)}
        write_outputs(state, existing_views)

    def restore_startup_views():
        for path, original in startup_views.items():
            if original is None:
                path.unlink()
            elif path.read_bytes() != original:
                C.atomic_write_text(path, original.decode("utf-8"))

    unknown = {eid for eid, record in state.items() if record["status"] == "submitting"}
    if not retry_unknown:
        require_submit_confirmation(unknown)
    episodes = {ep["eid"]: ep for ep in eps}
    pending = [ep for ep in (eps[:LIMIT] if LIMIT else eps)
               if state.get(ep["eid"], {}).get("status") not in ("success", "inflight")
               and (retry_unknown or ep["eid"] not in unknown)]
    if retry_unknown:
        require_submit_confirmation(unknown - {ep["eid"] for ep in pending})
    restored_at = time.time()
    inflight = {eid: {"started": restored_at, "attempts": record["attempts"]}
                for eid, record in state.items() if record["status"] == "inflight"}
    if (pending or inflight) and (not API_BASE or not TOKEN):
        raise SystemExit("[fatal] set TRANSCRIBE_API_BASE and TRANSCRIBE_TOKEN (.env)")
    print(f"[init] podcast={KEY} concurrency={CONCURRENCY} pending={len(pending)} "
          f"resumed={len(inflight)}")

    pi = backpressure = 0
    timed_out = []
    # 等槽期间缓存终态；原任务检查点保持不变，供进程重启时恢复。
    deferred_retries = set()

    def start(ep, attempts):
        nonlocal backpressure
        eid = ep["eid"]
        previous = state.get(eid)
        before_submit = STATE.read_bytes() if STATE.exists() else None
        record = {"status": "submitting", "attempts": attempts, "title": ep.get("title", ""),
                  "pubDate": ep.get("pubDate", ""), "eid": eid}
        state[eid] = record
        save_state(state)
        try:
            outcome, task = submit(ep)
        except UnsafeTranscribeIdentifier as e:
            # 保留 POST 发出前的崩溃保护，但收到不安全标识后恢复原检查点字节。
            if before_submit is None:
                STATE.unlink()
            else:
                C.atomic_write_text(STATE, before_submit.decode("utf-8"))
            restore_startup_views()
            raise SystemExit(f"{e}; verify remote acceptance before resubmitting") from e
        if outcome == "accepted":
            tid, vt = task
            record.update(status="inflight", task_id=tid, view_token=vt)
            save_state(state)
            inflight[eid] = {"started": time.time(), "attempts": attempts}
            print(f"[start] eid={eid} task={tid[:12]} (inflight={len(inflight)})")
        elif outcome == "rejected" and eid not in inflight:
            record["status"] = "failed"
            save_state(state)
        else:
            # 已收到明确拒绝：撤回本次意图，不丢失旧任务，也不把缺失状态变成空文件。
            if previous is None:
                del state[eid]
            else:
                state[eid] = previous
            if before_submit is not None:
                save_state(state)
            else:
                STATE.unlink()
        if outcome == "global_error":
            raise SystemExit(f"[fatal] transcribe_global_http_error: POST /api/transcribe http={task}")
        if outcome == "backpressure":
            backpressure += 1
            print(f"[backpressure] eid={eid} consecutive={backpressure}/{MAX_BACKPRESSURE}")
        else:
            backpressure = 0
        return outcome

    while inflight or pi < len(pending):
        waiting_for_slot = backpressure >= MAX_BACKPRESSURE
        paused = waiting_for_slot
        polling = False
        occupied = len(inflight) + len(timed_out)
        for eid, info in list(inflight.items()):
            record = state[eid]
            deferred = eid in deferred_retries
            try:
                st = "failed" if deferred else api_status(record["task_id"])
            except UnsafeTranscribeIdentifier:
                restore_startup_views()
                raise
            if st is TASK_ID_NOT_FOUND:
                record.update(status="failed", error_code="task_id_not_found")
            elif st in TERMINAL_OK:
                record.update(status="success", view_url=f"{VIEW_BASE}/view/{record['view_token']}")
            elif st in TERMINAL_BAD:
                if info["attempts"] <= MAX_RETRY and eid in episodes:
                    # 当前任务已终态，其他因容量延后的终态任务也不占槽。
                    active = len(inflight) - len(deferred_retries) - (not deferred)
                    if active + len(timed_out) >= CONCURRENCY:
                        deferred_retries.add(eid)
                        continue
                    if paused:
                        continue
                    deferred_retries.discard(eid)
                    outcome = start(episodes[eid], info["attempts"] + 1)
                    if outcome == "accepted":
                        polling = True
                        continue
                    if outcome == "backpressure":
                        paused = True
                        continue
                    # 不用拒绝响应覆盖仍可恢复的任务；仅在本轮重试耗尽时持久化失败。
                    info["attempts"] += 1
                    if info["attempts"] <= MAX_RETRY:
                        continue
                record.update(status="failed", attempts=info["attempts"])
            else:
                if time.time() - info["started"] > POLL_TIMEOUT:
                    # 本地停止轮询，远端可能仍占用并发额度；下次从原任务续跑。
                    timed_out.append(eid)
                    del inflight[eid]
                else:
                    polling = True
                continue
            del inflight[eid]
            save_state(state)
            if record["status"] == "success":
                write_outputs(state, existing_views)
                startup_views.clear()  # 新成功发布不是可撤回的启动修复。
            print(f"[{record['status']}] eid={eid} (inflight={len(inflight)})")

        # 达到容量上限后先轮询；释放槽位或不再有可轮询任务时恢复有界提交。
        if len(inflight) + len(timed_out) < occupied or (waiting_for_slot and not polling):
            backpressure = 0
            if waiting_for_slot:
                paused = False
        # 新任务补位时给检查点仍在 inflight 中的待重投任务预留槽位。
        while not paused and pi < len(pending) and len(inflight) + len(timed_out) < CONCURRENCY:
            outcome = start(pending[pi], 1)
            if outcome == "backpressure":
                break
            pi += 1
        if backpressure >= MAX_BACKPRESSURE and not polling:
            break
        if timed_out and len(inflight) == len(deferred_retries) and len(timed_out) >= CONCURRENCY:
            break
        if inflight or pi < len(pending):
            time.sleep(POLL_INTERVAL)

    n_ok = sum(1 for record in state.values() if record["status"] == "success")
    failed = sorted(eid for eid, record in state.items() if record["status"] == "failed")
    print(f"[done] success={n_ok} failed={len(failed)} failed_eids={failed} "
          f"timed_out_eids={sorted(timed_out)} -> {VIEW_JSON}")
    return int(bool(failed or timed_out) or backpressure >= MAX_BACKPRESSURE)


if __name__ == "__main__":
    raise SystemExit(main())
