"""When the laundry service hears about a pickup (common/laundry_notify.py).

Run from aws-serverless/:  python -m unittest discover -s tests
"""
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from common import laundry_notify as ln  # noqa: E402

TODAY = date(2026, 11, 12)


def fc(pickup, delivery=None):
    """A forecast with a pickup N days from TODAY (None = no pickup needed)."""
    if pickup is None:
        return {"pickup": None, "delivery": None}
    p = TODAY + timedelta(days=pickup)
    d = p + timedelta(days=delivery if delivery is not None else 3)
    return {"pickup": p, "delivery": d}


def run(forecast, told=None, reminded=None, hour=9, today=TODAY):
    return ln.decide(forecast, told, reminded, today, hour)


class FarAhead(unittest.TestCase):
    def test_pickup_more_than_a_week_ahead_is_not_sent(self):
        self.assertIsNone(run(fc(8)))
        self.assertIsNone(run(fc(40)))

    def test_pickup_exactly_a_week_ahead_is_sent(self):
        d = run(fc(7))
        self.assertEqual(d.action, "tell")
        self.assertEqual(d.key, ln.key(fc(7)))

    def test_no_pickup_needed_and_nothing_told_sends_nothing(self):
        self.assertIsNone(run(fc(None)))


class SkippedIsNotLost(unittest.TestCase):
    def test_far_pickup_is_sent_the_day_it_comes_within_a_week(self):
        far = fc(9)
        self.assertIsNone(run(far))  # day 0: 9 days out, she hears nothing
        later = TODAY + timedelta(days=2)  # same pickup, now 7 days out
        d = run(far, today=later)
        self.assertEqual(d.action, "tell")


class Changes(unittest.TestCase):
    def test_same_date_she_was_told_is_not_resent(self):
        self.assertIsNone(run(fc(5), told=ln.key(fc(5))))

    def test_changed_pickup_within_the_week_is_sent(self):
        d = run(fc(4), told=ln.key(fc(5)))
        self.assertEqual(d.action, "tell")

    def test_changed_delivery_only_is_sent(self):
        d = run(fc(5, delivery=4), told=ln.key(fc(5, delivery=3)))
        self.assertEqual(d.action, "tell")

    def test_date_she_has_moving_beyond_the_week_tells_her_it_moved(self):
        d = run(fc(12), told=ln.key(fc(5)))
        self.assertEqual((d.action, d.key, d.reminded), ("moved", ln.NONE_KEY, None))

    def test_date_she_has_no_longer_needed_tells_her_it_moved(self):
        self.assertEqual(run(fc(None), told=ln.key(fc(5))).action, "moved")

    def test_far_pickup_she_has_with_new_delivery_waits_for_the_week(self):
        # Pickup unchanged 9 days out, only the delivery moved: not "moved".
        told = ln.key(fc(9, delivery=3))
        self.assertIsNone(run(fc(9, delivery=4), told=told))
        later = TODAY + timedelta(days=2)
        self.assertEqual(run(fc(9, delivery=4), told=told, today=later).action, "tell")

    def test_pickup_already_past_moving_on_is_not_a_move(self):
        # She was told yesterday's pickup; the next one is far: nothing to say.
        self.assertIsNone(run(fc(12), told=ln.key(fc(-1))))

    def test_after_a_move_the_new_date_comes_a_week_ahead(self):
        self.assertIsNone(run(fc(12), told=ln.NONE_KEY))
        self.assertEqual(run(fc(6), told=ln.NONE_KEY).action, "tell")


class PickupDay(unittest.TestCase):
    def test_reminder_once_on_the_day(self):
        told = ln.key(fc(0))
        d = run(fc(0), told=told)
        self.assertEqual((d.action, d.reminded), ("remind", TODAY.isoformat()))
        self.assertIsNone(run(fc(0), told=told, reminded=TODAY.isoformat()))

    def test_first_news_on_the_day_itself_counts_as_the_reminder(self):
        d = run(fc(0))
        self.assertEqual((d.action, d.reminded), ("tell", TODAY.isoformat()))


class Night(unittest.TestCase):
    def test_nothing_at_night_then_sent_in_the_morning(self):
        for hour in (0, 3, 7, 21, 23):
            self.assertIsNone(run(fc(3), hour=hour), hour)
        self.assertEqual(run(fc(3), hour=8).action, "tell")
        self.assertEqual(run(fc(3), hour=20).action, "tell")


class Shown(unittest.TestCase):
    def test_estimated_is_shown_else_actual(self):
        est, act = fc(10), fc(3)
        self.assertIs(ln.shown(est, act), est)
        self.assertIs(ln.shown(fc(None), act), act)


if __name__ == "__main__":
    unittest.main()
