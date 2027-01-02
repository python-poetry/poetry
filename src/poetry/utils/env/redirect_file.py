from __future__ import annotations

import codecs
import os

from pathlib import Path

from poetry.utils.env.exceptions import EnvError


class InvalidRedirectFileError(EnvError):
    def __init__(self, path: Path, reason: str) -> None:
        super().__init__(f"{path} is not a valid redirect file: {reason}")
        self.reason = reason


class RedirectFile:
    """
    A file that contains the path to a virtual environment.

    See https://packaging.python.org/en/latest/specifications/virtual-environments/

    The content must only be treated as a path.
    It must never be interpolated into a shell command.
    """

    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    def exists(self) -> bool:
        return self._path.is_file()

    def read(self) -> Path:
        """
        Return the path the file points to. The path does not need to exist.

        :raises InvalidRedirectFileError: if the file cannot be read or is malformed
        """
        try:
            raw = self._path.read_bytes()
        except OSError as e:
            raise InvalidRedirectFileError(self._path, f"cannot be read ({e})") from e

        if raw.startswith(codecs.BOM_UTF8):
            raise InvalidRedirectFileError(self._path, "starts with a byte order mark")

        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError as e:
            raise InvalidRedirectFileError(self._path, "not encoded as UTF-8") from e

        if content.endswith("\r\n"):
            content = content[:-2]
        elif content.endswith("\n"):
            content = content[:-1]

        if not content:
            raise InvalidRedirectFileError(self._path, "empty")
        if "\n" in content or "\r" in content:
            raise InvalidRedirectFileError(self._path, "more than one line")
        if "\0" in content:
            raise InvalidRedirectFileError(self._path, "contains a null character")

        target = Path(content)
        if target.is_absolute():
            return target

        # Relative paths are relative to the physical location of the redirect file.
        # Do not resolve the last component because it may be a deliberate symlink.
        target = self._path.resolve().parent / target
        if target.name == "..":
            return target.resolve()
        return target.parent.resolve() / target.name

    def write(self, target: Path) -> None:
        """
        Let the file point to the given path. Do nothing if it already does.

        :raises OSError: if the file cannot be written
        :raises ValueError: if the path cannot be represented in a redirect file
        """
        line = str(target.absolute())
        if "\n" in line or "\r" in line:
            raise ValueError(f"{line!r} contains a line break")
        content = f"{line}\n".encode()

        if self._path.is_symlink():
            raise FileExistsError(f"{self._path} is a symbolic link")
        if self._path.is_dir():
            raise IsADirectoryError(f"{self._path} is a directory")
        if self._path.is_file() and self._path.read_bytes() == content:
            return

        # Replace the file atomically so that other tools never see a partial path.
        tmp_path = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        try:
            tmp_path.write_bytes(content)
            os.replace(tmp_path, self._path)
        finally:
            tmp_path.unlink(missing_ok=True)
