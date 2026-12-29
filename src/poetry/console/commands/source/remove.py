from __future__ import annotations

from typing import TYPE_CHECKING
from typing import ClassVar

from cleo.helpers import argument
from tomlrt import AoT

from poetry.console.commands.source.source_write_command import SourceWriteCommand


if TYPE_CHECKING:
    from cleo.io.inputs.argument import Argument


class SourceRemoveCommand(SourceWriteCommand):
    name = "source remove"
    description = "Remove source configured for the project."

    arguments: ClassVar[list[Argument]] = [
        argument(
            "name",
            "Source repository name.",
        ),
    ]

    def update_sources(self) -> int:
        from poetry.exceptions import PoetryError
        from poetry.factory import Factory

        name = self.argument("name")
        lower_name = name.lower()

        sources = AoT([])
        removed = None

        for source in self.poetry.get_sources():
            if source.name.lower() == lower_name:
                removed = source
                continue
            sources.append(source.to_toml_table())

        if removed is None:
            self.line_error(
                f"<error>Source with name <c1>{name}</c1> was not found.</error>"
            )
            return 1

        # Account for implicit PyPI when validating the remaining sources.
        try:
            Factory.create_pool(self.poetry.config, sources)
        except PoetryError as e:
            self.line_error(
                f"<error>Cannot remove source <c1>{removed.name}</c1>: {e}</error>"
            )
            return 1

        self.line(f"Removing source with name <c1>{removed.name}</c1>.")
        self.poetry.pyproject.poetry_config["source"] = sources
        self.poetry.pyproject.save()

        return 0
