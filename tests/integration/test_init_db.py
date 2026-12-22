"""vilopa init on the demo shop: the draft must lint clean, plan without problems, and
cover every table the hand-written map covers. Runs only when VILOPA_APP_PG_DSN is set."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType

import psycopg
import pytest
from typer.testing import CliRunner, Result

from vilopa.cli import app
from vilopa.connectors import postgres
from vilopa.core import datamap, plan

pytestmark = pytest.mark.db
runner = CliRunner()
Conn = psycopg.Connection[tuple[object, ...]]


@pytest.fixture
def seeded(conn: Conn, seed_module: ModuleType) -> Conn:
    seed_module.load(conn, seed_module.generate(seed=42, customers=120))
    conn.commit()
    return conn


def init(out: Path, *args: str) -> Result:
    return runner.invoke(
        app,
        ["init", "-o", str(out), "--dsn-env", "VILOPA_APP_PG_DSN", "--connector", "app_pg", *args],
    )


def test_draft_of_the_demo_shop_lints_and_plans(
    seeded: Conn, demo_datamap_path: Path, tmp_path: Path
) -> None:
    out = tmp_path / "datamap.yaml"
    result = init(out)
    assert result.exit_code == 0, result.output
    assert "guessed relation: public.events.customer_id -> public.customers.id" in result.output

    drafted = datamap.load(out)
    hand = datamap.load(demo_datamap_path)
    assert drafted.principal.root == hand.principal.root
    assert set(drafted.principal.keys) == set(hand.principal.keys)
    assert set(drafted.tables) >= set(hand.tables)
    tickets = drafted.tables["app_pg.public.support_tickets"]
    assert [(m.key, m.column) for m in tickets.match] == [("email", "contact_email")]
    # Financial records are kept without any editing, as in the hand-written map.
    erase = {name.split(".")[-1]: str(t.erase) for name, t in drafted.tables.items()}
    assert erase["invoices"] == erase["payments"] == "retain"
    assert erase["orders"] == "update_columns"
    assert "order_items" not in erase

    lint = runner.invoke(app, ["lint", str(out)])
    assert lint.exit_code == 0, lint.output
    assert "0 error(s), 0 warning(s)" in lint.output

    built = plan.build(drafted, {"app_pg": postgres.schema_info(seeded)})
    assert built.ok, built.problems


def test_erasing_with_the_unedited_draft_keeps_every_invoice(
    seeded: Conn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mistake a user makes by trusting the draft must not cost them tax records."""
    out = tmp_path / "datamap.yaml"
    assert init(out).exit_code == 0
    monkeypatch.setenv("VILOPA_PEPPER", "draft-test-pepper-0123456789abcdef")
    row = seeded.execute(
        "SELECT c.id, c.email FROM customers c WHERE EXISTS (SELECT 1 FROM orders o"
        " JOIN invoices i ON i.order_id = o.id WHERE o.customer_id = c.id) LIMIT 1"
    ).fetchone()
    assert row is not None
    customer_id, email = row

    def count(sql: str, *params: object) -> object:
        found = seeded.execute(sql, params).fetchone()
        assert found is not None
        return found[0]

    invoices = count("SELECT count(*) FROM invoices")
    payments = count("SELECT count(*) FROM payments")
    seeded.commit()

    result = runner.invoke(app, ["erase", str(out), "--principal", f"email:{email}", "--execute"])
    assert result.exit_code in (0, 3), result.output  # 3: residue in someone else's text
    assert count("SELECT count(*) FROM invoices") == invoices
    assert count("SELECT count(*) FROM payments") == payments
    assert count("SELECT count(*) FROM customers WHERE id = %s", customer_id) == 0
    assert count("SELECT count(*) FROM orders WHERE customer_id = %s", customer_id) == 0


def test_draft_holds_no_values(seeded: Conn, tmp_path: Path) -> None:
    out = tmp_path / "datamap.yaml"
    assert init(out).exit_code == 0
    row = seeded.execute("SELECT email, phone, full_name FROM customers LIMIT 1").fetchone()
    assert row is not None
    text = out.read_text(encoding="utf-8")
    for value in row:
        assert value is None or str(value) not in text


def test_init_does_not_overwrite(seeded: Conn, tmp_path: Path) -> None:
    out = tmp_path / "datamap.yaml"
    out.write_text("mine\n", encoding="utf-8")
    assert init(out).exit_code == 2
    assert out.read_text(encoding="utf-8") == "mine\n"
    assert init(out, "--force").exit_code == 0
