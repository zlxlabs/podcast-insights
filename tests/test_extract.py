"""Run the actual Workflow prompt's Bash command without calling Sonnet."""

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / "pipeline/5_extract.workflow.js"
LEGACY = ROOT / "data/feihua/extracted/001.json"
MISMATCH = "EXTRACT_FINGERPRINT_MISMATCH vol=001"
EPISODE_232_PREFIX = "我统计了一下，我们在二十天之内去吃了五次。"
EPISODE_232_INTERIOR = "这碗面，我中间还有一次，因为去的时候有点晚"


@pytest.fixture
def vol():
    return 1


@pytest.fixture
def extract(tmp_path, vol):
    base = tmp_path / "data/feihua"
    transcript = base / f"transcripts/{vol:03d}_本集.txt"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("肥杰：推荐喜顶。\n惠子：同意。\n", encoding="utf-8")
    out = base / f"extracted/{vol:03d}.json"
    out.parent.mkdir()
    node = """
const source = require('node:fs').readFileSync(process.argv[1], 'utf8')
const run = new (Object.getPrototypeOf(async function () {}).constructor)(
  'args', 'phase', 'parallel', 'agent', source.replace('export const meta', 'const meta'))
run({ baseDir: process.argv[2], vols: [Number(process.argv[3])] }, () => {},
    tasks => Promise.all(tasks.map(task => task())), prompt => prompt)
  .then(prompts => console.log(JSON.stringify(prompts)))
"""
    prompts = subprocess.run(
        ["node", "-e", node, str(WORKFLOW), str(base), str(vol)],
        check=True, capture_output=True, text=True,
    )
    prompt, = json.loads(prompts.stdout)
    command = prompt.split("用 Bash 运行：\n  ", 1)[1].split("\n如果输出 VALID", 1)[0]
    return transcript, out, command


@pytest.fixture
def scripts(tmp_path):
    scripts = tmp_path / "pipeline"
    shutil.copytree(ROOT / "pipeline", scripts)
    shutil.copytree(ROOT / "config", tmp_path / "config")
    return scripts


def _aggregate(scripts, out, env):
    subprocess.run([sys.executable, str(scripts / "6_aggregate.py")],
                   env=env, check=True, capture_output=True, text=True)
    return json.loads((out.parents[1] / "recommendations_all.json").read_bytes())["items"]


def _run(command, stage=None):
    if stage is not None:
        command += " " + shlex.quote(str(stage))
    return subprocess.run(["bash", "-c", command], capture_output=True, text=True)


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _result(title):
    return {"episode": {"vol": 1, "title": title}, "place": [], "product": [], "media": []}


def _stage(transcript, command):
    preflight = _run(command)
    lines = preflight.stdout.splitlines()
    vol = transcript.name.split("_", 1)[0]
    assert lines[:1] == [f"EXTRACT_FINGERPRINT_MISMATCH vol={vol}"], preflight
    assert preflight.returncode == 0, preflight.stderr
    stage = Path(lines[1])
    assert (stage / "transcript.txt").read_bytes() == transcript.read_bytes()
    return stage


