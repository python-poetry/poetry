from __future__ import annotations

import hashlib
import json
import logging
import shutil
import sys
import tomllib

from functools import cached_property
from importlib import metadata
from pathlib import Path
from site import addpackage
from site import addsitedir
from typing import TYPE_CHECKING

from packaging.utils import canonicalize_name

from poetry.core.packages.project_package import ProjectPackage

from poetry.__version__ import __version__
from poetry.installation import Installer
from poetry.packages import Locker
from poetry.plugins.application_plugin import ApplicationPlugin
from poetry.plugins.plugin import Plugin
from poetry.repositories.installed_repository import InstalledRepository
from poetry.toml import TOMLFile
from poetry.utils.env import Env
from poetry.utils.env import EnvManager


if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Any
    from typing import ClassVar

    from cleo.io.io import IO
    from poetry.core.packages.dependency import Dependency
    from poetry.core.packages.package import Package

    from poetry.poetry import Poetry


logger = logging.getLogger(__name__)


class PluginManager:
    """
    This class registers and activates plugins.
    """

    _processed_project_plugin_paths: ClassVar[set[Path]] = set()

    def __init__(self, group: str) -> None:
        self._group = group
        self._plugins: list[Plugin] = []
        self._loaded_entry_points: set[tuple[str | None, str, str]] = set()
        self._activated_plugin_count = 0

    @staticmethod
    def add_project_plugin_path(
        directory: Path, *, known_pth_files: set[Path] | None = None
    ) -> set[Path]:
        """Add the plugin path and process .pth files added since discovery."""
        from poetry.factory import Factory

        try:
            pyproject_toml = Factory.locate(directory)
        except RuntimeError:
            # no pyproject.toml -> no project plugins
            return set()

        plugin_path = pyproject_toml.parent / ProjectPluginCache.PATH
        pth_files = set(plugin_path.glob("*.pth"))
        if plugin_path.exists():
            plugin_path_string = str(plugin_path)
            system_path = EnvManager.get_system_env(naive=True).sys_path
            already_added = plugin_path_string in system_path
            if already_added:
                system_path.remove(plugin_path_string)
            # insert at the beginning to allow overriding dependencies
            system_path.insert(0, plugin_path_string)
            # Existing .pth files must not execute again during rediscovery.
            if (
                not already_added
                or plugin_path not in PluginManager._processed_project_plugin_paths
            ):
                addsitedir(plugin_path_string)
                PluginManager._processed_project_plugin_paths.add(plugin_path)
            elif known_pth_files is not None:
                # Only files created during installation need processing. In
                # particular, do not execute existing import lines a second time.
                for path in sorted(pth_files - known_pth_files):
                    if not path.name.startswith("."):
                        addpackage(plugin_path_string, path.name, None)
        return pth_files

    @classmethod
    def ensure_project_plugins(
        cls, poetry: Poetry, io: IO, *, verbose: bool = False
    ) -> None:
        ProjectPluginCache(poetry, io).ensure_plugins(verbose=verbose)

    def load_plugins(self) -> None:
        # A second discovery after installing project plugins must not instantiate
        # plugins that have already registered commands or event listeners.
        plugin_entrypoints = self.get_plugin_entry_points()

        for ep in plugin_entrypoints:
            # A replacement version can change the import target. Retain the
            # already active version until the next process instead of loading
            # both. Different distributions may legitimately share a name.
            distribution = (
                canonicalize_name(ep.dist.metadata["Name"]) if ep.dist else None
            )
            key = (distribution, ep.group, ep.name)
            if key not in self._loaded_entry_points:
                self._load_plugin_entry_point(ep)
                self._loaded_entry_points.add(key)

    def get_plugin_entry_points(self) -> list[metadata.EntryPoint]:
        return list(metadata.entry_points(group=self._group))

    def activate(self, *args: Any, only_new: bool = False, **kwargs: Any) -> None:
        start = self._activated_plugin_count if only_new else 0
        for index, plugin in enumerate(self._plugins[start:], start=start):
            plugin.activate(*args, **kwargs)
            self._activated_plugin_count = index + 1

    def _add_plugin(self, plugin: Plugin) -> None:
        if not isinstance(plugin, (Plugin, ApplicationPlugin)):
            raise TypeError(
                "The Poetry plugin must be an instance of Plugin or ApplicationPlugin"
            )

        self._plugins.append(plugin)

    def _load_plugin_entry_point(self, ep: metadata.EntryPoint) -> None:
        logger.debug("Loading the %s plugin", ep.name)

        plugin = ep.load()

        if not issubclass(plugin, (Plugin, ApplicationPlugin)):
            raise TypeError(
                "The Poetry plugin must be an instance of Plugin or ApplicationPlugin"
            )

        self._add_plugin(plugin())


