"""Draft a data map from a scan of a live database, for a person to review.

Writing the map by hand is the slowest step before anything else works, so `vilopa init`
writes a first version. It is deliberately a draft, and says so in the file:

* The root (the table whose row is the person) is the table with a high-confidence email or
  phone column, a single-column primary key, and the most tables pointing at it. When two
  tables tie, the caller must choose.
* Mapped tables are every table that reaches the root through foreign keys, plus every
  table that holds personal data. Children of mapped tables are always mapped, because the
  planner refuses to delete rows that unmapped tables still point at.
* A key column named after the root (`customer_id` for `customers`) with no foreign key
  becomes a relation marked as guessed.
* A table holding personal data that nothing links to the root is matched on its email
  column when it has one. Otherwise it is left unreachable, and `vilopa plan` says so.
* Tables whose name looks like a financial record (invoices, payments, transactions,
  ledgers, refunds, audit logs) are kept, with a TODO retain block: deleting them by
  default is the worst mistake a draft could make. Tables those kept rows point at
  (orders) are kept too, with the person's data cleared and their links to deleted rows
  set to NULL. A kept record that points straight at the person keeps its own data and has
  that link cleared. Whether and how long to keep anything is a legal judgment the scan
  cannot make, so the person must confirm each one.
* Every other table is set to `erase: delete_row`. A table with no personal data whose
  parents are all kept is left out: there is nothing in it to erase.

Only findings at or above the threshold become mapped columns, so `vilopa lint` passes on
the database the draft was made from. Weaker findings appear as `# maybe` comments.
Like a scan report, the draft holds names, categories and counts, never values.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum

import yaml

from vilopa.core import datamap
from vilopa.core.catalog import Schema
from vilopa.core.datamap import Normalizer, PiiCategory
from vilopa.core.detect import KEY_TYPES, ColumnReport, Confidence, Finding

SCHEMA_URL = "https://raw.githubusercontent.com/hrithiknl17/vilopa/main/schemas/datamap.schema.json"

TableKey = tuple[str, str]
"""(schema, table)."""
Mapped = Callable[[ColumnReport], Finding | None]

_INTEGER_TYPES = frozenset({"smallint", "integer", "bigint"})
_TEXT_TYPES = frozenset({"text", "character varying", "character", "citext"})
# Words in a table name (singular) that suggest a record the law usually makes you keep.
_KEEP_WORDS = frozenset(
    {
        "invoice",
        "payment",
        "transaction",
        "txn",
        "ledger",
        "refund",
        "receipt",
        "settlement",
        "payout",
        "audit",
    }
)
# ...unless the name says it holds the person's settings, not a record (payment_methods).
_NOT_RECORD_WORDS = frozenset({"method", "preference", "setting", "token", "card"})
KEEP_PERIOD = "P8Y"
KEEP_REASON = (
    "TODO: confirm with your advisor. Kept because the name looks like a financial record."
)


class Mode(Enum):
    """What the draft does with one table's rows for the person."""

    DELETE = "delete"
    RETAIN = "retain"
    """Looks like a financial record: keep the whole row."""
    SCRUB = "scrub"
    """Kept rows point at it: keep the row, clear the person's data and links."""
    DETACH = "detach"
    """A financial record pointing straight at the person: keep its data, clear the link."""


class DraftError(ValueError):
    """The scan does not say enough to write a draft. The message says what to pass."""


@dataclass(frozen=True)
class Relation:
    child: TableKey
    column: str
    parent: TableKey
    ref_column: str


@dataclass(frozen=True)
class Draft:
    text: str
    """The data map, as YAML with review comments."""
    root: TableKey
    tables: tuple[TableKey, ...]
    relations: tuple[Relation, ...]
    unreachable: tuple[TableKey, ...]
    modes: dict[TableKey, Mode]
    left_out: tuple[TableKey, ...]
    """Tables with nothing to erase, because every row they hang off is kept."""
    notes: tuple[str, ...]
    """What the person must look at first, one line each."""


