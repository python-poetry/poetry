from __future__ import annotations

import shutil

from pathlib import Path
from typing import TYPE_CHECKING
from typing import NoReturn
from unittest.mock import PropertyMock

import pytest
import requests
import responses

from cleo.io.inputs.token_parser import TokenParser

from poetry.console.commands.publish import build_output_dir_args
from poetry.factory import Factory


if TYPE_CHECKING:
    from cleo.testers.application_tester import ApplicationTester
    from pytest_mock import MockerFixture

    from poetry.utils.env import VirtualEnv
    from tests.helpers import PoetryTestApplication
    from tests.types import CommandTesterFactory
    from tests.types import FixtureDirGetter


def test_publish_not_possible_in_non_package_mode(
    fixture_dir: FixtureDirGetter,
    command_tester_factory: CommandTesterFactory,
) -> None:
    source_dir = fixture_dir("non_package_mode")

    poetry = Factory().create_poetry(source_dir)
    tester = command_tester_factory("publish", poetry)

    assert tester.execute() == 1
    assert (
        tester.io.fetch_error()
        == "Publishing a package is not possible in non-package mode.\n"
    )


def test_publish_returns_non_zero_code_for_upload_errors(
    app: PoetryTestApplication,
    app_tester: ApplicationTester,
    http: responses.RequestsMock,
) -> None:
    http.post("https://upload.pypi.org/legacy/", status=400, body="Bad Request")

    exit_code = app_tester.execute("publish --username foo --password bar")

    assert exit_code == 1

    expected_output = """
Publishing simple-project (1.2.3) to PyPI
"""
    expected_error_output = """\
HTTP Error 400: Bad Request | b'Bad Request'
"""

    assert expected_output in app_tester.io.fetch_output()
    assert expected_error_output in app_tester.io.fetch_error()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_publish_returns_non_zero_code_for_connection_errors(
    app: PoetryTestApplication,
    app_tester: ApplicationTester,
    http: responses.RequestsMock,
) -> None:
    def request_callback(request: requests.PreparedRequest) -> NoReturn:
        raise requests.ConnectionError

    http.add_callback(
        responses.POST, "https://upload.pypi.org/legacy/", callback=request_callback
    )

    exit_code = app_tester.execute("publish --username foo --password bar")

    assert exit_code == 1

    assert "Error connecting to repository" in app_tester.io.fetch_error()


def test_publish_with_cert(
    app_tester: ApplicationTester, mocker: MockerFixture
) -> None:
    publisher_publish = mocker.patch("poetry.publishing.Publisher.publish")

    app_tester.execute("publish --cert path/to/ca.pem")

    assert [
        (None, None, None, Path("path/to/ca.pem"), None, False, False)
    ] == publisher_publish.call_args


def test_publish_with_client_cert(
    app_tester: ApplicationTester, mocker: MockerFixture
) -> None:
    publisher_publish = mocker.patch("poetry.publishing.Publisher.publish")

    app_tester.execute("publish --client-cert path/to/client.pem")
    assert [
        (None, None, None, None, Path("path/to/client.pem"), False, False)
    ] == publisher_publish.call_args


@pytest.mark.parametrize(
    "options",
    [
        "--dry-run",
        "--skip-existing",
        "--dry-run --skip-existing",
    ],
)
def test_publish_dry_run_skip_existing(
    app_tester: ApplicationTester, http: responses.RequestsMock, options: str
) -> None:
    http.post("https://upload.pypi.org/legacy/", status=409, body="Conflict")

    exit_code = app_tester.execute(f"publish {options} --username foo --password bar")

    assert exit_code == 0

    output = app_tester.io.fetch_output()
    error = app_tester.io.fetch_error()

    assert "Publishing simple-project (1.2.3) to PyPI" in output
    assert "- Uploading simple_project-1.2.3.tar.gz" in error
    assert "- Uploading simple_project-1.2.3-py2.py3-none-any.whl" in error


