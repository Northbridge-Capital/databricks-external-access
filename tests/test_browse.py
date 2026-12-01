"""Browsing catalogs, schemas and tables, signing in, and translating Databricks errors."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import raises, table_info
from databricks.sdk.errors import NotFound, PermissionDenied, Unauthenticated
from databricks.sdk.errors.base import DatabricksError
from databricks.sdk.service.catalog import CatalogInfo, SchemaInfo

import databricks_external_access as dc
from databricks_external_access import _workspace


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


@pytest.mark.parametrize(
    ("failure", "error", "expected"),
    [
        (Unauthenticated("token invalid"), dc.NotSignedIn, "databricks-sdk-py/oauth"),
        (PermissionDenied("no access"), dc.AccessDenied, "EXTERNAL USE SCHEMA"),
        (NotFound("gone"), dc.NotFound, "cannot see"),
    ],
)
def test_databricks_failures_become_actionable_errors(
    workspace: SimpleNamespace, failure: Exception, error: type[dc.Error], expected: str
) -> None:
    workspace.catalogs.list = raises(failure)

    with pytest.raises(error, match=expected) as raised:
        dc.catalogs()

    assert isinstance(raised.value, dc.Error)


def test_any_other_databricks_failure_is_a_package_error(workspace: SimpleNamespace) -> None:
    workspace.catalogs.list = raises(DatabricksError("internal hiccup"))

    with pytest.raises(dc.Error, match="Databricks failed while listing catalogs: internal hiccup"):
        dc.catalogs()


def test_a_missing_name_from_databricks_is_an_error(workspace: SimpleNamespace) -> None:
    workspace.catalogs.list = lambda: [CatalogInfo(name=None)]

    with pytest.raises(dc.Error, match="no catalog name"):
        dc.catalogs()


def test_error_drops_sdk_config_diagnostics(workspace: SimpleNamespace) -> None:
    failure = PermissionDenied("No SELECT on dev.x. Config: host=https://h, account_id=a")
    workspace.catalogs.list = raises(failure)

    with pytest.raises(dc.AccessDenied) as error:
        dc.catalogs()

    assert "No SELECT on dev.x." in str(error.value)
    assert "account_id" not in str(error.value)


@pytest.fixture
def saved_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config" / "host"
    monkeypatch.setattr(_workspace, "SAVED_HOST", str(path))
    monkeypatch.delenv("DATABRICKS_HOST", raising=False)
    _workspace.client.cache_clear()
    return path


def test_login_saves_the_workspace_and_signs_in(
    saved_host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signed_in_to: list[str] = []
    monkeypatch.setattr(
        _workspace, "WorkspaceClient", lambda host, auth_type: signed_in_to.append(host)
    )

    dc.login("dbc-1.cloud.databricks.com/")

    assert signed_in_to == ["https://dbc-1.cloud.databricks.com"]
    assert saved_host.read_text() == "https://dbc-1.cloud.databricks.com\n"
    _workspace.client.cache_clear()
    assert _workspace._host() == "https://dbc-1.cloud.databricks.com"


@pytest.mark.parametrize(
    ("given", "saved"),
    [
        ("data.example.com", "https://data.example.com"),
        ("https://data.example.com/", "https://data.example.com"),
        ("https://data.example.com:8443", "https://data.example.com:8443"),
        ("https://example.com/databricks", "https://example.com/databricks"),
    ],
)
def test_custom_workspace_urls_are_accepted(
    saved_host: Path, monkeypatch: pytest.MonkeyPatch, given: str, saved: str
) -> None:
    monkeypatch.setattr(_workspace, "WorkspaceClient", lambda host, auth_type: None)

    dc.login(given)

    assert saved_host.read_text() == saved + "\n"


@pytest.mark.parametrize("host", ["http://dbc-1.cloud.databricks.com", "ftp://x"])
def test_workspace_url_must_use_https(saved_host: Path, host: str) -> None:
    with pytest.raises(dc.Error, match="https://"):
        dc.login(host)

    assert not saved_host.exists()


def test_failed_login_keeps_the_previous_workspace(
    saved_host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved_host.parent.mkdir()
    saved_host.write_text("https://good\n")
    monkeypatch.setattr(_workspace, "WorkspaceClient", raises(ValueError("sign-in failed")))

    with pytest.raises(dc.NotSignedIn, match="sign-in failed"):
        dc.login("https://typo")

    assert saved_host.read_text() == "https://good\n"


def test_environment_overrides_the_saved_workspace(
    saved_host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved_host.parent.mkdir()
    saved_host.write_text("https://saved\n")
    monkeypatch.setenv("DATABRICKS_HOST", "https://from-env/")

    assert _workspace._host() == "https://from-env"


def test_no_workspace_explains_how_to_configure(saved_host: Path) -> None:
    with pytest.raises(dc.Error, match=r"login\("):
        _workspace.client()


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
