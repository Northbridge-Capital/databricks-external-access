"""Fetch a table (or a slice of it) to a local Parquet file, without Databricks compute.

How it works: Unity Catalog vends short-lived read credentials plus the table's storage
path (``temporary-table-credentials``); DuckDB's Delta extension reads that path directly and
writes the result as Parquet, which every dataframe framework can load.
"""

from __future__ import annotations

# `_workspace` is this package's private module; it is called as an attribute so tests can patch it.
# pyright: reportPrivateUsage=false
import os
import re
import sys
import tempfile
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path

import duckdb
from databricks.sdk.errors import BadRequest
from databricks.sdk.service.catalog import (
    AwsCredentials,
    DataSourceFormat,
    TableInfo,
    TableOperation,
    TableType,
)

from . import _workspace
from ._workspace import explain, required, table_info, table_kind
from .errors import AccessDenied, Error, UnsupportedTable

# Unity Catalog can vend credentials only for these; views, foreign and shared
# (DELTASHARING) tables have no storage path to read. Pipeline tables report no format.
_READABLE_KINDS = {
    TableType.MANAGED,
    TableType.EXTERNAL,
    TableType.STREAMING_TABLE,
    TableType.MATERIALIZED_VIEW,
}
_READABLE_FORMATS = {DataSourceFormat.DELTA, None}

# An `apply_changes` table keeps bookkeeping columns in storage; this property defines its rows.
_RECONCILIATION = "spark.internal.streaming_table.reconciliation_query"
# The row filters fetch knows how to apply, by normalised predicate; anything else is refused.
_KNOWN_FILTERS = {
    "__deleteversion is null": "__DeleteVersion IS NULL",
    "__meets_drop_expectations is null or __meets_drop_expectations": (
        "(__MEETS_DROP_EXPECTATIONS IS NULL OR __MEETS_DROP_EXPECTATIONS)"
    ),
}
# The columns those filters read; stored without the property, they leave the rows unknown.
_FILTER_COLUMNS = {
    column for known in _KNOWN_FILTERS.values() for column in re.findall(r"__\w+", known)
}
# A reconciliation query using any of these is more than row filters, so it is refused.
_UNSUPPORTED_CLAUSES = ("join", "group by", "having", "qualify", "union", "order by", "over")


def fetch(
    name: str,
    *,
    columns: Sequence[str] | None = None,
    where: str | None = None,
    limit: int | None = None,
    dest: Path | str = "data",
) -> Path:
    """Write a table, or a slice of it, to a local Parquet file.

    Prints the table's size on storage to stderr before reading any data. The file is
    ``<dest>/<name>.parquet``, written through a temporary file so a failure leaves nothing
    behind.

    Parameters
    ----------
    name
        Full table name, ``catalog.schema.table``.
    columns
        Columns to keep. Default: all of the table's declared columns.
    where
        DuckDB SQL predicate selecting rows, for example ``ticker = 'NVDA'``. It runs on your
        machine with your own credentials, so it is not sanitised.
    limit
        Maximum number of rows. Default: no limit.
    dest
        Directory to write into, created if missing. Default: ``data``.

    Returns
    -------
    The path of the Parquet file written.

    Raises
    ------
    UnsupportedTable
        The table cannot be read from outside Databricks.
    AccessDenied
        You lack ``SELECT`` on the table or ``EXTERNAL USE SCHEMA`` on its schema.
    NotFound
        The table does not exist, or you cannot see it.
    NotSignedIn
        Databricks rejected your sign-in.
    Error
        ``columns`` or ``where`` is invalid, reading failed, or no workspace is configured.
    """
    info = table_info(name)
    full_name = required(info.full_name, f"full name for {name}")
    _require_readable(info, full_name)
    keep = list(columns) if columns is not None else _declared(info, full_name)
    if not keep:
        raise Error(f"No columns to fetch from {full_name}: pass at least one in columns=.")
    url, aws = _credentials(info, full_name)
    with _reading(full_name), _connect(url, aws, _region(full_name)) as con:
        _announce_size(con, full_name, url)
        query, parameters = _select(con, info, full_name, url, keep, where, limit)
        return _write(con, query, parameters, Path(dest) / f"{full_name}.parquet")


