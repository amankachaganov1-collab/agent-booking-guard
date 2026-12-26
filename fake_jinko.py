"""A local stand-in for the trip and payment calls of Jinko's API, plus a tiny HTTP client for it.

Written from the public docs (docs.gojinko.com, read 2026-12-26). It never contacts Jinko, a card
network or an airline. The rules it copies:
  * creating a trip is never idempotent: two calls make two trips;
  * the same Idempotency-Key for the same trip and quote answers with the first attempt;
  * the same key for another trip or quote is refused with 409 IDEMPOTENCY_KEY_REUSED;
  * one payment owns a trip: a second open one is refused with 409 TRIP_OWNED_BY_OTHER_PAYMENT;
  * the older body without quote_id ignores the key.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

FAULTS = {"ok", "lost_answer", "never_arrived", "declined", "slow_booking"}


class FakeJinko:
    """`charges` is the ground truth: every payment that really went through."""

    def __init__(self) -> None:
        self.charges: list[dict[str, Any]] = []
        self.trips: dict[str, dict[str, Any]] = {}
        self._by_key: dict[str, dict[str, Any]] = {}
        self._faults: deque[str] = deque()
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                fake._post(self, json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

            def do_GET(self) -> None:
                trip = fake.trips.get(self.path.removeprefix("/v1/trip/"))
                if trip is None:
                    fake._reply(self, 404, {"error": {"code": "NOT_FOUND"}})
                else:
                    fake._reply(self, 200, {k: v for k, v in trip.items() if k != "quotes"})

            def log_message(self, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    def __enter__(self) -> FakeJinko:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    def fail_next(self, *faults: str) -> None:
        if unknown := set(faults) - FAULTS:
            raise ValueError(f"Unknown faults: {sorted(unknown)}")
        self._faults.extend(faults)

    def finish_booking(self, trip_id: str, state: str = "completed") -> None:
        self.trips[trip_id]["booking_state"] = state

    def _post(self, handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        with self._lock:
            if handler.path == "/v1/trip":
                trip_id = f"trip_{len(self.trips) + 1}"
                self.trips[trip_id] = {"trip_id": trip_id, "status": "draft", "item": body.get("item"), "quotes": []}
                return self._reply(handler, 200, {"trip_id": trip_id})
            if handler.path == "/v1/checkout":
                trip = self.trips[body["trip_id"]]
                quote_id = str(2_097_152 + sum(len(t["quotes"]) for t in self.trips.values()))
                trip["quotes"].append(quote_id)
                return self._reply(handler, 200, {"trip_id": body["trip_id"], "quote_id": quote_id})
            fault = self._faults.popleft() if self._faults else "ok"
            if fault == "never_arrived":
                handler.close_connection = True
                return
            status, answer = self._pay(body, handler.headers.get("Idempotency-Key"), fault)
        if fault == "lost_answer":
            handler.close_connection = True
            return
        self._reply(handler, status, answer)

    def _pay(self, body: dict[str, Any], key: str | None, fault: str) -> tuple[int, dict[str, Any]]:
        trip = self.trips[body["trip_id"]]
        typed = "payment" in body
        quote_id = body["quote_id"] if typed else trip["quotes"][-1]
        if typed:
            if not key:
                return 400, {"error": {"code": "CREDENTIAL_FORMAT_INVALID"}}
            if first := self._by_key.get(key):
                if (first["trip_id"], first["quote_id"]) != (trip["trip_id"], quote_id):
                    return 409, {"error": {"code": "IDEMPOTENCY_KEY_REUSED"}}
                return 200, first["answer"]
        if (trip.get("payment_attempt") or {}).get("outcome") in ("succeeded", "processing"):
            return 409, {"error": {"code": "TRIP_OWNED_BY_OTHER_PAYMENT"}}

        attempt = {"payment_attempt_id": f"pay_{len(self._by_key) + 1}"}
        if fault == "declined":
            attempt |= {"outcome": "declined", "terminal": True, "recovery": {"action": "retry_new_key"}}
        else:
            attempt |= {"outcome": "succeeded", "terminal": True, "recovery": {"action": "stop"}}
            attempt["booking_ref"] = trip["booking_ref"] = f"JNK-SIM{len(self.charges) + 1:03d}"
            trip["booking_state"] = "processing" if fault == "slow_booking" else "completed"
            self.charges.append({"trip_id": trip["trip_id"], "quote_id": quote_id, "item": trip["item"]})
        trip["payment_attempt"] = attempt
        if typed:
            self._by_key[key] = {"trip_id": trip["trip_id"], "quote_id": quote_id, "answer": attempt}
        return 200, attempt

    @staticmethod
    def _reply(handler: BaseHTTPRequestHandler, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)


class AnswerLost(RuntimeError):
    """The request left and no answer came back."""


class ApiRefused(RuntimeError):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(f"HTTP {status} {code}")
        self.code = code


class LocalClient:
    """Satisfies booking_guard.TravelApi against the simulator."""

    def __init__(self, base_url: str) -> None:
        if not base_url.startswith("http://127.0.0.1:"):
            raise ValueError("This client is for the local simulator only.")
        self._base = base_url

    def new_trip(self, item: str) -> tuple[str, str]:
        trip_id = self._call("/v1/trip", {"item": item})["trip_id"]
        return trip_id, self.checkout(trip_id)

    def checkout(self, trip_id: str) -> str:
        return self._call("/v1/checkout", {"trip_id": trip_id})["quote_id"]

    def submit_payment(self, trip_id: str, quote_id: str, token: str, idempotency_key: str) -> dict[str, Any]:
        payment = {"type": "spt", "shared_payment_token": token}
        body = {"trip_id": trip_id, "quote_id": quote_id, "payment": payment}
        return self._call("/v1/agent_payment/submit", body, {"Idempotency-Key": idempotency_key})

    def read_trip(self, trip_id: str) -> dict[str, Any]:
        return self._call(f"/v1/trip/{trip_id}")

    def _call(self, path: str, body: dict | None = None, headers: dict | None = None) -> dict[str, Any]:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(
            self._base + path, data, {"Content-Type": "application/json", **(headers or {})}
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            with exc:
                code = json.load(exc)["error"]["code"]
            raise ApiRefused(exc.code, code) from None
        except OSError as exc:
            raise AnswerLost(type(exc).__name__) from None
