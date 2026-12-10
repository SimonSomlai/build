#!/usr/bin/env python3
"""SessionStart: name every /implement-loop run in this repo that isn't closed out.

A run whose driver died, or that was paused, leaves plans/<name>/tickets/queue.jsonl behind with a
PLAN.md whose **Status:** doesn't start with Implemented. This prints one line per such run, so a
half-done loop is never invisible. Silent when nothing is open. Read-only, standard library, runs on
Python 3.9, and always exits 0: a broken hook must never block a session.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

STATUS = re.compile(r"^\*\*Status:\*\*\s*(.*)$", re.M)


def repo_root(cwd):
    proc = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"],
                          capture_output=True, text=True, timeout=5)
    return Path(proc.stdout.strip()) if proc.returncode == 0 and proc.stdout.strip() else None


def is_closed(plan_dir):
    try:
        match = STATUS.search((plan_dir / "PLAN.md").read_text(errors="replace"))
    except OSError:
        return False
    return bool(match) and match.group(1).strip().startswith("Implemented")


def counts(queue):
    rows = []
    for line in queue.read_text(errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    status = [row.get("status") for row in rows]
    return (status.count("done"), len(rows), status.count("gated"), status.count("parked"),
            status.count("claimed") + status.count("in_review"))


def main():
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}
    cwd = payload.get("cwd") if isinstance(payload, dict) else None
    root = repo_root(cwd or ".")
    if root is None:
        return
    for queue in sorted(root.glob("plans/*/tickets/queue.jsonl")):
        plan_dir = queue.parent.parent
        if is_closed(plan_dir):
            continue
        name = plan_dir.name
        try:
            done, total, gated, parked, claimed = counts(queue)
        except OSError:
            continue
        print(f"Loop plans/{name} is open: {done} of {total} done, {gated} gated, {parked} parked, "
              f"{claimed} claimed. Resume: /implement-loop plans/{name}/PLAN.md, "
              f"or close it: /implement-loop plans/{name}/PLAN.md --close")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
