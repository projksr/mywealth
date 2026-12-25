"""Poll Interwell/Breeze notifications and execute allowed NIFTY/BANKNIFTY trades.

This is a trading automation skeleton.  Set DRY_RUN=false only after verifying
Breeze SDK/API behaviour and the broker/risk controls for your account.
"""

import argparse
import json
import os
import re
import sys
import time
import math
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any, Dict, Iterable, List, Optional

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

try:
    from breeze_connect import BreezeConnect
except ImportError:
    BreezeConnect = None

ENV_FILE = Path(__file__).resolve().with_name(".env")
if load_dotenv is not None:
    load_dotenv(ENV_FILE)

POLL_SECONDS = int(os.getenv("POLL_SECONDS", "300"))
DRY_RUN = os.getenv("DRY_RUN", "true").lower() in ("1", "true", "yes")
TRADING_MODE = os.getenv("TRADING_MODE", "PAPER").upper()
IST = ZoneInfo("Asia/Kolkata")
BUY_START = (9, 28)


class TeeStream:
    """Write text to both a console stream and a log file."""

    def __init__(self, console_stream: Any, log_stream: Any) -> None:
        self.console_stream = console_stream
        self.log_stream = log_stream

    def write(self, text: str) -> int:
        written = self.console_stream.write(text)
        self.log_stream.write(text)
        self.log_stream.flush()
        return written

    def flush(self) -> None:
        self.console_stream.flush()
        self.log_stream.flush()

    def isatty(self) -> bool:
        return self.console_stream.isatty()


def open_daily_log() -> tuple[Optional[Any], Optional[TeeStream], Optional[TeeStream], Optional[Path]]:
    """Redirect stdout/stderr to one log file named by the current local date."""
    configured_dir = os.getenv("MAC_LOG_DIR", "logs")
    log_dir = Path(configured_dir)
    if not log_dir.is_absolute():
        log_dir = Path(__file__).resolve().parent / log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"moving-average-channel-{datetime.now(IST).strftime('%Y-%m-%d')}.log"
    log_stream = log_path.open("a", encoding="utf-8")
    original_stdout = sys.stdout
    original_stderr = sys.stderr
    stdout_tee = TeeStream(original_stdout, log_stream)
    stderr_tee = TeeStream(original_stderr, log_stream)
    sys.stdout = stdout_tee
    sys.stderr = stderr_tee
    print(f"[LOG] Writing observations to {log_path}")
    return log_stream, stdout_tee, stderr_tee, log_path

# Allowed stock universe. Environment variable may override as comma-separated symbols.
DEFAULT_NIFTY_BANKNIFTY = {
    "NIFTY", "BANKNIFTY",
    "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK", "BAJAJ-AUTO",
    "BAJFINANCE", "BAJAJFINSV", "BHARTIARTL", "BPCL", "BRITANNIA", "CIPLA", "COALINDIA",
    "DIVISLAB", "DRREDDY", "EICHERMOT", "GRASIM", "HCLTECH", "HDFCBANK", "HDFCLIFE",
    "HEROMOTOCO", "HINDALCO", "HINDUNILVR", "ICICIBANK", "INDUSINDBK", "INFY", "ITC",
    "JSWSTEEL", "KOTAKBANK", "LT", "M&M", "MARUTI", "NESTLEIND", "NTPC", "ONGC",
    "POWERGRID", "RELIANCE", "SBILIFE", "SBIN", "SHRIRAMFIN", "SUNPHARMA", "TCS",
    "TATACONSUM", "TATAMOTORS", "TATASTEEL", "TECHM", "TITAN", "TRENT", "ULTRACEMCO", "WIPRO",
}


def read_allowed_symbols() -> set[str]:
    """Read the allowed NIFTY/BANKNIFTY universe, optionally overridden by environment."""
    configured = os.getenv("ALLOWED_SYMBOLS")
    if configured:
        return {item.strip().upper() for item in configured.split(",") if item.strip()}
    # BANKNIFTY index constituents are a subset; include the full known constituent set.
    bank = {"AXISBANK", "BANDHANBNK", "BANKBARODA", "FEDERALBNK", "HDFCBANK", "ICICIBANK",
            "IDFCFIRSTB", "INDUSINDBK", "KOTAKBANK", "PNB", "SBIN"}
    return DEFAULT_NIFTY_BANKNIFTY | bank


