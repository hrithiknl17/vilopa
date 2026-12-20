"""System test: erase one seeded customer and check the whole database.

The oracle is independent of the planner. Before the run, every row of every table is
read. The expected after-state is derived from that snapshot by hand-written rules for the
demo map. After the run, the database must equal it exactly:

* **canary**: the customer's token appears nowhere except the retained invoices;
* **bystanders**: every other row is unchanged, except the two detach changes the plan
  promises (people the customer referred, orders pointing at the customer's addresses).

Runs only when VILOPA_APP_PG_DSN is set.
"""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import psycopg
import pytest
from psycopg import sql
from typer.testing import CliRunner

from vilopa.cli import app
from vilopa.engine.execute import Pepper, pseudonym

pytestmark = pytest.mark.db

Conn = psycopg.Connection[tuple[object, ...]]
State = dict[str, dict[tuple[Any, ...], dict[str, Any]]]
runner = CliRunner()
PEPPER = "system-test-pepper-0123456789abcdef"
TABLES = (
    "customers",
    "addresses",
    "products",
    "orders",
    "order_items",
    "invoices",
    "payments",
    "reviews",
    "support_tickets",
    "wishlists",
    "events",
)


@pytest.fixture
def seeded(conn: Conn, seed_module: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Conn:
    seed_module.load(conn, seed_module.generate(seed=42, customers=120))
    conn.commit()
    monkeypatch.setenv("VILOPA_PEPPER", PEPPER)
    return conn


def snapshot(conn: Conn) -> State:
    state: State = {}
    for table in TABLES:
        cur = conn.execute(sql.SQL("SELECT * FROM {}").format(sql.Identifier(table)))
        names = [d.name for d in cur.description or ()]
        rows = {}
        for values in cur.fetchall():
            row = {n: _plain(v) for n, v in zip(names, values, strict=True)}
            key = (row["customer_id"], row["product_id"]) if table == "wishlists" else (row["id"],)
            rows[key] = row
        state[table] = rows
    conn.commit()
    return state


def _plain(value: Any) -> Any:
    if isinstance(value, ipaddress.IPv4Address | ipaddress.IPv6Address):
        return str(value)
    return value


def expected_after(before: State, cid: int, email: str) -> State:
    """What erasing customer `cid` must do, written from the data map by hand."""
    after: State = {t: {k: dict(r) for k, r in rows.items()} for t, rows in before.items()}
    principal = {"email": [email.lower()]}
    token = pseudonym(Pepper(PEPPER.encode()), principal, "app_pg.public.payments.upi_id")

    addresses = {k for k, r in before["addresses"].items() if r["customer_id"] == cid}
    orders = {k for k, r in before["orders"].items() if r["customer_id"] == cid}
    order_ids = {k[0] for k in orders}

    for r in after["customers"].values():
        if r["referred_by_customer_id"] == cid:
            r["referred_by_customer_id"] = None
    for r in after["orders"].values():
        if (r["address_id"],) in addresses:
            r["address_id"] = None
    for k in orders:
        after["orders"][k].update(customer_id=None, address_id=None, delivery_notes=None)
    for r in after["payments"].values():
        if r["order_id"] in order_ids and r["upi_id"] is not None:
            r["upi_id"] = token

    def drop(table: str, rows: set[tuple[Any, ...]]) -> None:
        for k in rows:
            del after[table][k]

    drop("customers", {(cid,)})
    drop("addresses", addresses)
    for table in ("reviews", "wishlists", "events"):
        drop(table, {k for k, r in before[table].items() if r["customer_id"] == cid})
    drop(
        "support_tickets",
        {
            k
            for k, r in before["support_tickets"].items()
            if r["customer_id"] == cid or r["contact_email"].lower() == email.lower()
        },
    )
    return after


def pick(before: State) -> dict[str, Any]:
    """A customer who exercises every hard path: referred others, has a guest ticket, a
    UPI payment and a retained invoice."""
    referrers = {r["referred_by_customer_id"] for r in before["customers"].values()}
    guests = {
        r["contact_email"] for r in before["support_tickets"].values() if not r["customer_id"]
    }
    upi = {r["order_id"] for r in before["payments"].values() if r["upi_id"]}
    invoiced = {r["order_id"] for r in before["invoices"].values()}
    for c in before["customers"].values():
        orders = {r["id"] for r in before["orders"].values() if r["customer_id"] == c["id"]}
        if c["id"] in referrers and c["email"] in guests and orders & upi and orders & invoiced:
            return c
    pytest.fail("the seed has no customer that covers every path; change the seed size")


def canary_hits(state: State, token: str) -> set[str]:
    return {
        table
        for table, rows in state.items()
        for row in rows.values()
        if any(token in json.dumps(v, default=str) for v in row.values())
    }


def erase(datamap: Path, *args: str) -> Any:
    return runner.invoke(app, ["erase", str(datamap), "--execute", *args])


def test_erase_changes_exactly_what_the_map_says(
    seeded: Conn, demo_datamap_path: Path, tmp_path: Path
) -> None:
    before = snapshot(seeded)
    customer = pick(before)
    token = customer["full_name"].rsplit(" ", 1)[1]
    assert canary_hits(before, token) >= {"customers", "addresses", "invoices"}
    evidence = tmp_path / "evidence.json"

    principal = f"email:{customer['email']}"
    result = erase(demo_datamap_path, "--principal", principal, "--evidence", str(evidence))

    assert result.exit_code == 0, result.output
    assert "completed: erased and verified" in result.output
    after = snapshot(seeded)
    want = expected_after(before, customer["id"], customer["email"])
    for table in TABLES:
        assert after[table] == want[table], table
    assert canary_hits(after, token) == {"invoices"}  # retained tax records, by design

    record = json.loads(evidence.read_text(encoding="utf-8"))
    assert record["outcome"] == "completed"
    assert record["targets"]["app_pg.public.customers"] == 1
    assert record["verification"]["residue"] == []
    assert [r.get("table") or r.get("column") for r in record["retained"]] == [
        "app_pg.public.invoices",
        "app_pg.public.payments.provider_ref",
    ]
    text = evidence.read_text(encoding="utf-8")
    for value in (customer["email"], token, customer["phone"][-10:]):
        assert value not in text  # evidence holds hashes and counts, never values


def test_second_run_is_a_no_op(seeded: Conn, demo_datamap_path: Path) -> None:
    customer = pick(snapshot(seeded))
    args = ("--principal", f"email:{customer['email']}")
    assert erase(demo_datamap_path, *args).exit_code == 0
    once = snapshot(seeded)

    result = erase(demo_datamap_path, *args)

    assert result.exit_code == 0, result.output
    assert "nothing_found" in result.output
    assert snapshot(seeded) == once


def test_blast_guard_rolls_everything_back(seeded: Conn, demo_datamap_path: Path) -> None:
    before = snapshot(seeded)
    customer = pick(before)

    result = erase(demo_datamap_path, "--principal", f"user_id:{customer['id']}", "--max-rows", "2")

    assert result.exit_code == 1
    assert "refused; everything was rolled back" in result.output
    assert snapshot(seeded) == before


def test_identifier_left_in_someone_elses_text_is_reported(
    seeded: Conn, demo_datamap_path: Path
) -> None:
    before = snapshot(seeded)
    customer = pick(before)
    other = next(c for c in before["customers"].values() if c["id"] != customer["id"])
    seeded.execute(
        "INSERT INTO support_tickets (customer_id, contact_email, subject, body, created_at)"
        " VALUES (%s, %s, 'Referral', %s, now())",
        (other["id"], other["email"], f"My friend {customer['email'].upper()} sent me here"),
    )
    seeded.commit()

    result = erase(demo_datamap_path, "--principal", f"user_id:{customer['id']}")

    assert result.exit_code == 3, result.output
    assert "residue: app_pg.public.support_tickets.body contains the email in 1 row(s)" in (
        result.output
    )
    remaining = seeded.execute("SELECT count(*) FROM customers WHERE id = %s", (customer["id"],))
    assert remaining.fetchone() == (0,)  # the run itself committed


def test_without_execute_only_the_plan_is_shown(seeded: Conn, demo_datamap_path: Path) -> None:
    before = snapshot(seeded)
    customer = pick(before)

    result = runner.invoke(
        app, ["erase", str(demo_datamap_path), "--principal", f"email:{customer['email']}"]
    )

    assert result.exit_code == 0, result.output
    assert "dry run: add --execute to change data" in result.output
    assert snapshot(seeded) == before


def test_evidence_without_execute_is_refused(
    seeded: Conn, demo_datamap_path: Path, tmp_path: Path
) -> None:
    evidence = tmp_path / "evidence.json"
    result = runner.invoke(
        app,
        ["erase", str(demo_datamap_path), "--principal", "user_id:1", "--evidence", str(evidence)],
    )
    assert result.exit_code == 2
    assert "--evidence needs --execute" in result.output
    assert not evidence.exists()


def test_execute_needs_a_pepper(
    seeded: Conn, demo_datamap_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VILOPA_PEPPER")
    result = erase(demo_datamap_path, "--principal", "user_id:1")
    assert result.exit_code == 2
    assert "VILOPA_PEPPER" in result.output
