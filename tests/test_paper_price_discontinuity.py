"""Regression tests for paper price discontinuity safeguards."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from simmer_sdk.client import SimmerClient
from simmer_sdk.paper import PaperPortfolio


TARGET_MARKET_ID = "ca57711b-fbd0-461f-a317-6384086e70b6"
TARGET_QUESTION = "Real Madrid CF vs. Real Oviedo: O/U 1.5"


def _make_client_with_paper_book() -> SimmerClient:
    client = SimmerClient.__new__(SimmerClient)
    client._paper_portfolio = PaperPortfolio(starting_balance=10_000.0)
    return client


def _seed_yes_position(
    client: SimmerClient,
    *,
    shares: float = 312.5,
    cost: float = 50.0,
    entry_yes_price: float = 0.16,
) -> None:
    # Seed one YES position with a known reference price.
    client._paper_portfolio.log_trade(
        TARGET_MARKET_ID,
        "yes",
        "buy",
        shares=shares,
        cost=cost,
        price=entry_yes_price,
        venue="sim",
    )
    pos = client._paper_portfolio.get_position(TARGET_MARKET_ID)
    pos.last_question = TARGET_QUESTION


def test_blocks_sell_on_large_price_discontinuity(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _make_client_with_paper_book()
    _seed_yes_position(client)

    monkeypatch.setattr(client, "_settle_paper_positions", lambda: None)
    monkeypatch.setattr(
        client,
        "get_market_context",
        lambda _mid: {
            "market": {
                "id": TARGET_MARKET_ID,
                "question": TARGET_QUESTION,
                "status": "active",
                "external_price_yes": 0.845,
                "current_probability": 0.845,
            }
        },
    )

    before_balance = client._paper_portfolio.balance
    result = client._paper_trade(
        TARGET_MARKET_ID,
        side="yes",
        amount=None,
        shares=312.5,
        action="sell",
        venue="sim",
    )

    assert result.success is False
    assert result.skip_reason == "price_discontinuity"
    assert "Paper price discontinuity" in (result.error or "")
    assert client._paper_portfolio.balance == pytest.approx(before_balance)


def test_position_valuation_keeps_reference_price_on_discontinuity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _make_client_with_paper_book()
    _seed_yes_position(client)

    monkeypatch.setattr(
        client,
        "get_market_context",
        lambda _mid: {
            "market": {
                "id": TARGET_MARKET_ID,
                "question": TARGET_QUESTION,
                "status": "active",
                "external_price_yes": 0.845,
                "current_probability": 0.845,
            }
        },
    )

    positions = client._get_paper_positions()
    assert len(positions) == 1
    pos = positions[0]
    assert pos.current_price == pytest.approx(0.16)
    assert pos.current_value == pytest.approx(50.0)
    assert pos.pnl == pytest.approx(0.0)


def test_position_valuation_updates_on_normal_small_move(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _make_client_with_paper_book()
    _seed_yes_position(client)

    monkeypatch.setattr(
        client,
        "get_market_context",
        lambda _mid: {
            "market": {
                "id": TARGET_MARKET_ID,
                "question": TARGET_QUESTION,
                "status": "active",
                "external_price_yes": 0.15,
                "current_probability": 0.15,
            }
        },
    )

    positions = client._get_paper_positions()
    assert len(positions) == 1
    pos = positions[0]
    assert pos.current_price == pytest.approx(0.15)
    assert pos.current_value == pytest.approx(46.875)
    assert pos.pnl == pytest.approx(-3.125)


def test_position_valuation_falls_back_when_context_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _make_client_with_paper_book()
    _seed_yes_position(client)

    def _raise_context_error(_mid: str):
        raise RuntimeError("context unavailable")

    monkeypatch.setattr(client, "get_market_context", _raise_context_error)

    positions = client._get_paper_positions()
    assert len(positions) == 1
    pos = positions[0]
    assert pos.current_price == pytest.approx(0.16)
    assert pos.current_value == pytest.approx(50.0)
    assert pos.pnl == pytest.approx(0.0)


def test_blocks_trade_when_price_sources_diverge(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _make_client_with_paper_book()
    _seed_yes_position(client)

    monkeypatch.setattr(client, "_settle_paper_positions", lambda: None)
    # external_price_yes and current_probability point to opposite semantics.
    monkeypatch.setattr(
        client,
        "get_market_context",
        lambda _mid: {
            "market": {
                "id": TARGET_MARKET_ID,
                "question": TARGET_QUESTION,
                "status": "active",
                "external_price_yes": 0.16,
                "current_probability": 0.845,
            }
        },
    )

    result = client._paper_trade(
        TARGET_MARKET_ID,
        side="yes",
        amount=50.0,
        shares=None,
        action="buy",
        venue="sim",
    )

    assert result.success is False
    assert result.skip_reason == "price_source_divergence"
    assert "source divergence" in (result.error or "").lower()


def test_valuation_prefers_last_price_source_on_source_divergence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _make_client_with_paper_book()
    _seed_yes_position(client)
    # Simulate previous trusted source.
    position = client._paper_portfolio.get_position(TARGET_MARKET_ID)
    position.last_price_source = "external_price_yes"

    monkeypatch.setattr(
        client,
        "get_market_context",
        lambda _mid: {
            "market": {
                "id": TARGET_MARKET_ID,
                "question": TARGET_QUESTION,
                "status": "active",
                "external_price_yes": 0.16,
                "current_probability": 0.845,
            }
        },
    )

    positions = client._get_paper_positions()
    assert len(positions) == 1
    pos = positions[0]
    assert pos.current_price == pytest.approx(0.16)
    assert pos.current_value == pytest.approx(50.0)


def test_rolls_back_trade_on_post_fill_share_reconciliation_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _make_client_with_paper_book()

    monkeypatch.setattr(client, "_settle_paper_positions", lambda: None)
    monkeypatch.setattr(
        client,
        "get_market_context",
        lambda _mid: {
            "market": {
                "id": TARGET_MARKET_ID,
                "question": TARGET_QUESTION,
                "status": "active",
                "external_price_yes": 0.40,
                "current_probability": 0.40,
            }
        },
    )

    original_log_trade = client._paper_portfolio.log_trade

    def _corrupting_log_trade(*args, **kwargs):
        original_log_trade(*args, **kwargs)
        pos = client._paper_portfolio.get_position(TARGET_MARKET_ID)
        pos.shares_yes += 100.0  # Simulate hidden share inflation bug.

    monkeypatch.setattr(client._paper_portfolio, "log_trade", _corrupting_log_trade)
    before_balance = client._paper_portfolio.balance

    result = client._paper_trade(
        TARGET_MARKET_ID,
        side="yes",
        amount=50.0,
        shares=None,
        action="buy",
        venue="sim",
    )

    assert result.success is False
    assert result.skip_reason == "position_share_reconciliation_failed"
    assert client._paper_portfolio.balance == pytest.approx(before_balance)
    restored_pos = client._paper_portfolio.get_position(TARGET_MARKET_ID)
    assert restored_pos.shares_yes == pytest.approx(0.0)


def test_blocks_trade_when_accounting_identity_is_broken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _make_client_with_paper_book()
    _seed_yes_position(client)
    # Simulate ledger corruption before trade.
    client._paper_portfolio.realized_pnl += 5.0

    monkeypatch.setattr(client, "_settle_paper_positions", lambda: None)
    monkeypatch.setattr(
        client,
        "get_market_context",
        lambda _mid: {
            "market": {
                "id": TARGET_MARKET_ID,
                "question": TARGET_QUESTION,
                "status": "active",
                "external_price_yes": 0.16,
                "current_probability": 0.16,
            }
        },
    )

    result = client._paper_trade(
        TARGET_MARKET_ID,
        side="yes",
        amount=10.0,
        shares=None,
        action="buy",
        venue="sim",
    )
    assert result.success is False
    assert result.skip_reason == "accounting_identity_failed"


def test_paper_summary_includes_total_assets_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _make_client_with_paper_book()
    _seed_yes_position(client)

    monkeypatch.setattr(
        client,
        "get_market_context",
        lambda _mid: {
            "market": {
                "id": TARGET_MARKET_ID,
                "question": TARGET_QUESTION,
                "status": "active",
                "external_price_yes": 0.16,
                "current_probability": 0.16,
            }
        },
    )
    summary = client.get_paper_summary()
    assert summary is not None
    assert summary["cash"] == pytest.approx(9950.0)
    assert summary["open_position_value"] == pytest.approx(50.0)
    assert summary["open_cost_basis"] == pytest.approx(50.0)
    assert summary["unrealized_pnl"] == pytest.approx(0.0)
    assert summary["realized_pnl"] == pytest.approx(0.0)
    assert summary["total_pnl"] == pytest.approx(0.0)
    assert summary["total_assets"] == pytest.approx(10000.0)
    assert summary["ledger_consistent"] is True
    assert summary["trading_allowed"] is True


def test_positions_are_scoped_by_outcome_token(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _make_client_with_paper_book()
    monkeypatch.setattr(client, "_settle_paper_positions", lambda: None)
    market_ctx = {
        "market": {
            "id": TARGET_MARKET_ID,
            "question": TARGET_QUESTION,
            "status": "active",
            "external_price_yes": 0.40,
            "current_probability": 0.40,
            "polymarket_token_id": "yes-token-1",
            "polymarket_no_token_id": "no-token-1",
        }
    }
    monkeypatch.setattr(client, "get_market_context", lambda _mid: market_ctx)

    buy_yes = client._paper_trade(
        TARGET_MARKET_ID,
        side="yes",
        amount=50.0,
        shares=None,
        action="buy",
        venue="sim",
    )
    buy_no = client._paper_trade(
        TARGET_MARKET_ID,
        side="no",
        amount=30.0,
        shares=None,
        action="buy",
        venue="sim",
    )
    assert buy_yes.success is True
    assert buy_no.success is True

    yes_pos = client._paper_portfolio.get_position(TARGET_MARKET_ID, outcome_token_id="yes-token-1")
    no_pos = client._paper_portfolio.get_position(TARGET_MARKET_ID, outcome_token_id="no-token-1")
    agg_pos = client._paper_portfolio.get_position(TARGET_MARKET_ID)
    assert yes_pos.shares_yes > 0
    assert yes_pos.shares_no == pytest.approx(0.0)
    assert no_pos.shares_no > 0
    assert no_pos.shares_yes == pytest.approx(0.0)
    assert agg_pos.shares_yes == pytest.approx(yes_pos.shares_yes)
    assert agg_pos.shares_no == pytest.approx(no_pos.shares_no)


def test_summary_mixed_realized_and_unrealized_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _make_client_with_paper_book()
    # realized_trading_pnl = +10
    client._paper_portfolio.log_trade("m1", "yes", "buy", shares=100, cost=50, price=0.50, venue="sim")
    client._paper_portfolio.log_trade("m1", "yes", "sell", shares=100, cost=60, price=0.60, venue="sim")
    # open position with +5 unrealized
    client._paper_portfolio.log_trade("m2", "yes", "buy", shares=100, cost=50, price=0.50, venue="sim")

    monkeypatch.setattr(client, "_settle_paper_positions", lambda: None)

    def _ctx(mid: str):
        if mid == "m2":
            return {
                "market": {
                    "id": "m2",
                    "question": "m2 question",
                    "status": "active",
                    "external_price_yes": 0.55,
                    "current_probability": 0.55,
                }
            }
        raise RuntimeError("unexpected market")

    monkeypatch.setattr(client, "get_market_context", _ctx)
    summary = client.get_paper_summary()
    assert summary is not None
    assert summary["realized_trading_pnl"] == pytest.approx(10.0)
    assert summary["settlement_pnl"] == pytest.approx(0.0)
    assert summary["unrealized_pnl"] == pytest.approx(5.0)
    assert summary["total_pnl"] == pytest.approx(15.0)
    assert summary["total_assets"] == pytest.approx(10015.0)
    assert summary["expected_total_assets"] == pytest.approx(10015.0)
    assert summary["accounting_identity_gap"] == pytest.approx(0.0)
    assert summary["ledger_consistent"] is True


def test_summary_identity_failure_disables_trading(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _make_client_with_paper_book()
    _seed_yes_position(client)
    monkeypatch.setattr(client, "_settle_paper_positions", lambda: None)
    # Force impossible mark-to-market so identity fails.
    monkeypatch.setattr(
        client,
        "_get_paper_positions",
        lambda: [
            SimpleNamespace(
                current_value=500.0,
                cost_basis=0.0,
            )
        ],
    )

    summary = client.get_paper_summary()
    assert summary is not None
    assert summary["ledger_consistent"] is False
    assert summary["trading_allowed"] is False
    assert "ACCOUNTING_IDENTITY_FAILED" in summary["accounting_errors"]
