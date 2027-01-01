from analysis import disagreements as dg
from analysis.runlog import daily_page as dp


def it(kind, ours, theirs, d="2027-01-05"):
    return {"date": d, "kind": kind, "ours": ours, "theirs": theirs}


def test_cuts():
    assert dg.flagged(it("high", 40, 44)) and not dg.flagged(it("high", 40, 43))
    assert dg.flagged(it("rain_day", 60, 35)) and not dg.flagged(it("rain_day", 59, 35))
    assert dg.flagged(it("gust_day", 30, 22)) and not dg.flagged(it("gust_day", 8, 17))   # nobody forecasts wind worth noting


def test_lines_group_by_direction_and_mark_new():
    lows = [it("low", 29, 34, "2027-01-04"), it("low", 30, 34)]
    got = dg.lines(lows + [it("high", 50, 42)], before=lows)
    assert len(got) == 2
    assert got[0].startswith("High: Tue 1/5 ours 50°, theirs 42°") and got[0].endswith("NEW")     # new first
    assert got[1] == "Lows: Mon 1/4 ours 29°, theirs 34°; Tue 1/5 ours 30°, theirs 34°"
    assert "NEW" not in "".join(dg.lines(lows, None))            # no record of yesterday: cannot call it new
    assert "NEW" in dg.lines([it("low", 38, 34)], before=[it("low", 30, 34)])[0]    # flipped sides


def test_compare_uses_published_page_and_served_gusts():
    live = {"forecast_text": [
        {"date": "2027-01-04", "is_daytime": True, "temperature": 38, "precip_probability": 0},
        {"date": "2027-01-04", "is_daytime": False, "temperature": 29, "precip_probability": 0},
        {"date": "2027-01-09", "is_simple_daily": True, "temperature": 50, "precip_probability": 8}],
        "hourly_7day": {"times": [f"2027-01-04T{h:02d}:00" for h in range(24)], "wind_gusts": [99] * 24},
        "nws_gridpoints": {"windGust": {"values": [{"validTime": "2027-01-04T11:00:00+00:00/PT12H", "value": 32.19}]}}}
    page = {"properties": {"periods": [
        {"startTime": "2027-01-04T02:00:00-05:00", "isDaytime": False, "temperature": 1, "probabilityOfPrecipitation": {"value": 1}},
        {"startTime": "2027-01-04T06:00:00-05:00", "isDaytime": True, "temperature": 40, "probabilityOfPrecipitation": {"value": None}},
        {"startTime": "2027-01-04T18:00:00-05:00", "isDaytime": False, "temperature": 34, "probabilityOfPrecipitation": {"value": 5}}]}}
    got = {i["kind"]: (i["ours"], i["theirs"]) for i in dg.compare(live, page, {"2027-01-04": {"gust": 17.9}})}
    assert got == {"high": (38, 40), "low": (29, 34), "rain_night": (0, 5), "gust_day": (18, 20)}


def test_grades_last_flagged_once_and_only_when_over():
    hist = [{"day": "2027-01-03", "items": [it("low", 29, 34), it("high", 40, 50, "2027-01-06")]},
            {"day": "2027-01-04", "items": [it("low", 30, 34)]}]
    T = {("2027-01-05", "low"): 31.0, ("2027-01-06", "high"): 41.0}
    g = dg.graded(hist, T, "2027-01-06")
    assert [(i["ours"], i["closer"]) for i in g] == [(30, "ours")]
    assert dg.graded_lines(g, "2027-01-06") == ["Low Tue 1/5: ours 30°, theirs 34°, it was 31°: we were closer"]
    assert dg.graded_lines(g, "2027-01-20") == []


def test_page_never_reads_a_failed_check_as_agreement():
    assert "did not run" in dp.disagree_lines({})[0]
    assert dp.disagree_lines({"lines": []}) == ["  nothing big enough to notice"]
    t = "\n".join(dp.disagree_lines({"lines": ["x"], "settled": ["y"], "tally": {"ours": 2, "theirs": 1, "tie": 0}}))
    assert "we were closer 2 times, weather.gov 1." in t
