import json
from pathlib import Path

import pytest

from atlas.cli import main
from atlas.report_html import export_html


def _write(path, *runs):
    path.write_text("\n".join(json.dumps(run) for run in runs) + "\n", encoding="utf-8")
    return path


def test_triage_html_groups_status_and_prioritizes_first_real_failure(tmp_path):
    (tmp_path / "local.png").write_bytes(b"should-not-be-copied")
    source = _write(
        tmp_path / "runs.jsonl",
        {"case": "passed-case", "status": "passed"},
        {"case": "failed-case", "status": "failed", "attachments": ["not-there.png"],
         "steps": [
             None,
             {"step": "env-skip", "ok": False, "fail_class": "env_blocked"},
             {"step": "first-failure", "ok": False, "fail_class": "assertion",
              "dur_ms": 2.5, "attachment": "local.png"},
             {"step": "second-failure", "ok": False, "fail_class": "data"},
         ]},
        {"case": "skipped-case", "status": "waiting"},
        {"case": "timeout-case", "status": "timeout"},
        None,
    )
    original = source.read_bytes()
    out = export_html(source, tmp_path / "triage.html", tmp_path)
    html = out.read_text(encoding="utf-8")
    for fragment in [
        "<dt>通过</dt><dd>1</dd>", "<dt>失败</dt><dd>1</dd>", "<dt>跳过 / 待处理</dt><dd>1</dd>",
        "<dt>未得出结论</dt><dd>1</dd>", "<dt>未通过且无可用附件</dt><dd>2</dd>",
        "1 条无法读取", 'href="#run-2"', "first-failure", "分类 assertion", "耗时 2.5 ms",
        "1 个附件文件存在 · 1 个附件缺失", "未采集附件",
    ]:
        assert fragment in html
    for excluded in ["env-skip", "second-failure", "passed-case", "local.png", "should-not-be-copied"]:
        assert excluded not in html
    assert source.read_bytes() == original
    assert export_html(source, out, tmp_path).read_text(encoding="utf-8") == html


