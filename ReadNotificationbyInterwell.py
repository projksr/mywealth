"""Poll Interwell/Breeze notifications and execute allowed NIFTY/BANKNIFTY trades.

This is a trading automation skeleton.  Set DRY_RUN=false only after verifying
Breeze SDK/API behaviour and the broker/risk controls for your account.
"""

import argparse
import json
import os
import re
import time
from datetime import datetime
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
IST = ZoneInfo("Asia/Kolkata")
BUY_START = (9, 28)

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
    """Read notifications and account data through the Breeze SDK."""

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


def main() -> None:
    """Run the 5-minute polling loop."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", help="Notifications on or after this YYYY-MM-DD date")
    parser.add_argument("--exact-date", help="Notifications for exactly this DD-MM-YYYY date")
    args = parser.parse_args()

    if args.date and args.exact_date:
        parser.error("Use only one of --date or --exact-date")

    date_mode = "today"
    if args.date:
        try:
            target_date = datetime.strptime(args.date, "%Y-%m-%d").date()
        except ValueError as exc:
            parser.error(f"--date must be YYYY-MM-DD: {exc}")
        date_mode = "since"
    elif args.exact_date:
        try:
            target_date = datetime.strptime(args.exact_date, "%d-%m-%Y").date()
        except ValueError as exc:
            parser.error(f"--exact-date must be DD-MM-YYYY: {exc}")
        date_mode = "exact"
    else:
        target_date = datetime.now(IST).date()

    reader = BreezeNotificationReader()
    seen: set[str] = set()
    notification_state: Dict[str, str] = {}
    date_description = {"since": "on or after " + str(target_date),
                        "exact": "exactly " + target_date.strftime("%d-%m-%Y"),
                        "today": "today " + str(target_date)}[date_mode]
    print(f"[{datetime.now(IST).isoformat()}] Notification date filter: {date_description}")
    print(f"Polling every {POLL_SECONDS} seconds; BUYs start at 09:28 IST")
    while True:
        try:
            poll_once(reader, seen, notification_state, target_date, date_mode)
        except Exception as exc:
            print(f"Poll failed: {exc}")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