class BreezeNotificationReader:
    """Read Breeze market data and account data for the strategy."""

    def __init__(self) -> None:
        if load_dotenv is None:
            raise RuntimeError("Install project dependencies with 'uv sync'")
        if BreezeConnect is None:
            raise RuntimeError("Install breeze-connect (pip install breeze-connect)")
        api_key = os.getenv("BREEZE_API_KEY")
        api_secret = os.getenv("BREEZE_API_SECRET")
        session_token = os.getenv("BREEZE_SESSION_TOKEN")
        if not all((api_key, api_secret, session_token)):
            raise RuntimeError("Set BREEZE_API_KEY, BREEZE_API_SECRET and BREEZE_SESSION_TOKEN")
        self.breeze = BreezeConnect(api_key=api_key)
        self.breeze.generate_session(api_secret=api_secret, session_token=session_token)
        self.last_market_error: Optional[str] = None

    def notifications(self) -> Iterable[Any]:
        """Return Breeze notifications; SDK implementations differ by release."""
        method = getattr(self.breeze, "get_notifications", None)
        if method is None:
            return []
        result = method()
        if isinstance(result, dict):
            for key in ("notifications", "Success", "data", "result"):
                value = result.get(key)
                if isinstance(value, list):
                    return value
                if isinstance(value, dict):
                    nested = value.get("notifications") or value.get("data")
                    if isinstance(nested, list):
                        return nested
        return result if isinstance(result, list) else []

    def positions(self) -> List[Dict[str, Any]]:
        """Return current positions."""
        for method_name in ("get_portfolio_positions", "get_positions"):
            method = getattr(self.breeze, method_name, None)
            if method:
                result = method()
                if isinstance(result, dict):
                    return result.get("Success") or result.get("data") or []
                return result or []
        return []

    def funds(self) -> float:
        """Return available margin/cash from Breeze customer funds."""
        method = getattr(self.breeze, "get_customer_detail", None)
        if not method:
            return 0.0
        result = method()
        for container in ([result] if isinstance(result, dict) else []):
            data = container.get("Success", container)
            if isinstance(data, dict):
                for key in ("available_funds", "available_balance", "available_margin"):
                    if data.get(key) is not None:
                        return float(data[key])
        return 0.0

    def candles(self, symbol: str, interval: str = "5minute",
                lookback_days: int = 5) -> List[Dict[str, Any]]:
        """Fetch recent OHLC candles for a stock or index."""
        self.last_market_error = None
        method = getattr(self.breeze, "get_historical_data", None)
        if not method:
            self.last_market_error = "SDK has no get_historical_data method"
            return []
        now = datetime.now(IST)
        exchange_code = "NSE"
        if symbol in ("NIFTY", "BANKNIFTY"):
            exchange_code = "NSE"
        result = method(
            interval=interval,
            from_date=(now - timedelta(days=lookback_days)).strftime("%Y-%m-%dT09:15:00.000Z"),
            to_date=now.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            stock_code=symbol,
            exchange_code=exchange_code,
            product_type="",
        )
        if isinstance(result, dict):
            error = result.get("Error") or result.get("error")
            if error:
                self.last_market_error = str(error)
            for key in ("Success", "data", "result"):
                value = result.get(key)
                if isinstance(value, list):
                    result = value
                    break
            else:
                if not self.last_market_error:
                    self.last_market_error = f"unexpected historical response keys: {sorted(result.keys())}"
                result = []
        if not isinstance(result, list):
            return []
        candles = []
        for item in result:
            if not isinstance(item, dict):
                continue
            close = item.get("close") or item.get("Close") or item.get("ltp")
            high = item.get("high") or item.get("High")
            low = item.get("low") or item.get("Low")
            if close is None or high is None or low is None:
                continue
            try:
                candles.append({
                    "datetime": item.get("datetime") or item.get("date") or item.get("time"),
                    "open": float(item.get("open") or item.get("Open") or close),
                    "high": float(high),
                    "low": float(low),
                    "close": float(close),
                    "volume": float(item.get("volume") or item.get("Volume") or 0),
                })
            except (TypeError, ValueError):
                continue
        return candles


