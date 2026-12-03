"""Time helpers shared across handlers (all the Berlin/GMT logic)."""
from datetime import datetime, timedelta

import pytz

BERLIN = pytz.timezone("Europe/Berlin")
GMT = pytz.timezone("GMT")


def berlin_now():
    return datetime.now(BERLIN)


def today_berlin():
    return berlin_now().date()


def previous_month(day):
    """(year, month) of the month before the one `day` is in."""
    if day.month == 1:
        return day.year - 1, 12
    return day.year, day.month - 1


def parse_date(d):
    """'YYYY-MM-DD' (optionally with time suffix) -> date."""
    return datetime.strptime(d[:10], "%Y-%m-%d").date()


def nuki_window(arrival_str, departure_str):
    """Mirror the original PIN window: arrival 11:00 Berlin, departure 12:00
    Berlin, both returned as GMT ISO strings with a trailing Z."""
    arrival = BERLIN.localize(datetime.strptime(arrival_str, "%Y-%m-%d")) + timedelta(hours=11)
    departure = BERLIN.localize(datetime.strptime(departure_str, "%Y-%m-%d")) + timedelta(hours=12)
    return _to_gmt_z(arrival), _to_gmt_z(departure), arrival, departure


def _to_gmt_z(dt):
    return dt.astimezone(GMT).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def needs_provisioning(arrival_str, departure_str, days):
    """True while a stay still needs its PIN: from ``days`` before arrival
    until the PIN's own expiry (departure 12:00 Berlin).

    Deliberately open-ended at the tail: a guest who is ALREADY
    in the apartment must stay eligible, or a PIN lost mid-stay can never be
    healed. That gap is what turned the 2026-08-27 bad-sync purge into a
    lockout - the guest's arrival was two days past, so every hourly run
    skipped him for the rest of his stay. The upper bound is exactly the
    moment provisioning's _cleanup() deletes the code, so eligibility and
    expiry meet without either a gap or churn on a departed guest."""
    if parse_date(arrival_str) > today_berlin() + timedelta(days=days):
        return False
    _, _, _, pin_expiry = nuki_window(arrival_str, departure_str)
    return berlin_now() < pin_expiry
