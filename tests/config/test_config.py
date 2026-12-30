from __future__ import annotations

import json
import os
import re

from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import pytest

from poetry.config.config import Config
from poetry.config.config import PackageFilterPolicy
from poetry.config.config import boolean_normalizer
from poetry.config.config import int_normalizer
from poetry.config.config import str_list_normalizer
from poetry.exceptions import PoetryError
from poetry.utils.password_manager import PasswordManager
from tests.helpers import flatten_dict
from tests.helpers import isolated_environment


if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from tests.conftest import DummyBackend

    Normalizer = Callable[[str], Any]


def get_options_based_on_normalizer(normalizer: Normalizer) -> Iterator[str]:
    flattened_config = flatten_dict(obj=Config.default_config, delimiter=".")

    for k in flattened_config:
        if Config.get_normalizer(k) == normalizer:
            yield k


def test_config_settings_in_sync_with_default_config() -> None:
    assert set(Config.settings) == set(flatten_dict(Config.default_config))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("foo, bar ,  baz", ["foo", "bar", "baz"]),
        (", ,", []),
        ("", []),
    ],
)
def test_str_list_normalizer(value: str, expected: list[str]) -> None:
    assert str_list_normalizer(value) == expected


def test_package_filter_policy_normalizes_and_matches_packages() -> None:
    policy = PackageFilterPolicy("PyTest,black")

    assert policy.packages == frozenset({"black", "pytest"})
    assert policy.allows("Poetry")
    assert not policy.allows("PyTest")
    assert policy.has_exact_package("PyTest")
    assert not policy.has_exact_package("Poetry")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("installer.parallel", True),
        ("virtualenvs.create", True),
        ("requests.max-retries", 0),
        ("solver.min-release-age", 0),
        ("solver.min-release-age-exclude", None),
        ("solver.min-release-age-exclude-source", None),
    ],
)
def test_config_get_default_value(
    config: Config, name: str, value: bool | int | None
) -> None:
    assert config.get(name) is value


def test_config_get_processes_depended_on_values(
    config: Config, config_cache_dir: Path
) -> None:
    assert str(config_cache_dir / "virtualenvs") == config.get("virtualenvs.path")


def test_config_process_resolves_falsy_values(config: Config) -> None:
    """Falsy config values (False, 0) must not be treated as missing
    during string interpolation."""
    assert config.process("{requests.max-retries}") == "0"


def generate_environment_variable_tests() -> Iterator[tuple[str, str, str, bool]]:
    data: list[tuple[Normalizer, list[tuple[str, Any]]]] = [
        (
            boolean_normalizer,
            [
                ("true", True),
                ("false", False),
                ("True", True),
                ("False", False),
                ("1", True),
                ("0", False),
            ],
        ),
        (int_normalizer, [("4", 4), ("2", 2)]),
    ]

    for normalizer, values in data:
        for env_value, value in values:
            for name in get_options_based_on_normalizer(normalizer=normalizer):
                env_var = "POETRY_" + re.sub("[.-]+", "_", name).upper()
                yield name, env_var, env_value, value


@pytest.mark.parametrize(
    ("name", "env_var", "env_value", "value"),
    list(generate_environment_variable_tests()),
)
def test_config_get_from_environment_variable(
    config: Config,
    environ: Iterator[None],
    name: str,
    env_var: str,
    env_value: str,
    value: bool,
) -> None:
    os.environ[env_var] = env_value
    assert config.get(name) is value


def test_config_get_from_environment_variable_nested(
    config: Config,
    environ: Iterator[None],
) -> None:
    options = config.default_config["virtualenvs"]["options"]
    expected = {}

    for k, v in options.items():
        if isinstance(v, bool):
            expected[k] = not v
            os.environ[f"POETRY_VIRTUALENVS_OPTIONS_{k.upper().replace('-', '_')}"] = (
                "true" if expected[k] else "false"
            )

    assert config.get("virtualenvs.options") == expected


def test_config_merges_repositories_from_environment(config: Config) -> None:
    config.merge(
        {
            "repositories": {
                "foo": {"url": "https://file.example/", "extra": "keep"},
                "my.repo": {"url": "https://other.example/"},
            }
        }
    )
    raw = deepcopy(config.raw())
    with isolated_environment(
        {
            "POETRY_REPOSITORIES_FOO_URL": "https://override.example/",
            "POETRY_REPOSITORIES_BAR_URL": "https://bar.example/",
        }
    ):
        expected = {
            "foo": {"url": "https://override.example/", "extra": "keep"},
            "my.repo": {"url": "https://other.example/"},
            "bar": {"url": "https://bar.example/"},
        }
        assert config.get("repositories") == expected
        assert config.get(["repositories", "foo"]) == expected["foo"]
        assert config.get(["repositories", "foo", "url"]) == expected["foo"]["url"]
        assert config.all()["repositories"] == expected
        assert config.raw() == raw

    assert config.get("repositories") == raw["repositories"]
    assert config.get("repositories.bar") is None


