from __future__ import annotations

import os

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from cleo.io.buffered_io import BufferedIO
from cleo.io.null_io import NullIO
from packaging.utils import canonicalize_name

from poetry.exceptions import PoetryError
from poetry.factory import Factory
from poetry.publishing.publisher import Publisher


if TYPE_CHECKING:
    from pytest_mock import MockerFixture

    from tests.conftest import Config
    from tests.types import FixtureDirGetter


def test_publish_publishes_to_pypi_by_default(
    fixture_dir: FixtureDirGetter, mocker: MockerFixture, config: Config
) -> None:
    uploader_auth = mocker.patch("poetry.publishing.uploader.Uploader.auth")
    uploader_upload = mocker.patch("poetry.publishing.uploader.Uploader.upload")
    poetry = Factory().create_poetry(fixture_dir("sample_project"))
    poetry._config = config
    poetry.config.merge(
        {"http-basic": {"pypi": {"username": "foo", "password": "bar"}}}
    )
    publisher = Publisher(poetry, NullIO())

    publisher.publish(None, None, None)

    assert uploader_auth.call_args == [("foo", "bar")]
    assert uploader_upload.call_args == [
        ("https://upload.pypi.org/legacy/",),
        {"cert": True, "client_cert": None, "dry_run": False, "skip_existing": False},
    ]


@pytest.mark.parametrize("fixture_name", ["sample_project", "with_source"])
@pytest.mark.parametrize(
    "repository", ["foo", "team://release", "https://alias.example"]
)
def test_publish_can_publish_to_given_repository(
    fixture_dir: FixtureDirGetter,
    mocker: MockerFixture,
    config: Config,
    fixture_name: str,
    repository: str,
) -> None:
    uploader_version = "1.2.3+test"
    mocker.patch("poetry.publishing.uploader.Uploader.version", uploader_version)
    uploader_auth = mocker.patch("poetry.publishing.uploader.Uploader.auth")
    uploader_upload = mocker.patch("poetry.publishing.uploader.Uploader.upload")

    config.merge(
        {
            "repositories": {repository: {"url": "http://foo.bar"}},
            "http-basic": {repository: {"username": "foo", "password": "bar"}},
        }
    )

    mocker.patch("poetry.config.config.Config.create", return_value=config)
    poetry = Factory().create_poetry(fixture_dir(fixture_name))
    # Normally both versions are equal, but we want to check that the correct version
    # is displayed in the output if they are different.
    assert poetry.package.version != uploader_version

    io = BufferedIO()
    publisher = Publisher(poetry, io)

    publisher.publish(repository, None, None)

    assert uploader_auth.call_args == [("foo", "bar")]
    assert uploader_upload.call_args == [
        ("http://foo.bar",),
        {"cert": True, "client_cert": None, "dry_run": False, "skip_existing": False},
    ]
    project_name = canonicalize_name(fixture_name)
    assert (
        f"Publishing {project_name} ({uploader_version}) to {repository}"
        in io.fetch_output()
    )


def test_publish_raises_error_for_undefined_repository(
    fixture_dir: FixtureDirGetter, config: Config
) -> None:
    poetry = Factory().create_poetry(fixture_dir("sample_project"))
    poetry._config = config
    poetry.config.merge(
        {"http-basic": {"my-repo": {"username": "foo", "password": "bar"}}}
    )
    publisher = Publisher(poetry, NullIO())

    with pytest.raises(PoetryError) as excinfo:
        publisher.publish("my-repo", None, None)

    assert str(excinfo.value) == (
        "The repository 'my-repo' is not defined. Please set it with "
        "`poetry config repositories.my-repo <url>`."
    )


