"""Tests marked library(...) check a particular collection; without those papers or books they are skipped."""
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent


def pytest_configure(config):
    config.addinivalue_line("markers", "library(*files): needs these files of the library, or any three papers if none is named")


def pytest_runtest_setup(item):
    m = item.get_closest_marker("library")
    if m is None:
        return
    ok = all((ROOT / f).exists() for f in m.args) if m.args else len(list((ROOT / "papers").glob("*.md"))) >= 3
    if not ok:
        pytest.skip("needs papers that are not in this library")
