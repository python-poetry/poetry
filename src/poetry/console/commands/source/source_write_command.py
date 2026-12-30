from __future__ import annotations

from abc import ABC
from abc import abstractmethod
from pathlib import Path

from poetry.console.commands.command import Command


class SourceWriteCommand(Command, ABC):
    def handle(self) -> int:
        from filelock import FileLock

        from poetry.utils.env import EnvManager

        # Use the project path so unrelated projects can update independently.
        project = EnvManager.generate_env_name(
            "source", str(self.poetry.file.path.parent)
        )
        cache_dir = Path(self.poetry.config.get("cache-dir")).expanduser()
        with FileLock(cache_dir / "locks" / f"{project}.lock"):
            # Another command may have saved the file since Poetry loaded it.
            self.poetry.pyproject.reload()
            return self.update_sources()

    @abstractmethod
    def update_sources(self) -> int: ...
