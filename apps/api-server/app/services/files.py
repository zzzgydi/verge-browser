from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timezone
import errno
import os
from pathlib import Path
import secrets
import stat as stat_module
from typing import NoReturn

from fastapi import HTTPException, UploadFile, status

from app.config import get_settings
from app.models.sandbox import SandboxRecord
from app.schemas.files import FileEntry
from app.utils.paths import safe_within_workspace, to_virtual_workspace_path


class FileService:
    max_read_text_bytes: int = 2 * 1024 * 1024

    def _resolve(self, sandbox: SandboxRecord, path: str) -> Path:
        try:
            return safe_within_workspace(sandbox.workspace_dir, path)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    def virtual_path(self, sandbox: SandboxRecord, path: str) -> str:
        target = self._resolve(sandbox, path)
        return to_virtual_workspace_path(sandbox.workspace_dir, target)

    def list(self, sandbox: SandboxRecord, path: str) -> list[FileEntry]:
        target = self._resolve(sandbox, path)
        if not target.exists():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="path not found")
        if not target.is_dir():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="path is not a directory")
        entries: list[FileEntry] = []
        for item in target.iterdir():
            try:
                virtual = to_virtual_workspace_path(sandbox.workspace_dir, item)
                st = item.stat()
            except (OSError, RuntimeError, ValueError):
                continue
            entries.append(
                FileEntry(
                    name=item.name,
                    path=virtual,
                    size=st.st_size,
                    is_dir=stat_module.S_ISDIR(st.st_mode),
                    modified_at=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
                )
            )
        entries.sort(key=lambda entry: (not entry.is_dir, entry.name))
        return entries

    def read_text(self, sandbox: SandboxRecord, path: str) -> str:
        target = self._resolve(sandbox, path)
        if not target.exists():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="file not found")
        if target.is_dir():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="path is a directory")
        if not target.is_file():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="path is not a regular file")
        with target.open("rb") as fh:
            raw = fh.read(self.max_read_text_bytes + 1)
        if len(raw) > self.max_read_text_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="file exceeds maximum text read size; use /files/download instead",
            )
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail="file is not valid UTF-8 text; use /files/download for binary files",
            ) from exc

    def _lexical_relative_path(self, sandbox: SandboxRecord, path: str) -> Path:
        root = sandbox.workspace_dir.resolve()
        raw = Path(path)
        if raw.is_absolute():
            parts = raw.parts
            if parts[:2] == ("/", "workspace"):
                raw = Path(*parts[2:]) if len(parts) > 2 else Path(".")
            else:
                try:
                    raw = raw.relative_to(sandbox.workspace_dir)
                except ValueError:
                    try:
                        raw = raw.relative_to(root)
                    except ValueError as exc:
                        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="path escapes workspace") from exc
        normalized: list[str] = []
        for part in raw.parts:
            if part in ("", "."):
                continue
            if part == "..":
                if not normalized:
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="path escapes workspace")
                normalized.pop()
            else:
                normalized.append(part)
        return Path(*normalized) if normalized else Path(".")

    def _raise_parent_open_error(self, parent_fd: int, part: str, exc: OSError) -> NoReturn:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR, getattr(errno, "EMLINK", -1)}:
            with suppress(OSError):
                st = os.lstat(part, dir_fd=parent_fd)
                if stat_module.S_ISLNK(st.st_mode):
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="path escapes workspace") from exc
            if exc.errno == errno.ELOOP:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="path escapes workspace") from exc
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="parent path is not a directory") from exc
        raise exc

    def _open_parent_dir_fd(self, workspace_root: Path, rel_parent: Path, *, create: bool = True) -> int:
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
        step_flags = dir_flags | getattr(os, "O_NOFOLLOW", 0)
        current_fd = os.open(workspace_root, dir_flags)
        try:
            for part in rel_parent.parts:
                if part in ("", "."):
                    continue
                if part == "..":
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="path escapes workspace")
                try:
                    next_fd = os.open(part, step_flags, dir_fd=current_fd)
                except FileNotFoundError:
                    if not create:
                        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="path not found") from None
                    try:
                        os.mkdir(part, 0o755, dir_fd=current_fd)
                    except FileExistsError:
                        pass
                    try:
                        next_fd = os.open(part, step_flags, dir_fd=current_fd)
                    except OSError as exc:
                        self._raise_parent_open_error(current_fd, part, exc)
                except OSError as exc:
                    self._raise_parent_open_error(current_fd, part, exc)
                os.close(current_fd)
                current_fd = next_fd
            return current_fd
        except BaseException:
            os.close(current_fd)
            raise

    def _validate_target_in_dir(self, dir_fd: int, name: str, *, overwrite: bool) -> None:
        try:
            st = os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            return
        if stat_module.S_ISLNK(st.st_mode):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="cannot write through symlink")
        if stat_module.S_ISDIR(st.st_mode):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="cannot write to a directory")
        if not stat_module.S_ISREG(st.st_mode):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="target is not a regular file")
        if not overwrite:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="file exists")

    def _create_temp_in_dir(self, dir_fd: int, name: str) -> tuple[str, int]:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        for _ in range(16):
            tmp_name = f".{name}.{secrets.token_hex(8)}.tmp"
            try:
                tmp_fd = os.open(tmp_name, flags, 0o644, dir_fd=dir_fd)
                return tmp_name, tmp_fd
            except FileExistsError:
                continue
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="failed to allocate temporary file")

    def write_text(self, sandbox: SandboxRecord, path: str, content: str, overwrite: bool) -> Path:
        root = sandbox.workspace_dir.resolve()
        rel = self._lexical_relative_path(sandbox, path)
        if rel == Path(".") or not rel.name:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="cannot write to a directory")
        dir_fd = self._open_parent_dir_fd(root, rel.parent, create=True)
        tmp_name: str | None = None
        try:
            self._validate_target_in_dir(dir_fd, rel.name, overwrite=overwrite)
            tmp_name, tmp_fd = self._create_temp_in_dir(dir_fd, rel.name)
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            self._validate_target_in_dir(dir_fd, rel.name, overwrite=overwrite)
            os.replace(tmp_name, rel.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            tmp_name = None
        finally:
            if tmp_name is not None:
                with suppress(OSError):
                    os.unlink(tmp_name, dir_fd=dir_fd)
            os.close(dir_fd)
        return root / rel

    async def upload(self, sandbox: SandboxRecord, upload: UploadFile) -> Path:
        settings = get_settings()
        raw_name = upload.filename or "upload.bin"
        name = Path(raw_name).name
        if not name or name in {".", ".."}:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid upload filename")
        root = sandbox.workspace_dir.resolve()
        rel = self._lexical_relative_path(sandbox, str(sandbox.uploads_dir / name))
        if rel == Path(".") or not rel.name:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="cannot write to a directory")
        dir_fd = self._open_parent_dir_fd(root, rel.parent, create=True)
        tmp_name: str | None = None
        try:
            self._validate_target_in_dir(dir_fd, rel.name, overwrite=True)
            tmp_name, tmp_fd = self._create_temp_in_dir(dir_fd, rel.name)
            size = 0
            with os.fdopen(tmp_fd, "wb") as fh:
                while chunk := await upload.read(1024 * 1024):
                    size += len(chunk)
                    if size > settings.file_upload_limit_bytes:
                        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="upload too large")
                    fh.write(chunk)
            self._validate_target_in_dir(dir_fd, rel.name, overwrite=True)
            os.replace(tmp_name, rel.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            tmp_name = None
        finally:
            if tmp_name is not None:
                with suppress(OSError):
                    os.unlink(tmp_name, dir_fd=dir_fd)
            os.close(dir_fd)
        return root / rel

    def delete(self, sandbox: SandboxRecord, path: str) -> None:
        target = self._resolve(sandbox, path)
        if target == sandbox.workspace_dir.resolve():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="cannot delete workspace root")
        if not target.exists():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="path not found")
        if target.is_dir():
            try:
                target.rmdir()
            except OSError as exc:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="directory is not empty") from exc
        else:
            target.unlink()

    def resolve_file(self, sandbox: SandboxRecord, path: str) -> Path:
        target = self._resolve(sandbox, path)
        if not target.exists():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="file not found")
        if not target.is_file():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="path is not a file")
        return target


file_service = FileService()