def ema(values: List[float], period: int) -> List[float]:
    """Calculate an exponential moving average."""
    if not values or period <= 0:
        return []
    multiplier = 2 / (period + 1)
    result = [float(values[0])]
    for value in values[1:]:
        result.append((float(value) * multiplier) + (result[-1] * (1 - multiplier)))
    return result


def true_range(candles: List[Dict[str, Any]]) -> List[float]:
    """Calculate True Range values for ATR."""
    ranges = []
    previous_close = None
    for candle in candles:
        high = float(candle["high"])
        low = float(candle["low"])
        if previous_close is None:
            ranges.append(high - low)
        else:
            ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
        previous_close = float(candle["close"])
    return ranges


def atr(candles: List[Dict[str, Any]], period: int = 14) -> float:
    """Return the latest ATR, using Wilder-style smoothing."""
    ranges = true_range(candles)
    if len(ranges) < period:
        return 0.0
    value = sum(ranges[:period]) / period
    for current in ranges[period:]:
        value = ((value * (period - 1)) + current) / period
    return value


def round_nse_tick(value: Optional[float], direction: str = "nearest") -> Optional[float]:
    """Round a price to two decimals and a NSE 0.05 tick."""
    if value is None:
        return None
    tick = 0.05
    scaled = float(value) / tick
    if direction == "up":
        rounded = math.ceil(scaled - 1e-12) * tick
    elif direction == "down":
        rounded = math.floor(scaled + 1e-12) * tick
    else:
        rounded = round(scaled) * tick
    return round(rounded, 2)


def round_even_price(value: Optional[float], direction: str = "nearest") -> Optional[float]:
    """Round to an even whole-rupee number for trade triggers."""
    if value is None:
        return None
    if direction == "up":
        whole = math.ceil(float(value))
        if whole % 2:
            whole += 1
        return float(whole)
    if direction == "down":
        whole = math.floor(float(value))
        if whole % 2:
            whole -= 1
        return float(whole)
    return float(round(float(value), 2))


def nse_market_is_open(now: datetime) -> bool:
    """Return whether now is within NSE cash-market session 09:25-17:20 IST."""
    if now.weekday() >= 5:
        return False
    start = (9, 25)
    end = (15, 20)
    current = (now.hour, now.minute)
    return start <= current <= end


def target_and_stop(action: str, entry: float, atr: float,
                    target_atr: float = 2.0,
                    stop_atr: float = 1.0) -> Dict[str, float]:
    """Calculate 1:2 ATR target/stop defaults for an entry trigger."""
    if action == "BUY":
        target = round_even_price(entry + (target_atr * atr), "up")
        stop = round_even_price(entry - (stop_atr * atr), "down")
    else:
        target = round_even_price(entry - (target_atr * atr), "down")
        stop = round_even_price(entry + (stop_atr * atr), "up")
    return {"target": target, "stop": stop}


def even_whole_display(value: Optional[float]) -> Optional[float]:
    """Round up to an even whole rupee and display two decimal places."""
    if value is None:
        return None
    whole = math.ceil(float(value))
    if whole % 2:
        whole += 1
    return float(whole)


def moving_average_channel_signal(candles: List[Dict[str, Any]],
                                  ema_period: int = 20,
                                  atr_period: int = 14,
                                  atr_multiple: float = 1.5,
                                  confirmation_candles: int = 1) -> Dict[str, Any]:
    """Keltner-style channel breakout signal for intraday 5-minute bars."""
    closes = [float(candle["close"]) for candle in candles]
    if len(closes) < max(ema_period + 2, atr_period + 1):
        return {"action": "WAIT", "reason": "not enough candles"}
    averages = ema(closes, ema_period)
    current_atr = atr(candles, atr_period)
    if current_atr <= 0:
        return {"action": "WAIT", "reason": "ATR unavailable"}

    center = averages[-1]
    upper = center + (atr_multiple * current_atr)
    lower = center - (atr_multiple * current_atr)
    buy_trigger = round_even_price(upper, "up")
    sell_trigger = round_even_price(lower, "up")
    recent_closes = closes[-confirmation_candles:]
    if all(close >= buy_trigger for close in recent_closes):
        action = "BUY"
    elif all(close <= sell_trigger for close in recent_closes):
        action = "SELL"
    else:
        action = "WAIT"
    return {
        "action": action,
        "close": closes[-1],
        "ema": center,
        "upper": buy_trigger,
        "lower": sell_trigger,
        "atr": current_atr,
        "reason": "confirmed channel breakout" if action != "WAIT" else "inside channel",
    }