def test_config_get_environment_only_repository(config: Config) -> None:
    os.environ["POETRY_REPOSITORIES_BAR_URL"] = "https://bar.example/"
    expected = {"url": "https://bar.example/"}
    assert config.get(["repositories", "bar"]) == expected
    assert config.get("repositories.bar") == expected
    assert config.get("repositories.unknown") is None
    assert config.get("repositories.unknown", {}) == {}


def test_config_all_environment_only_repositories(config: Config) -> None:
    config.merge({"host": "repo.example"})
    os.environ["POETRY_REPOSITORIES_REPO1_URL"] = "https://{host}/"
    os.environ["POETRY_REPOSITORIES_REPO1_URL_URL"] = "https://second.example/"
    os.environ["POETRY_REPOSITORIES_FOO_URL_EXTRA"] = "https://ignored.example/"

    expected = {
        "repo1": {"url": "https://repo.example/"},
        "repo1-url": {"url": "https://second.example/"},
    }
    assert config.all()["repositories"] == expected
    assert config.get("repositories") == expected
    assert config.get("repositories.repo1.url") == expected["repo1"]["url"]
    assert "repositories" not in config.raw()


@pytest.mark.parametrize("name", ["my-repo", "my_repo"])
def test_config_preserves_repository_name_from_file(config: Config, name: str) -> None:
    config.merge({"repositories": {name: {"extra": "keep"}}})
    os.environ["POETRY_REPOSITORIES_MY_REPO_URL"] = "https://repo.example/"

    expected = {"url": "https://repo.example/", "extra": "keep"}
    assert config.get("repositories") == {name: expected}
    assert config.get(["repositories", name]) == expected
    assert config.all()["repositories"] == {name: expected}


def test_config_missing_repositories(config: Config) -> None:
    assert config.get("repositories") is None
    assert config.get("repositories", {}) == {}
    assert config.get("repositories", "{cache-dir}") == config.get("cache-dir")
    assert "repositories" not in config.all()


def test_config_repositories_without_environment() -> None:
    config = Config(use_environment=False)
    repositories = {"foo": {"url": "https://file.example/"}}
    config.merge({"repositories": repositories})
    os.environ["POETRY_REPOSITORIES_FOO_URL"] = "https://override.example/"
    os.environ["POETRY_REPOSITORIES_BAR_URL"] = "https://bar.example/"

    assert config.get("repositories") == repositories
    assert config.get("repositories.foo.url") == "https://file.example/"
    assert config.get("repositories.bar") is None
    assert config.all()["repositories"] == repositories


def test_config_all_build_config_settings_from_environment(config: Config) -> None:
    os.environ["POETRY_INSTALLER_BUILD_CONFIG_SETTINGS_DEMO"] = '{"build.option":"x"}'

    assert config.all()["installer"]["build-config-settings"] == {
        "demo": {"build.option": "x"}
    }
    assert config.raw()["installer"]["build-config-settings"] == {}


@pytest.mark.parametrize(
    ("name", "env_var", "env_value"),
    [
        ("requests.max-retries", "POETRY_REQUESTS_MAX_RETRIES", "not-a-number"),
        ("installer.max-workers", "POETRY_INSTALLER_MAX_WORKERS", "not-a-number"),
        ("solver.min-release-age", "POETRY_SOLVER_MIN_RELEASE_AGE", "not-a-number"),
        # `installer.max-workers` has minimum 1, matching `poetry config installer.max-workers 0`.
        ("installer.max-workers", "POETRY_INSTALLER_MAX_WORKERS", "0"),
    ],
)
def test_config_get_from_environment_variable_invalid_int(
    config: Config,
    environ: Iterator[None],
    name: str,
    env_var: str,
    env_value: str,
) -> None:
    os.environ[env_var] = env_value

    with pytest.raises(PoetryError, match=env_var):
        config.get(name)


@pytest.mark.parametrize(
    ("path_config", "expected"),
    [("~/.venvs", Path.home() / ".venvs"), ("venv", Path("venv"))],
)
def test_config_expands_tilde_for_virtualenvs_path(
    config: Config, path_config: str, expected: Path
) -> None:
    config.merge({"virtualenvs": {"path": path_config}})
    assert config.virtualenvs_path == expected


def test_disabled_keyring_is_unavailable(
    config: Config, with_simple_keyring: None, dummy_keyring: DummyBackend
) -> None:
    manager = PasswordManager(config)
    assert manager.use_keyring

    config.config["keyring"]["enabled"] = False
    manager = PasswordManager(config)
    assert not manager.use_keyring


@pytest.mark.parametrize(
    ("value", "invalid"),
    [
        # non-serialised json
        ("BAD=VALUE", True),
        # good value
        (json.dumps({"CC": "gcc", "--build-option": ["--one", "--two"]}), False),
        # non-string key
        ('{0: "hello"}', True),
        # non-string value in list
        ('{"world": ["hello", 0]}', True),
    ],
)
def test_config_get_from_environment_variable_build_config_settings(
    value: str,
    invalid: bool,
    config: Config,
) -> None:
    with isolated_environment(
        {
            "POETRY_INSTALLER_BUILD_CONFIG_SETTINGS_DEMO": value,
        },
        clear=True,
    ):
        configured_value = config.get("installer.build-config-settings.demo")

        if invalid:
            assert configured_value is None
        else:
            assert configured_value == json.loads(value)