def test_publish_raises_error_for_repository_without_url(
    fixture_dir: FixtureDirGetter, config: Config
) -> None:
    poetry = Factory().create_poetry(fixture_dir("sample_project"))
    poetry._config = config
    poetry.config.merge({"repositories": {"my-repo": {}}})
    publisher = Publisher(poetry, NullIO())

    with pytest.raises(PoetryError) as excinfo:
        publisher.publish("my-repo", None, None)

    assert str(excinfo.value) == (
        "The repository 'my-repo' is missing a url. Please set it with "
        "`poetry config repositories.my-repo <url>`."
    )


def assert_publish_uses_token_if_it_exists(
    fixture_dir: FixtureDirGetter, mocker: MockerFixture, config: Config | None = None
) -> None:
    uploader_auth = mocker.patch("poetry.publishing.uploader.Uploader.auth")
    uploader_upload = mocker.patch("poetry.publishing.uploader.Uploader.upload")
    poetry = Factory().create_poetry(fixture_dir("sample_project"))

    if config:
        poetry._config = config

    publisher = Publisher(poetry, NullIO())
    publisher.publish(None, None, None)

    assert uploader_auth.call_args == [("__token__", "my-token")]
    assert uploader_upload.call_args == [
        ("https://upload.pypi.org/legacy/",),
        {"cert": True, "client_cert": None, "dry_run": False, "skip_existing": False},
    ]


def test_publish_uses_token_if_it_exists(
    fixture_dir: FixtureDirGetter, mocker: MockerFixture, config: Config
) -> None:
    config.merge({"pypi-token": {"pypi": "my-token"}})
    assert_publish_uses_token_if_it_exists(fixture_dir, mocker, config)


def test_publish_uses_env_token_if_it_exists(
    fixture_dir: FixtureDirGetter, mocker: MockerFixture, environ: None
) -> None:
    os.environ["POETRY_PYPI_TOKEN_PYPI"] = "my-token"
    assert_publish_uses_token_if_it_exists(fixture_dir, mocker)


def test_publish_uses_cert(
    fixture_dir: FixtureDirGetter, mocker: MockerFixture, config: Config
) -> None:
    cert = "path/to/ca.pem"
    uploader_auth = mocker.patch("poetry.publishing.uploader.Uploader.auth")
    uploader_upload = mocker.patch("poetry.publishing.uploader.Uploader.upload")
    poetry = Factory().create_poetry(fixture_dir("sample_project"))
    poetry._config = config
    poetry.config.merge(
        {
            "repositories": {"foo": {"url": "https://foo.bar"}},
            "http-basic": {"foo": {"username": "foo", "password": "bar"}},
            "certificates": {"foo": {"cert": cert}},
        }
    )
    publisher = Publisher(poetry, NullIO())

    publisher.publish("foo", None, None)

    assert uploader_auth.call_args == [("foo", "bar")]
    assert uploader_upload.call_args == [
        ("https://foo.bar",),
        {
            "cert": Path(cert),
            "client_cert": None,
            "dry_run": False,
            "skip_existing": False,
        },
    ]


def test_publish_uses_client_cert(
    fixture_dir: FixtureDirGetter, mocker: MockerFixture, config: Config
) -> None:
    client_cert = "path/to/client.pem"
    uploader_upload = mocker.patch("poetry.publishing.uploader.Uploader.upload")
    poetry = Factory().create_poetry(fixture_dir("sample_project"))
    poetry._config = config
    poetry.config.merge(
        {
            "repositories": {"foo": {"url": "https://foo.bar"}},
            "certificates": {"foo": {"client-cert": client_cert}},
        }
    )
    publisher = Publisher(poetry, NullIO())

    publisher.publish("foo", None, None)

    assert uploader_upload.call_args == [
        ("https://foo.bar",),
        {
            "cert": True,
            "client_cert": Path(client_cert),
            "dry_run": False,
            "skip_existing": False,
        },
    ]


