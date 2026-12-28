from __future__ import annotations

import os
import shutil
import sys
import textwrap

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from cleo.testers.command_tester import CommandTester
from packaging.utils import canonicalize_name
from poetry.core.utils.helpers import module_name

from poetry.console.application import Application
from poetry.console.commands.init import InitCommand
from poetry.repositories import RepositoryPool
from tests.helpers import get_package


if TYPE_CHECKING:
    from collections.abc import Iterator
    from unittest.mock import MagicMock

    from poetry.core.packages.package import Package
    from pytest import FixtureRequest
    from pytest_mock import MockerFixture

    from poetry.config.config import Config
    from poetry.poetry import Poetry
    from tests.helpers import DummyRepository
    from tests.helpers import PoetryTestApplication
    from tests.types import FixtureDirGetter
    from tests.types import MockedPythonRegister


@pytest.fixture
def source_dir(tmp_path: Path) -> Iterator[Path]:
    cwd = Path.cwd()
    try:
        os.chdir(tmp_path)
        yield tmp_path
    finally:
        os.chdir(cwd)


@pytest.fixture
def patches(mocker: MockerFixture, source_dir: Path, repo: DummyRepository) -> None:
    mocker.patch("pathlib.Path.cwd", return_value=source_dir)
    mocker.patch(
        "poetry.console.commands.init.InitCommand._get_pool",
        return_value=RepositoryPool([repo]),
    )


@pytest.fixture
def tester(patches: None) -> CommandTester:
    app = Application()
    return CommandTester(app.find("init"))


def test_basic_interactive(
    tester: CommandTester, init_basic_inputs: str, init_basic_toml_no_readme: str
) -> None:
    tester.execute(inputs=init_basic_inputs)
    assert init_basic_toml_no_readme in tester.io.fetch_output()


def test_noninteractive(
    app: PoetryTestApplication,
    mocker: MockerFixture,
    poetry: Poetry,
    repo: DummyRepository,
    tmp_path: Path,
) -> None:
    command = app.find("init")
    assert isinstance(command, InitCommand)
    command._pool = poetry.pool

    repo.add_package(get_package("pytest", "3.6.0"))

    p = mocker.patch("pathlib.Path.cwd")
    p.return_value = tmp_path

    tester = CommandTester(command)
    args = "--name my-package --dependency pytest"
    tester.execute(args=args, interactive=False)

    expected = "Using version ^3.6.0 for pytest\n"
    assert tester.io.fetch_output() == expected
    assert tester.io.fetch_error() == ""

    toml_content = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert 'name = "my-package"' in toml_content
    assert '"pytest (>=3.6.0,<4.0.0)"' in toml_content

    expected_build_system = textwrap.dedent("""
    [build-system]
    requires = ["poetry-core>=2.0.0,<3.0.0"]
    build-backend = "poetry.core.masonry.api"
    """)

    assert expected_build_system in toml_content


def test_noninteractive_sanitizes_default_name_from_directory(
    app: PoetryTestApplication,
    mocker: MockerFixture,
    poetry: Poetry,
    repo: DummyRepository,
    tmp_path: Path,
) -> None:
    command = app.find("init")
    assert isinstance(command, InitCommand)
    command._pool = poetry.pool

    project_path = tmp_path / "my project with spaces"
    project_path.mkdir()

    p = mocker.patch("pathlib.Path.cwd")
    p.return_value = project_path

    tester = CommandTester(command)
    tester.execute(interactive=False)

    toml_content = (project_path / "pyproject.toml").read_text(encoding="utf-8")
    assert 'name = "my-project-with-spaces"' in toml_content


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("foo", "foo"),
        ("my project with spaces", "my-project-with-spaces"),
        ("My_Package.Name", "my-package-name"),
        ("MyProject", "myproject"),
        ("  --my..name__ ", "my-name"),
        # nothing survives sanitization: keep the lowercased directory name
        # rather than returning an empty default
        ("日本語", "日本語"),
        ("проект", "проект"),
        ("---", "---"),
    ],
)
def test_sanitize_package_name(name: str, expected: str) -> None:
    assert InitCommand._sanitize_package_name(name) == expected


def test_interactive_with_dependencies(
    tester: CommandTester, repo: DummyRepository
) -> None:
    repo.add_package(get_package("django-pendulum", "0.1.6-pre4"))
    repo.add_package(get_package("pendulum", "2.0.0"))
    repo.add_package(get_package("pytest", "3.6.0"))
    repo.add_package(get_package("flask", "2.0.0"))

    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "This is a description",  # Description
        "n",  # Author
        "MIT",  # License
        ">=3.6",  # Python
        "",  # Interactive packages
        "pendulu",  # Search for package
        "1",  # Second option is pendulum
        "",  # Do not set constraint
        "Flask",
        "0",
        "",
        "",  # Stop searching for packages
        "",  # Interactive dev packages
        "pytest",  # Search for package
        "0",
        "",
        "",
        "\n",  # Generate
    ]
    tester.execute(inputs="\n".join(inputs))

    expected = """\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    { name = "Your Name", email = "you@example.com" },
]
license = "MIT"
requires-python = ">=3.6"
dependencies = [
    "pendulum (>=2.0.0,<3.0.0)",
    "flask (>=2.0.0,<3.0.0)",
]

[dependency-groups]
dev = [
    "pytest (>=3.6.0,<4.0.0)",
]

[build-system]
requires = ["poetry-core>=2.0.0,<3.0.0"]
build-backend = "poetry.core.masonry.api"
"""

    assert expected in tester.io.fetch_output()


