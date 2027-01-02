from __future__ import annotations

from typing import TYPE_CHECKING
from typing import ClassVar

from cleo.helpers import option

from poetry.console.commands.command import Command


if TYPE_CHECKING:
    from cleo.io.inputs.option import Option


class EnvListCommand(Command):
    name = "env list"
    description = "Lists all virtualenvs associated with the current project."

    options: ClassVar[list[Option]] = [
        option("full-path", None, "Output the full paths of the virtualenvs.")
    ]

    def handle(self) -> int:
        from poetry.utils.env import EnvManager

        manager = EnvManager(self.poetry, io=self.io)
        current_env = manager.get()

        venvs = manager.list()
        # not part of manager.list() because it is not managed by Poetry
        if not manager.in_project_venv_exists() and (
            foreign_venv := manager.get_foreign_venv()
        ):
            venvs.insert(0, foreign_venv)

        for venv in venvs:
            name = venv.path.name
            if self.option("full-path"):
                name = str(venv.path)

            if venv == current_env:
                self.line(f"<info>{name} (Activated)</info>")

                continue

            self.line(name)

        return 0
