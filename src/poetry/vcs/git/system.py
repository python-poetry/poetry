from __future__ import annotations

import os
import subprocess

from typing import TYPE_CHECKING

from dulwich.client import find_git_command


if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any


class SystemGit:
    @classmethod
    def clone(cls, repository: str, dest: Path) -> None:
        cls._check_parameter(repository)

        # Submodules are not cloned here because the ones of the default branch
        # may differ from the ones of the revision that is checked out later.
        cls.run("clone", "--", repository, str(dest))

    @classmethod
    def checkout(cls, rev: str, target: Path | None = None) -> None:
        cls._check_parameter(rev)
        cls.run("checkout", rev, folder=target)

    @classmethod
    def update_submodules(cls, target: Path) -> None:
        """
        Clone the submodules recursively at the commits
        that are recorded in the checked out revision.
        """
        target = target.resolve()
        # Like "git clone --recurse-submodules": consider all submodules
        # but ignore the ones that are missing in .gitmodules instead of failing.
        cls.run("config", "submodule.active", ".", folder=target)
        cls.run(
            "submodule", "update", "--init", "--recursive", folder=target, cwd=target
        )

    @staticmethod
    def run(*args: Any, **kwargs: Any) -> None:
        folder = kwargs.pop("folder", None)
        cwd = kwargs.pop("cwd", None)
        if folder:
            args = (
                "--git-dir",
                (folder / ".git").as_posix(),
                "--work-tree",
                folder.as_posix(),
                *args,
            )

        git_command = find_git_command()
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"

        subprocess.run(
            git_command + list(args),
            capture_output=True,
            cwd=cwd,
            env=env,
            text=True,
            encoding="utf-8",
            check=True,
        )

    @staticmethod
    def _check_parameter(parameter: str) -> None:
        """
        Checks a git parameter to avoid unwanted code execution.
        """
        if parameter.strip().startswith("-"):
            raise RuntimeError(f"Invalid Git parameter: {parameter}")