# Regression test for https://github.com/python-poetry/poetry/issues/2355
def test_interactive_with_dependencies_and_no_selection(
    tester: CommandTester, repo: DummyRepository
) -> None:
    repo.add_package(get_package("django-pendulum", "0.1.6-pre4"))
    repo.add_package(get_package("pendulum", "2.0.0"))
    repo.add_package(get_package("pytest", "3.6.0"))

    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "This is a description",  # Description
        "n",  # Author
        "MIT",  # License
        ">=3.6",  # Python
        "",  # Interactive packages
        "pendulu",  # Search for package
        "",  # Do not select an option
        "",  # Stop searching for packages
        "",  # Interactive dev packages
        "pytest",  # Search for package
        "",  # Do not select an option
        "",
        "",
        "\n",  # Generate
    ]
    tester.execute(inputs="\n".join(inputs))
    expected = """\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    { name = "Your Name", email = "you@example.com" },
]
license = "MIT"
requires-python = ">=3.6"
"""

    assert expected in tester.io.fetch_output()


def test_empty_license(tester: CommandTester) -> None:
    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "",  # Description
        "n",  # Author
        "",  # License
        "",  # Python
        "n",  # Interactive packages
        "n",  # Interactive dev packages
        "\n",  # Generate
    ]
    tester.execute(inputs="\n".join(inputs))

    python = ".".join(str(c) for c in sys.version_info[:2])
    expected = f"""\
[project]
name = "my-package"
version = "1.2.3"
description = ""
authors = [
    {{ name = "Your Name", email = "you@example.com" }},
]
requires-python = ">={python}"
"""
    assert expected in tester.io.fetch_output()


def test_interactive_with_git_dependencies(
    tester: CommandTester, repo: DummyRepository
) -> None:
    repo.add_package(get_package("pendulum", "2.0.0"))
    repo.add_package(get_package("pytest", "3.6.0"))

    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "This is a description",  # Description
        "n",  # Author
        "MIT",  # License
        ">=3.6",  # Python
        "",  # Interactive packages
        "git+https://github.com/demo/demo.git",  # Search for package
        "",  # Stop searching for packages
        "",  # Interactive dev packages
        "pytest",  # Search for package
        "0",
        "",
        "",
        "\n",  # Generate
    ]
    tester.execute(inputs="\n".join(inputs))

    expected = """\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    { name = "Your Name", email = "you@example.com" },
]
license = "MIT"
requires-python = ">=3.6"
dependencies = [
    "demo @ git+https://github.com/demo/demo.git",
]

[dependency-groups]
dev = [
    "pytest (>=3.6.0,<4.0.0)",
]
"""

    assert expected in tester.io.fetch_output()


_generate_choice_list_packages_params: list[list[Package]] = [
    [
        get_package("flask-blacklist", "1.0.0"),
        get_package("Flask-Shelve", "1.0.0"),
        get_package("flask-pwa", "1.0.0"),
        get_package("Flask-test1", "1.0.0"),
        get_package("Flask-test2", "1.0.0"),
        get_package("Flask-test3", "1.0.0"),
        get_package("Flask-test4", "1.0.0"),
        get_package("Flask-test5", "1.0.0"),
        get_package("Flask", "1.0.0"),
        get_package("Flask-test6", "1.0.0"),
        get_package("Flask-test7", "1.0.0"),
    ],
    [
        get_package("flask-blacklist", "1.0.0"),
        get_package("Flask-Shelve", "1.0.0"),
        get_package("flask-pwa", "1.0.0"),
        get_package("Flask-test1", "1.0.0"),
        get_package("Flask", "1.0.0"),
    ],
]


@pytest.fixture(params=_generate_choice_list_packages_params)
def _generate_choice_list_packages(request: FixtureRequest) -> list[Package]:
    packages: list[Package] = request.param
    return packages


@pytest.mark.parametrize("package_name", ["flask", "Flask", "flAsK"])
def test_generate_choice_list(
    tester: CommandTester,
    package_name: str,
    _generate_choice_list_packages: list[Package],
) -> None:
    init_command = tester.command
    assert isinstance(init_command, InitCommand)

    packages = _generate_choice_list_packages
    choices = init_command._generate_choice_list(
        packages, canonicalize_name(package_name)
    )

    assert choices[0] == "Flask"


def test_interactive_with_git_dependencies_with_reference(
    tester: CommandTester, repo: DummyRepository
) -> None:
    repo.add_package(get_package("pendulum", "2.0.0"))
    repo.add_package(get_package("pytest", "3.6.0"))

    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "This is a description",  # Description
        "n",  # Author
        "MIT",  # License
        ">=3.6",  # Python
        "",  # Interactive packages
        "git+https://github.com/demo/demo.git@develop",  # Search for package
        "",  # Stop searching for packages
        "",  # Interactive dev packages
        "pytest",  # Search for package
        "0",
        "",
        "",
        "\n",  # Generate
    ]
    tester.execute(inputs="\n".join(inputs))

    expected = """\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    { name = "Your Name", email = "you@example.com" },
]
license = "MIT"
requires-python = ">=3.6"
dependencies = [
    "demo @ git+https://github.com/demo/demo.git@develop",
]

[dependency-groups]
dev = [
    "pytest (>=3.6.0,<4.0.0)",
]
"""

    assert expected in tester.io.fetch_output()


