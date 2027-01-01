import pytest

from analysis.change_reads import CHANGES, decide
from analysis.runlog import daily_page as dp


def s(gain, days=8, lost=2):
    return {"gain": gain, "days": days, "lost": lost}


@pytest.mark.parametrize("rule,a,b,want", [
    ("both", s(3), s(2), "KEEP"), ("both", s(3), s(-1), "REVERT"), ("both", s(0), s(2), "REVERT"),
    ("first", s(3), s(-9), "KEEP"), ("first", s(-1), s(9), "REVERT"),
    ("lose5", s(-3, lost=4), s(1), "KEEP"), ("lose5", s(-3, lost=5), s(1), "REVERT"), ("lose5", s(3, lost=6), s(1), "KEEP"),
    ("worse", s(-1), s(1), "REVERT"), ("worse", s(1), s(-1), "KEEP")])
def test_rules(rule, a, b, want):
    assert decide(rule, {"urma": a, "stations": b}, 1, "2027-01-04", "2027-01-04")[0] == want


def test_no_verdict_before_due_or_on_thin_days():
    bad = {"urma": s(-9), "stations": s(-9)}
    assert decide("both", bad, 1, "2027-01-04", "2027-01-03")[0] == "behind"
    assert decide("both", bad, 9, "2027-01-04", "2027-01-04")[0] == "DUE"
    missing = {"urma": s(3), "stations": None}
    assert decide("both", missing, 1, "2027-01-04", "2027-01-03")[0] == "waiting"
    assert decide("both", missing, 1, "2027-01-04", "2027-01-04")[0] == "DUE"


def test_rows_use_known_rules_and_states_sort():
    for c in CHANGES:
        assert decide(c[7], {"x": s(1)}, c[8], c[9], "2099-01-01")
    rows = [{"what": w, "state": st, "text": w, "due": "2027-01-04", "switch": "k", "scores": {"urma": s(1)}}
            for w, st in (("good", "ahead"), ("bad", "REVERT"))]
    assert "bad" in dp.change_lines({"rows": rows})[0]


def test_losing_hides_thin_rows():
    row = {"field": "t", "band": "2-5", "state": "LOSING", "gain": -8.0, "base_name": "weather.gov", "wins": 1, "days": 9, "mixed": False}
    text = "\n".join(dp.losing_lines({"rows": [row, {**row, "field": "wg", "mixed": True}]}, {}))
    assert "temperature" in text and "gusts" not in text and "1 too new" in text


def test_only_fires_on_shown_fields():
    assert dp._shown("  🔥 t (URMA truth): FRESH FIRE — 7d") and dp._shown("  ⚠ pp: SUSTAINED FIRE — 7d")
    assert not dp._shown("  🔥 ch: FRESH FIRE — 7d") and not dp._shown("  ✓ t (URMA truth): HEALING — 7d")


def test_broken_check_is_reported(monkeypatch):
    def boom():
        raise OSError("gone")
    for f in ("tempest_health_summary", "serve_fallback_summary", "refit_staleness_summary", "serve_switch_drift_summary",
              "cc_short_layer_summary"):
        monkeypatch.setattr(dp.es, f, lambda: None)
    monkeypatch.setattr(dp.es, "regression_sentry", lambda: [])
    monkeypatch.setattr(dp.es, "tempest_health_summary", boom)
    assert any("could not run: boom" in x for x in dp.broken_lines())


def test_watches_skip_ones_change_reads_covers(monkeypatch):
    html = ('    { name: "A", closeDate: "2027-01-04", note: "Revert (serve_t_gbm false)" },\n'
            '    { name: "B", closeDate: "2027-01-04", note: "card" },\n    { name: "C", closeDate: "2027-02-04", note: "card" },\n')
    assert dp.watch_lines(html, "2027-01-04") == ["🔴 due 01-04: B"]
    real = (dp.es.HERE.parents[1] / "model.html").read_text()
    monkeypatch.setattr("analysis.change_reads.CHANGES", [])
    assert len(dp.watch_lines(real, "2099-01-01")) == real.count("{ name: ")   # every watch parses
