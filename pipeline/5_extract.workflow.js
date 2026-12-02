export const meta = {
  name: 'extract-podcast-recommendations',
  description: '从播客校对转录稿提取主播的实地/好物/影视剧推荐为结构化JSON（多播客可复用）',
  phases: [{ title: 'Extract', detail: '每集一个Sonnet agent：自检跳过→读稿→提取→写JSON' }],
}

// 本步骤由 Claude Code 的 Workflow 工具运行（不是独立 python 脚本）。
// 通过 args 传参，便于跨播客复用：
//   args = { baseDir, hosts, total, vols? }
//     baseDir : 仓库内 data/<podcast> 的绝对路径（含 transcripts/ 与 extracted/）
//     hosts   : 主播名数组，如 ["肥杰","惠子"]
//     total   : 总集数（默认 234）
//     vols    : 仅处理的集号子集（repair 时用；不传=全量 1..total）
//
// 默认值指向 feihua，方便直接试跑。
let a = args
if (typeof a === 'string') { try { a = JSON.parse(a) } catch (e) { a = {} } }
if (!a || typeof a !== 'object') a = {}
const HOME = process.env.HOME
const BASE = a.baseDir || (HOME ? HOME + '/projects/personal/podcast-insights/data/feihua' : undefined)
if (!BASE) throw new Error('HOME environment variable is required when args.baseDir is omitted')
const HOSTS = Array.isArray(a.hosts) && a.hosts.length ? a.hosts : ['肥杰', '惠子']
const TOTAL = Number(a.total) || 234
const TRANS = BASE + '/transcripts'
const OUT = BASE + '/extracted'
const vols = Array.isArray(a.vols) && a.vols.length ? a.vols
  : Array.from({ length: TOTAL }, (_, i) => i + 1)

const pad = (v) => String(v).padStart(3, '0')
const hostList = HOSTS.join('、')
const shQuote = (s) => "'" + s.replaceAll("'", "'\"'\"'") + "'"

