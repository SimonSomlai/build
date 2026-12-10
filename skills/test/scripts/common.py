"""
Shared helpers for /test gate scripts.

Every gate script (run_static.py, run_unit.py, run_playwright.py) reads/writes
JSON through this module so the loop_controller can aggregate results without
parsing gate-specific stdout.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
import signal
import stat
import string
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


# ---------------------------------------------------------------------------
# Run identity
# ---------------------------------------------------------------------------

RUN_ID_MAX_LENGTH = 80
_RUN_ID_RE = re.compile(rf"[A-Za-z0-9][A-Za-z0-9_-]{{0,{RUN_ID_MAX_LENGTH - 1}}}")


def validate_run_id(rid: str) -> str:
    """Return a canonical, path-safe run id or raise ``ValueError``.

    Run ids are persisted in receipts and also name an evidence directory.  A
    deliberately small ASCII grammar keeps those two identities identical and
    rules out absolute paths, dot segments, alternate separators, Unicode
    lookalikes, and unbounded component names before any filesystem access.
    """
    if not isinstance(rid, str) or not _RUN_ID_RE.fullmatch(rid):
        raise ValueError(
            "run-id must be 1-80 ASCII letters/digits/underscore/hyphen, "
            "starting with a letter or digit"
        )
    return rid


def _directory_flags() -> int:
    required = ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC")
    if any(not hasattr(os, name) for name in required):
        raise RuntimeError("secure evidence access requires directory no-follow support")
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _regular_file_flags() -> int:
    required = ("O_NOFOLLOW", "O_CLOEXEC")
    if any(not hasattr(os, name) for name in required):
        raise RuntimeError("secure evidence access requires file no-follow support")
    return os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _open_absolute_directory_no_follow(path: Path, label: str) -> int:
    """Open every component of an absolute directory path without symlinks."""
    path = Path(path)
    if not path.is_absolute():
        raise ValueError(f"{label} must be absolute: {path}")
    flags = _directory_flags()
    descriptor = os.open(os.sep, flags)
    try:
        for component in path.parts[1:]:
            next_descriptor = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_descriptor
        info = os.fstat(descriptor)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"{label} is not a real directory: {path}")
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


def _describe_unsafe_child(parent_fd: int, name: str, label: str) -> ValueError:
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return ValueError(f"{label} does not exist")
    except OSError as exc:
        return ValueError(f"cannot inspect {label}: {exc}")
    if stat.S_ISLNK(info.st_mode):
        return ValueError(f"{label} must not be a symlink")
    return ValueError(f"{label} is not a real directory")


def _open_child_directory(
    parent_fd: int,
    name: str,
    label: str,
    *,
    create: bool,
    mode: int,
    exclusive: bool = False,
) -> int:
    """Open one named child relative to a held parent descriptor."""
    flags = _directory_flags()
    if exclusive:
        if not create:
            raise ValueError("exclusive directory creation requires create=True")
        try:
            os.mkdir(name, mode, dir_fd=parent_fd)
        except FileExistsError as exc:
            raise ValueError(f"{label} already exists") from exc
        try:
            return os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            raise _describe_unsafe_child(parent_fd, name, label) from exc
    try:
        return os.open(name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            raise ValueError(f"{label} does not exist") from None
        try:
            os.mkdir(name, mode, dir_fd=parent_fd)
        except FileExistsError:
            pass
        try:
            return os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            raise _describe_unsafe_child(parent_fd, name, label) from exc
    except OSError as exc:
        raise _describe_unsafe_child(parent_fd, name, label) from exc


class EvidenceDirHandle:
    """Held no-follow descriptors for one canonical evidence directory.

    Operations use the retained run-directory descriptor, so replacing any
    pathname ancestor cannot redirect a read or write. ``revalidate`` also
    proves that the public canonical pathname still names the opened inodes.
    """

    def __init__(
        self,
        project_root: Path,
        rid: str,
        root_fd: int,
        tests_fd: int,
        evidence_root_fd: int,
        run_fd: int,
    ) -> None:
        self.project_root = project_root
        self.run_id = rid
        self.path = project_root / "tests" / "_evidence" / rid
        self.root_fd = root_fd
        self.tests_fd = tests_fd
        self.evidence_root_fd = evidence_root_fd
        self.run_fd = run_fd
        self._identities = {
            "project root": _identity(os.fstat(root_fd)),
            "tests directory": _identity(os.fstat(tests_fd)),
            "evidence root": _identity(os.fstat(evidence_root_fd)),
            "run evidence directory": _identity(os.fstat(run_fd)),
        }
        self._closed = False

    def __enter__(self) -> "EvidenceDirHandle":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for descriptor in (
            self.run_fd,
            self.evidence_root_fd,
            self.tests_fd,
            self.root_fd,
        ):
            os.close(descriptor)

    def revalidate(self) -> None:
        """Fail if any canonical pathname component was rebound."""
        if self._closed:
            raise ValueError("evidence directory handle is closed")
        reopened_root = _open_absolute_directory_no_follow(
            self.project_root, "project_root"
        )
        try:
            if _identity(os.fstat(reopened_root)) != self._identities["project root"]:
                raise ValueError("project_root directory identity changed")
        finally:
            os.close(reopened_root)
        for parent_fd, name, descriptor, label in (
            (self.root_fd, "tests", self.tests_fd, "tests directory"),
            (
                self.tests_fd,
                "_evidence",
                self.evidence_root_fd,
                "evidence root",
            ),
            (
                self.evidence_root_fd,
                self.run_id,
                self.run_fd,
                "run evidence directory",
            ),
        ):
            try:
                entry = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                raise ValueError(f"{label} pathname disappeared") from None
            if stat.S_ISLNK(entry.st_mode):
                raise ValueError(f"{label} pathname became a symlink")
            if (
                not stat.S_ISDIR(entry.st_mode)
                or _identity(entry) != _identity(os.fstat(descriptor))
            ):
                raise ValueError(f"{label} directory identity changed")

    def subprocess_identity_env(self) -> dict[str, str]:
        """Return inherited identity binding for canonical child evidence I/O."""
        self.revalidate()
        return {
            "PHASE2_EVIDENCE_DIR": str(self.path),
            "PHASE2_EVIDENCE_PROJECT_ID": ":".join(
                str(value) for value in self._identities["project root"]
            ),
            "PHASE2_EVIDENCE_TESTS_ID": ":".join(
                str(value) for value in self._identities["tests directory"]
            ),
            "PHASE2_EVIDENCE_ROOT_ID": ":".join(
                str(value) for value in self._identities["evidence root"]
            ),
            "PHASE2_EVIDENCE_RUN_ID": ":".join(
                str(value) for value in self._identities["run evidence directory"]
            ),
        }

    @staticmethod
    def _relative_parts(relative: str | Path) -> tuple[str, ...]:
        raw = str(relative)
        value = Path(raw)
        if (
            not raw
            or value.is_absolute()
            or "\\" in raw
            or any(part in {"", ".", ".."} for part in value.parts)
        ):
            raise ValueError(f"unsafe evidence-relative path: {raw!r}")
        return value.parts

    def path_for(self, relative: str | Path) -> Path:
        """Return the display path for a validated evidence-relative value."""
        return self.path.joinpath(*self._relative_parts(relative))

    def _open_parent(
        self,
        relative: str | Path,
        *,
        create_parents: bool,
    ) -> tuple[int, str]:
        parts = self._relative_parts(relative)
        descriptor = os.dup(self.run_fd)
        try:
            for component in parts[:-1]:
                next_descriptor = _open_child_directory(
                    descriptor,
                    component,
                    f"evidence directory {component}",
                    create=create_parents,
                    mode=0o700,
                )
                os.close(descriptor)
                descriptor = next_descriptor
            return descriptor, parts[-1]
        except Exception:
            os.close(descriptor)
            raise

    def _revalidate_parent(
        self,
        relative: str | Path,
        expected_parent_fd: int,
    ) -> None:
        current_parent_fd, _ = self._open_parent(
            relative, create_parents=False
        )
        try:
            if _identity(os.fstat(current_parent_fd)) != _identity(
                os.fstat(expected_parent_fd)
            ):
                raise ValueError(
                    f"evidence-relative parent identity changed: {relative}"
                )
        finally:
            os.close(current_parent_fd)

    def ensure_directory(
        self,
        relative: str | Path,
        *,
        exclusive: bool = False,
        mode: int = 0o700,
    ) -> Path:
        """Create/open a nested real directory beneath the held run fd."""
        parts = self._relative_parts(relative)
        self.revalidate()
        descriptor = os.dup(self.run_fd)
        try:
            for index, component in enumerate(parts):
                next_descriptor = _open_child_directory(
                    descriptor,
                    component,
                    f"evidence directory {component}",
                    create=True,
                    mode=mode,
                    exclusive=exclusive and index == len(parts) - 1,
                )
                os.close(descriptor)
                descriptor = next_descriptor
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        self.revalidate()
        return self.path.joinpath(*parts)

    def stat_relative(self, relative: str | Path) -> os.stat_result | None:
        parent_fd, leaf = self._open_parent(relative, create_parents=False)
        try:
            try:
                return os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return None
        finally:
            os.close(parent_fd)

    def stat_leaf(self, name: str) -> os.stat_result | None:
        return self.stat_relative(name)

    def read_regular_tree(
        self,
        relative: str | Path,
        *,
        label: str,
    ) -> dict[Path, bytes]:
        """Snapshot a nested regular-file tree without following any link."""
        self.revalidate()
        parent_fd, leaf = self._open_parent(relative, create_parents=False)
        directory_fd: int | None = None
        try:
            directory_fd = _open_child_directory(
                parent_fd,
                leaf,
                label,
                create=False,
                mode=0o700,
            )
            opened_tree = os.fstat(directory_fd)
            named_tree = os.stat(
                leaf, dir_fd=parent_fd, follow_symlinks=False
            )
            if _identity(named_tree) != _identity(opened_tree):
                raise ValueError(f"{label} directory identity changed")

            def walk(descriptor: int, prefix: Path) -> dict[Path, bytes]:
                values: dict[Path, bytes] = {}
                for name in sorted(os.listdir(descriptor)):
                    info = os.stat(
                        name, dir_fd=descriptor, follow_symlinks=False
                    )
                    path = prefix / name
                    if stat.S_ISDIR(info.st_mode):
                        child_fd = _open_child_directory(
                            descriptor,
                            name,
                            f"{label} directory {path}",
                            create=False,
                            mode=0o700,
                        )
                        try:
                            if _identity(os.fstat(child_fd)) != _identity(info):
                                raise ValueError(
                                    f"{label} directory identity changed: {path}"
                                )
                            values.update(walk(child_fd, path))
                            current = os.stat(
                                name,
                                dir_fd=descriptor,
                                follow_symlinks=False,
                            )
                            if _identity(current) != _identity(info):
                                raise ValueError(
                                    f"{label} directory identity changed: {path}"
                                )
                        finally:
                            os.close(child_fd)
                    elif stat.S_ISREG(info.st_mode):
                        file_fd = os.open(
                            name,
                            _regular_file_flags(),
                            dir_fd=descriptor,
                        )
                        try:
                            opened = os.fstat(file_fd)
                            if _identity(opened) != _identity(info):
                                raise ValueError(
                                    f"{label} file identity changed: {path}"
                                )
                            chunks: list[bytes] = []
                            while True:
                                chunk = os.read(file_fd, 1024 * 1024)
                                if not chunk:
                                    break
                                chunks.append(chunk)
                            current = os.stat(
                                name,
                                dir_fd=descriptor,
                                follow_symlinks=False,
                            )
                            if _identity(current) != _identity(opened):
                                raise ValueError(
                                    f"{label} file identity changed: {path}"
                                )
                            values[path] = b"".join(chunks)
                        finally:
                            os.close(file_fd)
                    else:
                        raise ValueError(
                            f"{label} contains a non-regular entry: {path}"
                        )
                return values

            snapshot = walk(directory_fd, Path())
            final_tree = os.stat(
                leaf, dir_fd=parent_fd, follow_symlinks=False
            )
            if _identity(final_tree) != _identity(opened_tree):
                raise ValueError(f"{label} directory identity changed")
            self._revalidate_parent(relative, parent_fd)
        finally:
            if directory_fd is not None:
                os.close(directory_fd)
            os.close(parent_fd)
        self.revalidate()
        return snapshot

    def require_regular_or_missing(self, relative: str | Path, label: str) -> None:
        info = self.stat_relative(relative)
        if info is not None and not stat.S_ISREG(info.st_mode):
            raise ValueError(
                f"{label} must be a regular file or absent: {self.path_for(relative)}"
            )

    def read_regular_bytes(self, relative: str | Path, label: str) -> bytes:
        """Read a regular relative file through held no-follow descriptors."""
        self.revalidate()
        parent_fd, leaf = self._open_parent(relative, create_parents=False)
        try:
            try:
                descriptor = os.open(leaf, _regular_file_flags(), dir_fd=parent_fd)
            except OSError as exc:
                raise ValueError(f"{label} is not a regular no-follow file") from exc
            try:
                opened = os.fstat(descriptor)
                if not stat.S_ISREG(opened.st_mode):
                    raise ValueError(f"{label} is not a regular file")
                chunks: list[bytes] = []
                while True:
                    chunk = os.read(descriptor, 1024 * 1024)
                    if not chunk:
                        break
                    chunks.append(chunk)
                entry = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                if _identity(entry) != _identity(opened):
                    raise ValueError(f"{label} identity changed while reading")
            finally:
                os.close(descriptor)
            self._revalidate_parent(relative, parent_fd)
        finally:
            os.close(parent_fd)
        self.revalidate()
        return b"".join(chunks)

    @staticmethod
    def _write_all(descriptor: int, raw: bytes) -> None:
        offset = 0
        while offset < len(raw):
            offset += os.write(descriptor, raw[offset:])

    def create_exclusive_bytes(
        self,
        relative: str | Path,
        raw: bytes,
        *,
        label: str,
        mode: int = 0o600,
        create_parents: bool = False,
    ) -> None:
        """Create one relative file exactly once through held descriptors."""
        self.revalidate()
        parent_fd, leaf = self._open_parent(
            relative, create_parents=create_parents
        )
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            try:
                descriptor = os.open(leaf, flags, mode, dir_fd=parent_fd)
            except FileExistsError as exc:
                raise ValueError(
                    f"{label} already exists: {self.path_for(relative)}"
                ) from exc
            try:
                self._write_all(descriptor, raw)
                os.fsync(descriptor)
                created = os.fstat(descriptor)
                current = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                if (
                    not stat.S_ISREG(current.st_mode)
                    or _identity(current) != _identity(created)
                ):
                    raise ValueError(
                        f"{label} did not remain the created regular file"
                    )
                os.lseek(descriptor, 0, os.SEEK_SET)
                observed = bytearray()
                while len(observed) < len(raw) + 1:
                    chunk = os.read(
                        descriptor,
                        min(1024 * 1024, len(raw) + 1 - len(observed)),
                    )
                    if not chunk:
                        break
                    observed.extend(chunk)
                if bytes(observed) != raw:
                    raise ValueError(f"{label} created bytes changed")
                os.fsync(parent_fd)
                self._revalidate_parent(relative, parent_fd)
                self.revalidate()
                final = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                if _identity(final) != _identity(created):
                    raise ValueError(f"{label} created file identity changed")
            finally:
                os.close(descriptor)
        finally:
            os.close(parent_fd)
        self.revalidate()

    def atomic_replace_bytes(
        self,
        relative: str | Path,
        raw: bytes,
        *,
        label: str,
        pre_publish=None,
        create_parents: bool = False,
    ) -> None:
        """Atomically replace a relative file through held descriptors."""
        self.revalidate()
        parent_fd, leaf = self._open_parent(
            relative, create_parents=create_parents
        )
        temporary: str | None = None
        try:
            try:
                info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                info = None
            if info is not None and not stat.S_ISREG(info.st_mode):
                raise ValueError(
                    f"{label} must be a regular file or absent: "
                    f"{self.path_for(relative)}"
                )
            temporary = f".{leaf}.{os.urandom(12).hex()}.tmp"
            flags = (
                os.O_RDWR
                | os.O_CREAT
                | os.O_EXCL
                | os.O_NOFOLLOW
                | os.O_CLOEXEC
            )
            descriptor = os.open(temporary, flags, 0o600, dir_fd=parent_fd)
            try:
                self._write_all(descriptor, raw)
                os.fsync(descriptor)
                created = os.fstat(descriptor)
                if pre_publish is not None:
                    pre_publish()
                self.revalidate()
                self._revalidate_parent(relative, parent_fd)
                try:
                    info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    info = None
                if info is not None and not stat.S_ISREG(info.st_mode):
                    raise ValueError(
                        f"{label} must be a regular file or absent: "
                        f"{self.path_for(relative)}"
                    )
                staged = os.stat(
                    temporary, dir_fd=parent_fd, follow_symlinks=False
                )
                if (
                    not stat.S_ISREG(staged.st_mode)
                    or _identity(staged) != _identity(created)
                ):
                    raise ValueError(f"{label} staging file identity changed")
                os.rename(
                    temporary,
                    leaf,
                    src_dir_fd=parent_fd,
                    dst_dir_fd=parent_fd,
                )
                os.fsync(parent_fd)
                info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or _identity(info) != _identity(created)
                ):
                    raise ValueError(f"{label} published file identity changed")
                os.lseek(descriptor, 0, os.SEEK_SET)
                observed = bytearray()
                while len(observed) < len(raw) + 1:
                    chunk = os.read(descriptor, min(1024 * 1024, len(raw) + 1 - len(observed)))
                    if not chunk:
                        break
                    observed.extend(chunk)
                if bytes(observed) != raw:
                    raise ValueError(f"{label} published bytes changed")
                final = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                if _identity(final) != _identity(created):
                    raise ValueError(f"{label} published file identity changed")
                self._revalidate_parent(relative, parent_fd)
                self.revalidate()
            finally:
                os.close(descriptor)
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
            os.close(parent_fd)

    def remove(
        self,
        relative: str | Path,
        *,
        recursive: bool = False,
        missing_ok: bool = False,
    ) -> None:
        """Remove one relative entry without following it or its parents."""
        self.revalidate()
        parent_fd, leaf = self._open_parent(relative, create_parents=False)
        missing = False
        try:
            try:
                info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                if missing_ok:
                    missing = True
                else:
                    raise
            if not missing:
                if stat.S_ISDIR(info.st_mode):
                    if not recursive:
                        os.rmdir(leaf, dir_fd=parent_fd)
                    else:
                        if not shutil.rmtree.avoids_symlink_attacks:
                            raise RuntimeError("secure recursive removal is unavailable")
                        shutil.rmtree(leaf, dir_fd=parent_fd)
                else:
                    os.unlink(leaf, dir_fd=parent_fd)
                os.fsync(parent_fd)
                self._revalidate_parent(relative, parent_fd)
        finally:
            os.close(parent_fd)
        self.revalidate()

    def rename_relative(
        self,
        source: str | Path,
        destination: str | Path,
        *,
        label: str,
        replace: bool = False,
        create_parents: bool = False,
    ) -> None:
        """Rename a regular evidence file between held relative parents."""
        self.revalidate()
        source_parent_fd, source_leaf = self._open_parent(
            source, create_parents=False
        )
        destination_parent_fd: int | None = None
        source_fd: int | None = None
        try:
            destination_parent_fd, destination_leaf = self._open_parent(
                destination, create_parents=create_parents
            )
            source_info = os.stat(
                source_leaf,
                dir_fd=source_parent_fd,
                follow_symlinks=False,
            )
            if not stat.S_ISREG(source_info.st_mode):
                raise ValueError(f"{label} source is not a regular file")
            source_fd = os.open(
                source_leaf,
                _regular_file_flags(),
                dir_fd=source_parent_fd,
            )
            opened_source = os.fstat(source_fd)
            if _identity(opened_source) != _identity(source_info):
                raise ValueError(f"{label} source identity changed")
            try:
                destination_info = os.stat(
                    destination_leaf,
                    dir_fd=destination_parent_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                destination_info = None
            if destination_info is not None:
                if not replace:
                    raise ValueError(f"{label} destination already exists")
                if not stat.S_ISREG(destination_info.st_mode):
                    raise ValueError(
                        f"{label} destination is not a regular file"
                    )
            self.revalidate()
            self._revalidate_parent(source, source_parent_fd)
            self._revalidate_parent(destination, destination_parent_fd)
            current_source = os.stat(
                source_leaf,
                dir_fd=source_parent_fd,
                follow_symlinks=False,
            )
            if _identity(current_source) != _identity(opened_source):
                raise ValueError(f"{label} source identity changed")
            os.rename(
                source_leaf,
                destination_leaf,
                src_dir_fd=source_parent_fd,
                dst_dir_fd=destination_parent_fd,
            )
            os.fsync(source_parent_fd)
            if destination_parent_fd != source_parent_fd:
                os.fsync(destination_parent_fd)
            published = os.stat(
                destination_leaf,
                dir_fd=destination_parent_fd,
                follow_symlinks=False,
            )
            if _identity(published) != _identity(opened_source):
                raise ValueError(f"{label} destination identity changed")
            self._revalidate_parent(source, source_parent_fd)
            self._revalidate_parent(destination, destination_parent_fd)
            self.revalidate()
        finally:
            if source_fd is not None:
                os.close(source_fd)
            if destination_parent_fd is not None:
                os.close(destination_parent_fd)
            os.close(source_parent_fd)

    @staticmethod
    def _root_state_name(name: str) -> str:
        if (
            not isinstance(name, str)
            or not name
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
        ):
            raise ValueError(f"unsafe evidence-root state name: {name!r}")
        return name

    def root_state_path(self, name: str) -> Path:
        return self.path.parent / self._root_state_name(name)

    def read_root_state_bytes(self, name: str, label: str) -> bytes:
        """Read a regular evidence-root marker through the held root fd."""
        name = self._root_state_name(name)
        self.revalidate()
        descriptor = os.open(
            name, _regular_file_flags(), dir_fd=self.evidence_root_fd
        )
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode):
                raise ValueError(f"{label} is not a regular file")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(descriptor, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            current = os.stat(
                name, dir_fd=self.evidence_root_fd, follow_symlinks=False
            )
            if _identity(current) != _identity(opened):
                raise ValueError(f"{label} identity changed while reading")
        finally:
            os.close(descriptor)
        self.revalidate()
        return b"".join(chunks)

    def create_exclusive_root_state_bytes(
        self,
        name: str,
        raw: bytes,
        *,
        label: str,
        mode: int = 0o600,
    ) -> None:
        """Exclusively create a regular state file in the evidence root."""
        name = self._root_state_name(name)
        self.revalidate()
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            descriptor = os.open(
                name, flags, mode, dir_fd=self.evidence_root_fd
            )
        except FileExistsError as exc:
            raise ValueError(f"{label} already exists: {self.root_state_path(name)}") from exc
        try:
            self._write_all(descriptor, raw)
            os.fsync(descriptor)
            created = os.fstat(descriptor)
            current = os.stat(
                name, dir_fd=self.evidence_root_fd, follow_symlinks=False
            )
            if (
                not stat.S_ISREG(current.st_mode)
                or _identity(current) != _identity(created)
            ):
                raise ValueError(f"{label} created file identity changed")
            os.lseek(descriptor, 0, os.SEEK_SET)
            observed = bytearray()
            while len(observed) < len(raw) + 1:
                chunk = os.read(
                    descriptor,
                    min(1024 * 1024, len(raw) + 1 - len(observed)),
                )
                if not chunk:
                    break
                observed.extend(chunk)
            if bytes(observed) != raw:
                raise ValueError(f"{label} created bytes changed")
            os.fsync(self.evidence_root_fd)
            self.revalidate()
            final = os.stat(
                name, dir_fd=self.evidence_root_fd, follow_symlinks=False
            )
            if _identity(final) != _identity(created):
                raise ValueError(f"{label} created file identity changed")
        finally:
            os.close(descriptor)

    def atomic_replace_root_state_bytes(
        self,
        name: str,
        raw: bytes,
        *,
        label: str,
    ) -> None:
        """Atomically publish a regular state file in the evidence root."""
        name = self._root_state_name(name)
        self.revalidate()
        try:
            current = os.stat(
                name, dir_fd=self.evidence_root_fd, follow_symlinks=False
            )
        except FileNotFoundError:
            current = None
        if current is not None and not stat.S_ISREG(current.st_mode):
            raise ValueError(f"{label} must be a regular file or absent")
        temporary: str | None = None
        try:
            temporary = f".{name}.{os.urandom(12).hex()}.tmp"
            flags = (
                os.O_RDWR
                | os.O_CREAT
                | os.O_EXCL
                | os.O_NOFOLLOW
                | os.O_CLOEXEC
            )
            descriptor = os.open(
                temporary, flags, 0o600, dir_fd=self.evidence_root_fd
            )
            try:
                self._write_all(descriptor, raw)
                os.fsync(descriptor)
                created = os.fstat(descriptor)
                self.revalidate()
                staged = os.stat(
                    temporary,
                    dir_fd=self.evidence_root_fd,
                    follow_symlinks=False,
                )
                if _identity(staged) != _identity(created):
                    raise ValueError(f"{label} staging file identity changed")
                os.rename(
                    temporary,
                    name,
                    src_dir_fd=self.evidence_root_fd,
                    dst_dir_fd=self.evidence_root_fd,
                )
                os.fsync(self.evidence_root_fd)
                published = os.stat(
                    name,
                    dir_fd=self.evidence_root_fd,
                    follow_symlinks=False,
                )
                if _identity(published) != _identity(created):
                    raise ValueError(f"{label} published file identity changed")
                os.lseek(descriptor, 0, os.SEEK_SET)
                observed = bytearray()
                while len(observed) < len(raw) + 1:
                    chunk = os.read(
                        descriptor,
                        min(1024 * 1024, len(raw) + 1 - len(observed)),
                    )
                    if not chunk:
                        break
                    observed.extend(chunk)
                if bytes(observed) != raw:
                    raise ValueError(f"{label} published bytes changed")
                self.revalidate()
                final = os.stat(
                    name,
                    dir_fd=self.evidence_root_fd,
                    follow_symlinks=False,
                )
                if _identity(final) != _identity(created):
                    raise ValueError(f"{label} published file identity changed")
            finally:
                os.close(descriptor)
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary, dir_fd=self.evidence_root_fd)
                except FileNotFoundError:
                    pass

    def remove_root_state(self, name: str, *, missing_ok: bool = False) -> None:
        """Remove one evidence-root marker without following a symlink."""
        name = self._root_state_name(name)
        self.revalidate()
        try:
            os.unlink(name, dir_fd=self.evidence_root_fd)
        except FileNotFoundError:
            if not missing_ok:
                raise
        os.fsync(self.evidence_root_fd)
        self.revalidate()


class EvidenceRootHandle:
    """Held no-follow access to ``tests/_evidence`` before a run id is known."""

    def __init__(
        self,
        project_root: Path,
        root_fd: int,
        tests_fd: int,
        evidence_root_fd: int,
    ) -> None:
        self.project_root = project_root
        self.path = project_root / "tests" / "_evidence"
        self.root_fd = root_fd
        self.tests_fd = tests_fd
        self.evidence_root_fd = evidence_root_fd
        self._identities = (
            _identity(os.fstat(root_fd)),
            _identity(os.fstat(tests_fd)),
            _identity(os.fstat(evidence_root_fd)),
        )
        self._closed = False

    def __enter__(self) -> "EvidenceRootHandle":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for descriptor in (
            self.evidence_root_fd,
            self.tests_fd,
            self.root_fd,
        ):
            os.close(descriptor)

    def revalidate(self) -> None:
        if self._closed:
            raise ValueError("evidence root handle is closed")
        reopened = _open_absolute_directory_no_follow(
            self.project_root, "project_root"
        )
        try:
            if _identity(os.fstat(reopened)) != self._identities[0]:
                raise ValueError("project_root directory identity changed")
        finally:
            os.close(reopened)
        for parent_fd, name, descriptor, expected, label in (
            (
                self.root_fd,
                "tests",
                self.tests_fd,
                self._identities[1],
                "tests directory",
            ),
            (
                self.tests_fd,
                "_evidence",
                self.evidence_root_fd,
                self._identities[2],
                "evidence root",
            ),
        ):
            entry = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if (
                not stat.S_ISDIR(entry.st_mode)
                or _identity(entry) != expected
                or _identity(os.fstat(descriptor)) != expected
            ):
                raise ValueError(f"{label} directory identity changed")

    @staticmethod
    def _state_name(name: str) -> str:
        return EvidenceDirHandle._root_state_name(name)

    def root_state_path(self, name: str) -> Path:
        return self.path / self._state_name(name)

    def read_root_state_bytes(self, name: str, label: str) -> bytes:
        name = self._state_name(name)
        self.revalidate()
        descriptor = os.open(
            name, _regular_file_flags(), dir_fd=self.evidence_root_fd
        )
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode):
                raise ValueError(f"{label} is not a regular file")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(descriptor, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            current = os.stat(
                name, dir_fd=self.evidence_root_fd, follow_symlinks=False
            )
            if _identity(current) != _identity(opened):
                raise ValueError(f"{label} identity changed while reading")
        finally:
            os.close(descriptor)
        self.revalidate()
        return b"".join(chunks)

    def create_exclusive_root_state_bytes(
        self,
        name: str,
        raw: bytes,
        *,
        label: str,
        mode: int = 0o600,
    ) -> None:
        name = self._state_name(name)
        self.revalidate()
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        descriptor = os.open(
            name, flags, mode, dir_fd=self.evidence_root_fd
        )
        try:
            EvidenceDirHandle._write_all(descriptor, raw)
            os.fsync(descriptor)
            created = os.fstat(descriptor)
            current = os.stat(
                name, dir_fd=self.evidence_root_fd, follow_symlinks=False
            )
            if (
                not stat.S_ISREG(current.st_mode)
                or _identity(current) != _identity(created)
            ):
                raise ValueError(f"{label} created file identity changed")
            os.lseek(descriptor, 0, os.SEEK_SET)
            observed = bytearray()
            while len(observed) < len(raw) + 1:
                chunk = os.read(
                    descriptor,
                    min(1024 * 1024, len(raw) + 1 - len(observed)),
                )
                if not chunk:
                    break
                observed.extend(chunk)
            if bytes(observed) != raw:
                raise ValueError(f"{label} created bytes changed")
            os.fsync(self.evidence_root_fd)
            self.revalidate()
            final = os.stat(
                name, dir_fd=self.evidence_root_fd, follow_symlinks=False
            )
            if _identity(final) != _identity(created):
                raise ValueError(f"{label} created file identity changed")
        finally:
            os.close(descriptor)

    def atomic_replace_root_state_bytes(
        self,
        name: str,
        raw: bytes,
        *,
        label: str,
    ) -> None:
        name = self._state_name(name)
        self.revalidate()
        try:
            current = os.stat(
                name, dir_fd=self.evidence_root_fd, follow_symlinks=False
            )
        except FileNotFoundError:
            current = None
        if current is not None and not stat.S_ISREG(current.st_mode):
            raise ValueError(f"{label} must be a regular file or absent")
        temporary: str | None = None
        try:
            temporary = f".{name}.{os.urandom(12).hex()}.tmp"
            flags = (
                os.O_RDWR
                | os.O_CREAT
                | os.O_EXCL
                | os.O_NOFOLLOW
                | os.O_CLOEXEC
            )
            descriptor = os.open(
                temporary, flags, 0o600, dir_fd=self.evidence_root_fd
            )
            try:
                EvidenceDirHandle._write_all(descriptor, raw)
                os.fsync(descriptor)
                created = os.fstat(descriptor)
                self.revalidate()
                staged = os.stat(
                    temporary,
                    dir_fd=self.evidence_root_fd,
                    follow_symlinks=False,
                )
                if _identity(staged) != _identity(created):
                    raise ValueError(f"{label} staging file identity changed")
                os.rename(
                    temporary,
                    name,
                    src_dir_fd=self.evidence_root_fd,
                    dst_dir_fd=self.evidence_root_fd,
                )
                os.fsync(self.evidence_root_fd)
                published = os.stat(
                    name,
                    dir_fd=self.evidence_root_fd,
                    follow_symlinks=False,
                )
                if _identity(published) != _identity(created):
                    raise ValueError(f"{label} published file identity changed")
                os.lseek(descriptor, 0, os.SEEK_SET)
                observed = bytearray()
                while len(observed) < len(raw) + 1:
                    chunk = os.read(
                        descriptor,
                        min(1024 * 1024, len(raw) + 1 - len(observed)),
                    )
                    if not chunk:
                        break
                    observed.extend(chunk)
                if bytes(observed) != raw:
                    raise ValueError(f"{label} published bytes changed")
                self.revalidate()
                final = os.stat(
                    name,
                    dir_fd=self.evidence_root_fd,
                    follow_symlinks=False,
                )
                if _identity(final) != _identity(created):
                    raise ValueError(f"{label} published file identity changed")
            finally:
                os.close(descriptor)
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary, dir_fd=self.evidence_root_fd)
                except FileNotFoundError:
                    pass

    def remove_root_state(self, name: str, *, missing_ok: bool = False) -> None:
        name = self._state_name(name)
        self.revalidate()
        try:
            os.unlink(name, dir_fd=self.evidence_root_fd)
        except FileNotFoundError:
            if not missing_ok:
                raise
        os.fsync(self.evidence_root_fd)
        self.revalidate()


def open_evidence_root(
    project_root: Path,
    *,
    create: bool = False,
) -> EvidenceRootHandle:
    """Open ``tests/_evidence`` safely before reading a persisted run id."""
    try:
        root = Path(project_root).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"project_root is not a resolvable directory: {project_root}") from exc
    root_fd = _open_absolute_directory_no_follow(root, "project_root")
    opened = [root_fd]
    try:
        tests_fd = _open_child_directory(
            root_fd, "tests", "tests directory", create=create, mode=0o755
        )
        opened.append(tests_fd)
        evidence_root_fd = _open_child_directory(
            tests_fd,
            "_evidence",
            "evidence root",
            create=create,
            mode=0o755,
        )
        opened.append(evidence_root_fd)
        handle = EvidenceRootHandle(root, root_fd, tests_fd, evidence_root_fd)
        handle.revalidate()
        return handle
    except Exception:
        for descriptor in reversed(opened):
            os.close(descriptor)
        raise


def open_evidence_dir(
    project_root: Path,
    rid: str,
    *,
    create: bool = False,
    exclusive_run: bool = False,
) -> EvidenceDirHandle:
    """Open one canonical evidence directory with held no-follow descriptors."""
    if exclusive_run and not create:
        raise ValueError("exclusive_run=True requires create=True")
    safe_rid = validate_run_id(rid)
    try:
        root = Path(project_root).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"project_root is not a resolvable directory: {project_root}") from exc
    root_fd = _open_absolute_directory_no_follow(root, "project_root")
    opened = [root_fd]
    try:
        tests_fd = _open_child_directory(
            root_fd, "tests", "tests directory", create=create, mode=0o755
        )
        opened.append(tests_fd)
        evidence_root_fd = _open_child_directory(
            tests_fd,
            "_evidence",
            "evidence root",
            create=create,
            mode=0o755,
        )
        opened.append(evidence_root_fd)
        run_fd = _open_child_directory(
            evidence_root_fd,
            safe_rid,
            "run evidence directory",
            create=create,
            mode=0o700,
            exclusive=exclusive_run,
        )
        opened.append(run_fd)
        handle = EvidenceDirHandle(
            root, safe_rid, root_fd, tests_fd, evidence_root_fd, run_fd
        )
        handle.revalidate()
        bound_path = os.environ.get("PHASE2_EVIDENCE_DIR")
        if bound_path and Path(bound_path) == handle.path:
            actual = handle.subprocess_identity_env()
            for name in (
                "PHASE2_EVIDENCE_PROJECT_ID",
                "PHASE2_EVIDENCE_TESTS_ID",
                "PHASE2_EVIDENCE_ROOT_ID",
                "PHASE2_EVIDENCE_RUN_ID",
            ):
                expected = os.environ.get(name)
                if not expected or expected != actual[name]:
                    raise ValueError(
                        "canonical evidence identity differs from inherited "
                        f"binding: {name}"
                    )
        return handle
    except Exception:
        for descriptor in reversed(opened):
            os.close(descriptor)
        raise


def resolve_evidence_dir(
    project_root: Path,
    rid: str,
    *,
    create: bool = False,
) -> Path:
    """Resolve the canonical evidence directory without following components.

    ``tests``, ``tests/_evidence``, and the run directory are each checked with
    ``lstat``.  Missing components are created one at a time only for a new
    full pass; a resume always uses ``create=False`` and therefore cannot
    manufacture or follow replacement state.
    """
    with open_evidence_dir(project_root, rid, create=create) as handle:
        handle.revalidate()
        return handle.path


def revalidate_evidence_dir(path: Path) -> Path:
    """Revalidate a previously resolved canonical evidence path."""
    candidate = Path(path)
    if not candidate.is_absolute():
        raise ValueError(f"evidence directory must be absolute: {candidate}")
    if candidate.parent.name != "_evidence" or candidate.parent.parent.name != "tests":
        raise ValueError(f"evidence directory is not canonical: {candidate}")
    root = candidate.parent.parent.parent
    expected = resolve_evidence_dir(root, candidate.name, create=False)
    if candidate != expected:
        raise ValueError(f"evidence directory is not canonical: {candidate}")
    return expected


def run_id() -> str:
    """Timestamp + 6 random chars. Stable for a single /test invocation."""
    ts = datetime.now().strftime("%Y-%m-%dT%H%M")
    rand = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f"{ts}-{rand}"


def evidence_dir(project_root: Path, rid: str) -> Path:
    """Return (and create) {project_root}/tests/_evidence/{rid}/."""
    return resolve_evidence_dir(project_root, rid, create=True)


# ---------------------------------------------------------------------------
# JSON I/O
# ---------------------------------------------------------------------------

def _canonical_evidence_location(
    path: Path,
) -> tuple[Path, str, Path, Path] | None:
    """Return lexical canonical evidence binding without resolving a target."""
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    if ".." in candidate.parts:
        raise ValueError(f"evidence path contains a parent segment: {candidate}")
    for ancestor in candidate.parents:
        if ancestor.parent.name != "_evidence":
            continue
        if ancestor.parent.parent.name != "tests":
            continue
        rid = validate_run_id(ancestor.name)
        relative = candidate.relative_to(ancestor)
        if not relative.parts:
            raise ValueError(f"evidence operation requires a relative entry: {candidate}")
        project_root = ancestor.parent.parent.parent
        return project_root, rid, relative, ancestor
    return None


def write_json(path: Path, data: Any) -> None:
    path = Path(path)
    raw = json.dumps(data, indent=2, default=_json_default).encode("utf-8")
    location = _canonical_evidence_location(path)
    if location is not None:
        project_root, rid, relative, _ = location
        with open_evidence_dir(project_root, rid, create=False) as evidence:
            evidence.atomic_replace_bytes(
                relative,
                raw,
                label=f"evidence JSON {relative}",
                create_parents=True,
            )
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def read_json(path: Path) -> Any:
    path = Path(path)
    bound_root = os.environ.get("PHASE2_CLASSIFICATION_EVIDENCE_DIR")
    bound_hashes = {
        "plan.json": os.environ.get("PHASE2_PLAN_SHA256"),
        "level-contract.json": os.environ.get("PHASE2_LEVEL_CONTRACT_SHA256"),
    }
    expected = bound_hashes.get(path.name)
    location = _canonical_evidence_location(path)
    if location is not None:
        project_root, rid, relative, run_path = location
        if bound_root and expected and run_path != Path(bound_root):
            raise ValueError(f"bound classification JSON path is not canonical: {path}")
        with open_evidence_dir(project_root, rid, create=False) as evidence:
            raw = evidence.read_regular_bytes(
                relative, f"evidence JSON {relative}"
            )
    else:
        if bound_root and expected:
            raise ValueError(f"bound classification JSON path is not canonical: {path}")
        raw = path.read_bytes()
    if bound_root and expected:
        observed = hashlib.sha256(raw).hexdigest()
        if observed != expected:
            raise ValueError(f"bound classification JSON changed before gate use: {path.name}")
    return json.loads(raw)


def _json_default(o: Any) -> Any:
    if isinstance(o, Path):
        return str(o)
    if isinstance(o, datetime):
        return o.isoformat()
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Gate result schema
# ---------------------------------------------------------------------------

GATE_STATUSES = ("pass", "fail", "skip", "error")


def gate_result(
    gate: str,
    status: str,
    *,
    start_time: str,
    end_time: str,
    duration_s: float,
    summary: str,
    artifacts: Iterable[str] | None = None,
    failures: Iterable[dict] | None = None,
    skip_reason: str | None = None,
    tools: Iterable[dict] | None = None,
    extra: dict | None = None,
) -> dict:
    """
    Canonical gate-result schema. Every gate writes one of these to
    {evidence_dir}/{gate}/report.json so loop_controller can read it.
    """
    if status not in GATE_STATUSES:
        raise ValueError(f"status must be one of {GATE_STATUSES}, got {status!r}")
    out = {
        "gate": gate,
        "status": status,
        "start_time": start_time,
        "end_time": end_time,
        "duration_s": round(duration_s, 3),
        "summary": summary,
        "artifacts": [str(a) for a in (artifacts or [])],
        "failures": list(failures or []),
        "tools": list(tools or []),
    }
    if skip_reason:
        out["skip_reason"] = skip_reason
    if extra:
        out["extra"] = extra
    return out


def failure(
    *,
    name: str,
    detail: str,
    artifact: str | None = None,
    location: str | None = None,
    signature: str | None = None,
) -> dict:
    """Canonical failure record. Used inside gate_result.failures[]."""
    out = {"name": name, "detail": detail}
    if artifact:
        out["artifact"] = str(artifact)
    if location:
        out["location"] = location
    if signature:
        out["signature"] = signature
    return out


# ---------------------------------------------------------------------------
# Subprocess wrapper
# ---------------------------------------------------------------------------

def strip_js_comments(text: str) -> str:
    """Drop // and /* */ comments, leaving strings (and the // in URLs) alone."""
    out: list[str] = []
    i, n, quote = 0, len(text), ""
    while i < n:
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif ch == quote:
                quote = ""
        elif ch in "'\"`":
            quote = ch
            out.append(ch)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _descendants(root: int) -> list[int]:
    """Every live descendant of `root`, from `ps` (macOS and Linux)."""
    try:
        out = subprocess.run(
            ["ps", "-A", "-o", "pid=", "-o", "ppid="],
            capture_output=True, text=True, timeout=10,
        ).stdout
    except Exception:
        return []
    children: dict[int, list[int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, stack = [], [root]
    while stack:
        for child in children.get(stack.pop(), []):
            if child not in found:
                found.append(child)
                stack.append(child)
    return found


def run_subprocess(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 600,
    env: dict | None = None,
    kill_group: bool = False,
) -> tuple[int, str, str]:
    """
    Run a subprocess and capture stdout/stderr. Never raises — returns
    (returncode, stdout, stderr). Timeout yields (124, '', 'TIMEOUT after Ns').
    A FileNotFoundError (binary missing) yields (127, '', 'COMMAND NOT FOUND').

    `kill_group` starts the child in its own session and, on timeout, kills
    that whole process group, so a server it started (a Playwright webServer,
    a pytest fixture's app) isn't left running.
    """
    if kill_group:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd) if cwd else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                start_new_session=True,
            )
        except FileNotFoundError as e:
            return 127, "", f"COMMAND NOT FOUND: {e}"
        except Exception as e:  # pragma: no cover — last-resort guard
            return 1, "", f"SUBPROCESS ERROR: {type(e).__name__}: {e}"

        def kill_tree():
            # Playwright starts its webServer in a process group of its own,
            # so the group kill alone misses it: kill every descendant too,
            # found while the tree is still intact.
            tree = _descendants(proc.pid)
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            for pid in tree:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                pass

        try:
            out, err = proc.communicate(timeout=timeout)
            return proc.returncode, out or "", err or ""
        except subprocess.TimeoutExpired:
            kill_tree()
            return 124, "", f"TIMEOUT after {timeout}s"
        except BaseException:
            # Its own session means Ctrl-C to the controller never reaches it.
            kill_tree()
            raise
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"TIMEOUT after {timeout}s"
    except FileNotFoundError as e:
        return 127, "", f"COMMAND NOT FOUND: {e}"
    except Exception as e:  # pragma: no cover — last-resort guard
        return 1, "", f"SUBPROCESS ERROR: {type(e).__name__}: {e}"


