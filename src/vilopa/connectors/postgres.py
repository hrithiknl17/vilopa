"""Read a live Postgres schema and sample column values for detection.

`connect` opens a read-only session with a statement timeout, so a scan can be pointed at a
production replica without risk of writes or runaway queries. Identifiers only ever reach
the database through `psycopg.sql.Identifier`. Sampled values go straight to detection and
are dropped; they are never returned.

Sampling reads the first rows the table returns (no ORDER BY), which is cheap on large
tables but not random. Columns that sampling misses are still classified by name.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

import psycopg
from psycopg import sql

from vilopa.core import detect
from vilopa.core.catalog import ColumnInfo, ForeignKey, Schema
from vilopa.core.datamap import Normalizer
from vilopa.engine.estimate import Condition, KeyCondition, RefCondition

Connection = psycopg.Connection[tuple[Any, ...]]

SAMPLED_TYPES = detect.TEXT_TYPES | {"bigint", "numeric"}
"""Types whose values can hold an identifier detection recognises (phones fit in bigint)."""
MAX_VALUE_CHARS = 2000
"""Longer values are truncated in the query, so one huge document cannot exhaust memory."""

_COLUMNS_SQL = r"""
SELECT c.table_schema, c.table_name, c.column_name,
       CASE WHEN c.data_type = 'USER-DEFINED' THEN c.udt_name ELSE c.data_type END
FROM information_schema.columns c
JOIN information_schema.tables t
  ON t.table_schema = c.table_schema AND t.table_name = c.table_name
WHERE t.table_type = 'BASE TABLE'
  AND c.table_schema NOT IN ('pg_catalog', 'information_schema')
  AND c.table_schema NOT LIKE 'pg\_%%'
  AND (%(schemas)s::text[] IS NULL OR c.table_schema = ANY (%(schemas)s::text[]))
ORDER BY c.table_schema, c.table_name, c.ordinal_position
"""


def connect(dsn: str, *, statement_timeout_ms: int = 30_000, read_only: bool = True) -> Connection:
    """Open a session. Read-only unless the caller is the executor, which writes."""
    conn = psycopg.connect(
        dsn,
        application_name="vilopa",
        options=f"-c statement_timeout={int(statement_timeout_ms)}",
    )
    conn.read_only = read_only
    return conn


def columns(conn: Connection, schemas: Sequence[str] | None = None) -> list[ColumnInfo]:
    """Every column of every ordinary table, outside the system schemas."""
    rows = conn.execute(_COLUMNS_SQL, {"schemas": list(schemas) if schemas else None})
    return [ColumnInfo(str(s), str(t), str(c), str(d)) for s, t, c, d in rows.fetchall()]


def scan(
    conn: Connection, *, schemas: Sequence[str] | None = None, sample_rows: int = 200
) -> list[detect.ColumnReport]:
    """Classify every column. `sample_rows=0` classifies by name and type only."""
    by_table: dict[tuple[str, str], list[ColumnInfo]] = {}
    for column in columns(conn, schemas):
        by_table.setdefault((column.schema, column.table), []).append(column)

    reports: list[detect.ColumnReport] = []
    for (schema, table), table_columns in by_table.items():
        names = [c.name for c in table_columns if c.data_type in SAMPLED_TYPES]
        samples = _sample(conn, schema, table, names, sample_rows) if names and sample_rows else {}
        for column in table_columns:
            values = samples.get(column.name, [])
            reports.append(
                detect.ColumnReport(column, len(values), detect.classify(column, values))
            )
    return reports


_FOREIGN_KEYS_SQL = """
SELECT c.conname, ns.nspname, cl.relname,
       ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY AS k(num, pos)
             JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.num
             ORDER BY k.pos)::text[],
       rns.nspname, rcl.relname,
       ARRAY(SELECT a.attname FROM unnest(c.confkey) WITH ORDINALITY AS k(num, pos)
             JOIN pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = k.num
             ORDER BY k.pos)::text[],
       c.confdeltype