def text_of(notification: Any) -> str:
    """Convert a notification object to searchable text."""
    if isinstance(notification, str):
        return notification
    return json.dumps(notification, default=str)


def notification_date(notification: Any) -> Optional[datetime]:
    """Extract a notification timestamp if it is represented in common fields/text."""
    if not isinstance(notification, dict):
        text = str(notification)
        candidates = [text]
    else:
        candidates = []
        for key in ("timestamp", "date", "created_at", "notification_date", "time", "datetime"):
            if notification.get(key) is not None:
                candidates.append(str(notification[key]))
        candidates.append(text_of(notification))

    for candidate in candidates:
        iso_match = re.search(r"\d{4}-\d{2}-\d{2}(?:[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?",
                              candidate)
        if iso_match:
            value = iso_match.group(0).replace("Z", "+00:00")
            try:
                parsed = datetime.fromisoformat(value)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=IST)
                return parsed.astimezone(IST)
            except ValueError:
                pass

        dmy_match = re.search(r"\b(\d{2})[-/](\d{2})[-/](\d{4})(?:\s+(\d{2}):(\d{2})(?::(\d{2}))?)?\b",
                              candidate)
        if dmy_match:
            day, month, year = map(int, dmy_match.group(1, 2, 3))
            hour = int(dmy_match.group(4) or 0)
            minute = int(dmy_match.group(5) or 0)
            second = int(dmy_match.group(6) or 0)
            try:
                return datetime(year, month, day, hour, minute, second, tzinfo=IST)
            except ValueError:
                pass
    return None


def notification_in_requested_range(notification: Any, target_date: datetime.date,
                                   date_mode: str) -> bool:
    """Apply today, on-or-after-date, or exact-date filtering."""
    timestamp = notification_date(notification)
    if timestamp is None:
        return False
    if date_mode == "since":
        return timestamp.date() >= target_date
    if date_mode == "exact":
        return timestamp.date() == target_date
    return timestamp.date() == target_date


def notification_identity(notification: Any) -> str:
    if isinstance(notification, dict):
        identity = notification.get("id") or notification.get("notification_id")
        if identity is not None:
            return str(identity)
    return text_of(notification)


def notification_fingerprint(notification: Any) -> str:
    return json.dumps(notification, sort_keys=True, default=str) if isinstance(notification, dict) else str(notification)


def print_notification_updates(notifications: Iterable[Any], previous: Dict[str, str]) -> None:
    """Print new/updated notifications and remember their latest content."""
    for notification in notifications:
        identity = notification_identity(notification)
        fingerprint = notification_fingerprint(notification)
        previous_fingerprint = previous.get(identity)
        if previous_fingerprint is None:
            print(f"[NEW NOTIFICATION] {text_of(notification)}")
        elif previous_fingerprint != fingerprint:
            print(f"[UPDATED NOTIFICATION] {text_of(notification)}")
        previous[identity] = fingerprint


def parse_recommendation(notification: Any) -> Optional[Dict[str, Any]]:
    """Parse BUY/SELL, symbol, instrument and optional quantity/target/stop-loss text."""
    text = text_of(notification)
    upper = text.upper()
    action_match = re.search(r"\b(BUY|SELL|EXIT|ADJUST|MODIFY)\b", upper)
    if not action_match:
        return None
    action = action_match.group(1)
    allowed = read_allowed_symbols()
    symbol = None
    for candidate in sorted(allowed, key=len, reverse=True):
        if re.search(r"(?<![A-Z0-9])" + re.escape(candidate) + r"(?![A-Z0-9])", upper):
            symbol = candidate
            break
    if not symbol:
        return None
    qty_match = re.search(r"(?:QTY|QUANTITY|LOT)\s*[:=]?\s*(\d+)", upper)
    return {"action": action, "symbol": symbol, "instrument": "OPTIONS" if re.search(r"\b(CE|PE|CALL|PUT)\b", upper) else "STOCK", "quantity": int(qty_match.group(1)) if qty_match else None, "raw": text}