def run_bound_classifier(
    evidence: EvidenceDirHandle,
    classifier_path: Path,
    project_root: Path,
    *,
    base: str | None = None,
    plan: Path | None = None,
    timeout: int = 60,
    subprocess_runner=None,
) -> tuple[int, str, str]:
    """Run classification in private staging, then fd-publish its three files.

    The classifier itself uses ordinary path writes. Giving it a private
    staging directory and copying only validated regular outputs through the
    held evidence handle prevents an ancestor swap from redirecting any
    canonical evidence write.
    """
    evidence.revalidate()
    with tempfile.TemporaryDirectory(prefix="phase2-classifier-") as staging_value:
        staging = Path(staging_value)
        command = [
            sys.executable,
            str(Path(classifier_path).resolve(strict=True)),
            "--project-root",
            str(Path(project_root).resolve(strict=True)),
            "--evidence-dir",
            str(staging),
        ]
        if base:
            command.extend(["--base", base])
        if plan is not None:
            command.extend(["--plan", str(Path(plan))])
        runner = subprocess_runner or run_subprocess
        code, stdout, stderr = runner(command, timeout=timeout)
        if code != 0:
            evidence.revalidate()
            return code, stdout, stderr
        outputs: dict[str, bytes] = {}
        for name in ("plan.json", "level-contract.json", "plan.md"):
            path = staging / name
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"classifier output is not a regular file: {name}")
            outputs[name] = path.read_bytes()
        for name in ("plan.json", "level-contract.json", "plan.md"):
            evidence.atomic_replace_bytes(
                name,
                outputs[name],
                label=f"classifier {name}",
            )
        evidence.revalidate()
        return code, stdout, stderr