def test_skip_existing_output(
    app_tester: ApplicationTester, http: responses.RequestsMock
) -> None:
    http.post("https://upload.pypi.org/legacy/", status=409, body="Conflict")

    exit_code = app_tester.execute(
        "publish --skip-existing --username foo --password bar"
    )

    assert exit_code == 0

    error = app_tester.io.fetch_error()
    assert "- Uploading simple_project-1.2.3.tar.gz File exists. Skipping" in error


@pytest.mark.parametrize("dist_dir", [None, "dist", "other_dist/dist", "absolute"])
def test_publish_dist_dir_option(
    http: responses.RequestsMock,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
    tmp_venv: VirtualEnv,
    command_tester_factory: CommandTesterFactory,
    dist_dir: str | None,
) -> None:
    source_dir = fixture_dir("with_multiple_dist_dir")
    target_dir = tmp_path / "project"
    shutil.copytree(str(source_dir), str(target_dir))

    http.post("https://upload.pypi.org/legacy/", status=409, body="Conflict")

    poetry = Factory().create_poetry(target_dir)
    tester = command_tester_factory("publish", poetry, environment=tmp_venv)

    if dist_dir is None:
        exit_code = tester.execute("--dry-run")
    elif dist_dir == "absolute":
        exit_code = tester.execute(f"--dist-dir {target_dir / 'dist'} --dry-run")
    else:
        exit_code = tester.execute(f"--dist-dir {dist_dir} --dry-run")

    assert exit_code == 0

    output = tester.io.fetch_output()
    error = tester.io.fetch_error()

    assert "Publishing simple-project (1.2.3) to PyPI" in output
    assert "- Uploading simple_project-1.2.3.tar.gz" in error
    assert "- Uploading simple_project-1.2.3-py2.py3-none-any.whl" in error


@pytest.mark.parametrize("dist_dir", ["../dist", "tmp/dist", "absolute"])
def test_publish_dist_dir_and_build_options(
    http: responses.RequestsMock,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
    tmp_venv: VirtualEnv,
    command_tester_factory: CommandTesterFactory,
    dist_dir: str | None,
) -> None:
    source_dir = fixture_dir("simple_project")
    target_dir = tmp_path / "project"
    shutil.copytree(str(source_dir), str(target_dir))

    # Remove dist dir because as it will be built again
    shutil.rmtree(target_dir / "dist")

    http.post("https://upload.pypi.org/legacy/", status=409, body="Conflict")

    poetry = Factory().create_poetry(target_dir)
    tester = command_tester_factory("publish", poetry, environment=tmp_venv)

    if dist_dir == "absolute":
        exit_code = tester.execute(
            f"--dist-dir {target_dir / 'test/dist'} --dry-run --build"
        )
    else:
        exit_code = tester.execute(f"--dist-dir {dist_dir} --dry-run --build")

    assert exit_code == 0

    output = tester.io.fetch_output()
    error = tester.io.fetch_error()

    assert "Publishing simple-project (1.2.3) to PyPI" in output
    assert "- Uploading simple_project-1.2.3.tar.gz" in error
    assert "- Uploading simple_project-1.2.3-py2.py3-none-any.whl" in error


@pytest.mark.parametrize("dist_dir", ["to build/dist", "absolute"])
def test_publish_dist_dir_with_spaces_and_build_options(
    http: responses.RequestsMock,
    fixture_dir: FixtureDirGetter,
    tmp_path: Path,
    tmp_venv: VirtualEnv,
    command_tester_factory: CommandTesterFactory,
    dist_dir: str,
) -> None:
    source_dir = fixture_dir("simple_project")
    target_dir = tmp_path / "project"
    shutil.copytree(str(source_dir), str(target_dir))

    # Remove dist dir as it will be built again
    shutil.rmtree(target_dir / "dist")

    http.post("https://upload.pypi.org/legacy/", status=409, body="Conflict")

    poetry = Factory().create_poetry(target_dir)
    tester = command_tester_factory("publish", poetry, environment=tmp_venv)

    if dist_dir == "absolute":
        output_dir = target_dir / "my dist"
        dist_dir = str(output_dir)
    else:
        output_dir = target_dir / dist_dir

    exit_code = tester.execute(f'--dist-dir "{dist_dir}" --dry-run --build')

    assert exit_code == 0

    output = tester.io.fetch_output()
    error = tester.io.fetch_error()

    assert "Publishing simple-project (1.2.3) to PyPI" in output
    assert "- Uploading simple_project-1.2.3.tar.gz" in error
    assert "- Uploading simple_project-1.2.3-py2.py3-none-any.whl" in error

    assert (output_dir / "simple_project-1.2.3.tar.gz").exists()
    assert (output_dir / "simple_project-1.2.3-py2.py3-none-any.whl").exists()


