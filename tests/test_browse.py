"""Browsing catalogs, schemas and tables."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from conftest import table_info
from databricks.sdk.service.catalog import CatalogInfo, SchemaInfo

import databricks_external_access as dc


def test_catalogs_and_schemas(workspace: SimpleNamespace) -> None:
    workspace.catalogs.list = lambda: [CatalogInfo(name="dev", comment="Development")]
    workspace.schemas.list = lambda catalog: [
        SchemaInfo(full_name=f"{catalog}.silver", comment=None)
    ]

    assert dc.catalogs() == [dc.Entry(name="dev", comment="Development")]
    assert dc.schemas("dev") == [dc.Entry(name="dev.silver", comment=None)]


def test_tables_and_describe_include_columns(workspace: SimpleNamespace) -> None:
    info = table_info()
    workspace.tables.list = lambda catalog, schema: (
        [info] if (catalog, schema) == ("dev", "silver") else []
    )
    workspace.tables.get = lambda _name: info
    expected = dc.Table(
        name="dev.silver.prices",
        kind="STREAMING_TABLE",
        comment="dev.silver.prices comment",
        columns=(
            dc.Column(name="ticker", type="string", comment="ticker comment"),
            dc.Column(name="price", type="string", comment="price comment"),
        ),
    )

    assert dc.tables("dev.silver") == [expected]
    assert dc.describe("dev.silver.prices") == expected


def test_tables_requires_catalog_and_schema(workspace: SimpleNamespace) -> None:
    with pytest.raises(dc.Error, match=r"catalog\.schema"):
        dc.tables("dev")


def test_a_missing_name_from_databricks_is_an_error(workspace: SimpleNamespace) -> None:
    workspace.catalogs.list = lambda: [CatalogInfo(name=None)]

    with pytest.raises(dc.Error, match="no catalog name"):
        dc.catalogs()


def test_overview_prints_a_tree_without_managed_catalogs(
    workspace: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace.catalogs.list = lambda: [
        CatalogInfo(name=n) for n in ("dev", "system", "ops", "samples")
    ]
    workspace.schemas.list = lambda catalog: [
        SchemaInfo(full_name=f"{catalog}.silver"),
        SchemaInfo(full_name=f"{catalog}.information_schema"),
    ]
    workspace.tables.list = lambda catalog, schema: [
        table_info(f"{catalog}.{schema}.prices"),
        table_info(f"{catalog}.{schema}.fx"),
    ]

    dc.overview()

    out = capsys.readouterr().out.splitlines()
    assert out[0] == "dev"
    assert out[1] == "  silver  (2 tables)"
    assert out[2].startswith("    prices")
    assert "STREAMING_TABLE" in out[2]
    assert "dev.silver.prices comment" in out[2]
    assert out[4:6] == ["ops", "  silver  (2 tables)"]
    assert len(out) == 8  # no system, samples or information_schema


def test_overview_of_a_named_catalog_includes_everything_in_it(
    workspace: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace.schemas.list = lambda catalog: [SchemaInfo(full_name=f"{catalog}.information_schema")]
    workspace.tables.list = lambda catalog, schema: []

    dc.overview("system")

    assert capsys.readouterr().out.splitlines() == [
        "system",
        "  information_schema  (0 tables)",
    ]
