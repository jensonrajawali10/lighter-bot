import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lbot import alerts  # noqa: E402


@pytest.fixture(autouse=True)
def _alerts_clean(monkeypatch):
    monkeypatch.setattr(alerts, "BACKOFF_S", (0.01, 0.01))
    yield
    alerts._reset()
