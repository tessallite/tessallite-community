"""The value-and-name chart selector is deleted; presentation comes from C8–C10."""
from __future__ import annotations

import pytest


def test_selector_module_is_removed():
    with pytest.raises((ModuleNotFoundError, ImportError)):
        from src.charts import selector  # noqa: F401