// Workflow 不能直接访问文件系统，agent 通过 Bash 原样执行这段确定性逻辑。
const CHECKPOINT = String.raw`import hashlib, json, sys, tempfile
from pathlib import Path

CATS = ("place", "product", "media")


def reject_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def load_result(path):
    result = json.loads(path.read_text(encoding="utf-8"), parse_constant=reject_constant)
    if (not isinstance(result, dict) or not isinstance(result.get("episode"), dict)
            or not all(isinstance(result.get(k), list) for k in CATS)):
        raise ValueError(f"invalid extract result: {path}")
    return result


def compatible_quote(fragment, anchor):
    if fragment == anchor:
        return bool(fragment)
    if not 0 < len(fragment) <= 50 or not anchor:
        return False
    if fragment in anchor or anchor in fragment:
        return True
    # 只需查恰含 15 个非空白字符的最短窗口；窗口内部仍要求逐字相同。
    nonblank = [i for i, char in enumerate(fragment) if not char.isspace()]
    return any(fragment[start:end + 1] in anchor for start, end in zip(nonblank, nonblank[14:]))


def reapply_proofread(result, out, previous):
    ledger = out.parents[1] / "corrections_applied.json"
    try:
        try:
            raw = json.loads(ledger.read_text(encoding="utf-8"), parse_constant=reject_constant)
        except FileNotFoundError:
            raw = []  # 台账可以缺失，旧发布仍可能包含已应用的校对。
        if not isinstance(raw, list):
            raise ValueError(f"expected a corrections array: {ledger}")
        corrected = [(cat, idx, item) for cat in CATS
                     for idx, item in enumerate(previous.get(cat, []))
                     if item.get("name_corrected") is True and "name_original" in item]
        if not raw and not corrected:
            return
        sys.path.insert(0, str(ledger.parents[2] / "pipeline"))
        from _proofread import NAME_KEY, parse_corrections

        # 步骤 8 也会把漂移跳过的建议写入台账；台账只校验，不作为应用证据。
        if len(parse_corrections(raw)) != len(raw):
            raise ValueError(f"invalid applied correction: {ledger}")
        vol = int(out.stem)
        records = {}
        for cat, idx, item in corrected:
            quote = item.get("quote") or ""
            anchor = item.get("quote_original") or quote
            record = (cat, item["name_original"], item[NAME_KEY[cat]], anchor)
            _, anchors = records.setdefault(record, (f"{vol}-{cat}-{idx}", {anchor}))
            if quote:
                anchors.add(quote)

        # 先在未修改的 draft 上定位，避免一次改名改变后续校对的候选。
        replays = {}
        for (cat, old, new, anchor), (cid, anchors) in records.items():
            key = NAME_KEY[cat]
            named = [i for i, item in enumerate(result[cat]) if item.get(key) in (old, new)]
            quoted = []
            if anchor:
                # 查整个类别，不能让唯一的名称候选掩盖指向别处的引文。
                for i, item in enumerate(result[cat]):
                    fragment = item.get("quote") or ""
                    if any(compatible_quote(fragment, evidence) for evidence in anchors):
                        quoted.append(i)
            if len(quoted) == 1 and named and quoted[0] not in named:
                raise ValueError(f"EXTRACT_PROOFREAD_CONFLICT vol={out.stem} id={cid}")
            if not quoted and len(named) == 1 and anchor and result[cat][named[0]].get("quote"):
                raise ValueError(f"EXTRACT_PROOFREAD_CONFLICT vol={out.stem} id={cid}")
            matches = quoted or named
            if not matches:
                continue
            target = (cat, matches[0])
            if len(matches) > 1 or target in replays:
                raise ValueError(f"EXTRACT_PROOFREAD_AMBIGUOUS vol={out.stem} id={cid}")
            replays[target] = (old, new, anchor)

        for (cat, idx), (old, new, anchor) in replays.items():
            item = result[cat][idx]
            # 保留最初的校对引文供后续重放；当前 quote 仍由步骤 6 校验。
            if anchor:
                item["quote_original"] = anchor
            item["name_original"] = old
            item[NAME_KEY[cat]] = new
            item["name_corrected"] = True
    except Exception:
        print(f"EXTRACT_PROOFREAD_REAPPLY_FAILED vol={out.stem}", file=sys.stderr)
        raise


trans, out = map(Path, sys.argv[1:3])
sources = list(trans.glob(f"{out.stem}_*.txt"))
if len(sources) != 1:
    sys.exit(f"vol={out.stem}: expected one transcript, found {len(sources)}")
content = sources[0].read_bytes()
fingerprint = hashlib.sha256(content).hexdigest()
mismatch = f"EXTRACT_FINGERPRINT_MISMATCH vol={out.stem}"

try:
    previous = load_result(out)
except FileNotFoundError:
    previous = None
except ValueError:
    previous = {}

if len(sys.argv) == 3:
    if previous is not None:
        if previous.get("transcript_sha256") == fingerprint:
            print("VALID")
            sys.exit(0)
        print(mismatch)
    out.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{out.stem}-", dir=out.parent))
    (stage / "transcript.txt").write_bytes(content)
    print(stage)
else:
    stage = Path(sys.argv[3])
    snapshot = stage / "transcript.txt"
    if snapshot.read_bytes() != content:
        sys.exit(f"{mismatch}: transcript changed during extraction")
    draft = stage / "result.json"
    result = load_result(draft)
    reapply_proofread(result, out, previous or {})
    result["transcript_sha256"] = fingerprint
    draft.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")
    draft.replace(out)
    snapshot.unlink()
    stage.rmdir()
    print("OK")`

