"""Fixtures for the catalog-driven provider tests."""

from __future__ import annotations

from typing import Any, Dict

import pytest


@pytest.fixture
def catalog_entry() -> Dict[str, Any]:
    """A minimal catalog entry used to exercise parsing and registration."""
    return {
        "slug": "unit-test-provider",
        "class_name": "UnitTestProvider",
        "display_name": "Unit Test",
        "description": "Provider used by the catalog tests.",
        "family": "openai_compat",
        "base_url": "https://unit-test.example/v1/chat/completions",
        "models_url": "https://unit-test.example/v1/models",
        "api_key_env": "UNIT_TEST_API_KEY",
        "timeout": 12,
        "known_models": ["unit-model-a", "unit-model-b"],
        "supports_tools": True,
        "supports_vision": True,
        "supports_thinking": False,
        "headers": {"X-Unit-Test": "1"},
        "fetch_models": True,
        "transport": {
            "error_label": "UnitTest",
            "impersonate": "chrome120",
            "default_max_tokens": 512,
            "default_top_p": 0.5,
        },
        "model_parser": {
            "array_path": "data",
            "id_field": "id",
            "context_field": "context_length",
            "cooldown_minutes": 5,
        },
    }
