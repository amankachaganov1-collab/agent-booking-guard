# agent-booking-guard

One booking per traveler and journey, even when a travel agent (the AI kind) forgets it has already paid.

```
python demo.py
```

```
BEFORE  the answer is lost and the agent starts over
  trip_1: paid, but the agent never hears back
  trip_2: new search, new trip, paid
  Ana is charged for 2 seats on the same day

AFTER   the same story behind BookingGuard
  trip_1: paid, but the agent never hears back
  trip_2: stopped. Trip trip_1 already covers this traveler and journey: its payment reads 'succeeded'. Nothing was paid now.
  asked again later: booked as JNK-SIM001 on trip_1, no new payment
  Ana is charged for 1 seat
```

Python 3.12, standard library only. The demo runs on a local simulator: no API key, no network, no real booking.

## Why

I read [Jinko's public docs](https://docs.gojinko.com/guides/payment-outcomes) on 2026-12-26. Their payment retries are
well protected: the same trip, quote and key returns the first attempt and never charges twice. This project does not
claim otherwise.

The open case sits one level up. [Creating a trip is never idempotent](https://docs.gojinko.com/concepts/errors), by
design. If the answer is lost and the agent's context is gone, it searches again, opens a new trip, and every rule is
followed while the traveler gets two seats. The docs also show that 10% of flight bookings took longer than 30 minutes
to finish, which is a long time for an agent to keep its memory.

## How it works

1. `journey_key(travelers, segments)` names the intent: who travels, which route, which day.
2. The journey and a fresh `Idempotency-Key` go into SQLite **before** the payment leaves.
3. The same trip and quote always repeat the same key, so the server can answer with the first attempt.
4. Another trip for the same journey first reads the old one:

| The first trip reads | The guard |
| - | - |
| `completed`, `partial` | returns that booking, pays nothing |
| declined, failed, cancelled or expired | lets the new trip pay |
| anything else, including a value it does not know | stops, and names the trip to go back to |

```python
guard = BookingGuard("journeys.db", api)  # api: submit_payment() and read_trip(), see TravelApi
key = journey_key([("Ana", "Silva", "1990-04-12")], ["CDG-LIS 2027-01-15"])
guard.pay(journey=key, trip_id=trip_id, quote_id=quote_id, token=token)
```

## Limits

- The simulator is written from public docs. Nothing here was run against Jinko's API.
- One party is one journey. A traveler who appears in two different parties is not matched.
- Two trips on the same route and day on purpose need a different segment name, for example with a suffix.
- The database holds a hash of names, birth dates and segments, not the values. Such a hash can still be guessed, so
  treat the file as personal data.

## Tests

```
pip install pytest
python -m pytest
python break_it.py
```

30 tests: lost answers, requests that never arrived, declines, expired trips, eight workers at once.

`break_it.py` breaks the guard in 13 ways, one at a time, to see whether the tests notice. The first version of the
tests missed two of them: all 28 passed with either rule switched off. The two missing cases are now covered.

Unofficial. Not affiliated with Jinko. Built with an AI coding agent. MIT license.