def test_publish_build_no_interaction_skips_confirmation(
    app_tester: ApplicationTester, mocker: MockerFixture
) -> None:
    mocker.patch(
        "poetry.publishing.publisher.Publisher.files",
        new_callable=PropertyMock,
        return_value=[Path("dist/simple_project-1.2.3-py2.py3-none-any.whl")],
    )
    confirm = mocker.patch("poetry.console.commands.publish.PublishCommand.confirm")
    command_call = mocker.patch(
        "poetry.console.commands.publish.PublishCommand.call", return_value=0
    )
    publisher_publish = mocker.patch("poetry.publishing.Publisher.publish")

    exit_code = app_tester.execute("publish --build --no-interaction --dry-run")

    assert exit_code == 0
    output = app_tester.io.fetch_output()
    error = app_tester.io.fetch_error()

    confirm.assert_not_called()
    assert "Build anyway?" not in output
    assert "Build anyway?" not in error
    assert (
        "Warning: There are 1 files ready for publishing in dist. Build anyway!"
    ) in output
    command_call.assert_called_once_with("build", args='--output "dist"')
    assert publisher_publish.call_count == 1


def test_publish_build_output_dir_with_trailing_separator(
    app_tester: ApplicationTester, mocker: MockerFixture
) -> None:
    mocker.patch(
        "poetry.publishing.publisher.Publisher.files",
        new_callable=PropertyMock,
        return_value=[Path("dist/simple_project-1.2.3-py2.py3-none-any.whl")],
    )
    build = mocker.patch(
        "poetry.console.commands.publish.PublishCommand.call",
        return_value=0,
    )
    mocker.patch("poetry.publishing.Publisher.publish")

    # A trailing separator must not end up in the argument string passed to the
    # build command: cleo's tokenizer reads it as escaping the closing quote, so
    # the output directory gains a literal quote (see #11199).
    exit_code = app_tester.execute("publish --build --no-interaction --dist-dir dist/")

    assert exit_code == 0
    build.assert_called_once_with("build", args='--output "dist"')


@pytest.mark.parametrize(
    ("dist_dir", "expected_output_dir"),
    [
        ("dist", "dist"),
        ("dist/", "dist"),
        ("my dist", "my dist"),
        ("dist\\sub", "dist\\sub"),
        # A Windows drive root keeps its trailing separator, which cleo's
        # tokenizer would otherwise read as escaping the closing quote (see
        # #11199).
        ("C:\\", "C:\\."),
    ],
)
def test_build_output_dir_args(dist_dir: str, expected_output_dir: str) -> None:
    args = build_output_dir_args(dist_dir)

    assert TokenParser().parse(args) == ["--output", expected_output_dir]


def test_publish_aborts_when_build_fails(
    app_tester: ApplicationTester, mocker: MockerFixture
) -> None:
    mocker.patch(
        "poetry.publishing.publisher.Publisher.files",
        new_callable=PropertyMock,
        return_value=[Path("dist/simple_project-1.2.3-py2.py3-none-any.whl")],
    )
    mocker.patch(
        "poetry.console.commands.publish.PublishCommand.call",
        return_value=1,
    )
    publisher_publish = mocker.patch("poetry.publishing.Publisher.publish")

    exit_code = app_tester.execute("publish --build --no-interaction")

    assert exit_code == 1
    publisher_publish.assert_not_called()
