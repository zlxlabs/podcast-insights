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


@pytest.fixture
def workflow_repo(tmp_path, monkeypatch):
    monkeypatch.delenv("PODCAST", raising=False)
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    monkeypatch.delenv("PYTHONPYCACHEPREFIX", raising=False)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    pipeline = tmp_path / "pipeline"
    pipeline.mkdir()
    (pipeline / "_common.py").write_bytes((PIPELINE / "_common.py").read_bytes())
    return tmp_path


def _run_workflow(config, cwd):
    # 模拟 Workflow API；探查 agent 执行工作流实际发出的命令，不替它解析配置。
    return subprocess.run(
        ["node", "-e", """
const { spawnSync } = require('node:child_process')
const { readFileSync } = require('node:fs')
const { runInNewContext } = require('node:vm')
const source = readFileSync(process.argv[1], 'utf8').replace(/^export const meta/, 'const meta')
const calls = []
runInNewContext(`(async () => { ${source} })()`, {
  args: JSON.parse(process.argv[2]) ?? undefined,
  log: () => {},
  pipeline: (items, stage) => Promise.all(items.map(stage)),
  agent: async (prompt, { label }) => {
    if (label === 'proofread-config') {
      const command = prompt.split('```')[1].slice('bash'.length)
      const run = spawnSync('bash', ['-c', command], { encoding: 'utf8' })
      if (run.error) throw run.error
      calls.push([label, run.stdout])
      return run.status === 0 ? JSON.parse(run.stdout) : {}
    }
    calls.push([label, prompt.split('\\n')[1]])
    return { corrections: [] }
  },
}).then(() => console.log(JSON.stringify(calls)))
""", str(WORKFLOW), json.dumps(config)],
        cwd=cwd, capture_output=True, text=True,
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

    run = _run_workflow(config, tmp_path)
    assert run.returncode == 0, run.stderr
    expected = range(1, count + 1) if selection is None else selection
    assert json.loads(run.stdout) == [
        [f"proofread:{vol:03d}", str(base_dir / "proofread" / f"{vol:03d}.json")]
        for vol in expected
    ]


@pytest.mark.parametrize("from_env", [False, True], ids=["dotenv", "environment"])
def test_proofread_workflow_discovers_episodes(workflow_repo, monkeypatch, from_env):
    key = "another-podcast"
    dotenv_key = "unused" if from_env else key
    (workflow_repo / ".env").write_text(f'PODCAST="{dotenv_key}"\n')
    if from_env:
        monkeypatch.setenv("PODCAST", key)
    base_dir = workflow_repo / "data" / key
    manifest = base_dir / "episodes" / "episodes.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps([{"title": f"VOL.{vol}"} for vol in range(1, 237)]))

    run = _run_workflow(None, manifest.parent)
    assert run.returncode == 0, run.stderr
    discovery, *calls = json.loads(run.stdout)
    assert discovery[0] == "proofread-config"
    assert json.loads(discovery[1]) == {"baseDir": str(base_dir), "vols": list(range(1, 237))}
    assert not (workflow_repo / "pipeline" / "__pycache__").exists()
    assert calls == [
        [f"proofread:{vol:03d}", str(base_dir / "proofread" / f"{vol:03d}.json")]
        for vol in range(1, 237)
    ]


@pytest.mark.parametrize("selection", [[236, 2], "236,2"], ids=["array", "comma-string"])
def test_proofread_workflow_normalizes_top_level_selection(workflow_repo, monkeypatch, selection):
    monkeypatch.setenv("PODCAST", "selected-podcast")
    base_dir = workflow_repo / "data" / "selected-podcast"
    manifest = base_dir / "episodes" / "episodes.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps([{"title": f"VOL.{vol}"} for vol in range(1, 237)]))

    run = _run_workflow(selection, workflow_repo)
    assert run.returncode == 0, run.stderr
    discovery, *calls = json.loads(run.stdout)
    assert discovery[0] == "proofread-config"
    assert json.loads(discovery[1]) == {"baseDir": str(base_dir)}
    assert calls == [
        ["proofread:236", str(base_dir / "proofread" / "236.json")],
        ["proofread:002", str(base_dir / "proofread" / "002.json")],
    ]


def test_proofread_workflow_dispatches_sparse_manifest(workflow_repo, monkeypatch):
    key = "sparse-podcast"
    monkeypatch.setenv("PODCAST", key)
    config_dir = workflow_repo / "config"
    config_dir.mkdir()
    (config_dir / f"{key}.json").write_text(json.dumps({"key": key}))
    for filename in ("8_proofread.py", "_proofread.py"):
        (workflow_repo / "pipeline" / filename).write_bytes((PIPELINE / filename).read_bytes())

    base_dir = workflow_repo / "data" / key
    manifest = base_dir / "episodes" / "episodes.json"
    manifest.parent.mkdir(parents=True)
    # 反序，避免把“保留清单原序”误测成“按编号排序”。
    entries = [
        {"eid": "third", "title": "vOl 003", "description": "third episode"},
        {"eid": "first", "title": "VOL.001", "description": "first episode"},
    ]
    manifest.write_text(json.dumps(entries))
    extracted_dir = base_dir / "extracted"
    extracted_dir.mkdir()
    for vol, entry in zip((3, 1), entries):
        (extracted_dir / f"{vol:03d}.json").write_text(json.dumps({
            "episode": {"eid": entry["eid"], "title": entry["title"]},
        }))

    subprocess.run(
        [sys.executable, "-B", "pipeline/8_proofread.py", "--build-inputs"],
        cwd=workflow_repo, check=True, capture_output=True, text=True,
    )
    proofread_dir = base_dir / "proofread"
    assert {p.name for p in proofread_dir.iterdir()} == {"001.json", "003.json"}
    for vol, entry in zip((3, 1), entries):
        assert json.loads((proofread_dir / f"{vol:03d}.json").read_text()) == {
            "vol": vol, "description": entry["description"], "items": [],
        }

    run = _run_workflow(None, manifest.parent)
    assert run.returncode == 0, run.stderr
    discovery, *calls = json.loads(run.stdout)
    assert discovery[0] == "proofread-config"
    assert json.loads(discovery[1]) == {"baseDir": str(base_dir), "vols": [3, 1]}
    assert calls == [
        ["proofread:003", str(proofread_dir / "003.json")],
        ["proofread:001", str(proofread_dir / "001.json")],
    ]


@pytest.mark.parametrize("config, podcast", [
    (None, None), ({"total": 3}, None), ({"baseDir": "custom"}, None), (None, "unlisted"),
])
def test_proofread_workflow_requires_config(workflow_repo, monkeypatch, config, podcast):
    if config and "baseDir" in config:
        config = {"baseDir": str(workflow_repo / config["baseDir"])}
    if podcast is not None:
        monkeypatch.setenv("PODCAST", podcast)
    run = _run_workflow(config, workflow_repo)
    assert run.returncode != 0
    assert "Error: PROOFREAD_CONFIG_MISSING:" in run.stderr


def test_proofread_workflow_has_no_hardcoded_podcast_or_limit():
    source = WORKFLOW.read_text(encoding="utf-8")
    assert "feihua" not in source
    assert "234" not in source