def draft(
    reports: Sequence[ColumnReport],
    schema: Schema,
    *,
    connector: str,
    dsn_env: str,
    root: str | None = None,
    threshold: Confidence = Confidence.MEDIUM,
) -> Draft:
    """Write a draft data map for one Postgres connector. See the module docstring."""
    columns: dict[TableKey, list[ColumnReport]] = {}
    for report in reports:
        columns.setdefault((report.column.schema, report.column.table), []).append(report)

    def mapped(report: ColumnReport) -> Finding | None:
        f = report.finding
        if f is None or f.category is PiiCategory.NONE or f.confidence < threshold:
            return None
        return f

    root_key = _pick_root(columns, schema, mapped) if root is None else _parse_root(root, columns)
    pk = schema.primary_keys.get(root_key, ())
    if len(pk) != 1:
        raise DraftError(
            f"{_dotted(root_key)} needs a single-column primary key to be the root; "
            "pass --root with another table"
        )
    pk_column = pk[0]
    pk_type = _type_of(columns, root_key, pk_column)

    keys: dict[str, tuple[str, Normalizer]] = {"user_id": (pk_column, Normalizer.EXACT)}
    for name, category, how in (
        ("email", PiiCategory.EMAIL, Normalizer.EMAIL),
        ("phone", PiiCategory.PHONE, Normalizer.IN_MOBILE),
    ):
        column = _best_column(columns.get(root_key, []), category, mapped)
        if column is not None:
            keys[name] = (column, how)

    # Parent -> children links: foreign keys, then relations guessed from column names.
    children: dict[TableKey, set[TableKey]] = {}
    fk_columns: dict[TableKey, set[str]] = {}
    for fk in schema.foreign_keys:
        child, parent = (fk.schema, fk.table), (fk.ref_schema, fk.ref_table)
        fk_columns.setdefault(child, set()).update(fk.columns)
        if child != parent:
            children.setdefault(parent, set()).add(child)
    relations = _guess_relations(columns, fk_columns, root_key, pk_column, pk_type)
    for relation in relations:
        children.setdefault(relation.parent, set()).add(relation.child)

    depth = _bfs([root_key], children)
    pii_tables = sorted(t for t, cols in columns.items() if any(mapped(r) for r in cols))
    # Any other table with an email column is matched on it too, even when a foreign key
    # reaches it: rows written before sign-up or by guests (support tickets, newsletter
    # sign-ups) often have the email and a NULL key.
    matches: dict[TableKey, str] = {}
    if "email" in keys:
        for table in pii_tables:
            email = _best_column(columns[table], PiiCategory.EMAIL, mapped)
            if table != root_key and email is not None:
                matches[table] = email
    unreachable = [t for t in pii_tables if t not in depth and t not in matches]
    # Tables found by match, and unreachable ones, still need their children mapped.
    extra = _bfs([t for t in pii_tables if t not in depth], children)
    order = sorted(depth, key=lambda t: (depth[t], t))
    order += sorted(t for t in extra if t not in depth)

    has_data = {t for t in order if t in matches or any(mapped(r) for r in columns.get(t, []))}
    modes, nullify = _decide(order, root_key, schema, has_data, relations)
    left_out = tuple(t for t in order if t not in modes)
    order = [t for t in order if t in modes]

    text = _render(
        connector=connector,
        dsn_env=dsn_env,
        threshold=threshold,
        root=root_key,
        keys=keys,
        order=order,
        columns=columns,
        mapped=mapped,
        matches=matches,
        relations=relations,
        unreachable=set(unreachable),
        modes=modes,
        nullify=nullify,
        schema=schema,
    )
    # The draft must load. If it does not, that is a bug here, not the user's problem.
    datamap.from_obj(yaml.safe_load(text))

    def listed(mode: Mode) -> str:
        return ", ".join(_dotted(t) for t in order if modes[t] is mode)

    notes = [f"root: {_dotted(root_key)} (the table whose row is the person)"]
    if listed(Mode.RETAIN):
        notes.append(
            f"kept, as the names look financial; confirm reason and period: {listed(Mode.RETAIN)}"
        )
    if listed(Mode.DETACH):
        notes.append(f"kept, with the link to the person cleared: {listed(Mode.DETACH)}")
    if listed(Mode.SCRUB):
        notes.append(
            f"kept because kept records point at them, personal data cleared: {listed(Mode.SCRUB)}"
        )
    notes.append("every other table is set to erase: delete_row")
    if left_out:
        notes.append(f"left out, nothing to erase: {', '.join(_dotted(t) for t in left_out)}")
    notes += [
        f"guessed relation: {_dotted(r.child)}.{r.column} -> {_dotted(r.parent)}.{r.ref_column}"
        for r in relations
    ]
    notes += [
        f"{_dotted(t)} holds personal data but nothing links it to the root" for t in unreachable
    ]
    return Draft(
        text, root_key, tuple(order), relations, tuple(unreachable), modes, left_out, tuple(notes)
    )


# --- choosing ----------------------------------------------------------------------------


