import json

import pytest

from weather_collector import forecast_log_store as s


class _Blob:
    def __init__(self, data=None, boom=False):
        self.data, self.boom = data, boom

    def download_as_bytes(self):
        if self.boom:
            raise OSError("503")
        return json.dumps(self.data).encode()


class _Client:
    def __init__(self, blob, calls):
        self.blob, self.calls = blob, calls

    def bucket(self, name):
        return self

    def get_blob(self, path):
        self.calls.append(path)
        return self.blob


@pytest.fixture(autouse=True)
def _clean():
    s.reset()
    yield
    s.reset()


def test_parsed_once_until_reset(monkeypatch):
    calls = []
    monkeypatch.setattr(s, "get_client", lambda: _Client(_Blob({"snapshots": [{"run": "a"}]}), calls))
    assert s.get() is s.get() and len(calls) == 1
    s.reset()
    s.get()
    assert len(calls) == 2


def test_missing_blob_is_empty_log(monkeypatch):
    monkeypatch.setattr(s, "get_client", lambda: _Client(None, []))
    assert s.get() == {"snapshots": []}


def test_read_error_raises_never_empty(monkeypatch):
    monkeypatch.setattr(s, "get_client", lambda: _Client(_Blob(boom=True), []))
    with pytest.raises(OSError):
        s.get()


def test_put_is_what_the_next_reader_sees(monkeypatch):
    calls, up = [], []
    monkeypatch.setattr(s, "get_client", lambda: _Client(_Blob({"snapshots": []}), calls))
    monkeypatch.setattr(s, "upload_json", lambda doc, path, label: up.append(path))
    new = {"snapshots": [{"run": "b"}]}
    s.put(new)
    assert s.get() is new and calls == [] and up == ["forecast_log.json"]