def test_interactive_with_git_dependencies_and_other_name(
    tester: CommandTester, repo: DummyRepository
) -> None:
    repo.add_package(get_package("pendulum", "2.0.0"))
    repo.add_package(get_package("pytest", "3.6.0"))

    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "This is a description",  # Description
        "n",  # Author
        "MIT",  # License
        ">=3.6",  # Python
        "",  # Interactive packages
        "git+https://github.com/demo/pyproject-demo.git",  # Search for package
        "",  # Stop searching for packages
        "",  # Interactive dev packages
        "pytest",  # Search for package
        "0",
        "",
        "",
        "\n",  # Generate
    ]
    tester.execute(inputs="\n".join(inputs))

    expected = """\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    { name = "Your Name", email = "you@example.com" },
]
license = "MIT"
requires-python = ">=3.6"
dependencies = [
    "demo @ git+https://github.com/demo/pyproject-demo.git",
]

[dependency-groups]
dev = [
    "pytest (>=3.6.0,<4.0.0)",
]
"""

    assert expected in tester.io.fetch_output()


def test_interactive_with_directory_dependency(
    tester: CommandTester,
    repo: DummyRepository,
    source_dir: Path,
    fixture_dir: FixtureDirGetter,
) -> None:
    repo.add_package(get_package("pendulum", "2.0.0"))
    repo.add_package(get_package("pytest", "3.6.0"))

    demo = fixture_dir("git") / "github.com" / "demo" / "demo"
    shutil.copytree(str(demo), str(source_dir / "demo"))

    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "This is a description",  # Description
        "n",  # Author
        "MIT",  # License
        ">=3.6",  # Python
        "",  # Interactive packages
        "./demo",  # Search for package
        "",  # Stop searching for packages
        "",  # Interactive dev packages
        "pytest",  # Search for package
        "0",
        "",
        "",
        "\n",  # Generate
    ]
    tester.execute(inputs="\n".join(inputs))

    demo_uri = (Path.cwd() / "demo").as_uri()
    expected = f"""\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    {{ name = "Your Name", email = "you@example.com" }},
]
license = "MIT"
requires-python = ">=3.6"
dependencies = [
    "demo @ {demo_uri}",
]

[dependency-groups]
dev = [
    "pytest (>=3.6.0,<4.0.0)",
]
"""
    assert expected in tester.io.fetch_output()


def test_interactive_with_directory_dependency_and_other_name(
    tester: CommandTester,
    repo: DummyRepository,
    source_dir: Path,
    fixture_dir: FixtureDirGetter,
) -> None:
    repo.add_package(get_package("pendulum", "2.0.0"))
    repo.add_package(get_package("pytest", "3.6.0"))

    demo = fixture_dir("git") / "github.com" / "demo" / "pyproject-demo"
    shutil.copytree(str(demo), str(source_dir / "pyproject-demo"))

    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "This is a description",  # Description
        "n",  # Author
        "MIT",  # License
        ">=3.6",  # Python
        "",  # Interactive packages
        "./pyproject-demo",  # Search for package
        "",  # Stop searching for packages
        "",  # Interactive dev packages
        "pytest",  # Search for package
        "0",
        "",
        "",
        "\n",  # Generate
    ]
    tester.execute(inputs="\n".join(inputs))

    demo_uri = (Path.cwd() / "pyproject-demo").as_uri()
    expected = f"""\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    {{ name = "Your Name", email = "you@example.com" }},
]
license = "MIT"
requires-python = ">=3.6"
dependencies = [
    "demo @ {demo_uri}",
]

[dependency-groups]
dev = [
    "pytest (>=3.6.0,<4.0.0)",
]
"""

    assert expected in tester.io.fetch_output()


def test_interactive_with_file_dependency(
    tester: CommandTester,
    repo: DummyRepository,
    source_dir: Path,
    fixture_dir: FixtureDirGetter,
) -> None:
    repo.add_package(get_package("pendulum", "2.0.0"))
    repo.add_package(get_package("pytest", "3.6.0"))

    demo = fixture_dir("distributions") / "demo-0.1.0-py2.py3-none-any.whl"
    shutil.copyfile(str(demo), str(source_dir / demo.name))

    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "This is a description",  # Description
        "n",  # Author
        "MIT",  # License
        ">=3.6",  # Python
        "",  # Interactive packages
        "./demo-0.1.0-py2.py3-none-any.whl",  # Search for package
        "",  # Stop searching for packages
        "",  # Interactive dev packages
        "pytest",  # Search for package
        "0",
        "",
        "",
        "\n",  # Generate
    ]
    tester.execute(inputs="\n".join(inputs))

    demo_uri = (Path.cwd() / "demo-0.1.0-py2.py3-none-any.whl").as_uri()
    expected = f"""\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    {{ name = "Your Name", email = "you@example.com" }},
]
license = "MIT"
requires-python = ">=3.6"
dependencies = [
    "demo @ {demo_uri}",
]

[dependency-groups]
dev = [
    "pytest (>=3.6.0,<4.0.0)",
]
"""

    assert expected in tester.io.fetch_output()


