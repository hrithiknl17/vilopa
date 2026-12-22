from __future__ import annotations

from typing import Any

import pytest
import yaml

from vilopa.core import datamap, plan
from vilopa.core.catalog import ColumnInfo, ForeignKey, Schema
from vilopa.core.datamap import DataMap, PiiCategory, TableErase
from vilopa.core.detect import ColumnReport, Confidence, Finding
from vilopa.core.draft import Draft, DraftError, draft

H, M, L = Confidence.HIGH, Confidence.MEDIUM, Confidence.LOW


def col(
    table: str,
    name: str,
    data_type: str = "text",
    pii: PiiCategory | None = None,
    confidence: Confidence = H,
) -> ColumnReport:
    finding = Finding(pii, confidence, ("test",)) if pii is not None else None
    return ColumnReport(ColumnInfo("public", table, name, data_type), 10, finding)


def fk(table: str, column: str, ref_table: str) -> ForeignKey:
    return ForeignKey(
        f"{table}_{column}_fkey", "public", table, (column,), "public", ref_table, ("id",)
    )


def pks(*tables: str) -> dict[tuple[str, str], tuple[str, ...]]:
    return {("public", t): ("id",) for t in tables}


SHOP = [
    col("users", "id", "bigint"),
    col("users", "email", pii=PiiCategory.EMAIL),
    col("users", "mobile", pii=PiiCategory.PHONE),
    col("users", "city", pii=PiiCategory.ADDRESS, confidence=L),
    col("orders", "id", "bigint"),
    col("orders", "user_id", "bigint"),
    col("orders", "notes", pii=PiiCategory.FREE_TEXT, confidence=M),
    col("order_lines", "id", "bigint"),
    col("order_lines", "order_id", "bigint"),
    col("leads", "id", "bigint"),
    col("leads", "work_email", pii=PiiCategory.EMAIL),
    col("events", "id", "bigint"),
    col("events", "user_id", "integer"),
    col("events", "ip", "inet", pii=PiiCategory.IP_ADDRESS),
    col("products", "id", "bigint"),
    col("products", "name", pii=PiiCategory.NAME, confidence=L),
]
SHOP_SCHEMA = Schema.build(
    [fk("orders", "user_id", "users"), fk("order_lines", "order_id", "orders")],
    primary_keys=pks("users", "orders", "order_lines", "leads", "events", "products"),
)


def make(
    reports: list[ColumnReport] = SHOP, schema: Schema = SHOP_SCHEMA, **kw: Any
) -> tuple[Draft, DataMap]:
    result = draft(reports, schema, connector="db", dsn_env="DATABASE_URL", **kw)
    return result, datamap.from_obj(yaml.safe_load(result.text))


def test_draft_loads_and_picks_the_person_table() -> None:
    _, dm = make()
    assert dm.principal.root == "db.public.users"
    keys = {k: (v.column, str(v.normalize)) for k, v in dm.principal.keys.items()}
    assert keys == {
        "user_id": ("id", "exact"),
        "email": ("email", "email"),
        "phone": ("mobile", "in_mobile"),
    }
    assert all(t.erase is TableErase.DELETE_ROW for t in dm.tables.values())


def test_children_of_mapped_tables_are_mapped_even_without_personal_data() -> None:
    _, dm = make()
    assert "db.public.order_lines" in dm.tables  # deleting orders needs it handled
    assert "db.public.products" not in dm.tables  # a parent, with only a low finding


def test_only_findings_at_the_threshold_become_columns() -> None:
    result, dm = make()
    assert set(dm.tables["db.public.users"].columns) == {"id", "email", "mobile"}
    assert "# maybe city: address (low: test)" in result.text
    assert set(dm.tables["db.public.orders"].columns) == {"notes"}


def test_key_named_after_the_root_without_a_foreign_key_becomes_a_guessed_relation() -> None:
    result, dm = make()
    # orders.user_id has a foreign key, so only events.user_id is guessed.
    assert [(r.from_, r.to) for r in dm.relations] == [
        ("db.public.events.user_id", "db.public.users.id")
    ]
    assert "guessed relation: public.events.user_id -> public.users.id" in result.notes


def test_tables_with_an_email_are_matched_on_it() -> None:
    _, dm = make()
    leads = dm.tables["db.public.leads"]
    assert [(m.key, m.column) for m in leads.match] == [("email", "work_email")]
    assert dm.tables["db.public.users"].match == ()  # the root is found by its keys


def test_the_draft_plans_without_problems() -> None:
    _, dm = make()
    built = plan.build(dm, {"db": SHOP_SCHEMA})
    assert built.ok, built.problems


def test_unlinked_table_without_an_email_is_flagged_for_review() -> None:
    reports = [*SHOP, col("kyc", "id", "bigint"), col("kyc", "aadhaar", pii=PiiCategory.AADHAAR)]
    schema = Schema.build(SHOP_SCHEMA.foreign_keys, primary_keys={**SHOP_SCHEMA.primary_keys})
    result, dm = make(reports, schema)
    assert "db.public.kyc" in dm.tables  # so lint passes; plan says it is unreachable
    assert result.unreachable == (("public", "kyc"),)
    assert "# TODO: nothing links this table to the root" in result.text
    problems = plan.build(dm, {"db": schema}).problems
    assert [p.path for p in problems if "cannot be reached" in p.message] == ["db.public.kyc"]