def which(binary: str) -> str | None:
    """Locate a binary on PATH. Returns absolute path or None."""
    from shutil import which as _which
    return _which(binary)


# ---------------------------------------------------------------------------
# Stopwatch
# ---------------------------------------------------------------------------

class Stopwatch:
    """Context manager that records start/end ISO and duration_s."""

    def __init__(self) -> None:
        self.start_iso = ""
        self.end_iso = ""
        self.duration_s = 0.0
        self._t0 = 0.0

    def __enter__(self) -> "Stopwatch":
        self.start_iso = iso_now()
        self._t0 = time.monotonic()
        return self

    def __exit__(self, *exc) -> None:
        self.duration_s = time.monotonic() - self._t0
        self.end_iso = iso_now()


# ---------------------------------------------------------------------------
# Log capture
# ---------------------------------------------------------------------------

def write_logs(gate_dir: Path, stdout: str, stderr: str) -> None:
    gate_dir.mkdir(parents=True, exist_ok=True)
    (gate_dir / "stdout.log").write_text(stdout or "")
    (gate_dir / "stderr.log").write_text(stderr or "")


# ---------------------------------------------------------------------------
# Pretty signal for the controller
# ---------------------------------------------------------------------------

def short_status(status: str) -> str:
    return {"pass": "PASS", "fail": "FAIL", "skip": "SKIP", "error": "ERROR"}.get(status, status.upper())