def _declared(info: TableInfo, full_name: str) -> list[str]:
    """Return the names of the columns Unity Catalog declares for a table."""
    return [required(c.name, f"column name in {full_name}") for c in info.columns or []]


def _require_readable(info: TableInfo, full_name: str) -> None:
    """Raise ``UnsupportedTable`` unless the table's kind and format can be read."""
    if info.table_type not in _READABLE_KINDS or info.data_source_format not in _READABLE_FORMATS:
        fmt = info.data_source_format.value if info.data_source_format else "no"
        raise UnsupportedTable(
            f"{full_name} cannot be fetched: it is a {table_kind(info)} table in {fmt} format, "
            "and only Delta tables, streaming tables and materialized views can be read from "
            "outside Databricks."
        )


def _credentials(info: TableInfo, full_name: str) -> tuple[str, AwsCredentials]:
    """Return the table's storage path and short-lived read credentials."""
    with explain(f"requesting read credentials for {full_name}"):
        try:
            api = _workspace.client().temporary_table_credentials
            vended = api.generate_temporary_table_credentials(
                table_id=info.table_id, operation=TableOperation.READ
            )
        except BadRequest as e:
            raise UnsupportedTable(
                f"{full_name} cannot be read from outside Databricks: {e} For pipeline "
                "tables, the owning pipeline must set pipelines.externalMetadata.enabled=true "
                "and run an update."
            ) from e
    if vended.aws_temp_credentials is None or vended.url is None:
        raise UnsupportedTable(
            f"Databricks returned no AWS read credentials for {full_name}; only AWS "
            "workspaces are supported."
        )
    return vended.url, vended.aws_temp_credentials


def _region(full_name: str) -> str:
    """Return the metastore's AWS region."""
    with explain(f"reading the metastore region for {full_name}"):
        region = _workspace.client().metastores.summary().region
    return required(region, f"metastore region for {full_name}")


def _connect(url: str, aws: AwsCredentials, region: str) -> duckdb.DuckDBPyConnection:
    """Open an in-memory DuckDB that can read ``url`` with the given credentials."""
    con = duckdb.connect()
    con.execute("INSTALL delta; LOAD delta; INSTALL httpfs; LOAD httpfs")
    con.execute(
        "CREATE SECRET (TYPE s3, KEY_ID ?, SECRET ?, SESSION_TOKEN ?, REGION ?, SCOPE ?)",
        [aws.access_key_id, aws.secret_access_key, aws.session_token, region, url],
    )
    return con


def _announce_size(con: duckdb.DuckDBPyConnection, full_name: str, url: str) -> None:
    """Tell the user the table's size on storage before any data is read."""
    rows = con.execute("SELECT data_file FROM delta_list_files(?)", [url]).fetchall()
    files = [row[0] for row in rows]
    size = 0
    if files:
        size = int(con.execute("SELECT sum(size) FROM read_blob(?)", [files]).fetchall()[0][0])
    print(
        f"{full_name}: {len(files)} Parquet files, {_human(size)} on storage "
        "(whole table; a slice reads less). Fetching...",
        file=sys.stderr,
        flush=True,
    )


def _select(
    con: duckdb.DuckDBPyConnection,
    info: TableInfo,
    full_name: str,
    url: str,
    columns: Sequence[str],
    where: str | None,
    limit: int | None,
) -> tuple[str, list[str]]:
    """Return the query for the logical table with the slice applied, and its parameters."""
    rows = con.execute("DESCRIBE SELECT * FROM delta_scan(?)", [url]).fetchall()
    declared = {c.name for c in info.columns or []}
    hidden = sorted(str(row[0]) for row in rows if str(row[0]) not in declared)
    predicates = _logical_filters(info, full_name, hidden)
    if where:
        predicates.append(f"({where})")
    query = f"SELECT {', '.join(_quote(c) for c in columns)} FROM delta_scan(?)"  # noqa: S608 -- runs locally with the caller's own credentials; see fetch()'s where= docstring
    if predicates:
        query += f" WHERE {' AND '.join(predicates)}"
    if limit is not None:
        query += f" LIMIT {int(limit)}"
    return query, [url]


