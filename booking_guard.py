"""One booking per traveler and journey, even when an agent forgets it has already paid.

Jinko's typed payment already makes a retry of the same trip and quote safe. This guard covers the
case next to it: the answer is lost, the agent starts over, and a *new* trip pays for the same
journey. The journey and its Idempotency-Key are written to SQLite before the payment leaves, and
the first trip is read before a second one may pay.
"""

from __future__ import annotations

import hashlib
import sqlite3
import unicodedata
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

_SCHEMA = """
CREATE TABLE IF NOT EXISTS journeys (
    journey       TEXT PRIMARY KEY,
    trip_id       TEXT NOT NULL,
    quote_id      TEXT NOT NULL,
    pay_key       TEXT,            -- NULL: the last attempt is over and nothing was booked
    dead_attempt  TEXT             -- the last attempt on this trip known to be over
)
"""

# Values documented at docs.gojinko.com (get-trip, submit-agent-payment, payment-outcomes), read 2026-12-26.
_BOOKED = frozenset({"completed", "partial"})
_NOT_BOOKED = frozenset({"failed", "cancelled"})
_DEAD_PAYMENT = frozenset({"declined", "failed", "expired", "cancelled", "refused"})


class JourneyHeld(RuntimeError):
    """Another trip for this journey may be paid. Nothing was paid by this call.

    `trip_id` and `quote_id` name that trip, so an agent that lost its memory can go back to it.
    """

    def __init__(self, trip_id: str, quote_id: str, why: str) -> None:
        super().__init__(f"Trip {trip_id} already covers this traveler and journey: {why}. Nothing was paid now.")
        self.trip_id = trip_id
        self.quote_id = quote_id


class TravelApi(Protocol):
    def submit_payment(self, trip_id: str, quote_id: str, token: str, idempotency_key: str) -> dict[str, Any]:
        """The PaymentAttemptOutcome of a typed submission. Raises when no answer arrived."""

    def read_trip(self, trip_id: str) -> dict[str, Any]:
        """The trip object: status, booking_state, booking_ref, payment_attempt."""


@dataclass(frozen=True)
class Result:
    trip_id: str
    booking_ref: str | None
    submitted: bool  # False: this call sent no payment, an earlier trip already holds the booking
    payment: dict[str, Any] | None = None


def journey_key(travelers: Iterable[tuple[str, str, str]], segments: Iterable[str]) -> str:
    """Who travels where and when. `travelers` are (first name, last name, birth date).

    Name a segment by route and date ("CDG-LIS 2027-01-15"), not by flight number: an agent that
    starts over often picks another flight for the same journey.
    """

    def clean(value: str) -> str:
        plain = unicodedata.normalize("NFKD", value)
        text = " ".join("".join(c for c in plain if not unicodedata.combining(c)).casefold().split())
        if not text:
            raise ValueError("Names, birth dates and segments must not be empty.")
        return text

    people = sorted("\x1f".join(clean(part) for part in person) for person in travelers)
    legs = [clean(segment) for segment in segments]
    if not people or not legs:
        raise ValueError("A journey needs at least one traveler and one segment.")
    return hashlib.sha256("\x1e".join([*people, "", *legs]).encode()).hexdigest()


class BookingGuard:
    def __init__(self, db_path: str | Path, api: TravelApi) -> None:
        self._db_path = str(db_path)
        self._api = api
        with self._connect() as conn:
            conn.execute(_SCHEMA)

    def pay(self, *, journey: str, trip_id: str, quote_id: str, token: str) -> Result:
        """Pay for a trip once per journey. After any failure, call it again with the same trip."""
        row = self._claim(journey, trip_id, quote_id)

        if row["pay_key"] is None:
            row = self._take_over(row, trip_id, quote_id)
        elif (row["trip_id"], row["quote_id"]) != (trip_id, quote_id):
            trip = self._api.read_trip(row["trip_id"])
            if trip.get("booking_state") in _BOOKED:
                return Result(row["trip_id"], trip.get("booking_ref"), submitted=False)
            self._refuse_unless_over(row, trip, same_trip=row["trip_id"] == trip_id)
            row = self._take_over(row, trip_id, quote_id)

        # Same trip and quote, same key: the server answers with the first attempt.
        # If this raises, the claim stays and the next call repeats the same key.
        payment = self._api.submit_payment(trip_id, quote_id, token, row["pay_key"])
        if self._payment_is_dead(payment):
            self._settle(row, payment.get("payment_attempt_id"))
        return Result(trip_id, payment.get("booking_ref"), submitted=True, payment=payment)

    # --- internals ---

    @staticmethod
    def _payment_is_dead(payment: dict[str, Any]) -> bool:
        return payment.get("terminal") is True and payment.get("outcome") in _DEAD_PAYMENT

    def _refuse_unless_over(self, row: sqlite3.Row, trip: dict[str, Any], *, same_trip: bool) -> None:
        payment = trip.get("payment_attempt") or {}
        if payment.get("payment_attempt_id") == row["dead_attempt"]:
            payment = {}  # an attempt we already closed says nothing about the current one

        if trip.get("status") == "expired" or trip.get("booking_state") in _NOT_BOOKED:
            return
        if payment and self._payment_is_dead(payment):
            return
        if payment:
            raise JourneyHeld(row["trip_id"], row["quote_id"], f"its payment reads '{payment.get('outcome')}'")
        if not same_trip:
            raise JourneyHeld(row["trip_id"], row["quote_id"], "a payment was sent and no result is known")
        # Same trip, fresh quote, no payment started: the server lets one payment own a trip.

    def _claim(self, journey: str, trip_id: str, quote_id: str) -> sqlite3.Row:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO journeys VALUES (?, ?, ?, ?, NULL)",
                (journey, trip_id, quote_id, uuid.uuid4().hex),
            )
            return conn.execute("SELECT * FROM journeys WHERE journey = ?", (journey,)).fetchone()

    def _take_over(self, old: sqlite3.Row, trip_id: str, quote_id: str) -> sqlite3.Row:
        with self._connect() as conn:
            changed = conn.execute(
                "UPDATE journeys SET trip_id = ?, quote_id = ?, pay_key = ?, "
                "dead_attempt = CASE WHEN trip_id = ? THEN dead_attempt END "
                "WHERE journey = ? AND trip_id = ? AND quote_id = ? AND pay_key IS ?",
                (trip_id, quote_id, uuid.uuid4().hex, trip_id)
                + (old["journey"], old["trip_id"], old["quote_id"], old["pay_key"]),
            ).rowcount
            row = conn.execute("SELECT * FROM journeys WHERE journey = ?", (old["journey"],)).fetchone()
        if not changed:
            raise JourneyHeld(row["trip_id"], row["quote_id"], "another worker has just started paying")
        return row

    def _settle(self, row: sqlite3.Row, attempt_id: str | None) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE journeys SET pay_key = NULL, dead_attempt = ? WHERE journey = ? AND pay_key = ?",
                (attempt_id, row["journey"], row["pay_key"]),
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()
