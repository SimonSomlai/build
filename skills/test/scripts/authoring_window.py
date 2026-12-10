#!/usr/bin/env python3
"""Open and close the Test-Smith authoring window for plans with no guarded block.

The authoring stage needs three things done safely around the Test-Smith:
exclusive run locks before it writes, a no-follow snapshot of the tests it
wrote, and the window closed so the fix loop can't touch them. Hardened plans
can carry their own guarded block for this. Plans from /create-plan don't,
so this script is the standard route. It uses only the held
no-follow primitives in common.py, and never deletes state it didn't create.

    open    --project-root R                        new run id, evidence dir, both locks
    report  --project-root R --run-id RID --file F  publish the Test-Smith report bytes
    close   --project-root R --run-id RID           seal tests/ into the baseline, close the window
    cleanup --project-root R --run-id RID           remove this run's locks, whatever the outcome

Exit 0 = done, 1 = refused (the message says why), 2 = bad invocation.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_test_integrity import (  # noqa: E402
    _DIRECTORY_FLAGS,
    _REGULAR_FLAGS,
    _TRANSIENT_DIRS,
)
from common import (  # noqa: E402
    open_evidence_dir,
    open_evidence_root,
    run_id,
    validate_run_id,
)

ACTIVE = ".fix-loop-active"
AUTHORING = ".authoring-open"
LOCKS = (ACTIVE, AUTHORING)
# A dot folder, so pytest's default norecursedirs (".*") never collects the sealed copies.
BASELINE = Path("test-smith") / ".baseline" / "tests"
REPORT = Path("test-smith") / "report.md"


class Refused(Exception):
    pass


def _read_fd(descriptor: int) -> bytes:
    chunks = []
    while True:
        chunk = os.read(descriptor, 1 << 16)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _snapshot_tests(tests_dir: Path) -> dict[Path, bytes]:
    """Every regular file under tests/, never following a link, skipping evidence and caches."""
    try:
        root_fd = os.open(str(tests_dir.resolve(strict=True)), _DIRECTORY_FLAGS)
    except FileNotFoundError:
        return {}

    def walk(descriptor: int, prefix: Path) -> dict[Path, bytes]:
        found: dict[Path, bytes] = {}
        for name in sorted(os.listdir(descriptor)):
            if name in _TRANSIENT_DIRS:
                continue
            relative = prefix / name
            info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, _DIRECTORY_FLAGS, dir_fd=descriptor)
                try:
                    found.update(walk(child, relative))
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode):
                handle = os.open(name, _REGULAR_FLAGS, dir_fd=descriptor)
                try:
                    if not stat.S_ISREG(os.fstat(handle).st_mode):
                        raise Refused(f"tests/{relative} changed type while being read")
                    found[relative] = _read_fd(handle)
                finally:
                    os.close(handle)
            else:
                raise Refused(
                    f"tests/{relative} is a link or special file. The baseline only takes "
                    "regular files, so replace it with a real file and close again."
                )
        return found

    try:
        return walk(root_fd, Path())
    finally:
        os.close(root_fd)


def _lock_owner(root_handle, name: str) -> str | None:
    try:
        os.stat(name, dir_fd=root_handle.evidence_root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    try:
        return root_handle.read_root_state_bytes(name, name).decode("utf-8", "replace").strip()
    except (OSError, ValueError):
        raise Refused(f"tests/_evidence/{name} exists but isn't a regular file. Inspect it by hand before running /test.")


def cmd_open(root: Path) -> dict:
    with open_evidence_root(root, create=True) as evidence_root:
        leftover = [name for name in LOCKS if _lock_owner(evidence_root, name) is not None]
    if leftover:
        raise Refused(
            f"A previous /test run left {', '.join(leftover)} in tests/_evidence. It might still be "
            "running. If you're sure it's dead, run cleanup with that run's id (it's inside the "
            "file), or remove the file by hand. Nothing was changed."
        )
    rid = run_id()
    with open_evidence_dir(root, rid, create=True, exclusive_run=True) as evidence:
        evidence.create_exclusive_root_state_bytes(ACTIVE, rid.encode(), label="fix-loop lock")
        evidence.create_exclusive_root_state_bytes(AUTHORING, rid.encode(), label="authoring window")
        path = str(evidence.path)
    return {"run_id": rid, "evidence_dir": path, "window": "open"}


def _require_owned(evidence, rid: str, names=LOCKS) -> None:
    for name in names:
        owner = _lock_owner(evidence, name)
        if owner is None:
            raise Refused(f"tests/_evidence/{name} is missing, so run {rid} doesn't hold the window.")
        if owner != rid:
            raise Refused(f"tests/_evidence/{name} belongs to run {owner}, not {rid}. Leaving it alone.")


def cmd_report(root: Path, rid: str, source: Path) -> dict:
    try:
        descriptor = os.open(str(source), _REGULAR_FLAGS)
    except OSError:
        raise Refused(f"Couldn't read {source} as a regular file.")
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise Refused(f"{source} isn't a regular file.")
        raw = _read_fd(descriptor)
    finally:
        os.close(descriptor)
    with open_evidence_dir(root, rid, create=False) as evidence:
        _require_owned(evidence, rid, (ACTIVE,))
        evidence.create_exclusive_bytes(REPORT, raw, label="Test-Smith report", create_parents=True)
    return {"run_id": rid, "report": str(REPORT)}


def cmd_close(root: Path, rid: str) -> dict:
    with open_evidence_dir(root, rid, create=False) as evidence:
        _require_owned(evidence, rid)
        # No test-smith/ folder yet (report hasn't run) means no baseline yet.
        if evidence.stat_relative("test-smith") is not None and evidence.stat_relative(
            Path("test-smith") / ".baseline"
        ) is not None:
            raise Refused(f"Run {rid} already has a sealed baseline. A new authoring pass needs a new run.")
        if evidence.stat_relative("test-smith") is not None and evidence.stat_relative(
            Path("test-smith") / "baseline"
        ) is not None:
            raise Refused(f"Run {rid} has a baseline sealed by build 0.2.0 (test-smith/baseline). Start a new run.")
        files = _snapshot_tests(root / "tests")
        for relative, raw in sorted(files.items()):
            evidence.create_exclusive_bytes(
                BASELINE / relative, raw, label="authored-test baseline", create_parents=True
            )
        evidence.remove_root_state(AUTHORING)
    return {"run_id": rid, "baseline_files": len(files), "window": "closed"}


def cmd_cleanup(root: Path, rid: str) -> dict:
    removed = []
    with open_evidence_root(root) as evidence_root:
        for name in LOCKS:
            owner = _lock_owner(evidence_root, name)
            if owner is None:
                continue
            if owner != rid:
                raise Refused(f"tests/_evidence/{name} belongs to run {owner}, not {rid}. Leaving it alone.")
        for name in LOCKS:
            if _lock_owner(evidence_root, name) is not None:
                evidence_root.remove_root_state(name)
                removed.append(name)
    return {"run_id": rid, "removed": removed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("open", "report", "close", "cleanup"):
        command = sub.add_parser(name)
        command.add_argument("--project-root", default=".")
        if name != "open":
            command.add_argument("--run-id", required=True)
        if name == "report":
            command.add_argument("--file", required=True)
    args = parser.parse_args(argv)
    try:
        root = Path(args.project_root).resolve(strict=True)
        if args.command == "open":
            result = cmd_open(root)
        else:
            rid = validate_run_id(args.run_id)
            if args.command == "report":
                result = cmd_report(root, rid, Path(args.file))
            elif args.command == "close":
                result = cmd_close(root, rid)
            else:
                result = cmd_cleanup(root, rid)
    except Refused as reason:
        print(json.dumps({"status": "refused", "reason": str(reason)}))
        return 1
    except (OSError, ValueError) as err:
        print(json.dumps({"status": "refused", "reason": f"{type(err).__name__}: {err}"}))
        return 1
    print(json.dumps({"status": "ok", **result}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
