"""
Paper trading portfolio tracker.

Tracks simulated positions in memory for the duration of a single run.
No file I/O — positions reset when the process exits.

Supports:
- Balance tracking (starting capital, realized P&L)
- Auto-settlement on market resolution
- Position queries compatible with SimmerClient.get_positions() format
- Venue-aware position tracking (sim vs polymarket)
"""

import time
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from uuid import uuid4

logger = logging.getLogger(__name__)

DEFAULT_STARTING_BALANCE = 10_000.0


@dataclass
class PaperPosition:
    """Tracked position from paper trades."""
    market_id: str
    outcome_token_id: Optional[str] = None
    outcome_name: Optional[str] = None
    position_key: Optional[str] = None
    shares_yes: float = 0.0
    shares_no: float = 0.0
    total_cost: float = 0.0
    cost_yes: float = 0.0  # Cost basis for YES side only
    cost_no: float = 0.0   # Cost basis for NO side only
    venue: str = "sim"  # Venue this position was opened on
    last_price_yes: Optional[float] = None
    last_price_updated_at: Optional[float] = None
    last_question: Optional[str] = None
    last_price_source: Optional[str] = None


@dataclass
class PaperSettlement:
    """Record of a settled paper position."""
    market_id: str
    outcome: str  # "yes" or "no"
    shares_won: float
    shares_lost: float
    payout: float  # Amount credited to balance
    cost_basis: float  # Original cost of the position
    pnl: float  # payout - cost_basis
    venue: str = "sim"
    settled_at: float = field(default_factory=time.time)


