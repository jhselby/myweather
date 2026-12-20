"""wd scored on URMA direction: circular mean of the 4 cells, and only forecasts issued after the serve change count for the scorecard."""
import json

from analysis import ship_rule, truth_compare as tc


def test_urma_dir_circular_mean_across_north(tmp_path, monkeypatch):
    monkeypatch.delenv("MYWEATHER_CACHE_MODE", raising=False)
    f = tmp_path / "output" / "urma_truth"; f.mkdir(parents=True)
    nb = [[0, 0, 1.0, 350.0], [0, 0, 1.0, 10.0], [0, 0, 1.0, 350.0], [0, 0, 1.0, 10.0]]
    (f / "urma_cell.jsonl").write_text(json.dumps({"valid": "2026-12-10T12:00Z", "var": "WDIR", "nb": nb}) + "\n")
    monkeypatch.setattr(tc.os.path, "abspath", lambda p: str(tmp_path / "x.py"))
    d = tc._urma_dir()["2026-12-10T12"]
    assert min(d, 360 - d) < 1e-6   # mean of 350 and 10 is north, not 180


def test_cdiff_wraps():
    assert tc._cdiff(350, 10) == 20 and tc._cdiff(0, 180) == 180


def test_issued_after_change_by_band():
    ts = max(t for f, b, t, _ in ship_rule.SERVE_CHANGES if f == "wd" and "0-5" in b)   # latest 0-5 change (v0.7.202 added 0-1h)
    assert ship_rule.issued_after_change("wd", 5, ts) and not ship_rule.issued_after_change("wd", 5, "2026-12-11T08:00")
    assert not ship_rule.issued_after_change("wd", 30, "2026-12-10T23:00")
    assert ship_rule.issued_after_change("sr", 30, "2026-12-11T00:00")   # no wd-style rule needed for fields past their change
    assert not ship_rule.issued_after_change("t", 30, "2026-12-11T00:00")   # t 6-47h changed 12-20 (v0.7.222)
