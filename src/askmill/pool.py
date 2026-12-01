"""Run many requests with bounded concurrency, one device lease set per slot.

Each slot is one warm Session holding its own lease set. Concurrency equals the
number of slots, so it can never exceed what the leases allow:

    leases=["/locks/gpu.lock"]                         # one at a time on that device
    leases=["/locks/gpu.slot-0", "/locks/gpu.slot-1"]  # two parallel requests

Use the same lease paths in every caller on the host. Item i always runs on slot
i % slots, so a replay finds its receipts (the lease paths are part of a receipt's
identity). A slot waits up to `acquire_timeout` seconds for a held lease; if its
Session cannot open, its remaining items report that error at once. A slot closes
and reopens its Session every `items_per_session` items, so a long run releases
the device between chunks. Results come back in caller order; an item that fails
carries its error code and never stops the others. An exception from `on_result`
(for example a cancelled Temporal heartbeat) stops every slot and is re-raised.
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


def _error(error):
    if isinstance(error, RunError):
        return {"code": error.status, "message": str(error)}
    return {"code": "internal", "message": f"{type(error).__name__}: {error}"}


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
    if not 1 <= attempts <= 8:
        raise ValueError("attempts must be between 1 and 8")
    if isinstance(check, (list, tuple)) and len(check) != len(requests):
        raise ValueError("check list must align with requests")
    slots = [
        list(lease) if isinstance(lease, (list, tuple)) else [lease] for lease in leases
    ]
    store = Path(store)
    outcomes = [None] * len(requests)
    stop = threading.Event()
    fatal = []

    def finish(outcome):
        outcomes[outcome["index"]] = outcome
        if on_result:
            on_result(outcome)

    def run_one(session, index):
        request = requests[index]
        if request.response_schema is None:
            result = session.run(request)
            return {"status": result.status, "attempts": 1}, result
        item_check = check[index] if isinstance(check, (list, tuple)) else check
        done = run_validated(session, request, attempts=attempts, check=item_check)
        result = done.result
        status = result.status
        if result.complete and done.errors:
            status = "schema_invalid"
        return {
            "status": status,
            "value": done.value,
            "errors": done.errors,
            "attempts": len(done.attempts),
        }, result

    def worker(slot):
        session, used, broken = None, 0, None
        try:
            for index in range(slot, len(requests), len(slots)):
                if stop.is_set():
                    return
                started = time.monotonic()
                base = {"index": index, "slot": slot}
                if broken is not None:
                    finish({**base, "status": "error", "attempts": 0, "error": broken,
                            "seconds": 0.0})
                    continue
                try:
                    if session is None or used >= items_per_session or (
                        session.worker is None or session.worker.poll() is not None
                    ):
                        if session is not None:
                            session.close()
                        session, used = None, 0
                        try:
                            session = _open(
                                profile, store, slots[slot], acquire_timeout
                            )
                        except Exception as error:  # cannot open: fail the slot
                            broken = _error(error)
                            raise
                    used += 1
                    fields, result = run_one(session, index)
                    outcome = {**base, **fields}
                    outcome["result"] = json.loads(result.model_dump_json())
                except Exception as error:
                    outcome = {**base, "status": "error", "attempts": 0,
                               "error": _error(error)}
                outcome["seconds"] = round(time.monotonic() - started, 3)
                finish(outcome)
        except BaseException as error:
            fatal.append(error)
            stop.set()
        finally:
            if session is not None:
                session.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(len(slots))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if fatal:
        raise fatal[0]
    return outcomes