# ---------------------------------------------------------------------------
# Signatures (Phase 2)
# ---------------------------------------------------------------------------

# Lazy import — keeps signature.py optional for callers that only need the
# Phase 1 helpers.

def compute_signature(gate: str, failure: dict, *, hints: dict | None = None) -> str:
    """Public entry. Gate runners call this on every failure record."""
    from signature import compute as _compute
    return _compute(gate, failure, hints or {})


def is_same_signature(a: str | None, b: str | None) -> bool:
    from signature import is_same as _is_same
    return _is_same(a, b)


def stamp_signatures(failures: list[dict], gate: str, hints: dict | None = None) -> None:
    """
    Mutate `failures` in place: move any existing `signature` (rule-code-ish
    string set by Phase 1 callers) to `rule_code`, then overwrite `signature`
    with the deterministic gate-level signature from signature.compute().

    Idempotent. Safe to call twice.
    """
    h = dict(hints or {})
    for f in failures:
        if "signature" in f and "rule_code" not in f:
            f["rule_code"] = f["signature"]
        f["signature"] = compute_signature(gate, f, hints=h)


# ---------------------------------------------------------------------------
# Fix request schema (Phase 2)
# ---------------------------------------------------------------------------

FIX_REQUEST_SCHEMA_VERSION = "1"