def _publish(transcript, out, command, stage):
    result = _result("重新抽取")
    (stage / "result.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    with out.open("rb") as old:
        previous = old.read()
        published = _run(command, stage)
        assert (published.returncode, published.stdout) == (0, "OK\n"), published.stderr
        old.seek(0)
        assert old.read() == previous, "发布应替换文件而不是就地覆盖"
    assert json.loads(out.read_bytes()) == {**result, "transcript_sha256": _sha(transcript)}
    assert not stage.exists()


@pytest.mark.parametrize("change", ["replace", "truncate"])
def test_checkpoint_hit_then_reextract_on_changed_transcript(extract, change):
    transcript, out, command = extract
    out.write_text(json.dumps({**_result("旧抽取"), "transcript_sha256": _sha(transcript)}))
    previous = out.read_bytes()
    hit = _run(command)
    assert (hit.returncode, hit.stdout) == (0, "VALID\n")
    assert list(out.parent.iterdir()) == [out]

    stat = transcript.stat()
    prefix, suffix = transcript.read_bytes().split(b"\n", 1)
    if change == "replace":
        transcript.write_bytes(prefix.replace("喜顶".encode(), "南门".encode()) + b"\n" + suffix)
        assert transcript.stat().st_size == stat.st_size
        os.utime(transcript, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert transcript.stat().st_mtime_ns == stat.st_mtime_ns
    else:
        transcript.write_bytes(prefix + b"\n")
        assert transcript.stat().st_size < stat.st_size

    stage = _stage(transcript, command)
    assert out.read_bytes() == previous
    _publish(transcript, out, command, stage)
    assert _run(command).stdout == "VALID\n"


@pytest.mark.parametrize("old_output", ["legacy", "malformed", "nonstandard"])
def test_invalid_or_legacy_output_is_rebuilt(extract, old_output):
    transcript, out, command = extract
    if old_output == "legacy":
        out.write_bytes(LEGACY.read_bytes())
    else:
        result = {**_result("坏抽取"), "transcript_sha256": _sha(transcript)}
        if old_output == "nonstandard":
            result["product"] = [float("nan")]
        invalid = json.dumps(result)
        out.write_text(invalid[:-1] if old_output == "malformed" else invalid, encoding="utf-8")
    _publish(transcript, out, command, _stage(transcript, command))


@pytest.mark.parametrize(("trigger", "layout"), [
    ("legacy", "same"),
    ("transcript_changed", "same"),
    ("transcript_changed", "shifted"),
    ("transcript_changed", "quoted"),
    ("transcript_changed", "variant"),
    ("transcript_changed", "variant_ambiguous"),
    ("transcript_changed", "overwritten"),
    ("transcript_changed", "ambiguous"),
    ("transcript_changed", "collision"),
])
def test_reextract_preserves_proofread_through_aggregate(extract, scripts, tmp_path, monkeypatch, trigger, layout):
    transcript, out, command = extract
    monkeypatch.chdir(tmp_path.parent)  # Bash 不必从 workflow 的仓库根目录启动
    env = {**os.environ, "PODCAST": "feihua", "TOTAL": "1"}
    variant = layout in ("variant", "variant_ambiguous")
    before, after, quote = ("今半（銀座店）", "人形町今半", "今半的小海鲜好吃。") if variant else (
        "微煌", "威皇", "微煌的小海鲜好吃。"
    )
    first_quote = quote if layout == "collision" else "喜顶不错。"
    media_quote = "还推荐《都是她的错》。"
    transcript.write_text(f"肥杰：喜顶不错。{quote}{media_quote}\n", encoding="utf-8")

    old = _result("旧抽取")
    first_name = "威皇" if layout == "collision" else "喜鼎"
    old["place"] = [{"name": first_name, "quote": first_quote}, {"name": before, "quote": quote}]
    old["media"] = [{"title": "都是他的错", "quote": media_quote}]
    if trigger == "transcript_changed":
        old["transcript_sha256"] = _sha(transcript)
    out.write_text(json.dumps(old), encoding="utf-8")
    corrections = [
        dict(id=cid, old_name=original, new_name=corrected_name, confidence=0.95, evidence="作者简介")
        for cid, original, corrected_name in [
            ("1-place-0", first_name, "喜顶"),
            ("1-place-1", before, after),
            ("1-media-0", "都是他的错", "都是她的错"),
        ]
    ]
    raw = tmp_path / "corrections_raw.json"
    raw.write_text(json.dumps({"corrections": corrections}), encoding="utf-8")
    subprocess.run([sys.executable, str(scripts / "8_proofread.py"), "--apply", str(raw)],
                   env=env, check=True, capture_output=True, text=True)
    ledger = out.parents[1] / "corrections_applied.json"
    assert json.loads(ledger.read_bytes()) == corrections
    previous = out.read_bytes()
    corrected = json.loads(previous)
    assert [i["name"] for i in corrected["place"]] == ["喜顶", after]
    assert corrected["place"][1] == {
        "name": after, "name_original": before, "name_corrected": True, "quote": quote,
    }
    assert corrected["media"][0]["title"] == "都是她的错"
    if layout == "overwritten":
        other = _result("另一集")
        other["episode"]["vol"] = 2
        other["place"] = [{"name": "猫本站"}]
        other_out = out.with_name("002.json")
        other_out.write_text(json.dumps(other), encoding="utf-8")
        second_batch = [dict(id="2-place-0", old_name="猫本站", new_name="墨尔本站",
                             confidence=0.95, evidence="作者简介")]
        raw.write_text(json.dumps({"corrections": second_batch}), encoding="utf-8")
        subprocess.run([sys.executable, str(scripts / "8_proofread.py"), "--apply", str(raw)],
                       env=env, check=True, capture_output=True, text=True)
        assert json.loads(ledger.read_bytes()) == second_batch
        assert json.loads(other_out.read_bytes())["place"][0]["name"] == "墨尔本站"
        assert out.read_bytes() == previous
        env["TOTAL"] = "2"
    if trigger == "transcript_changed":
        assert _run(command).stdout == "VALID\n"
        transcript.write_text(f"肥杰：喜顶不错。{quote}路过另一家微煌。{media_quote}\n", encoding="utf-8")

    stage = _stage(transcript, command)
    assert out.read_bytes() == previous
    fresh = _result("新抽取")
    expected_places = [("喜顶", "喜鼎", True), ("另一家店", None, None)]
    if layout == "same":
        fresh["place"] = [{"name": "喜鼎", "quote": first_quote}, {"name": "另一家店"}]
    elif layout == "collision":
        fresh["place"] = [{"name": "威皇", "quote": quote}]
    else:
        fresh["place"] = old["place"][1:] + old["place"][:1]
        expected_places = [(after, before, True), ("喜顶", "喜鼎", True)]
        if variant:
            fresh["place"][0] = {"name": "今半", "quote": quote}
        if layout == "quoted":
            fresh["place"].append({"name": "微煌", "quote": "路过另一家微煌。"})
            expected_places.append(("微煌", None, None))
        elif layout in ("ambiguous", "variant_ambiguous"):
            fresh["place"].append(dict(fresh["place"][0]))
    fresh["media"] = [{"title": "都是她的错", "quote": media_quote}]
    draft = stage / "result.json"
    draft_bytes = json.dumps(fresh, ensure_ascii=False).encode("utf-8")
    draft.write_bytes(draft_bytes)
    published = _run(command, stage)
    if layout in ("ambiguous", "collision", "variant_ambiguous"):
        assert published.returncode != 0 and "OK" not in published.stdout
        assert "EXTRACT_PROOFREAD_CONFLICT vol=001 id=1-place-1 reason=ambiguous" in published.stderr
        assert out.read_bytes() == previous
        assert draft.read_bytes() == draft_bytes
        return
    assert (published.returncode, published.stdout) == (0, "OK\n"), published.stderr
    publication = json.loads(out.read_bytes())
    assert publication["episode"]["title"] == "新抽取"
    assert [(item["name"], item.get("name_original"), item.get("name_corrected"))
            for item in publication["place"]] == expected_places
    assert _run(command).stdout == "VALID\n"

    rows = _aggregate(scripts, out, env)
    assert {row["id"]: (row["name"], row["item"].get("name_original"),
                        row["item"].get("name_corrected")) for row in rows} == {
        **{f"1-place-{idx}": expected for idx, expected in enumerate(expected_places)},
        "1-media-0": ("都是她的错", "都是他的错", True),
        **({"2-place-0": ("墨尔本站", "猫本站", True)} if layout == "overwritten" else {}),
    }


@pytest.mark.parametrize("vol", [212])
@pytest.mark.parametrize("with_exact", [False, True], ids=["foreign_only", "alongside_exact"])
def test_reextract_does_not_rebind_episode_212_short_quote(extract, scripts, vol, with_exact):
    transcript, out, command = extract
    previous = (ROOT / f"data/feihua/extracted/{vol}.json").read_bytes()
    out.write_bytes(previous)
    release = json.loads(previous)
    legacy = next(item for item in release["place"] if item["name"] == "北师大学五食堂鸡蛋灌饼窗口")
    assert legacy["quote"] == "我贼喜欢吃。"
    transcript.write_text("肥杰：鸡蛋灌饼我贼喜欢吃。\n惠子：老鸭粉丝汤我特别喜欢吃。\n", encoding="utf-8")
    unrelated = {"name": "老鸭粉丝汤店", "quote": "喜欢吃。", "name_corrected": False}
    fresh = {"episode": release["episode"], "place": [unrelated], "product": [], "media": []}
    expected = [unrelated]
    if with_exact:
        candidate = {"name": "鸡蛋灌饼摊", "quote": legacy["quote"], "name_corrected": False}
        fresh["place"].append(candidate)
        expected.append({**candidate, "name": legacy["name"], "name_original": legacy["name_original"],
                         "name_corrected": True, "quote_original": legacy["quote"]})
    stage = _stage(transcript, command)
    (stage / "result.json").write_text(json.dumps(fresh, ensure_ascii=False), encoding="utf-8")

    published = _run(command, stage)
    assert (published.returncode, published.stdout) == (0, "OK\n"), published.stderr
    assert json.loads(out.read_bytes()) == {**fresh, "place": expected, "transcript_sha256": _sha(transcript)}


@pytest.mark.parametrize("vol", [232])
@pytest.mark.parametrize("fragment", ["prefix", "interior", "ambiguous", "over_limit"])
def test_reextract_replays_shortened_episode_232_quote(extract, scripts, vol, fragment):
    transcript, out, command = extract
    previous = (ROOT / f"data/feihua/extracted/{vol}.json").read_bytes()
    out.write_bytes(previous)
    release = json.loads(previous)
    legacy = next(item for item in release["place"] if item["name"] == "沪西鳝筒面")
    long_quote = legacy["quote"]
    assert len(long_quote) == 59
    if fragment == "over_limit":
        short_quote = long_quote[:51]
    elif fragment == "interior":
        short_quote = EPISODE_232_INTERIOR
    else:
        short_quote = EPISODE_232_PREFIX
    transcript.write_text(f"肥杰：{long_quote}\n", encoding="utf-8")

    # 草稿名字是第三种写法，唯一逐字片段才是能定位旧校对的线索。
    candidate = {"name": "沪西老弄堂面馆", "quote": short_quote, "name_corrected": False}
    fresh = {"episode": release["episode"], "place": [candidate], "product": [], "media": []}
    if fragment in ("ambiguous", "over_limit"):
        candidate["name"] = legacy["name_original"]
    if fragment == "ambiguous":
        fresh["place"].append({**candidate, "name": "另一家面馆"})
    stage = _stage(transcript, command)
    draft = stage / "result.json"
    draft_bytes = json.dumps(fresh, ensure_ascii=False).encode("utf-8")
    draft.write_bytes(draft_bytes)
    published = _run(command, stage)
    if fragment in ("ambiguous", "over_limit"):
        assert published.returncode != 0 and "OK" not in published.stdout
        reason = " reason=ambiguous" if fragment == "ambiguous" else ""
        assert f"EXTRACT_PROOFREAD_CONFLICT vol=232 id=232-place-2{reason}\n" in published.stderr
        assert out.read_bytes() == previous
        assert draft.read_bytes() == draft_bytes
        return

    assert (published.returncode, published.stdout) == (0, "OK\n"), published.stderr
    expected = {**candidate, "name": "沪西鳝筒面", "name_original": "沪西老弄堂（陕西南路新店）",
                "name_corrected": True, "quote_original": long_quote}
    assert json.loads(out.read_bytes()) == {
        **fresh, "place": [expected], "transcript_sha256": _sha(transcript),
    }
    row, = _aggregate(scripts, out, {**os.environ, "PODCAST": "feihua", "TOTAL": str(vol)})
    assert (row["id"], row["name"], row["item"], row["quote_unverified"]) == (
        "232-place-0", "沪西鳝筒面", expected, False,
    )


@pytest.mark.parametrize("vol", [232])
@pytest.mark.parametrize("second_fragment", ["interior", "extended", "overlap_only", "overlap_ambiguous"])
def test_consecutive_reextracts_preserve_episode_232_proofread(extract, scripts, vol, second_fragment):
    transcript, out, command = extract
    out.write_bytes((ROOT / f"data/feihua/extracted/{vol}.json").read_bytes())
    release = json.loads(out.read_bytes())
    legacy = next(item for item in release["place"] if item["name"] == "沪西鳝筒面")
    long_quote = legacy["quote"]
    first = EPISODE_232_PREFIX
    lead = "这碗面真的好吃，我还算过次数。"
    speech = lead + long_quote
    assert len(long_quote) == 59 and len(first) == 21 and long_quote.startswith(first)
    if second_fragment == "interior":
        second = EPISODE_232_INTERIOR
        assert len(second) == 21 and second in long_quote and first not in second
    elif second_fragment == "extended":
        second = lead + first
        assert len(second) == 36 and second not in long_quote and long_quote not in second
    else:
        second = lead + first[:15]
        assert second not in long_quote and long_quote not in second
        assert first not in second and second not in first
    env = {**os.environ, "PODCAST": "feihua", "TOTAL": str(vol)}

    # 第二轮直接消费第一轮发布；两轮草稿名称都不能靠名称匹配校对记录。
    for revision, (quote, variant) in enumerate([
        (first, "沪西老弄堂面馆"), (second, "沪西鳝丝面馆"),
    ], start=1):
        transcript.write_text(f"肥杰：{speech}\n惠子：第 {revision} 版转录。\n", encoding="utf-8")
        previous = out.read_bytes()
        stage = _stage(transcript, command)
        candidate = {"name": variant, "quote": quote, "name_corrected": False}
        fresh = {"episode": release["episode"], "place": [candidate], "product": [], "media": []}
        ambiguous = revision == 2 and second_fragment == "overlap_ambiguous"
        if ambiguous:
            fresh["place"].append({**candidate, "name": "另一家面馆", "quote": first})
        draft = stage / "result.json"
        draft_bytes = json.dumps(fresh, ensure_ascii=False).encode("utf-8")
        draft.write_bytes(draft_bytes)
        published = _run(command, stage)
        if ambiguous:
            assert published.returncode != 0 and "OK" not in published.stdout
            assert "EXTRACT_PROOFREAD_CONFLICT vol=232 id=232-place-0 reason=ambiguous" in published.stderr
            assert out.read_bytes() == previous
            assert draft.read_bytes() == draft_bytes
            return
        assert (published.returncode, published.stdout) == (0, "OK\n"), published.stderr

        publication = json.loads(out.read_bytes())
        assert publication["transcript_sha256"] == _sha(transcript)
        item, = publication["place"]
        assert item == {**candidate, "name": "沪西鳝筒面", "name_original": "沪西老弄堂（陕西南路新店）",
                        "name_corrected": True, "quote_original": long_quote}, f"第 {revision} 轮发布"
        row, = _aggregate(scripts, out, env)
        assert (row["id"], row["name"], row["item"], row["quote_unverified"]) == (
            "232-place-0", "沪西鳝筒面", item, False,
        ), f"第 {revision} 轮聚合"


@pytest.mark.parametrize("shorter_side", ["draft", "anchor"])
def test_reextract_requires_fifteen_nonblank_chars_for_containment(extract, scripts, shorter_side):
    transcript, out, command = extract
    fourteen = "甲乙丙丁戊己庚　辛壬癸子丑寅卯"
    fifteen = fourteen + "辰"
    longer = f"我们推荐{fifteen}这一家"
    for shorter, length in [(fourteen, 14), (fifteen, 15)]:
        assert len("".join(shorter.split())) == length
        fragment, anchor = (shorter, longer) if shorter_side == "draft" else (longer, shorter)
        transcript.write_text(f"肥杰：{longer}\n", encoding="utf-8")
        corrected = {"name": "威皇", "name_original": "微煌", "name_corrected": True, "quote": anchor}
        previous = {**_result("旧发布"), "place": [corrected]}
        out.write_text(json.dumps(previous, ensure_ascii=False), encoding="utf-8")
        stage = _stage(transcript, command)
        candidate = {"name": "威煌餐馆", "quote": fragment, "name_corrected": False}
        fresh = {**_result("新抽取"), "place": [candidate]}
        (stage / "result.json").write_text(json.dumps(fresh, ensure_ascii=False), encoding="utf-8")

        published = _run(command, stage)
        assert (published.returncode, published.stdout) == (0, "OK\n"), published.stderr
        expected = candidate if length == 14 else {**corrected, "quote": fragment, "quote_original": anchor}
        assert json.loads(out.read_bytes()) == {
            **fresh, "place": [expected], "transcript_sha256": _sha(transcript),
        }, f"较短一方为 {shorter_side}，有 {length} 个非空白字符"


@pytest.mark.parametrize(("original", "current", "fragment"), [
    pytest.param("这碗面的汤底特别浓郁，喝完还想再添一勺", "拌面香气很足，每次吃完都想再来",
                 "说到汤底，这碗面的汤底特别浓郁，喝完还想再添一勺", id="reverse_containment"),
    pytest.param("这碗面的汤底很浓郁，拌面特别香，还想再来。",
                 "今天就推荐这家面馆，下次还要带朋友来这里吃，这碗面的汤底很浓郁，拌面特别香",
                 "今天就推荐这家面馆，下次还要带朋友来这里吃", id="current_anchor_only"),
])
def test_reextract_uses_either_quote_anchor(extract, scripts, original, current, fragment):
    transcript, out, command = extract
    transcript.write_text(f"肥杰：{fragment}\n", encoding="utf-8")
    corrected = {"name": "威皇", "name_original": "微煌", "name_corrected": True, "quote": current,
                 "quote_original": original}
    out.write_text(json.dumps({**_result("旧发布"), "place": [corrected]}, ensure_ascii=False), encoding="utf-8")
    stage = _stage(transcript, command)
    fresh = {**_result("新抽取"), "place": [{"name": "威煌餐馆", "quote": fragment}]}
    (stage / "result.json").write_text(json.dumps(fresh, ensure_ascii=False), encoding="utf-8")

    published = _run(command, stage)
    assert (published.returncode, published.stdout) == (0, "OK\n"), published.stderr
    assert json.loads(out.read_bytes()) == {
        **fresh, "place": [{**corrected, "quote": fragment}], "transcript_sha256": _sha(transcript),
    }


@pytest.mark.parametrize("quote_elsewhere", [True, False])
def test_reextract_rejects_unique_name_with_conflicting_quote(extract, scripts, quote_elsewhere):
    transcript, out, command = extract
    quote = "微煌的小海鲜好吃。"
    different_quote = "路过另一家微煌。"
    transcript.write_text(f"肥杰：{quote}{different_quote}\n", encoding="utf-8")
    old = _result("旧发布")
    old["place"] = [{"name": "威皇", "name_original": "微煌", "name_corrected": True, "quote": quote}]
    previous = json.dumps(old, ensure_ascii=False).encode("utf-8")
    out.write_bytes(previous)
    fresh = _result("新抽取")
    fresh["place"] = [{"name": "微煌", "quote": different_quote}]
    if quote_elsewhere:
        fresh["place"].append({"name": "小海鲜店", "quote": quote})
    stage = _stage(transcript, command)
    draft = stage / "result.json"
    draft_bytes = json.dumps(fresh, ensure_ascii=False).encode("utf-8")
    draft.write_bytes(draft_bytes)

    rejected = _run(command, stage)
    assert rejected.returncode != 0 and "OK" not in rejected.stdout
    assert "EXTRACT_PROOFREAD_CONFLICT vol=001 id=1-place-0" in rejected.stderr
    assert out.read_bytes() == previous
    assert draft.read_bytes() == draft_bytes


@pytest.mark.parametrize("with_anchor", [True, False], ids=["draft_missing_quote", "both_missing_quote"])
def test_reextract_rejects_name_only_without_quote(extract, scripts, with_anchor):
    transcript, out, command = extract
    quote = "微煌的小海鲜好吃。"
    transcript.write_text(f"肥杰：{quote}\n", encoding="utf-8")
    corrected = {"name": "威皇", "name_original": "微煌", "name_corrected": True}
    if with_anchor:
        corrected["quote"] = quote
    previous = json.dumps({**_result("旧发布"), "place": [corrected]}, ensure_ascii=False).encode("utf-8")
    out.write_bytes(previous)
    stage = _stage(transcript, command)
    draft = stage / "result.json"
    fresh = {**_result("新抽取"), "place": [{"name": "微煌"}]}
    draft_bytes = json.dumps(fresh, ensure_ascii=False).encode("utf-8")
    draft.write_bytes(draft_bytes)

    rejected = _run(command, stage)
    assert rejected.returncode != 0 and "OK" not in rejected.stdout
    assert "ValueError: EXTRACT_PROOFREAD_CONFLICT vol=001 id=1-place-0\n" in rejected.stderr
    assert out.read_bytes() == previous
    assert draft.read_bytes() == draft_bytes


def test_reextract_does_not_replay_proofread_skipped_by_apply(extract, scripts, tmp_path):
    transcript, out, command = extract
    env = {**os.environ, "PODCAST": "feihua", "TOTAL": "1"}
    uncorrected = {"name": "微煌", "quote": "微煌的小海鲜好吃。", "name_corrected": False}
    transcript.write_text(f"肥杰：{uncorrected['quote']}\n", encoding="utf-8")
    old = _result("下标漂移后的旧发布")
    old["place"] = [{"name": "另一家店"}, uncorrected]
    out.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    corrections = [dict(id="1-place-0", old_name="微煌", new_name="威皇",
                        confidence=0.95, evidence="作者简介")]
    raw = tmp_path / "corrections_raw.json"
    raw.write_text(json.dumps({"corrections": corrections}, ensure_ascii=False), encoding="utf-8")
    applied = subprocess.run([sys.executable, str(scripts / "8_proofread.py"), "--apply", str(raw)],
                             env=env, check=True, capture_output=True, text=True)
    assert "就地应用 0 条，跳过 1 条（漂移/越界）" in applied.stdout
    ledger = out.parents[1] / "corrections_applied.json"
    assert json.loads(ledger.read_bytes()) == corrections
    assert json.loads(out.read_bytes()) == old

    stage = _stage(transcript, command)
    fresh = {**_result("新抽取"), "place": [uncorrected]}
    (stage / "result.json").write_text(json.dumps(fresh, ensure_ascii=False), encoding="utf-8")
    published = _run(command, stage)
    assert (published.returncode, published.stdout) == (0, "OK\n"), published.stderr
    assert json.loads(out.read_bytes()) == {**fresh, "transcript_sha256": _sha(transcript)}
    row, = _aggregate(scripts, out, env)
    assert (row["id"], row["name"], row["item"], row["quote_unverified"]) == (
        "1-place-0", "微煌", uncorrected, False,
    )


@pytest.mark.parametrize("failure", ["transcript_changed", "invalid_draft", "invalid_proofread"])
def test_failed_publication_preserves_previous_output(extract, failure):
    transcript, out, command = extract
    previous = LEGACY.read_bytes()
    out.write_bytes(previous)
    stage = _stage(transcript, command)
    draft = stage / "result.json"
    if failure == "invalid_draft":
        draft.write_text("{")
    else:
        draft.write_text(json.dumps(_result("新抽取")))
        if failure == "transcript_changed":
            transcript.write_text("转录稿已被替换。\n", encoding="utf-8")
        else:
            (out.parents[1] / "corrections_applied.json").write_text("{", encoding="utf-8")
    rejected = _run(command, stage)
    assert rejected.returncode != 0
    assert "OK" not in rejected.stdout
    if failure == "transcript_changed":
        assert MISMATCH in rejected.stderr
    elif failure == "invalid_proofread":
        assert "EXTRACT_PROOFREAD_REAPPLY_FAILED vol=001" in rejected.stderr
        assert "JSONDecodeError" in rejected.stderr
    assert out.read_bytes() == previous
