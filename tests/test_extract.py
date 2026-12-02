"""Run the actual Workflow prompt's Bash command without calling Sonnet."""

import hashlib
import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / "pipeline/5_extract.workflow.js"
LEGACY = ROOT / "data/feihua/extracted/001.json"
MISMATCH = "EXTRACT_FINGERPRINT_MISMATCH vol=001"


@pytest.fixture
def extract(tmp_path):
    transcript = tmp_path / "transcripts/001_本集.txt"
    transcript.parent.mkdir()
    transcript.write_text("肥杰：推荐喜顶。\n惠子：同意。\n", encoding="utf-8")
    out = tmp_path / "extracted/001.json"
    out.parent.mkdir()
    node = """
const source = require('node:fs').readFileSync(process.argv[1], 'utf8')
const run = new (Object.getPrototypeOf(async function () {}).constructor)(
  'args', 'phase', 'parallel', 'agent', source.replace('export const meta', 'const meta'))
run({ baseDir: process.argv[2], vols: [1] }, () => {},
    tasks => Promise.all(tasks.map(task => task())), prompt => prompt)
  .then(prompts => console.log(JSON.stringify(prompts)))
"""
    prompts = subprocess.run(
        ["node", "-e", node, str(WORKFLOW), str(tmp_path)],
        check=True, capture_output=True, text=True,
    )
    prompt, = json.loads(prompts.stdout)
    command = prompt.split("用 Bash 运行：\n  ", 1)[1].split("\n如果输出 VALID", 1)[0]
    return transcript, out, command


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
    assert lines[:1] == [MISMATCH], preflight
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


@pytest.mark.parametrize("failure", ["transcript_changed", "invalid_draft"])
def test_failed_publication_preserves_previous_output(extract, failure):
    transcript, out, command = extract
    previous = LEGACY.read_bytes()
    out.write_bytes(previous)
    stage = _stage(transcript, command)
    draft = stage / "result.json"
    if failure == "transcript_changed":
        draft.write_text(json.dumps(_result("旧转录稿的抽取")))
        transcript.write_text("转录稿已被替换。\n", encoding="utf-8")
    else:
        draft.write_text("{")
    rejected = _run(command, stage)
    assert rejected.returncode != 0
    assert "OK" not in rejected.stdout
    if failure == "transcript_changed":
        assert MISMATCH in rejected.stderr
    assert out.read_bytes() == previous
