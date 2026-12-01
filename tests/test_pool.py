import fcntl
import json
import threading
import time

from askmill import Request, ResponseSchema
from askmill.pool import run_many
from askmill.retry import run_validated
from askmill.runner import Session

SCHEMA = ResponseSchema.from_schema(
    {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
        "additionalProperties": False,
    }
)


def task(prompt="Answer as JSON.", **kwargs):
    return Request(
        schema_version="askmill.request.v2",
        prompt=prompt,
        response_schema=SCHEMA,
        **kwargs,
    )


def scripted(state, answers):
    replies = iter(answers)
    state.update(runtime="0.40.13", answer=lambda data: next(replies))


def test_invalid_output_is_retried_with_feedback_and_a_fresh_identity(
    endpoint, tmp_path
):
    profile, state = endpoint
    scripted(state, ["not json", '{"answer": "ok"}'])
    with Session(profile, tmp_path / "r", tmp_path / "l") as session:
        outcome = run_validated(session, task(), attempts=3)
    assert outcome.valid and outcome.value == {"answer": "ok"}
    assert [a.status for a in outcome.attempts] == ["schema_invalid", "completed"]
    assert outcome.attempts[0].receipt_id != outcome.attempts[1].receipt_id
    second_prompt = state["calls"][1][1]["messages"][-1]["content"]
    assert "previous answer was rejected" in second_prompt


def test_caller_check_failures_are_retried_and_reported(endpoint, tmp_path):
    profile, state = endpoint
    scripted(state, ['{"answer": "x"}', '{"answer": "y"}'])

    def check(value):
        return [] if value["answer"] == "z" else ["answer must be z"]

    with Session(profile, tmp_path / "r", tmp_path / "l") as session:
        outcome = run_validated(session, task(), attempts=2, check=check)
    assert not outcome.valid and outcome.errors == ["answer must be z"]
    assert len(outcome.attempts) == 2


def test_incomplete_output_is_not_retried(endpoint, tmp_path):
    profile, state = endpoint
    scripted(state, ['{"answer"'])
    state["complete"] = False
    with Session(profile, tmp_path / "r", tmp_path / "l") as session:
        outcome = run_validated(session, task(), attempts=3)
    assert not outcome.valid and len(outcome.attempts) == 1
    assert outcome.errors == ["incomplete"]


def test_run_many_keeps_caller_order_with_bounded_slots(endpoint, tmp_path):
    profile, state = endpoint
    active, peak, lock = [0], [0], threading.Lock()

    def answer(data):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return json.dumps({"answer": data["messages"][-1]["content"]})

    state.update(runtime="0.40.13", answer=answer)
    requests = [task(f"item {i}") for i in range(7)]
    leases = [tmp_path / "slot-a", tmp_path / "slot-b"]
    outcomes = run_many(
        profile, requests, store=tmp_path / "r", leases=leases, items_per_session=2
    )
    assert [o["index"] for o in outcomes] == list(range(7))
    assert all(o["status"] == "completed" for o in outcomes)
    assert [o["value"]["answer"] for o in outcomes] == [f"item {i}" for i in range(7)]
    assert {o["slot"] for o in outcomes} <= {0, 1} and peak[0] <= 2
    assert len(list((tmp_path / "r" / "settlements").iterdir())) >= 4


def test_run_many_waits_for_a_held_lease_then_reports_busy(endpoint, tmp_path):
    profile, state = endpoint
    state.update(runtime="0.40.13", answer='{"answer": "ok"}')
    held = (tmp_path / "gpu").open("a+b")
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    started = time.monotonic()
    outcomes = run_many(
        profile, [task()], store=tmp_path / "r", leases=[tmp_path / "gpu"],
        acquire_timeout=0.6,
    )
    assert time.monotonic() - started >= 0.5
    assert outcomes[0]["status"] == "error" and outcomes[0]["error"]["code"] == "busy"
    threading.Timer(0.3, held.close).start()
    outcomes = run_many(
        profile, [task()], store=tmp_path / "r", leases=[tmp_path / "gpu"],
        acquire_timeout=5,
    )
    assert outcomes[0]["status"] == "completed"


def test_run_many_with_retries_and_check(endpoint, tmp_path):
    profile, state = endpoint
    scripted(state, ["{}", '{"answer": "ok"}'])
    outcomes = run_many(
        profile, [task()], store=tmp_path / "r", leases=[tmp_path / "l"], attempts=2,
        check=lambda value: [] if value.get("answer") else ["empty"],
    )
    assert outcomes[0]["status"] == "completed" and outcomes[0]["attempts"] == 2


def test_per_item_checks_bind_each_items_source(endpoint, tmp_path):
    from functools import partial

    from askmill.quotes import verify_quotes

    profile, state = endpoint
    state.update(runtime="0.40.13", answer='{"answer": "x", "quote": "due 5 May"}')
    schema = ResponseSchema.from_schema(
        {
            "type": "object",
            "properties": {"answer": {"type": "string"}, "quote": {"type": "string"}},
            "required": ["answer", "quote"],
            "additionalProperties": False,
        }
    )
    requests = [
        Request(schema_version="askmill.request.v2", prompt=p, response_schema=schema)
        for p in ("first", "second")
    ]
    sources = ["Payment due\n5 May.", "Payment due 6 May."]
    outcomes = run_many(
        profile, requests, store=tmp_path / "r", leases=[tmp_path / "l"],
        check=[partial(verify_quotes, source=s) for s in sources],
    )
    assert outcomes[0]["status"] == "completed"
    assert outcomes[1]["status"] == "schema_invalid"
    assert outcomes[1]["errors"] == ["/quote: quote not found verbatim in the source"]


def test_temporal_activity_example(endpoint, tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    import pytest

    pytest.importorskip("temporalio")
    path = Path(__file__).parents[1] / "docs" / "examples" / "temporal_activity.py"
    spec = importlib.util.spec_from_file_location("temporal_activity", path)
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)
    profile, state = endpoint
    state.update(runtime="0.40.13", answer='{"answer": "5 May", "quote": "due 5 May"}')
    profiles = tmp_path / "profiles.json"
    profiles.write_text(json.dumps({"schema_version": "askmill.profiles.v1", "profiles": {"p": profile.model_dump(exclude_none=True)}}))
    monkeypatch.setattr(example.activity, "heartbeat", lambda *a: None)
    rows = example.askmill_batch({
        "profiles": str(profiles), "profile": "p", "store": str(tmp_path / "r"),
        "leases": [str(tmp_path / "l")],
        "items": [{"question": "When?", "source": "Rent is due 5 May."},
                  {"question": "When?", "source": "Rent is due 6 May."}],
    })
    assert [r["status"] for r in rows] == ["completed", "schema_invalid"]
