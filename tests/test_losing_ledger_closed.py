"""A losing-list cell with a fresh ledger verdict stops being 'today's work'; the verdict expires after 3 days."""
import os
from datetime import datetime

os.environ.setdefault("GEMINI_API_KEY", "test")

from analysis.runlog.build_executive_summary import losing_ledger_closed  # noqa: E402

NOW = datetime(2026, 12, 15, 12)


def row(test, ts):
    return {"test": test, "ts": ts}


def test_fresh_verdict_closes_the_cell():
    got = losing_ledger_closed([row("losing_list_cc_2-5_inspection", "2026-12-14T12:45Z")], NOW)
    assert got == {("cc", "2-5"): "12-14"}


def test_old_verdict_expires():
    assert losing_ledger_closed([row("losing_list_cc_2-5_inspection", "2026-12-10T12:45Z")], NOW) == {}


def test_other_rows_and_bad_ts_ignored():
    rows = [row("t_0_5h_by_lead_vs_sources", "2026-12-15T14:20Z"), {"test": "losing_list_wg_0-5_inspection"}]
    assert losing_ledger_closed(rows, NOW) == {}


def test_latest_row_wins():
    rows = [row("losing_list_dp_6-11_inspection", "2026-12-13T01:00Z"), row("losing_list_dp_6-11_inspection", "2026-12-15T01:00Z")]
    assert losing_ledger_closed(rows, NOW) == {("dp", "6-11"): "12-15"}
