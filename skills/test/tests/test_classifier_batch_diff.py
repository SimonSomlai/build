"""Real scratch-Git regressions for complete, bounded risk-line collection."""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import classify_diff as cd
import run_security as rs


@pytest.fixture
def repo(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, stderr=subprocess.DEVNULL).decode().strip()

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Classifier regression")
    return tmp_path, git


def test_all_diff_layers_and_git_quoted_paths(repo, monkeypatch):
    root, git = repo
    names = ["simple.py", "a space.py", "a\ttab.py", "a\nnewline.py", "é漢字.py", 'quote".py', "back\\slash.py"]
    for name in names:
        (root / name).write_text("unchanged\n")
    git("add", ".")
    git("commit", "-m", "baseline")
    baseline = git("rev-parse", "HEAD")
    for line, commit in [("committed risk", True), ("staged risk", False)]:
        for name in names:
            with (root / name).open("a") as out:
                out.write(line + "\n")
        git("add", ".")
        if commit:
            git("commit", "-m", "committed")
    for name in names:
        with (root / name).open("a") as out:
            out.write("working risk\n")
    (root / "untracked.py").write_text("untracked risk\n")
    calls = []
    original = cd.run_subprocess

    def counted(command, **kwargs):
        calls.append(command)
        return original(command, **kwargs)

    monkeypatch.setattr(cd, "run_subprocess", counted)
    result = cd.added_lines_by_file(baseline, root, [*names, "untracked.py"])
    for name in names:
        assert set(result[name]) == {"committed risk", "staged risk", "working risk"}
    assert result["untracked.py"] == ["untracked risk"]
    assert len(calls) == 4, "Risk scan subprocess count must not grow with file count"
    risk_files, security_lines, dispositions = rs._strict_security_scope(baseline, root)
    assert set(risk_files) == set(result)
    assert security_lines == result
    assert set(dispositions) == set(result)


def test_rename_edit_and_deletion(repo):
    root, git = repo
    (root / "before.py").write_text("unchanged\n")
    git("add", ".")
    git("commit", "-m", "baseline")
    git("mv", "before.py", "after.py")
    (root / "after.py").write_text("unchanged\nnew risk\n")
    result = cd.added_lines_by_file("HEAD", root, ["before.py", "after.py"])
    assert "new risk" in result["after.py"]
    assert result["before.py"] == []


def test_unenumerated_patch_fails_closed(repo):
    root, git = repo
    (root / "scope.py").write_text("old\n")
    git("add", ".")
    git("commit", "-m", "baseline")
    (root / "scope.py").write_text("new risk\n")
    with pytest.raises(RuntimeError, match="outside enumerated risk scope"):
        cd.added_lines_by_file("HEAD", root, [])


def test_untracked_media_keeps_inventory_without_decoding(repo, monkeypatch):
    root, git = repo
    (root / "base.py").write_text("pass\n")
    git("add", ".")
    git("commit", "-m", "baseline")
    media = root / "archive.zip"
    media.write_bytes(b"PK\x00binary")
    (root / "new.sql").write_text("DROP TABLE old;\n")
    original = Path.read_bytes

    def reject_media(path):
        assert path != media, "Do not decode archives as source code"
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", reject_media)
    result = cd.added_lines_by_file("HEAD", root, ["archive.zip", "new.sql"])
    assert result == {"archive.zip": [], "new.sql": ["DROP TABLE old;"]}


def test_security_screens_text_files_and_records_binary_disposition(repo):
    root, git = repo
    (root / "base.py").write_text("pass\n")
    git("add", ".")
    git("commit", "-m", "baseline")
    (root / "notes.txt").write_text("screen every text extension\n")
    (root / "archive.zip").write_bytes(b"PK\x00binary")
    paths, added, dispositions = rs._strict_security_scope("HEAD", root)
    assert set(paths) == {"notes.txt", "archive.zip"}
    assert added["notes.txt"] == ["screen every text extension"]
    assert dispositions["archive.zip"] == "binary-no-text"
    (root / "invalid.py").write_bytes(b"\x00DROP TABLE old;")
    with pytest.raises(RuntimeError, match="NUL bytes in source"):
        rs._strict_security_scope("HEAD", root)


def test_a_base_that_does_not_resolve_stops_the_run(repo):
    root, git = repo
    (root / "a.py").write_text("one = 1\n")
    git("add", ".")
    git("commit", "-m", "baseline")
    with pytest.raises(SystemExit) as stopped:
        cd.build_plan(root, root / "evidence", base="804b281e2b8b6a0b")
    assert "doesn't resolve" in str(stopped.value)


def test_changed_line_count_skips_test_files(repo):
    root, git = repo
    (root / "README.md").write_text("base\n")
    git("add", ".")
    git("commit", "-m", "baseline")
    baseline = git("rev-parse", "HEAD")
    (root / "app.py").write_text("x = 1\ny = 2\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_text("def test_x():\n    assert True\n" * 300)
    git("add", "app.py")
    git("commit", "-m", "code")
    # The committed code counts; the untracked authored tests don't.
    assert cd.changed_line_count(baseline, root, root) == 2
