
import pytest


@pytest.fixture(autouse=True)
def _no_writes_to_home(tmp_path, monkeypatch):
    """Reports default to ~/log-reports; tests must never write there."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    yield
