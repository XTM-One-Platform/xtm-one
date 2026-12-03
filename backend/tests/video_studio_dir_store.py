"""An object store kept in a directory: what ``render_segments`` stores beside a render, shared by processes.

The SIGKILL tests of issue #3452 run a render in a process of its own and kill it: what that process stored must be
there for the next attempt, in another process with another working directory, as the object store is there for the
next worker after a pod is killed. Each object is written whole under a temporary name, then renamed: an upload a kill
cut leaves nothing, as a multipart upload not completed does.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from app.services.file_storage import FileNotFoundInStorageError

_WRITING = ".writing"


class DirStore:
    """The few calls of ``file_storage`` the render's segments and check places make, over *root*."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, name: str) -> Path:
        return self.root.joinpath(*name.replace("//", "/").lstrip("/").split("/"))

    def names(self) -> list[str]:
        return sorted(
            path.relative_to(self.root).as_posix()
            for path in self.root.rglob("*")
            if path.is_file() and not path.name.endswith(_WRITING)
        )

    async def upload_path(self, path: str, object_name: str, content_type: str | None = None) -> str:
        target = self._path(object_name)
        target.parent.mkdir(parents=True, exist_ok=True)
        writing = target.with_name(target.name + _WRITING)
        shutil.copyfile(path, writing)
        os.replace(writing, target)
        return object_name

    async def download_to_path(self, object_name: str, path: str, *, missing_ok: bool = False) -> None:
        source = self._path(object_name)
        if not source.is_file():
            raise FileNotFoundInStorageError(object_name)
        shutil.copyfile(source, path)

    async def download(self, object_name: str) -> bytes:
        source = self._path(object_name)
        if not source.is_file():
            raise FileNotFoundInStorageError(object_name)
        return source.read_bytes()

    async def list_object_names(self, prefix: str, *, recursive: bool = True) -> list[str]:
        under = [name for name in self.names() if name.startswith(prefix)]
        if recursive:
            return under
        level: list[str] = []
        for name in under:
            head, slash, _rest = name[len(prefix) :].partition("/")
            entry = prefix + head + slash
            if entry not in level:
                level.append(entry)
        return level

    async def delete(self, object_name: str) -> None:
        self._path(object_name).unlink(missing_ok=True)


def install(root: str | os.PathLike[str]) -> DirStore:
    """Make a :class:`DirStore` over *root* the process's ``file_storage``: a child process's whole life."""
    from app.services import file_storage as module

    store = DirStore(root)
    module.file_storage = store  # type: ignore[assignment]
    return store