HUMAN_REVIEW_REQUEST_SCHEMA_VERSION = "1"


def human_review_request(
    *,
    gate: str,
    run_id: str,
    project_root: Path,
    evidence_dir: Path,
    attempt_n: int,
    failures: list[dict],
    diffs: list[dict] | None = None,
    question: str = "Intended change or regression?",
    accept_command: str | None = None,
    reject_command: str | None = None,
) -> dict:
    """
    Canonical human-review request — written to `{evidence_dir}/{gate}/human-review.json`
    when a gate (currently only `visual`) needs human confirmation rather than
    another auto-fix attempt. The controller exits 4 after writing this.

    `diffs` carries the side-by-side baseline/actual/diff paths so the
    orchestrator can render them inline in summary.md.
    """
    return {
        "version": HUMAN_REVIEW_REQUEST_SCHEMA_VERSION,
        "gate": gate,
        "run_id": run_id,
        "attempt_n": attempt_n,
        "project_root": str(project_root),
        "evidence_dir": str(evidence_dir),
        "question": question,
        "failures": list(failures or []),
        "diffs": list(diffs or []),
        "options": {
            "accept": accept_command or "",
            "reject_and_fix": reject_command or "",
        },
        "generated_at": iso_now(),
    }


def fix_request(
    *,
    gate: str,
    run_id: str,
    project_root: Path,
    evidence_dir: Path,
    attempt_n: int,
    failures: list[dict],
    change_class: str,
    files_changed: list[str],
    fix_prompt_template: str,
    previous_attempt_signatures: list[str] | None = None,
) -> dict:
    """
    Canonical fix-request schema. The controller writes this to
    `{evidence_dir}/{gate}/fix-request.json` and exits 3 when a gate
    fails and the loop expects Claude to spawn a fix sub-agent.
    """
    return {
        "version": FIX_REQUEST_SCHEMA_VERSION,
        "gate": gate,
        "run_id": run_id,
        "attempt_n": attempt_n,
        "project_root": str(project_root),
        "evidence_dir": str(evidence_dir),
        "change_class": change_class,
        "files_changed": list(files_changed or []),
        "failures": list(failures or []),
        "fix_prompt_template": fix_prompt_template,
        "previous_attempt_signatures": list(previous_attempt_signatures or []),
        "generated_at": iso_now(),
    }


if __name__ == "__main__":  # pragma: no cover — manual sanity
    rid = run_id()
    print(f"run_id: {rid}", file=sys.stderr)
    print(f"iso_now: {iso_now()}", file=sys.stderr)
    f = {"name": "ruff::E501", "detail": "Line too long", "location": "api.py:120:88"}
    print(f"sig: {compute_signature('static', f, hints={'tool': 'ruff'})}", file=sys.stderr)
