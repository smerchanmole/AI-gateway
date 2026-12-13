import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import HTTPException
import pytest

from gateway import litellm_callback, monetization
from gateway.log_store import daily_log_path, insert_log


def test_cost_windows_cross_midnight_and_revalue_when_prices_change(tmp_path):
    now = datetime.fromisoformat("2026-12-13T00:15:00+01:00")
    events = (
        ("2026-12-12T20:00:00+01:00", "success", 100, 0),
        ("2026-12-12T23:40:00+01:00", "success", 5, 2),
        ("2026-12-13T00:10:00+01:00", "success", 3, 4),
        ("2026-12-13T00:12:00+01:00", "error", 20, 20),
        ("2026-12-13T00:13:00+01:00", "success", 0, 0),
    )
    for stamp, status, prompt, completion in events:
        db = daily_log_path(tmp_path, datetime.fromisoformat(stamp).date())
        insert_log(db, "chat", status, 1, None,
                   {"usage": {"input_tokens": prompt, "output_tokens": completion}}, started_at=stamp)
    models = [{"name": "chat", "provider_model": "openai/chat"}]
    assert monetization.overview(tmp_path, models, now)["models"][0]["periods"]["today"]["cost"] is None
    monetization.save_rate(tmp_path, "chat", Decimal("0.01"), Decimal("0.02"), Decimal("1.20"))
    snapshot = monetization.overview(tmp_path, models, now)
    assert snapshot["totals"] == {"hour": "0.20", "today": "0.11", "total": "1.20"}
    assert snapshot["models"][0]["calls_without_tokens"] == 1
    assert snapshot["models"][0]["budget_exhausted"]
    assert monetization.budget_exhausted(tmp_path, "chat")
    monetization.save_rate(tmp_path, "chat", Decimal("0.005"), Decimal("0.01"), Decimal("1.20"))
    assert not monetization.budget_exhausted(tmp_path, "chat")
    assert monetization.overview(tmp_path, models, now)["totals"]["total"] == "0.600"


def test_credit_is_checked_for_public_alias_and_fallback(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setattr(litellm_callback, "_root", lambda: tmp_path)
    monetization.save_rate(runtime, "limited", Decimal("0.02"), Decimal("0.04"), Decimal(0))
    logger = litellm_callback.DashboardLogger()
    with pytest.raises(HTTPException, match="insufficient_credit") as error:
        asyncio.run(logger.async_pre_call_hook(None, None, {"model": "limited"}, "completion"))
    assert error.value.status_code == 402
    allowed = asyncio.run(logger.async_pre_call_hook(None, None, {"model": "other"}, "completion"))
    with pytest.raises(HTTPException, match="insufficient_credit"):
        asyncio.run(logger.async_pre_call_deployment_hook({
            "metadata": {**allowed["metadata"], "model_group": "limited"},
        }, "completion"))


def test_legacy_naive_start_time_uses_sqlite_utc_timestamp(tmp_path):
    log = daily_log_path(tmp_path)
    insert_log(log, "chat", "success", 100, None, {"usage": {"prompt_tokens": 2}},
               started_at="2099-12-13T23:59:00")
    now = datetime.now(timezone.utc) + timedelta(seconds=1)
    monetization.save_rate(tmp_path, "chat", Decimal("0.001"), Decimal(0))
    data = monetization.overview(tmp_path, [], now)
    assert data["totals"]["hour"] == "0.002"
