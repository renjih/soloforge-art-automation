"""Concurrency-safe exclusive empty-directory claiming and no-follow file writes.

Used by multi-file directory exporters (delivery, blind review packet export,
and offline demo) to prevent two concurrent processes from racing on the same
empty directory, overwriting external files, following symlinks, or deleting
files they did not create.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from sfart.errors import StateError, ValidationError

_HAS_POSIX_DIR_LOCK = (
    fcntl is not None
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and os.open in os.supports_dir_fd
    and os.mkdir in os.supports_dir_fd
    and os.listdir in os.supports_fd
)

_FALLBACK_LOCK_NAME = ".sfart-exclusive-claim.lock"


def _validate_single_name(name: str, label: str) -> str:
    if not name or "/" in name or "\\" in name or name in (".", "..") or Path(name).name != name:
        raise ValidationError("invalid_output_filename", f"Invalid {label} entry name: {name!r}")
    return name


class ExclusiveEmptyDirClaim:
    """Context manager holding an exclusive lock on a newly-created or empty directory.

    Guarantees on POSIX:
    - Refuses symlinks (target directory itself, subdirectories, and files) via lstat + O_NOFOLLOW.
    - Refuses existing non-directories and existing non-empty directories without mutating them.
    - Atomically creates target_dir if absent, opens a pinned dir_fd (O_DIRECTORY | O_NOFOLLOW),
      acquires non-blocking exclusive flock(LOCK_EX | LOCK_NB), verifies fstat(dir_fd) == lstat(path)
      and st_nlink >= 2, and verifies emptiness while holding the lock.
    - Writes all subdirectories via mkdir(dir_fd=...) and all files via O_CREAT | O_EXCL | O_NOFOLLOW
      relative to the pinned dir_fd so external files are never overwritten and symlinks never followed.
    - On uncommitted error exit, unlinks ONLY files whose (st_dev, st_ino) match files created by
      this claim and rmdir()s ONLY empty directories created by this claim (never rmtree, never
      deletes external files). Preserves retry capability after clean failure.
    """

    def __init__(
        self,
        target_dir: Path,
        *,
        label: str = "output directory",
        not_dir_code: str = "output_path_not_dir",
        not_empty_code: str = "output_dir_not_empty",
        busy_code: str = "output_dir_busy",
        symlink_code: str = "output_is_symlink",
    ) -> None:
        self.target_dir = Path(target_dir)
        self.label = label
        self.not_dir_code = not_dir_code
        self.not_empty_code = not_empty_code
        self.busy_code = busy_code
        self.symlink_code = symlink_code

        self._dir_fd: int | None = None
        self._dir_dev_ino: tuple[int, int] | None = None
        self._fallback_lock_path: Path | None = None
        self._created_target: bool = False
        self._created_parents: list[Path] = []
        self._open_sub_fds: dict[str, int] = {}
        self._created_files: list[tuple[int | None, Path, str, tuple[int, int] | None]] = []
        self._created_subdirs: list[tuple[int | None, Path, str, tuple[int, int] | None]] = []
        self._committed: bool = False
        self._active: bool = False

    def __enter__(self) -> ExclusiveEmptyDirClaim:
        if _HAS_POSIX_DIR_LOCK:
            self._acquire_posix()
        else:  # pragma: no cover - non-POSIX fallback
            self._acquire_fallback()
        self._active = True
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if not self._active:
            return
        try:
            if self._committed and exc_type is None:
                self._release_committed()
            else:
                self._rollback_and_release()
        finally:
            self._active = False

    def commit(self) -> None:
        """Mark all written outputs as finalized so __exit__ preserves them."""
        self._committed = True

    def _ensure_parents(self) -> None:
        """Create missing parent directories without following newly created symlinks."""
        missing: list[Path] = []
        cur = self.target_dir.parent
        while True:
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                parent = cur.parent
                if parent == cur:
                    break
                missing.append(cur)
                cur = parent
                continue
            if stat.S_ISLNK(st.st_mode):
                # Allow pre-existing OS symlinks like /tmp -> /private/tmp only if they point to a dir;
                # reject symlinks pointing to non-directories or broken symlinks.
                if not cur.is_dir():
                    raise ValidationError(
                        self.not_dir_code,
                        f"Parent path for {self.label} is not a valid directory: {cur.name}",
                    )
                break
            if not stat.S_ISDIR(st.st_mode):
                raise ValidationError(
                    self.not_dir_code,
                    f"Parent path for {self.label} is not a directory: {cur.name}",
                )
            break

        for anc in reversed(missing):
            try:
                os.mkdir(anc, 0o755)
                self._created_parents.append(anc)
            except FileExistsError:
                try:
                    st = os.lstat(anc)
                except OSError as exc:
                    raise ValidationError(
                        self.not_dir_code,
                        f"Parent path for {self.label} could not be verified: {anc.name}",
                    ) from exc
                if not stat.S_ISDIR(st.st_mode):
                    raise ValidationError(
                        self.not_dir_code,
                        f"Parent path for {self.label} is not a directory: {anc.name}",
                    )
            except OSError as exc:
                self._cleanup_created_parents_if_empty()
                raise ValidationError(
                    self.not_dir_code,
                    f"Unable to create parent directory for {self.label}: {exc.strerror or type(exc).__name__}",
                ) from exc

    def _cleanup_created_parents_if_empty(self) -> None:
        for anc in reversed(self._created_parents):
            try:
                os.rmdir(anc)
            except OSError:
                pass
        self._created_parents.clear()

    def _acquire_posix(self) -> None:
        target_str = os.fspath(self.target_dir)
        try:
            st = os.lstat(target_str)
        except FileNotFoundError:
            self._ensure_parents()
            try:
                os.mkdir(target_str, 0o755)
                self._created_target = True
            except FileExistsError:
                self._created_target = False
                try:
                    st = os.lstat(target_str)
                except FileNotFoundError as exc:
                    self._cleanup_created_parents_if_empty()
                    raise StateError(
                        self.busy_code,
                        f"Target {self.label} '{self.target_dir.name}' changed concurrently; retry.",
                    ) from exc
                if stat.S_ISLNK(st.st_mode):
                    self._cleanup_created_parents_if_empty()
                    raise ValidationError(
                        self.symlink_code,
                        f"Refusing to write into symlink {self.label}: {self.target_dir.name}",
                    )
                if not stat.S_ISDIR(st.st_mode):
                    self._cleanup_created_parents_if_empty()
                    raise ValidationError(
                        self.not_dir_code,
                        f"Expected {self.label} to be a directory, got existing file: {self.target_dir.name}",
                    )
            except OSError as exc:
                self._cleanup_created_parents_if_empty()
                raise ValidationError(
                    self.not_dir_code,
                    f"Unable to create {self.label} '{self.target_dir.name}': {exc.strerror or type(exc).__name__}",
                ) from exc
        except OSError as exc:
            raise ValidationError(
                self.not_dir_code,
                f"Unable to inspect {self.label} '{self.target_dir.name}': {exc.strerror or type(exc).__name__}",
            ) from exc
        else:
            if stat.S_ISLNK(st.st_mode):
                raise ValidationError(
                    self.symlink_code,
                    f"Refusing to write into symlink {self.label}: {self.target_dir.name}",
                )
            if not stat.S_ISDIR(st.st_mode):
                raise ValidationError(
                    self.not_dir_code,
                    f"Expected {self.label} to be a directory, got existing file: {self.target_dir.name}",
                )
            self._created_target = False

        open_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            fd = os.open(target_str, open_flags)
        except OSError as exc:
            # Only clean up if we never acquired lock; do NOT rmdir a racing directory.
            self._created_target = False
            self._cleanup_created_parents_if_empty()
            if exc.errno == errno.ELOOP:
                raise ValidationError(
                    self.symlink_code,
                    f"Refusing to write into symlink {self.label}: {self.target_dir.name}",
                ) from exc
            if exc.errno == errno.ENOTDIR:
                raise ValidationError(
                    self.not_dir_code,
                    f"Expected {self.label} to be a directory, got non-directory: {self.target_dir.name}",
                ) from exc
            if exc.errno == errno.ENOENT:
                raise StateError(
                    self.busy_code,
                    f"Target {self.label} '{self.target_dir.name}' was removed concurrently; retry.",
                ) from exc
            raise ValidationError(
                self.not_dir_code,
                f"Unable to open {self.label} '{self.target_dir.name}': {exc.strerror or type(exc).__name__}",
            ) from exc

        try:
            assert fcntl is not None
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            # Another process holds the exclusive lock on this directory; never remove it.
            self._created_target = False
            self._cleanup_created_parents_if_empty()
            raise StateError(
                self.busy_code,
                (
                    f"Another process is currently writing to {self.label} '{self.target_dir.name}'. "
                    "Refusing concurrent write; choose a new empty directory or retry."
                ),
            ) from exc
        except OSError as exc:
            os.close(fd)
            self._created_target = False
            self._cleanup_created_parents_if_empty()
            raise ValidationError(
                self.not_dir_code,
                f"Unable to lock {self.label} '{self.target_dir.name}': {exc.strerror or type(exc).__name__}",
            ) from exc

        self._dir_fd = fd
        try:
            fd_stat = os.fstat(fd)
            try:
                path_stat = os.lstat(target_str)
            except FileNotFoundError as exc:
                raise StateError(
                    self.busy_code,
                    f"Target {self.label} '{self.target_dir.name}' was removed during lock acquisition; retry.",
                ) from exc
            if stat.S_ISLNK(path_stat.st_mode):
                raise ValidationError(
                    self.symlink_code,
                    f"Refusing to write into symlink {self.label}: {self.target_dir.name}",
                )
            if (
                (fd_stat.st_dev, fd_stat.st_ino) != (path_stat.st_dev, path_stat.st_ino)
                or fd_stat.st_nlink < 2
            ):
                raise StateError(
                    self.busy_code,
                    f"Target {self.label} '{self.target_dir.name}' changed concurrently during lock acquisition; retry.",
                )
            self._dir_dev_ino = (fd_stat.st_dev, fd_stat.st_ino)

            entries = os.listdir(fd)
            if entries:
                raise ValidationError(
                    self.not_empty_code,
                    (
                        f"Refusing to write into non-empty {self.label}: '{self.target_dir.name}'. "
                        "Existing files are never deleted or overwritten; choose a new or empty directory."
                    ),
                    {"existing_count": len(entries)},
                )
        except Exception:
            # Never remove a directory that turned out to be non-empty or replaced!
            self._created_target = False
            self._release_posix_fds()
            self._cleanup_created_parents_if_empty()
            raise

    def _acquire_fallback(self) -> None:  # pragma: no cover - non-POSIX fallback
        if self.target_dir.is_symlink():
            raise ValidationError(
                self.symlink_code,
                f"Refusing to write into symlink {self.label}: {self.target_dir.name}",
            )
        if self.target_dir.exists():
            if not self.target_dir.is_dir():
                raise ValidationError(
                    self.not_dir_code,
                    f"Expected {self.label} to be a directory, got existing file: {self.target_dir.name}",
                )
            existing = list(self.target_dir.iterdir())
            if existing:
                raise ValidationError(
                    self.not_empty_code,
                    f"Refusing to write into non-empty {self.label}: '{self.target_dir.name}'.",
                    {"existing_count": len(existing)},
                )
            self._created_target = False
        else:
            self._ensure_parents()
            try:
                os.mkdir(self.target_dir)
                self._created_target = True
            except FileExistsError:
                self._created_target = False
                if self.target_dir.is_symlink():
                    raise ValidationError(
                        self.symlink_code,
                        f"Refusing to write into symlink {self.label}: {self.target_dir.name}",
                    )
                if not self.target_dir.is_dir():
                    raise ValidationError(
                        self.not_dir_code,
                        f"Expected {self.label} to be a directory, got existing file: {self.target_dir.name}",
                    )

        lock_path = self.target_dir / _FALLBACK_LOCK_NAME
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        try:
            lfd = os.open(os.fspath(lock_path), flags, 0o600)
        except FileExistsError as exc:
            self._created_target = False
            raise StateError(
                self.busy_code,
                f"Another process is currently writing to {self.label} '{self.target_dir.name}'.",
            ) from exc
        os.close(lfd)
        self._fallback_lock_path = lock_path
        other_entries = [p.name for p in self.target_dir.iterdir() if p.name != _FALLBACK_LOCK_NAME]
        if other_entries:
            lock_path.unlink(missing_ok=True)
            self._fallback_lock_path = None
            self._created_target = False
            raise ValidationError(
                self.not_empty_code,
                f"Refusing to write into non-empty {self.label}: '{self.target_dir.name}'.",
                {"existing_count": len(other_entries)},
            )

    def verify_path_unchanged(self) -> None:
        """Confirm target_dir still resolves to the exact locked directory inode (no symlink swap)."""
        if _HAS_POSIX_DIR_LOCK:
            assert self._dir_fd is not None and self._dir_dev_ino is not None
            try:
                path_stat = os.lstat(os.fspath(self.target_dir))
            except FileNotFoundError as exc:
                raise StateError(
                    self.busy_code,
                    f"Target {self.label} '{self.target_dir.name}' disappeared while writing.",
                ) from exc
            if stat.S_ISLNK(path_stat.st_mode):
                raise ValidationError(
                    self.symlink_code,
                    f"Target {self.label} '{self.target_dir.name}' was replaced by a symlink.",
                )
            if (path_stat.st_dev, path_stat.st_ino) != self._dir_dev_ino:
                raise StateError(
                    self.busy_code,
                    f"Target {self.label} '{self.target_dir.name}' was replaced concurrently.",
                )
        else:  # pragma: no cover
            if self.target_dir.is_symlink() or not self.target_dir.is_dir():
                raise StateError(
                    self.busy_code,
                    f"Target {self.label} '{self.target_dir.name}' changed unexpectedly.",
                )

    def verify_still_empty(self) -> None:
        """Re-verify the locked directory is still completely empty right before writing outputs."""
        self.verify_path_unchanged()
        if _HAS_POSIX_DIR_LOCK:
            assert self._dir_fd is not None
            entries = os.listdir(self._dir_fd)
            if entries:
                raise ValidationError(
                    self.not_empty_code,
                    (
                        f"Refusing to write into {self.label} '{self.target_dir.name}': "
                        "external file(s) appeared while preparing export."
                    ),
                    {"existing_count": len(entries)},
                )
        else:  # pragma: no cover
            entries = [p.name for p in self.target_dir.iterdir() if p.name != _FALLBACK_LOCK_NAME]
            if entries:
                raise ValidationError(
                    self.not_empty_code,
                    f"Refusing to write into non-empty {self.label}: '{self.target_dir.name}'.",
                    {"existing_count": len(entries)},
                )

    def create_subdir(self, name: str) -> Path:
        """Exclusively create an immediate child directory and pin its O_NOFOLLOW descriptor."""
        clean_name = _validate_single_name(name, self.label)
        self.verify_path_unchanged()
        sub_path = self.target_dir / clean_name

        if _HAS_POSIX_DIR_LOCK:
            assert self._dir_fd is not None
            if clean_name in self._open_sub_fds:
                raise ValidationError(
                    self.not_empty_code,
                    f"Subdirectory '{clean_name}' already created in {self.label}.",
                )
            try:
                os.mkdir(clean_name, 0o755, dir_fd=self._dir_fd)
            except FileExistsError as exc:
                raise ValidationError(
                    self.not_empty_code,
                    f"Refusing to reuse existing subdirectory '{clean_name}' in {self.label}.",
                ) from exc
            except OSError as exc:
                raise ValidationError(
                    self.not_dir_code,
                    f"Unable to create subdirectory '{clean_name}' in {self.label}: {exc.strerror or type(exc).__name__}",
                ) from exc
            try:
                sub_fd = os.open(
                    clean_name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=self._dir_fd,
                )
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ValidationError(
                        self.symlink_code,
                        f"Refusing to follow symlink subdirectory '{clean_name}' in {self.label}.",
                    ) from exc
                raise ValidationError(
                    self.not_dir_code,
                    f"Unable to open subdirectory '{clean_name}' in {self.label}: {exc.strerror or type(exc).__name__}",
                ) from exc
            sub_stat = os.fstat(sub_fd)
            self._open_sub_fds[clean_name] = sub_fd
            self._created_subdirs.append(
                (self._dir_fd, sub_path, clean_name, (sub_stat.st_dev, sub_stat.st_ino))
            )
            return sub_path
        else:  # pragma: no cover
            try:
                os.mkdir(sub_path, 0o755)
            except FileExistsError as exc:
                raise ValidationError(
                    self.not_empty_code,
                    f"Refusing to reuse existing subdirectory '{clean_name}' in {self.label}.",
                ) from exc
            self._created_subdirs.append((None, sub_path, clean_name, None))
            return sub_path

    def write_bytes_exclusive(
        self,
        filename: str,
        data: bytes,
        *,
        subdir: str | None = None,
    ) -> Path:
        """Create and write a brand-new file exclusively (O_CREAT | O_EXCL | O_NOFOLLOW)."""
        clean_name = _validate_single_name(filename, self.label)
        self.verify_path_unchanged()

        if _HAS_POSIX_DIR_LOCK:
            assert self._dir_fd is not None
            if subdir is not None:
                clean_sub = _validate_single_name(subdir, self.label)
                if clean_sub not in self._open_sub_fds:
                    raise ValidationError(
                        self.not_dir_code,
                        f"Subdirectory '{clean_sub}' has not been created in {self.label}.",
                    )
                parent_fd = self._open_sub_fds[clean_sub]
                full_path = self.target_dir / clean_sub / clean_name
            else:
                parent_fd = self._dir_fd
                full_path = self.target_dir / clean_name

            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            try:
                file_fd = os.open(clean_name, flags, 0o644, dir_fd=parent_fd)
            except FileExistsError as exc:
                raise ValidationError(
                    self.not_empty_code,
                    f"Refusing to overwrite existing file '{clean_name}' in {self.label}.",
                ) from exc
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ValidationError(
                        self.symlink_code,
                        f"Refusing to write through symlink '{clean_name}' in {self.label}.",
                    ) from exc
                raise ValidationError(
                    "output_write_failed",
                    f"Unable to create file '{clean_name}' in {self.label}: {exc.strerror or type(exc).__name__}",
                ) from exc

            fst = os.fstat(file_fd)
            self._created_files.append(
                (parent_fd, full_path, clean_name, (fst.st_dev, fst.st_ino))
            )
            with os.fdopen(file_fd, "wb") as handle:
                handle.write(data)
            return full_path
        else:  # pragma: no cover
            full_path = (self.target_dir / subdir / clean_name) if subdir else (self.target_dir / clean_name)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            try:
                file_fd = os.open(os.fspath(full_path), flags, 0o644)
            except FileExistsError as exc:
                raise ValidationError(
                    self.not_empty_code,
                    f"Refusing to overwrite existing file '{clean_name}' in {self.label}.",
                ) from exc
            self._created_files.append((None, full_path, clean_name, None))
            with os.fdopen(file_fd, "wb") as handle:
                handle.write(data)
            return full_path

    def write_text_exclusive(
        self,
        filename: str,
        text: str,
        *,
        subdir: str | None = None,
    ) -> Path:
        """Create and write a UTF-8 text file exclusively (O_CREAT | O_EXCL | O_NOFOLLOW)."""
        return self.write_bytes_exclusive(filename, text.encode("utf-8"), subdir=subdir)

    def read_bytes_nofollow(self, filename: str, *, subdir: str | None = None) -> bytes:
        """Read back a file written inside this claim without following symlinks."""
        clean_name = _validate_single_name(filename, self.label)
        self.verify_path_unchanged()
        if _HAS_POSIX_DIR_LOCK:
            assert self._dir_fd is not None
            parent_fd = self._open_sub_fds[subdir] if subdir is not None else self._dir_fd
            file_fd = os.open(clean_name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
            with os.fdopen(file_fd, "rb") as handle:
                return handle.read()
        else:  # pragma: no cover
            full_path = (self.target_dir / subdir / clean_name) if subdir else (self.target_dir / clean_name)
            return full_path.read_bytes()

    def _release_posix_fds(self) -> None:
        for sub_fd in list(self._open_sub_fds.values()):
            try:
                os.close(sub_fd)
            except OSError:
                pass
        self._open_sub_fds.clear()

        if self._dir_fd is not None:
            fd = self._dir_fd
            self._dir_fd = None
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def _release_committed(self) -> None:
        if _HAS_POSIX_DIR_LOCK:
            self._release_posix_fds()
        else:  # pragma: no cover
            if self._fallback_lock_path is not None:
                self._fallback_lock_path.unlink(missing_ok=True)
                self._fallback_lock_path = None

    def _rollback_and_release(self) -> None:
        if _HAS_POSIX_DIR_LOCK:
            # Remove ONLY files whose (st_dev, st_ino) match files created by this claim.
            for parent_fd, _full_path, filename, expected_dev_ino in reversed(self._created_files):
                if parent_fd is None or expected_dev_ino is None:
                    continue
                try:
                    st = os.lstat(filename, dir_fd=parent_fd)
                except OSError:
                    continue
                if not stat.S_ISLNK(st.st_mode) and (st.st_dev, st.st_ino) == expected_dev_ino:
                    try:
                        os.unlink(filename, dir_fd=parent_fd)
                    except OSError:
                        pass

            # Close child dir fds before rmdir()ing empty child dirs created by us.
            for sub_fd in list(self._open_sub_fds.values()):
                try:
                    os.close(sub_fd)
                except OSError:
                    pass
            self._open_sub_fds.clear()

            for parent_fd, _sub_path, sub_name, expected_dev_ino in reversed(self._created_subdirs):
                if parent_fd is None or expected_dev_ino is None:
                    continue
                try:
                    st = os.lstat(sub_name, dir_fd=parent_fd)
                except OSError:
                    continue
                if stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == expected_dev_ino:
                    try:
                        os.rmdir(sub_name, dir_fd=parent_fd)
                    except OSError:
                        # Non-empty (e.g. external file placed inside) -> never delete!
                        pass

            # Only remove target_dir if WE created it, it still matches our inode, and it is completely empty.
            if self._created_target and self._dir_fd is not None and self._dir_dev_ino is not None:
                try:
                    if not os.listdir(self._dir_fd):
                        path_stat = os.lstat(os.fspath(self.target_dir))
                        if (
                            not stat.S_ISLNK(path_stat.st_mode)
                            and (path_stat.st_dev, path_stat.st_ino) == self._dir_dev_ino
                        ):
                            os.rmdir(os.fspath(self.target_dir))
                except OSError:
                    pass

            self._release_posix_fds()
            self._cleanup_created_parents_if_empty()
        else:  # pragma: no cover
            for _parent_fd, full_path, _filename, _dev_ino in reversed(self._created_files):
                try:
                    if not full_path.is_symlink():
                        full_path.unlink(missing_ok=True)
                except OSError:
                    pass
            for _parent_fd, sub_path, _sub_name, _dev_ino in reversed(self._created_subdirs):
                try:
                    os.rmdir(sub_path)
                except OSError:
                    pass
            if self._fallback_lock_path is not None:
                self._fallback_lock_path.unlink(missing_ok=True)
                self._fallback_lock_path = None
            if self._created_target:
                try:
                    os.rmdir(self.target_dir)
                except OSError:
                    pass
            self._cleanup_created_parents_if_empty()
