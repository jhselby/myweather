from analysis.big_miss_watch import is_behind
from analysis.runlog.build_executive_summary import big_miss_lines


def test_behind_needs_margin_days_and_rows():
    cell = {"days": 7, "rows": 200, "served": 1.06, "bar": 1.0}
    assert is_behind(cell)
    for change in ({"served": 1.04}, {"days": 6}, {"rows": 199}):
        assert not is_behind({**cell, **change})


def test_digest_lines():
    doc = {"built": "2027-01-01T08:00", "cells": [{"field": "dp", "group": "calm", "days": 12, "rows": 1323, "served": 1.87, "bar": 1.68, "behind": True}]}
    assert any("dp" in ln and "calm" in ln for ln in big_miss_lines(doc, today="2027-01-01"))
    assert "none" in big_miss_lines({**doc, "cells": []}, today="2027-01-01")[-1]
    assert "stale" in big_miss_lines(doc, today="2027-01-02")[0]
    assert "missing" in big_miss_lines({}, today="2027-01-01")[0]
