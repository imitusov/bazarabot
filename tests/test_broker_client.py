"""Tests for zarabot.broker.client — written from technical-spec.md §3.2."""

from __future__ import annotations

import ast
import logging
import re
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from t_tech.invest.constants import INVEST_GRPC_API_SANDBOX
from t_tech.invest.exceptions import (  # type: ignore[attr-defined]
    AioRequestError,
    StatusCode,
)
from t_tech.invest.logging import Metadata
from t_tech.invest.schemas import (
    CandleInterval,
    OrderDirection,
    OrderExecutionReportStatus,
    OrderIdType,
    OrderType,
    StopOrderStatusOption,
)
from t_tech.invest.utils import decimal_to_money, decimal_to_quotation

import zarabot.broker.client as broker_client
from zarabot import clock, config
from zarabot.broker.client import (
    BrokerRateLimited,
    BrokerUnavailable,
    InstrumentNotFound,
    OrderNotFound,
    OrderRejected,
    PriceRejected,
    StopOrderRejected,
    cancel_order,
    cancel_stop_order,
    get_candles,
    get_executed_stop_fills,
    get_instrument,
    get_last_price,
    get_max_lots,
    get_operations,
    get_order_state,
    get_order_state_by_broker_id,
    get_portfolio,
    get_trading_schedule,
    list_stop_orders,
    post_market_order,
    post_stop_loss,
)
from zarabot.db import connection as db_connection
from zarabot.models import (
    Candle,
    Instrument,
    OperationRecord,
    OrderRecord,
    OrderStatus,
    PortfolioState,
    SessionInfo,
    Side,
    StopOrderRecord,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

# A Monday, mid-session. The weekend that follows is 21-22 March 2026.
NOW = datetime(2026, 3, 16, 10, 0, tzinfo=UTC)
MIDNIGHT = datetime(2026, 3, 16, 0, 0, tzinfo=UTC)
SATURDAY = datetime(2026, 3, 21, tzinfo=UTC).date()
SUNDAY = datetime(2026, 3, 22, tzinfo=UTC).date()
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
SCHEDULE_DAYS = 14

TOKEN = "tinvest-secret-token"  # noqa: S105
REQUIRED_ENV = {
    "TINVEST_TOKEN": TOKEN,
    "TINVEST_ACCOUNT_ID": "acct-1",
    "TELEGRAM_BOT_TOKEN": "tg",
    "TELEGRAM_CHAT_ID": "1",
    "ALLOCATED_CAPITAL": "100000",
    "WATCHLIST": "SBER",
}

# The main equity board: 10:00-18:54:59 MSK, weekends closed.
MAIN_BOARD_OPEN = (7, 0, 0)
MAIN_BOARD_CLOSE = (15, 54, 59)
# The extended session the substring filter used to pick: to 23:49 MSK, and it
# reports Saturday and Sunday as trading days (#43).
WEEKEND_BOARD_OPEN = (4, 0, 0)
WEEKEND_BOARD_CLOSE = (20, 49, 59)


def _day(
    moment: datetime,
    *,
    trading: bool,
    open_at: tuple[int, int, int],
    close_at: tuple[int, int, int],
) -> SimpleNamespace:
    if not trading:
        # A closed day carries 1970-01-01 in both timestamps.
        return SimpleNamespace(
            date=moment, is_trading_day=False, start_time=EPOCH, end_time=EPOCH
        )
    return SimpleNamespace(
        date=moment,
        is_trading_day=True,
        start_time=moment.replace(
            hour=open_at[0], minute=open_at[1], second=open_at[2]
        ),
        end_time=moment.replace(
            hour=close_at[0], minute=close_at[1], second=close_at[2]
        ),
    )


def _board(name: str, *, weekends_trade: bool, days: int) -> SimpleNamespace:
    open_at = WEEKEND_BOARD_OPEN if weekends_trade else MAIN_BOARD_OPEN
    close_at = WEEKEND_BOARD_CLOSE if weekends_trade else MAIN_BOARD_CLOSE
    entries = []
    for offset in range(days):
        moment = MIDNIGHT + timedelta(days=offset)
        weekend = moment.weekday() >= 5
        entries.append(
            _day(
                moment,
                trading=weekends_trade or not weekend,
                open_at=open_at,
                close_at=close_at,
            )
        )
    return SimpleNamespace(exchange=name, days=entries)


# Cash is a currency position in the portfolio. RUB is the only currency the
# schema allows an instrument to trade in (migrations/001_initial.sql), so it is
# the only one that is buying power.
RUB_FIGI = "RUB000UTSTOM"
USD_FIGI = "BBG0013HGFT4"


def _currency_position(
    figi: str, ticker: str, quantity: Decimal, blocked: Decimal = Decimal(0)
) -> SimpleNamespace:
    """`quantity` is the balance held, `blocked_lots` the part already reserved."""
    return SimpleNamespace(
        figi=figi,
        ticker=ticker,
        instrument_type="currency",
        quantity=decimal_to_quotation(quantity),
        quantity_lots=decimal_to_quotation(quantity),
        # A currency position is priced in roubles whatever currency it holds,
        # so the price's currency code does not identify it.
        average_position_price=decimal_to_money(Decimal("1"), "rub"),
        current_price=decimal_to_money(Decimal("1"), "rub"),
        blocked=blocked > 0,
        blocked_lots=decimal_to_quotation(blocked),
    )


def _share_position(
    figi: str, ticker: str, lots: int, lot_size: int, entry: Decimal
) -> SimpleNamespace:
    return SimpleNamespace(
        figi=figi,
        ticker=ticker,
        instrument_type="share",
        quantity=decimal_to_quotation(Decimal(lots * lot_size)),
        quantity_lots=decimal_to_quotation(Decimal(lots)),
        average_position_price=decimal_to_money(entry, "rub"),
        current_price=decimal_to_money(entry, "rub"),
        blocked=False,
        blocked_lots=decimal_to_quotation(Decimal(0)),
    )


# 60000 RUB on the account, 10000 of it blocked by a standing order, plus 100
# USD worth 80000 RUB. total_amount_currencies converts and sums all of it.
PORTFOLIO_RUB = Decimal("60000")
PORTFOLIO_RUB_BLOCKED = Decimal("10000")
PORTFOLIO_AVAILABLE_RUB = PORTFOLIO_RUB - PORTFOLIO_RUB_BLOCKED
PORTFOLIO_TOTAL_CURRENCIES = Decimal("140000")


def _default_portfolio_positions() -> list[SimpleNamespace]:
    return [
        _currency_position(
            RUB_FIGI, "RUB000UTSTOM", PORTFOLIO_RUB, PORTFOLIO_RUB_BLOCKED
        ),
        _currency_position(USD_FIGI, "USD000UTSTOM", Decimal("1000")),
        _share_position("BBG000000001", "SBER", 3, 10, Decimal("250")),
    ]


class _Capture:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.targets: list[str | None] = []
        self.tokens: list[str] = []
        self.constructed = 0
        self.closed = 0
        self.fail: BaseException | None = None
        self.operations_override: list[SimpleNamespace] | None = None
        self.order_status = OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL
        self.order_lots_executed: int | None = None
        self.order_message = ""
        # A fill's commission and its execution stages. Both are knobs because
        # the live account reports a ZERO commission on every fill and carries
        # the real fee only on the operations feed (#246, §2.1).
        self.order_commission = Decimal("0.5")
        self.order_stages: list[SimpleNamespace] | None = None
        self.last_price = Decimal("123.45")
        self.last_price_time: datetime | None = NOW
        # When true the quote object carries no `time` attribute at all, which
        # is what a renamed SDK field would look like (#33).
        self.last_price_omit_time = False
        self.schedule_override: list[SimpleNamespace] | None = None
        # `share_by` carries every field including the status; the market-data
        # endpoint carries the status alone. They are separate knobs so a test
        # can make them disagree, which is the only way the never-cache rule
        # can be proved rather than asserted (§2.1, #46).
        self.share_lot = 10
        self.share_currency = "rub"
        self.share_trading_status = "SECURITY_TRADING_STATUS_NORMAL_TRADING"
        self.live_trading_status = "SECURITY_TRADING_STATUS_NORMAL_TRADING"
        self.portfolio_positions: list[SimpleNamespace] = _default_portfolio_positions()
        self.portfolio_total_currencies = PORTFOLIO_TOTAL_CURRENCIES

    @property
    def target(self) -> str | None:
        return self.targets[-1] if self.targets else None

    def kwargs_for(self, name: str) -> list[dict[str, Any]]:
        return [kwargs for called, kwargs in self.calls if called == name]


class _Services:
    """Stands in for the SDK's AsyncServices. Every service is this object."""

    def __init__(self, capture: _Capture) -> None:
        self._capture = capture
        self.instruments = self
        self.market_data = self
        self.orders = self
        self.stop_orders = self
        self.operations = self

    def _record(self, name: str, kwargs: dict[str, Any]) -> None:
        self._capture.calls.append((name, kwargs))
        if self._capture.fail is not None:
            raise self._capture.fail

    async def share_by(self, **kwargs: Any) -> SimpleNamespace:
        self._record("share_by", kwargs)
        return SimpleNamespace(
            instrument=SimpleNamespace(
                figi="BBG000000001",
                ticker=kwargs.get("id", "SBER"),
                lot=self._capture.share_lot,
                min_price_increment=decimal_to_quotation(Decimal("0.01")),
                currency=self._capture.share_currency,
                trading_status=SimpleNamespace(name=self._capture.share_trading_status),
                uid="uid-sber",
            )
        )

    async def get_trading_status(self, **kwargs: Any) -> SimpleNamespace:
        """The market-data endpoint V13 measured: the status, on its own."""
        self._record("get_trading_status", kwargs)
        return SimpleNamespace(
            figi=kwargs.get("figi"),
            trading_status=SimpleNamespace(name=self._capture.live_trading_status),
        )

    async def get_candles(self, **kwargs: Any) -> SimpleNamespace:
        self._record("get_candles", kwargs)
        newest = datetime(2026, 3, 13, 0, 0, tzinfo=UTC)
        oldest = datetime(2026, 3, 12, 0, 0, tzinfo=UTC)

        def bar(ts: datetime, close: str) -> SimpleNamespace:
            return SimpleNamespace(
                time=ts,
                open=decimal_to_quotation(Decimal("100")),
                high=decimal_to_quotation(Decimal("101")),
                low=decimal_to_quotation(Decimal("99")),
                close=decimal_to_quotation(Decimal(close)),
                volume=1000,
            )

        # Returned newest-first on purpose: the module must order them.
        return SimpleNamespace(candles=[bar(newest, "100.5"), bar(oldest, "99.5")])

    async def get_last_prices(self, **kwargs: Any) -> SimpleNamespace:
        self._record("get_last_prices", kwargs)
        quote = SimpleNamespace(price=decimal_to_quotation(self._capture.last_price))
        if not self._capture.last_price_omit_time:
            quote.time = self._capture.last_price_time
        return SimpleNamespace(last_prices=[quote])

    async def get_portfolio(self, **kwargs: Any) -> SimpleNamespace:
        self._record("get_portfolio", kwargs)
        return SimpleNamespace(
            total_amount_currencies=decimal_to_money(
                self._capture.portfolio_total_currencies, "rub"
            ),
            positions=list(self._capture.portfolio_positions),
        )

    async def trading_schedules(self, **kwargs: Any) -> SimpleNamespace:
        self._record("trading_schedules", kwargs)
        from_ = kwargs.get("from_")
        to = kwargs.get("to")
        if from_ is None or to is None:
            raise AioRequestError(
                StatusCode.INVALID_ARGUMENT, "30002 from_ and to are required", None
            )
        # Measured against the live account (#39): the horizon is counted from
        # the START OF THE DAY of `from_`, never from the instant of the call.
        # from=now,      to=now+14d      -> INVALID_ARGUMENT 30002
        # from=now,      to=now+13d      -> ok
        # from=midnight, to=midnight+14d -> ok
        day_start = from_.replace(hour=0, minute=0, second=0, microsecond=0)
        if to - day_start > timedelta(days=SCHEDULE_DAYS):
            raise AioRequestError(
                StatusCode.INVALID_ARGUMENT, "30002 horizon exceeds 14 days", None
            )
        if self._capture.schedule_override is not None:
            return SimpleNamespace(exchanges=self._capture.schedule_override)
        span = (to - day_start).days
        exchange = kwargs.get("exchange", "")
        if exchange == "MOEX":
            # Naming it returns exactly one exchange.
            return SimpleNamespace(
                exchanges=[_board("MOEX", weekends_trade=False, days=span)]
            )
        if exchange:
            return SimpleNamespace(exchanges=[])
        # No name: 147 exchanges, 53 of them containing "MOEX". The first
        # substring match is whichever the broker happened to order first.
        return SimpleNamespace(
            exchanges=[
                _board("MOEX_MRNG_EVNG_E_WKND_D", weekends_trade=True, days=span),
                _board("MOEX", weekends_trade=False, days=span),
                _board("SPB", weekends_trade=False, days=span),
            ]
        )

    async def post_order(self, **kwargs: Any) -> SimpleNamespace:
        self._record("post_order", kwargs)
        status = self._capture.order_status
        requested = kwargs.get("quantity", 1)
        executed = self._capture.order_lots_executed
        if executed is None:
            executed = (
                requested
                if status == OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL
                else 0
            )
        return SimpleNamespace(
            order_id="exch-1",
            execution_report_status=status,
            lots_requested=requested,
            lots_executed=executed,
            executed_order_price=decimal_to_money(Decimal("100"), "rub"),
            executed_commission=decimal_to_money(self._capture.order_commission, "rub"),
            message=self._capture.order_message,
            figi=kwargs.get("instrument_id", "BBG000000001"),
            direction=kwargs.get("direction"),
            order_request_id=kwargs.get("order_id", ""),
        )

    async def post_stop_order(self, **kwargs: Any) -> SimpleNamespace:
        self._record("post_stop_order", kwargs)
        return SimpleNamespace(
            stop_order_id="stop-1",
            order_request_id=kwargs.get("order_id", ""),
        )

    async def cancel_stop_order(self, **kwargs: Any) -> SimpleNamespace:
        self._record("cancel_stop_order", kwargs)
        return SimpleNamespace()

    async def cancel_order(self, **kwargs: Any) -> SimpleNamespace:
        self._record("cancel_order", kwargs)
        return SimpleNamespace()

    async def get_stop_orders(self, **kwargs: Any) -> SimpleNamespace:
        self._record("get_stop_orders", kwargs)
        return SimpleNamespace(
            stop_orders=[
                SimpleNamespace(
                    stop_order_id="stop-1",
                    lots_requested=1,
                    figi="BBG000000001",
                    ticker="SBER",
                    stop_price=decimal_to_money(Decimal("95"), "rub"),
                    create_date=NOW,
                    order_request_id="k-stop",
                    status=SimpleNamespace(name="STOP_ORDER_STATUS_ACTIVE"),
                )
            ]
        )

    async def get_max_lots(self, request: Any) -> SimpleNamespace:
        self._record("get_max_lots", {"request": request})
        return SimpleNamespace(
            buy_limits=SimpleNamespace(buy_max_lots=8, buy_max_market_lots=7)
        )

    async def get_operations(self, **kwargs: Any) -> SimpleNamespace:
        self._record("get_operations", kwargs)
        if self._capture.operations_override is not None:
            return SimpleNamespace(operations=self._capture.operations_override)
        return SimpleNamespace(
            operations=[
                SimpleNamespace(
                    id="op-1",
                    figi="BBG000000001",
                    date=NOW,
                    payment=decimal_to_money(Decimal("-1.25"), "rub"),
                    price=decimal_to_money(Decimal("100"), "rub"),
                    quantity=10,
                    operation_type=SimpleNamespace(name="OPERATION_TYPE_BROKER_FEE"),
                    state=SimpleNamespace(name="OPERATION_STATE_EXECUTED"),
                    parent_operation_id="op-parent",
                )
            ]
        )

    async def get_order_state(self, **kwargs: Any) -> SimpleNamespace:
        self._record("get_order_state", kwargs)
        # Shaped as §2.1 measured an OrderState (v1.98, #258): the per-share
        # price is `average_position_price`, and `executed_order_price` is the
        # order's rouble total — here 1 lot of a lot-10 instrument at 100.
        return SimpleNamespace(
            order_id="exch-1",
            execution_report_status=(
                OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL
            ),
            lots_requested=1,
            lots_executed=1,
            executed_order_price=decimal_to_money(Decimal("1000"), "rub"),
            average_position_price=decimal_to_money(Decimal("100"), "rub"),
            executed_commission=decimal_to_money(self._capture.order_commission, "rub"),
            figi="BBG000000001",
            direction=OrderDirection.ORDER_DIRECTION_BUY,
            order_date=NOW,
            order_request_id=kwargs.get("order_id", ""),
            stages=self._capture.order_stages or [],
        )


class _AsyncClient:
    """Stands in for t_tech.invest.AsyncClient — one channel, entered once."""

    def __init__(self, capture: _Capture) -> None:
        self._capture = capture
        self.entered = 0

    async def __aenter__(self) -> _Services:
        self.entered += 1
        return _Services(self._capture)

    async def __aexit__(self, *args: object) -> bool:
        self._capture.closed += 1
        return False


@pytest.fixture(autouse=True)
async def _reset_module_state() -> AsyncIterator[None]:
    """No client, no memoised config and no price history leaks between tests."""
    config.get.cache_clear()
    accepted = getattr(broker_client, "_last_accepted", None)
    if isinstance(accepted, dict):
        accepted.clear()
    consecutive = getattr(broker_client, "_consecutive_failures", None)
    if isinstance(consecutive, dict):
        consecutive.clear()
    yield
    closer = getattr(broker_client, "close", None)
    if closer is not None:
        await closer()
    config.get.cache_clear()


@pytest.fixture
def capture(monkeypatch: pytest.MonkeyPatch) -> _Capture:
    for key, value in REQUIRED_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("TRADING_MODE", raising=False)
    cap = _Capture()

    def factory(token: str, target: str | None = None, **_: Any) -> _AsyncClient:
        assert token  # used, never logged
        cap.constructed += 1
        cap.tokens.append(token)
        cap.targets.append(target)
        return _AsyncClient(cap)

    monkeypatch.setattr("zarabot.broker.client.AsyncClient", factory)
    monkeypatch.setattr("zarabot.clock.now", lambda: NOW)
    return cap


# --------------------------------------------------------------------------
# Happy path per method — each returns the documented domain type.
# --------------------------------------------------------------------------


async def test_get_instrument_returns_domain_type(capture: _Capture) -> None:
    instrument = await get_instrument("SBER")
    assert isinstance(instrument, Instrument)
    assert instrument.ticker == "SBER"
    assert instrument.lot == 10
    assert isinstance(instrument.min_price_increment, Decimal)


async def test_get_candles_returns_oldest_first_aware_decimals(
    capture: _Capture,
) -> None:
    candles = await get_candles(
        "BBG000000001",
        CandleInterval.CANDLE_INTERVAL_DAY,
        NOW - timedelta(days=5),
        NOW,
    )
    assert len(candles) == 2
    assert isinstance(candles[0], Candle)
    assert candles[0].timestamp < candles[1].timestamp
    assert candles[0].timestamp.tzinfo is not None
    assert isinstance(candles[0].close, Decimal)


async def test_get_last_price_is_decimal(capture: _Capture) -> None:
    price = await get_last_price("BBG000000001")
    assert price == Decimal("123.45")
    assert type(price) is Decimal


async def test_get_portfolio_returns_portfolio_state(capture: _Capture) -> None:
    state = await get_portfolio()
    assert isinstance(state, PortfolioState)
    assert state.cash == PORTFOLIO_AVAILABLE_RUB
    assert isinstance(state.cash, Decimal)


# --------------------------------------------------------------------------
# #16 — cash is RUB buying power, never total_amount_currencies.
# --------------------------------------------------------------------------


async def test_get_portfolio_cash_is_available_rub_not_total_currencies(
    capture: _Capture,
) -> None:
    """The discriminating case: the converted total dwarfs the spendable roubles.

    `total_amount_currencies` sums every currency position converted to roubles,
    blocked funds included, so an order sized against it is refused for
    insufficient funds (#16).
    """
    state = await get_portfolio()
    assert capture.portfolio_total_currencies > PORTFOLIO_AVAILABLE_RUB
    assert state.cash == PORTFOLIO_AVAILABLE_RUB
    assert state.cash != capture.portfolio_total_currencies


async def test_get_portfolio_cash_excludes_blocked_rub(capture: _Capture) -> None:
    """Where the response separates available from blocked, available wins."""
    capture.portfolio_positions = [
        _currency_position(RUB_FIGI, "RUB000UTSTOM", Decimal("60000"), Decimal("25000"))
    ]
    state = await get_portfolio()
    assert state.cash == Decimal("35000")


async def test_get_portfolio_cash_ignores_non_rub_currency_positions(
    capture: _Capture,
) -> None:
    """A dollar balance is not rouble buying power, whatever it converts to."""
    capture.portfolio_positions = [
        _currency_position(USD_FIGI, "USD000UTSTOM", Decimal("1000")),
        _currency_position(RUB_FIGI, "RUB000UTSTOM", Decimal("7000")),
    ]
    state = await get_portfolio()
    assert state.cash == Decimal("7000")


async def test_get_portfolio_without_a_rub_position_reports_no_cash(
    capture: _Capture,
) -> None:
    """No rouble position means nothing to spend — never the converted total."""
    capture.portfolio_positions = [
        _currency_position(USD_FIGI, "USD000UTSTOM", Decimal("1000"))
    ]
    state = await get_portfolio()
    assert state.cash == Decimal(0)


async def test_get_portfolio_cash_is_never_negative(capture: _Capture) -> None:
    """More blocked than held is not negative buying power, it is none."""
    capture.portfolio_positions = [
        _currency_position(RUB_FIGI, "RUB000UTSTOM", Decimal("1000"), Decimal("4000"))
    ]
    state = await get_portfolio()
    assert state.cash == Decimal(0)


async def test_get_portfolio_reports_share_holdings_not_currency_positions(
    capture: _Capture,
) -> None:
    """Currency rows are cash; only instruments become positions."""
    state = await get_portfolio()
    assert [position.ticker for position in state.positions] == ["SBER"]
    holding = state.positions[0]
    assert holding.lots == 3
    assert holding.lot_size == 10
    assert holding.entry_price == Decimal("250")
    assert holding.adopted is True


async def test_get_trading_schedule_returns_session_info(capture: _Capture) -> None:
    sessions = await get_trading_schedule(SCHEDULE_DAYS)
    assert sessions
    assert all(isinstance(session, SessionInfo) for session in sessions)
    trading = [session for session in sessions if session.is_trading_day]
    assert trading
    assert trading[0].start is not None
    assert trading[0].start.tzinfo is not None


async def test_post_market_order_returns_order_record_and_disables_margin(
    capture: _Capture,
) -> None:
    record = await post_market_order("key-1", "BBG000000001", Side.BUY, 1)
    assert isinstance(record, OrderRecord)
    assert record.key == "key-1"
    assert record.status is OrderStatus.FILLED
    assert record.commission == Decimal("0.5")
    assert isinstance(record.commission, Decimal)
    posted = capture.kwargs_for("post_order")
    assert posted
    assert posted[0]["confirm_margin_trade"] is False
    assert posted[0]["order_type"] is OrderType.ORDER_TYPE_MARKET
    assert posted[0]["order_id"] == "key-1"


async def test_post_stop_loss_disables_margin(capture: _Capture) -> None:
    record = await post_stop_loss("sk-1", "BBG000000001", 1, Decimal("95"))
    assert isinstance(record, StopOrderRecord)
    posted = capture.kwargs_for("post_stop_order")
    assert posted
    assert posted[0]["confirm_margin_trade"] is False


async def test_cancel_stop_order_is_idempotent(capture: _Capture) -> None:
    assert await cancel_stop_order("stop-1") is None
    capture.fail = AioRequestError(StatusCode.NOT_FOUND, "already gone", None)
    assert await cancel_stop_order("stop-1") is None


async def test_cancel_order_uses_the_request_key(capture: _Capture) -> None:
    """By our own key: after a crash the exchange identifier is what was lost."""
    assert await cancel_order("k-1") is None
    name, kwargs = next(c for c in capture.calls if c[0] == "cancel_order")
    assert kwargs["order_id"] == "k-1"
    assert kwargs["order_id_type"] is OrderIdType.ORDER_ID_TYPE_REQUEST


async def test_cancel_order_is_idempotent(capture: _Capture) -> None:
    """The caller races the exchange; an order already gone is not an error."""
    capture.fail = AioRequestError(StatusCode.NOT_FOUND, "already gone", None)
    assert await cancel_order("k-1") is None


async def test_cancel_order_raises_on_transport_failure(capture: _Capture) -> None:
    capture.fail = AioRequestError(StatusCode.UNAVAILABLE, "down", None)
    with pytest.raises(BrokerUnavailable):
        await cancel_order("k-1")


async def test_cancel_order_propagates_a_defect(capture: _Capture) -> None:
    """INVALID_ARGUMENT is a malformed request, not an outage (#23)."""
    capture.fail = AioRequestError(StatusCode.INVALID_ARGUMENT, "bad", None)
    with pytest.raises(AioRequestError):
        await cancel_order("k-1")


async def test_list_stop_orders_returns_domain_records(capture: _Capture) -> None:
    records = await list_stop_orders()
    assert records
    assert isinstance(records[0], StopOrderRecord)
    assert isinstance(records[0].stop_price, Decimal)


async def test_get_order_state_by_broker_id_uses_the_exchange_lookup(
    capture: _Capture,
) -> None:
    """A row filed under a key the broker never saw can only be found by the
    broker's own identifier (#8)."""
    record = await get_order_state_by_broker_id("exch-77")
    called = [kwargs for name, kwargs in capture.calls if name == "get_order_state"]
    assert called[-1]["order_id"] == "exch-77"
    assert called[-1]["order_id_type"] is OrderIdType.ORDER_ID_TYPE_EXCHANGE
    assert record.key == "exch-77"
    assert record.commission is not None


async def test_get_order_state_by_broker_id_not_found(capture: _Capture) -> None:
    capture.fail = AioRequestError(StatusCode.NOT_FOUND, "no such order", None)
    with pytest.raises(OrderNotFound):
        await get_order_state_by_broker_id("exch-77")


async def test_get_max_lots_returns_int(capture: _Capture) -> None:
    assert await get_max_lots("BBG000000001") == 7


async def test_get_operations_returns_domain_records(capture: _Capture) -> None:
    ops = await get_operations(NOW - timedelta(days=1), NOW)
    assert ops
    assert isinstance(ops[0], OperationRecord)


def _raw_operation(**overrides: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {
        "id": "op-1",
        "figi": "BBG000000001",
        "date": NOW,
        "payment": decimal_to_money(Decimal("9000"), "rub"),
        "price": decimal_to_money(Decimal("100"), "rub"),
        "quantity": 90,
        "operation_type": SimpleNamespace(name="OPERATION_TYPE_SELL"),
        "state": SimpleNamespace(name="OPERATION_STATE_EXECUTED"),
        "parent_operation_id": "",
        "trades": [],
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


async def test_get_operations_carries_type_state_and_parent(
    capture: _Capture,
) -> None:
    """A sale is identified by what the broker called it, never by the sign of
    `payment` (#11)."""
    capture.operations_override = [
        _raw_operation(),
        _raw_operation(
            id="op-2",
            payment=decimal_to_money(Decimal("-1.25"), "rub"),
            operation_type=SimpleNamespace(name="OPERATION_TYPE_BROKER_FEE"),
            parent_operation_id="op-1",
        ),
    ]
    sale, fee = await get_operations(NOW - timedelta(days=1), NOW)
    assert sale.operation_type == "OPERATION_TYPE_SELL"
    assert sale.state == "OPERATION_STATE_EXECUTED"
    assert sale.parent_operation_id is None
    assert fee.operation_type == "OPERATION_TYPE_BROKER_FEE"
    assert fee.parent_operation_id == "op-1"


async def test_get_operations_takes_commission_from_the_type_not_a_substring(
    capture: _Capture,
) -> None:
    capture.operations_override = [
        _raw_operation(),
        _raw_operation(
            id="op-2",
            payment=decimal_to_money(Decimal("-1.25"), "rub"),
            operation_type=SimpleNamespace(name="OPERATION_TYPE_BROKER_FEE"),
        ),
    ]
    sale, fee = await get_operations(NOW - timedelta(days=1), NOW)
    assert sale.commission == Decimal("0")
    assert fee.commission == Decimal("1.25")


async def test_get_operations_omits_operations_that_did_not_happen(
    capture: _Capture,
) -> None:
    """A cancelled or still-progressing operation is not something that
    happened, and counting one as a cost or as a sale is the same error."""
    capture.operations_override = [
        _raw_operation(),
        _raw_operation(
            id="op-2", state=SimpleNamespace(name="OPERATION_STATE_CANCELED")
        ),
        _raw_operation(
            id="op-3", state=SimpleNamespace(name="OPERATION_STATE_PROGRESS")
        ),
    ]
    ops = await get_operations(NOW - timedelta(days=1), NOW)
    assert [op.id for op in ops] == ["op-1"]
    assert isinstance(ops[0].commission, Decimal)


async def test_get_order_state_uses_request_id_type(capture: _Capture) -> None:
    record = await get_order_state("key-1")
    assert isinstance(record, OrderRecord)
    assert record.commission == Decimal("0.5")
    called = capture.kwargs_for("get_order_state")
    assert called[0]["order_id"] == "key-1"
    assert called[0]["order_id_type"] is OrderIdType.ORDER_ID_TYPE_REQUEST


async def test_commission_comes_from_executed_commission(capture: _Capture) -> None:
    """Commission is read from the order response, per spec §4 broker.client.

    Asserts the converted VALUE, not which helper converts it.
    """
    posted = await post_market_order("key-1", "BBG000000001", Side.BUY, 1)
    assert posted.commission == Decimal("0.5")
    state = await get_order_state("key-1")
    assert state.commission == Decimal("0.5")


async def test_sandbox_mode_uses_sandbox_endpoint(
    capture: _Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADING_MODE", "sandbox")
    config.get.cache_clear()
    await get_last_price("BBG000000001")
    assert capture.target == INVEST_GRPC_API_SANDBOX
    # Sandbox is the endpoint, never the post_sandbox_* method family.
    assert not any(name.endswith("_sandbox_order") for name, _ in capture.calls)


async def test_get_candles_rejects_naive_datetimes(capture: _Capture) -> None:
    naive = datetime(2026, 3, 16, 10, 0)  # noqa: DTZ001
    with pytest.raises(ValueError):
        await get_candles(
            "BBG000000001", CandleInterval.CANDLE_INTERVAL_DAY, naive, NOW
        )


async def test_missing_instrument_raises_instrument_not_found(
    capture: _Capture,
) -> None:
    capture.fail = AioRequestError(StatusCode.NOT_FOUND, "no such share", None)
    with pytest.raises(InstrumentNotFound):
        await get_instrument("XXXX")


async def test_missing_order_raises_order_not_found(capture: _Capture) -> None:
    capture.fail = AioRequestError(StatusCode.NOT_FOUND, "no order", None)
    with pytest.raises(OrderNotFound):
        await get_order_state("missing-key")


# --------------------------------------------------------------------------
# #23 — errors are typed by what they are, not by where they were caught.
# --------------------------------------------------------------------------


async def test_transport_error_raises_broker_unavailable(capture: _Capture) -> None:
    capture.fail = AioRequestError(StatusCode.UNAVAILABLE, "down", None)
    with pytest.raises(BrokerUnavailable) as exc:
        await get_last_price("BBG000000001")
    assert TOKEN not in str(exc.value)
    assert exc.value.__cause__ is capture.fail


async def test_invalid_argument_is_not_broker_unavailable(capture: _Capture) -> None:
    """A malformed request is a defect, not weather (#23, and how #39 hid)."""
    root = RuntimeError("grpc layer")
    failure = AioRequestError(StatusCode.INVALID_ARGUMENT, "30002", None)
    failure.__cause__ = root
    capture.fail = failure

    with pytest.raises(AioRequestError) as exc:
        await get_last_price("BBG000000001")

    assert exc.value is failure
    assert not isinstance(exc.value, BrokerUnavailable)
    assert exc.value.code is StatusCode.INVALID_ARGUMENT
    # `from None` would have discarded this.
    assert exc.value.__cause__ is root
    assert exc.value.__traceback__ is not None


async def test_attribute_error_from_renamed_field_reaches_caller(
    capture: _Capture,
) -> None:
    """A renamed SDK field is a programming error and must look like one."""
    capture.fail = AttributeError("'ShareResponse' object has no attribute 'lot'")
    with pytest.raises(AttributeError) as exc:
        await get_instrument("SBER")
    assert not isinstance(exc.value, BrokerUnavailable)
    assert exc.value.__traceback__ is not None
    assert exc.value.__suppress_context__ is False


async def test_type_error_from_changed_shape_reaches_caller(
    capture: _Capture,
) -> None:
    capture.fail = TypeError("post_order() got an unexpected keyword argument")
    with pytest.raises(TypeError):
        await post_market_order("key-1", "BBG000000001", Side.BUY, 1)


async def test_raising_broker_unavailable_emits_broker_unavailable_with_method(
    capture: _Capture, caplog: pytest.LogCaptureFixture
) -> None:
    capture.fail = AioRequestError(StatusCode.UNAVAILABLE, "down", None)
    with (
        caplog.at_level(logging.WARNING, logger="zarabot.broker.client"),
        pytest.raises(BrokerUnavailable),
    ):
        await get_last_price("BBG000000001")
    records = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "broker_unavailable"
    ]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.method == "get_last_price"
    assert record.consecutive_failures == 1
    assert getattr(record, "backoff_seconds", None) is None


async def test_consecutive_failures_reset_after_success(
    capture: _Capture, caplog: pytest.LogCaptureFixture
) -> None:
    """v1.65: the count is per incident, not for the life of the process."""

    down = AioRequestError(StatusCode.UNAVAILABLE, "down", None)
    capture.fail = down
    with (
        caplog.at_level(logging.WARNING, logger="zarabot.broker.client"),
        pytest.raises(BrokerUnavailable),
    ):
        await get_last_price("BBG000000001")
    with pytest.raises(BrokerUnavailable):
        await get_last_price("BBG000000001")
    capture.fail = None
    await get_last_price("BBG000000001")
    capture.fail = down
    with pytest.raises(BrokerUnavailable):
        await get_last_price("BBG000000001")
    counts = [
        record.consecutive_failures
        for record in caplog.records
        if getattr(record, "event", None) == "broker_unavailable"
    ]
    assert counts == [1, 2, 1]


async def test_raising_broker_rate_limited_emits_rate_limited_with_retry_after_seconds(
    capture: _Capture, caplog: pytest.LogCaptureFixture
) -> None:
    capture.fail = AioRequestError(
        StatusCode.RESOURCE_EXHAUSTED, "slow down", {"retry-after": "2.5"}
    )
    with (
        caplog.at_level(logging.WARNING, logger="zarabot.broker.client"),
        pytest.raises(BrokerRateLimited),
    ):
        await get_last_price("BBG000000001")
    records = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "rate_limited"
    ]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.method == "get_last_price"
    assert Decimal(str(record.retry_after_seconds)) == Decimal("2.5")


async def test_rate_limit_raises_broker_rate_limited_with_hint(
    capture: _Capture,
) -> None:
    capture.fail = AioRequestError(
        StatusCode.RESOURCE_EXHAUSTED, "slow down", {"retry-after": "2.5"}
    )
    with pytest.raises(BrokerRateLimited) as exc:
        await get_last_price("BBG000000001")
    assert exc.value.retry_after == Decimal("2.5")
    assert TOKEN not in str(exc.value)


async def test_rate_limit_reads_sdk_metadata_ratelimit_reset(
    capture: _Capture,
) -> None:
    """The SDK hands back a namedtuple, not a dict — read `ratelimit_reset`."""
    metadata = SimpleNamespace(
        tracking_id="t-1",
        ratelimit_limit="60",
        ratelimit_remaining="0",
        ratelimit_reset="7",
        message="rate limited",
    )
    capture.fail = AioRequestError(StatusCode.RESOURCE_EXHAUSTED, "slow down", metadata)
    with pytest.raises(BrokerRateLimited) as exc:
        await get_last_price("BBG000000001")
    assert exc.value.retry_after == Decimal("7")


async def test_order_rejection_raises_order_rejected_with_reason(
    capture: _Capture,
) -> None:
    capture.order_status = OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_REJECTED
    capture.order_message = "insufficient funds"
    with pytest.raises(OrderRejected) as exc:
        await post_market_order("key-1", "BBG000000001", Side.BUY, 1)
    assert "insufficient funds" in str(exc.value)
    assert exc.value.reason == "insufficient funds"
    assert TOKEN not in str(exc.value)


async def test_no_exception_from_this_module_carries_the_token(
    capture: _Capture,
) -> None:
    """The secret boundary, checked on every failure shape the module raises."""
    failures: list[BaseException] = [
        AioRequestError(StatusCode.UNAVAILABLE, f"failed with {TOKEN}", None),
        AioRequestError(StatusCode.NOT_FOUND, f"no share for {TOKEN}", None),
        AioRequestError(
            StatusCode.RESOURCE_EXHAUSTED, f"throttled {TOKEN}", {"retry-after": "1"}
        ),
    ]
    expected = (BrokerUnavailable, InstrumentNotFound, BrokerRateLimited)
    for failure in failures:
        capture.fail = failure
        with pytest.raises(expected) as exc:
            await get_instrument("SBER")
        raised = exc.value
        assert TOKEN not in str(raised)
        assert TOKEN not in repr(raised.args)

    capture.fail = None
    capture.order_status = OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_REJECTED
    capture.order_message = f"rejected because {TOKEN} is bad"
    with pytest.raises(OrderRejected) as rejected:
        await post_market_order("key-1", "BBG000000001", Side.BUY, 1)
    assert TOKEN not in str(rejected.value)
    assert TOKEN not in str(rejected.value.reason)


# --------------------------------------------------------------------------
# #39 and #43 — the trading calendar.
# --------------------------------------------------------------------------


async def test_trading_schedule_requests_the_main_board_by_name(
    capture: _Capture,
) -> None:
    """`exchange="MOEX"`, not a substring filter over 53 MOEX-ish names (#43)."""
    sessions = await get_trading_schedule(SCHEDULE_DAYS)

    requested = capture.kwargs_for("trading_schedules")
    assert len(requested) == 1
    assert requested[0]["exchange"] == "MOEX"

    by_date = {session.start.date(): session for session in sessions if session.start}
    monday = by_date[MIDNIGHT.date()]
    assert monday.start == MIDNIGHT.replace(hour=7)
    assert monday.end == MIDNIGHT.replace(hour=15, minute=54, second=59)


async def test_trading_schedule_reports_the_weekend_as_closed(
    capture: _Capture,
) -> None:
    """The extended board trades weekends; the main board does not (#43)."""
    sessions = await get_trading_schedule(SCHEDULE_DAYS)
    assert len(sessions) == SCHEDULE_DAYS

    weekend = [sessions[5], sessions[6]]  # Saturday and Sunday
    assert MIDNIGHT + timedelta(days=5) == datetime.combine(
        SATURDAY, datetime.min.time(), tzinfo=UTC
    )
    assert MIDNIGHT + timedelta(days=6) == datetime.combine(
        SUNDAY, datetime.min.time(), tzinfo=UTC
    )
    for session in weekend:
        assert session.is_trading_day is False
        assert session.start is None
        assert session.end is None


async def test_trading_schedule_anchors_the_range_to_the_utc_day_start(
    capture: _Capture,
) -> None:
    """Mid-day + 14 days is rejected by the broker; midnight + 14 is not (#39)."""
    sessions = await get_trading_schedule(SCHEDULE_DAYS)
    assert sessions  # a mid-day anchor would have raised INVALID_ARGUMENT here

    requested = capture.kwargs_for("trading_schedules")[0]
    assert requested["from_"] == MIDNIGHT
    assert requested["from_"] != NOW
    assert requested["to"] == MIDNIGHT + timedelta(days=SCHEDULE_DAYS)
    assert requested["from_"].tzinfo is not None
    assert requested["to"].tzinfo is not None


async def test_trading_schedule_refuses_more_than_fourteen_days(
    capture: _Capture,
) -> None:
    with pytest.raises(ValueError):
        await get_trading_schedule(15)
    assert capture.kwargs_for("trading_schedules") == []


async def test_non_trading_day_yields_no_session_despite_epoch_stamps(
    capture: _Capture,
) -> None:
    """The flag is honoured before the timestamps."""
    capture.schedule_override = [
        SimpleNamespace(
            exchange="MOEX",
            days=[
                SimpleNamespace(
                    date=MIDNIGHT,
                    is_trading_day=False,
                    start_time=EPOCH,
                    end_time=EPOCH,
                )
            ],
        )
    ]
    sessions = await get_trading_schedule(1)
    assert len(sessions) == 1
    assert sessions[0].is_trading_day is False
    assert sessions[0].start is None
    assert sessions[0].end is None


async def test_epoch_stamps_yield_no_session_even_when_flagged_trading(
    capture: _Capture,
) -> None:
    """`is_trading_day` true with 1970 stamps is not a session either."""
    capture.schedule_override = [
        SimpleNamespace(
            exchange="MOEX",
            days=[
                SimpleNamespace(
                    date=MIDNIGHT,
                    is_trading_day=True,
                    start_time=EPOCH,
                    end_time=EPOCH,
                )
            ],
        )
    ]
    sessions = await get_trading_schedule(1)
    assert len(sessions) == 1
    assert sessions[0].start is None
    assert sessions[0].end is None
    assert sessions[0].is_trading_day is False


# --------------------------------------------------------------------------
# #51 — the date of a day is field 1, and the sentinel lives in fields 3 and 4.
# --------------------------------------------------------------------------


async def test_closed_day_keeps_its_date_when_the_sentinel_is_normalised_away(
    capture: _Capture,
) -> None:
    """The closed day's own `date` survives; only `start_time` and `end_time`
    are mapped to `None`. Its date is deliberately NOT the neighbouring trading
    day's, and is not derived from its position in the list — a fixture where
    either coincides pins nothing (#51)."""
    saturday = datetime(2026, 3, 21, 0, 0, tzinfo=UTC)
    monday = datetime(2026, 3, 23, 0, 0, tzinfo=UTC)
    capture.schedule_override = [
        SimpleNamespace(
            exchange="MOEX",
            days=[
                SimpleNamespace(
                    date=saturday,
                    is_trading_day=False,
                    start_time=EPOCH,
                    end_time=EPOCH,
                ),
                SimpleNamespace(
                    date=monday,
                    is_trading_day=True,
                    start_time=monday.replace(hour=7),
                    end_time=monday.replace(hour=15, minute=54, second=59),
                ),
            ],
        )
    ]
    sessions = await get_trading_schedule(1)

    closed, open_day = sessions
    assert closed.trade_date == date(2026, 3, 21)
    assert closed.start is None
    assert closed.end is None
    assert closed.is_trading_day is False
    assert closed.trade_date != open_day.trade_date


async def test_trading_days_trade_date_matches_the_moscow_date_of_its_start(
    capture: _Capture,
) -> None:
    """The producer obligation `models` cannot check — it cannot import `clock`
    without a cycle — checked at the producer that can (§4 `models`)."""
    sessions = await get_trading_schedule(SCHEDULE_DAYS)
    trading = [session for session in sessions if session.is_trading_day]
    assert trading
    for session in trading:
        assert session.start is not None
        assert session.trade_date == clock.moscow_date(session.start)


async def test_trade_date_is_the_moscow_date_of_field_one_not_its_utc_date(
    capture: _Capture,
) -> None:
    """A `date` expressed as midnight Moscow is 21:00 UTC on the previous
    calendar day. `.date()` on the UTC value is wrong by one day; a fixture at
    midnight UTC is satisfied by either conversion and pins neither (#51)."""
    midnight_moscow = datetime(2026, 3, 15, 21, 0, tzinfo=UTC)
    assert midnight_moscow.date() == date(2026, 3, 15)
    session_start = datetime(2026, 3, 16, 7, 0, tzinfo=UTC)
    capture.schedule_override = [
        SimpleNamespace(
            exchange="MOEX",
            days=[
                SimpleNamespace(
                    date=midnight_moscow,
                    is_trading_day=True,
                    start_time=session_start,
                    end_time=session_start.replace(hour=15, minute=54, second=59),
                )
            ],
        )
    ]
    sessions = await get_trading_schedule(1)

    assert sessions[0].trade_date == date(2026, 3, 16)


async def test_trading_schedule_returns_days_ascending_by_trade_date(
    capture: _Capture,
) -> None:
    """`market.session` reads `fetched[0]` as the window's first day, so the
    order is contracted rather than left to a response shape nothing pins."""
    days = [
        datetime(2026, 3, 18, 0, 0, tzinfo=UTC),
        datetime(2026, 3, 16, 0, 0, tzinfo=UTC),
        datetime(2026, 3, 17, 0, 0, tzinfo=UTC),
    ]
    capture.schedule_override = [
        SimpleNamespace(
            exchange="MOEX",
            days=[
                SimpleNamespace(
                    date=day,
                    is_trading_day=True,
                    start_time=day.replace(hour=7),
                    end_time=day.replace(hour=15, minute=54, second=59),
                )
                for day in days
            ],
        )
    ]
    sessions = await get_trading_schedule(1)

    assert [session.trade_date for session in sessions] == [
        date(2026, 3, 16),
        date(2026, 3, 17),
        date(2026, 3, 18),
    ]


@pytest.mark.parametrize("undateable", [None, EPOCH])
async def test_undateable_day_is_omitted_and_logged_at_warning(
    capture: _Capture, caplog: pytest.LogCaptureFixture, undateable: object
) -> None:
    """There is no honest fallback: an entry with no date cannot be keyed,
    recorded or deduped. Omission shortens the window, which
    `market.session.covers` reports — fabricating a date from list position
    mis-dates a day, which nothing would report (#51)."""
    good = datetime(2026, 3, 16, 0, 0, tzinfo=UTC)
    capture.schedule_override = [
        SimpleNamespace(
            exchange="MOEX",
            days=[
                SimpleNamespace(
                    date=undateable,
                    is_trading_day=True,
                    start_time=good.replace(hour=7),
                    end_time=good.replace(hour=15, minute=54, second=59),
                ),
                SimpleNamespace(
                    date=good,
                    is_trading_day=True,
                    start_time=good.replace(hour=7),
                    end_time=good.replace(hour=15, minute=54, second=59),
                ),
            ],
        )
    ]
    with caplog.at_level(logging.WARNING, logger="zarabot.broker.client"):
        sessions = await get_trading_schedule(1)

    # One bad entry does not take the window down.
    assert [session.trade_date for session in sessions] == [date(2026, 3, 16)]
    assert any(record.levelno == logging.WARNING for record in caplog.records)


# --------------------------------------------------------------------------
# #10, client half — a partial fill is not a fill.
# --------------------------------------------------------------------------


async def test_partial_fill_maps_to_submitted_with_filled_lots(
    capture: _Capture,
) -> None:
    capture.order_status = (
        OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_PARTIALLYFILL
    )
    capture.order_lots_executed = 3
    record = await post_market_order("key-1", "BBG000000001", Side.BUY, 10)
    assert record.status is OrderStatus.SUBMITTED
    assert record.status is not OrderStatus.FILLED
    assert record.filled_lots == 3
    assert record.filled_lots is not None
    assert record.filled_lots < record.lots
    assert record.settled_at is None


async def test_full_fill_maps_to_filled(capture: _Capture) -> None:
    capture.order_status = OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL
    capture.order_lots_executed = 10
    record = await post_market_order("key-1", "BBG000000001", Side.BUY, 10)
    assert record.status is OrderStatus.FILLED
    assert record.filled_lots == record.lots
    assert record.settled_at is not None


# --------------------------------------------------------------------------
# #18 — one channel per process, and one Config.
# --------------------------------------------------------------------------


async def test_successive_calls_reuse_one_client_and_close_releases_it(
    capture: _Capture,
) -> None:
    await get_last_price("BBG000000001")
    await get_last_price("BBG000000001")
    await get_portfolio()
    assert capture.constructed == 1
    assert capture.closed == 0

    await broker_client.close()
    assert capture.closed == 1

    # Closing is not a one-way door: a later call reconnects.
    await get_last_price("BBG000000001")
    assert capture.constructed == 2

    await broker_client.close()
    await broker_client.close()  # idempotent
    assert capture.closed == 2


async def test_close_without_a_client_is_a_no_op(capture: _Capture) -> None:
    await broker_client.close()
    assert capture.constructed == 0
    assert capture.closed == 0


async def test_config_is_read_once_across_a_sequence_of_calls(
    capture: _Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No re-reading the environment per request (#18)."""
    config.get()  # prime the process-wide memo before counting
    reads: list[int] = []
    real_get = config.get

    def counting_get() -> config.Config:
        reads.append(1)
        return real_get()

    monkeypatch.setattr("zarabot.config.get", counting_get)
    monkeypatch.setattr(
        "zarabot.config.load", lambda: pytest.fail("load() must not be called")
    )

    await post_market_order("key-1", "BBG000000001", Side.BUY, 1)
    await get_last_price("BBG000000001")
    await get_portfolio()
    await get_order_state("key-1")

    assert len(reads) == 1


# --------------------------------------------------------------------------
# Price validation at the single point prices enter the system.
# --------------------------------------------------------------------------


async def test_zero_quote_raises_price_rejected_not_unavailable(
    capture: _Capture,
) -> None:
    capture.last_price = Decimal(0)
    with pytest.raises(PriceRejected) as exc:
        await get_last_price("FIGI-ZERO")
    assert not isinstance(exc.value, BrokerUnavailable)
    assert TOKEN not in str(exc.value)


async def test_negative_quote_raises_price_rejected(capture: _Capture) -> None:
    capture.last_price = Decimal("-1")
    with pytest.raises(PriceRejected):
        await get_last_price("FIGI-NEG")


async def test_stale_quote_raises_price_rejected_at_age_boundary(
    capture: _Capture,
) -> None:
    capture.last_price = Decimal("100")
    capture.last_price_time = NOW - timedelta(seconds=120)
    assert await get_last_price("FIGI-AGE") == Decimal("100")

    capture.last_price_time = NOW - timedelta(seconds=121)
    with pytest.raises(PriceRejected) as exc:
        await get_last_price("FIGI-AGE-STALE")
    assert not isinstance(exc.value, BrokerUnavailable)


async def test_missing_time_attribute_raises_rather_than_rejecting(
    capture: _Capture,
) -> None:
    """A renamed SDK field must surface as the integration break it is.

    Measured against the live account: LastPrice carries figi, price, time,
    instrument_uid and last_price_type — there is no `timestamp` to fall back
    to. Probing for one could only ever turn a rename into every quote in every
    cycle looking like bad broker data, in which state no LOCAL position's
    stop-loss can fire (#33).
    """
    capture.last_price_omit_time = True
    with pytest.raises(AttributeError, match="time"):
        await get_last_price("FIGI-RENAMED")


async def test_quote_without_timestamp_is_rejected(capture: _Capture) -> None:
    capture.last_price_time = None
    with pytest.raises(PriceRejected):
        await get_last_price("FIGI-NOTIME")


async def test_naive_quote_timestamp_is_rejected_not_a_value_error(
    capture: _Capture,
) -> None:
    capture.last_price_time = datetime(2026, 3, 16, 10, 0)  # noqa: DTZ001
    with pytest.raises(PriceRejected):
        await get_last_price("FIGI-NAIVE")


async def test_implausible_move_raises_price_rejected_and_keeps_baseline(
    capture: _Capture,
) -> None:
    capture.last_price = Decimal("100")
    figi = "FIGI-MOVE"
    assert await get_last_price(figi) == Decimal("100")

    capture.last_price = Decimal("121")
    with pytest.raises(PriceRejected):
        await get_last_price(figi)

    # The rejected value did not become the new baseline.
    capture.last_price = Decimal("110")
    assert await get_last_price(figi) == Decimal("110")


# ---------------------------------------------------------------------------
# get_executed_stop_fills — #4 and #5. An exit is priced by the broker or it is
# not booked. Nothing here may fall back to a quote.
# ---------------------------------------------------------------------------


def _executed_stop(stop_id: str, exchange_id: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        stop_order_id=stop_id,
        lots_requested=2,
        figi="BBG000000001",
        ticker="SBER",
        stop_price=decimal_to_money(Decimal("95"), "rub"),
        create_date=NOW,
        order_request_id="",
        exchange_order_id=exchange_id,
        status=SimpleNamespace(name="STOP_ORDER_STATUS_EXECUTED"),
    )


def _fill(
    price: Decimal, lots: int, commission: Decimal, lot: int = 10
) -> SimpleNamespace:
    """An executed stop's OrderState, shaped as §2.1 measured it (v1.98, #258).

    `price` is per share and lives in `average_position_price` and the stage;
    `executed_order_price` is the order's rouble total. Until v1.98 this fixture
    put the per-share price in `executed_order_price`, so it pinned the one
    reading the broker does not use.
    """
    return SimpleNamespace(
        order_id="exch-1",
        execution_report_status=(
            OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL
        ),
        lots_requested=lots,
        lots_executed=lots,
        executed_order_price=decimal_to_money(price * lots * lot, "rub"),
        average_position_price=decimal_to_money(price, "rub"),
        stages=[
            SimpleNamespace(
                price=decimal_to_money(price, "rub"), quantity=lots, trade_id="t-1"
            )
        ],
        executed_commission=decimal_to_money(commission, "rub"),
        figi="BBG000000001",
        direction=OrderDirection.ORDER_DIRECTION_SELL,
        order_date=NOW,
        order_request_id="",
    )


def _arrange_stops(
    monkeypatch: pytest.MonkeyPatch,
    stops: list[SimpleNamespace],
    fills: dict[str, SimpleNamespace],
    seen: list[dict[str, Any]],
) -> None:
    async def get_stop_orders(self: Any, **kwargs: Any) -> SimpleNamespace:
        seen.append({"call": "get_stop_orders", **kwargs})
        return SimpleNamespace(stop_orders=stops)

    async def get_order_state(self: Any, **kwargs: Any) -> SimpleNamespace:
        seen.append({"call": "get_order_state", **kwargs})
        found = fills.get(str(kwargs.get("order_id")))
        if found is None:
            raise AioRequestError(StatusCode.NOT_FOUND, "no such order", None)
        return found

    monkeypatch.setattr(_Services, "get_stop_orders", get_stop_orders)
    monkeypatch.setattr(_Services, "get_order_state", get_order_state)


async def test_executed_stop_fill_carries_the_brokers_own_numbers(
    capture: _Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4: the exit price is the broker's executed price, never a quote."""
    seen: list[dict[str, Any]] = []
    _arrange_stops(
        monkeypatch,
        [_executed_stop("stop-1", "exch-1")],
        {"exch-1": _fill(Decimal("95.00"), 2, Decimal("1.25"))},
        seen,
    )
    fills = await get_executed_stop_fills(NOW - timedelta(hours=8), NOW)

    assert set(fills) == {"stop-1"}
    record = fills["stop-1"]
    assert record.filled_price == Decimal("95.00")
    assert record.filled_lots == 2
    assert record.commission == Decimal("1.25")

    queried = [c for c in seen if c["call"] == "get_stop_orders"][0]
    assert queried["status"] is StopOrderStatusOption.STOP_ORDER_STATUS_EXECUTED
    resolved = [c for c in seen if c["call"] == "get_order_state"][0]
    assert resolved["order_id"] == "exch-1"
    assert resolved["order_id_type"] is OrderIdType.ORDER_ID_TYPE_EXCHANGE


async def test_unresolvable_exchange_id_is_omitted_not_guessed(
    capture: _Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop we cannot price is left out, so the caller retries."""
    seen: list[dict[str, Any]] = []
    _arrange_stops(
        monkeypatch,
        [_executed_stop("stop-1", "missing"), _executed_stop("stop-2", None)],
        {},
        seen,
    )
    assert await get_executed_stop_fills(NOW - timedelta(hours=8), NOW) == {}


async def test_order_state_is_priced_per_share_not_by_the_order_total(
    capture: _Capture,
) -> None:
    """#258: on an OrderState `executed_order_price` is the rouble total."""
    record = await get_order_state("key-1")
    assert record.filled_price == Decimal("100")


async def test_order_state_by_broker_id_is_priced_per_share(
    capture: _Capture,
) -> None:
    record = await get_order_state_by_broker_id("exch-77")
    assert record.filled_price == Decimal("100")


async def test_executed_stop_fill_is_priced_as_the_live_mts_stop_was(
    capture: _Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 2026-09-16 MTSS stop, as §2.1 read it back: 1 lot x lot 10.

    `executed_order_price` 1867.50, `average_position_price` 186.75. Booked
    from the first, a position entered at 196.60 that lost 100 would have
    recorded a realised profit of about 16,700.
    """
    seen: list[dict[str, Any]] = []
    _arrange_stops(
        monkeypatch,
        [_executed_stop("50498e5d", "84452039139")],
        {"84452039139": _fill(Decimal("186.75"), 1, Decimal("0.75"))},
        seen,
    )
    fills = await get_executed_stop_fills(NOW - timedelta(days=3), NOW)
    assert fills["50498e5d"].filled_price == Decimal("186.75")


async def test_every_omitted_stop_is_logged_with_its_id_and_cause(
    capture: _Capture,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#259: the one real stop on the account was missed for a session and
    nothing on the record could say which of these it was."""
    unfilled = _fill(Decimal("95.00"), 2, Decimal("0"))
    unfilled.lots_executed = 0
    seen: list[dict[str, Any]] = []
    _arrange_stops(
        monkeypatch,
        [
            _executed_stop("stop-unresolved", "missing"),
            _executed_stop("stop-no-exchange-id", None),
            _executed_stop("stop-unfilled", "exch-unfilled"),
        ],
        {"exch-unfilled": unfilled},
        seen,
    )
    with caplog.at_level(logging.WARNING, logger="zarabot.broker.client"):
        assert await get_executed_stop_fills(NOW - timedelta(hours=8), NOW) == {}

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]

    def logged(stop_id: str, cause: str) -> bool:
        return any(stop_id in text and cause in text for text in warnings)

    assert logged("stop-unresolved", "NOT_FOUND")
    assert logged("stop-no-exchange-id", "exchange_order_id")
    assert logged("stop-unfilled", "executed lots")


async def test_nothing_executed_returns_an_empty_dict(
    capture: _Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []
    _arrange_stops(monkeypatch, [], {}, seen)
    result = await get_executed_stop_fills(NOW - timedelta(hours=8), NOW)
    assert result == {}
    assert result is not None


async def test_executed_stop_fills_rejects_naive_datetimes(
    capture: _Capture,
) -> None:
    naive = NOW.replace(tzinfo=None)
    with pytest.raises(ValueError):
        await get_executed_stop_fills(naive, NOW)
    with pytest.raises(ValueError):
        await get_executed_stop_fills(NOW - timedelta(hours=8), naive)


# --------------------------------------------------------------------------
# The instruments cache (spec v1.85, §3.2 "The instruments cache", #46).
#
# Every fixture below is built the way production builds it: a cached row is
# whatever `get_instrument` itself wrote on a previous call, never a row a test
# hand-crafted into the shape it hoped for (failure class 9).
# --------------------------------------------------------------------------

INSTRUMENT_WINDOW = timedelta(hours=24)

# Table names as the schema actually declares them, so a SQL literal is only
# read as touching a table when it names one that exists.
_SCHEMA = (REPO_ROOT / "migrations" / "001_initial.sql").read_text(encoding="utf-8")
SCHEMA_TABLES = frozenset(
    name.lower() for name in re.findall(r"CREATE TABLE (\w+)", _SCHEMA)
)
_TABLE_REF = re.compile(
    r"(?:insert\s+into|update|delete\s+from|from|join)\s+(\w+)", re.I
)


def _tables_touched(path: Path) -> set[str]:
    """Schema tables named by any string constant in `path`.

    String constants only, never the raw text: the comment "we update positions
    only through db.positions" is English, and reading it as SQL is how the
    same check in `scripts/ci/check_docs.py` once made `risk.gate` a writer of
    `positions`.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    touched: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for name in _TABLE_REF.findall(node.value):
                if name.lower() in SCHEMA_TABLES:
                    touched.add(name.lower())
    return touched


def _at(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    """Move the only clock this project has. `broker.client` reads no other."""
    monkeypatch.setattr("zarabot.clock.now", lambda: moment)


async def _row(ticker: str) -> dict[str, Any] | None:
    """The stored row, read straight out of the temporary database."""
    cursor = await db_connection.shared().execute(
        "SELECT figi, ticker, lot, min_price_increment, currency, "
        "trading_status, refreshed_at FROM instruments WHERE ticker = ?",
        (ticker,),
    )
    row = await cursor.fetchone()
    return dict(row) if row is not None else None


async def test_cache_miss_writes_through_the_row_it_returned(
    capture: _Capture, db: Path
) -> None:
    """A ticker with no row is fetched, stored, and returned — one request.

    The row must hold what the caller was handed, not a second reading of the
    response that can drift from it.
    """
    instrument = await get_instrument("SBER")

    assert len(capture.kwargs_for("share_by")) == 1
    # Exactly one broker request, never two: `share_by`'s response carries the
    # status already, so the miss branch makes no live status read.
    assert capture.kwargs_for("get_trading_status") == []

    stored = await _row("SBER")
    assert stored is not None
    assert stored["figi"] == instrument.figi
    assert stored["lot"] == instrument.lot
    assert Decimal(stored["min_price_increment"]) == instrument.min_price_increment
    assert stored["currency"] == instrument.currency
    assert datetime.fromisoformat(stored["refreshed_at"]) == instrument.refreshed_at


async def test_a_fresh_row_serves_the_dimensions_and_never_the_status(
    capture: _Capture, db: Path
) -> None:
    """The second call inside the window issues no `share_by` and one status read."""
    first = await get_instrument("SBER")
    capture.calls.clear()

    second = await get_instrument("SBER")

    assert capture.kwargs_for("share_by") == []
    status_reads = capture.kwargs_for("get_trading_status")
    assert len(status_reads) == 1
    assert status_reads[0]["figi"] == first.figi
    assert second.figi == first.figi
    assert second.lot == first.lot
    assert second.min_price_increment == first.min_price_increment
    assert second.currency == first.currency


async def test_a_fresh_row_reports_the_halt_the_broker_reports_now(
    capture: _Capture, db: Path
) -> None:
    """The case #46 exists to close.

    The row stores NORMAL_TRADING; the instrument then halts. `risk.gate` must
    see the halt on the cycle it happens, not on the cycle a window expires.
    """
    capture.share_trading_status = "SECURITY_TRADING_STATUS_NORMAL_TRADING"
    capture.live_trading_status = "SECURITY_TRADING_STATUS_NORMAL_TRADING"
    seeded = await get_instrument("SBER")
    assert seeded.trading_status == "NORMAL_TRADING"
    stored = await _row("SBER")
    assert stored is not None
    assert stored["trading_status"] == "NORMAL_TRADING"

    capture.live_trading_status = "SECURITY_TRADING_STATUS_BREAK_IN_TRADING"
    halted = await get_instrument("SBER")

    assert halted.trading_status == "BREAK_IN_TRADING"
    # And the stored value is still the one that was read, unserved.
    after = await _row("SBER")
    assert after is not None
    assert after["trading_status"] == "NORMAL_TRADING"


async def test_a_row_exactly_at_the_window_is_fresh(
    capture: _Capture, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Boundary: 24 hours old is fresh."""
    await get_instrument("SBER")
    capture.calls.clear()
    _at(monkeypatch, NOW + INSTRUMENT_WINDOW)

    served = await get_instrument("SBER")

    assert capture.kwargs_for("share_by") == []
    assert served.refreshed_at == NOW


async def test_a_row_one_second_past_the_window_is_refetched_and_rewritten(
    capture: _Capture, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Boundary: one second beyond 24 hours is stale.

    This is the test that must be able to fail. A window that is coded but not
    enforced passes the fresh case above and fails here.
    """
    await get_instrument("SBER")
    capture.calls.clear()
    stale_at = NOW + INSTRUMENT_WINDOW + timedelta(seconds=1)
    _at(monkeypatch, stale_at)

    refetched = await get_instrument("SBER")

    assert len(capture.kwargs_for("share_by")) == 1
    assert refetched.refreshed_at == stale_at
    stored = await _row("SBER")
    assert stored is not None
    assert datetime.fromisoformat(stored["refreshed_at"]) == stale_at


async def test_a_stale_row_picks_up_a_changed_lot_size(
    capture: _Capture, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§2.1's GAZP lot of 10 is the case that costs money when it is wrong.

    The window is what lets a corporate action be picked up without a restart.
    """
    capture.share_lot = 10
    assert (await get_instrument("SBER")).lot == 10

    capture.share_lot = 1
    _at(monkeypatch, NOW + INSTRUMENT_WINDOW + timedelta(seconds=1))
    changed = await get_instrument("SBER")

    assert changed.lot == 1
    stored = await _row("SBER")
    assert stored is not None
    assert stored["lot"] == 1


async def test_a_cache_hit_does_not_rewrite_the_row(
    capture: _Capture, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`refreshed_at` dates the dimensions, never the status read.

    A fresh status is not evidence that the lot size was re-read, and a caller
    reading `refreshed_at` is asking how old the lot size is.
    """
    await get_instrument("SBER")
    _at(monkeypatch, NOW + timedelta(hours=1))

    served = await get_instrument("SBER")

    assert served.refreshed_at == NOW
    stored = await _row("SBER")
    assert stored is not None
    assert datetime.fromisoformat(stored["refreshed_at"]) == NOW


async def test_the_row_is_written_in_a_non_critical_transaction(
    capture: _Capture, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule 31: the write runs inside `db.connection.transaction(critical=False)`.

    The spy delegates to the real transaction, so the row landing afterwards is
    what proves the write went through it rather than around it.
    """
    seen: list[bool] = []
    real = db_connection.transaction

    def spy(*, critical: bool = True) -> Any:
        seen.append(critical)
        return real(critical=critical)

    monkeypatch.setattr("zarabot.db.connection.transaction", spy)

    await get_instrument("SBER")

    assert seen == [False]
    assert await _row("SBER") is not None


def test_the_module_owns_no_transaction_state() -> None:
    """Rule 31 structurally: no BEGIN, no commit, no rollback of its own."""
    source = (REPO_ROOT / "zarabot" / "broker" / "client.py").read_text(
        encoding="utf-8"
    )
    lowered = source.lower()
    assert "begin immediate" not in lowered
    assert ".commit(" not in lowered
    assert ".rollback(" not in lowered
    assert "aiosqlite.connect" not in lowered


async def test_a_write_failure_is_swallowed_and_the_instrument_returned(
    capture: _Capture, db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Rule 12: an `aiosqlite.Error` never fails the read.

    The broker reports a currency the schema's `CHECK (currency = 'RUB')`
    refuses, so the row is rejected by the real database rather than by a
    stubbed writer. The caller asked for metadata, not for a cache: it gets the
    live `Instrument`, and the next call for that ticker simply misses again.
    """
    capture.share_currency = "usd"

    with caplog.at_level(logging.ERROR, logger="zarabot.broker.client"):
        instrument = await get_instrument("SBER")

    assert instrument.ticker == "SBER"
    assert instrument.currency == "USD"
    assert instrument.lot == 10
    assert await _row("SBER") is None
    assert [r for r in caplog.records if r.levelno >= logging.ERROR]

    capture.calls.clear()
    assert (await get_instrument("SBER")).ticker == "SBER"
    assert len(capture.kwargs_for("share_by")) == 1


async def test_a_type_error_from_the_write_propagates(
    capture: _Capture, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule 12 as narrowed in v1.75: only `aiosqlite.Error` is swallowed.

    An analytics path is where a dropped programming error survives longest.
    """

    def boom(*, critical: bool = True) -> Any:
        raise TypeError("min_price_increment is not a string")

    monkeypatch.setattr("zarabot.db.connection.transaction", boom)

    with pytest.raises(TypeError):
        await get_instrument("SBER")


async def test_with_no_database_open_the_cache_is_skipped(
    capture: _Capture,
) -> None:
    """`sandbox/data.py` and `scripts/research/backtest.py` have no bot database.

    No `DatabaseNotOpenError` reaches the caller, nothing is cached, and every
    call is the single `share_by` it is today.
    """
    first = await get_instrument("SBER")
    second = await get_instrument("SBER")

    assert first.ticker == "SBER"
    assert second.ticker == "SBER"
    assert len(capture.kwargs_for("share_by")) == 2
    assert capture.kwargs_for("get_trading_status") == []


async def test_a_broker_failure_is_never_answered_from_the_table(
    capture: _Capture, db: Path
) -> None:
    """The one use a durable cache is forbidden.

    A caller that skips a ticker for a cycle is correct; a caller sizing an
    entry on a status nobody confirmed is not.
    """
    await get_instrument("SBER")
    capture.calls.clear()
    capture.fail = AioRequestError(StatusCode.UNAVAILABLE, "no route", None)

    with pytest.raises(BrokerUnavailable):
        await get_instrument("SBER")

    assert capture.kwargs_for("get_trading_status")
    assert capture.kwargs_for("share_by") == []


def test_instruments_is_owned_in_both_directions() -> None:
    """Single ownership: nobody else touches it, and it touches nobody else."""
    owner = REPO_ROOT / "zarabot" / "broker" / "client.py"
    assert _tables_touched(owner) == {"instruments"}

    trespassers = sorted(
        str(path.relative_to(REPO_ROOT))
        for path in [
            *(REPO_ROOT / "zarabot").rglob("*.py"),
            *(REPO_ROOT / "sandbox").rglob("*.py"),
        ]
        if path != owner and "instruments" in _tables_touched(path)
    )
    assert trespassers == []


# --- #246: a zero commission at fill is unknown, not measured (spec v1.91) ---


async def test_zero_executed_commission_on_a_fill_is_unknown(
    capture: _Capture,
) -> None:
    """The live account reports zero on 22 of 22 real fills while 22 fee rows
    totalling 14.67 exist for the same trades (§2.1, #246).

    This starts from the real fill shape — `executed_commission` present and
    numerically zero — and not from an absent field. `None` already produced
    `None`, which is exactly why this survived: a fixture that omits the field
    proves nothing about the bug (failure class 3).
    """
    capture.order_commission = Decimal("0")
    record = await get_order_state("key-1")
    assert record.status is OrderStatus.FILLED
    assert record.commission is None


async def test_non_zero_executed_commission_is_still_the_brokers_number(
    capture: _Capture,
) -> None:
    capture.order_commission = Decimal("0.53")
    record = await get_order_state("key-1")
    assert record.commission == Decimal("0.53")


async def test_post_market_order_zero_commission_is_unknown(
    capture: _Capture,
) -> None:
    """The rule is on the field, not on one call site: the same helper serves
    `post_market_order`, `get_order_state`, `get_order_state_by_broker_id` and
    `get_executed_stop_fills`."""
    capture.order_commission = Decimal("0")
    posted = await post_market_order("key-2", "BBG000000001", Side.BUY, 1)
    assert posted.status is OrderStatus.FILLED
    assert posted.commission is None


async def test_order_state_exposes_its_stage_trade_ids(capture: _Capture) -> None:
    """`stages[].trade_id` is the join material `ops.commissions` needs to tie a
    fee on the operations feed to this order (#246)."""
    capture.order_stages = [
        SimpleNamespace(trade_id="T-1"),
        SimpleNamespace(trade_id="T-2"),
    ]
    record = await get_order_state("key-1")
    assert record.trade_ids == ("T-1", "T-2")


async def test_order_state_with_no_stages_exposes_an_empty_tuple(
    capture: _Capture,
) -> None:
    record = await get_order_state("key-1")
    assert record.trade_ids == ()


async def test_get_operations_exposes_trade_ids(capture: _Capture) -> None:
    """The other half of the join: an operation's own executions."""
    capture.operations_override = [
        _raw_operation(trades=[SimpleNamespace(trade_id="T-1")]),
        _raw_operation(
            id="op-2",
            payment=decimal_to_money(Decimal("-0.53"), "rub"),
            operation_type=SimpleNamespace(name="OPERATION_TYPE_BROKER_FEE"),
            parent_operation_id="op-1",
        ),
    ]
    trade, fee = await get_operations(NOW - timedelta(days=1), NOW)
    assert trade.trade_ids == ("T-1",)
    assert fee.trade_ids == ()
    assert fee.parent_operation_id == "op-1"


# --- Pre-trade INVALID_ARGUMENT order and stop refusals (spec v1.99) ---


async def test_post_market_order_invalid_argument_raises_order_rejected_with_reason(
    capture: _Capture,
) -> None:
    """Measured 2026-11-27 on the live account (§2.1, v1.99): `30042` under
    `confirm_margin_trade=False` arrives as gRPC `INVALID_ARGUMENT` with the
    code in `details` and the text in `metadata.message`, not as
    `EXECUTION_REPORT_STATUS_REJECTED`."""
    root = RuntimeError("grpc call")
    metadata = Metadata(
        tracking_id="c3fded20a0cd3c3a1800b6f030e9507c",
        ratelimit_limit="15, 15;w=1",
        ratelimit_remaining=14,
        ratelimit_reset=1,
        message="Not enough assets for a margin trade",
    )
    failure = AioRequestError(StatusCode.INVALID_ARGUMENT, "30042", metadata)
    failure.__cause__ = root
    capture.fail = failure

    for side in (Side.BUY, Side.SELL):
        with pytest.raises(OrderRejected) as exc:
            await post_market_order("key-30042", "BBG000000001", side, 1)
        assert exc.value.reason == "30042: Not enough assets for a margin trade"
        assert str(exc.value) == "30042: Not enough assets for a margin trade"
        assert exc.value.__cause__ is failure
        assert exc.value.__cause__.__cause__ is root
    assert "post_market_order" not in broker_client._consecutive_failures


async def test_post_stop_loss_invalid_argument_raises_stop_order_rejected_with_reason(
    capture: _Capture,
) -> None:
    """`PostStopOrderResponse` carries neither a status nor a message field, so
    `INVALID_ARGUMENT` is the only shape a live stop refusal takes (v1.99)."""
    root = RuntimeError("grpc call")
    metadata = Metadata(
        tracking_id="9d3bd1ea9aea47cb314eff724163a27b",
        ratelimit_limit="15, 15;w=1",
        ratelimit_remaining=14,
        ratelimit_reset=1,
        message="Not enough assets for a margin trade",
    )
    failure = AioRequestError(StatusCode.INVALID_ARGUMENT, "30042", metadata)
    failure.__cause__ = root
    capture.fail = failure

    with pytest.raises(StopOrderRejected) as exc:
        await post_stop_loss("sk-30042", "BBG000000001", 1, Decimal("95"))
    assert exc.value.reason == "30042: Not enough assets for a margin trade"
    assert str(exc.value) == "30042: Not enough assets for a margin trade"
    assert exc.value.__cause__ is failure
    assert exc.value.__cause__.__cause__ is root
    assert "post_stop_loss" not in broker_client._consecutive_failures


async def test_duplicate_key_30057_propagates_on_order_and_stop_submission(
    capture: _Capture,
) -> None:
    """`30057` means an order under that key already exists at the broker
    (§2.1); translating it to `OrderRejected` / `StopOrderRejected` would let
    the caller settle a potentially filled order as `REJECTED` with zero lots
    and hide a rule-5 resubmission defect (v1.99)."""
    for details in ("30057", "30057: The order is a duplicate"):
        root = RuntimeError("grpc duplicate")
        metadata = Metadata(
            tracking_id="dup-1",
            ratelimit_limit="15, 15;w=1",
            ratelimit_remaining=14,
            ratelimit_reset=1,
            message="The order is a duplicate",
        )
        failure = AioRequestError(StatusCode.INVALID_ARGUMENT, details, metadata)
        failure.__cause__ = root
        capture.fail = failure

        with pytest.raises(AioRequestError) as order_exc:
            await post_market_order("key-dup", "BBG000000001", Side.BUY, 1)
        assert order_exc.value is failure
        assert order_exc.value.__cause__ is root

        with pytest.raises(AioRequestError) as stop_exc:
            await post_stop_loss("sk-dup", "BBG000000001", 1, Decimal("95"))
        assert stop_exc.value is failure
        assert stop_exc.value.__cause__ is root


async def test_invalid_argument_rejection_redacts_token_and_handles_sparse_fields(
    capture: _Capture,
) -> None:
    """Secret redaction and fallback reason formatting across metadata shapes."""
    capture.fail = AioRequestError(
        StatusCode.INVALID_ARGUMENT,
        f"30042 {TOKEN}",
        {"message": f"margin {TOKEN} refused"},
    )
    with pytest.raises(OrderRejected) as order_exc:
        await post_market_order("key-r1", "BBG000000001", Side.BUY, 1)
    assert TOKEN not in order_exc.value.reason
    assert TOKEN not in str(order_exc.value)
    assert "30042" in order_exc.value.reason
    assert "margin" in order_exc.value.reason

    capture.fail = AioRequestError(
        StatusCode.INVALID_ARGUMENT,
        TOKEN,
        SimpleNamespace(message=TOKEN),
    )
    with pytest.raises(StopOrderRejected) as stop_exc:
        await post_stop_loss("sk-r1", "BBG000000001", 1, Decimal("95"))
    assert TOKEN not in stop_exc.value.reason
    assert stop_exc.value.reason == "rejected"

    capture.fail = AioRequestError(StatusCode.INVALID_ARGUMENT, "30034", None)
    with pytest.raises(OrderRejected) as code_only:
        await post_market_order("key-r2", "BBG000000001", Side.BUY, 1)
    assert code_only.value.reason == "30034"