def _pick_root(
    columns: dict[TableKey, list[ColumnReport]], schema: Schema, mapped: Mapped
) -> TableKey:
    incoming: dict[TableKey, set[TableKey]] = {}
    for fk in schema.foreign_keys:
        child, parent = (fk.schema, fk.table), (fk.ref_schema, fk.ref_table)
        if child != parent:
            incoming.setdefault(parent, set()).add(child)

    def identifies(report: ColumnReport) -> bool:
        f = mapped(report)
        return (
            f is not None
            and f.category in (PiiCategory.EMAIL, PiiCategory.PHONE)
            and f.confidence is Confidence.HIGH
        )

    candidates = sorted(
        (
            (len(incoming.get(table, ())), table)
            for table, cols in columns.items()
            if len(schema.primary_keys.get(table, ())) == 1 and any(identifies(r) for r in cols)
        ),
        key=lambda c: (-c[0], c[1]),
    )
    if not candidates:
        raise DraftError(
            "no table has a clear email or phone column and a single-column primary key; "
            "pass --root schema.table for the table whose row is the person"
        )
    if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
        tied = ", ".join(_dotted(t) for n, t in candidates if n == candidates[0][0])
        raise DraftError(f"more than one table could be the person ({tied}); pass --root")
    return candidates[0][1]


def _parse_root(root: str, columns: dict[TableKey, list[ColumnReport]]) -> TableKey:
    if "." in root:
        schema_name, table = root.split(".", 1)
        if (schema_name, table) in columns:
            return schema_name, table
        raise DraftError(f"--root {root}: no such table in the scan")
    found = sorted(t for t in columns if t[1] == root)
    if len(found) == 1:
        return found[0]
    if not found:
        raise DraftError(f"--root {root}: no such table in the scan")
    raise DraftError(f"--root {root} is in more than one schema; write it as schema.table")


def _best_column(
    reports: Sequence[ColumnReport], category: PiiCategory, mapped: Mapped
) -> str | None:
    """The column most clearly holding `category`; the plain name wins a tie."""
    hits: list[tuple[Confidence, str]] = []
    for report in reports:
        f = mapped(report)
        if f is not None and f.category is category:
            hits.append((f.confidence, report.column.name))
    if not hits:
        return None
    hits.sort(key=lambda h: (-h[0], h[1] != str(category), h[1]))
    return hits[0][1]


def _guess_relations(
    columns: dict[TableKey, list[ColumnReport]],
    fk_columns: dict[TableKey, set[str]],
    root: TableKey,
    pk_column: str,
    pk_type: str | None,
) -> tuple[Relation, ...]:
    if pk_type is None or pk_type not in KEY_TYPES:
        return ()
    names = {f"{root[1]}_{pk_column}", f"{_singular(root[1])}_{pk_column}"}
    out: list[Relation] = []
    for table in sorted(columns):
        if table == root:
            continue
        for report in columns[table]:
            column = report.column
            if column.name not in names or column.name in fk_columns.get(table, set()):
                continue
            if _same_key_type(column.data_type, pk_type):
                out.append(Relation(table, column.name, root, pk_column))
    return tuple(out)


def _singular(name: str) -> str:
    if name.endswith("ies"):
        return name[:-3] + "y"
    if name.endswith(("ses", "xes", "ches", "shes")):
        return name[:-2]
    if name.endswith("s") and not name.endswith("ss"):
        return name[:-1]
    return name


def _same_key_type(a: str, b: str) -> bool:
    return a == b or (a in _INTEGER_TYPES and b in _INTEGER_TYPES)


def _bfs(start: Sequence[TableKey], children: dict[TableKey, set[TableKey]]) -> dict[TableKey, int]:
    depth = dict.fromkeys(start, 0)
    frontier = list(start)
    level = 0
    while frontier:
        level += 1
        found = sorted({c for p in frontier for c in children.get(p, ()) if c not in depth})
        for table in found:
            depth[table] = level
        frontier = found
    return depth


def _looks_kept(table: str) -> bool:
    words = {_singular(part) for part in table.lower().split("_")}
    return bool(words & _KEEP_WORDS) and not words & _NOT_RECORD_WORDS