def test_interactive_with_wrong_dependency_inputs(
    tester: CommandTester, repo: DummyRepository
) -> None:
    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "This is a description",  # Description
        "n",  # Author
        "MIT",  # License
        ">=3.8",  # Python
        "",  # Interactive packages
        "foo 1.19.2",
        "pendulum 2.0.0 foo",  # Package name and constraint (invalid)
        "pendulum@^2.0.0",  # Package name and constraint (valid)
        "",  # End package selection
        "",  # Interactive dev packages
        "pytest 3.6.0 foo",  # Dev package name and constraint (invalid)
        "pytest 3.6.0",  # Dev package name and constraint (invalid)
        "pytest@3.6.0",  # Dev package name and constraint (valid)
        "",  # End package selection
        "\n",  # Generate
    ]
    tester.execute(inputs="\n".join(inputs))

    expected = """\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    { name = "Your Name", email = "you@example.com" },
]
license = "MIT"
requires-python = ">=3.8"
dependencies = [
    "foo (==1.19.2)",
    "pendulum (>=2.0.0,<3.0.0)",
]

[dependency-groups]
dev = [
    "pytest (==3.6.0)",
]
"""

    assert expected in tester.io.fetch_output()


def test_python_option(tester: CommandTester) -> None:
    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "This is a description",  # Description
        "n",  # Author
        "MIT",  # License
        "n",  # Interactive packages
        "n",  # Interactive dev packages
        "\n",  # Generate
    ]
    tester.execute("--python '>=3.6'", inputs="\n".join(inputs))

    expected = """\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    { name = "Your Name", email = "you@example.com" },
]
license = "MIT"
requires-python = ">=3.6"
"""

    assert expected in tester.io.fetch_output()


def test_predefined_dependency(tester: CommandTester, repo: DummyRepository) -> None:
    repo.add_package(get_package("pendulum", "2.0.0"))

    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "This is a description",  # Description
        "n",  # Author
        "MIT",  # License
        ">=3.6",  # Python
        "n",  # Interactive packages
        "n",  # Interactive dev packages
        "\n",  # Generate
    ]
    tester.execute("--dependency pendulum", inputs="\n".join(inputs))

    expected = """\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    { name = "Your Name", email = "you@example.com" },
]
license = "MIT"
requires-python = ">=3.6"
dependencies = [
    "pendulum (>=2.0.0,<3.0.0)",
]
"""

    assert expected in tester.io.fetch_output()


def test_predefined_and_interactive_dependencies(
    tester: CommandTester, repo: DummyRepository
) -> None:
    repo.add_package(get_package("pendulum", "2.0.0"))
    repo.add_package(get_package("pyramid", "1.10"))

    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "This is a description",  # Description
        "n",  # Author
        "MIT",  # License
        ">=3.6",  # Python
        "",  # Interactive packages
        "pyramid",  # Search for package
        "0",  # First option
        "",  # Do not set constraint
        "",  # Stop searching for packages
        "n",  # Interactive dev packages
        "\n",  # Generate
    ]

    tester.execute("--dependency pendulum", inputs="\n".join(inputs))

    expected = """\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    { name = "Your Name", email = "you@example.com" },
]
license = "MIT"
requires-python = ">=3.6"
dependencies = [
    "pendulum (>=2.0.0,<3.0.0)",
    "pyramid (>=1.10,<2.0)",
]
"""
    assert expected in tester.io.fetch_output()


def test_predefined_dev_dependency(
    tester: CommandTester, repo: DummyRepository
) -> None:
    repo.add_package(get_package("pytest", "3.6.0"))

    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "This is a description",  # Description
        "n",  # Author
        "MIT",  # License
        ">=3.6",  # Python
        "n",  # Interactive packages
        "n",  # Interactive dev packages
        "\n",  # Generate
    ]

    tester.execute("--dev-dependency pytest", inputs="\n".join(inputs))

    expected = """\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    { name = "Your Name", email = "you@example.com" },
]
license = "MIT"
requires-python = ">=3.6"
dependencies = [
]

[dependency-groups]
dev = [
    "pytest (>=3.6.0,<4.0.0)",
]
"""

    assert expected in tester.io.fetch_output()


def test_predefined_and_interactive_dev_dependencies(
    tester: CommandTester, repo: DummyRepository
) -> None:
    repo.add_package(get_package("pytest", "3.6.0"))
    repo.add_package(get_package("pytest-requests", "0.2.0"))

    inputs = [
        "my-package",  # Package name
        "1.2.3",  # Version
        "This is a description",  # Description
        "n",  # Author
        "MIT",  # License
        ">=3.6",  # Python
        "n",  # Interactive packages
        "",  # Interactive dev packages
        "pytest-requests",  # Search for package
        "0",  # Select first option
        "",  # Do not set constraint
        "",  # Stop searching for dev packages
        "\n",  # Generate
    ]

    tester.execute("--dev-dependency pytest", inputs="\n".join(inputs))

    expected = """\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    { name = "Your Name", email = "you@example.com" },
]
license = "MIT"
requires-python = ">=3.6"
dependencies = [
]

[dependency-groups]
dev = [
    "pytest (>=3.6.0,<4.0.0)",
    "pytest-requests (>=0.2.0,<0.3.0)",
]
"""

    output = tester.io.fetch_output()
    assert expected in output


