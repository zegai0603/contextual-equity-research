import gc
import weakref
from datetime import UTC, datetime

import pytest

import quant_research.processing.inline_xbrl as inline_xbrl
from quant_research.services.fundamentals import _share_fact_current


def test_parse_cache_is_scoped_to_one_normalization_and_bounded(monkeypatch):
    body = b"<html><body><p>primary</p></body></html>"
    assert inline_xbrl.parse_primary(body) is not inline_xbrl.parse_primary(body)  # no scope
    token = inline_xbrl._PARSED.set({})
    try:
        assert inline_xbrl.parse_primary(body) is inline_xbrl.parse_primary(body)
        monkeypatch.setattr(inline_xbrl, "_PARSE_CACHE_MAX_BYTES", len(body) + 1)
        large = b"<html>" + b"x" * 100 + b"</html>"
        # Over the total cached-source budget: parse fresh instead of retaining another tree.
        assert inline_xbrl.parse_primary(large) is not inline_xbrl.parse_primary(large)
        over_cap = weakref.ref(inline_xbrl.parse_primary(large))
        tree = over_cap()
        assert tree is not None
        inline_xbrl.primary_contexts_and_units(tree)
        del tree
        gc.collect()
        assert over_cap() is None  # the contexts cache must not keep an over-cap tree alive
    finally:
        inline_xbrl._PARSED.reset(token)
    assert inline_xbrl._PARSED.get() is None


@pytest.mark.parametrize(
    ("end", "filed", "current"),
    [
        ("2026-06-30", "2026-08-01", True),
        ("2025-06-30", "2025-08-01", False),  # older than 370 days at the price date
        ("2026-09-30", "2026-08-01", False),  # filed before its period end
        ("n/a", "2026-08-01", False),
        (5, "2026-08-01", False),
    ],
)
def test_older_normalizer_share_fact_must_meet_todays_freshness_rule(end, filed, current):
    price_as_of = datetime(2026, 10, 14, 20, tzinfo=UTC)
    shares = {"value": "1000", "end": end, "filed": filed}
    assert _share_fact_current(shares, price_as_of) is current
