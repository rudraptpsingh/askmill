"""Check that a model's quoted evidence appears verbatim in its source text.

A quote is kept only if the exact characters occur in the source. The one allowed
relaxation (the default) treats any run of whitespace in the quote as matching any
run of whitespace in the source, because extracted page text breaks lines where
the model does not. Case, punctuation, digits and words must match exactly.
"""

import re
from dataclasses import dataclass

MODES = ("exact", "whitespace")


@dataclass(frozen=True)
class QuoteMatch:
    found: bool
    start: int | None = None
    end: int | None = None
    occurrences: int = 0
    mode: str | None = None


def find_quote(quote, source, *, whitespace="whitespace"):
    """Locate `quote` in `source`; offsets are code points of the first occurrence."""
    if whitespace not in MODES:
        raise ValueError("whitespace must be one of " + ", ".join(MODES))
    if not isinstance(quote, str) or not isinstance(source, str) or not quote.strip():
        return QuoteMatch(False)
    found = list(re.finditer(re.escape(quote), source))
    mode = "exact"
    if not found and whitespace == "whitespace":
        parts = quote.split()
        pattern = r"\s+".join(re.escape(part) for part in parts)
        found = list(re.finditer(pattern, source))
        mode = "whitespace"
    if not found:
        return QuoteMatch(False)
    if mode == "exact":
        # Overlapping repeats count too ("e" in "eee" is three).
        count = sum(
            1 for i in range(len(source)) if source.startswith(quote, i)
        )
    else:
        count = len(found)
    return QuoteMatch(True, found[0].start(), found[0].end(), count, mode)


def verify_quotes(value, source, *, keys=("quote",), whitespace="whitespace"):
    """Errors for every quote field in a parsed JSON value that is not in `source`.

    Walks dicts and lists; any string under one of `keys` is checked. Useful as the
    `check` callable of `askmill.retry.run_validated` (bind `source` first).
    """
    errors = []

    def walk(node, path):
        if isinstance(node, dict):
            for key, item in node.items():
                here = f"{path}/{key}"
                if key in keys and isinstance(item, str) and item.strip():
                    if not find_quote(item, source, whitespace=whitespace).found:
                        errors.append(f"{here}: quote not found verbatim in the source")
                else:
                    walk(item, here)
        elif isinstance(node, list):
            for i, item in enumerate(node):
                walk(item, f"{path}/{i}")

    walk(value, "")
    return errors