def test_predefined_all_options(tester: CommandTester, repo: DummyRepository) -> None:
    repo.add_package(get_package("pendulum", "2.0.0"))
    repo.add_package(get_package("pytest", "3.6.0"))

    inputs = [
        "1.2.3",  # Version
        "",  # Author
        "n",  # Interactive packages
        "n",  # Interactive dev packages
        "\n",  # Generate
    ]

    tester.execute(
        "--name my-package "
        "--description 'This is a description' "
        "--author 'Foo Bar <foo@example.com>' "
        "--python '>=3.8' "
        "--license MIT "
        "--dependency pendulum "
        "--dev-dependency pytest",
        inputs="\n".join(inputs),
    )

    expected = """\
[project]
name = "my-package"
version = "1.2.3"
description = "This is a description"
authors = [
    { name = "Foo Bar", email = "foo@example.com" },
]
license = "MIT"
requires-python = ">=3.8"
dependencies = [
    "pendulum (>=2.0.0,<3.0.0)",
]

[dependency-groups]
dev = [
    "pytest (>=3.6.0,<4.0.0)",
]
"""

    output = tester.io.fetch_output()
    assert expected in output


def test_add_package_with_extras_and_whitespace(tester: CommandTester) -> None:
    command = tester.command
    assert isinstance(command, InitCommand)
    result = command._parse_requirements(["databases[postgresql, sqlite]"])

    assert result[0]["name"] == "databases"
    assert len(result[0]["extras"]) == 2
    assert "postgresql" in result[0]["extras"]
    assert "sqlite" in result[0]["extras"]


def test_init_existing_pyproject_simple(
    tester: CommandTester,
    source_dir: Path,
    init_basic_inputs: str,
    init_basic_toml_no_readme: str,
) -> None:
    pyproject_file = source_dir / "pyproject.toml"
    existing_section = """
[tool.black]
line-length = 88
"""
    pyproject_file.write_text(existing_section, encoding="utf-8")
    tester.execute(inputs=init_basic_inputs)
    assert (
        f"{existing_section}\n{init_basic_toml_no_readme}"
        in pyproject_file.read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("linesep", ["\n", "\r\n"])
def test_init_existing_pyproject_consistent_linesep(
    tester: CommandTester,
    source_dir: Path,
    init_basic_inputs: str,
    init_basic_toml_no_readme: str,
    linesep: str,
) -> None:
    pyproject_file = source_dir / "pyproject.toml"
    existing_section = """
[tool.black]
line-length = 88
""".replace("\n", linesep)
    with open(pyproject_file, "w", newline="", encoding="utf-8") as f:
        f.write(existing_section)
    tester.execute(inputs=init_basic_inputs)
    with open(pyproject_file, newline="", encoding="utf-8") as f:
        content = f.read()
    init_basic_toml = init_basic_toml_no_readme.replace("\n", linesep)
    assert f"{existing_section}{linesep}{init_basic_toml}" in content


def test_init_non_interactive_existing_pyproject_add_dependency(
    tester: CommandTester,
    source_dir: Path,
    init_basic_inputs: str,
    repo: DummyRepository,
) -> None:
    pyproject_file = source_dir / "pyproject.toml"
    existing_section = """
[tool.black]
line-length = 88
"""
    pyproject_file.write_text(existing_section, encoding="utf-8")

    repo.add_package(get_package("foo", "1.19.2"))

    tester.execute(
        "--author 'Your Name <you@example.com>' "
        "--name 'my-package' "
        "--python '>=3.6' "
        "--dependency foo",
        interactive=False,
    )

    expected = """\
[project]
name = "my-package"
version = "0.1.0"
description = ""
authors = [
    { name = "Your Name", email = "you@example.com" },
]
requires-python = ">=3.6"
dependencies = [
    "foo (>=1.19.2,<2.0.0)",
]
"""
    assert f"{existing_section}\n{expected}" in pyproject_file.read_text(
        encoding="utf-8"
    )


def test_init_existing_pyproject_with_build_system_fails(
    tester: CommandTester, source_dir: Path, init_basic_inputs: str
) -> None:
    pyproject_file = source_dir / "pyproject.toml"
    existing_section = """
[build-system]
requires = ["setuptools >= 40.6.0", "wheel"]
build-backend = "setuptools.build_meta"
"""
    pyproject_file.write_text(existing_section, encoding="utf-8")
    tester.execute(inputs=init_basic_inputs)
    assert (
        tester.io.fetch_error().strip()
        == "A pyproject.toml file with a defined build-system already exists."
    )
    assert existing_section in pyproject_file.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "name",
    [
        None,
        "",
        "foo",
        "   foo  ",
        "foo==2.0",
        "foo@2.0",
        "  foo@2.0   ",
        "foo 2.0",
        "   foo 2.0  ",
    ],
)
def test_validate_package_valid(name: str | None) -> None:
    assert InitCommand._validate_package(name) == name


@pytest.mark.parametrize(
    "name", ["foo bar 2.0", "   foo bar 2.0   ", "foo bar foobar 2.0"]
)
def test_validate_package_invalid(name: str) -> None:
    with pytest.raises(ValueError):
        assert InitCommand._validate_package(name)