def test_triage_html_escapes_and_redacts_source_content(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "private.png"
    outside.write_bytes(b"private")
    source = _write(
        project / "runs.jsonl",
        {"case": "<img src=x onerror=alert(1)>", "status": "failed", "env": "token=fake-test-value",
         "reason": "Authorization: Bearer example-test-token",
         "steps": [{"step": "\ud800</p><script>alert(1)</script>", "ok": False}],
         "attachments": [{"path": str(outside), "label": "private"}]},
    )
    html = export_html(source, project / "triage.htm", project).read_text(encoding="utf-8")
    assert "&lt;img" in html and "&lt;script&gt;" in html
    assert "<img" not in html and "<script" not in html
    assert "fake-test-value" not in html and "example-test-token" not in html
    assert str(outside) not in html
    assert "0 个附件文件存在 · 1 个附件缺失" in html
    assert "default-src 'none'" in html


def test_triage_html_empty_split_input_and_refuse_to_overwrite(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_RUNS_SPLIT", "plugin")
    source = tmp_path / "runs.html"
    shard = _write(tmp_path / "runs.demo.html")
    out = tmp_path / "triage.html"
    assert "没有可用运行记录" in export_html(source, out, tmp_path).read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="不能覆盖"):
        export_html(source, shard, tmp_path)
    assert shard.read_text(encoding="utf-8") == "\n"
    with pytest.raises(FileNotFoundError):
        export_html(tmp_path / "absent.jsonl", out, tmp_path)


def test_report_cli_keeps_runlog_as_default(tmp_path):
    source = _write(tmp_path / "runs.jsonl", {"run_id": "sample-run", "case": "sample", "status": "failed",
                    "steps": [{"step": "inspect", "op": "check", "ok": False, "dur_ms": 4}]})
    output = tmp_path / "triage.html"
    runlog = tmp_path / "steps.jsonl"
    assert main(["--root", str(Path.cwd()), "report", str(source), str(output), "--format", "html"]) == 0
    assert "第一个失败步骤" in output.read_text(encoding="utf-8")
    assert main(["--root", str(Path.cwd()), "report", str(source), str(runlog)]) == 0
    assert any(json.loads(line).get("step") == "inspect" for line in runlog.read_text().splitlines())


def _record(case, status, *, env="fixture", mode="run", digest="abc123", atlas="0.1.0", flow="abcd"):
    run = {
        "case": case, "env": env, "mode": mode, "status": status,
        "version": {
            "atlas": atlas, "knowledge": {"sha1": digest, "source": "builtin"},
            "flow": {"md5": flow, "kind": "source"},
        },
    }
    if status == "failed":
        run["steps"] = [{"step": "inspect", "ok": False, "fail_class": "assertion"}]
    return run


def test_baseline_classifies_only_truly_comparable_failures(tmp_path):
    match = _record("regression", "passed")
    previous = _write(tmp_path / "baseline.jsonl",
                      match, match, _record("known", "failed"),
                      _record("different-flow", "passed", flow="earlier"),
                      _record("conflicting", "passed"), _record("conflicting", "failed"),
                      _record("skipped-before", "waiting"),
                      _record("missing-step", "passed"), _record("version-changed", "passed"))
    no_step = _record("missing-step", "failed")
    del no_step["steps"]
    current = _write(tmp_path / "current.jsonl", _record("regression", "failed"),
                     _record("known", "failed"), _record("different-flow", "failed"),
                     _record("conflicting", "failed"), _record("unseen", "failed"),
                     _record("skipped-before", "failed"), no_step,
                     _record("version-changed", "failed", atlas="0.2.0"))
    report = export_html(current, tmp_path / "triage.html", tmp_path, baseline=previous)
    html = report.read_text(encoding="utf-8")
    assert "新增 1 · 先前已失败 1 · 无法比较 6" in html
    for case, result in [
        ("regression", "新增失败"), ("known", "先前已失败"), ("different-flow", "无法比较"),
        ("conflicting", "无法比较"), ("unseen", "无法比较"), ("skipped-before", "无法比较"),
        ("missing-step", "无法比较"), ("version-changed", "无法比较"),
    ]:
        section = html.split(f"<h3>{case}</h3>", 1)[1].split("</article>", 1)[0]
        assert f" · {result} · " in section


def test_mixed_or_incomplete_baseline_does_not_estimate_new_failure(tmp_path):
    first = _record("example", "passed")
    current = _write(tmp_path / "current.jsonl", _record("example", "failed"))
    output = tmp_path / "triage.html"
    for mixed in (
        _record("unrelated", "passed", env="other"), _record("unrelated", "passed", mode="heal"),
        _record("unrelated", "passed", digest="other"), _record("unrelated", "passed", atlas="0.2.0"),
        {"case": "unrelated", "status": "passed"}, None,
    ):
        baseline = _write(tmp_path / "baseline.jsonl", first, mixed)
        html = export_html(current, output, tmp_path, baseline=baseline).read_text(encoding="utf-8")
        assert "不判断是否为新增失败" in html
        assert " · 新增失败 · " not in html
        assert " · 无法比较 · " in html


def test_baseline_is_optional_and_one_explicit_file(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_RUNS_SPLIT", "plugin")
    current = _write(tmp_path / "current.demo.jsonl", _record("example", "failed"))
    baseline = _write(tmp_path / "baseline.jsonl", _record("example", "passed"))
    _write(tmp_path / "baseline.demo.jsonl", _record("example", "passed", mode="debug"))
    output = tmp_path / "triage.html"
    html = export_html(current, output, tmp_path).read_text(encoding="utf-8")
    assert "未指定基线，不判断是否为新增失败" in html
    html = export_html(current, output, tmp_path, baseline=baseline).read_text(encoding="utf-8")
    assert "可比失败记录：新增 1" in html
    _write(baseline)
    html = export_html(current, output, tmp_path, baseline=baseline).read_text(encoding="utf-8")
    assert "基线没有可读运行记录" in html
    with pytest.raises(FileNotFoundError):
        export_html(current, output, tmp_path, baseline=tmp_path / "missing.jsonl")


def test_baseline_cli_does_not_overwrite_inputs_or_enable_non_html(tmp_path):
    source = _write(tmp_path / "current.jsonl", _record("example", "failed"))
    baseline = _write(tmp_path / "baseline.jsonl", _record("example", "passed"))
    output = tmp_path / "triage.html"
    parser = ["--root", str(Path.cwd()), "report", str(source), str(output)]
    assert main([*parser, "--baseline", str(baseline)]) == 2
    assert not output.exists()
    assert main([*parser, "--format", "html", "--baseline", str(baseline)]) == 0
    assert "可比失败记录：新增 1" in output.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="不能覆盖基线"):
        export_html(source, baseline, tmp_path, baseline=baseline)
    with pytest.raises(ValueError, match="不同的文件"):
        export_html(source, output, tmp_path, baseline=source)
