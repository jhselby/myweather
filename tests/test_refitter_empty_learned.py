from refitter.tables import TABLES, _guard


def test_learned_selector_may_publish_empty():
    prev = {"generated_at": "2026-12-22", "cells": [1]}
    new = {"generated_at": "2026-12-24", "cells": []}
    assert _guard(lambda t: None, "generated_at", lambda t: len(t["cells"]), "any")(new, prev) is None
    assert any(t["name"] == "l1_learned_selector_curated.json" for t in TABLES)