@pytest.mark.parametrize("root", ["leads", "public.leads"])
def test_root_can_be_named(root: str) -> None:
    _, dm = make(root=root)
    assert dm.principal.root == "db.public.leads"


@pytest.mark.parametrize("root", ["nope", "other.users"])
def test_unknown_root_is_refused(root: str) -> None:
    with pytest.raises(DraftError, match="no such table"):
        make(root=root)


def test_a_tie_for_the_root_is_refused() -> None:
    reports = [
        col("a", "id", "bigint"),
        col("a", "email", pii=PiiCategory.EMAIL),
        col("b", "id", "bigint"),
        col("b", "email", pii=PiiCategory.EMAIL),
    ]
    with pytest.raises(DraftError, match=r"public\.a, public\.b"):
        make(reports, Schema.build(primary_keys=pks("a", "b")))


def test_no_person_table_is_refused() -> None:
    reports = [col("t", "id", "bigint"), col("t", "notes", pii=PiiCategory.FREE_TEXT)]
    with pytest.raises(DraftError, match="pass --root"):
        make(reports, Schema.build(primary_keys=pks("t")))


def test_composite_key_root_is_refused() -> None:
    schema = Schema.build(primary_keys={("public", "users"): ("org", "id")})
    with pytest.raises(DraftError, match="single-column primary key"):
        make([col("users", "email", pii=PiiCategory.EMAIL)], schema, root="users")


MONEY = [
    *SHOP,
    col("invoices", "id", "bigint"),
    col("invoices", "order_id", "bigint"),
    col("invoices", "created_by", "text"),
    col("invoices", "issued_at", "timestamp with time zone"),
    col("invoices", "billing_name", pii=PiiCategory.NAME),
    col("payments", "id", "bigint"),
    col("payments", "user_id", "bigint"),
    col("payments", "upi_id", pii=PiiCategory.UPI_ID),
]
MONEY_SCHEMA = Schema.build(
    [
        *SHOP_SCHEMA.foreign_keys,
        fk("invoices", "order_id", "orders"),
        fk("payments", "user_id", "users"),
    ],
    not_null=[("public", "orders", "notes")],
    primary_keys=pks("users", "orders", "order_lines", "invoices", "payments"),
)


def test_financial_records_are_kept_and_the_draft_still_plans() -> None:
    result, dm = make(MONEY, MONEY_SCHEMA)

    invoices = dm.tables["db.public.invoices"]
    assert invoices.erase is TableErase.RETAIN
    assert invoices.retain is not None
    assert invoices.retain.reason.startswith("TODO")
    assert (invoices.retain.period, invoices.retain.from_column) == ("P8Y", "issued_at")

    # Kept invoices point at orders, so orders are kept with the person cleared out.
    orders = dm.tables["db.public.orders"]
    assert orders.erase is TableErase.UPDATE_COLUMNS
    strategies = {name: str(c.strategy) for name, c in orders.columns.items()}
    assert strategies == {"user_id": "nullify", "notes": "pseudonymize"}  # notes is NOT NULL

    # Payments point straight at the person: their data stays, the link is cleared.
    payments = dm.tables["db.public.payments"]
    assert payments.erase is TableErase.UPDATE_COLUMNS
    assert str(payments.columns["user_id"].strategy) == "nullify"
    assert str(payments.columns["upi_id"].strategy) == "retain"

    # Order lines hold no personal data and hang off kept orders: nothing to erase.
    assert "db.public.order_lines" not in dm.tables
    assert result.left_out == (("public", "order_lines"),)
    assert any("confirm reason and period: public.invoices" in n for n in result.notes)

    built = plan.build(dm, {"db": MONEY_SCHEMA})
    assert built.ok, built.problems


@pytest.mark.parametrize(
    ("table", "kept"),
    [
        ("invoices", True),
        ("payments", True),
        ("wallet_transactions", True),
        ("audit_logs", True),
        ("payment_methods", False),  # the person's saved cards: theirs to erase
        ("saved_cards", False),
        ("orders", False),
    ],
)
def test_which_names_look_like_records_to_keep(table: str, kept: bool) -> None:
    reports = [
        col("users", "id", "bigint"),
        col("users", "email", pii=PiiCategory.EMAIL),
        col(table, "id", "bigint"),
        col(table, "user_id", "bigint"),
        col(table, "note", pii=PiiCategory.FREE_TEXT),
    ]
    schema = Schema.build([fk(table, "user_id", "users")], primary_keys=pks("users", table))
    _, dm = make(reports, schema)
    assert (dm.tables[f"db.public.{table}"].erase is not TableErase.DELETE_ROW) is kept


@pytest.mark.parametrize("name", ["on", "no", "null", "a#b", "Mixed:Case", "1st", "x'y"])
def test_awkward_names_survive_yaml(name: str) -> None:
    reports = [
        col("users", "id", "bigint"),
        col("users", "email", pii=PiiCategory.EMAIL),
        col("users", name, pii=PiiCategory.NAME),
    ]
    _, dm = make(reports, Schema.build(primary_keys=pks("users")))
    assert name in dm.tables["db.public.users"].columns
