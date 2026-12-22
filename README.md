# vilopa

Delete a person's data from every system you mapped, prove it, and hit the deadline.
Self-hosted. DPDP-aware. Not legal advice.

> **Status: pre-alpha.** Try it on a copy of your data first. What exists today: the data map
> format with a validator, `vilopa init` to draft one from your database,
> `vilopa scan` and `vilopa lint` for finding personal data your map
> misses, `vilopa plan` for a dry run, `vilopa erase` for Postgres, and a demo shop
> seeded with canary data for testing erasure. Follow the [roadmap](#roadmap).

![vilopa lint catching an undocumented phone column](https://raw.githubusercontent.com/hrithiknl17/vilopa/main/docs/demo.gif)

## Install

```sh
pip install vilopa    # or: uv tool install vilopa
```

## Why this exists

- From May 2027, Indian companies must answer erasure and access requests within a fixed
  deadline and delete personal data once its purpose is served (DPDP Act and Rules).
- Personal data spreads across your database, file storage and SaaS tools. A hand-written
  delete script does not verify, does not track deadlines, and silently breaks when someone
  adds a new column holding a phone number.

## What it is not

- Not a consent manager (see [tsi-dpdp-cms](https://github.com/tsi-coop/tsi-dpdp-cms)).
- Not legal advice, and not "compliance in a box". Companies are compliant; tools are not.
- It cannot see copies you did not map, and it cannot rewrite old backups.

## The data map

You describe where personal data lives in a YAML file kept in your repo and reviewed in PRs:

```yaml
principal:
  root: app_pg.public.customers
  keys:
    email: { column: email, normalize: email }

tables:
  app_pg.public.invoices:
    erase: retain
    retain:
      reason: Tax invoices must be kept as issued.
      period: P8Y
      from_column: issued_at
```

See the full demo map in [`examples/bharat-bazaar/datamap.yaml`](examples/bharat-bazaar/datamap.yaml)
and the JSON Schema in [`schemas/datamap.schema.json`](schemas/datamap.schema.json). Editors with the
YAML language server get completion and validation from it.

```console
$ uv run vilopa datamap validate examples/bharat-bazaar/datamap.yaml
examples/bharat-bazaar/datamap.yaml: ok (9 tables, 1 connector(s))
```

### Start with a draft: `vilopa init`

You do not have to write the map from scratch. Point `init` at a copy of your database:

```console
$ export DATABASE_URL=postgresql://...
$ vilopa init
wrote datamap.yaml: 9 tables. Review it before erasing:
  - root: public.customers (the table whose row is the person)
  - kept, as the names look financial; confirm reason and period: public.invoices, public.payments
  - kept because kept records point at them, personal data cleared: public.orders
  - every other table is set to erase: delete_row
  - left out, nothing to erase: public.order_items
  - guessed relation: public.events.customer_id -> public.customers.id
```

The draft picks the table that is the person (pass `--root schema.table` if it guesses
wrong), maps every table linked to it and every column that looks like personal data, and
matches tables with an email column on the email, for guest rows with no user id. A
`customer_id` column with no foreign key becomes a relation marked as guessed. Weaker
findings appear as `# maybe` comments. The draft lints clean against the database it came
from, and holds names and counts only, never values.

Tables named like financial records (invoices, payments, transactions, ledgers, refunds,
audit logs) are **kept by default**, with a TODO reason and an 8-year period. The draft never
deletes them unless you tell it to. Rows they point at (orders) are kept too, with the
person's data cleared and their links set to NULL. Everything else is deleted.

It is a draft. **Confirm every `TODO` reason and period with your advisor**, and mark any
other records you must keep, before you erase anything. It never overwrites an existing
file without `--force`.

## Finding personal data: `vilopa scan` and `vilopa lint`

`vilopa scan` lists the columns of a live Postgres database that look like personal data, from
their names, types and a sample of their values. It recognises Indian identifiers by shape:
mobile numbers in any common format, PAN, GSTIN, Aadhaar (with its check digit), UPI IDs and
PIN codes, as well as emails, IP addresses, and free text with emails or phone numbers inside.

```console
$ DATABASE_URL=postgresql://... uv run vilopa scan --connector app_pg
COLUMN                                       CATEGORY     CONFIDENCE  WHY
app_pg.public.customers.email                email        high        name suggests email; 200/200 sampled values look like email
app_pg.public.customers.pan                  pan          high        name suggests pan; 94/94 sampled values look like pan
app_pg.public.events.properties              free_text    medium      36/200 sampled values contain an email address or phone number
app_pg.public.events.ip                      ip_address   high        column type is inet
app_pg.public.products.name                  name         low         name suggests name
...
71 columns scanned, 22 look like personal data (14 high, 6 medium, 2 low)
```

`vilopa lint` fails when the database and the map disagree: a column that looks like personal
data at medium confidence or above is not in the map, or the map names a table or column that
no longer exists. Columns you reviewed and marked `pii: none` never fail the lint.

```console
$ uv run vilopa lint examples/bharat-bazaar/datamap.yaml
examples/bharat-bazaar/datamap.yaml: error: app_pg.public.customers.alt_mobile: looks like phone (high: name suggests phone); not in the data map
examples/bharat-bazaar/datamap.yaml: app_pg: 1 error(s), 0 warning(s)
```

Both connect read-only with a statement timeout, and never print, log or store a sampled
value: reports carry categories, confidences and counts only. Sampling reads the first rows a
table returns, not a random sample; `--sample-rows 0` classifies by name and type alone, which
is what you want against a freshly migrated, empty CI database.

### In CI

Run your migrations against a throwaway database, then lint the map in the same job:

```yaml
- uses: hrithiknl17/vilopa@v0.0.1  # pin a commit SHA in real use
  env:
    VILOPA_APP_PG_DSN: postgresql://app:app@localhost:5432/app  # the map's dsn_env
  with:
    datamap: privacy/datamap.yaml
    sample-rows: 0
```

## Dry run: `vilopa plan`

`vilopa plan` shows what erasing one person would do, without changing anything. It reads
foreign keys from the database, finds the person's rows in every mapped table, and prints
the steps in the order they must run:

```console
$ uv run vilopa plan examples/bharat-bazaar/datamap.yaml --principal email:priya@example.test
```

- **Resolve, parent first.** Rows are found from the identifiers you give (`email`, `phone`
  in any format, `user_id`), then through foreign keys, declared `relations` and `match`
  columns. Every target set is read before anything changes, so detaching an order from the
  customer cannot hide the invoices found through that order.
- **Mutate, child first.** References from other rows to rows being deleted are set to NULL
  first (for example, customers the person referred keep their accounts). Then each table is
  deleted or updated, children before parents. Retained tables are listed with their reason.
- **Refused plans exit 1.** A kept row that would point at a deleted row, an unmapped table
  with a foreign key into a deleted table, a NOT NULL column the plan must clear, a table
  the planner cannot reach, identifiers that match more than one person, or a step above the
  blast-radius limit (`--max-rows`, default 10,000; `--max-fraction`, default 5% of a table
  once a step touches over 100 rows). The planner never relies on `ON DELETE CASCADE`.

Without `--principal`, only the plan's structure is shown. `--json` prints it for tools.

## Erasing: `vilopa erase`

```console
$ export VILOPA_PEPPER=...   # 32+ character secret; keep it like a signing key
$ uv run vilopa erase examples/bharat-bazaar/datamap.yaml \
    --principal email:priya@example.test --execute --evidence evidence.json
```

Without `--execute` it only shows the plan. With it, each connector runs in one
transaction ([ADR 0004](docs/adr/0004-one-transaction-per-connector.md)): target rows are
read and locked, the blast radius is checked again on real counts, the steps run, and the
result is verified before commit. A step that changes a different number of rows than it
locked, a row still found after its delete, or a blast-radius breach rolls everything back.

- `pseudonymize` writes a keyed token (`vp_<key id>_…`), the same one for the same person and
  column, so a repeat run changes nothing and reports still group the person's rows. NULLs
  stay NULL.
- After the run, every mapped email, phone and free-text column that is not retained is
  searched for the person's identifiers. A hit (say, a friend's support ticket quoting the
  email) is reported as residue: the run commits, and the command exits 3 so a person looks.
- The evidence record holds counts, keyed hashes of the identifiers, the data map and plan
  hashes, and every retain reason. Never the values.

Exit codes: 0 erased (or nothing matched), 1 refused and rolled back, 2 bad input, 3
committed with residue.

## Development

Needs [uv](https://docs.astral.sh/uv/) and Docker.

```sh
make dev        # uv sync + start Postgres 16 on 127.0.0.1:55432
make seed       # load the Bharat Bazaar demo shop
make check      # ruff, mypy --strict, unit tests
make test-db    # integration tests against the dev database
```

No `make` (for example on Windows)? The same steps:

```sh
uv sync
docker compose -f deploy/compose.dev.yml up -d --wait
uv run python examples/bharat-bazaar/seed.py
uv run ruff check . && uv run mypy && uv run pytest -m "not db"
VILOPA_APP_PG_DSN=postgresql://vilopa:vilopa@127.0.0.1:55432/bharat_bazaar uv run pytest -m db
```

### The demo shop and its canaries

`examples/bharat-bazaar` is a small Indian e-commerce schema with shapes that make erasure
hard on purpose: a self-referencing FK, orders kept for accounting, tax invoices that must be
retained, guest support tickets linked only by email, an analytics table with no foreign key,
and phone numbers inside free text in four different formats.

Every seeded customer carries a unique canary token in their personal fields. The erasure
tests check two things: after erasing one customer, their token appears nowhere
(**canary**), and every other customer's rows are unchanged (**bystander**). The seed is
deterministic, so failures reproduce.

## Architecture decisions

- [0001 Postgres is the job queue](docs/adr/0001-postgres-as-the-job-queue.md)
- [0002 Principals are stored as keyed hashes](docs/adr/0002-hmac-principals.md)
- [0003 No language model in the deletion path](docs/adr/0003-no-llm-in-the-deletion-path.md)
- [0004 One transaction per connector, for now](docs/adr/0004-one-transaction-per-connector.md)

## Roadmap

1. ~~**`vilopa scan` and `vilopa lint`**~~ (done): find PII-looking columns in a live Postgres
   schema, and fail CI when a migration adds one the data map does not cover. Ships as a
   GitHub Action. `vilopa init` drafts a data map from the same scan.
2. ~~**`vilopa plan`**~~ (done): resolve a person across tables through foreign keys and
   declared relations, order the deletes, and refuse plans that touch too many rows.
3. **`vilopa erase`** (Postgres done) / **`vilopa access`**: execute, verify, and write an
   evidence record. Next: Supabase auth and storage, S3, and `vilopa access`.
4. **Service**: request intake, approvals, deadlines, retention sweeps, connectors.

## License

[Apache-2.0](LICENSE)
