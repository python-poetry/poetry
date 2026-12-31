from __future__ import annotations

from typing import TYPE_CHECKING

from poetry.console.commands.self.self_command import SelfCommand
from poetry.packages.locker import Locker


if TYPE_CHECKING:
    from cleo.testers.application_tester import ApplicationTester


def test_self_lock_resolves_system_lock_conflicts(
    app_tester: ApplicationTester,
) -> None:
    lock = SelfCommand.get_default_system_pyproject_file().with_name("poetry.lock")
    lock.write_text(
        'package = []\n[metadata]\nlock-version = "2.1"\n'
        '<<<<<<< HEAD\ncontent-hash = "a"\n=======\ncontent-hash = "b"\n>>>>>>> branch\n',
        encoding="utf-8",
    )
    assert app_tester.execute("self lock") == 0
    assert "Resolving merge conflicts" in app_tester.io.fetch_output()
    assert Locker(lock, {}).lock_data["package"][0]["name"] == "poetry"