const RULES = (vol) => {
  const p = pad(vol)
  const out = `${OUT}/${p}.json`
  return `你在处理一档中文播客第 ${vol} 集的"校对转录稿"，提取两位主播（${hostList}）的【推荐内容】为结构化 JSON。

第0步（断点续跑自检）：用 Bash 运行：
  python3 -c ${shQuote(CHECKPOINT)} ${shQuote(TRANS)} ${shQuote(out)}
如果输出 VALID，说明本集已完成，**直接停止**，只返回一行：vol=${vol} skipped
如果命令失败，立即停止并报告错误。否则，记下最后一行的暂存目录；如果还有 EXTRACT_FINGERPRINT_MISMATCH 行，最终回复须带上该标记。

第1步：用 Read 读取暂存目录下的 transcript.txt，它是本次抽取绑定的转录稿快照。
- 文件头部是 front-matter（--- 包裹），含 Title 与 Source（即 source_url）。
- 正文是带说话人标签的口语对话「${HOSTS[0]}：…」「${HOSTS[1] || '嘉宾'}：…」，推荐内容散落在闲聊中、无结构。

要提取的三类（每类是数组，可为空数组）：
1) place（实地/出行）：recommender, name(店名/地点/景点), city(城市或区域，不明填""), category(餐厅/景点/活动/住宿/其他), what(吃了什么或做了什么), verdict, reason, quote, name_corrected
2) product（好物）：recommender, name(产品名), category, why_good, price_hint(无则""), verdict, quote, name_corrected
3) media（影视剧/综艺/书）：recommender, title, type(电影|剧集|综艺|纪录片|书|其他), synopsis(1-2句梗概), why_recommended, verdict, quote, name_corrected

公共规则：
- recommender ∈ {${HOSTS.map((h) => '"' + h + '"').join('、')},"共同"}：按说话人标签判断；两人共同讨论且都认可填"共同"。
- verdict ∈ {"重点推荐","推荐","一般","避雷"}：避雷=明确不推荐/踩坑。
- 专名纠错：店名/地名/剧名/产品名若是 ASR 音译错字，输出纠正后的标准名并 name_corrected=true；拿不准就保留原文、name_corrected=false。
- quote：必须是转录稿里【逐字出现】的原文片段（≤50字，用于反查防幻觉），不要改写或拼接。
- 只提取"明确的推荐或避雷"——主播有正/负评价倾向的才算；顺嘴一提、纯叙事、无评价的不算。宁缺毋滥。

输出 JSON 结构：
{
  "episode": { "vol": ${vol}, "title": "<=Title>", "eid": "<Source URL 中 /episode/ 后的 id>", "source_url": "<=Source>", "pubDate": "" },
  "place": [...], "product": [...], "media": [...]
}

第2步：用 Write 把 JSON 写到暂存目录下的 result.json，不要直接写 ${out}。
- UTF-8，缩进2，中文不要转义成 \\uXXXX。
- 【JSON 合法性，必须遵守】必须是严格合法 JSON。任何字符串值内部若出现引号，一律改用中文引号「」或『』，绝对禁止裸 ASCII 双引号 "。
- 写完后再次执行第0步的原命令，末尾追加一个参数：用 Shell 引号包好的暂存目录路径。脚本校验 JSON 和转录稿，重放适用的专名校对、写入指纹并原子替换 ${out}；若命令失败，立即停止并报告错误（如有 EXTRACT_PROOFREAD_REAPPLY_FAILED、EXTRACT_PROOFREAD_AMBIGUOUS 或 EXTRACT_PROOFREAD_CONFLICT 则附上对应标记），不要直接覆盖输出。

只有打印 OK 才报告成功，返回一行纯文本：vol=${vol} place=<数量> product=<数量> media=<数量>（第0步如有指纹不符则附上 EXTRACT_FINGERPRINT_MISMATCH）`
}

phase('Extract')
const results = await parallel(vols.map((vol) => () =>
  agent(RULES(vol), { label: `vol${pad(vol)}`, phase: 'Extract', model: 'sonnet' })
))

return results.filter(Boolean)