def is_new_notification(notification: Any, seen: set[str]) -> bool:
    """Deduplicate notification content, including updates for the same stable id."""
    if isinstance(notification, dict):
        stable_id = notification.get("id") or notification.get("notification_id")
        fingerprint = notification_fingerprint(notification)
        identity = f"{stable_id}|{fingerprint}" if stable_id is not None else fingerprint
    else:
        identity = str(notification)
    if identity in seen:
        return False
    seen.add(identity)
    return True


def handle_stock_list() -> set[str]:
    """Maintain and return the restricted tradeable stock universe."""
    symbols = read_allowed_symbols()
    print(f"[{datetime.now().isoformat()}] Allowed universe: {len(symbols)} symbols")
    return symbols


def handle_recommendations(reader: BreezeNotificationReader, notifications: Iterable[Any], seen: set[str]) -> List[Dict[str, Any]]:
    """Parse and filter new stock/options recommendations."""
    recommendations = []
    allowed = handle_stock_list()
    for notification in notifications:
        if not is_new_notification(notification, seen):
            continue
        parsed = parse_recommendation(notification)
        if parsed and parsed["symbol"] in allowed:
            recommendations.append(parsed)
    return recommendations


def available_quantity(reader: BreezeNotificationReader, recommendation: Dict[str, Any]) -> int:
    """Calculate a safe default quantity from available funds and notification quantity."""
    if recommendation.get("quantity"):
        return int(recommendation["quantity"])
    funds = reader.funds()
    # Conservative notional sizing: 1% of available funds, 1 quantity minimum.
    return max(1, int(funds * 0.01 / 100))


def handle_positions(reader: BreezeNotificationReader, recommendations: List[Dict[str, Any]]) -> None:
    """Print current Breeze positions and option/close notification suggestions."""
    positions = reader.positions()
    print(f"[{datetime.now().isoformat()}] Positions: {positions}")
    option_recommendations = [rec for rec in recommendations if rec["instrument"] == "OPTIONS"]
    close_option_recommendations = [rec for rec in option_recommendations
                                    if rec["action"] in ("SELL", "EXIT")]
    print(f"[OPTION SUGGESTIONS] {option_recommendations}")
    print(f"[CLOSE/EXIT OPTION SUGGESTIONS] {close_option_recommendations}")
    for recommendation in recommendations:
        action = recommendation["action"]
        if action in ("ADJUST", "MODIFY"):
            print("Position adjustment suggestion (not auto-executed; requires explicit rules):", recommendation)
        elif action in ("EXIT", "SELL"):
            print("SELL/EXIT suggestion:", recommendation)
        else:
            print("BUY suggestion:", recommendation)


def handle_buy_and_sell(reader: BreezeNotificationReader, recommendations: List[Dict[str, Any]],
                        now: Optional[datetime] = None) -> None:
    """Place or print BUY/SELL orders; execution is disabled unless DRY_RUN=false."""
    now = now or datetime.now(IST)
    for recommendation in recommendations:
        action = recommendation["action"]
        if action not in ("BUY", "SELL", "EXIT"):
            continue
        if action == "BUY" and (now.hour, now.minute) < BUY_START:
            print(f"[WAIT] BUY for {recommendation['symbol']} before 09:28 IST")
            continue
        quantity = available_quantity(reader, recommendation)
        breeze_action = "Sell" if action in ("SELL", "EXIT") else "Buy"
        order = {
            "stock_code": recommendation["symbol"],
            "exchange_code": "NSE",
            "product": "cash",
            "action": breeze_action,
            "order_type": "market",
            "quantity": quantity,
            "validity": "day",
        }
        if DRY_RUN:
            print(f"[DRY-RUN] {order}")
            continue
        place_order = getattr(reader.breeze, "place_order", None)
        if not place_order:
            print("Breeze SDK has no place_order method")
            continue
        try:
            print(place_order(**order))
        except Exception as exc:
            print(f"Order failed for {recommendation['symbol']}: {exc}")


def poll_once(reader: BreezeNotificationReader, seen: set[str], notification_state: Dict[str, str],
              target_date: datetime.date, date_mode: str) -> None:
    """Run one notification, position and order-processing cycle."""
    notifications = [notification for notification in reader.notifications()
                     if notification_in_requested_range(notification, target_date, date_mode)]
    print_notification_updates(notifications, notification_state)
    recommendations = handle_recommendations(reader, notifications, seen)
    handle_positions(reader, recommendations)
    handle_buy_and_sell(reader, recommendations)


