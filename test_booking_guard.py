from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path

import pytest

from booking_guard import BookingGuard, JourneyHeld, journey_key
from fake_jinko import AnswerLost, ApiRefused, FakeJinko, LocalClient

ANA = ("Ana", "Silva", "1990-04-12")
JOURNEY = journey_key([ANA], ["CDG-LIS 2027-01-15"])


@pytest.fixture
def jinko():
    with FakeJinko() as fake:
        yield fake


@pytest.fixture
def api(jinko):
    return LocalClient(jinko.url)


@pytest.fixture
def guard(tmp_path, api):
    return BookingGuard(tmp_path / "journeys.db", api)


def pay(guard, trip, token="tok_1", journey=JOURNEY):
    return guard.pay(journey=journey, trip_id=trip[0], quote_id=trip[1], token=token)


# --- the simulator keeps the documented rules, otherwise the tests below prove nothing ---


def test_simulator_without_guard_books_twice(jinko, api):
    for n in range(2):
        api.submit_payment(*api.new_trip("CDG-LIS"), "tok", f"key-{n}")
    assert len(jinko.charges) == 2


def test_simulator_replays_the_same_key_even_with_another_token(jinko, api):
    trip = api.new_trip("CDG-LIS")
    assert api.submit_payment(*trip, "tok_1", "k") == api.submit_payment(*trip, "tok_2", "k")
    assert len(jinko.charges) == 1


def test_simulator_refuses_a_key_reused_for_another_trip(api):
    api.submit_payment(*api.new_trip("CDG-LIS"), "tok", "k")
    with pytest.raises(ApiRefused, match="IDEMPOTENCY_KEY_REUSED"):
        api.submit_payment(*api.new_trip("CDG-LIS"), "tok", "k")


# --- the guard ---


def test_normal_payment(jinko, guard, api):
    result = pay(guard, api.new_trip("CDG-LIS"))
    assert result.submitted and result.booking_ref == "JNK-SIM001"
    assert len(jinko.charges) == 1


def test_retry_after_a_lost_answer_charges_once(jinko, guard, api):
    trip = api.new_trip("CDG-LIS")
    jinko.fail_next("lost_answer")
    with pytest.raises(AnswerLost):
        pay(guard, trip)
    assert pay(guard, trip, token="tok_new").booking_ref == "JNK-SIM001"
    assert len(jinko.charges) == 1


def test_new_trip_after_a_lost_answer_returns_the_first_booking(jinko, guard, api):
    first = api.new_trip("CDG-LIS morning")
    jinko.fail_next("lost_answer")
    with pytest.raises(AnswerLost):
        pay(guard, first)
    result = pay(guard, api.new_trip("CDG-LIS noon"))
    assert (result.trip_id, result.booking_ref, result.submitted) == (first[0], "JNK-SIM001", False)
    assert len(jinko.charges) == 1


def test_new_trip_waits_while_the_first_is_still_booking(jinko, guard, api):
    first = api.new_trip("CDG-LIS morning")
    jinko.fail_next("slow_booking")
    pay(guard, first)
    with pytest.raises(JourneyHeld) as held:
        pay(guard, api.new_trip("CDG-LIS noon"))
    assert (held.value.trip_id, held.value.quote_id) == first
    assert len(jinko.charges) == 1


@pytest.mark.parametrize("state", ["awaiting_payment", "processing", "needs_review", "a_value_added_next_year"])
def test_every_state_that_is_not_final_holds_the_journey(jinko, guard, api, state):
    first = api.new_trip("CDG-LIS morning")
    pay(guard, first)
    jinko.finish_booking(first[0], state)
    with pytest.raises(JourneyHeld):
        pay(guard, api.new_trip("CDG-LIS noon"))
    assert len(jinko.charges) == 1


def test_a_request_that_never_arrived_can_be_finished_on_the_same_trip(jinko, guard, api):
    first = api.new_trip("CDG-LIS morning")
    jinko.fail_next("never_arrived")
    with pytest.raises(AnswerLost):
        pay(guard, first)
    with pytest.raises(JourneyHeld) as held:
        pay(guard, api.new_trip("CDG-LIS noon"))
    assert pay(guard, (held.value.trip_id, held.value.quote_id)).submitted
    assert [c["trip_id"] for c in jinko.charges] == [first[0]]


def test_an_expired_first_trip_frees_the_journey(jinko, guard, api):
    first = api.new_trip("CDG-LIS morning")
    jinko.fail_next("never_arrived")
    with pytest.raises(AnswerLost):
        pay(guard, first)
    jinko.trips[first[0]]["status"] = "expired"
    second = api.new_trip("CDG-LIS noon")
    assert pay(guard, second).trip_id == second[0]


@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_a_failed_or_cancelled_booking_frees_the_journey(jinko, guard, api, state):
    first = api.new_trip("CDG-LIS morning")
    pay(guard, first)
    jinko.finish_booking(first[0], state)
    second = api.new_trip("CDG-LIS noon")
    assert pay(guard, second).trip_id == second[0]


def test_a_declined_card_gets_a_new_key_on_the_same_quote(jinko, guard, api):
    trip = api.new_trip("CDG-LIS")
    jinko.fail_next("declined")
    assert pay(guard, trip).payment["outcome"] == "declined"
    assert pay(guard, trip, token="tok_2").payment["outcome"] == "succeeded"
    assert len(jinko.charges) == 1


