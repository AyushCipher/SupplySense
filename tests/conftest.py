import os
import pathlib
import sys

# Tests must never call a real model or service. Blank the keys BEFORE any module
# loads .env (load_env only sets variables that are not already set), and block
# outbound network calls for the whole session.
os.environ["GEMINI_API_KEY"] = ""
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", "")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import urllib.request  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def blocked(*a, **k):
        raise RuntimeError("network access is blocked in tests")
    monkeypatch.setattr(urllib.request, "urlopen", blocked)
