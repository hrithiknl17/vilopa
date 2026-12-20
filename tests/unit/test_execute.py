from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from vilopa.core import datamap
from vilopa.core.catalog import Schema
from vilopa.core.datamap import Normalizer
from vilopa.core.plan import build, parse_principal
from vilopa.engine.estimate import Condition, Row
from vilopa.engine.execute import (
    Outcome,
    Pepper,
    PepperError,
    execute,
    principal_id,
    pseudonym,
)

PEPPER = Pepper(b"unit-test-pepper-0123456789abcdef0", "k7")


def test_pepper_from_env() -> None:
    pepper = Pepper.from_env({"VILOPA_PEPPER": "x" * 32, "VILOPA_PEPPER_ID": "k2"})
    assert pepper.key_id == "k2"
    assert "x" not in repr(pepper)
    with pytest.raises(PepperError, match="at least 32"):
        Pepper.from_env({"VILOPA_PEPPER": "short"})
    with pytest.raises(PepperError):
        Pepper.from_env({})


def test_pseudonym_is_stable_per_person_and_column() -> None:
    a = {"email": ["a@b.test"]}
    token = pseudonym(PEPPER, a, "db.public.payments.upi_id")
    assert token.startswith("vp_k7_")
    assert len(token) == len("vp_k7_") + 24
    assert pseudonym(PEPPER, {"email": ["a@b.test"]}, "db.public.payments.upi_id") == token
    assert pseudonym(PEPPER, a, "db.public.payments.vpa") != token
    assert pseudonym(PEPPER, {"email": ["c@d.test"]}, "db.public.payments.upi_id") != token
    other = Pepper(b"another-pepper-0123456789abcdef012", "k7")
    assert pseudonym(other, a, "db.public.payments.upi_id") != token


def test_principal_id_ignores_argument_order() -> None:
    one = principal_id({"phone": ["9876543210"], "email": ["b@x.test", "a@x.test"]})
    two = principal_id({"email": ["a@x.test", "b@x.test"], "phone": ["9876543210"]})
    assert one == two == "email:a@x.test\nemail:b@x.test\nphone:9876543210"


class NoKeyTarget:
    """A connector that cannot name primary keys. Reading or writing is a test failure."""

    def select(
        self,
        table_ref: str,
        columns: Sequence[str],
        conditions: Sequence[Condition],
        *,
        lock: bool = False,
    ) -> list[Row]:
        raise AssertionError("must refuse before reading")

    def total(self, table_ref: str) -> int:
        return 0

    def primary_key(self, table_ref: str) -> tuple[str, ...] | None:
        return None

    def column_type(self, table_ref: str, column: str) -> str | None:
        return None

    def delete(
        self, table_ref: str, key_columns: Sequence[str], keys: Sequence[tuple[str, ...]]
    ) -> int:
        raise AssertionError("must not write")

    def update(
        self,
        table_ref: str,
        key_columns: Sequence[str],
        keys: Sequence[tuple[str, ...]],
        changes: Mapping[str, str | None],
    ) -> int:
        raise AssertionError("must not write")

    def detach(
        self, table_ref: str, columns: Sequence[str], refs: Sequence[tuple[str, ...]]
    ) -> int:
        raise AssertionError("must not write")

    def count_identifier(
        self, table_ref: str, column: str, how: Normalizer, value: str, *, contains: bool
    ) -> int:
        return 0


def test_refuses_tables_it_cannot_address(demo_datamap_path: Path, demo_schema: Schema) -> None:
    dm = datamap.load(demo_datamap_path)
    plan = build(dm, {"app_pg": demo_schema})
    principal = parse_principal(dm, ["user_id:1"])

    result = execute(plan, dm, principal, {"app_pg": NoKeyTarget()}, pepper=PEPPER)

    assert result.outcome is Outcome.ABORTED
    assert not result.committable
    messages = [p.message for p in result.problems]
    assert "has no primary key, so its rows cannot be addressed safely" in messages
    assert result.steps == []


def test_refuses_a_plan_with_problems(demo_datamap_path: Path) -> None:
    dm = datamap.load(demo_datamap_path)
    plan = build(dm, {})  # no schema was read, so the plan has problems
    result = execute(plan, dm, {"user_id": ["1"]}, {}, pepper=PEPPER)
    assert result.outcome is Outcome.ABORTED
    assert result.problems == list(plan.problems)
