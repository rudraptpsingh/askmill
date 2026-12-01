import pytest

from askmill.quotes import find_quote

PAGE = "Order dated 19.11.2026\nThe petition is\n  allowed in part.  Next date: 05 Jan 2027."


def test_exact_quote_offsets_are_code_points_in_the_source():
    match = find_quote("19.11.2026", PAGE)
    assert match.found and match.mode == "exact" and match.occurrences == 1
    assert PAGE[match.start : match.end] == "19.11.2026"


def test_whitespace_runs_match_only_when_allowed():
    quote = "The petition is allowed in part."
    assert not find_quote(quote, PAGE, whitespace="exact").found
    match = find_quote(quote, PAGE)
    assert match.found and match.mode == "whitespace"
    assert PAGE[match.start : match.end] == "The petition is\n  allowed in part."


def test_changed_words_case_or_punctuation_are_not_found():
    for quote in ("the petition is allowed", "Next date 05 Jan 2027", "allowed in full"):
        assert not find_quote(quote, PAGE).found


def test_blank_quote_is_never_found_and_repeats_are_counted():
    assert not find_quote("   ", PAGE).found
    assert not find_quote("", PAGE).found
    assert find_quote("e", "e e e", whitespace="exact").occurrences == 3


def test_non_ascii_offsets():
    source = "धारा 5 — the Commission ₹12,34,567 allowed"
    match = find_quote("₹12,34,567", source)
    assert source[match.start : match.end] == "₹12,34,567"


def test_mode_is_validated():
    with pytest.raises(ValueError):
        find_quote("a", "a", whitespace="fuzzy")