FROM pg_constraint c
JOIN pg_class cl ON cl.oid = c.conrelid
JOIN pg_namespace ns ON ns.oid = cl.relnamespace
JOIN pg_class rcl ON rcl.oid = c.confrelid
JOIN pg_namespace rns ON rns.oid = rcl.relnamespace
WHERE c.contype = 'f'
  AND c.conparentid = 0
  AND ns.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
ORDER BY ns.nspname, cl.relname, c.conname
"""

_TABLE_COLUMNS_SQL = """
SELECT ns.nspname, cl.relname, a.attname, format_type(a.atttypid, NULL), a.attnotnull
FROM pg_attribute a
JOIN pg_class cl ON cl.oid = a.attrelid
JOIN pg_namespace ns ON ns.oid = cl.relnamespace
WHERE a.attnum > 0 AND NOT a.attisdropped
  AND cl.relkind IN ('r', 'p')
  AND ns.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
"""

_PRIMARY_KEYS_SQL = """
SELECT ns.nspname, cl.relname,
       ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY AS k(num, pos)
             JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.num
             ORDER BY k.pos)::text[]
FROM pg_constraint c
JOIN pg_class cl ON cl.oid = c.conrelid
JOIN pg_namespace ns ON ns.oid = cl.relnamespace
WHERE c.contype = 'p' AND ns.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
"""

_ON_DELETE = {
    "a": "NO ACTION",
    "r": "RESTRICT",
    "c": "CASCADE",
    "n": "SET NULL",
    "d": "SET DEFAULT",
}

BATCH_ROWS = 1000
"""Rows per DELETE or UPDATE statement, so one parameter array never grows unbounded."""


def schema_info(conn: Connection) -> Schema:
    """Foreign keys, column types, NOT NULL columns and primary keys of every non-system
    schema.

    All schemas are read, not only the mapped ones: a foreign key from an unmapped schema
    into a mapped table still blocks a delete.
    """
    foreign_keys = [
        ForeignKey(
            name=str(name),
            schema=str(schema),
            table=str(table),
            columns=tuple(columns),
            ref_schema=str(ref_schema),
            ref_table=str(ref_table),
            ref_columns=tuple(ref_columns),
            on_delete=_ON_DELETE.get(str(action), str(action)),
        )
        for name, schema, table, columns, ref_schema, ref_table, ref_columns, action in (
            conn.execute(_FOREIGN_KEYS_SQL).fetchall()
        )
    ]
    not_null: list[tuple[str, str, str]] = []
    types: dict[tuple[str, str, str], str] = {}
    for s, t, c, data_type, is_not_null in conn.execute(_TABLE_COLUMNS_SQL).fetchall():
        key = (str(s), str(t), str(c))
        types[key] = str(data_type)
        if is_not_null:
            not_null.append(key)
    primary_keys = {
        (str(s), str(t)): tuple(cols) for s, t, cols in conn.execute(_PRIMARY_KEYS_SQL).fetchall()
    }
    return Schema.build(foreign_keys, not_null, primary_keys, types)


def normalize_sql(column: sql.Composable, how: Normalizer) -> sql.Composable:
    """The SQL twin of `vilopa.core.plan.normalize`. Keep the two in step."""
    text = sql.SQL("{}::text").format(column)
    if how is Normalizer.EMAIL:
        return sql.SQL("lower(btrim({}))").format(text)
    if how is Normalizer.IN_MOBILE:
        return sql.SQL("right(regexp_replace({}, '[^0-9]', '', 'g'), 10)").format(text)
    return text


class Source:
    """Row access for the estimator and the executor (`vilopa.engine.execute.Target`).

    Reads compare key columns against parameter arrays cast to the column's own type when
    `schema` knows it, so primary-key and foreign-key indexes are used. Writes only ever
    address rows by primary key, or by the foreign key being detached. The caller owns the
    transaction.
    """

    def __init__(self, conn: Connection, schema: Schema | None = None) -> None:
        self.conn = conn
        self.schema = schema or Schema()

    # --- reads ---

    def select(
        self,
        table_ref: str,
        columns: Sequence[str],
        conditions: Sequence[Condition],
        *,
        lock: bool = False,
    ) -> list[tuple[str | None, ...]]:
        if not conditions:
            return []
        params: list[Any] = []
        clauses = [self._condition(table_ref, c, params) for c in conditions]
        selected = (
            sql.SQL(", ").join(sql.SQL("{}::text").format(sql.Identifier(c)) for c in columns)
            if columns
            else sql.SQL("1")
        )
        query = sql.SQL("SELECT {} FROM {} WHERE {}{}").format(
            selected,
            _table(table_ref),
            sql.SQL(" OR ").join(clauses),
            sql.SQL(" FOR UPDATE") if lock else sql.SQL(""),
        )
        rows = self.conn.execute(query, params).fetchall()
        if not columns:
            return [() for _ in rows]
        return [tuple(None if v is None else str(v) for v in row) for row in rows]

    def total(self, table_ref: str) -> int:
        _, schema, table = table_ref.split(".")
        row = self.conn.execute(
            "SELECT c.reltuples FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = %s AND c.relname = %s",
            (schema, table),
        ).fetchone()
        if row and row[0] is not None and float(row[0]) > 0:
            return int(row[0])
        exact = self.conn.execute(
            sql.SQL("SELECT count(*) FROM {}").format(_table(table_ref))
        ).fetchone()
        return int(exact[0]) if exact else 0

    def column_type(self, table_ref: str, column: str) -> str | None:
        _, schema, table = table_ref.split(".")
        return self.schema.column_types.get((schema, table, column))

    def primary_key(self, table_ref: str) -> tuple[str, ...] | None:
        _, schema, table = table_ref.split(".")
        return self.schema.primary_keys.get((schema, table))

    def count_identifier(
        self, table_ref: str, column: str, how: Normalizer, value: str, *, contains: bool
    ) -> int:
        """Rows whose column holds the identifier: equal after normalising, or, with
        `contains`, anywhere inside the text (digits only, for a mobile number)."""
        col = sql.Identifier(column)
        if not contains:
            test = sql.SQL("{} = %s").format(normalize_sql(col, how))
        elif how is Normalizer.IN_MOBILE:
            test = sql.SQL("strpos(regexp_replace({}::text, '[^0-9]', '', 'g'), %s) > 0").format(
                col
            )
        else:
            test = sql.SQL("strpos(lower({}::text), lower(%s)) > 0").format(col)
        query = sql.SQL("SELECT count(*) FROM {} WHERE {}").format(_table(table_ref), test)
        row = self.conn.execute(query, (value,)).fetchone()
        return int(row[0]) if row else 0

    # --- writes ---

    def delete(
        self, table_ref: str, key_columns: Sequence[str], keys: Sequence[tuple[str, ...]]
    ) -> int:
        changed = 0
        for batch in _batches(keys):
            params: list[Any] = []
            where = self._condition(table_ref, RefCondition(tuple(key_columns), batch), params)
            query = sql.SQL("DELETE FROM {} WHERE {}").format(_table(table_ref), where)
            changed += self.conn.execute(query, params).rowcount
        return changed

    def update(
        self,
        table_ref: str,
        key_columns: Sequence[str],
        keys: Sequence[tuple[str, ...]],
        changes: Mapping[str, str | None],
    ) -> int:
        # A replacement value only overwrites a value: NULL stays NULL, so pseudonymising
        # never invents data for a person who had none.
        assignments = sql.SQL(", ").join(
            sql.SQL("{} = NULL").format(sql.Identifier(c))
            if value is None
            else sql.SQL("{0} = CASE WHEN {0} IS NULL THEN NULL ELSE %s END").format(
                sql.Identifier(c)
            )
            for c, value in changes.items()
        )
        changed = 0
        for batch in _batches(keys):
            params: list[Any] = [v for v in changes.values() if v is not None]
            where = self._condition(table_ref, RefCondition(tuple(key_columns), batch), params)
            query = sql.SQL("UPDATE {} SET {} WHERE {}").format(
                _table(table_ref), assignments, where
            )
            changed += self.conn.execute(query, params).rowcount
        return changed

    def detach(
        self, table_ref: str, columns: Sequence[str], refs: Sequence[tuple[str, ...]]
    ) -> int:
        assignments = sql.SQL(", ").join(
            sql.SQL("{} = NULL").format(sql.Identifier(c)) for c in columns
        )
        changed = 0
        for batch in _batches(refs):
            params: list[Any] = []
            where = self._condition(table_ref, RefCondition(tuple(columns), batch), params)
            query = sql.SQL("UPDATE {} SET {} WHERE {}").format(
                _table(table_ref), assignments, where
            )
            changed += self.conn.execute(query, params).rowcount
        return changed

    # --- helpers ---

    def _condition(self, table_ref: str, condition: Condition, params: list[Any]) -> sql.Composable:
        if isinstance(condition, KeyCondition):
            params.append(list(condition.values))
            return sql.SQL("{} = ANY (%s::text[])").format(
                normalize_sql(sql.Identifier(condition.column), condition.normalize)
            )
        _, schema, table = table_ref.split(".")
        lefts: list[sql.Composable] = []
        arrays: list[sql.Composable] = []
        for i, column in enumerate(condition.columns):
            data_type = self.schema.column_types.get((schema, table, column))
            if data_type is None:
                lefts.append(sql.SQL("{}::text").format(sql.Identifier(column)))
                arrays.append(sql.SQL("%s::text[]"))
            else:
                lefts.append(sql.Identifier(column))
                arrays.append(sql.SQL("%s::{}[]").format(_type_name(data_type)))
            params.append([v[i] for v in condition.values])
        if len(lefts) == 1:
            return sql.SQL("{} = ANY ({})").format(lefts[0], arrays[0])
        return sql.SQL("({}) IN (SELECT * FROM unnest({}))").format(
            sql.SQL(", ").join(lefts), sql.SQL(", ").join(arrays)
        )


_TYPE_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_ ."]*$')


def _type_name(data_type: str) -> sql.Composable:
    """A type name read from the database's own catalog (format_type), checked anyway."""
    if not _TYPE_NAME.match(data_type):
        raise ValueError(f"unexpected type name {data_type!r}")
    return sql.SQL(data_type)


def _table(table_ref: str) -> sql.Composable:
    _, schema, table = table_ref.split(".")
    return sql.Identifier(schema, table)


def _batches(keys: Sequence[tuple[str, ...]]) -> list[tuple[tuple[str, ...], ...]]:
    return [tuple(keys[i : i + BATCH_ROWS]) for i in range(0, len(keys), BATCH_ROWS)]


def _sample(
    conn: Connection, schema: str, table: str, names: Sequence[str], limit: int
) -> dict[str, list[str]]:
    query = sql.SQL("SELECT {} FROM {} LIMIT {}").format(
        sql.SQL(", ").join(
            sql.SQL("left({}::text, {})").format(sql.Identifier(name), sql.Literal(MAX_VALUE_CHARS))
            for name in names
        ),
        sql.Identifier(schema, table),
        sql.Literal(limit),
    )
    out: dict[str, list[str]] = {name: [] for name in names}
    try:
        # A savepoint, so one unreadable table does not abort the whole scan.
        with conn.transaction():
            for row in conn.execute(query):
                for name, value in zip(names, row, strict=True):
                    if value is not None:
                        out[name].append(value)
    except psycopg.errors.InsufficientPrivilege:
        return {}
    return out