def run_moving_average_channel_once(reader: BreezeNotificationReader,
                                    ema_period: int,
                                    atr_period: int,
                                    atr_multiple: float,
                                    last_actions: Dict[str, str],
                                    paper_trades: Optional[Dict[str, Dict[str, Any]]] = None) -> None:
    """Evaluate and optionally act on the Moving Average Channel for every symbol."""
    now = datetime.now(IST)
    paper_trades = paper_trades if paper_trades is not None else {}
    if TRADING_MODE == "PAPER":
        print(f"[{now.isoformat()}] PAPER mode active; NSE market-hours restriction bypassed")
    elif TRADING_MODE == "REAL" and not nse_market_is_open(now):
        print(f"[{now.isoformat()}] NSE market closed; no BUY/SELL evaluation (window 09:25-15:20 IST)")
        return
    elif TRADING_MODE not in ("PAPER", "REAL"):
        print(f"[{now.isoformat()}] Invalid TRADING_MODE={TRADING_MODE}; use PAPER or REAL")
        return
    for symbol in sorted(read_allowed_symbols()):
        try:
            candles = reader.candles(symbol)
            candle_count = len(candles)
            signal = moving_average_channel_signal(
                candles,
                ema_period=ema_period,
                atr_period=atr_period,
                atr_multiple=atr_multiple,
            )
        except Exception as exc:
            print(f"[{symbol}] ERROR: {exc}")
            continue

        close_display = even_whole_display(signal.get("close"))
        ema_display = even_whole_display(signal.get("ema"))
        upper_display = even_whole_display(signal.get("upper"))
        lower_display = even_whole_display(signal.get("lower"))
        atr_display = even_whole_display(signal.get("atr"))
        print(
            f"[{datetime.now(IST).isoformat()}] {symbol} "
            f"candles={candle_count} "
            f"action={signal['action']} "
            f"close={('N/A' if close_display is None else f'{close_display:.2f}')} "
            f"EMA={('N/A' if ema_display is None else f'{ema_display:.2f}')} "
            f"upper={('N/A' if upper_display is None else f'{upper_display:.2f}')} "
            f"lower={('N/A' if lower_display is None else f'{lower_display:.2f}')} "
            f"ATR={('N/A' if atr_display is None else f'{atr_display:.2f}')} "
            f"reason={signal.get('reason')}"
        )
        if signal.get("upper") is not None and signal.get("lower") is not None:
            buy_trigger = round_even_price(signal["upper"], "up")
            sell_trigger = round_even_price(signal["lower"], "up")
            print(
                f"[{symbol}] PLANNED RANGE: "
                f"BUY >= {buy_trigger:.2f} | SELL <= {sell_trigger:.2f} | "
                f"WAIT > {sell_trigger:.2f} and < {buy_trigger:.2f}"
            )
            print(
                f"[{symbol}] BEST BUY PRICE={buy_trigger:.2f} | "
                f"BEST SELL PRICE={sell_trigger:.2f}"
            )
            print(
                f"[{symbol}] TRIGGER: BUY when close >= {buy_trigger:.2f}; "
                f"SELL when close <= {sell_trigger:.2f}"
            )
            atr_value = signal.get("atr")
            if atr_value is not None:
                for planned_action, planned_entry in (("BUY", buy_trigger), ("SELL", sell_trigger)):
                    plan = target_and_stop(
                        planned_action,
                        planned_entry,
                        atr_value,
                        float(os.getenv("MAC_TARGET_ATR", "2.0")),
                        float(os.getenv("MAC_STOP_ATR", "1.0")),
                    )
                    print(
                        f"[{symbol}] {planned_action} PLAN: entry >= {planned_entry:.2f} "
                        if planned_action == "BUY"
                        else f"[{symbol}] {planned_action} PLAN: entry <= {planned_entry:.2f} "
                        + f"| target={plan['target']:.2f} | stop-loss={plan['stop']:.2f}"
                    )
        if candle_count == 0 and reader.last_market_error:
            print(f"[{symbol}] Historical-data detail: {reader.last_market_error}")

        action = signal["action"]
        if action not in ("BUY", "SELL") or last_actions.get(symbol) == action:
            continue
        quantity = max(1, int(os.getenv("MAC_TRADE_QUANTITY", "1")))
        atr_value = signal.get("atr")
        plan_entry = buy_trigger if action == "BUY" else sell_trigger
        plan = target_and_stop(
            action,
            plan_entry,
            atr_value or 0.0,
            float(os.getenv("MAC_TARGET_ATR", "2.0")),
            float(os.getenv("MAC_STOP_ATR", "1.0")),
        ) if atr_value is not None else None
        order = {
            "stock_code": symbol,
            "exchange_code": "NSE",
            "product": "cash",
            "action": "Buy" if action == "BUY" else "Sell",
            "order_type": "market",
            "quantity": quantity,
            "validity": "day",
        }
        if plan:
            order["stoploss"] = plan["stop"]
            print(
                f"[{symbol}] {action} RISK PLAN: entry={plan_entry:.2f} "
                f"target={plan['target']:.2f} stop-loss={plan['stop']:.2f}"
            )
        if TRADING_MODE == "PAPER":
            paper_target = f"{plan['target']:.2f}" if plan else "N/A"
            paper_stop = f"{plan['stop']:.2f}" if plan else "N/A"
            paper_trades[symbol] = {
                "action": action,
                "entry": plan_entry,
                "target": plan["target"] if plan else None,
                "stop_loss": plan["stop"] if plan else None,
                "quantity": quantity,
                "timestamp": now.isoformat(),
            }
            print(
                f"--------->>>Paper<<<---------- [PAPER-TRADE] "
                f"{symbol} {action} initiated "
                f"entry={plan_entry:.2f} quantity={quantity} "
                f"target={paper_target} stop-loss={paper_stop}"
            )
            last_actions[symbol] = action
            continue
        if DRY_RUN:
            print(f"[DRY-RUN] {symbol} {action}: {order}")
        else:
            place_order = getattr(reader.breeze, "place_order", None)
            if not place_order:
                print(f"[{symbol}] Breeze SDK has no place_order method")
                continue
            try:
                print(f"[ORDER] {symbol} {action}: {place_order(**order)}")
            except Exception as exc:
                print(f"[{symbol}] Order failed: {exc}")
                continue
        last_actions[symbol] = action


