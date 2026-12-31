# Security Policy

## Reporting a vulnerability

Please report vulnerabilities privately via
[GitHub](https://github.com/python-poetry/poetry/security/advisories/new), not in public issues.
Before reporting, please check that the problem exists in the latest release
and that it is not out of scope according to the trust model below.

## Trust model

Poetry trusts the project it is run in. Running **any** Poetry command, including
seemingly read-only ones such as `poetry --version` or `poetry show`, in an
untrusted project is not considered safe and may execute arbitrary code.
Options like `--no-plugins` are not a security boundary.

Poetry also trusts its own environment as well as its cache, config and data directories.

## Out of scope

The following reports are generally not considered vulnerabilities:

- Reports that require running Poetry in a project whose files are controlled by an attacker.
  This includes, but is not limited to, the contents of `pyproject.toml`, `poetry.toml`,
  `poetry.lock`, `.poetry` and `.venv`.
- Code execution by dependencies, build backends or plugins that the project requires.
- Reports that require an attacker to already have write access to Poetry's environment
  or its cache, config or data directories. In particular, the hashes in `poetry.lock` protect
  downloaded archives. They do not protect against a tampered cache, for example,
  modified wheels that were built locally.
