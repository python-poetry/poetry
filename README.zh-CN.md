[English](./README.md) | 简体中文

# Poetry：让 Python 打包与依赖管理变得简单

[![Poetry](https://img.shields.io/endpoint?url=https://python-poetry.org/badge/v0.json)](https://python-poetry.org/)
[![Stable Version](https://img.shields.io/pypi/v/poetry?label=stable)][PyPI Releases]
[![Pre-release Version](https://img.shields.io/github/v/release/python-poetry/poetry?label=pre-release&include_prereleases&sort=semver)][PyPI Releases]
[![Python Versions](https://img.shields.io/pypi/pyversions/poetry)][PyPI]
[![Download Stats](https://img.shields.io/pypi/dm/poetry)](https://pypistats.org/packages/poetry)
[![Discord](https://img.shields.io/discord/487711540787675139?logo=discord)][Discord]

Poetry 帮助你声明、管理并安装 Python 项目的依赖，确保你在任何地方都拥有正确的技术栈。

![Poetry Install](https://raw.githubusercontent.com/python-poetry/poetry/main/assets/install.gif)

Poetry 用简洁的、基于 `pyproject.toml` 的项目格式取代了 `setup.py`、`requirements.txt`、`setup.cfg`、`MANIFEST.in` 和 `Pipfile`。

```toml
[build-system]
requires = ["poetry-core>=2.0.0,<3.0.0"]
build-backend = "poetry.core.masonry.api"

[project]
name = "my-package"
version = "0.1.0"
description = "The description of the package"
readme = "README.md"

license = "MIT"
license-files = ["LICENSE"]

# No Python upper bound for package metadata
requires-python = ">=3.9"

authors = [
    { name = "Sébastien Eustace", email = "sebastien@eustace.io" },
]

# Keywords (translated to tags on the package index)
keywords = ["packaging", "poetry"]

dependencies = [
    # equivalent to ^3.8.1 with semver constraints
    "aiohttp (>=3.8.1,<4.0.0)",
    # dependency with extras
    "requests[security] (>=2.28,<3.0)",
    # version-specific dependency with prereleases allowed (see below)
    "tomli (>=2.0.1,<3.0.0) ; python_version < '3.11'",
    # git dependency with branch specified
    "cleo @ git+https://github.com/python-poetry/cleo.git@main",
]

[project.urls]
repository = "https://github.com/python-poetry/poetry"
homepage = "https://python-poetry.org"

# Scripts are easily expressed
[project.scripts]
my_package_cli = "my_package.console:run"

[project.optional-dependencies]
# optional dependency to be installed via 'poetry install -E my-extra'
my-extra = ["pendulum (>=3.1.0,<4.0.0)"]

[tool.poetry.dependencies]
# Python upper bound for locking
python = ">=3.9,<4.0"
# Version-specific dependencies with prereleases allowed
tomli = { allow-prereleases = true }

# Dependency groups are supported for organizing your dependencies
[dependency-groups]
dev = ["pytest (>=7.1.2,<8.0.0)", "pytest-cov (>=3.0,<4.0)"]
docs = ["Sphinx (>=5.1.1,<6.0.0)"]

# ...and can be installed only when explicitly requested
# via 'poetry install --with docs'
[tool.poetry.group.docs]
optional = true

# Alternatively, you can use Poetry specific syntax
# to specify dependency groups
[tool.poetry.group.lint]
optional = true

[tool.poetry.group.lint.dependencies]
ruff = ">=0.10.0"
```

<a id="installation"></a>
## 安装

Poetry 支持多种安装方式，包括位于 [install.python-poetry.org] 的简单安装脚本。如需完整的安装说明（包括脚本的高级用法、其他安装方式和 CI 最佳实践），请参阅完整的[安装文档]。

<a id="documentation"></a>
## 文档

Poetry 当前版本（以及开发分支和刚停止支持的版本）的[文档]可在[官方网站]查阅。

<a id="contribute"></a>
## 参与贡献

Poetry 是一个庞大而复杂的项目，始终欢迎贡献者加入。对于初次参与的项目，可查看 [建议处理的 issue] 列表中关于 Poetry 和 poetry-core 的任务。完整的[贡献文档]也提供了有用的指引。

<a id="resources"></a>
## 资源

* [发布版本][PyPI Releases]
* [官方网站]
* [文档]
* [Issue 跟踪器]
* [Discord]

  [PyPI]: https://pypi.org/project/poetry/
  [PyPI Releases]: https://pypi.org/project/poetry/#history
  [Official Website]: https://python-poetry.org
  [Documentation]: https://python-poetry.org/docs/
  [Issue Tracker]: https://github.com/python-poetry/poetry/issues
  [Suggested Issues]: https://github.com/python-poetry/poetry/contribute
  [Contributing Documentation]: https://python-poetry.org/docs/contributing
  [Discord]: https://discord.com/invite/awxPgve
  [install.python-poetry.org]: https://install.python-poetry.org
  [Installation Documentation]: https://python-poetry.org/docs/#installation

<a id="related-projects"></a>
## 相关项目

* [poetry-core](https://github.com/python-poetry/poetry-core)：Poetry 项目的 PEP 517 构建系统，以及 Poetry 前端无依赖的核心功能
* [poetry-plugin-export](https://github.com/python-poetry/poetry-plugin-export)：将 Poetry 项目/锁文件导出为 requirements.txt 等外部格式
* [poetry-plugin-bundle](https://github.com/python-poetry/poetry-plugin-bundle)：将 Poetry 项目/锁文件安装到虚拟环境等外部格式中
* [install.python-poetry.org](https://github.com/python-poetry/install.python-poetry.org)：官方 Poetry 安装脚本
* [website](https://github.com/python-poetry/website)：Poetry 官方网站与博客

<a id="supporters"></a>
## 支持者

感谢 [JetBrains](https://www.jetbrains.com) 为本项目提供工具许可证支持。

[<img src="https://resources.jetbrains.com/storage/products/company/brand/logos/jetbrains.svg" width="150" alt="JetBrains logo." />](https://www.jetbrains.com)
