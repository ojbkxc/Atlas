"""报告大文件与异常输入回归；不启动浏览器、不连接任何真实系统。"""
import json

import pytest

from atlas import atomic_io, reporting


def _row(run_id, *, case="A", status="passed", steps=None):
    return {"run_id": run_id, "case": case, "status": status, "steps": steps or []}


def _lines(path, rows):
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
        encoding="utf-8",
    )


def test_summary_uses_bounded_top_ten_with_original_tie_order(tmp_path):
    path = tmp_path / "runs.jsonl"
    data = [
        (i % 4, f"case-{i % 3}", f"step-{i % 5}") for i in range(140)
    ]
    _lines(path, [_row(i, case=c, steps=[{"step": s, "dur_ms": d}])
                  for i, (d, c, s) in enumerate(data)])
    expected = [{"dur_ms": d, "case": c, "step": s}
                for d, c, s in sorted(data, reverse=True)[:10]]
    assert reporting.summarize(path)["slowest_steps"] == expected


def test_shards_stream_without_joining_torn_tail_or_splitting_unicode(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_RUNS_SPLIT", "plugin")
    shard_a = tmp_path / "runs.a.jsonl"
    shard_b = tmp_path / "runs.b.jsonl"
    path = tmp_path / "runs.jsonl"
    lint = _row("A", case="段\u2028落", steps=[{"step": "查\u0085看"}])
    a = json.dumps(lint, ensure_ascii=False).encode("utf-8")
    b = json.dumps(_row("B", steps=[{"step": "next"}])).encode("utf-8")
    shard_a.write_bytes(b"\xef\xbb\xbf" + a + b"\r\n{TORN\xe4")
    shard_b.write_bytes(b"\xef\xbb\xbf" + b)
    stats = reporting.summarize(path)
    assert stats["runs"] == 2 and stats["skipped_malformed_lines"] == 1
    out = reporting.export_runlog(path, tmp_path / "out.jsonl")
    # split("\n") matches the real JSONL separator. splitlines() would split legal characters here.
    entries = [json.loads(line) for line in out.read_text(encoding="utf-8").split("\n") if line]
    assert [(x["run_id"], x["step"]) for x in entries] == [("A", "查\u0085看"), ("B", "next")]
    assert entries[0]["case"] == "段\u2028落"


def test_summary_handles_container_fields_and_nonfinite_duration(tmp_path):
    path = tmp_path / "runs.jsonl"
    _lines(path, [
        _row("A", case=[], status={"bad": 1}, steps=[
            {"step": None, "dur_ms": float("inf"), "fail_class": []},
            {"step": "a", "dur_ms": float("nan"), "fail_class": "network"},
            {"step": {}, "dur_ms": 0, "fail_class": {"bad": 1}},
        ]),
        _row("B", case="B", steps=[{"step": "good", "dur_ms": 0}]),
    ])
    stats = reporting.summarize(path)
    assert stats["status"] == {"unknown": 1, "passed": 1}
    assert stats["fail_classes"] == {"network": 1}
    assert stats["cases"] == 2
    assert {x["dur_ms"] for x in stats["slowest_steps"]} == {0}
    assert reporting.run_attention({"status": {"waiting": float("nan"),
                                               "timeout": float("inf")}})["waiting"] == 0


def test_runlog_export_keeps_previous_output_when_read_fails(tmp_path, monkeypatch):
    path = tmp_path / "runs.jsonl"
    out = tmp_path / "out.jsonl"
    _lines(path, [_row("A", steps=[{"step": "x"}])])
    out.write_text("last valid output", encoding="utf-8")

    original = reporting.iter_jsonl_lines

    def late_read_error(source):
        yield from original(source)
        raise OSError("read interrupted")

    monkeypatch.setattr(reporting, "iter_jsonl_lines", late_read_error)
    with pytest.raises(OSError, match="read interrupted"):
        reporting.export_runlog(path, out)
    assert out.read_text(encoding="utf-8") == "last valid output"
    assert sorted(f.name for f in tmp_path.iterdir()) == ["out.jsonl", "runs.jsonl"]


def test_runlog_export_can_replace_its_input_after_reading(tmp_path):
    path = tmp_path / "runs.jsonl"
    _lines(path, [_row("A", steps=[{"step": "x"}]), _row("B", steps=[{"step": "y"}])])
    reporting.export_runlog(path, path)
    assert [json.loads(line)["step"] for line in path.read_text(encoding="utf-8").splitlines()] == ["x", "y"]


def test_runlog_export_preserves_usable_rows_as_strict_utf8_json(tmp_path):
    runs = tmp_path / "runs.jsonl"
    runs.write_text(
        '{"run_id":"bad","case":"left\\ud800right","steps":['
        '{"step":"value","dur_ms":NaN,"api_ms":1e500,"retries":-Infinity}]}\n'
        '{"run_id":"good","case":"中文","steps":['
        '{"step":"\\ud83d\\ude80","dur_ms":1.5,"api_ms":3}]}\n',
        encoding="utf-8",
    )

    out = reporting.export_runlog(runs, tmp_path / "out.jsonl")

    def reject_constant(value):
        raise AssertionError(f"not a JSON number: {value}")

    repaired, ordinary = [
        json.loads(line, parse_constant=reject_constant)
        for line in out.read_text(encoding="utf-8").split("\n") if line
    ]
    assert repaired["case"] == "left\ufffdright"
    assert [repaired[x] for x in ("dur_ms", "api_ms", "retries")] == [None, None, None]
    assert (ordinary["case"], ordinary["step"], ordinary["dur_ms"], ordinary["api_ms"]) == (
        "中文", "🚀", 1.5, 3,
    )


def test_independent_atomic_writers_do_not_share_a_temp_file(tmp_path):
    path = tmp_path / "shared.txt"
    with atomic_io.atomic_output(path) as first:
        first.write("first")
        with atomic_io.atomic_output(path, encoding=None) as second:
            second.write(b"second")
        assert path.read_bytes() == b"second"
    assert path.read_text(encoding="utf-8") == "first"
    assert list(tmp_path.iterdir()) == [path]


def test_streaming_jsonl_retries_transient_first_byte_lock(tmp_path, monkeypatch):
    path = tmp_path / "runs.jsonl"
    _lines(path, [_row("A"), _row("B")])
    original = type(path).open
    calls = []

    class DelayedFirstRead:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *_err):
            self.stream.close()

        def readline(self):
            calls.append("read")
            if len(calls) == 1:
                raise PermissionError("byte 0 locked")
            return self.stream.readline()

        def __iter__(self):
            return iter(self.stream)

    def locked_open(target, *args, **kwargs):
        return DelayedFirstRead(original(target, *args, **kwargs))

    monkeypatch.setattr(type(path), "open", locked_open)
    monkeypatch.setattr(atomic_io.time, "sleep", lambda _seconds: None)
    assert [json.loads(line)["run_id"] for line in atomic_io.iter_jsonl_lines(path)] == ["A", "B"]
    assert calls == ["read", "read"]


def test_allure_failed_input_read_preserves_last_report(tmp_path):
    from atlas.allure_report import emit_allure

    out = tmp_path / "allure-results"
    out.mkdir()
    last = out / "atlas-last-result.json"
    last.write_text("last report", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        emit_allure(tmp_path / "absent.jsonl", out)
    assert last.read_text(encoding="utf-8") == "last report"


def test_split_reports_match_literal_names_and_ignore_directories(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_RUNS_SPLIT", "plugin")
    source = tmp_path / "runs[1].jsonl"
    shard = tmp_path / "runs[1].demo.jsonl"
    _lines(shard, [_row("A")])
    _lines(tmp_path / "runs1.demo.jsonl", [_row("other"), _row("other2")])
    (tmp_path / "runs[1].old.jsonl").mkdir()
    assert reporting.runs_inputs(source) == [shard]
    assert reporting.summarize(source)["runs"] == 1
    shard.unlink()
    _lines(source, [_row("legacy")])
    assert reporting.runs_inputs(source) == [source]
