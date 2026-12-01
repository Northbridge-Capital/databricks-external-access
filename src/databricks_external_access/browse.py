"""Discover the catalogs, schemas and tables the signed-in user can see."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from databricks.sdk.service.catalog import TableInfo
from pydantic import Field

from ._model import FrozenModel
from ._workspace import client, explain, required, table_info, table_kind
from .errors import Error

# Databricks-managed catalogs that `overview()` skips unless asked for by name.
_MANAGED = {"system", "samples"}
_COMMENT_WIDTH = 70


class Entry(FrozenModel):
    """A catalog or schema, named by its full dotted name."""

    name: str = Field(description="Full dotted name, for example ``dev`` or ``dev.silver``.")
    comment: str | None = Field(description="Description, if any.")


class Column(FrozenModel):
    """A table column."""

    name: str = Field(description="Column name.")
    type: str = Field(description="Data type as Unity Catalog reports it, for example ``string``.")
    comment: str | None = Field(description="Description, if any.")


class Table(FrozenModel):
    """A table and its columns."""

    name: str = Field(description="Full table name, for example ``dev.silver.options``.")
    kind: str = Field(description="Table kind, for example ``MANAGED`` or ``STREAMING_TABLE``.")
    comment: str | None = Field(description="Description, if any.")
    columns: tuple[Column, ...] = Field(description="The table's columns, in order.")


def catalogs() -> list[Entry]:
    """List the catalogs you can see.

    Returns
    -------
    One entry per catalog.

    Raises
    ------
    NotSignedIn
        Databricks rejected your sign-in.
    AccessDenied
        You lack permission to list them.
    Error
        No workspace is configured.
    """
    with explain("listing catalogs"):
        found = client().catalogs.list()
        return [Entry(name=required(c.name, "catalog name"), comment=c.comment) for c in found]


def schemas(catalog: str) -> list[Entry]:
    """List the schemas of one catalog.

    Parameters
    ----------
    catalog
        Catalog name, for example ``dev``.

    Returns
    -------
    One entry per schema, named ``catalog.schema``.

    Raises
    ------
    NotSignedIn
        Databricks rejected your sign-in.
    AccessDenied
        You lack permission to list the catalog's schemas.
    NotFound
        The catalog does not exist, or you cannot see it.
    Error
        No workspace is configured.
    """
    with explain(f"listing schemas in {catalog}"):
        found = client().schemas.list(catalog)
        return [
            Entry(name=required(s.full_name, f"schema name in {catalog}"), comment=s.comment)
            for s in found
        ]


def tables(schema: str) -> list[Table]:
    """List the tables of one schema, with their columns.

    Parameters
    ----------
    schema
        Schema name, ``catalog.schema``.

    Returns
    -------
    One table per table in the schema.

    Raises
    ------
    NotSignedIn
        Databricks rejected your sign-in.
    AccessDenied
        You lack permission to list the schema's tables.
    NotFound
        The schema does not exist, or you cannot see it.
    Error
        ``schema`` is not of the form ``catalog.schema``, or no workspace is configured.
    """
    catalog, _, name = schema.partition(".")
    if not name:
        raise Error(f"Expected a schema as 'catalog.schema', got {schema!r}.")
    with explain(f"listing tables in {schema}"):
        return [_to_table(t) for t in client().tables.list(catalog, name)]


def overview(catalog: str | None = None) -> None:
    """Print every catalog, schema and table you can see as a tree.

    Lists the schemas in parallel.

    Parameters
    ----------
    catalog
        Catalog to show, including its ``information_schema``. Default: every catalog except
        ``system`` and ``samples``, without ``information_schema``.

    Raises
    ------
    NotSignedIn
        Databricks rejected your sign-in.
    AccessDenied
        You lack permission to list something in the tree.
    NotFound
        ``catalog`` does not exist, or you cannot see it.
    Error
        No workspace is configured.
    """
    names = [catalog] if catalog else [c.name for c in catalogs() if c.name not in _MANAGED]
    # One request per schema, all network-bound, so a large workspace is listed in parallel.
    with ThreadPoolExecutor(max_workers=8) as pool:
        schema_names = {
            name: [s.name for s in found if catalog or not s.name.endswith(".information_schema")]
            for name, found in zip(names, pool.map(schemas, names), strict=True)
        }
        every_schema = [s for found in schema_names.values() for s in found]
        listing = dict(zip(every_schema, pool.map(tables, every_schema), strict=True))
    print(_render(schema_names, listing))


def _render(schema_names: dict[str, list[str]], listing: dict[str, list[Table]]) -> str:
    """Render the schema listing as an indented tree."""
    lines: list[str] = []
    for catalog, found_schemas in schema_names.items():
        lines.append(catalog)
        for schema in found_schemas:
            found = listing[schema]
            lines.append(f"  {schema.removeprefix(catalog + '.')}  ({len(found)} tables)")
            for table in found:
                comment = (table.comment or "").strip().splitlines()[:1]
                short = comment[0][:_COMMENT_WIDTH] if comment else ""
                lines.append(
                    f"    {table.name.rsplit('.', 1)[-1]:40} {table.kind:18} {short}".rstrip()
                )
    return "\n".join(lines)


def describe(name: str) -> Table:
    """Describe one table.

    Parameters
    ----------
    name
        Full table name, ``catalog.schema.table``.

    Returns
    -------
    The table, with its columns.

    Raises
    ------
    NotSignedIn
        Databricks rejected your sign-in.
    AccessDenied
        You lack permission to see the table.
    NotFound
        The table does not exist, or you cannot see it.
    Error
        No workspace is configured.
    """
    return _to_table(table_info(name))


def _to_table(info: TableInfo) -> Table:
    """Convert Unity Catalog table info to a ``Table``."""
    name = required(info.full_name, "table name")
    columns = tuple(
        Column(
            name=required(c.name, f"column name in {name}"),
            type=required(c.type_text, f"column type in {name}"),
            comment=c.comment,
        )
        for c in info.columns or []
    )
    return Table(name=name, kind=table_kind(info), comment=info.comment, columns=columns)
