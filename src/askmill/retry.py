"""Structured output with bounded retries.

`run_validated` runs a request v2 on an open Session. When the output is complete
but invalid (schema errors, or errors from your own `check`), it asks again with
the errors appended to the prompt. The changed prompt is a new receipt identity,
so every attempt keeps its own receipt; replaying the same call reuses them.
Incomplete output (token or time budget) is not retried: raise the budget instead.
"""

import json
from dataclasses import dataclass, field

FEEDBACK = (
    "\n\nYour previous answer was rejected:\n{errors}\n"
    "Answer again with only JSON that satisfies the schema."
)


@dataclass
class Validated:
    valid: bool
    value: object = None
    errors: list = field(default_factory=list)
    attempts: list = field(default_factory=list)

    @property
    def result(self):
        return self.attempts[-1] if self.attempts else None


def run_validated(session, request, *, attempts=2, check=None):
    """Run `request` up to `attempts` times until its output is valid.

    `check(value) -> list[str]` adds caller rules (for example quote checks); an
    empty list accepts. Returns a `Validated` with every attempt's Result.
    """
    if request.response_schema is None:
        raise ValueError("run_validated needs a request v2 with a response schema")
    if not 1 <= attempts <= 8:
        raise ValueError("attempts must be between 1 and 8")
    outcome = Validated(False)
    current = request
    for _ in range(attempts):
        result = session.run(current)
        outcome.attempts.append(result)
        if not result.complete:
            outcome.errors = ["incomplete"]
            return outcome
        errors = list(result.response_validation.errors)
        value = None
        if result.response_validation.valid:
            value = json.loads(result.text)
            errors = list(check(value)) if check else []
        elif not errors:
            errors = ["schema_invalid"]
        if not errors:
            outcome.valid, outcome.value, outcome.errors = True, value, []
            return outcome
        outcome.errors = errors
        lines = "\n".join("- " + e for e in errors[:16])
        current = request.model_copy(
            update={"prompt": request.prompt + FEEDBACK.format(errors=lines)}
        )
    return outcome
