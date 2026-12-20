"""Find a plan's target rows, and count what the plan would touch without changing anything.

`resolve` walks the plan's resolve phase parent first: each table's target rows are found
from the identifiers and from the key values already read from its parents' targets. Only
key columns are read, as text; nothing else leaves the database. It works across
connectors, because parent keys travel as values. The executor calls it too, asking for
primary keys and row locks, so the dry run and the real run find the same rows the same way.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from vilopa.core.datamap import Normalizer
from vilopa.core.plan import Estimate, Plan, StepKind, normalize


@dataclass(frozen=True)
class KeyCondition:
    """The column, normalised, is one of `values`."""

    column: str
    normalize: Normalizer
    values: tuple[str, ...]


@dataclass(frozen=True)
class RefCondition:
    """The columns form one of the `values` tuples (compared as the column's type)."""

    columns: tuple[str, ...]
    values: tuple[tuple[str, ...], ...]


Condition = KeyCondition | RefCondition
Row = tuple[str | None, ...]
Keys = tuple[str, ...]


class Source(Protocol):
    """Read access to one connector."""

    def select(
        self,
        table_ref: str,
        columns: Sequence[str],
        conditions: Sequence[Condition],
        *,
        lock: bool = False,
    ) -> list[Row]:
        """Rows matching any condition, each selected column as text (None for NULL).
        With `lock`, the rows stay locked against other writers until the transaction ends."""

    def total(self, table_ref: str) -> int:
        """Rows in the table. May be the database's estimate on large tables."""


@dataclass
class Snapshot:
    """Every table's target rows, read before anything changes."""

    columns: dict[str, list[str]] = field(default_factory=dict)
    rows: dict[str, list[Row]] = field(default_factory=dict)

    def count(self, table: str) -> int:
        return len(self.rows.get(table, ()))

    def values(self, table: str, columns: Sequence[str]) -> list[Keys]:
        """Distinct non-null value tuples of `columns` among the table's targets, sorted."""
        position = {c: i for i, c in enumerate(self.columns.get(table, ()))}
        out: set[Keys] = set()
        for row in self.rows.get(table, ()):
            value = tuple(row[position[c]] for c in columns)
            if all(v is not None for v in value):
                out.add(tuple(str(v) for v in value))
        return sorted(out)


def resolve(
    plan: Plan,
    principal: Mapping[str, Sequence[str]],
    sources: Mapping[str, Source],
    *,
    extra: Mapping[str, Sequence[str]] | None = None,
    lock: Collection[str] = (),
) -> Snapshot:
    """Read every table's targets. `extra` adds columns to read per table (primary keys,
    for the executor); tables in `lock` are read with row locks."""
    needed: dict[str, list[str]] = {}

    def need(table: str, columns: Sequence[str]) -> None:
        current = needed.setdefault(table, [])
        current.extend(c for c in columns if c not in current)

    for r in plan.resolve:
        for edge in r.via:
            need(edge.parent, edge.ref_columns)
    for step in plan.steps:
        if step.edge is not None:
            need(step.edge.parent, step.edge.ref_columns)
    for table, columns in (extra or {}).items():
        need(table, columns)
    root = plan.resolve[0].table if plan.resolve else None
    root_keys = {k.key: k for k in plan.resolve[0].keys} if plan.resolve else {}
    match_keys = sorted({k.key for r in plan.resolve[1:] for k in r.keys})
    if root is not None:
        need(root, [root_keys[key].column for key in match_keys])

    snapshot = Snapshot()
    from_root: dict[str, set[str]] = {}
    for r in plan.resolve:
        conditions: list[Condition] = []
        for km in r.keys:
            values = set(principal.get(km.key, ()))
            if r.table != root:
                values |= from_root.get(km.key, set())
            if values:
                conditions.append(KeyCondition(km.column, km.normalize, tuple(sorted(values))))
        for edge in r.via:
            refs = snapshot.values(edge.parent, edge.ref_columns)
            if refs:
                conditions.append(RefCondition(edge.columns, tuple(refs)))

        columns = needed.get(r.table, [])
        snapshot.columns[r.table] = columns
        snapshot.rows[r.table] = (
            _source(sources, r.table).select(r.table, columns, conditions, lock=r.table in lock)
            if conditions
            else []
        )
        if r.table == root:
            for key in match_keys:
                km = root_keys[key]
                from_root[key] = {
                    normalize(v[0], km.normalize) for v in snapshot.values(root, [km.column])
                }
    return snapshot


def estimate(
    plan: Plan, principal: Mapping[str, Sequence[str]], sources: Mapping[str, Source]
) -> Estimate:
    """Count targets per table and rows per detach step.

    `principal` maps key name to normalised values, as `plan.parse_principal` returns.
    """
    snapshot = resolve(plan, principal, sources)
    detach: dict[int, int] = {}
    for i, step in enumerate(plan.steps):
        if step.kind is StepKind.DETACH and step.edge is not None:
            refs = snapshot.values(step.edge.parent, step.edge.ref_columns)
            if not refs:
                detach[i] = 0
                continue
            condition = RefCondition(step.edge.columns, tuple(refs))
            detach[i] = len(_source(sources, step.table).select(step.table, [], [condition]))
    targets = {r.table: snapshot.count(r.table) for r in plan.resolve}
    totals = {table: _source(sources, table).total(table) for table in sorted(targets)}
    return Estimate(targets, totals, detach)


def _source(sources: Mapping[str, Source], table_ref: str) -> Source:
    return sources[table_ref.split(".", 1)[0]]
