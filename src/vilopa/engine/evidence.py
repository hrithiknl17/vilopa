"""The evidence record of one erasure run: what was asked, what was done, what was kept.

Holds counts, names, hashes and reasons, never personal values (ADR 0002). Identifiers
appear only as keyed hashes, so the record can be kept as long as the law asks without
itself becoming a store of the data it proves was removed.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from vilopa import __version__
from vilopa.core.datamap import ColumnStrategy, DataMap, TableErase
from vilopa.core.plan import Plan
from vilopa.engine.execute import Pepper, Result

EVIDENCE_VERSION = 1


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def plan_hash(plan: Plan) -> str:
    """A stable hash of the plan, so evidence names exactly the plan that ran."""
    canonical = json.dumps(plan.to_json(), sort_keys=True, separators=(",", ":"))
    return sha256_hex(canonical.encode())


def record(
    *,
    result: Result,
    plan: Plan,
    dm: DataMap,
    datamap_path: Path,
    principal: Mapping[str, Sequence[str]],
    pepper: Pepper,
    started_at: datetime,
    finished_at: datetime,
) -> dict[str, Any]:
    return {
        "evidence_version": EVIDENCE_VERSION,
        "vilopa_version": __version__,
        "request": {
            "type": "erasure",
            "identifiers": [
                {
                    "key": key,
                    "hmac": pepper.digest("vilopa-principal-v1", f"{key}:{value}"),
                    "key_id": pepper.key_id,
                }
                for key in sorted(principal)
                for value in sorted(principal[key])
            ],
        },
        "datamap": {
            "path": datamap_path.as_posix(),
            "sha256": sha256_hex(datamap_path.read_bytes()),
        },
        "plan_sha256": plan_hash(plan),
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "outcome": str(result.outcome),
        "targets": dict(sorted(result.targets.items())),
        "steps": [
            {"index": s.index, "kind": str(s.kind), "table": s.table, "rows": s.rows}
            for s in result.steps
        ],
        "retained": _retained(dm, result),
        "verification": {
            "residue": [
                {"column": r.column, "key": r.key, "match": r.match, "rows": r.rows}
                for r in result.residue
            ],
        },
        "problems": [{"path": p.path, "message": p.message} for p in result.problems],
    }


def _retained(dm: DataMap, result: Result) -> list[dict[str, Any]]:
    """Every table or column kept on purpose, with its stated reason and period."""
    out: list[dict[str, Any]] = []
    for ref, table in sorted(dm.tables.items()):
        rows = result.targets.get(ref, 0)
        if table.erase is TableErase.RETAIN and table.retain is not None:
            out.append({"table": ref, "rows": rows, **table.retain.model_dump(exclude_none=True)})
        for name, column in table.columns.items():
            if column.strategy is ColumnStrategy.RETAIN and column.retain is not None:
                out.append(
                    {
                        "column": f"{ref}.{name}",
                        "rows": rows,
                        **column.retain.model_dump(exclude_none=True),
                    }
                )
    return out