class PaperPortfolio:
    """In-memory paper portfolio for a single run.

    Tracks a virtual balance, simulated positions, and auto-settles
    when markets resolve.

    Args:
        starting_balance: Initial virtual capital (default: 10,000).
    """

    def __init__(self, starting_balance: float = DEFAULT_STARTING_BALANCE):
        self.starting_balance = starting_balance
        self.balance = starting_balance
        self.positions: Dict[str, PaperPosition] = {}
        self.settlements: List[PaperSettlement] = []
        self._trade_log: List[dict] = []
        self.realized_pnl: float = 0.0  # Realized P&L from partial sells

    @property
    def total_pnl(self) -> float:
        """Total realized P&L from settlements and partial sells."""
        return sum(s.pnl for s in self.settlements) + self.realized_pnl

    @staticmethod
    def make_position_key(market_id: str, outcome_token_id: Optional[str] = None) -> str:
        token = (outcome_token_id or "").strip()
        if token:
            return f"{market_id}@{token}"
        return market_id

    @staticmethod
    def _trade_position_key(trade: dict) -> str:
        explicit = str(trade.get("position_key") or "").strip()
        if explicit:
            return explicit
        return PaperPortfolio.make_position_key(
            str(trade.get("market_id", "")),
            trade.get("outcome_token_id"),
        )

    def _aggregate_market_position(self, market_id: str) -> PaperPosition:
        aggregate = PaperPosition(
            market_id=market_id,
            position_key=f"{market_id}@*",
        )
        latest_updated_at = -1.0
        for pos in self.positions.values():
            if pos.market_id != market_id:
                continue
            aggregate.shares_yes += pos.shares_yes
            aggregate.shares_no += pos.shares_no
            aggregate.total_cost += pos.total_cost
            aggregate.cost_yes += pos.cost_yes
            aggregate.cost_no += pos.cost_no
            if pos.venue:
                aggregate.venue = pos.venue
            updated_at = float(pos.last_price_updated_at or 0.0)
            if updated_at >= latest_updated_at:
                aggregate.last_price_yes = pos.last_price_yes
                aggregate.last_price_updated_at = pos.last_price_updated_at
                aggregate.last_question = pos.last_question
                aggregate.last_price_source = pos.last_price_source
                latest_updated_at = updated_at
        return aggregate

    def _apply_trade(self, trade: dict):
        """Update in-memory position from a trade record."""
        mid = trade["market_id"]
        pkey = self._trade_position_key(trade)
        if pkey not in self.positions:
            self.positions[pkey] = PaperPosition(
                market_id=mid,
                outcome_token_id=trade.get("outcome_token_id"),
                outcome_name=trade.get("outcome_name"),
                position_key=pkey,
                venue=trade.get("venue", "sim"),
            )
        pos = self.positions[pkey]
        if not pos.outcome_token_id:
            token = trade.get("outcome_token_id")
            pos.outcome_token_id = str(token) if token else None
        if not pos.outcome_name:
            name = trade.get("outcome_name")
            pos.outcome_name = str(name) if name else None
        if not pos.position_key:
            pos.position_key = pkey
        shares = trade.get("shares_filled", 0)
        cost = trade.get("cost", 0)
        side = trade["side"]
        side_attr = f"shares_{side}"
        price = trade.get("price")
        try:
            price_side = float(price)
        except (TypeError, ValueError):
            price_side = None
        if price_side is not None:
            price_yes = price_side if side == "yes" else 1.0 - price_side
            if 0.0 <= price_yes <= 1.0:
                pos.last_price_yes = price_yes
                pos.last_price_updated_at = float(trade.get("timestamp", time.time()))
                pos.last_price_source = "trade_fill_side"

        if trade["action"] == "buy":
            setattr(pos, side_attr, getattr(pos, side_attr) + shares)
            pos.total_cost += cost
            setattr(pos, f"cost_{side}", getattr(pos, f"cost_{side}") + cost)
            self.balance -= cost
            trade["shares_delta"] = shares
            trade["cash_delta"] = -cost
            trade["realized_pnl_delta"] = 0.0
            trade["cost_basis_delta"] = cost
        else:
            old_shares = getattr(pos, side_attr)
            removed = min(shares, old_shares)
            realized_delta = 0.0
            cost_of_sold = 0.0
            if old_shares > 0:
                side_cost_attr = f"cost_{side}"
                side_cost = getattr(pos, side_cost_attr)
                cost_of_sold = side_cost * (removed / old_shares)
                setattr(pos, side_cost_attr, max(0, side_cost - cost_of_sold))
                pos.total_cost = max(0, pos.total_cost - cost_of_sold)
                # cost param is proceeds (shares * fill_price) in sell path
                realized_delta = cost - cost_of_sold
                self.realized_pnl += realized_delta
            setattr(pos, side_attr, max(0, old_shares - removed))
            self.balance += cost
            trade["shares_delta"] = -removed
            trade["cash_delta"] = cost
            trade["realized_pnl_delta"] = realized_delta
            trade["cost_basis_delta"] = -cost_of_sold

    def get_position(self, market_id: str, outcome_token_id: Optional[str] = None) -> PaperPosition:
        """Get current paper position for a market (optionally token-scoped)."""
        if outcome_token_id:
            key = self.make_position_key(market_id, outcome_token_id)
            return self.positions.get(
                key,
                PaperPosition(
                    market_id=market_id,
                    outcome_token_id=outcome_token_id,
                    position_key=key,
                ),
            )
        if market_id in self.positions:
            return self.positions[market_id]
        has_market_rows = any(pos.market_id == market_id for pos in self.positions.values())
        if has_market_rows:
            return self._aggregate_market_position(market_id)
        return PaperPosition(market_id=market_id, position_key=market_id)

    def log_trade(self, market_id: str, side: str, action: str,
                  shares: float, cost: float, price: float,
                  venue: str = "sim",
                  outcome_token_id: Optional[str] = None,
                  outcome_name: Optional[str] = None,
                  position_key: Optional[str] = None):
        """Record trade in memory and update positions."""
        resolved_key = position_key or self.make_position_key(market_id, outcome_token_id)
        entry = {
            "event_id": f"evt_{uuid4().hex}",
            "event_type": "trade",
            "market_id": market_id,
            "position_key": resolved_key,
            "outcome_token_id": outcome_token_id,
            "outcome_name": outcome_name,
            "side": side,
            "action": action,
            "shares_filled": shares,
            "cost": cost,
            "price": price,
            "venue": venue,
            "price_source": "trade_fill_side",
            "timestamp": time.time(),
        }
        self._apply_trade(entry)
        self._trade_log.append(entry)

    def settle(self, market_id: str, outcome: str) -> Optional[PaperSettlement]:
        """Settle a paper position when the market resolves.

        Args:
            market_id: The resolved market's ID.
            outcome: Resolution outcome — "yes" or "no".

        Returns:
            PaperSettlement record, or None if no position to settle.
        """
        target_keys = [
            key for key, pos in self.positions.items()
            if pos.market_id == market_id and (pos.shares_yes > 0 or pos.shares_no > 0)
        ]
        if not target_keys:
            return None
        target_positions = [self.positions[key] for key in target_keys]
        payout_yes = sum(pos.shares_yes for pos in target_positions)
        payout_no = sum(pos.shares_no for pos in target_positions)
        total_cost = sum(pos.total_cost for pos in target_positions)
        venue = target_positions[-1].venue if target_positions else "sim"

        # Winning shares pay $1 each, losing shares pay $0
        if outcome == "yes":
            payout = payout_yes
            shares_won = payout_yes
            shares_lost = payout_no
        else:
            payout = payout_no
            shares_won = payout_no
            shares_lost = payout_yes

        pnl = payout - total_cost
        self.balance += payout

        settlement = PaperSettlement(
            market_id=market_id,
            outcome=outcome,
            shares_won=shares_won,
            shares_lost=shares_lost,
            payout=round(payout, 4),
            cost_basis=round(total_cost, 4),
            pnl=round(pnl, 4),
            venue=venue,
        )
        self.settlements.append(settlement)
        self._trade_log.append(
            {
                "event_id": f"evt_{uuid4().hex}",
                "event_type": "settlement",
                "market_id": market_id,
                "position_key": f"{market_id}@settlement",
                "outcome_token_id": None,
                "outcome_name": outcome,
                "side": outcome,
                "action": "settle",
                "shares_filled": shares_won + shares_lost,
                "shares_delta": -(shares_won + shares_lost),
                "cost": payout,
                "cash_delta": payout,
                "realized_pnl_delta": 0.0,
                "cost_basis_delta": -total_cost,
                "settlement_pnl_delta": pnl,
                "price": 1.0 if outcome == "yes" else 0.0,
                "venue": venue,
                "price_source": "settlement",
                "timestamp": time.time(),
            }
        )
        for key in target_keys:
            del self.positions[key]

        logger.info(
            "Paper settlement: market=%s outcome=%s payout=%.2f pnl=%+.2f",
            market_id, outcome, payout, pnl
        )
        return settlement

    def get_open_market_ids(self) -> List[str]:
        """Return market IDs with open paper positions."""
        return sorted({
            pos.market_id for _, pos in self.positions.items()
            if pos.shares_yes > 0 or pos.shares_no > 0
        })

    def reconcile(self) -> Optional[dict]:
        """Check balance/PnL consistency and return drift details if out of sync.

        The invariant:
            balance + cost_of_open_positions ≈ starting_balance + total_pnl

        If they diverge by more than a cent, something is off (tallying bug,
        missed settlement, etc.) and the caller should investigate.
        """
        open_cost = sum(p.total_cost for p in self.positions.values())
        settlement_state = sum(s.pnl for s in self.settlements)
        expected = self.starting_balance + self.total_pnl
        actual = self.balance + open_cost
        drift = round(actual - expected, 4)

        ledger = self.ledger_rollup()
        ledger_cash = ledger["cash"]
        ledger_trading_pnl = ledger["realized_trading_pnl"]
        ledger_settlement_pnl = ledger["settlement_pnl"]
        cash_state = round(self.balance, 4)
        realized_state = round(self.realized_pnl, 4)
        settlement_state_rounded = round(settlement_state, 4)
        cash_drift = round(cash_state - ledger_cash, 4)
        realized_drift = round(realized_state - ledger_trading_pnl, 4)
        settlement_drift = round(settlement_state_rounded - ledger_settlement_pnl, 4)

        errors: List[str] = []
        if abs(drift) >= 0.01:
            errors.append("ACCOUNTING_IDENTITY_FAILED")
        if abs(cash_drift) >= 0.01:
            errors.append("LEDGER_CASH_STATE_MISMATCH")
        if abs(realized_drift) >= 0.01:
            errors.append("LEDGER_REALIZED_TRADING_MISMATCH")
        if abs(settlement_drift) >= 0.01:
            errors.append("LEDGER_SETTLEMENT_MISMATCH")

        if not errors:
            return None  # All good
        return {
            "drift": drift,
            "balance": cash_state,
            "open_cost": round(open_cost, 4),
            "total_pnl": round(self.total_pnl, 4),
            "expected_balance_plus_open": round(expected, 4),
            "actual_balance_plus_open": round(actual, 4),
            "ledger_cash": ledger_cash,
            "ledger_trading_pnl": ledger_trading_pnl,
            "ledger_settlement_pnl": ledger_settlement_pnl,
            "cash_drift": cash_drift,
            "realized_drift": realized_drift,
            "settlement_drift": settlement_drift,
            "errors": errors,
        }

    def ledger_rollup(self) -> Dict[str, float]:
        cash = float(self.starting_balance)
        realized_trading = 0.0
        settlement_pnl = 0.0
        for row in self._trade_log:
            if not isinstance(row, dict):
                continue
            try:
                cash += float(row.get("cash_delta", 0.0) or 0.0)
            except (TypeError, ValueError):
                pass
            try:
                realized_trading += float(row.get("realized_pnl_delta", 0.0) or 0.0)
            except (TypeError, ValueError):
                pass
            try:
                settlement_pnl += float(row.get("settlement_pnl_delta", 0.0) or 0.0)
            except (TypeError, ValueError):
                pass
        return {
            "cash": round(cash, 4),
            "realized_trading_pnl": round(realized_trading, 4),
            "settlement_pnl": round(settlement_pnl, 4),
            "total_realized_pnl": round(realized_trading + settlement_pnl, 4),
        }

    def summary(self) -> dict:
        """Return a summary of the paper portfolio state."""
        open_positions = {
            (pos.position_key or mid): {
                "market_id": pos.market_id,
                "outcome_token_id": pos.outcome_token_id,
                "outcome_name": pos.outcome_name,
                "shares_yes": pos.shares_yes,
                "shares_no": pos.shares_no,
                "cost_basis": round(pos.total_cost, 4),
                "venue": pos.venue,
            }
            for mid, pos in self.positions.items()
            if pos.shares_yes > 0 or pos.shares_no > 0
        }
        ledger = self.ledger_rollup()
        reconciliation = self.reconcile()
        accounting_errors = reconciliation.get("errors", []) if reconciliation else []
        ledger_consistent = len(accounting_errors) == 0
        return {
            "starting_balance": self.starting_balance,
            "balance": ledger["cash"],
            "cash": ledger["cash"],
            "balance_state": round(self.balance, 4),
            "ledger_cash": ledger["cash"],
            "total_pnl": round(self.total_pnl, 4),
            "realized_trading_pnl": ledger["realized_trading_pnl"],
            "settlement_pnl": ledger["settlement_pnl"],
            "realized_pnl": ledger["total_realized_pnl"],
            "open_positions": len(open_positions),
            "settled_positions": len(self.settlements),
            "positions": open_positions,
            "ledger_events": len(self._trade_log),
            "ledger_consistent": ledger_consistent,
            "accounting_errors": accounting_errors,
            "trading_allowed": ledger_consistent,
            "reconciliation": reconciliation,  # None if clean, dict with drift details if out of sync
        }
