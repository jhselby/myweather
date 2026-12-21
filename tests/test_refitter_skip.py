"""Refitter: a seasonal fitter that writes nothing is a skip (previous table stays, run still ok); any other no-write is a crash."""
import json

import pytest

from refitter import main as rm


@pytest.fixture
def table(tmp_path, monkeypatch):
    out = tmp_path / "t.json"
    out.write_text(json.dumps({"generated": "old"}))
    monkeypatch.setattr(rm, "REPO", str(tmp_path))
    monkeypatch.setattr(rm, "load_json", lambda *a, **k: {"generated": "old"})
    monkeypatch.setattr(rm, "_restore_state", lambda spec: None)
    monkeypatch.setattr(rm, "_run_step", lambda step: None)   # fitter that writes nothing
    return out


def _spec(**kw):
    return dict({"name": "t.json", "out": "t.json", "steps": [{}], "guard": lambda n, p: None, "summary": lambda n, p: ""}, **kw)


def test_may_skip_keeps_previous_table(table):
    st = rm._refit_one(_spec(may_skip="seasonal"), "2026-12-21T00:00Z")
    assert st["skipped"] is True and st["published"] is False
    assert json.loads(table.read_text()) == {"generated": "old"}


def test_no_write_without_may_skip_is_a_crash(table):
    with pytest.raises(RuntimeError, match="did not write"):
        rm._refit_one(_spec(), "2026-12-21T00:00Z")
