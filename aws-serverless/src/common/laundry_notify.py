"""When the laundry service hears about a pickup (pure logic, no AWS).

The owner gets every forecast change by email. The laundry service is told a
pickup only once it is within WINDOW_DAYS, so a forecast that keeps shifting
weeks ahead does not reach her each time (owner, 2026-12-03). The rules work on
the forecast she is shown (estimated, else actual - the same one the SMS
prints) and on what she was last told:
  * "tell"   - a pickup within the window that she has not been told yet (a new
               date, or a changed pickup or delivery date);
  * "moved"  - a date she was told is still ahead, but the forecast now puts the
               pickup beyond the window (or needs none): she is told it is off,
               and hears the new date once that comes within the window;
  * "remind" - the pickup day itself, once.
Nothing goes out between DAY_TO_HOUR and DAY_FROM_HOUR Berlin; the morning run
sends what was held back.

What she was last told is stored apart from the owner's dedup, and changes only
when a message to her really goes out: a skipped far-ahead forecast is sent
later, never lost.
"""
from datetime import date, timedelta
from typing import NamedTuple, Optional

WINDOW_DAYS = 7
DAY_FROM_HOUR = 8    # first Berlin hour a message may go to the laundry service
DAY_TO_HOUR = 21     # from this hour on, wait for the next morning run

NONE_KEY = "none"


class Decision(NamedTuple):
    action: str              # "tell" | "moved" | "remind"
    key: str                 # what she will have been told after this message
    reminded: Optional[str]  # ISO day of the pickup-day reminder, if it is today


def shown(est: dict, act: dict) -> dict:
    """The forecast the laundry service is shown: estimated, else actual."""
    return est if est["pickup"] else act


def key(forecast: dict) -> str:
    """What she sees of a forecast, as stored: 'pickup|delivery' or 'none'."""
    if not forecast["pickup"]:
        return NONE_KEY
    return f"{forecast['pickup'].isoformat()}|{forecast['delivery'].isoformat()}"


def told_pickup(told_key: Optional[str]) -> Optional[date]:
    """The pickup date she was last told, or None if she has none."""
    if not told_key or told_key == NONE_KEY:
        return None
    return date.fromisoformat(told_key.split("|")[0])


def decide(forecast: dict, told_key: Optional[str], reminded: Optional[str],
           today: date, hour: int) -> Optional[Decision]:
    """What to send the laundry service now, or None for nothing."""
    if not DAY_FROM_HOUR <= hour < DAY_TO_HOUR:
        return None
    pickup = forecast["pickup"]
    current = key(forecast)
    near = pickup is not None and pickup - today <= timedelta(days=WINDOW_DAYS)
    is_today = pickup == today
    if near and current != told_key:
        return Decision("tell", current, today.isoformat() if is_today else None)
    had = told_pickup(told_key)
    # Only the pickup counts here: a delivery change on a pickup still more
    # than a week away is sent by "tell" once the pickup is within the week.
    if not near and had is not None and had >= today and pickup != had:
        return Decision("moved", NONE_KEY, None)
    if near and is_today and reminded != today.isoformat():
        return Decision("remind", current, today.isoformat())
    return None