def _decide(
    order: Sequence[TableKey],
    root: TableKey,
    schema: Schema,
    has_data: set[TableKey],
    relations: Sequence[Relation],
) -> tuple[dict[TableKey, Mode], dict[TableKey, set[str]]]:
    """Each table's mode, and the link columns each kept table must set to NULL.

    Tables missing from the returned modes are left out of the map.
    """
    modes = {t: Mode.RETAIN if t != root and _looks_kept(t[1]) else Mode.DELETE for t in order}
    links = [
        ((fk.schema, fk.table), fk.columns, (fk.ref_schema, fk.ref_table))
        for fk in schema.foreign_keys
    ]
    links = [(c, cols, p) for c, cols, p in links if c in modes and p in modes and c != p]

    # A kept row must not point at a deleted row. Keep the parent instead (cleared of the
    # person's data), except the root, which is always deleted: then the link is cleared,
    # which a whole-row retain cannot do, so the record becomes DETACH.
    changed = True
    while changed:
        changed = False
        for child, cols, parent in links:
            if modes[child] is Mode.DELETE or modes[parent] is not Mode.DELETE:
                continue
            financial = modes[child] in (Mode.RETAIN, Mode.DETACH)
            nullable = all(schema.is_nullable(child[0], child[1], c) for c in cols)
            if parent == root:
                if modes[child] is Mode.RETAIN:
                    modes[child] = Mode.DETACH
                    changed = True
            elif financial or not nullable:
                modes[parent] = Mode.SCRUB
                changed = True

    nullify: dict[TableKey, set[str]] = {t: set() for t in order}
    for child, cols, parent in links:
        if modes[child] in (Mode.SCRUB, Mode.DETACH) and modes[parent] is Mode.DELETE:
            nullify[child].update(cols)
    for r in relations:
        if r.child in modes and modes[r.child] in (Mode.SCRUB, Mode.DETACH):
            nullify[r.child].add(r.column)

    # Leave out tables with nothing to erase: no personal data, no deleted parent, and no
    # mapped table hanging off them.
    parents: dict[TableKey, set[TableKey]] = {}
    for child, _, parent in links:
        parents.setdefault(child, set()).add(parent)
    for r in relations:
        parents.setdefault(r.child, set()).add(r.parent)
    changed = True
    while changed:
        changed = False
        for t in list(modes):
            if t == root or modes[t] is not Mode.DELETE or t in has_data:
                continue
            if any(modes.get(p) is Mode.DELETE for p in parents.get(t, ())):
                continue
            if any(t in parents.get(c, ()) for c in modes):
                continue
            del modes[t]
            changed = True
    return modes, nullify


def _from_column(reports: Sequence[ColumnReport]) -> str | None:
    """The timestamp a retention period most likely counts from."""
    dated = [
        r.column.name
        for r in reports
        if r.column.data_type.startswith("timestamp") or r.column.data_type == "date"
    ]
    return next((n for n in dated if n.endswith(("_at", "_on"))), dated[0] if dated else None)


def _type_of(columns: dict[TableKey, list[ColumnReport]], table: TableKey, name: str) -> str | None:
    return next((r.column.data_type for r in columns.get(table, []) if r.column.name == name), None)


# --- writing -----------------------------------------------------------------------------

_PLAIN = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_YAML_WORDS = frozenset({"y", "n", "yes", "no", "true", "false", "on", "off", "null", "none", "~"})


def _q(text: str) -> str:
    """A YAML scalar: plain when safe, otherwise double-quoted (JSON strings are YAML)."""
    if _PLAIN.match(text) and text.lower() not in _YAML_WORDS:
        return text
    return json.dumps(text)


def _dotted(table: TableKey) -> str:
    return f"{table[0]}.{table[1]}"


def _why(finding: Finding) -> str:
    return f"{finding.confidence}: {'; '.join(finding.reasons)}"


