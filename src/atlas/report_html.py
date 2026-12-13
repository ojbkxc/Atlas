"""Read-only, dependency-free HTML triage view for an Atlas runs record."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Iterator

from .atomic_io import atomic_output, replace_lone_surrogates
from .credential_gate import sanitize_text
from .failures import is_operational
from .reporting import _existing_inputs, _iter_runs, runs_inputs


_HEAD = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Atlas · 运行报告</title>
<style>
:root{color-scheme:light dark;--bg:#fbfbfa;--panel:#fff;--ink:#202225;--muted:#565b63;--line:#d7d8da;--accent:#1742a0}
@media(prefers-color-scheme:dark){:root{--bg:#18191b;--panel:#222325;--ink:#f2f2f2;--muted:#bec2c9;--line:#45474c;--accent:#b2c9ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:1rem/1.6 system-ui,sans-serif}
main{max-width:58rem;margin:auto;padding:clamp(1rem,4vw,3rem)}h1,h2,h3{line-height:1.25}h1{margin:.25rem 0}
p{margin:.5rem 0}a{color:var(--accent)}.meta{color:var(--muted)}.counts{display:grid;grid-template-columns:repeat(auto-fit,minmax(8rem,1fr));gap:.75rem;margin:1.5rem 0}
.counts div,article,.note{background:var(--panel);border:1px solid var(--line);border-radius:.75rem;padding:.8rem 1rem}
dd{margin:0;font-size:1.5rem;font-variant-numeric:tabular-nums}article{margin:.75rem 0;overflow-wrap:anywhere}
article h3{margin:.1rem 0 .4rem}article:target{outline:2px solid var(--accent);outline-offset:2px}summary{cursor:pointer;font-weight:600}
</style></head>
<body><main><header><p class="meta">Atlas / 本地报告</p><h1>运行报告</h1>
<p class="meta">只读快照。记录的运行结果与附件状态分开显示。</p></header>
"""
_STATUS_LABELS = {
    "passed": "通过",
    "failed": "失败",
    "skipped": "跳过 / 待处理",
    "unknown": "未得出结论",
}


def _display(value: object, fallback: str = "未记录") -> str:
    if not isinstance(value, str) or not value.strip():
        return fallback
    return escape(replace_lone_surrogates(sanitize_text(value)))


def _status(value: object) -> str:
    if value in ("passed", "failed", "skipped"):
        return value
    return "skipped" if is_operational(value) else "unknown"


def _failed_step(run: dict) -> dict | None:
    steps = run.get("steps")
    if isinstance(steps, list):
        return next((
            step for step in steps if isinstance(step, dict) and step.get("ok") is False
            and not is_operational(step.get("fail_class"))
        ), None)
    return None


_Scope = tuple[str, str, str, str, str]  # env, mode, Atlas, knowledge digest/source
_Flow = tuple[str, str]  # flow digest/kind


def _identity(run: dict) -> tuple[_Scope, str, _Flow] | None:
    version = run.get("version")
    if not isinstance(version, dict):
        return None
    knowledge, flow = version.get("knowledge"), version.get("flow")
    if not isinstance(knowledge, dict) or not isinstance(flow, dict):
        return None
    env, mode, case = run.get("env"), run.get("mode"), run.get("case")
    atlas = version.get("atlas")
    digest, source = knowledge.get("sha1"), knowledge.get("source")
    flow_digest, kind = flow.get("md5"), flow.get("kind")
    if not all(isinstance(value, str) and value.strip() for value in (
        env, mode, case, atlas, digest, source, flow_digest, kind,
    )):
        return None
    if source not in ("builtin", "private") or kind not in ("source", "derived"):
        return None
    return (env, mode, atlas, digest, source), case, (flow_digest, kind)


@dataclass
class _Baseline:
    scope: _Scope | None
    outcomes: dict[str, set[tuple[_Flow, str]]]
    note: str = ""

    def classify(self, run: dict, step: dict | None) -> str:
        identity = _identity(run)
        if self.scope is None or identity is None or step is None:
            return "unknown"
        scope, case, flow = identity
        if scope != self.scope:
            return "unknown"
        previous = self.outcomes.get(case)
        if previous == {(flow, "passed")}:
            return "new"
        if previous == {(flow, "failed")}:
            return "existing"
        # A changed or mixed fingerprint, conflicting outcomes, skipped runs,
        # or absent cases are inconclusive (not “no previous failures”).
        return "unknown"


def _read_baseline(path: Path) -> _Baseline:
    scope = None
    outcomes: dict[str, set[tuple[_Flow, str]]] = defaultdict(set)
    # Honor the explicitly selected file, not the split-log sibling glob.
    for run in _iter_runs([path]):
        identity = _identity(run) if run is not None else None
        if identity is None:
            return _Baseline(None, {}, "基线含无法读取或缺少完整比对标识的记录。")
        row_scope, case, flow = identity
        if scope is not None and scope != row_scope:
            return _Baseline(None, {}, "基线混用了环境、模式、Atlas 版本或知识库指纹。")
        scope = row_scope
        status = _status(run.get("status"))
        if status == "failed" and _failed_step(run) is None:
            status = "unknown"
        outcomes[case].add((flow, status))
    if scope is None:
        return _Baseline(None, {}, "基线没有可读运行记录。")
    return _Baseline(scope, outcomes)


_COMPARISON_LABELS = {
    "new": "新增失败",
    "existing": "先前已失败",
    "unknown": "无法比较",
}


