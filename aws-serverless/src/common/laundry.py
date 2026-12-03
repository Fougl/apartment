"""Laundry pickup forecasting (continuous inventory).

Sheets are tracked in circulation across the whole timeline from a fixed anchor
(the last PICKUP date - see store.get_laundry_anchor; NOT the delivery date) -
NOT reset to full each delivery. A guest checking in consumes a fresh set; at
checkout it becomes dirty; a pickup (after 16:00) takes the dirty batch and it
comes back as fresh RETURN_DAYS later. Checkouts on/before the anchor are
treated as already collected; checkouts after it are still dirty.

Scheduling rules (see simulate()):
  * pickup lands on a check-out day, >= RETURN_DAYS before its delivery;
  * delivery lands on the checkout of a 2+ night stay (a real turnover, so the
    linen is there for the cleaner) - the latest such on/before the shortage.

Per booking of N guests (N clamped to [1, MAX_GUESTS]):
    sheets       = ceil(N / 2)
    duvet covers = N
    big towels   = N
    small towels = N

Estimated forecast fills open future days with max-guest, shortest-stay
(Smoobu min_length_of_stay) hypothetical bookings - same-day turnover allowed.
Actual forecast uses real bookings only. Production only ever needs the NEXT
pickup (first on/after today); the loop just has to reach it.
"""
import math
import os
from datetime import timedelta

STOCK = {
    "sheets": int(os.environ.get("LAUNDRY_SHEETS", "9")),
    "duvets": int(os.environ.get("LAUNDRY_DUVETS", "18")),
    "big_towels": int(os.environ.get("LAUNDRY_BIG_TOWELS", "18")),
    "small_towels": int(os.environ.get("LAUNDRY_SMALL_TOWELS", "18")),
}
MAX_GUESTS = int(os.environ.get("LAUNDRY_MAX_GUESTS", "4"))
HORIZON_DAYS = int(os.environ.get("LAUNDRY_HORIZON_DAYS", "120"))
# Days the laundry lady needs to wash and return a batch (pickup -> delivery).
RETURN_DAYS = int(os.environ.get("LAUNDRY_RETURN_DAYS", "2"))


def consumption(guests):
    g = max(1, min(int(guests), MAX_GUESTS))
    return {
        "sheets": math.ceil(g / 2),
        "duvets": g,
        "big_towels": g,
        "small_towels": g,
    }


def _enumerate_checkins(last_pickup, bookings, rates, today=None, worst_case=True):
    """List (arrival, departure, guests, is_real) from last_pickup forward.

    worst_case=True fills open future days with max-guest, shortest-stay
    hypothetical bookings; worst_case=False leaves them empty (actual bookings
    only).
    """
    horizon = last_pickup + timedelta(days=HORIZON_DAYS)
    real = sorted(
        (b for b in bookings if b["departure"] > last_pickup),
        key=lambda b: b["arrival"],
    )
    out = []
    cursor = last_pickup
    ri = 0
    while cursor < horizon:
        while ri < len(real) and real[ri]["departure"] <= cursor:
            ri += 1
        if ri < len(real) and real[ri]["arrival"] <= cursor < real[ri]["departure"]:
            b = real[ri]
            out.append((max(b["arrival"], last_pickup), b["departure"], b["guests"], True))
            cursor = b["departure"]
            ri += 1
            continue
        next_arrival = real[ri]["arrival"] if ri < len(real) else horizon
        # Past vacant day stayed empty -> no consumption, skip.
        if today is not None and cursor < today:
            cursor = min(next_arrival, today)
            continue
        # Future vacant day: skip entirely unless we're modelling worst case.
        if not worst_case:
            cursor = next_arrival
            continue
        # Worst case: a max-guest booking can start on any open day, including a
        # check-out day (same-day turnover). Shortest allowed stay = min_stay.
        min_stay = rates.get(cursor, 2) or 2
        dep = cursor + timedelta(days=max(1, min_stay))
        if dep > next_arrival:
            dep = next_arrival
        out.append((cursor, dep, MAX_GUESTS, False))
        cursor = dep
    return out


def simulate(anchor, bookings, rates, today, worst_case):
    """Continuous-inventory forecast.

    Tracks sheets in circulation across the whole timeline from a fixed anchor
    (the last pickup date - checkouts on/before it are already collected): a
    check-in consumes a fresh set, a checkout makes it dirty, a pickup returns
    that batch as fresh RETURN_DAYS later. Pickups are scheduled as late as possible on check-out days so the
    washed batch is back before the stock runs short. Returns the next pickup
    on/after ``today``.

    worst_case=True fills open FUTURE days with max-guest, shortest-stay
    hypothetical bookings (Smoobu min_length_of_stay); False uses real bookings
    only. Past empty days are always treated as empty.

    {"pickup": date|None, "delivery": date|None, "dirty": {item: count}}
    """
    empty = {"pickup": None, "delivery": None, "dirty": {k: 0 for k in STOCK}}
    checkins = [
        {"arr": arr, "dep": dep, "guests": g}
        for arr, dep, g, _is_real in _enumerate_checkins(anchor, bookings, rates, today, worst_case)
    ]
    if not checkins:
        return empty

    horizon = today + timedelta(days=HORIZON_DAYS)
    deliveries = {}          # date -> {item: amount returned that morning}
    picked = [False] * len(checkins)
    pickups = []

    for _ in range(200):
        # Simulate fresh stock forward with the pickups scheduled so far.
        fresh = {k: STOCK[k] for k in STOCK}
        events = [(c["arr"], 1, i) for i, c in enumerate(checkins) if c["arr"] <= horizon]
        events += [(d, 0, amt) for d, amt in deliveries.items()]
        events.sort(key=lambda e: (e[0], e[1]))  # deliveries (0, morning) before check-ins (1)

        shortage_i = None
        for _d, kind, payload in events:
            if kind == 0:
                for k in STOCK:
                    fresh[k] += payload[k]
            else:
                need = consumption(checkins[payload]["guests"])
                if any(fresh[k] < need[k] for k in STOCK):
                    shortage_i = payload
                    break
                for k in STOCK:
                    fresh[k] -= need[k]

        if shortage_i is None:
            break

        shortage = checkins[shortage_i]["arr"]
        # Delivery must land on a real turnover: the latest check-out of a 2+
        # night stay on/before the shortage (a 1-night stay isn't eligible).
        eligible = [c["dep"] for c in checkins
                    if (c["dep"] - c["arr"]).days >= 2 and c["dep"] <= shortage]
        delivery = max(eligible) if eligible else shortage
        # Pickup is a check-out day at least RETURN_DAYS before the delivery.
        deadline = delivery - timedelta(days=RETURN_DAYS)
        candidates = [checkins[i]["dep"] for i in range(len(checkins))
                      if not picked[i] and checkins[i]["dep"] <= deadline]
        if not candidates:
            break  # cannot resolve in time - stop scheduling
        pickup_day = max(candidates)

        dirty = {k: 0 for k in STOCK}
        for i in range(len(checkins)):
            if not picked[i] and checkins[i]["dep"] <= pickup_day:
                c = consumption(checkins[i]["guests"])
                for k in STOCK:
                    dirty[k] += c[k]
                picked[i] = True

        # Linen is brought back on the delivery (turnover) day.
        deliveries.setdefault(delivery, {k: 0 for k in STOCK})
        for k in STOCK:
            deliveries[delivery][k] += dirty[k]
        pickups.append({"pickup": pickup_day, "delivery": delivery, "dirty": dirty})

    for p in sorted(pickups, key=lambda x: x["pickup"]):
        if p["pickup"] >= today:
            return p
    return empty
