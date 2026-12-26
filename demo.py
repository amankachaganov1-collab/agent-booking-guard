"""Before and after on a local simulator. No install, no API key, no real booking: python demo.py"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from booking_guard import BookingGuard, JourneyHeld, journey_key
from fake_jinko import AnswerLost, FakeJinko, LocalClient

ANA = ("Ana", "Silva", "1990-04-12")
JOURNEY = journey_key([ANA], ["CDG-LIS 2027-01-15"])


def before() -> int:
    """Every single payment follows the docs. The agent just starts over with a new trip."""
    print("BEFORE  the answer is lost and the agent starts over")
    with FakeJinko() as jinko:
        api = LocalClient(jinko.url)
        trip_id, quote_id = api.new_trip("CDG-LIS 2027-01-15, morning flight")
        jinko.fail_next("lost_answer")
        try:
            api.submit_payment(trip_id, quote_id, "tok_1", "key-1")
        except AnswerLost:
            print(f"  {trip_id}: paid, but the agent never hears back")
        trip_id, quote_id = api.new_trip("CDG-LIS 2027-01-15, noon flight")
        api.submit_payment(trip_id, quote_id, "tok_2", "key-2")
        print(f"  {trip_id}: new search, new trip, paid")
        print(f"  Ana is charged for {len(jinko.charges)} seats on the same day\n")
        return len(jinko.charges)


def after(folder: Path) -> int:
    print("AFTER   the same story behind BookingGuard")
    with FakeJinko() as jinko:
        api = LocalClient(jinko.url)
        trip_id, quote_id = api.new_trip("CDG-LIS 2027-01-15, morning flight")
        jinko.fail_next("lost_answer")
        try:
            BookingGuard(folder / "journeys.db", api).pay(
                journey=JOURNEY, trip_id=trip_id, quote_id=quote_id, token="tok_1"
            )
        except AnswerLost:
            print(f"  {trip_id}: paid, but the agent never hears back")
        jinko.finish_booking(trip_id, "processing")

        # A new process: the agent remembers nothing, only the database file survived.
        guard = BookingGuard(folder / "journeys.db", api)
        trip_id, quote_id = api.new_trip("CDG-LIS 2027-01-15, noon flight")
        second = {"journey": JOURNEY, "trip_id": trip_id, "quote_id": quote_id, "token": "tok_2"}
        try:
            guard.pay(**second)
        except JourneyHeld as exc:
            print(f"  {trip_id}: stopped. {exc}")
            jinko.finish_booking(exc.trip_id)
        result = guard.pay(**second)
        print(f"  asked again later: booked as {result.booking_ref} on {result.trip_id}, no new payment")
        print(f"  Ana is charged for {len(jinko.charges)} seat")
        return len(jinko.charges)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        ok = before() == 2 and after(Path(tmp)) == 1
    sys.exit(0 if ok else 1)
