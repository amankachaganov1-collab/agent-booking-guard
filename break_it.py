"""Break the guard on purpose, one line at a time, and see whether the tests notice: python break_it.py"""
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SRC = Path(__file__).parent
MUTANTS = {
    "partial is not booked": ('frozenset({"completed", "partial"})', 'frozenset({"partial"})'),
    "failed keeps the hold": ('_NOT_BOOKED = frozenset({"failed", "cancelled"})', '_NOT_BOOKED = frozenset({"cancelled"})'),
    "old decline trusted": ('payment.get("payment_attempt_id") == row["dead_attempt"]', "False"),
    "open payment ignored": ("        if payment:\n            raise JourneyHeld", "        if False:\n            raise JourneyHeld"),
    "silent first trip ignored": ("if not same_trip:", "if False:"),
    "same trip blocked too": ("if not same_trip:", "if True:"),
    "decline not settled": ("if self._payment_is_dead(payment):\n            self._settle", "if False:\n            self._settle"),
    "take over without check": ("AND pay_key IS ?", "AND ? IS NOT 1"),
    "lost race not reported": ("if not changed:", "if False:"),
    "expired trip holds": ('trip.get("status") == "expired" or ', ""),
    "dead payment holds": ("if payment and self._payment_is_dead(payment):", "if False:"),
    "names not normalised": (".casefold()", ""),
    "travelers not sorted": ("people = sorted(", "people = list("),
}


def run(item):
    name, (old, new) = item
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        for file in SRC.glob("*.py"):
            shutil.copy(file, tmp)
        target = Path(tmp) / "booking_guard.py"
        text = target.read_text(encoding="utf-8")
        if name != "ORIGINAL":
            assert text.count(old) == 1, f"{name}: {text.count(old)} matches"
            target.write_text(text.replace(old, new), encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "test_booking_guard.py"],
            cwd=tmp, capture_output=True, text=True, timeout=60,
        )
        return name, done.returncode, done.stdout.strip().splitlines()[-1]


if __name__ == "__main__":
    missed = []
    with ThreadPoolExecutor(5) as pool:
        for name, code, last in pool.map(run, [("ORIGINAL", ("", "")), *MUTANTS.items()]):
            fine = (code == 0) == (name == "ORIGINAL")
            missed += [] if fine else [name]
            print(f"{'ok    ' if fine else 'MISSED'} {name}: {last}")
    sys.exit(1 if missed else 0)