def _logical_filters(info: TableInfo, full_name: str, hidden: list[str]) -> list[str]:
    """Return the row filters that turn the stored rows into the logical table."""
    query = (info.properties or {}).get(_RECONCILIATION)
    if query is None:
        if bookkeeping := [column for column in hidden if column in _FILTER_COLUMNS]:
            raise UnsupportedTable(
                f"{full_name} stores bookkeeping columns ({', '.join(bookkeeping)}) but Unity "
                f"Catalog records no {_RECONCILIATION}, so its logical rows are unknown."
            )
        return []
    text = " ".join(query.replace("`", "").split())
    words = f" {text.lower()} "
    clauses = [clause for clause in _UNSUPPORTED_CLAUSES if f" {clause} " in words]
    parts = re.split(r"\swhere\s", text, flags=re.IGNORECASE)
    selects = len(re.findall(r"\bselect\b", words))
    if clauses or selects != 1 or len(parts) > 2:
        raise _unknown_reconciliation(full_name, query)
    filters: list[str] = []
    for predicate in _conjuncts(parts[1]) if len(parts) == 2 else []:
        known = _KNOWN_FILTERS.get(_normalise(predicate))
        if known is None:
            raise _unknown_reconciliation(full_name, query)
        filters.append(known)
    return filters


def _unknown_reconciliation(full_name: str, query: str) -> UnsupportedTable:
    """Return the error for a reconciliation query that is more than the known row filters."""
    return UnsupportedTable(
        f"{full_name} defines its rows with a {_RECONCILIATION} that fetch cannot apply "
        f"faithfully, so it refuses rather than return the wrong rows: {query}"
    )


def _conjuncts(condition: str) -> list[str]:
    """Split a condition on its top-level ``AND``s."""
    parts: list[str] = []
    depth = start = 0
    for match in re.finditer(r"\(|\)|\sand\s", condition, flags=re.IGNORECASE):
        part = match.group().strip().lower()
        if part == "(":
            depth += 1
        elif part == ")":
            depth -= 1
        elif depth == 0:
            parts.append(condition[start : match.start()])
            start = match.end()
    return [*parts, condition[start:]]


def _normalise(predicate: str) -> str:
    """Return a predicate without outer parentheses, table qualifiers, case or extra spaces."""
    text = " ".join(predicate.split()).lower()
    while text.startswith("(") and text.endswith(")") and _conjuncts(text[1:-1]) == [text[1:-1]]:
        text = text[1:-1].strip()
    return re.sub(r"\b\w+\.(?=__)", "", text)


# DuckDB raises its own errors; each becomes one of this package's, with what to do about it.
@contextmanager
def _reading(full_name: str) -> Generator[None]:
    """Translate DuckDB's failures while reading a table into this package's errors."""
    try:
        yield
    except (duckdb.BinderException, duckdb.ParserException, duckdb.CatalogException) as e:
        raise Error(f"Cannot read {full_name} with these columns or this where=: {e}") from e
    except (duckdb.HTTPException, duckdb.PermissionException) as e:
        raise AccessDenied(
            f"Storage refused reading {full_name}: {e} Read credentials expire after at most "
            "an hour; fetch a smaller slice, or retry."
        ) from e
    except duckdb.Error as e:
        raise Error(
            f"Reading {full_name} failed: {e} DuckDB downloads its delta and httpfs extensions "
            "on first use, which needs internet access."
        ) from e


def _write(con: duckdb.DuckDBPyConnection, query: str, parameters: list[str], target: Path) -> Path:
    """Run ``query`` into ``target`` through a temporary file, so a failure leaves nothing."""
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, partial = tempfile.mkstemp(dir=target.parent, prefix=f"{target.name}.", suffix=".part")
    os.close(handle)
    try:
        con.execute(
            f"COPY ({query}) TO ? (FORMAT parquet, COMPRESSION zstd)", [*parameters, partial]
        )
        Path(partial).replace(target)
    finally:
        Path(partial).unlink(missing_ok=True)
    return target


def _quote(identifier: str) -> str:
    """Quote an identifier for use in a DuckDB query."""
    return '"' + identifier.replace('"', '""') + '"'


def _human(size: int) -> str:
    """Format a byte count with a binary unit, for example ``51.5 MiB``."""
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"
