"""Run an erasure plan, check the result, and report what happened. Never commits.

The caller opens one transaction per connector and commits only when the outcome is not
`aborted`. Inside that transaction the executor:

1. Refuses tables it cannot address safely: a mutated table with no primary key, or a
   pseudonymised column that cannot hold a token.
2. Reads every target set parent first, locking the rows it will change (`FOR UPDATE`).
3. Re-checks the blast radius against those real counts.
4. Runs the steps in plan order. A delete or update must change exactly the rows it
   locked; anything else means the data moved underneath it, and the run aborts.
5. Re-checks the blast radius with the rows detach steps actually changed.
6. Verifies: resolves the principal again, which must find nothing left to delete and no
   kept row whose columns were not changed. Then it scans every mapped email, phone and
   free-text column that is not retained for the identifiers. Hits there are reported as
   residue: the run still commits, because what it changed is correct, but the request is
   not complete until a person looks at them.

No values leave this module: results hold counts, table and column names only.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from vilopa.core.datamap import (
    ColumnStrategy,
    DataMap,
    Normalizer,
    PiiCategory,
    Problem,
    TableErase,
)
from vilopa.core.detect import TEXT_TYPES
from vilopa.core.plan import Estimate, Limits, Plan, Step, StepKind, check_blast, normalize
from vilopa.engine.estimate import Keys, Snapshot, Source, resolve

PEPPER_ENV = "VILOPA_PEPPER"
PEPPER_ID_ENV = "VILOPA_PEPPER_ID"
MIN_PEPPER_CHARS = 32


class Target(Source, Protocol):
    """Read and write access to one connector, inside a transaction the caller owns."""

    def primary_key(self, table_ref: str) -> tuple[str, ...] | None: ...

    def column_type(self, table_ref: str, column: str) -> str | None: ...

    def delete(self, table_ref: str, key_columns: Sequence[str], keys: Sequence[Keys]) -> int:
        """Delete rows by primary key. Returns rows deleted."""

    def update(
        self,
        table_ref: str,
        key_columns: Sequence[str],
        keys: Sequence[Keys],
        changes: Mapping[str, str | None],
    ) -> int:
        """Set columns on rows found by primary key. Returns rows updated."""

    def detach(self, table_ref: str, columns: Sequence[str], refs: Sequence[Keys]) -> int:
        """Set `columns` to NULL wherever they hold one of `refs`. Returns rows updated."""

    def count_identifier(
        self, table_ref: str, column: str, how: Normalizer, value: str, *, contains: bool
    ) -> int: ...


class PepperError(ValueError):
    pass


@dataclass(frozen=True)
class Pepper:
    """The secret behind pseudonyms and principal hashes (ADR 0002). Rotates by key id."""

    secret: bytes = field(repr=False)
    key_id: str = "k1"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Pepper:
        env = os.environ if env is None else env
        secret = env.get(PEPPER_ENV, "")
        if len(secret) < MIN_PEPPER_CHARS:
            raise PepperError(
                f"{PEPPER_ENV} must hold a secret of at least {MIN_PEPPER_CHARS} characters"
            )
        return cls(secret.encode(), env.get(PEPPER_ID_ENV, "k1"))

    def digest(self, *parts: str) -> str:
        message = "\0".join(parts).encode()
        return hmac.new(self.secret, message, hashlib.sha256).hexdigest()


def principal_id(principal: Mapping[str, Sequence[str]]) -> str:
    """One canonical string for the identifiers of a request."""
    return "\n".join(
        f"{key}:{value}" for key in sorted(principal) for value in sorted(principal[key])
    )


def pseudonym(pepper: Pepper, principal: Mapping[str, Sequence[str]], column_ref: str) -> str:
    """The token that replaces a pseudonymised value.

    The same person and column always get the same token, so a repeated run writes the same
    value and reports still group the person's rows. Different columns get different
    tokens, so one leaked column does not link to another.
    """
    digest = pepper.digest("vilopa-pseudonym-v1", principal_id(principal), column_ref)
    return f"vp_{pepper.key_id}_{digest[:24]}"


class Outcome(StrEnum):
    COMPLETED = "completed"
    """Every step ran and verification found nothing left."""
    RESIDUE = "completed_with_residue"
    """Every step ran, but the identifier still appears in a mapped column."""
    NOTHING_FOUND = "nothing_found"
    """No row matched. Nothing was changed."""
    ABORTED = "aborted"
    """Something did not add up. The caller must roll back; nothing may be committed."""


@dataclass(frozen=True)
class StepResult:
    index: int
    kind: StepKind
    table: str
    rows: int


@dataclass(frozen=True)
class Residue:
    """An identifier found after the run, in a column erasure should have cleared."""

    column: str
    key: str
    match: str
    """`equals` or `contains`."""
    rows: int


@dataclass
class Result:
    outcome: Outcome
    targets: dict[str, int] = field(default_factory=dict)
    steps: list[StepResult] = field(default_factory=list)
    residue: list[Residue] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)

    @property
    def committable(self) -> bool:
        return self.outcome is not Outcome.ABORTED


class _Abort(Exception):
    def __init__(self, problems: list[Problem]) -> None:
        self.problems = problems


def execute(
    plan: Plan,
    dm: DataMap,
    principal: Mapping[str, Sequence[str]],
    targets: Mapping[str, Target],
    *,
    pepper: Pepper,
    limits: Limits | None = None,
) -> Result:
    """Run `plan` for `principal`. See the module docstring for the guarantees."""
    result = Result(Outcome.ABORTED)
    try:
        _run(plan, dm, principal, targets, pepper, limits or Limits(), result)
    except _Abort as abort:
        result.outcome = Outcome.ABORTED
        result.problems = abort.problems
        result.residue = []
    return result


def _run(
    plan: Plan,
    dm: DataMap,
    principal: Mapping[str, Sequence[str]],
    targets: Mapping[str, Target],
    pepper: Pepper,
    limits: Limits,
    result: Result,
) -> None:
    if not plan.ok:
        raise _Abort(list(plan.problems))

    mutated = [s for s in plan.steps if s.kind in (StepKind.DELETE, StepKind.UPDATE)]
    keys = _preflight(mutated, targets)
    root = plan.resolve[0].table
    extra: dict[str, list[str]] = {table: list(pk) for table, pk in keys.items()}
    extra.setdefault(root, []).extend(k.column for k in plan.resolve[0].keys)

    snapshot = resolve(plan, principal, targets, extra=extra, lock=set(keys))
    result.targets = {r.table: snapshot.count(r.table) for r in plan.resolve}
    if not any(result.targets.values()):
        result.outcome = Outcome.NOTHING_FOUND
        return
    totals = {table: _target(targets, table).total(table) for table in result.targets}
    _guard(plan, Estimate(dict(result.targets), totals), limits)

    tokens: dict[str, str] = {}
    detached: dict[int, int] = {}
    for index, step in enumerate(plan.steps):
        rows = _apply(step, snapshot, keys, targets, principal, pepper, tokens)
        if step.kind is StepKind.DETACH:
            detached[index] = rows
        result.steps.append(StepResult(index, step.kind, step.table, rows))
    _guard(plan, Estimate(dict(result.targets), totals, detached), limits)

    _verify(plan, principal, targets, keys, tokens)
    result.residue = _scan(dm, principal, snapshot, root, targets)
    result.outcome = Outcome.RESIDUE if result.residue else Outcome.COMPLETED


def _preflight(mutated: Sequence[Step], targets: Mapping[str, Target]) -> dict[str, list[str]]:
    problems: list[Problem] = []
    keys: dict[str, list[str]] = {}
    for step in mutated:
        target = _target(targets, step.table)
        pk = target.primary_key(step.table)
        if not pk:
            problems.append(
                Problem(step.table, "has no primary key, so its rows cannot be addressed safely")
            )
            continue
        keys[step.table] = list(pk)
        for column, strategy in step.columns:
            if strategy is not ColumnStrategy.PSEUDONYMIZE:
                continue
            data_type = target.column_type(step.table, column)
            if data_type is not None and data_type not in TEXT_TYPES:
                problems.append(
                    Problem(
                        f"{step.table}.{column}",
                        f"strategy: pseudonymize needs a text column, not {data_type}",
                    )
                )
    if problems:
        raise _Abort(problems)
    return keys


def _apply(
    step: Step,
    snapshot: Snapshot,
    keys: Mapping[str, list[str]],
    targets: Mapping[str, Target],
    principal: Mapping[str, Sequence[str]],
    pepper: Pepper,
    tokens: dict[str, str],
) -> int:
    target = _target(targets, step.table)
    if step.kind is StepKind.RETAIN:
        return snapshot.count(step.table)
    if step.kind is StepKind.DETACH:
        if step.edge is None:
            raise _Abort([Problem(step.table, "detach step without a reference")])
        refs = snapshot.values(step.edge.parent, step.edge.ref_columns)
        return target.detach(step.table, step.edge.columns, refs) if refs else 0

    pk = keys[step.table]
    rows = snapshot.values(step.table, pk)
    if not rows:
        return 0
    if step.kind is StepKind.DELETE:
        changed = target.delete(step.table, pk, rows)
    else:
        changes: dict[str, str | None] = {}
        for column, strategy in step.columns:
            if strategy is ColumnStrategy.NULLIFY:
                changes[column] = None
            elif strategy is ColumnStrategy.PSEUDONYMIZE:
                ref = f"{step.table}.{column}"
                tokens[ref] = pseudonym(pepper, principal, ref)
                changes[column] = tokens[ref]
        changed = target.update(step.table, pk, rows, changes) if changes else len(rows)
    if changed != len(rows):
        raise _Abort(
            [
                Problem(
                    step.table,
                    f"{step.kind} changed {changed} rows but {len(rows)} were locked. "
                    "The data changed during the run; nothing was committed",
                )
            ]
        )
    return changed


def _guard(plan: Plan, estimate: Estimate, limits: Limits) -> None:
    problems = check_blast(plan, estimate, limits)
    if problems:
        raise _Abort(problems)


def _verify(
    plan: Plan,
    principal: Mapping[str, Sequence[str]],
    targets: Mapping[str, Target],
    keys: Mapping[str, list[str]],
    tokens: Mapping[str, str],
) -> None:
    """Resolve again: nothing may be left to delete, and kept rows must show the change."""
    updates = {s.table: s for s in plan.steps if s.kind is StepKind.UPDATE}
    extra: dict[str, list[str]] = {table: list(pk) for table, pk in keys.items()}
    for table, step in updates.items():
        changed = [c for c, s in step.columns if s is not ColumnStrategy.RETAIN]
        extra[table] = [*extra[table], *changed]
    again = resolve(plan, principal, targets, extra=extra)

    problems: list[Problem] = []
    for step in plan.steps:
        if step.kind is StepKind.DELETE and again.count(step.table):
            problems.append(
                Problem(
                    step.table,
                    f"{again.count(step.table)} rows still match after the delete. A write "
                    "during the run may have added them; nothing was committed",
                )
            )
    for table, step in updates.items():
        columns = again.columns.get(table, [])
        for row in again.rows.get(table, []):
            for column, strategy in step.columns:
                if strategy is ColumnStrategy.RETAIN:
                    continue
                if row[columns.index(column)] not in (None, tokens.get(f"{table}.{column}")):
                    problems.append(
                        Problem(
                            f"{table}.{column}", f"a kept row still holds its value ({strategy})"
                        )
                    )
    if problems:
        raise _Abort(problems)


_SCANNED = {Normalizer.EMAIL: PiiCategory.EMAIL, Normalizer.IN_MOBILE: PiiCategory.PHONE}


def _scan(
    dm: DataMap,
    principal: Mapping[str, Sequence[str]],
    snapshot: Snapshot,
    root: str,
    targets: Mapping[str, Target],
) -> list[Residue]:
    """Look for the person's email and phone in every mapped column that is not retained.

    The identifiers searched are the ones given plus the ones read from the root row, so an
    erasure requested by user id still checks for the email address.
    """
    identifiers: list[tuple[str, Normalizer, str]] = []
    for key, spec in dm.principal.keys.items():
        if spec.normalize not in _SCANNED:
            continue
        values = set(principal.get(key, ()))
        values |= {normalize(v[0], spec.normalize) for v in snapshot.values(root, [spec.column])}
        identifiers.extend((key, spec.normalize, v) for v in sorted(values))

    residue: list[Residue] = []
    for table_ref, table in dm.tables.items():
        if table.erase is TableErase.RETAIN:
            continue
        target = _target(targets, table_ref)
        for name, column in table.columns.items():
            if column.strategy is ColumnStrategy.RETAIN:
                continue
            for key, how, value in identifiers:
                if column.pii is _SCANNED[how]:
                    match, contains = "equals", False
                elif column.pii is PiiCategory.FREE_TEXT:
                    match, contains = "contains", True
                else:
                    continue
                rows = target.count_identifier(table_ref, name, how, value, contains=contains)
                if rows:
                    residue.append(Residue(f"{table_ref}.{name}", key, match, rows))
    return residue


def _target(targets: Mapping[str, Target], table_ref: str) -> Target:
    return targets[table_ref.split(".", 1)[0]]
