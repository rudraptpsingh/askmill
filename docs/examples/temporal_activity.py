"""Run an AskMill batch as a Temporal activity (temporalio Python SDK).

The activity is synchronous: register it on a Worker with an `activity_executor`
(a ThreadPoolExecutor). It heartbeats once per finished item, so a stuck model is
noticed by `heartbeat_timeout`, and Temporal retries only infrastructure errors.
Invalid model output is a finding, not an infrastructure error: it comes back in
the result and is never retried by Temporal (AskMill already retried it with
feedback, `attempts` times).

    from concurrent.futures import ThreadPoolExecutor
    from temporalio.worker import Worker

    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = Worker(client, task_queue="local-models", workflows=[ReviewWorkflow],
                        activities=[askmill_batch], activity_executor=pool)

Keep receipts in a store private to your workspace, and use the same lease paths
as every other local-model caller on the host.
"""

from datetime import timedelta
from functools import partial

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from askmill import Request, ResponseSchema
    from askmill.pool import run_many
    from askmill.profiles import load
    from askmill.quotes import verify_quotes

SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}, "quote": {"type": "string"}},
    "required": ["answer", "quote"],
    "additionalProperties": False,
}


@activity.defn(name="askmill_batch")
def askmill_batch(job: dict) -> list:
    """job: {profiles, profile, store, leases, items: [{question, source}]}."""
    profile = load(job["profiles"], job["profile"])
    schema = ResponseSchema.from_schema(SCHEMA)
    requests = [
        Request(
            schema_version="askmill.request.v2",
            response_schema=schema,
            max_tokens=512,
            prompt=(
                f"{item['question']}\nQuote the exact words you rely on.\n\n"
                f"Source:\n{item['source']}"
            ),
        )
        for item in job["items"]
    ]
    checks = [partial(verify_quotes, source=item["source"]) for item in job["items"]]
    done = []

    def progress(outcome):
        done.append(outcome["index"])
        activity.heartbeat(len(done))

    outcomes = run_many(
        profile,
        requests,
        store=job["store"],
        leases=job["leases"],
        acquire_timeout=600,
        attempts=2,
        check=checks,
        on_result=progress,
    )
    # Return small values; the receipts stay in the store.
    return [
        {k: o.get(k) for k in ("index", "status", "value", "errors", "seconds")}
        for o in outcomes
    ]


@workflow.defn
class ReviewWorkflow:
    @workflow.run
    async def run(self, job: dict) -> list:
        return await workflow.execute_activity(
            "askmill_batch",
            job,
            start_to_close_timeout=timedelta(hours=1),
            heartbeat_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
