from __future__ import annotations

import contextlib
import re

from typing import TYPE_CHECKING
from typing import Any
from typing import ClassVar
from typing import Literal

from cleo.helpers import argument
from cleo.helpers import option
from packaging.utils import canonicalize_name
from poetry.core.packages.dependency import Dependency
from poetry.core.packages.dependency_group import MAIN_GROUP

from poetry.console.commands.init import InitCommand
from poetry.console.commands.installer_command import InstallerCommand


if TYPE_CHECKING:
    from collections.abc import Collection

    from cleo.io.inputs.argument import Argument
    from cleo.io.inputs.option import Option
    from packaging.utils import NormalizedName


class AddCommand(InstallerCommand, InitCommand):
    name = "add"
    description = "Adds a new dependency to <comment>pyproject.toml</> and installs it."

    arguments: ClassVar[list[Argument]] = [
        argument("name", "The packages to add.", multiple=True)
    ]
    options: ClassVar[list[Option]] = [
        option(
            "group",
            "-G",
            "The group to add the dependency to.",
            flag=False,
            default=MAIN_GROUP,
        ),
        option(
            "dev",
            "D",
            "Add as a development dependency. (shortcut for '-G dev')",
        ),
        option("editable", "e", "Add vcs/path dependencies as editable."),
        option(
            "extras",
            "E",
            "Extras to activate for the dependency.",
            flag=False,
            multiple=True,
        ),
        option(
            "optional",
            None,
            "Add as an optional dependency to an extra.",
            flag=False,
        ),
        option(
            "python",
            None,
            "Python version for which the dependency must be installed.",
            flag=False,
        ),
        option(
            "platform",
            None,
            "Platforms for which the dependency must be installed.",
            flag=False,
        ),
        option(
            "markers",
            None,
            "Environment markers which describe when the dependency should be installed.",
            flag=False,
        ),
        option(
            "source",
            None,
            "Name of the source to use to install the package.",
            flag=False,
        ),
        option("allow-prereleases", None, "Accept prereleases."),
        option(
            "dry-run",
            None,
            "Output the operations but do not execute anything (implicitly enables"
            " --verbose).",
        ),
        option("lock", None, "Do not perform operations (only update the lockfile)."),
    ]
    examples = """\
If you do not specify a version constraint, poetry will choose a suitable one based on\
 the available package versions.

You can specify a package in the following forms:
  - A single name (<b>requests</b>)
  - A name and a constraint (<b>requests@^2.23.0</b>)
  - A git url (<b>git+https://github.com/python-poetry/poetry.git</b>)
  - A git url with a revision\
 (<b>git+https://github.com/python-poetry/poetry.git#develop</b>)
  - A subdirectory of a git repository\
 (<b>git+https://github.com/python-poetry/poetry.git#subdirectory=tests/fixtures/sample_project</b>)
  - A git SSH url (<b>git+ssh://git@github.com/python-poetry/poetry.git</b>)
  - A git SSH url with a revision\
 (<b>git+ssh://git@github.com/python-poetry/poetry.git#develop</b>)
  - A file path (<b>../my-package/my-package.whl</b>)
  - A directory (<b>../my-package/</b>)
  - A url (<b>https://example.com/packages/my-package-0.1.0.tar.gz</b>)
"""
    help = f"""\
The add command adds required packages to your <comment>pyproject.toml</> and installs\
 them.

{examples}
"""

    loggers: ClassVar[list[str]] = [
        "poetry.repositories.pypi_repository",
        "poetry.inspection.info",
    ]

    def handle(self) -> int:
        from poetry.core.constraints.version import parse_constraint
        from tomlrt import Array
        from tomlrt import Table

        from poetry.factory import Factory

        packages = self.argument("name")
        if self.option("dev"):
            group = "dev"
        else:
            group = self.option("group", self.default_group or MAIN_GROUP)

        if self.option("extras") and len(packages) > 1:
            raise ValueError(
                "You can only specify one package when using the --extras option"
            )

        optional = self.option("optional")
        if optional and group != MAIN_GROUP:
            raise ValueError("You can only add optional dependencies to the main group")

        content = self.poetry.file.read()
        project_content = content.get("project", Table.section())
        poetry_content = content.get("tool", {}).get("poetry", Table.section())
        groups_content = content.get("dependency-groups", {})
        project_name = (
            canonicalize_name(name)
            if (name := project_content.get("name", poetry_content.get("name")))
            else None
        )

        use_project_section = False
        use_groups_section = False
        project_dependency_names: list[NormalizedName | Literal["<include-group>"]] = []

        # Run-Time Deps incl. extras
        if group == MAIN_GROUP:
            if (
                "dependencies" in project_content
                or "optional-dependencies" in project_content
            ):
                use_project_section = True
                if optional:
                    project_section = project_content.get(
                        "optional-dependencies", {}
                    ).get(optional, Array())
                else:
                    project_section = project_content.get("dependencies", Array())
                project_dependency_names = [
                    Dependency.create_from_pep_508(dep).name for dep in project_section
                ]
            else:
                project_section = Array()

            poetry_section = poetry_content.get("dependencies", Table.section())

        # Dependency Groups
        else:
            if groups_content or "group" not in poetry_content:
                use_groups_section = True
                if not groups_content:
                    groups_content = Table.section()
                groups_content.setdefault(group, Array(multiline=True))

                project_dependency_names = [
                    Dependency.create_from_pep_508(dep).name
                    if isinstance(dep, str)
                    # We have to add an entry for "include-group" items because
                    # later the index of the dependency is used to replace it.
                    # We just choose a name that cannot be a package's name.
                    else "<include-group>"
                    for dep in groups_content[group]
                ]

            poetry_section = (
                poetry_content.get("group", {})
                .get(group, {})
                .get("dependencies", Table.section())
            )
            project_section = []

        def existing_constraint(
            canonical_name: NormalizedName,
        ) -> dict[str, Any] | None:
            # Only look in the section being updated, so that extras from
            # another context (for example the required dependencies when
            # adding to an optional extra) are not merged in.
            if use_project_section or use_groups_section:
                pep_section = (
                    project_section if use_project_section else groups_content[group]
                )
                try:
                    index = project_dependency_names.index(canonical_name)
                except ValueError:
                    return None

                dependency = Dependency.create_from_pep_508(pep_section[index])
                existing: dict[str, Any] = {}
                if dependency.source_type == "git":
                    existing["git"] = dependency.source_url
                    if dependency.source_reference:
                        existing["rev"] = dependency.source_reference
                elif dependency.source_type == "file":
                    existing["file"] = dependency.source_url
                elif dependency.source_type == "directory":
                    existing["path"] = dependency.source_url
                elif dependency.source_type == "url":
                    existing["url"] = dependency.source_url
                else:
                    existing["version"] = str(dependency.constraint)
                if dependency.source_subdirectory:
                    existing["subdirectory"] = dependency.source_subdirectory
                if not dependency.marker.is_any():
                    existing["markers"] = str(dependency.marker)
                if dependency.extras:
                    existing["extras"] = sorted(dependency.extras)
                if dependency.source_name:
                    existing["source"] = dependency.source_name

                # Settings that cannot be stored in the project section
                # may be kept in the tool.poetry section.
                for key, value in poetry_section.items():
                    if canonicalize_name(key) != canonical_name:
                        continue
                    if isinstance(value, dict):
                        for setting, setting_value in value.items():
                            if setting == "version" and existing.get("version") == "*":
                                existing["version"] = setting_value
                            elif setting not in existing and setting != "extras":
                                existing[setting] = setting_value
                    break

                return existing

            for key, value in poetry_section.items():
                if canonicalize_name(key) == canonical_name:
                    if isinstance(value, str):
                        return {"version": value}
                    return dict(value)

            return None

        # With --extras, an existing package is not skipped: the extras are
        # merged into the existing dependency instead.
        existing_packages = (
            []
            if self.option("extras")
            else self.get_existing_packages_from_input(
                packages, poetry_section, project_dependency_names
            )
        )

        if existing_packages:
            self.notify_about_existing_packages(existing_packages)

        packages = [name for name in packages if name not in existing_packages]

        if not packages:
            self.line("Nothing to add.")
            return 0

        if optional and not use_project_section:
            self.line_error(
                "<warning>Optional dependencies will not be added to extras"
                " in legacy mode. Consider converting your project to use the [project]"
                " section.</warning>"
            )

        parsed_requirements = [
            self._parse_requirements([package])[0]
            if self.option("extras") or "[" in package
            else {"name": package}
            for package in packages
        ]
        explicit_requirements = [
            bool(set(parsed) - {"name", "extras"})
            or bool(re.search(r"@\s*latest$", package, flags=re.IGNORECASE))
            for package, parsed in zip(packages, parsed_requirements, strict=True)
        ]
        # Adding extras to an existing dependency without an explicit
        # constraint must not resolve a fresh requirement, which would
        # replace the existing constraint and settings.
        preserve_existing = [
            bool(parsed.get("extras") or self.option("extras"))
            and not explicit
            and existing_constraint(canonicalize_name(parsed["name"])) is not None
            for parsed, explicit in zip(
                parsed_requirements, explicit_requirements, strict=True
            )
        ]
        determined_requirements = iter(
            self._determine_requirements(
                [
                    package
                    for package, preserve in zip(
                        packages, preserve_existing, strict=True
                    )
                    if not preserve
                ],
                allow_prereleases=self.option("allow-prereleases") or None,
                source=self.option("source"),
            )
            if not all(preserve_existing)
            else []
        )
        requirements = [
            parsed if preserve else next(determined_requirements)
            for parsed, preserve in zip(
                parsed_requirements, preserve_existing, strict=True
            )
        ]

        for _constraint, explicit_requirement in zip(
            requirements, explicit_requirements, strict=True
        ):
            version = _constraint.get("version")
            if version is not None:
                # Validate version constraint
                assert isinstance(version, str)
                parse_constraint(version)

            constraint: Any = Table.inline()
            for key, value in _constraint.items():
                if key == "name":
                    continue

                constraint[key] = value

            if optional:
                constraint["optional"] = True

            if self.option("allow-prereleases"):
                constraint["allow-prereleases"] = True

            if self.option("extras"):
                extras = []
                for extra in self.option("extras"):
                    extras += extra.split()

                constraint["extras"] = extras

            if self.option("editable"):
                if "git" in _constraint or "path" in _constraint:
                    constraint["develop"] = True
                else:
                    self.line_error(
                        "\n"
                        "<error>Failed to add packages. "
                        "Only vcs/path dependencies support editable installs. "
                        f"<c1>{_constraint['name']}</c1> is neither."
                    )
                    self.line_error("\nNo changes were applied.")
                    return 1

            if python := self.option("python"):
                constraint["python"] = python

            if platform := self.option("platform"):
                constraint["platform"] = platform

            if markers := self.option("markers"):
                constraint["markers"] = markers

            if source := self.option("source"):
                constraint["source"] = source

            if len(constraint) == 1 and "version" in constraint:
                constraint = constraint["version"]

            constraint_name = _constraint["name"]
            assert isinstance(constraint_name, str)

            canonical_constraint_name = canonicalize_name(constraint_name)

            if canonical_constraint_name == project_name:
                self.line_error(
                    f"<error>Cannot add dependency on <c1>{constraint_name}</c1> to"
                    " project with the same name."
                )
                self.line_error("\nNo changes were applied.")
                return 1

            if not isinstance(constraint, str) and constraint.get("extras"):
                existing = existing_constraint(canonical_constraint_name)
                if existing is not None and not explicit_requirement:
                    # Preserve the existing constraint and settings, with
                    # explicitly given options taking precedence.
                    preserved_constraint: Any = Table.inline()
                    for key, value in existing.items():
                        preserved_constraint[key] = value
                    for key in [
                        "optional",
                        "allow-prereleases",
                        "extras",
                        "develop",
                        "python",
                        "platform",
                        "markers",
                        "source",
                    ]:
                        if key in constraint:
                            preserved_constraint[key] = constraint[key]
                    constraint = preserved_constraint

                # Adding extras to an existing dependency must not drop the
                # extras that are already present in this section.
                merged_extras: list[str] = []
                existing_extras = existing.get("extras", []) if existing else []
                for extra in [*existing_extras, *constraint["extras"]]:
                    if canonicalize_name(extra) not in {
                        canonicalize_name(merged) for merged in merged_extras
                    }:
                        merged_extras.append(extra)
                constraint["extras"] = merged_extras

            with contextlib.suppress(ValueError):
                self.poetry.package.dependency_group(group).remove_dependency(
                    constraint_name
                )

            dependency = Factory.create_dependency(
                constraint_name,
                constraint,
                groups=[group],
                root_dir=self.poetry.file.path.parent,
            )
            self.poetry.package.add_dependency(dependency)

            if use_project_section or use_groups_section:
                pep_section = (
                    project_section if use_project_section else groups_content[group]
                )
                try:
                    index = project_dependency_names.index(canonical_constraint_name)
                except ValueError:
                    pep_section.append(dependency.to_pep_508())
                    project_dependency_names.append(canonical_constraint_name)
                else:
                    pep_section[index] = dependency.to_pep_508()

                # create a second constraint for tool.poetry.dependencies with keys
                # that cannot be stored in the project section
                poetry_constraint = Table.inline()
                if not isinstance(constraint, str):
                    for key in ["allow-prereleases", "develop", "source"]:
                        if value := constraint.get(key):
                            poetry_constraint[key] = value
                    if poetry_constraint:
                        # add marker related keys to avoid ambiguity
                        for key in ["python", "platform"]:
                            if value := constraint.get(key):
                                poetry_constraint[key] = value
            else:
                poetry_constraint = constraint

            if poetry_constraint:
                for key in poetry_section:
                    if canonicalize_name(key) == canonical_constraint_name:
                        poetry_section[key] = poetry_constraint
                        break
                else:
                    poetry_section[constraint_name] = poetry_constraint

            if optional:
                extra_name = canonicalize_name(optional)
                # _in_extras must be set after converting the dependency to PEP 508
                # and adding it to the project section to avoid a redundant extra marker
                dependency._in_extras = [extra_name]
                self._add_dependency_to_extras(dependency, extra_name)

        # Refresh the locker
        if project_section:
            assert group == MAIN_GROUP
            if optional:
                opt_deps_table = project_content.ensure_table("optional-dependencies")
                opt_deps_table.setdefault(optional, project_section)
            elif "dependencies" not in project_content:
                project_content["dependencies"] = project_section

        if poetry_section:
            path = (
                ("tool", "poetry", "dependencies")
                if group == MAIN_GROUP
                else ("tool", "poetry", "group", group, "dependencies")
            )
            content.install(path, poetry_section)

        if groups_content and group != MAIN_GROUP:
            content.install(("dependency-groups", group), groups_content[group])

        self.poetry.locker.set_pyproject_data(content)
        self.installer.set_locker(self.poetry.locker)

        # Cosmetic new line
        self.line("")

        self.installer.set_package(self.poetry.package)
        self.installer.dry_run(self.option("dry-run"))
        self.installer.verbose(self.io.is_verbose())
        self.installer.update(True)
        self.installer.execute_operations(not self.option("lock"))

        self.installer.whitelist([r["name"] for r in requirements])

        status = self.installer.run()

        if status == 0 and not self.option("dry-run"):
            self.poetry.file.write(content)

        return status

    def get_existing_packages_from_input(
        self,
        packages: list[str],
        section: dict[str, Any],
        project_dependencies: Collection[NormalizedName | Literal["<include-group>"]],
    ) -> list[str]:
        existing_packages = []

        for name in packages:
            normalized_name = canonicalize_name(name)
            if normalized_name in project_dependencies:
                existing_packages.append(name)
                continue
            for key in section:
                if normalized_name == canonicalize_name(key):
                    existing_packages.append(name)

        return existing_packages

    @property
    def _hint_update_packages(self) -> str:
        return (
            "\nIf you want to update it to the latest compatible version, you can use"
            " `poetry update package`.\nIf you prefer to upgrade it to the latest"
            " available version, you can use `poetry add package@latest`.\n"
        )

    def notify_about_existing_packages(self, existing_packages: list[str]) -> None:
        self.line(
            f"The following packages are already present in the pyproject.toml"
            f" (<c2>{self.poetry.file.path}</c2>) and will be skipped:\n"
        )
        for name in existing_packages:
            self.line(f"  - <c1>{name}</c1>")
        self.line(self._hint_update_packages)

    def _add_dependency_to_extras(
        self, dependency: Dependency, extra_name: NormalizedName
    ) -> None:
        extras = dict(self.poetry.package.extras)
        extra_deps = []
        replaced = False
        for dep in extras.get(extra_name, ()):
            if dep.name == dependency.name:
                extra_deps.append(dependency)
                replaced = True
            else:
                extra_deps.append(dep)
        if not replaced:
            extra_deps.append(dependency)
        extras[extra_name] = extra_deps
        self.poetry.package.extras = extras