def test_a_decline_seen_only_on_the_trip_read_frees_the_journey(jinko, guard, api):
    first = api.new_trip("CDG-LIS morning")
    jinko.fail_next("declined")
    pay_key_lost = BookingGuard(guard._db_path, api)
    pay_key_lost._settle = lambda *args: None  # the process died before it could note the decline
    pay(pay_key_lost, first)
    second = api.new_trip("CDG-LIS noon")
    assert pay(guard, second).trip_id == second[0]


def test_an_old_decline_does_not_free_a_newer_payment_in_flight(jinko, guard, api):
    """Attempt 1 was declined, attempt 2 is on its way, and the trip read still shows attempt 1."""
    first = api.new_trip("CDG-LIS morning")
    jinko.fail_next("declined", "never_arrived")
    pay(guard, first)
    with pytest.raises(AnswerLost):
        pay(guard, first, token="tok_2")
    with pytest.raises(JourneyHeld):
        pay(guard, api.new_trip("CDG-LIS noon"))
    assert jinko.charges == []


def test_a_fresh_quote_on_the_same_trip_can_be_paid(jinko, guard, api):
    trip_id, old_quote = api.new_trip("CDG-LIS")
    jinko.fail_next("never_arrived")
    with pytest.raises(AnswerLost):
        pay(guard, (trip_id, old_quote))
    new_quote = api.checkout(trip_id)
    assert pay(guard, (trip_id, new_quote)).submitted
    assert [c["quote_id"] for c in jinko.charges] == [new_quote]


def test_a_fresh_quote_waits_while_a_payment_on_the_same_trip_is_open(jinko, guard, api):
    trip_id, quote_id = api.new_trip("CDG-LIS")
    jinko.fail_next("slow_booking")
    pay(guard, (trip_id, quote_id))
    with pytest.raises(JourneyHeld, match="succeeded"):
        pay(guard, (trip_id, api.checkout(trip_id)))
    assert len(jinko.charges) == 1


def test_two_workers_cannot_both_retry_a_declined_card(jinko, guard, api):
    trip = api.new_trip("CDG-LIS")
    jinko.fail_next("declined")
    pay(guard, trip)
    stale = guard._claim(JOURNEY, *trip)  # worker B reads the closed attempt...
    pay(guard, trip, token="tok_2")  # ...worker A pays with a new key...
    with pytest.raises(JourneyHeld, match="another worker"):
        guard._take_over(stale, *trip)  # ...so B may not mint a third one
    assert len(jinko.charges) == 1


def test_eight_workers_with_eight_trips_charge_once(jinko, tmp_path, api):
    trips = [api.new_trip(f"CDG-LIS option {n}") for n in range(8)]
    BookingGuard(tmp_path / "journeys.db", api)
    start = threading.Barrier(8)

    def work(trip):
        worker = BookingGuard(tmp_path / "journeys.db", api)
        start.wait()
        try:
            pay(worker, trip)
        except JourneyHeld:
            pass

    threads = [threading.Thread(target=work, args=(trip,)) for trip in trips]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(jinko.charges) == 1


def test_only_one_worker_takes_over_a_dead_attempt(jinko, tmp_path, guard, api):
    first = api.new_trip("CDG-LIS morning")
    pay(guard, first)
    jinko.finish_booking(first[0], "failed")
    slow, fast = api.new_trip("CDG-LIS noon"), api.new_trip("CDG-LIS evening")

    class ReadsThenPauses(LocalClient):
        def read_trip(self, trip_id):
            trip = super().read_trip(trip_id)
            pay(guard, fast)  # the other worker wins while this one is between read and write
            return trip

    late = BookingGuard(tmp_path / "journeys.db", ReadsThenPauses(jinko.url))
    with pytest.raises(JourneyHeld, match="another worker"):
        pay(late, slow)
    assert [c["trip_id"] for c in jinko.charges] == [first[0], fast[0]]


def test_other_people_and_other_dates_are_not_blocked(jinko, guard, api):
    pay(guard, api.new_trip("CDG-LIS"))
    pay(guard, api.new_trip("CDG-LIS"), journey=journey_key([("Bo", "Silva", "1990-04-12")], ["CDG-LIS 2027-01-15"]))
    pay(guard, api.new_trip("CDG-LIS"), journey=journey_key([ANA], ["CDG-LIS 2027-01-16"]))
    assert len(jinko.charges) == 3


def test_journey_key_ignores_spelling_noise_and_order_of_travelers():
    jose = ("José", "Núñez", "1988-01-02")
    same = journey_key([(" jose ", "NUNEZ", "1988-01-02"), ANA], ["cdg-lis  2027-01-15"])
    assert journey_key([ANA, jose], ["CDG-LIS 2027-01-15"]) == same


def test_journey_key_keeps_the_order_of_segments():
    legs = ["CDG-LIS 2027-01-15", "LIS-CDG 2027-01-15"]
    assert journey_key([ANA], legs) != journey_key([ANA], legs[::-1])


@pytest.mark.parametrize(
    ("travelers", "segments"), [([], ["CDG-LIS"]), ([ANA], []), ([("Ana", " ", "1990-04-12")], ["CDG-LIS"])]
)
def test_journey_key_refuses_blanks(travelers, segments):
    with pytest.raises(ValueError):
        journey_key(travelers, segments)


def test_demo_runs():
    done = subprocess.run(
        [sys.executable, "demo.py"], cwd=Path(__file__).parent, capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
