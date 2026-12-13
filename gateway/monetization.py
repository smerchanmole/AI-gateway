"""Value recorded token usage at the current, locally configured EUR rates."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
from typing import Any

from gateway.log_store import MADRID


PERIODS = ("hour", "today", "total")


def _rates(runtime: Path, update=None):
    """Keep pricing separate from the model YAML so editing it needs no restart."""
    path = runtime / "monetization.sqlite3"
    if update is None and not path.exists():
        return {}
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS rates (
            model TEXT PRIMARY KEY, input_price TEXT NOT NULL, output_price TEXT NOT NULL,
            budget TEXT
        )""")
        if update is not None:
            model, input_price, output_price, budget = update
            if input_price is None or output_price is None:
                db.execute("DELETE FROM rates WHERE model = ?", (model,))
            else:
                db.execute("INSERT OR REPLACE INTO rates VALUES (?, ?, ?, ?)",
                           (model, str(input_price), str(output_price), str(budget) if budget is not None else None))
        return {model: (Decimal(input_price), Decimal(output_price), Decimal(budget) if budget is not None else None)
                for model, input_price, output_price, budget in db.execute("SELECT * FROM rates")}


def save_rate(runtime: Path, model: str, input_price: Decimal | None, output_price: Decimal | None,
              budget: Decimal | None = None):
    _rates(runtime, (model, input_price, output_price, budget))


def _usage_rows(path: Path, cutoffs: tuple[str, str, str], model: str | None = None):
    """Aggregate without opening prompts or embeddings in Python, even for legacy logs."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        columns = {column[1] for column in db.execute("PRAGMA table_info(requests)")}
        if not columns:
            return []
        token_expressions = []
        for column, alternate in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
            values = [column] if column in columns else []
            if "response_json" in columns:
                values.extend(f"CASE WHEN json_valid(response_json) THEN "
                              f"CAST(json_extract(response_json, '$.usage.{key}') AS INTEGER) END"
                              for key in (column, alternate))
            token_expressions.append("MAX(0, COALESCE(" + ", ".join([*values, "0"]) + "))"
                                     if values else "0")
        # Older callbacks stored host-local timestamps without an offset. The
        # SQLite insertion timestamp is UTC and survives moves between hosts.
        timestamp = """CASE WHEN LOWER(SUBSTR(started_at, -1)) = 'z'
                       OR SUBSTR(started_at, -6, 1) IN ('+', '-')
                       THEN started_at ELSE created_at END""" if "started_at" in columns else "created_at"
        prompt, completion = token_expressions
        if model is not None:
            return db.execute(f"""SELECT COALESCE(SUM({prompt}), 0), COALESCE(SUM({completion}), 0)
                                FROM requests WHERE model = ? AND status = 'success'""", (model,)).fetchall()
        return db.execute(f"""
            WITH usage AS (
                SELECT model, julianday({timestamp}) AS at, {prompt} AS p, {completion} AS c
                FROM requests WHERE status = 'success'
            )
            SELECT model, SUM(CASE WHEN at >= julianday(?) THEN p ELSE 0 END),
                   SUM(CASE WHEN at >= julianday(?) THEN c ELSE 0 END),
                   SUM(CASE WHEN at >= julianday(?) THEN p ELSE 0 END),
                   SUM(CASE WHEN at >= julianday(?) THEN c ELSE 0 END),
                   SUM(p), SUM(c), SUM(p = 0 AND c = 0)
            FROM usage WHERE at IS NULL OR at <= julianday(?) GROUP BY model
        """, (cutoffs[0], cutoffs[0], cutoffs[1], cutoffs[1], cutoffs[2])).fetchall()


def _logs(runtime: Path) -> list[Path]:
    paths = sorted((runtime / "logs").glob("????-??-??.sqlite3"))
    legacy = runtime / "requests.sqlite3"
    if legacy.exists():
        paths.append(legacy)
    return paths


def budget_exhausted(runtime: Path, model: str) -> bool:
    """Apply the cap to logged, successful calls at the current model prices."""
    path = runtime / "monetization.sqlite3"
    if not path.exists():
        return False
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'rates'").fetchone():
            return False
        rate = db.execute("SELECT input_price, output_price, budget FROM rates WHERE model = ?", (model,)).fetchone()
    if not rate or rate[2] is None:
        return False
    input_price, output_price, budget = map(Decimal, rate)
    spent = Decimal(0)
    for path in reversed(_logs(runtime)):
        for prompt, completion in _usage_rows(path, ("", "", ""), model):
            spent += prompt * input_price + completion * output_price
        if spent >= budget:
            return True
    return spent >= budget


def overview(runtime: Path, models: list[dict[str, Any]], now: datetime | None = None):
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    midnight = now.astimezone(MADRID).replace(hour=0, minute=0, second=0, microsecond=0)
    cutoffs = ((now - timedelta(hours=1)).isoformat(), midnight.isoformat(), now.isoformat())
    rates = _rates(runtime)
    usage: dict[str, list[int]] = {}
    for path in _logs(runtime):
        for name, *counts in _usage_rows(path, cutoffs):
            current = usage.setdefault(name, [0] * 7)
            for index, count in enumerate(counts):
                current[index] += count or 0

    providers = {model["name"]: model["provider_model"] for model in models}
    totals = dict.fromkeys(PERIODS, Decimal(0))
    result = []
    for name in sorted(providers.keys() | usage.keys() | rates.keys(), key=str.casefold):
        counts = usage.get(name, [0] * 7)
        rate = rates.get(name)
        periods = {}
        for index, period in enumerate(PERIODS):
            input_tokens, output_tokens = counts[index * 2:index * 2 + 2]
            cost = input_tokens * rate[0] + output_tokens * rate[1] if rate else None
            if cost is not None:
                totals[period] += cost
            periods[period] = {
                "input_tokens": input_tokens, "output_tokens": output_tokens,
                "cost": str(cost) if cost is not None else None,
            }
        result.append({
            "name": name, "provider": providers.get(name), "periods": periods,
            "input_price": str(rate[0]) if rate else None,
            "output_price": str(rate[1]) if rate else None,
            "budget": str(rate[2]) if rate and rate[2] is not None else None,
            "budget_exhausted": bool(rate and rate[2] is not None and Decimal(periods["total"]["cost"]) >= rate[2]),
            "calls_without_tokens": counts[6],
        })
    return {"currency": "EUR", "totals": {period: str(cost) for period, cost in totals.items()},
            "models": result}