class ProjectPluginCache:
    PATH = Path(".poetry") / "plugins"

    def __init__(self, poetry: Poetry, io: IO) -> None:
        self._poetry = poetry
        self._io = io
        self._path = poetry.pyproject_path.parent / self.PATH
        self._config_file = self._path / "config.toml"
        self._gitignore_file = self._path.parent / ".gitignore"

    @property
    def _plugin_section(self) -> dict[str, Any]:
        plugins = self._poetry.local_config.get("requires-plugins", {})
        assert isinstance(plugins, dict)
        return plugins

    @cached_property
    def _config(self) -> dict[str, Any]:
        return {
            "python": sys.version,
            "poetry": __version__,
            "plugins-hash": hashlib.sha256(
                json.dumps(self._plugin_section, sort_keys=True).encode()
            ).hexdigest(),
        }

    def ensure_plugins(self, *, verbose: bool = False) -> None:
        """
        :param verbose: Whether to output a message even if there is nothing to do.
        """
        from poetry.factory import Factory

        verbose = verbose or self._io.is_debug()

        # parse project plugins
        plugins = []
        for name, constraints in self._plugin_section.items():
            _constraints = (
                constraints if isinstance(constraints, list) else [constraints]
            )
            for _constraint in _constraints:
                plugins.append(Factory.create_dependency(name, _constraint))

        if not plugins:
            if self._path.exists():
                self._io.write_line(
                    "<info>No project plugins defined."
                    " Removing the project's plugin cache</info>"
                )
                self._io.write_line("")
                shutil.rmtree(self._path)
            elif verbose:
                self._io.write_line("No project plugins defined.")
                self._io.write_line("")
            return

        if self._is_fresh():
            if verbose:
                self._io.write_line("The project's plugin cache is up to date.")
                self._io.write_line("")
            return
        elif self._path.exists():
            self._io.write_line(
                "Removing the project's plugin cache because it is outdated"
            )
            # Just remove the cache for two reasons:
            # 1. Since the path of the cache has already been added to sys.path
            #    at this point, we had to distinguish between packages installed
            #    directly into Poetry's env and packages installed in the project cache.
            # 2. Updating packages in the cache does not work out of the box,
            #    probably, because we use pip to uninstall and pip does not know
            #    about the cache so that we end up with just overwriting installed
            #    packages and multiple dist-info folders per package.
            # In sum, we keep it simple by always starting from an empty cache
            # if something has changed.
            shutil.rmtree(self._path)

        # determine plugins relevant for Poetry's environment
        poetry_env = EnvManager.get_system_env(naive=True)
        relevant_plugins = {
            plugin.name: plugin
            for plugin in plugins
            if plugin.marker.validate(poetry_env.marker_env)
        }
        if not relevant_plugins:
            if verbose:
                self._io.write_line(
                    "No relevant project plugins for Poetry's environment defined."
                )
                self._io.write_line("")
            self._write_config()
            return

        self._io.write_line(
            "<info>Ensuring that the Poetry plugins required"
            " by the project are available...</info>"
        )

        # check if required plugins are already available
        missing_plugin_count = len(relevant_plugins)
        satisfied_plugins = set()
        insufficient_plugins = []
        installed_packages = []
        installed_repo = InstalledRepository.load(poetry_env)
        for package in installed_repo.packages:
            if required_plugin := relevant_plugins.get(package.name):
                if package.satisfies(required_plugin):
                    satisfied_plugins.add(package.name)
                    installed_packages.append(package)
                else:
                    insufficient_plugins.append((package, required_plugin))
                    # Do not add the package to installed_packages so that
                    # the solver does not consider it.
                missing_plugin_count -= 1
                if missing_plugin_count == 0:
                    break
            else:
                installed_packages.append(package)

        if missing_plugin_count == 0 and not insufficient_plugins:
            # all required plugins are installed and satisfy the requirements
            self._write_config()
            self._io.write_line(
                "All required plugins have already been installed"
                " in Poetry's environment."
            )
            self._io.write_line("")
            return

        if insufficient_plugins and self._io.is_debug():
            plugins_str = "\n".join(
                f"  - {req}\n    installed: {p}" for p, req in insufficient_plugins
            )
            self._io.write_line(
                "The following Poetry plugins are required by the project"
                f" but are not satisfied by the installed versions:\n{plugins_str}"
            )

        # install missing plugins
        missing_plugins = [
            plugin
            for name, plugin in relevant_plugins.items()
            if name not in satisfied_plugins
        ]
        plugins_str = "\n".join(f"  - {p}" for p in missing_plugins)
        self._io.write_line(
            "The following Poetry plugins are required by the project"
            f" but are not installed in Poetry's environment:\n{plugins_str}\n"
            f"Installing Poetry plugins only for the current project..."
        )
        self._install(missing_plugins, poetry_env, installed_packages)
        self._io.write_line("")
        self._write_config()

    def _is_fresh(self) -> bool:
        if not self._config_file.exists():
            return False

        with self._config_file.open("rb") as f:
            stored_config = tomllib.load(f)

        return stored_config == self._config

    def _install(
        self,
        plugins: Sequence[Dependency],
        poetry_env: Env,
        installed_packages: Sequence[Package],
    ) -> None:
        project = ProjectPackage(name="poetry-project-instance", version="0")
        project.python_versions = ".".join(str(v) for v in poetry_env.version_info[:3])
        # consider all packages in Poetry's environment pinned
        for package in installed_packages:
            project.add_dependency(package.to_dependency())
        # add missing plugin dependencies
        for dependency in plugins:
            project.add_dependency(dependency)

        # force new package to be installed in the project cache instead of Poetry's env
        poetry_env.set_paths(purelib=self._path, platlib=self._path)

        self._ensure_cache_directory()

        installer = Installer(
            self._io,
            poetry_env,
            project,
            Locker(self._path / "poetry.lock", {}),
            self._poetry.pool,
            self._poetry.config,
            InstalledRepository(installed_packages),
        )
        installer.update(True)

        if installer.run() != 0:
            raise RuntimeError("Failed to install required Poetry plugins")

    def _write_config(self) -> None:
        self._ensure_cache_directory()

        TOMLFile(self._config_file).write(data=self._config)

    def _ensure_cache_directory(self) -> None:
        if self._path.exists():
            return

        self._path.mkdir(parents=True, exist_ok=True)
        # only write .gitignore if path did not exist before
        self._gitignore_file.write_text("*", encoding="utf-8")