@pytest.mark.parametrize(
    ("constraint", "expected"),
    [
        ("^1.0", "^1.0"),
        ("  ^1.0 ", "^1.0"),
        ("==1.2.3", "==1.2.3"),
        (">=1,<2", ">=1,<2"),
        ("", None),
        (None, None),
        ("   ", None),
    ],
)
def test_validate_version_constraint_accepts_valid_inputs(
    constraint: str | None, expected: str | None
) -> None:
    assert InitCommand._validate_version_constraint(constraint) == expected


@pytest.mark.parametrize(
    "invalid",
    [
        "latest",
        "isort",
        "==1.,",
        "not-a-version",
    ],
)
def test_validate_version_constraint_rejects_invalid_inputs(invalid: str) -> None:
    with pytest.raises(ValueError, match="Invalid version constraint"):
        InitCommand._validate_version_constraint(invalid)


@pytest.mark.parametrize(
    "author",
    [
        str(b"Jos\x65\xcc\x81 Duarte", "utf-8"),
        str(b"Jos\xc3\xa9 Duarte", "utf-8"),
    ],
)
def test_validate_author(author: str) -> None:
    """
    This test was added following issue #8779, hence, we're looking to see if the test
    no longer throws an exception, hence the seemingly "useless" test of just running
    the method.
    """
    InitCommand._validate_author(author, "")


@pytest.fixture
def git_config(mocker: MockerFixture) -> dict[str, str]:
    """The git configuration seen by the command, empty unless a test fills it."""
    config: dict[str, str] = {}
    mocker.patch("poetry.core.vcs.git.GitConfig", return_value=config)
    return config


def interactive_inputs(*author_answers: str) -> str:
    return "\n".join(
        [
            "my-package",  # Package name
            "1.2.3",  # Version
            "",  # Description
            *author_answers,
            "",  # License
            ">=3.6",  # Python
            "n",  # Interactive packages
            "n",  # Interactive dev packages
            "\n",  # Generate
        ]
    )


@pytest.mark.parametrize(
    ("author", "expected"),
    [
        ("Foo Bar <foo@example.com>", ("Foo Bar", "foo@example.com")),
        ("Foo Bar", ("Foo Bar", None)),
        ("Foo, Bar & Co.", ("Foo, Bar & Co.", None)),
        ("  Foo Bar   <foo@example.com>  ", ("Foo Bar", "foo@example.com")),
        ("Foo Bar<foo@example.com>", ("Foo Bar", "foo@example.com")),
        ("Foo Bar < foo@example.com >", ("Foo Bar", "foo@example.com")),
        (
            "Foo <foo.bar+tag@sub.example.co.uk>",
            ("Foo", "foo.bar+tag@sub.example.co.uk"),
        ),
        (
            "Jose\u0301 Duarte <jose@example.com>",
            ("Jos\u00e9 Duarte", "jose@example.com"),
        ),
    ],
)
def test_parse_author(author: str, expected: tuple[str, str | None]) -> None:
    assert InitCommand._parse_author(author) == expected


@pytest.mark.parametrize(
    "author",
    [
        "",
        "   ",
        "<foo@example.com>",
        "Foo Bar <foo@example.com",
        "Foo Bar foo@example.com>",
        "Foo Bar <foo@example.com> Jr.",
        "Foo <a@example.com>, Bar <b@example.com>",
        "Foo <a@example.com> Bar <b@example.com>",
        "Foo <a@example.com>; Bar",
        "Foo\nBar <foo@example.com>",
    ],
)
def test_parse_author_rejects_invalid_format(author: str) -> None:
    with pytest.raises(ValueError, match="Invalid author string"):
        InitCommand._parse_author(author)


@pytest.mark.parametrize(
    "email",
    [
        "",
        " ",
        "not an email",
        "foo",
        "foo@",
        "@example.com",
        "foo@localhost",
        "foo@example.",
        "foo@@example.com",
        "foo bar@example.com",
        "a@example.com, b@example.com",
        ".foo@example.com",
        "foo.@example.com",
        "foo..bar@example.com",
    ],
)
def test_parse_author_rejects_invalid_email(email: str) -> None:
    with pytest.raises(ValueError, match="Invalid author email"):
        InitCommand._parse_author(f"Foo Bar <{email}>")


@pytest.mark.parametrize("answer", ["", None, "  ", "n", "N", "no", "No", " n "])
def test_validate_author_skips(answer: str | None) -> None:
    assert InitCommand._validate_author(answer) is None


def test_validate_author_uses_and_normalizes_default() -> None:
    default = "Foo Bar <foo@example.com>"

    assert InitCommand._validate_author("", default) == default
    assert InitCommand._validate_author(None, default) == default
    assert InitCommand._validate_author("n", default) is None
    assert (
        InitCommand._validate_author(" Baz  <baz@example.com> ", default)
        == "Baz <baz@example.com>"
    )


@pytest.mark.parametrize(
    ("author", "error"),
    [
        ("Foo Bar <foo@example.com", "Invalid author string"),
        ("<foo@example.com>", "Invalid author string"),
        ("Foo Bar <not an email>", 'Invalid author email "not an email"'),
    ],
)
def test_noninteractive_rejects_invalid_author(
    tester: CommandTester, source_dir: Path, author: str, error: str
) -> None:
    status = tester.execute(f"--name my-package --author '{author}'", interactive=False)

    assert status == 1
    output = tester.io.fetch_error()
    assert f"--author '{author}': {error}" in output
    assert "Must be in the format: John Smith <john@example.com>" in output
    assert not (source_dir / "pyproject.toml").exists()


