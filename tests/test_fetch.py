"""Fetching a table or a slice to Parquet: logical rows, slices, errors and partial files."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
from conftest import APPLY_CHANGES, RECONCILIATION, SECRET, raises, serve, table_info
from databricks.sdk.errors import BadRequest, PermissionDenied
from databricks.sdk.service.catalog import DataSourceFormat, TableType
from deltalake import write_deltalake

import databricks_external_access as dc
from databricks_external_access.fetch import _human


def read(path: Path, sql: str = "SELECT * FROM {}") -> list[tuple[object, ...]]:
    return duckdb.connect().execute(sql.format(f"'{path.as_posix()}'")).fetchall()


def test_fetch_writes_the_logical_table(
    workspace: SimpleNamespace,
    delta_table: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    serve(workspace, table_info(properties=APPLY_CHANGES), delta_table)

    path = dc.fetch("dev.silver.prices", dest=tmp_path / "out")

    assert path == tmp_path / "out" / "dev.silver.prices.parquet"
    # Bookkeeping columns are hidden; the deleted and expectation-failing rows are dropped.
    assert read(path, "SELECT * FROM {} ORDER BY ticker") == [("AAA", "1"), ("DDD", "4")]
    output = capsys.readouterr()
    assert "dev.silver.prices: 1 Parquet files" in output.err
    assert SECRET not in output.out + output.err


def test_output_is_named_after_the_canonical_table_name(
    workspace: SimpleNamespace, delta_table: Path, tmp_path: Path
) -> None:
    serve(workspace, table_info(name="dev.silver.prices", properties=APPLY_CHANGES), delta_table)

    path = dc.fetch("`dev`.`silver`.`PRICES`", dest=tmp_path / "out")

    assert path.name == "dev.silver.prices.parquet"  # not the caller's spelling, never a path


def test_fetch_slice(workspace: SimpleNamespace, delta_table: Path, tmp_path: Path) -> None:
    serve(workspace, table_info(properties=APPLY_CHANGES), delta_table)

    path = dc.fetch("dev.silver.prices", columns=["price"], where="ticker = 'DDD'", dest=tmp_path)

    assert read(path) == [("4",)]
    assert len(read(dc.fetch("dev.silver.prices", limit=1, dest=tmp_path))) == 1


def test_table_without_bookkeeping_columns_is_read_whole(
    workspace: SimpleNamespace, tmp_path: Path
) -> None:
    import pyarrow as pa

    storage = tmp_path / "plain"
    write_deltalake(storage, pa.table({"ticker": ["AAA", "BBB"], "price": ["1", "2"]}))
    serve(workspace, table_info(kind=TableType.MANAGED, fmt=DataSourceFormat.DELTA), storage)

    path = dc.fetch("dev.silver.prices", dest=tmp_path)

    assert len(read(path)) == 2


def test_empty_table(
    workspace: SimpleNamespace, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import pyarrow as pa

    storage = tmp_path / "empty"
    write_deltalake(
        storage, pa.table({"ticker": pa.array([], pa.string()), "price": pa.array([], pa.string())})
    )
    serve(workspace, table_info(), storage)

    path = dc.fetch("dev.silver.prices", dest=tmp_path)

    assert read(path) == []
    assert "0 Parquet files, 0.0 B" in capsys.readouterr().err


def test_size_is_reported_before_data_is_read(
    workspace: SimpleNamespace,
    delta_table: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    serve(workspace, table_info(properties=APPLY_CHANGES), delta_table)

    with pytest.raises(dc.Error):
        dc.fetch("dev.silver.prices", where="no_such_column = 1", dest=tmp_path / "out")

    assert "Parquet files" in capsys.readouterr().err


def test_a_failed_fetch_leaves_no_partial_file(
    workspace: SimpleNamespace, delta_table: Path, tmp_path: Path
) -> None:
    serve(workspace, table_info(properties=APPLY_CHANGES), delta_table)

    with pytest.raises(dc.Error):
        dc.fetch("dev.silver.prices", where="price / 0 > 'x'", dest=tmp_path / "out")

    assert list((tmp_path / "out").glob("*")) == []


@pytest.mark.parametrize(
    ("slice_", "message"),
    [
        ({"where": "no_such_column = 1"}, "with these columns or this where="),
        ({"where": "ticker = "}, "with these columns or this where="),
        ({"columns": ["nope"]}, "with these columns or this where="),
        ({"columns": []}, "No columns to fetch"),
    ],
)
def test_a_bad_slice_is_a_package_error(
    workspace: SimpleNamespace,
    delta_table: Path,
    tmp_path: Path,
    slice_: dict[str, object],
    message: str,
) -> None:
    serve(workspace, table_info(properties=APPLY_CHANGES), delta_table)

    with pytest.raises(dc.Error, match=message):
        dc.fetch("dev.silver.prices", dest=tmp_path, **slice_)  # type: ignore[arg-type]


def test_only_the_recorded_filters_are_applied(
    workspace: SimpleNamespace, delta_table: Path, tmp_path: Path
) -> None:
    deletes_only = {RECONCILIATION: "SELECT * FROM t WHERE (`t`.__DeleteVersion IS NULL)"}
    serve(workspace, table_info(properties=deletes_only), delta_table)

    path = dc.fetch("dev.silver.prices", dest=tmp_path)

    # Only the deleted row goes; the expectation-failing row stays, as the table defines.
    assert read(path, "SELECT ticker FROM {} ORDER BY ticker") == [("AAA",), ("CCC",), ("DDD",)]


@pytest.mark.parametrize(
    "query",
    [
        "SELECT * FROM t WHERE __DeleteVersion IS NULL AND __START_AT IS NOT NULL",
        "SELECT * FROM t JOIN u ON t.k = u.k WHERE __DeleteVersion IS NULL",
        "SELECT * FROM (SELECT * FROM t) WHERE __DeleteVersion IS NULL",
        "SELECT k, max(v) FROM t GROUP BY k",
    ],
)
def test_a_reconciliation_query_beyond_known_filters_is_refused(
    workspace: SimpleNamespace, delta_table: Path, tmp_path: Path, query: str
) -> None:
    serve(workspace, table_info(properties={RECONCILIATION: query}), delta_table)

    with pytest.raises(dc.UnsupportedTable, match="refuses rather than return the wrong rows"):
        dc.fetch("dev.silver.prices", dest=tmp_path / "out")

    assert list((tmp_path / "out").glob("*")) == []


def test_helper_columns_of_a_materialized_view_are_dropped(
    workspace: SimpleNamespace, tmp_path: Path
) -> None:
    import pyarrow as pa

    storage = tmp_path / "view"
    write_deltalake(
        storage,
        pa.table({"ticker": ["AAA"], "price": ["1"], "__DECOMP_GENERATED_count_0": [1]}),
    )
    serve(workspace, table_info(kind=TableType.MATERIALIZED_VIEW), storage)

    path = dc.fetch("dev.silver.prices", dest=tmp_path)

    assert read(path) == [("AAA", "1")]


def test_bookkeeping_columns_without_a_reconciliation_query_are_refused(
    workspace: SimpleNamespace, delta_table: Path, tmp_path: Path
) -> None:
    serve(workspace, table_info(), delta_table)

    with pytest.raises(dc.UnsupportedTable, match="__DeleteVersion, __MEETS_DROP_EXPECTATIONS"):
        dc.fetch("dev.silver.prices", dest=tmp_path)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("region", "no metastore region"),
        ("full_name", "no full name"),
        ("columns", "No columns to fetch"),
    ],
)
def test_missing_values_from_databricks_are_errors(
    workspace: SimpleNamespace, delta_table: Path, tmp_path: Path, change: str, message: str
) -> None:
    info = table_info(properties=APPLY_CHANGES)
    if change == "full_name":
        info.full_name = None
    if change == "columns":
        info.columns = []
    serve(workspace, info, delta_table)
    if change == "region":
        workspace.metastores.summary = lambda: SimpleNamespace(region=None)

    with pytest.raises(dc.Error, match=message):
        dc.fetch("dev.silver.prices", dest=tmp_path)


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (duckdb.HTTPException("HTTP 403 Forbidden"), dc.AccessDenied),
        (duckdb.IOException("Failed to download extension delta"), dc.Error),
    ],
)
def test_storage_and_extension_failures_are_package_errors(
    failure: duckdb.Error, error: type[dc.Error]
) -> None:
    from databricks_external_access.fetch import _reading

    with pytest.raises(error, match=r"dev\.silver\.prices"), _reading("dev.silver.prices"):
        raise failure


@pytest.mark.parametrize(
    ("kind", "fmt"),
    [
        (TableType.VIEW, None),
        (TableType.MANAGED, DataSourceFormat.DELTASHARING),
        (TableType.EXTERNAL, DataSourceFormat.PARQUET),
    ],
)
def test_unsupported_tables_are_rejected_before_asking_for_credentials(
    workspace: SimpleNamespace, tmp_path: Path, kind: TableType, fmt: DataSourceFormat | None
) -> None:
    workspace.tables.get = lambda _name: table_info(kind=kind, fmt=fmt)

    with pytest.raises(dc.UnsupportedTable, match="cannot be fetched"):
        dc.fetch("dev.silver.prices", dest=tmp_path)


def test_pipeline_table_without_external_metadata(
    workspace: SimpleNamespace, tmp_path: Path
) -> None:
    workspace.tables.get = lambda _name: table_info()
    workspace.temporary_table_credentials.generate_temporary_table_credentials = raises(
        BadRequest("Request URL is required for table type STREAMING_TABLE.")
    )

    with pytest.raises(dc.UnsupportedTable, match=r"pipelines\.externalMetadata\.enabled=true"):
        dc.fetch("dev.silver.prices", dest=tmp_path)


def test_missing_grant(workspace: SimpleNamespace, tmp_path: Path) -> None:
    workspace.tables.get = lambda _name: table_info()
    workspace.temporary_table_credentials.generate_temporary_table_credentials = raises(
        PermissionDenied("Principal 'x' does not have EXTERNAL USE SCHEMA on Schema 'dev.silver'.")
    )

    with pytest.raises(dc.AccessDenied, match="EXTERNAL USE SCHEMA"):
        dc.fetch("dev.silver.prices", dest=tmp_path)


def test_non_aws_credentials(workspace: SimpleNamespace, tmp_path: Path) -> None:
    from databricks.sdk.service.catalog import GenerateTemporaryTableCredentialResponse

    workspace.tables.get = lambda _name: table_info()
    workspace.temporary_table_credentials.generate_temporary_table_credentials = lambda **_: (
        GenerateTemporaryTableCredentialResponse(url="s3://x", aws_temp_credentials=None)
    )

    with pytest.raises(dc.UnsupportedTable, match="only AWS"):
        dc.fetch("dev.silver.prices", dest=tmp_path)


def test_human_sizes() -> None:
    assert [_human(n) for n in (0, 1023, 1024, 5 * 1024**2, 3 * 1024**4)] == [
        "0.0 B",
        "1023.0 B",
        "1.0 KiB",
        "5.0 MiB",
        "3.0 TiB",
    ]
