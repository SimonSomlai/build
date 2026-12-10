"""
Produce {evidence_dir}/summary.md from plan.json + per-gate report.json
+ aggregated report.json.

The summary is the one file the user is expected to read. In Phase 2, gates
have an attempts history; the summary surfaces fix loops, circuit-broken
gates, and the final status.

Backward-compatible: handles both Phase 1 schema (`gates.{name}: result`) and
Phase 2 schema (`gates.{name}: {attempts: [...], final_status, fix_history}`).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import read_json, short_status  # noqa: E402


GATE_ORDER = [
    "static",
    "unit",
    "security",
    "mutation",
    "playwright",
    "visual",
    "a11y",
    "console",
]


def humanize_duration(seconds: float) -> str:
    seconds = float(seconds or 0)
    if seconds < 60:
        return f"{seconds:.1f}s"
    mins, secs = divmod(seconds, 60)
    return f"{int(mins)}m {int(secs)}s"


def status_emoji(status: str) -> str:
    return {
        "pass": "PASS",
        "fail": "**FAIL**",
        "skip": "SKIP",
        "error": "**ERROR**",
        "circuit-broken": "**CIRCUIT-BROKEN**",
        "awaiting-human": "**AWAITING HUMAN**",
        "missing": "—",
    }.get(status, status.upper())


def normalize_gate(g_entry: dict | None) -> dict:
    """Return a uniform view regardless of schema version.

    Output shape:
      {
        "attempts": [{"attempt_n": int, "result": <gate_result>}],
        "final_status": str,
        "signatures_seen": [str],
        "fix_history": [...],
        "duration_s": float (sum across attempts),
        "summary": str (latest attempt),
        "failures": list (latest attempt),
        "skip_reason": str | None,
      }
    """
    if not g_entry:
        return {"attempts": [], "final_status": "missing", "signatures_seen": [],
                "fix_history": [], "duration_s": 0.0, "summary": "", "failures": [],
                "skip_reason": None, "tools": []}

    # Phase 2 shape
    if "attempts" in g_entry:
        attempts = g_entry.get("attempts") or []
        last = attempts[-1]["result"] if attempts else {}
        final = g_entry.get("final_status") or last.get("status") or "missing"
        total = sum((a.get("result", {}).get("duration_s") or 0) for a in attempts)
        return {
            "attempts": attempts,
            "final_status": final,
            "signatures_seen": g_entry.get("signatures_seen") or [],
            "fix_history": g_entry.get("fix_history") or [],
            "duration_s": total,
            "summary": last.get("summary") or "",
            "failures": last.get("failures") or [],
            "skip_reason": last.get("skip_reason"),
            "tools": last.get("tools") or [],
        }

    # Phase 1 shape — a single gate_result dict
    rec = g_entry
    return {
        "attempts": [{"attempt_n": 1, "result": rec}],
        "final_status": rec.get("status") or "missing",
        "signatures_seen": [f.get("signature") for f in (rec.get("failures") or []) if f.get("signature")],
        "fix_history": [],
        "duration_s": rec.get("duration_s") or 0,
        "summary": rec.get("summary") or "",
        "failures": rec.get("failures") or [],
        "skip_reason": rec.get("skip_reason"),
        "tools": rec.get("tools") or [],
    }


def headline_status(gates: dict[str, dict]) -> tuple[str, int, int, int, int]:
    """Compute the top-line status. Returns (status_string, passed, skipped, failed, fixed)."""
    finals = {g: gates[g]["final_status"] for g in GATE_ORDER}
    passed = sum(1 for s in finals.values() if s == "pass")
    skipped = sum(1 for s in finals.values() if s == "skip")
    failed = sum(1 for s in finals.values() if s in ("fail", "error"))
    broken = sum(1 for s in finals.values() if s == "circuit-broken")
    awaiting = sum(1 for s in finals.values() if s == "awaiting-human")
    fixed = sum(1 for g in GATE_ORDER
                if gates[g]["final_status"] == "pass" and len(gates[g]["attempts"]) > 1)
    # status
    if awaiting > 0 and broken == 0 and failed == 0:
        status = f"AWAITING HUMAN ({awaiting} gate)"
    elif broken > 0:
        status = f"FAIL (circuit-broken in {broken})"
    elif failed > 0:
        status = "FAIL"
    elif passed == 0 and skipped > 0:
        status = "PASS (all skipped)"
    elif fixed > 0:
        status = f"PASS (after {fixed} fix{'es' if fixed > 1 else ''})"
    else:
        status = "PASS"
    return status, passed, skipped, failed + broken, fixed


# ---------------------------------------------------------------------------
# Phase 3 per-gate section renderers
# ---------------------------------------------------------------------------

def _render_mutation_section(gates: dict[str, dict]) -> list[str]:
    gs = gates.get("mutation") or {}
    attempts = gs.get("attempts") or []
    if not attempts:
        return []
    latest = attempts[-1]["result"]
    extra = (latest.get("extra") or {})
    out: list[str] = []
    out.append("## Mutation")
    out.append("")
    tools = latest.get("tools") or []
    if tools:
        tool_lines = []
        for t in tools:
            s = t.get("summary") or ""
            tool_lines.append(f"- **{t.get('name')}** — {status_emoji(t.get('status', ''))} — {s}")
            if t.get("install_hint"):
                tool_lines.append(f"  install: `{t['install_hint']}`")
        out.extend(tool_lines)
        out.append("")
    if extra.get("thresholds"):
        thr = extra["thresholds"]
        out.append(f"Threshold (break): **{thr.get('break')}** — gate fails when score < this.")
        out.append("")
    failures = latest.get("failures") or []
    if failures:
        out.append(f"Surviving mutants ({len(failures)}):")
        out.append("")
        for f in failures[:5]:
            out.append(f"- `{f.get('name', '?')}` @ `{f.get('location', '?')}`")
            out.append(f"  - {f.get('detail', '')}")
            out.append(f"  - sig: `{f.get('signature', '?')}`")
        if len(failures) > 5:
            out.append(f"- … {len(failures) - 5} more")
        out.append("")
    return out


def _render_visual_section(gates: dict[str, dict], evidence: Path) -> list[str]:
    gs = gates.get("visual") or {}
    attempts = gs.get("attempts") or []
    if not attempts:
        return []
    latest = attempts[-1]["result"]
    extra = (latest.get("extra") or {})
    final = gs.get("final_status")
    out: list[str] = []
    out.append("## Visual")
    out.append("")

    baselines_created = extra.get("baselines_created") or []
    if baselines_created:
        out.append("**Baselines auto-created on this run:**")
        for b in baselines_created:
            out.append(f"- `{b}`")
        out.append("")
        out.append("> Review these baselines before relying on them. Subsequent /test runs will detect drift against them.")
        out.append("")

    if final == "awaiting-human":
        hr_path = evidence / "visual" / "human-review.json"
        try:
            hr = read_json(hr_path)
        except Exception:
            hr = {}
        out.append("> **HUMAN REVIEW NEEDED** — the visual gate failed twice with the same signature. Auto-fix is off; please decide.")
        out.append("")
        out.append(f"**Question:** {hr.get('question', 'Intended change or regression?')}")
        out.append("")
        for f in (hr.get("failures") or []):
            out.append(f"### `{f.get('name', '?')}`")
            out.append("")
            out.append(f"- Baseline: `{f.get('baseline_path') or '—'}`")
            out.append(f"- Actual:   `{f.get('actual_path') or '—'}`")
            out.append(f"- Diff:     `{f.get('diff_path') or f.get('artifact') or '—'}`")
            out.append("")
            diff = f.get("diff_path") or f.get("artifact")
            if diff:
                try:
                    rel = Path(diff)
                    if rel.is_absolute():
                        rel = rel.relative_to(evidence)
                    out.append(f"![diff]({rel})")
                    out.append("")
                except Exception:
                    pass
        options = (hr.get("options") or {})
        if options:
            out.append("**Resolve:**")
            out.append("")
            if options.get("accept"):
                out.append(f"- Accept (intended): `{options['accept']}`")
            if options.get("reject_and_fix"):
                out.append(f"- Reject + fix (real bug): `{options['reject_and_fix']}`")
            out.append("")
    elif final == "fail":
        diffs = extra.get("diffs") or []
        if diffs:
            out.append(f"Pixel drift detected on {len(diffs)} screenshot(s):")
            out.append("")
            for d in diffs[:5]:
                out.append(f"- `{d.get('baseline_name', '?')}` — diff: `{d.get('diff_path', '—')}`")
            out.append("")
    return out


def _render_a11y_section(gates: dict[str, dict]) -> list[str]:
    gs = gates.get("a11y") or {}
    attempts = gs.get("attempts") or []
    if not attempts:
        return []
    latest = attempts[-1]["result"]
    extra = (latest.get("extra") or {})
    counts = extra.get("counts_by_impact") or {}
    out: list[str] = []
    out.append("## A11y (axe)")
    out.append("")
    if counts:
        out.append(
            f"Violations by impact: critical={counts.get('critical', 0)}, "
            f"serious={counts.get('serious', 0)}, moderate={counts.get('moderate', 0)}, "
            f"minor={counts.get('minor', 0)}"
        )
        out.append("")
    failures = latest.get("failures") or []
    if failures:
        out.append(f"Severe violations ({len(failures)}):")
        out.append("")
        for f in failures[:5]:
            out.append(f"- `{f.get('rule_id', f.get('name', '?'))}` on `{f.get('route', '?')}` — `{f.get('target_selector', '?')}`")
            out.append(f"  - {f.get('detail', '')}")
        if len(failures) > 5:
            out.append(f"- … {len(failures) - 5} more")
        out.append("")
    warnings = extra.get("warnings") or []
    if warnings:
        out.append(f"_(Moderate/minor warnings: {len(warnings)} — not gate-failing, see violations.json for details.)_")
        out.append("")
    return out


def _render_console_section(gates: dict[str, dict]) -> list[str]:
    gs = gates.get("console") or {}
    attempts = gs.get("attempts") or []
    if not attempts:
        return []
    latest = attempts[-1]["result"]
    extra = (latest.get("extra") or {})
    out: list[str] = []
    out.append("## Console")
    out.append("")
    routes = extra.get("routes_visited", 0)
    warnings = extra.get("warnings") or []
    out.append(f"Visited **{routes}** route(s). Warnings (info-only): {len(warnings)}.")
    out.append("")
    failures = latest.get("failures") or []
    if failures:
        out.append(f"Console errors ({len(failures)}):")
        out.append("")
        for f in failures[:5]:
            out.append(f"- `{f.get('route', '?')}` — {f.get('text', f.get('detail', '?'))}")
            if f.get("location"):
                out.append(f"  - at `{f['location']}`")
            out.append(f"  - sig: `{f.get('signature', '?')}`")
        if len(failures) > 5:
            out.append(f"- … {len(failures) - 5} more")
        out.append("")
    return out


def render(evidence: Path) -> str:
    plan = read_json(evidence / "plan.json")
    report = read_json(evidence / "report.json") if (evidence / "report.json").exists() else {}

    raw_gates = report.get("gates", {}) or {}
    gates = {g: normalize_gate(raw_gates.get(g)) for g in GATE_ORDER}

    top_line, passed, skipped, failed_or_broken, fixed = headline_status(gates)
    total_duration = sum(gates[g]["duration_s"] for g in GATE_ORDER)
    total_attempts = sum(len(gates[g]["attempts"]) for g in GATE_ORDER)
    total_fix_attempts = sum(len(gates[g]["fix_history"]) for g in GATE_ORDER)

    lines: list[str] = []
    lines.append("# /test Summary")
    lines.append("")
    lines.append(f"**Status:** {top_line} — {passed} pass / {skipped} skip / {failed_or_broken} fail")
    lines.append(f"**Run:** `{report.get('run_id', '?')}`")
    if plan.get("head_short"):
        subj = plan.get("head_subject") or ""
        lines.append(f"**HEAD:** {plan['head_short']} — {subj}")
    lines.append(f"**Baseline:** `{plan.get('baseline')}`")
    lines.append(f"**Duration:** {humanize_duration(total_duration)} across {total_attempts} attempt(s)")
    if total_fix_attempts:
        lines.append(f"**Fix attempts:** {total_fix_attempts}")
    lines.append("")

    # Changes section
    lines.append("## Changes")
    lines.append("")
    lines.append(f"Change class: `{plan.get('change_class')}` — {len(plan.get('files', []))} file(s) changed.")
    if plan.get("fallback_note"):
        lines.append("")
        lines.append(f"> {plan['fallback_note']}")
    lines.append("")
    bucket_summary = []
    for cat in ["backend", "frontend", "schema", "test", "config", "script", "docs", "other"]:
        items = plan.get("buckets", {}).get(cat) or []
        if items:
            bucket_summary.append(f"- **{cat}** ({len(items)})")
    if bucket_summary:
        lines.extend(bucket_summary)
    else:
        lines.append("- (no files)")
    lines.append("")
    lines.append("See [plan.md](plan.md) for the full file list.")
    lines.append("")

    # Gates table
    lines.append("## Gates")
    lines.append("")
    lines.append("| Gate | Final | Attempts | Duration | Details |")
    lines.append("|---|---|---|---|---|")
    for g in GATE_ORDER:
        gs = gates[g]
        final = gs["final_status"]
        attempts_n = len(gs["attempts"])
        dur = humanize_duration(gs["duration_s"])
        sumr = gs["summary"] or ""
        if gs.get("skip_reason"):
            sumr = f"{sumr} ({gs['skip_reason']})".strip()
        if final == "missing":
            details = "— not run (excluded via --gates)"
        else:
            details = f"[{g}/]({g}/) — {sumr}"
        # "PASS (fixed)" hint when there was a successful retry
        final_label = status_emoji(final)
        if final == "pass" and attempts_n > 1:
            final_label = f"{final_label} (fixed)"
        lines.append(f"| {g} | {final_label} | {attempts_n} | {dur} | {details} |")
    lines.append("")

    # Tools breakdown (from latest attempt of each gate)
    any_tools = any(gates[g]["tools"] for g in GATE_ORDER)
    if any_tools:
        lines.append("## Tools (latest attempt)")
        lines.append("")
        for g in GATE_ORDER:
            tools = gates[g]["tools"]
            if not tools:
                continue
            lines.append(f"### {g}")
            for t in tools:
                marker = short_status(t.get("status", ""))
                lines.append(f"- **{t.get('name')}** — {marker} — {t.get('summary', '')}")
            lines.append("")

    # Fix history (Phase 2)
    fixed_gates = [g for g in GATE_ORDER if gates[g]["attempts"] and len(gates[g]["attempts"]) > 1]
    if fixed_gates:
        lines.append("## Fix history")
        lines.append("")
        for g in fixed_gates:
            gs = gates[g]
            final = gs["final_status"]
            lines.append(f"### {g} ({len(gs['attempts'])} attempts → {status_emoji(final)})")
            lines.append("")
            for i, att in enumerate(gs["attempts"]):
                rec = att["result"]
                marker = short_status(rec.get("status", ""))
                lines.append(f"**Attempt {att['attempt_n']}** — {marker} ({humanize_duration(rec.get('duration_s', 0))})")
                fails = rec.get("failures") or []
                for f in fails[:4]:
                    sig = f.get("signature") or "(no signature)"
                    art = f.get("artifact")
                    art_link = ""
                    if art:
                        try:
                            ap = Path(art)
                            if ap.is_absolute():
                                ap = ap.relative_to(evidence)
                            art_link = f" · [{ap}]({ap})"
                        except Exception:
                            art_link = ""
                    lines.append(f"  - `{f.get('name', '?')}` — sig: `{sig}`{art_link}")
                if len(fails) > 4:
                    lines.append(f"  - … {len(fails) - 4} more")
                # Show fix between attempts
                next_attempt_idx = i + 1
                if next_attempt_idx < len(gs["attempts"]):
                    fh = next((h for h in gs["fix_history"] if h.get("after_attempt_n") == att["attempt_n"]), None)
                    if fh:
                        report_excerpt = (fh.get("agent_report") or "").strip().split("\n")
                        first_lines = "\n    > ".join(report_excerpt[:5])
                        lines.append("")
                        lines.append(f"  **Fix sub-agent** (after attempt {att['attempt_n']}):")
                        lines.append(f"    > {first_lines}")
                        if len(report_excerpt) > 5:
                            lines.append(f"    > … see {g}/agent-report-attempt-{att['attempt_n']}.txt")
                lines.append("")

    # Circuit-broken section
    broken_gates = [g for g in GATE_ORDER if gates[g]["final_status"] == "circuit-broken"]
    if broken_gates:
        lines.append("## Circuit-broken")
        lines.append("")
        for g in broken_gates:
            gs = gates[g]
            counts: dict[str, int] = {}
            for s in gs["signatures_seen"]:
                counts[s] = counts.get(s, 0) + 1
            recurring = [(s, n) for s, n in counts.items() if n >= 3]
            lines.append(f"### {g}")
            lines.append("")
            lines.append(f"The fix sub-agent could not resolve this failure across {len(gs['attempts'])} attempts. Human review needed.")
            lines.append("")
            if recurring:
                lines.append("Recurring signatures:")
                for s, n in recurring:
                    lines.append(f"- `{s}` × {n}")
            lines.append("")
            lines.append(f"See [{g}/](./{g}/) for per-attempt artifacts.")
            lines.append("")

    # Phase 3 per-gate detail sections
    lines.extend(_render_mutation_section(gates))
    lines.extend(_render_visual_section(gates, evidence))
    lines.extend(_render_a11y_section(gates))
    lines.extend(_render_console_section(gates))

    # Failures (for failed-but-not-yet-fixed gates)
    failed_gates = [g for g in GATE_ORDER if gates[g]["final_status"] in ("fail", "error")]
    if failed_gates:
        lines.append("## Failures (unresolved)")
        lines.append("")
        for g in failed_gates:
            gs = gates[g]
            failures = gs["failures"]
            n = len(failures)
            lines.append(f"### {g} — {gs['final_status'].upper()} ({n} failure(s))")
            lines.append("")
            if not failures:
                lines.append(f"- {gs['summary'] or 'see logs for details'}")
                lines.append(f"  - stdout: [{g}/stdout.log]({g}/stdout.log)")
                lines.append(f"  - stderr: [{g}/stderr.log]({g}/stderr.log)")
                lines.append("")
                continue
            for f in failures:
                name = f.get("name", "?")
                detail = f.get("detail", "")
                loc = f.get("location")
                sig = f.get("signature")
                art = f.get("artifact")
                bits = [f"**{name}** — {detail}"]
                if loc:
                    bits.append(f"loc: `{loc}`")
                if sig:
                    bits.append(f"sig: `{sig}`")
                if art:
                    try:
                        ap = Path(art)
                        if ap.is_absolute():
                            ap = ap.relative_to(evidence)
                        bits.append(f"[{ap}]({ap})")
                    except Exception:
                        bits.append(f"`{art}`")
                lines.append(f"- {' — '.join(bits)}")
            lines.append("")
            lines.append(f"Logs: [{g}/stdout.log]({g}/stdout.log) · [{g}/stderr.log]({g}/stderr.log)")
            lines.append("")

    # Footer
    lines.append("## Machine-readable")
    lines.append("")
    lines.append("- [report.json](report.json) — aggregated result with attempts history")
    for g in GATE_ORDER:
        if (evidence / g / "report.json").exists():
            lines.append(f"- [{g}/report.json]({g}/report.json) — latest attempt")
    lines.append("")

    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--evidence-dir", required=True)
    args = ap.parse_args()
    evidence = Path(args.evidence_dir).resolve()
    md = render(evidence)
    (evidence / "summary.md").write_text(md)
    print(f"Wrote {evidence / 'summary.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