def test_publish_read_from_environment_variable(
    fixture_dir: FixtureDirGetter,
    environ: None,
    mocker: MockerFixture,
    config: Config,
) -> None:
    os.environ["POETRY_REPOSITORIES_FOO_URL"] = "https://foo.bar"
    os.environ["POETRY_HTTP_BASIC_FOO_USERNAME"] = "bar"
    os.environ["POETRY_HTTP_BASIC_FOO_PASSWORD"] = "baz"
    uploader_auth = mocker.patch("poetry.publishing.uploader.Uploader.auth")
    uploader_upload = mocker.patch("poetry.publishing.uploader.Uploader.upload")
    poetry = Factory().create_poetry(fixture_dir("sample_project"))
    publisher = Publisher(poetry, NullIO())

    publisher.publish("foo", None, None)

    assert uploader_auth.call_args == [("bar", "baz")]
    assert uploader_upload.call_args == [
        ("https://foo.bar",),
        {"cert": True, "client_cert": None, "dry_run": False, "skip_existing": False},
    ]


@pytest.mark.parametrize(
    ("configured_url", "expected_url"),
    [
        # Missing trailing slash — should be added
        ("https://test.pypi.org/legacy", "https://test.pypi.org/legacy/"),
        # Already has trailing slash — should not double up
        ("https://test.pypi.org/legacy/", "https://test.pypi.org/legacy/"),
        # Non-legacy URL — should be unchanged
        ("https://test.pypi.org/simple", "https://test.pypi.org/simple"),
    ],
)
def test_publish_normalizes_legacy_repository_url(
    fixture_dir: FixtureDirGetter,
    mocker: MockerFixture,
    config: Config,
    configured_url: str,
    expected_url: str,
) -> None:
    uploader_auth = mocker.patch("poetry.publishing.uploader.Uploader.auth")
    uploader_upload = mocker.patch("poetry.publishing.uploader.Uploader.upload")

    poetry = Factory().create_poetry(fixture_dir("sample_project"))
    poetry._config = config
    poetry.config.merge(
        {
            "repositories": {"testpypi": {"url": configured_url}},
            "http-basic": {"testpypi": {"username": "foo", "password": "bar"}},
        }
    )

    publisher = Publisher(poetry, NullIO())
    publisher.publish("testpypi", None, None)

    uploader_auth.assert_called_once_with("foo", "bar")
    uploader_upload.assert_called_once_with(
        expected_url,
        cert=True,
        client_cert=None,
        dry_run=False,
        skip_existing=False,
    )


def test_publish_url_does_not_use_named_repository_settings(
    fixture_dir: FixtureDirGetter, mocker: MockerFixture, config: Config
) -> None:
    poetry = Factory().create_poetry(fixture_dir("sample_project"))
    poetry._config = config
    auth = mocker.patch("poetry.publishing.uploader.Uploader.auth")
    upload = mocker.patch("poetry.publishing.uploader.Uploader.upload")
    authenticator = mocker.patch("poetry.publishing.publisher.Authenticator")
    publisher = Publisher(poetry, NullIO())

    url = "https://packages.example.org/upload/"
    publisher.publish(url, None, None)

    assert not authenticator.return_value.mock_calls
    auth.assert_called_once_with(None, None)
    upload.assert_called_once_with(
        url, cert=True, client_cert=None, dry_run=False, skip_existing=False
    )


@pytest.mark.parametrize(
    "repository",
    [
        "ftp://example.org",
        "https:///upload",
        "https://[",
        "https://invalid host/upload",
        "https://example.org:invalid",
        "https://user@example.org",
    ],
)
def test_publish_rejects_invalid_repository_url(
    fixture_dir: FixtureDirGetter, repository: str, mocker: MockerFixture
) -> None:
    poetry = Factory().create_poetry(fixture_dir("sample_project"))
    upload = mocker.patch("poetry.publishing.uploader.Uploader.upload")
    with pytest.raises(PoetryError, match="repository URL"):
        Publisher(poetry, NullIO()).publish(repository, None, None)
    upload.assert_not_called()