def test_rejects_several_authors_in_one_option(
    tester: CommandTester, source_dir: Path
) -> None:
    status = tester.execute(
        "--name my-package --author 'Foo <a@example.com>, Bar <b@example.com>'",
        interactive=False,
    )

    assert status == 1
    assert "Use --author once per author to add several." in tester.io.fetch_error()
    assert not (source_dir / "pyproject.toml").exists()


def test_invalid_author_option_is_rejected_before_any_prompt(
    tester: CommandTester, source_dir: Path
) -> None:
    status = tester.execute("--author 'Foo <a@example.com> <b@example.com>'")

    assert status == 1
    assert tester.io.fetch_output() == ""
    assert "Package name" not in tester.io.fetch_error()
    assert not (source_dir / "pyproject.toml").exists()


def test_noninteractive_multiple_authors(
    tester: CommandTester, source_dir: Path
) -> None:
    status = tester.execute(
        "--name my-package --python '>=3.6' "
        "--author 'Foo Bar  <foo@example.com>' "
        "--author 'Baz' "
        "--author 'Qux<qux@example.com>'",
        interactive=False,
    )

    expected = """\
authors = [
    { name = "Foo Bar", email = "foo@example.com" },
    { name = "Baz" },
    { name = "Qux", email = "qux@example.com" },
]
"""
    assert status == 0
    assert expected in (source_dir / "pyproject.toml").read_text(encoding="utf-8")


def test_interactive_multiple_authors_are_not_prompted(
    tester: CommandTester, git_config: dict[str, str]
) -> None:
    tester.execute(
        "--author 'Foo Bar <foo@example.com>' --author 'Baz <baz@example.com>'",
        inputs=interactive_inputs(),
    )

    expected = """\
authors = [
    { name = "Foo Bar", email = "foo@example.com" },
    { name = "Baz", email = "baz@example.com" },
]
"""
    assert expected in tester.io.fetch_output()
    assert "Author [" not in tester.io.fetch_error()


def test_interactive_author_without_default_can_be_skipped_with_enter(
    tester: CommandTester, git_config: dict[str, str]
) -> None:
    tester.execute(inputs=interactive_inputs(""))

    assert (
        '{ name = "Your Name", email = "you@example.com" }' in tester.io.fetch_output()
    )
    assert tester.io.fetch_error().count("Author [n to skip]: ") == 1


def test_interactive_author_is_asked_again_until_valid(
    tester: CommandTester, git_config: dict[str, str]
) -> None:
    tester.execute(
        inputs=interactive_inputs(
            "Foo <a@example.com>, Bar <b@example.com>",
            "Foo Bar <not an email>",
            "Foo Bar  <foo@example.com>",
        )
    )

    assert '{ name = "Foo Bar", email = "foo@example.com" }' in tester.io.fetch_output()

    errors = tester.io.fetch_error()
    assert errors.count("Author [n to skip]: ") == 3
    assert "Invalid author string" in errors
    assert 'Invalid author email "not an email"' in errors


def test_interactive_single_author_option_is_the_prompt_default(
    tester: CommandTester, git_config: dict[str, str]
) -> None:
    tester.execute(
        "--author ' Foo Bar <foo@example.com>'", inputs=interactive_inputs("")
    )

    assert '{ name = "Foo Bar", email = "foo@example.com" }' in tester.io.fetch_output()
    assert "Author [Foo Bar <foo@example.com>, n to skip]: " in tester.io.fetch_error()


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (
            {"user.name": "Git User", "user.email": "git@example.com"},
            '{ name = "Git User", email = "git@example.com" }',
        ),
        ({"user.name": "Git User"}, '{ name = "Git User" }'),
        # an unusable email is dropped rather than written to pyproject.toml
        (
            {"user.name": "Git User", "user.email": "git@localhost"},
            '{ name = "Git User" }',
        ),
        # an unusable name leaves no default at all
        (
            {"user.name": "Git <User>", "user.email": "git@example.com"},
            '{ name = "Your Name", email = "you@example.com" }',
        ),
        ({}, '{ name = "Your Name", email = "you@example.com" }'),
    ],
)
def test_noninteractive_author_from_git_config(
    tester: CommandTester,
    source_dir: Path,
    git_config: dict[str, str],
    config: dict[str, str],
    expected: str,
) -> None:
    git_config.update(config)

    status = tester.execute("--name my-package", interactive=False)

    content = (source_dir / "pyproject.toml").read_text(encoding="utf-8")
    assert status == 0
    assert f"authors = [\n    {expected},\n]\n" in content


def test_author_option_takes_precedence_over_git_config(
    tester: CommandTester, source_dir: Path, git_config: dict[str, str]
) -> None:
    git_config.update({"user.name": "Git User", "user.email": "git@example.com"})

    tester.execute(
        "--name my-package --author 'Foo Bar <foo@example.com>'", interactive=False
    )

    content = (source_dir / "pyproject.toml").read_text(encoding="utf-8")
    assert '{ name = "Foo Bar", email = "foo@example.com" }' in content
    assert "Git User" not in content


