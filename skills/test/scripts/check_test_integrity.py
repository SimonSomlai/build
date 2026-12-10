"""
Test-integrity diff-gate — the deterministic guarantee that the fix loop did
not weaken the tests the Test-Smith authored.

The Test-Smith authors tests during the open authoring window. The orchestrator
snapshots them to {evidence_dir}/test-smith/.baseline/ (mirroring their paths
relative to the project root). The fix loop then edits PRODUCTION code only. At
the end, before declaring green, the orchestrator runs this check: it compares
each baselined test file against its current version and fails the run if any
test was weakened.

This is the floor. Unlike the real-time deny hook (which depends on hook firing
on sub-agents), this depends on nothing undocumented — it's a file diff. If a
test was weakened, this catches it even if the hook didn't.

What counts as weakening (any of these, in a file present in both snapshots):
  - an assertion was removed        (assert / expect( / toHaveScreenshot / ...)
  - a test function was deleted     (def test... / it( / test( )
  - a skip/xfail marker was added   (@pytest.mark.skip, .skip(, xit, xdescribe)
  - a suppression was added         (# type: ignore, @ts-ignore, # noqa, ...)
  - a numeric threshold was raised  (maxDiffPixels / threshold / timeout)
  - a baselined test file vanished

Additive changes (new files, more assertions, more tests) pass. A run with no
Test-Smith baseline passes trivially (nothing was authored to protect).

Pure Python, no third-party deps, deterministic, CI-runnable.

Exit codes:
  0 — integrity intact (or nothing to check)
  1 — a test was weakened; see {evidence_dir}/test-integrity/report.json
  2 — usage error
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import iso_now, open_evidence_dir, validate_run_id  # noqa: E402


# ---------------------------------------------------------------------------
# Patterns — counted per file, compared baseline vs current
# ---------------------------------------------------------------------------

# Assertion-bearing tokens (Python + JS/TS + visual).
_ASSERTION_RE = re.compile(
    r"\bassert\b"
    r"|\bself\.assert\w*\s*\("
    r"|\bexpect\s*\("
    r"|\bpytest\.raises\s*\("
    r"|\btoHaveScreenshot\b"
    r"|\bto_have_screenshot\b"
    r"|\.should\b"
)

# Test-function / case declarations.
_TEST_FUNC_RE = re.compile(
    r"\bdef\s+test\w*\s*\("        # pytest / unittest
    r"|(?<![.\w])it\s*\("           # JS  it(
    r"|(?<![.\w])test\s*\("         # JS  test(  (not page.test / .test())
)

# Skip / xfail injection.
_SKIP_RE = re.compile(
    r"@pytest\.mark\.skip"
    r"|@pytest\.mark\.xfail"
    r"|@unittest\.skip"
    r"|\bpytest\.skip\s*\("
    r"|\.skip\s*\("                 # it.skip( / test.skip(
    r"|\bxit\s*\("
    r"|\bxdescribe\s*\("
    r"|\.fixme\s*\("
)

# Suppression comments.
_SUPPRESSION_RE = re.compile(
    r"#\s*type:\s*ignore"
    r"|@ts-ignore"
    r"|@ts-nocheck"
    r"|#\s*noqa"
    r"|eslint-disable"
)

# Numeric thresholds that, when raised, loosen a test.
_THRESHOLD_KEYS = ("maxDiffPixels", "maxDiffPixelRatio", "threshold", "timeout")


def _count(pattern: re.Pattern, text: str) -> int:
    return len(pattern.findall(text))


def _max_threshold(text: str, key: str) -> float:
    """Largest numeric value assigned to `key` via `key: N` or `key=N`."""
    rx = re.compile(rf"\b{re.escape(key)}\s*[:=]\s*(\d+(?:\.\d+)?)")
    vals = [float(m) for m in rx.findall(text)]
    return max(vals) if vals else 0.0


def _profile(text: str) -> dict:
    return {
        "assertions": _count(_ASSERTION_RE, text),
        "test_funcs": _count(_TEST_FUNC_RE, text),
        "skips": _count(_SKIP_RE, text),
        "suppressions": _count(_SUPPRESSION_RE, text),
        "thresholds": {k: _max_threshold(text, k) for k in _THRESHOLD_KEYS},
    }


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------

# Transient gate OUTPUT that lives inside tests/ but is not test SOURCE. A visual
# comparison writes _diffs/<name>-{actual,expected,diff}.png only when it FAILS, so a
# baseline snapshotted mid-run captures them and the next green run "deletes" them.
# That reported 12 deleted-test-file violations for a run in which nothing was
# weakened, which is worse than useless: an integrity gate that cries wolf is one
# people learn to wave through, and it is the last line before "green" is declared.
_TRANSIENT_DIRS = {"_diffs", "_evidence", "__pycache__", ".pytest_cache", "_snapshots_tmp"}


def _is_transient(rel: Path) -> bool:
    return any(part in _TRANSIENT_DIRS for part in rel.parts)


_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_REGULAR_FLAGS = (
    os.O_RDONLY
    | os.O_NOFOLLOW
    | os.O_CLOEXEC
    | getattr(os, "O_NONBLOCK", 0)
)


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _open_absolute_directory_no_follow(path: Path, label: str) -> int:
    path = Path(path)
    if not path.is_absolute():
        raise ValueError(f"{label} must be absolute")
    descriptor = os.open(os.sep, _DIRECTORY_FLAGS)
    try:
        for component in path.parts[1:]:
            next_descriptor = os.open(
                component, _DIRECTORY_FLAGS, dir_fd=descriptor
            )
            os.close(descriptor)
            descriptor = next_descriptor
        return descriptor
    except FileNotFoundError:
        os.close(descriptor)
        raise
    except Exception as exc:
        os.close(descriptor)
        raise ValueError(f"{label} has an unsafe directory component") from exc


def _relative_parts(relative: Path) -> tuple[str, ...]:
    value = Path(relative)
    raw = str(relative)
    if (
        not raw
        or value.is_absolute()
        or "\\" in raw
        or any(part in {"", ".", ".."} for part in value.parts)
    ):
        raise ValueError(f"unsafe project-relative test path: {raw!r}")
    return value.parts


def _open_relative_parent_chain(
    root_fd: int, relative: Path
) -> tuple[list[int], tuple[str, ...]]:
    parts = _relative_parts(relative)
    descriptors = [os.dup(root_fd)]
    try:
        for component in parts[:-1]:
            next_descriptor = os.open(
                component, _DIRECTORY_FLAGS, dir_fd=descriptors[-1]
            )
            descriptors.append(next_descriptor)
        return descriptors, parts
    except Exception:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
        raise


def _revalidate_parent_chain(
    descriptors: list[int], parts: tuple[str, ...], relative: Path
) -> None:
    for index in range(len(descriptors) - 1, 0, -1):
        named = os.stat(
            parts[index - 1],
            dir_fd=descriptors[index - 1],
            follow_symlinks=False,
        )
        opened = os.fstat(descriptors[index])
        if not stat.S_ISDIR(named.st_mode) or _identity(named) != _identity(opened):
            raise ValueError(f"live test ancestor changed: {relative}")


def _stability_token(
    info: os.stat_result,
) -> tuple[int, int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _read_all(descriptor: int) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = os.read(descriptor, 1024 * 1024)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _read_project_observation(
    root_fd: int, relative: Path
) -> tuple[bytes, tuple[int, int, int, int, int, int]] | None:
    """Read one live file and return its stable bytes plus inode token."""
    try:
        descriptors, parts = _open_relative_parent_chain(root_fd, relative)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"unsafe live test ancestor: {relative}") from exc
    parent_fd = descriptors[-1]
    leaf = parts[-1]
    try:
        try:
            named = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(named.st_mode):
            raise ValueError(f"live test is not a regular file: {relative}")
        descriptor = os.open(leaf, _REGULAR_FLAGS, dir_fd=parent_fd)
        try:
            opened = os.fstat(descriptor)
            if (
                not stat.S_ISREG(opened.st_mode)
                or _identity(opened) != _identity(named)
            ):
                raise ValueError(f"live test identity changed: {relative}")
            before = _stability_token(opened)
            first = _read_all(descriptor)
            os.lseek(descriptor, 0, os.SEEK_SET)
            second = _read_all(descriptor)
            after = os.fstat(descriptor)
            if first != second or _stability_token(after) != before:
                raise ValueError(f"live test bytes changed while reading: {relative}")
            current = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(current.st_mode)
                or _identity(current) != _identity(opened)
                or _stability_token(current) != before
            ):
                raise ValueError(f"live test identity changed: {relative}")
        finally:
            os.close(descriptor)
        _revalidate_parent_chain(descriptors, parts, relative)
        final_named = os.stat(
            leaf, dir_fd=parent_fd, follow_symlinks=False
        )
        if (
            not stat.S_ISREG(final_named.st_mode)
            or _identity(final_named) != _identity(opened)
            or _stability_token(final_named) != before
        ):
            raise ValueError(f"live test identity changed after read: {relative}")
        return first, before
    finally:
        for parent_descriptor in reversed(descriptors):
            os.close(parent_descriptor)


def _read_project_regular(root_fd: int, relative: Path) -> bytes | None:
    """Compatibility wrapper returning only descriptor-bound live bytes."""
    observation = _read_project_observation(root_fd, relative)
    return observation[0] if observation is not None else None


def _snapshot_regular_tree(directory: Path, label: str) -> dict[Path, bytes]:
    """Snapshot a path tree through held no-follow descriptors."""
    # The root is a trusted caller-selected workspace/temp directory. Resolve
    # it once so platform aliases such as macOS /var -> /private/var do not
    # look like an unsafe nested component; every entry below stays no-follow.
    directory = Path(directory).resolve(strict=True)
    root_fd = _open_absolute_directory_no_follow(directory, label)
    opened_root = os.fstat(root_fd)

    def walk(descriptor: int, prefix: Path) -> dict[Path, bytes]:
        values: dict[Path, bytes] = {}
        for name in sorted(os.listdir(descriptor)):
            info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            relative = prefix / name
            if stat.S_ISDIR(info.st_mode):
                child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=descriptor)
                try:
                    if _identity(os.fstat(child_fd)) != _identity(info):
                        raise ValueError(f"{label} directory changed: {relative}")
                    values.update(walk(child_fd, relative))
                    current = os.stat(
                        name, dir_fd=descriptor, follow_symlinks=False
                    )
                    if _identity(current) != _identity(info):
                        raise ValueError(f"{label} directory changed: {relative}")
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(info.st_mode):
                file_fd = os.open(name, _REGULAR_FLAGS, dir_fd=descriptor)
                try:
                    opened = os.fstat(file_fd)
                    if (
                        not stat.S_ISREG(opened.st_mode)
                        or _identity(opened) != _identity(info)
                    ):
                        raise ValueError(f"{label} file changed: {relative}")
                    before = _stability_token(opened)
                    first = _read_all(file_fd)
                    os.lseek(file_fd, 0, os.SEEK_SET)
                    second = _read_all(file_fd)
                    after = os.fstat(file_fd)
                    if first != second or _stability_token(after) != before:
                        raise ValueError(
                            f"{label} file bytes changed: {relative}"
                        )
                    current = os.stat(
                        name, dir_fd=descriptor, follow_symlinks=False
                    )
                    if (
                        not stat.S_ISREG(current.st_mode)
                        or _identity(current) != _identity(opened)
                        or _stability_token(current) != before
                    ):
                        raise ValueError(f"{label} file changed: {relative}")
                    values[relative] = first
                finally:
                    os.close(file_fd)
            else:
                raise ValueError(f"{label} contains an unsafe entry: {relative}")
        return values

    try:
        snapshot = walk(root_fd, Path())
        reopened = _open_absolute_directory_no_follow(directory, label)
        try:
            if _identity(os.fstat(reopened)) != _identity(opened_root):
                raise ValueError(f"{label} root directory changed")
        finally:
            os.close(reopened)
        return snapshot
    finally:
        os.close(root_fd)


def compare(baseline_dir: Path, project_root: Path) -> list[dict]:
    """Return weakening findings using no-follow baseline and project reads."""
    try:
        baseline_files = _snapshot_regular_tree(
            Path(baseline_dir), "Test-Smith baseline"
        )
    except FileNotFoundError:
        baseline_files = {}
    return _compare_bound_project_path(baseline_files, project_root)


def _compare_bound_project_path(
    baseline_files: dict[Path, bytes], project_root: Path
) -> list[dict]:
    project_path = Path(project_root).resolve(strict=True)
    project_fd = _open_absolute_directory_no_follow(
        project_path, "project root"
    )
    opened_root = os.fstat(project_fd)
    try:
        findings = compare_bound(baseline_files, project_fd)
        reopened = _open_absolute_directory_no_follow(
            project_path, "project root"
        )
        try:
            if _identity(os.fstat(reopened)) != _identity(opened_root):
                raise ValueError("project root identity changed during comparison")
        finally:
            os.close(reopened)
        return findings
    finally:
        os.close(project_fd)


def compare_bound(
    baseline_files: dict[Path, bytes], project_root_fd: int
) -> list[dict]:
    """Compare a descriptor-snapshotted baseline against the live project."""
    findings: list[dict] = []
    observations: dict[
        Path, tuple[bytes, tuple[int, int, int, int, int, int]]
    ] = {}
    for raw_rel, base_raw in sorted(
        baseline_files.items(), key=lambda item: str(item[0])
    ):
        rel = Path(raw_rel)
        if _is_transient(rel):
            continue
        try:
            observation = _read_project_observation(project_root_fd, rel)
        except Exception as exc:
            findings.append({
                "file": str(rel),
                "kind": "unreadable",
                "detail": f"live test path is unsafe or unstable: {exc}",
            })
            continue
        if observation is None:
            findings.append({
                "file": str(rel),
                "kind": "deleted-test-file",
                "detail": "a test file that was authored is now missing or unsafe",
            })
            continue
        current_raw, current_token = observation
        observations[rel] = (current_raw, current_token)
        try:
            base_text = base_raw.decode(errors="ignore")
            cur_text = current_raw.decode(errors="ignore")
        except Exception as exc:  # pragma: no cover - defensive
            findings.append({
                "file": str(rel),
                "kind": "unreadable",
                "detail": f"could not read for comparison: {exc}",
            })
            continue
        if base_text == cur_text:
            continue
        baseline_profile = _profile(base_text)
        current_profile = _profile(cur_text)
        for key, kind, detail in (
            ("assertions", "removed-assertion", "fewer assertions than the authored baseline"),
            ("test_funcs", "deleted-test", "fewer test functions than the authored baseline"),
        ):
            if current_profile[key] < baseline_profile[key]:
                findings.append({
                    "file": str(rel),
                    "kind": kind,
                    "baseline": baseline_profile[key],
                    "current": current_profile[key],
                    "detail": detail,
                })
        for key, kind, detail in (
            ("skips", "added-skip", "a skip/xfail marker was added"),
            ("suppressions", "added-suppression", "a type/lint suppression was added"),
        ):
            if current_profile[key] > baseline_profile[key]:
                findings.append({
                    "file": str(rel),
                    "kind": kind,
                    "baseline": baseline_profile[key],
                    "current": current_profile[key],
                    "detail": detail,
                })
        for key in _THRESHOLD_KEYS:
            if current_profile["thresholds"][key] > baseline_profile["thresholds"][key]:
                findings.append({
                    "file": str(rel),
                    "kind": "raised-threshold",
                    "threshold": key,
                    "baseline": baseline_profile["thresholds"][key],
                    "current": current_profile["thresholds"][key],
                    "detail": f"{key} was raised (loosens the test)",
                })

    # Establish one defensible point-in-time result after every protected file
    # has been profiled.  Each fresh traversal starts again at the held project
    # root and must observe the exact inode token and bytes seen above.  The
    # surrounding workflow's cooperative single-writer lock excludes changes
    # after this final sweep; an actively hostile perpetual writer is outside
    # this filesystem protocol's claim.
    for rel, expected in sorted(
        observations.items(), key=lambda item: str(item[0])
    ):
        try:
            final_observation = _read_project_observation(project_root_fd, rel)
        except Exception as exc:
            final_observation = None
            detail = str(exc)
        else:
            detail = "inode token or exact bytes differed from the profiled read"
        if final_observation != expected:
            findings.append({
                "file": str(rel),
                "kind": "unreadable",
                "detail": (
                    "live test changed before the final integrity snapshot: "
                    f"{detail}"
                ),
            })
    return findings


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------

# Build 0.2.0 sealed the baseline here. A run sealed then and checked now
# would otherwise find no .baseline and pass with nothing compared.
LEGACY_BASELINE = Path("test-smith/baseline")


def _fail_legacy_baseline(report: dict) -> tuple[int, dict]:
    report.update({
        "status": "fail",
        "summary": (
            "baseline sealed by build 0.2.0 at test-smith/baseline, which this "
            "build doesn't read; nothing was compared. Start a new /test run."
        ),
        "files_checked": 0,
        "findings": [{
            "file": str(LEGACY_BASELINE),
            "kind": "legacy-baseline",
            "detail": "found test-smith/baseline and no test-smith/.baseline",
        }],
    })
    return 1, report


def run(project_root: Path, evidence_dir: Path) -> tuple[int, dict]:
    baseline_dir = evidence_dir / "test-smith" / ".baseline"
    report = {
        "check": "test-integrity",
        "generated_at": iso_now(),
        "project_root": str(project_root),
        "evidence_dir": str(evidence_dir),
        "baseline_dir": str(baseline_dir),
    }

    try:
        baseline_files = _snapshot_regular_tree(
            baseline_dir, "Test-Smith baseline"
        )
    except FileNotFoundError:
        if os.path.lexists(evidence_dir / LEGACY_BASELINE):
            return _fail_legacy_baseline(report)
        baseline_files = {}
    protected_files = {
        path: raw
        for path, raw in baseline_files.items()
        if not _is_transient(path)
    }
    if not protected_files:
        report["status"] = "pass"
        report["summary"] = "no Test-Smith baseline to compare — nothing authored this run"
        report["findings"] = []
        return 0, report

    findings = _compare_bound_project_path(protected_files, project_root)
    report["files_checked"] = len(protected_files)
    report["findings"] = findings
    if findings:
        report["status"] = "fail"
        report["summary"] = (
            f"{len(findings)} integrity violation(s): the fix loop weakened the "
            f"authored tests. " + "; ".join(
                f"{f['kind']} in {f['file']}" for f in findings
            )
        )
        return 1, report

    report["status"] = "pass"
    report["summary"] = "all authored tests intact — no assertions removed, no skips/suppressions added, no thresholds raised"
    return 0, report


def run_with_handle(project_root: Path, evidence_handle) -> tuple[int, dict]:
    """Consume the baseline and publish through one held evidence identity."""
    canonical_project = Path(project_root).resolve(strict=True)
    if canonical_project != evidence_handle.project_root:
        raise ValueError("project root does not match held evidence identity")
    evidence_handle.revalidate()
    baseline_relative = Path("test-smith/.baseline")
    test_smith_info = evidence_handle.stat_relative("test-smith")
    if test_smith_info is None:
        baseline_info = None
    elif not stat.S_ISDIR(test_smith_info.st_mode):
        raise ValueError("Test-Smith evidence is not a real directory")
    else:
        baseline_info = evidence_handle.stat_relative(baseline_relative)
    if baseline_info is None:
        baseline_files: dict[Path, bytes] = {}
    elif not stat.S_ISDIR(baseline_info.st_mode):
        raise ValueError("Test-Smith baseline is not a real directory")
    else:
        baseline_files = evidence_handle.read_regular_tree(
            baseline_relative,
            label="Test-Smith baseline",
        )
    protected_files = {
        path: raw
        for path, raw in baseline_files.items()
        if not _is_transient(path)
    }
    report = {
        "check": "test-integrity",
        "generated_at": iso_now(),
        "project_root": str(canonical_project),
        "evidence_dir": str(evidence_handle.path),
        "baseline_dir": str(evidence_handle.path_for(baseline_relative)),
    }
    if (
        baseline_info is None
        and test_smith_info is not None
        and evidence_handle.stat_relative(LEGACY_BASELINE) is not None
    ):
        code, report = _fail_legacy_baseline(report)
    elif not protected_files:
        code = 0
        report.update({
            "status": "pass",
            "summary": "no Test-Smith baseline to compare — nothing authored this run",
            "files_checked": 0,
            "findings": [],
        })
    else:
        evidence_handle.revalidate()
        findings = compare_bound(protected_files, evidence_handle.root_fd)
        evidence_handle.revalidate()
        code = 1 if findings else 0
        report["files_checked"] = len(protected_files)
        report["findings"] = findings
        if findings:
            report["status"] = "fail"
            report["summary"] = (
                f"{len(findings)} integrity violation(s): the fix loop weakened "
                "the authored tests. "
                + "; ".join(
                    f"{finding['kind']} in {finding['file']}"
                    for finding in findings
                )
            )
        else:
            report["status"] = "pass"
            report["summary"] = (
                "all authored tests intact — no assertions removed, no "
                "skips/suppressions added, no thresholds raised"
            )
    evidence_handle.atomic_replace_bytes(
        "test-integrity/report.json",
        json.dumps(report, indent=2).encode("utf-8"),
        label="test-integrity report",
        create_parents=True,
    )
    return code, report


def main() -> int:
    ap = argparse.ArgumentParser(prog="check_test_integrity")
    ap.add_argument("--project-root", default=".", help="Project under test")
    ap.add_argument("--run-id", required=True, help="Canonical evidence run id")
    args = ap.parse_args()

    try:
        project_root = Path(args.project_root).resolve(strict=True)
        rid = validate_run_id(args.run_id)
        with open_evidence_dir(project_root, rid, create=False) as evidence_handle:
            code, report = run_with_handle(project_root, evidence_handle)
            out_dir = evidence_handle.path / "test-integrity"
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"[test-integrity] unsafe invocation/evidence: {exc}", file=sys.stderr)
        return 2

    print(f"[test-integrity] {report['status']}: {report['summary']}")
    print(f"  report: {out_dir / 'report.json'}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
