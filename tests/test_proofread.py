# -*- coding: utf-8 -*-
"""校对纯函数单测与 Claude Workflow 集号调度回归测试。"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

PIPELINE = Path(__file__).resolve().parents[1] / "pipeline"
WORKFLOW = PIPELINE / "8_proofread.workflow.js"
sys.path.insert(0, str(PIPELINE))

import _proofread as P  # noqa: E402


def _extracted():
    return {
        "episode": {"vol": 35, "title": "VOL.035"},
        "place": [
            {"name": "萧四女跷脚牛肉", "quote": "去吃了跷脚牛肉"},
            {"name": "厦门沙茶面", "quote": "录吃沙茶面"},
        ],
        "product": [{"name": "维他气泡柠檬茶", "quote": "维他柠檬茶很好喝"}],
        "media": [{"title": "非常律师禹英隅", "quote": "在追禹英禑"}],
    }


# ---- episode_items：抽出 id/category/name/quote ----
def test_episode_items_ids_and_name_key():
    items = P.episode_items(35, _extracted())
    ids = [i["id"] for i in items]
    assert ids == ["35-place-0", "35-place-1", "35-product-0", "35-media-0"]
    # media 取 title 作为 name
    media = [i for i in items if i["category"] == "media"][0]
    assert media["name"] == "非常律师禹英隅"
    assert media["quote"] == "在追禹英禑"


def test_build_episode_input_shape():
    inp = P.build_episode_input(35, "本期描述", _extracted())
    assert inp["vol"] == 35
    assert inp["description"] == "本期描述"
    assert len(inp["items"]) == 4


# ---- parse_corrections：规整 + 丢弃非法 ----
def test_parse_corrections_valid():
    out = P.parse_corrections([
        {"id": "35-place-0", "old_name": "萧四女跷脚牛肉", "new_name": "肖四女跷脚牛肉",
         "confidence": 0.9, "evidence": "描述写作肖四"},
    ])
    assert len(out) == 1
    assert out[0]["new_name"] == "肖四女跷脚牛肉"
    assert out[0]["confidence"] == 0.9


def test_parse_corrections_drops_empty_or_noop():
    out = P.parse_corrections([
        {"id": "1-place-0", "old_name": "a", "new_name": "", "confidence": 0.9},   # 空新名
        {"id": "1-place-1", "old_name": "x", "new_name": "x", "confidence": 0.9},  # 无变化
        {"id": "", "old_name": "a", "new_name": "b", "confidence": 0.9},           # 空 id
        {"id": "1-place-2", "old_name": "a", "new_name": "b", "confidence": "NaN"},  # 置信非数
    ])
    assert out == []


def test_parse_corrections_clamps_confidence():
    out = P.parse_corrections([
        {"id": "1-place-0", "old_name": "a", "new_name": "b", "confidence": 1.7},
        {"id": "1-place-1", "old_name": "a", "new_name": "b", "confidence": -0.3},
    ])
    assert out[0]["confidence"] == 1.0
    assert out[1]["confidence"] == 0.0


def test_parse_corrections_handles_none():
    assert P.parse_corrections(None) == []


# ---- partition_corrections：按阈值分流 ----
def test_partition_by_threshold():
    cs = [
        {"id": "a", "confidence": 0.9},
        {"id": "b", "confidence": 0.85},
        {"id": "c", "confidence": 0.6},
    ]
    auto, review = P.partition_corrections(cs, 0.85)
    assert [c["id"] for c in auto] == ["a", "b"]   # >= 阈值
    assert [c["id"] for c in review] == ["c"]


# ---- parse_id ----
def test_parse_id_ok():
    assert P.parse_id("35-place-2") == (35, "place", 2)
    assert P.parse_id("1-media-0") == (1, "media", 0)


def test_parse_id_bad():
    assert P.parse_id("35-foo-2") is None
    assert P.parse_id("nope") is None
    assert P.parse_id("") is None


# ---- apply_corrections：就地改 + 留痕 + 防漂移 ----
def test_apply_corrections_mutates_and_records():
    ex = {35: _extracted()}
    corr = [{"id": "35-place-0", "old_name": "萧四女跷脚牛肉",
             "new_name": "肖四女跷脚牛肉", "confidence": 0.9, "evidence": "e"}]
    applied, skipped = P.apply_corrections(ex, corr)
    assert (applied, skipped) == (1, 0)
    item = ex[35]["place"][0]
    assert item["name"] == "肖四女跷脚牛肉"
    assert item["name_original"] == "萧四女跷脚牛肉"
    assert item["name_corrected"] is True


def test_apply_corrections_media_uses_title():
    ex = {35: _extracted()}
    corr = [{"id": "35-media-0", "old_name": "非常律师禹英隅",
             "new_name": "非常律师禹英禑", "confidence": 0.95, "evidence": "e"}]
    applied, _ = P.apply_corrections(ex, corr)
    assert applied == 1
    assert ex[35]["media"][0]["title"] == "非常律师禹英禑"


def test_apply_corrections_skips_on_drift():
    # old_name 与现有不符（数据漂移）→ 跳过，不误改
    ex = {35: _extracted()}
    corr = [{"id": "35-place-0", "old_name": "对不上的旧名",
             "new_name": "随便", "confidence": 0.99, "evidence": "e"}]
    applied, skipped = P.apply_corrections(ex, corr)
    assert (applied, skipped) == (0, 1)
    assert ex[35]["place"][0]["name"] == "萧四女跷脚牛肉"  # 未动


def test_apply_corrections_skips_unknown_location():
    ex = {35: _extracted()}
    corr = [
        {"id": "99-place-0", "old_name": "x", "new_name": "y", "confidence": 1},   # vol 不存在
        {"id": "35-place-9", "old_name": "x", "new_name": "y", "confidence": 1},   # idx 越界
        {"id": "bad-id", "old_name": "x", "new_name": "y", "confidence": 1},       # 非法 id
    ]
    applied, skipped = P.apply_corrections(ex, corr)
    assert (applied, skipped) == (0, 3)


def _run_workflow(config):
    # 模拟 Claude 暴露的 Workflow API；沙箱内不暴露 process 或文件系统。
    return subprocess.run(
        ["node", "-e", """
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const source = readFileSync(process.argv[1], 'utf8').replace(/^export const meta/, 'const meta')
const calls = []
runInNewContext(`(async () => { ${source} })()`, {
  args: JSON.parse(process.argv[2]) ?? undefined,
  log: () => {},
  pipeline: (items, stage) => Promise.all(items.map(stage)),
  agent: async (prompt, { label }) => {
    calls.push([label, prompt.split('\\n')[1]])
    return { corrections: [] }
  },
}).then(() => console.log(JSON.stringify(calls)))
""", str(WORKFLOW), json.dumps(config)],
        capture_output=True, text=True,
    )


@pytest.mark.parametrize("count, selection", [(236, None), (3, None), (236, [236, 2])])
def test_proofread_workflow_dispatches_configured_episodes(tmp_path, count, selection):
    base_dir = tmp_path / "data" / "another-podcast"
    manifest = base_dir / "episodes" / "episodes.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps([{"title": f"VOL.{i}"} for i in range(1, count + 1)]))
    config = {"baseDir": str(base_dir), "total": len(json.loads(manifest.read_text()))}
    if selection is not None:
        config["vols"] = selection

    run = _run_workflow(config)
    assert run.returncode == 0, run.stderr
    expected = range(1, count + 1) if selection is None else selection
    assert json.loads(run.stdout) == [
        [f"proofread:{vol:03d}", str(base_dir / "proofread" / f"{vol:03d}.json")]
        for vol in expected
    ]


@pytest.mark.parametrize("config", [None, {"total": 3}, {"baseDir": "/data/custom"}])
def test_proofread_workflow_requires_config(config):
    run = _run_workflow(config)
    assert run.returncode != 0
    assert "Error: PROOFREAD_CONFIG_MISSING:" in run.stderr


def test_proofread_workflow_has_no_hardcoded_podcast_or_limit():
    source = WORKFLOW.read_text(encoding="utf-8")
    assert "feihua" not in source
    assert "234" not in source