def main() -> None:
    """Run the intraday Moving Average Channel strategy every five minutes."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--ema-period", type=int, default=int(os.getenv("MAC_EMA_PERIOD", "20")))
    parser.add_argument("--atr-period", type=int, default=int(os.getenv("MAC_ATR_PERIOD", "14")))
    parser.add_argument("--atr-multiple", type=float, default=float(os.getenv("MAC_ATR_MULTIPLE", "1.5")))
    parser.add_argument("--once", action="store_true", help="Run one evaluation and exit")
    args = parser.parse_args()

    log_stream, stdout_tee, stderr_tee, _ = open_daily_log()
    try:
        reader = BreezeNotificationReader()
        last_actions: Dict[str, str] = {}
        paper_trades: Dict[str, Dict[str, Any]] = {}
        print(
            f"[{datetime.now(IST).isoformat()}] Moving Average Channel: "
            f"EMA={args.ema_period}, ATR={args.atr_period}, "
            f"band={args.atr_multiple}x ATR; polling every {POLL_SECONDS} seconds"
        )
        if TRADING_MODE == "PAPER":
            print("[MODE] PAPER (internal simulator; not visible in ICICI Direct)")
        else:
            print(f"[MODE] REAL {'DRY-RUN' if DRY_RUN else 'LIVE'}")
        while True:
            try:
                run_moving_average_channel_once(
                    reader, args.ema_period, args.atr_period, args.atr_multiple,
                    last_actions, paper_trades
                )
            except Exception as exc:
                print(f"Strategy poll failed: {exc}")
            if args.once:
                break
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        print("[STOP] Interrupted by user")
    except Exception as exc:
        print(f"[FATAL] {exc}")
    finally:
        sys.stdout = stdout_tee.console_stream
        sys.stderr = stderr_tee.console_stream
        log_stream.close()


if __name__ == "__main__":
    main()