def _attachment_paths(owner: dict) -> Iterator[str]:
    for key in ("attachment", "attachments"):
        raw = owner.get(key)
        for item in raw if isinstance(raw, list) else [raw]:
            value = (item.get("path") or item.get("source")) if isinstance(item, dict) else item
            if isinstance(value, str) and value.strip():
                yield value


def _evidence_counts(run: dict, step: dict | None, root: Path) -> tuple[int, int]:
    refs = dict.fromkeys([*_attachment_paths(run), *_attachment_paths(step or {})])
    available = 0
    for ref in refs:
        try:
            target = (root / ref).resolve()
            if target.is_relative_to(root) and target.is_file():
                available += 1
        except (OSError, ValueError, RuntimeError):
            # Unreadable, invalid or cyclic paths are not evidence.
            continue
    return available, len(refs) - available


def _render_entry(index: int, run: dict, status: str, evidence: tuple[int, int],
                  step: dict | None, comparison: str | None = None) -> str:
    available, missing = evidence
    dur = step.get("dur_ms") if step is not None else None
    duration = (
        f"{dur:g} ms" if isinstance(dur, (int, float)) and not isinstance(dur, bool)
        and 0 <= dur <= 10**12 else "未记录"
    )
    evidence_label = (
        "未采集附件" if available == missing == 0 else
        f"{available} 个附件文件存在 · {missing} 个附件缺失或不在项目内"
    )
    first = (f'<p>第一个失败步骤：<strong>{_display(step.get("step"))}</strong>'
             f' · 分类 {_display(step.get("fail_class"))} · 耗时 {duration}</p>') if step is not None else (
        '<p>未记录失败步骤。</p>'
    )
    details = run.get("reason") or run.get("message")
    reason = (f'<details><summary>查看原因</summary><p>{_display(details)}</p></details>'
              if isinstance(details, str) and details.strip() else "")
    comparison_label = (f" · {_COMPARISON_LABELS[comparison]}" if comparison else "")
    return (
        f'<article id="run-{index}"><h3>{_display(run.get("case"), "未命名用例")}</h3>'
        f'<p class="meta">{_STATUS_LABELS[status]} · 原始状态：{_display(run.get("status"))}'
        f' · 环境：{_display(run.get("env"))}{comparison_label} · <a href="#run-{index}">直达本条</a></p>'
        f'{first}<p>{evidence_label}</p>{reason}</article>\n'
    )


def export_html(input_path: Path, output: Path, root: Path, *,
                baseline: Path | None = None) -> Path:
    inputs = _existing_inputs(runs_inputs(input_path))
    destination = output.resolve()
    input_paths = {path.resolve() for path in [input_path, *inputs]}
    if destination in input_paths:
        raise ValueError("HTML 报告不能覆盖输入运行记录")
    if baseline is not None:
        baseline_path = baseline.resolve()
        if baseline_path in input_paths:
            raise ValueError("基线必须与当前运行记录是不同的文件")
        if baseline_path == destination:
            raise ValueError("HTML 报告不能覆盖基线文件")
    if output.suffix.lower() not in {".html", ".htm"}:
        raise ValueError("HTML 报告输出文件必须以 .html 或 .htm 结尾")
    reference = _read_baseline(baseline) if baseline is not None else None
    root = root.resolve()
    counts: Counter[str] = Counter()
    comparisons: Counter[str] = Counter()
    entries: list[str] = []
    malformed = no_evidence = 0
    for run in _iter_runs(inputs):
        if run is None:
            malformed += 1
            continue
        status = _status(run.get("status"))
        counts[status] += 1
        if status == "passed":
            continue
        step = _failed_step(run)
        evidence = _evidence_counts(run, step, root)
        if evidence[0] == 0:
            no_evidence += 1
        comparison = None
        if reference is not None and status == "failed":
            comparison = reference.classify(run, step)
            comparisons[comparison] += 1
        entries.append(_render_entry(sum(counts.values()), run, status, evidence, step, comparison))
    with atomic_output(output) as report:
        report.write(_HEAD)
        report.write('<dl class="counts">')
        for status, label in _STATUS_LABELS.items():
            report.write(f"<div><dt>{label}</dt><dd>{counts[status]}</dd></div>")
        report.write(f"<div><dt>未通过且无可用附件</dt><dd>{no_evidence}</dd></div></dl>")
        if reference is None:
            report.write('<p class="meta">未指定基线，不判断是否为新增失败。</p>')
        elif reference.note:
            report.write(f'<p class="note">{reference.note} 不判断是否为新增失败。</p>')
        elif comparisons["new"] or comparisons["existing"]:
            report.write('<p class="note">可比失败记录：'
                         f'新增 {comparisons["new"]} · 先前已失败 {comparisons["existing"]}'
                         f' · 无法比较 {comparisons["unknown"]}。</p>')
        else:
            report.write('<p class="note">没有可比失败记录，不判断是否为新增失败。'
                         f'无法比较 {comparisons["unknown"]} 条。</p>')
        if malformed:
            report.write(f'<p class="note">{malformed} 条无法读取的记录，未计入运行状态。</p>')
        report.write('<section aria-label="排查明细"><h2>排查明细</h2>'
                     '<p class="meta">只列未通过的运行。报告不复制附件或原始载荷；'
                     '如需查看原始附件，请在可信项目内用本地 Allure 报告。</p>')
        if not sum(counts.values()):
            report.write('<p class="note">没有可用运行记录，无法得出结果。</p>')
        elif not entries:
            report.write('<p class="note">可读记录中没有待排查的运行。</p>')
        else:
            report.writelines(entries)
        report.write("</section></main></body></html>\n")
    return output
