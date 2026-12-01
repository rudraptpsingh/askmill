"""Run many requests with bounded concurrency, one device lease set per slot.

Each slot is one warm Session holding its own lease set. Concurrency equals the
number of slots, so it can never exceed what the leases allow:

    leases=["/locks/gpu.lock"]                    # one at a time on that device
    leases=["/locks/gpu.slot-0", "/locks/gpu.slot-1"]  # two parallel requests

Use the same lease paths in every caller on the host. A slot waits up to
`acquire_timeout` seconds for a held lease, then reports `busy` for its item.
A slot closes and reopens its Session every `items_per_session` items, so a long
run releases the device between chunks. Results come back in caller order; an
item that fails carries its error code and never stops the others.
"""

import json
import threading
import time
from pathlib import Path

from .retry import run_validated
from .runner import RunError, Session


def _open(profile, store, lease, acquire_timeout, poll=0.2):
    deadline = time.monotonic() + acquire_timeout
    while True:
        try:
            return Session(profile, store, lease).__enter__()
        except RunError as error:
            if error.status != "busy" or time.monotonic() >= deadline:
                raise
        time.sleep(min(poll, max(0.0, deadline - time.monotonic())))


def run_many(
    profile,
    requests,
    *,
    store,
    leases,
    acquire_timeout=0.0,
    items_per_session=16,
    attempts=1,
    check=None,
    on_result=None,
):
    """Return one outcome dict per request, in order.

    Outcome: index, slot, status (completed | incomplete | schema_invalid | error),
    value (parsed JSON for valid structured output), errors, attempts, seconds,
    result (the last Result as a dict) or error {code, message}.
    `check` is one callable for every item or a list aligned with `requests`
    (for example a quote check bound to each item's own source text).
    `on_result(outcome)` is called from the slot thread as each item finishes.
    """
    if not leases:
        raise ValueError("At least one lease slot is required")
    if items_per_session < 1:
        raise ValueError("items_per_session must be positive")
    if isinstance(check, (list, tuple)) and len(check) != len(requests):
        raise ValueError("check list must align with requests")
    slots = [
        list(lease) if isinstance(lease, (list, tuple)) else [lease] for lease in leases
    ]
    store = Path(store)
    outcomes = [None] * len(requests)
    queue = list(range(len(requests)))[::-1]
    guard = threading.Lock()

    def take():
        with guard:
            return queue.pop() if queue else None

    def finish(outcome):
        outcomes[outcome["index"]] = outcome
        if on_result:
            on_result(outcome)

    def worker(slot):
        session, used = None, 0
        try:
            while (index := take()) is not None:
                request = requests[index]
                started = time.monotonic()
                base = {"index": index, "slot": slot}
                try:
                    if session is None or used >= items_per_session or (
                        session.worker is None or session.worker.poll() is not None
                    ):
                        if session is not None:
                            session.close()
                        session, used = None, 0
                        session = _open(profile, store, slots[slot], acquire_timeout)
                    used += 1
                    if request.response_schema is not None:
                        done = run_validated(
                            session,
                            request,
                            attempts=attempts,
                            check=check[index]
                            if isinstance(check, (list, tuple))
                            else check,
                        )
                        result = done.result
                        status = result.status
                        if result.complete and done.errors:
                            status = "schema_invalid"
                        outcome = {
                            **base,
                            "status": status,
                            "value": done.value,
                            "errors": done.errors,
                            "attempts": len(done.attempts),
                        }
                    else:
                        result = session.run(request)
                        outcome = {**base, "status": result.status, "attempts": 1}
                    outcome["result"] = json.loads(result.model_dump_json())
                except RunError as error:
                    outcome = {
                        **base,
                        "status": "error",
                        "attempts": 0,
                        "error": {"code": error.status, "message": str(error)},
                    }
                outcome["seconds"] = round(time.monotonic() - started, 3)
                finish(outcome)
        finally:
            if session is not None:
                session.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(len(slots))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return outcomes
