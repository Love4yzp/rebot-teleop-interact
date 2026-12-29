"""Shared pytest fixtures for offline test isolation."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _disable_default_action_seeding_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default tests to empty libraries; seed tests clear/override explicitly."""
    monkeypatch.setenv("REBOT_SEED_DEFAULT_ACTIONS", "0")