@pytest.mark.parametrize(
    "package_name, include",
    (
        ("mypackage", None),
        ("my-package", "my_package"),
        ("my.package", "my"),
        ("my-awesome-package", "my_awesome_package"),
        ("my.awesome.package", "my"),
    ),
)
def test_package_include(
    tester: CommandTester,
    package_name: str,
    include: str | None,
) -> None:
    tester.execute(
        inputs="\n".join(  # noqa: FLY002
            (
                package_name,
                "",  # Version
                "",  # Description
                "poetry",  # Author
                "",  # License
                ">=3.10",  # Python
                "n",  # Interactive packages
                "n",  # Interactive dev packages
                "\n",  # Generate
            ),
        ),
    )

    packages = ""
    if include and module_name(package_name) != include:
        packages = f'\n[tool.poetry]\npackages = [{{ include = "{include}" }}]\n'

    expected = (
        "[project]\n"
        f'name = "{package_name.replace(".", "-")}"\n'  # canonicalized
        'version = "0.1.0"\n'
        'description = ""\n'
        "authors = [\n"
        '    { name = "poetry" },\n'
        "]\n"
        'requires-python = ">=3.10"\n'
        "dependencies = [\n"
        "]\n"
        f"{packages}"  # This line is optional. Thus, no newline here.
    )
    assert expected in tester.io.fetch_output()


@pytest.mark.parametrize(
    ["use_poetry_python", "python"],
    [
        (False, "1.1"),
        (True, f"{sys.version_info[0]}.{sys.version_info[1]}"),
    ],
)
def test_respect_use_poetry_python_on_init(
    use_poetry_python: bool,
    python: str,
    config: Config,
    tester: CommandTester,
    source_dir: Path,
    mocked_python_register: MockedPythonRegister,
    with_no_active_python: MagicMock,
) -> None:
    mocked_python_register(f"{python}.1", make_system=True)
    config.config["virtualenvs"]["use-poetry-python"] = use_poetry_python
    pyproject_file = source_dir / "pyproject.toml"

    tester.execute(
        "--author 'Your Name <you@example.com>' --name 'my-package'",
        interactive=False,
    )

    expected = f"""\
requires-python = ">={python}"
"""

    assert expected in pyproject_file.read_text(encoding="utf-8")


def test_get_pool(mocker: MockerFixture, source_dir: Path) -> None:
    """
    Since we are mocking _get_pool() in the other tests, we at least should make
    sure it works in general. See https://github.com/python-poetry/poetry/issues/8634.
    """
    mocker.patch("pathlib.Path.cwd", return_value=source_dir)

    app = Application()
    command = app.find("init")
    assert isinstance(command, InitCommand)
    pool = command._get_pool()
    assert pool.repositories


def test_init_does_not_create_project_structure_in_empty_directory(
    tester: CommandTester, source_dir: Path
) -> None:
    """Test that poetry init does not create project structure in empty directory."""
    inputs = [
        "my-package",  # Package name
        "1.0.0",  # Version
        "",  # Description
        "n",  # Author
        "",  # License
        "",  # Python
        "n",  # Interactive packages
        "n",  # Interactive dev packages
        "\n",  # Generate
    ]

    tester.execute(inputs="\n".join(inputs))

    # Should only create pyproject.toml
    assert (source_dir / "pyproject.toml").exists()

    # Should NOT create these
    assert not (source_dir / "tests").exists()
    assert not (source_dir / "my_package").exists()
    assert not (source_dir / "src").exists()
    assert not (source_dir / "README.md").exists()


def test_init_does_not_create_project_structure_in_non_empty_directory(
    tester: CommandTester, source_dir: Path
) -> None:
    """Test that poetry init does not create project structure in non-empty directory."""
    # Create some existing files
    (source_dir / "existing_file.txt").write_text("existing content", encoding="utf-8")
    (source_dir / "existing_dir").mkdir()

    inputs = [
        "my-package",  # Package name
        "1.0.0",  # Version
        "",  # Description
        "n",  # Author
        "",  # License
        "",  # Python
        "n",  # Interactive packages
        "n",  # Interactive dev packages
        "\n",  # Generate
    ]

    tester.execute(inputs="\n".join(inputs))

    # Should only create pyproject.toml
    assert (source_dir / "pyproject.toml").exists()

    # Should NOT create these
    assert not (source_dir / "tests").exists()
    assert not (source_dir / "my_package").exists()
    assert not (source_dir / "src").exists()
    assert not (source_dir / "README.md").exists()

    # Existing files should remain
    assert (source_dir / "existing_file.txt").exists()
    assert (source_dir / "existing_dir").exists()


def test_init_adds_readme_key_when_readme_exists(
    tester: CommandTester, tmp_path: Path
) -> None:
    # Arrange: ensure README.md exists
    readme = tmp_path / "README.md"
    readme.write_text("# My Project\n", encoding="utf-8")
    # Act
    tester.execute(interactive=False)
    # Assert
    pyproject = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert 'readme = "README.md"' in pyproject


def test_init_does_not_add_readme_key_when_readme_missing(
    tester: CommandTester, tmp_path: Path
) -> None:
    # Arrange: ensure README.md does NOT exist
    readme = tmp_path / "README.md"
    assert not readme.exists()
    # Act
    tester.execute(interactive=False)
    # Assert
    pyproject = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert "readme =" not in pyproject
