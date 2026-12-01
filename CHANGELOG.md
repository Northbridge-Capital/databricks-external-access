# Changelog

All notable changes are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project follows
[Semantic Versioning](https://semver.org/) (while `0.x`, a breaking change bumps the minor
version).

## [Unreleased]

## [0.2.0] - 2026-12-01

### Changed

- **Breaking:** a failure while reading (a `columns` or `where` DuckDB cannot use, storage refusing
  the read, an extension that cannot be downloaded) raises this package's `Error` or
  `AccessDenied` instead of a raw `duckdb.Error`, and a failed sign-in raises `NotSignedIn`;
  any other Databricks failure raises `Error`. Catch `databricks_external_access.Error`.
- **Breaking:** `Entry`, `Column` and `Table` are frozen pydantic models instead of dataclasses:
  construct them with keyword arguments, and unknown fields are rejected. `pydantic` is now a
  runtime dependency.

### Fixed

- `fetch` reads an `apply_changes` table's reconciliation query instead of assuming its filters:
  it applies exactly the row filters the table records, and raises `UnsupportedTable` for a query
  it cannot apply faithfully, or for filter columns without the query, rather than return rows
  the table hides.
- A value Databricks does not return (a name, a column type, the metastore region) raises
  `Error` instead of becoming the text `"None"`; fetching no columns raises `Error` instead of
  invalid SQL.

## [0.1.4] - 2026-11-28

No code changes.

### Added

- API reference documentation, generated from the docstrings and type annotations, at
  <https://northbridge-capital.github.io/databricks-external-access/>. It is linked from the PyPI sidebar and the README.

### Fixed

- The README's PyPI and Python-version badges render on the PyPI page again; they now use URLs
  that bypass a stale cached error.

## [0.1.3] - 2026-11-27

No behavior changes.

### Added

- A Code of Conduct, and PyPI, Python-version and license badges in the README.

### Changed

- Docstrings follow the NumPy convention (parameters, returns, raises, attributes and methods,
  without types) and are checked in CI.
- CI now lints for common security issues (ruff's `S`/bandit rules), matching the scrutiny a
  package installed by third parties warrants.

## [0.1.2] - 2026-11-27

### Changed

- The tutorial notebook moved from `notebooks/` to `examples/`.
- `login()` documents, and tests, that any `https://` workspace URL works, including custom
  workspace URLs. Plain `http://` URLs are still rejected, because the sign-in sends OAuth tokens
  to that host.

## [0.1.1] - 2026-11-25

### Added

- Published on PyPI: `pip install databricks-external-access`. There are no code changes since
  0.1.0.

## [0.1.0] - 2026-11-24

First release.

### Added

- Browse Unity Catalog: `overview()`, `catalogs()`, `schemas()`, `tables()`, `describe()`.
- `fetch()` a table or a slice (`columns`, `where`, `limit`) to a local Parquet file, printing
  its size on storage first. Reads Lakeflow pipeline tables (`deletionVectors`,
  `v2Checkpoint`, `columnMapping`) through temporary table credentials and DuckDB.
- `login()` to save the workspace once and sign in through the browser (SSO).
- Actionable, catchable errors: `NotSignedIn`, `AccessDenied`, `NotFound` and `UnsupportedTable`,
  all subclasses of `Error`.
- `__version__`.
- Requirements and design documentation (`docs/`).