def _render(
    *,
    connector: str,
    dsn_env: str,
    threshold: Confidence,
    root: TableKey,
    keys: dict[str, tuple[str, Normalizer]],
    order: Sequence[TableKey],
    columns: dict[TableKey, list[ColumnReport]],
    mapped: Mapped,
    matches: dict[TableKey, str],
    relations: Sequence[Relation],
    unreachable: set[TableKey],
    modes: dict[TableKey, Mode],
    nullify: dict[TableKey, set[str]],
    schema: Schema,
) -> str:
    def ref(*parts: str) -> str:
        return _q(".".join((connector, *parts)))

    def retain_block(indent: str, reports: Sequence[ColumnReport], reason: str) -> list[str]:
        block = [
            f"{indent}retain:  # TODO: confirm the reason and period with your advisor",
            f"{indent}  reason: {json.dumps(reason)}",
            f"{indent}  period: {KEEP_PERIOD}",
        ]
        since = _from_column(reports)
        if since is not None:
            block.append(f"{indent}  from_column: {_q(since)}")
        return block

    def inline_retain(reports: Sequence[ColumnReport]) -> str:
        since = _from_column(reports)
        parts = f"reason: {json.dumps(KEEP_REASON)}, period: {KEEP_PERIOD}"
        if since is not None:
            parts += f", from_column: {_q(since)}"
        return f"{{ {parts} }}"

    def clear(table: TableKey, report: ColumnReport) -> str:
        """nullify, or a pseudonym when the column cannot be NULL but can hold a token."""
        c = report.column
        if not schema.is_nullable(c.schema, c.table, c.name) and c.data_type in _TEXT_TYPES:
            return "pseudonymize"
        return "nullify"

    out = [
        f"# yaml-language-server: $schema={SCHEMA_URL}",
        "#",
        f"# DRAFT written by `vilopa init` from a scan of {connector}. Review every line",
        "# before erasing anything:",
        "# - Tables named like financial records (invoices, payments) are kept, with TODO",
        "#   reasons and periods for you to confirm. Tables they point at (orders) are kept",
        "#   with the person's data cleared. Everything else is `erase: delete_row`.",
        "# - Add `erase: retain` (with a reason) for any other records you must keep.",
        f"# - Columns are listed where the scan saw personal data at {threshold} confidence or",
        "#   more. `# maybe` lines are weaker findings: map them, or list them as pii: none.",
        "# - Relations marked guessed come from column names, not foreign keys.",
        "# Then run `vilopa lint` and `vilopa plan` with this file.",
        "",
        "version: 0",
        "",
        "connectors:",
        f"  - name: {connector}",
        "    kind: postgres",
        f"    dsn_env: {dsn_env}",
        "",
        "principal:",
        f"  root: {ref(*root)}",
        "  keys:",
    ]
    for key, (column, how) in keys.items():
        spec = f"column: {_q(column)}"
        if how is not Normalizer.EXACT:
            spec += f", normalize: {how}"
        out.append(f"    {key}: {{ {spec} }}")
    out += ["", "tables:"]

    key_columns = {column for column, _ in keys.values()}
    for table in order:
        reports = columns.get(table, [])
        mode = modes[table]
        links = nullify[table]
        if mode is Mode.SCRUB and not links and not any(mapped(r) for r in reports):
            mode = Mode.RETAIN  # nothing to clear: keep it whole
        out.append(f"  {ref(*table)}:")
        if table in unreachable:
            out.append("    # TODO: nothing links this table to the root. Add a relation or match.")
        if mode is Mode.RETAIN:
            reason = (
                KEEP_REASON
                if modes[table] is Mode.RETAIN
                else "TODO: confirm. Kept because kept records point at these rows."
            )
            out.append("    erase: retain")
            out += retain_block("    ", reports, reason)
        elif mode is Mode.DELETE:
            out.append("    erase: delete_row")
        else:
            out.append("    erase: update_columns")
            if mode is Mode.SCRUB:
                out.append(
                    "    # kept because kept records point at it; the person's data is cleared"
                )
            else:
                out.append("    # a kept record: its data stays, its link to the person is cleared")
        if table in matches:
            out.append("    match:")
            out.append(f"      - {{ key: email, column: {_q(matches[table])} }}")
        lines: list[str] = []
        maybes: list[str] = []
        updating = mode in (Mode.SCRUB, Mode.DETACH)
        for report in reports:
            name = report.column.name
            finding = mapped(report)
            if updating and name in links:
                lines.append(
                    f"      {_q(name)}: {{ pii: none, strategy: nullify }}  # link to a deleted row"
                )
            elif finding is not None:
                spec = f"pii: {finding.category}"
                if mode is Mode.SCRUB:
                    spec += f", strategy: {clear(table, report)}"
                elif mode is Mode.DETACH:
                    spec += f", strategy: retain, retain: {inline_retain(reports)}"
                lines.append(f"      {_q(name)}: {{ {spec} }}  # {_why(finding)}")
            elif table == root and name in key_columns:
                lines.append(f"      {_q(name)}: {{ pii: none }}  # principal key")
            elif report.finding is not None and report.finding.category is not PiiCategory.NONE:
                f = report.finding
                maybes.append(f"      # maybe {name}: {f.category} ({_why(f)})")
        if lines:
            out.append("    columns:")
            out += lines
        out += maybes
        out.append("")

    if relations:
        out.append("relations:")
        for r in relations:
            out.append("  # guessed from the column name: the database has no foreign key here")
            out.append(f"  - from: {ref(*r.child, r.column)}")
            out.append(f"    to: {ref(*r.parent, r.ref_column)}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"
