from collections.abc import Callable
from unittest.mock import MagicMock

import pytest
import requests

from tandemonecli.startup import models as models_module
from tandemonecli.startup.models import AvailableModels, get_models


@pytest.fixture
def patch_get(monkeypatch, make_response) -> Callable[..., MagicMock]:
    """Patch ``requests.get`` to return the given JSON and status code."""

    def patch(json_data: dict, status_code: int = 200) -> MagicMock:
        mock = MagicMock(return_value=make_response(json_data, status_code))
        monkeypatch.setattr(models_module.requests, "get", mock)
        return mock

    return patch


def test_returns_chat_completion_models_per_provider(patch_get):
    patch_get(
        {
            "providers": {
                "openai": {
                    "chat_completion": [
                        {"model_id": "gpt-a", "name": "GPT-A"},
                        {"model_id": "gpt-b", "name": "GPT-B"},
                    ],
                    "vector_embedding": [{"model_id": "embed-a", "name": "EMBED-A"}],
                },
                "anthropic": {
                    "chat_completion": [{"model_id": "claude-a", "name": "CLAUDE-A"}]
                },
            }
        },
    )

    models = get_models("secret-key")

    assert models == AvailableModels(
        providers={
            "openai": {"gpt-a": "GPT-A", "gpt-b": "GPT-B"},
            "anthropic": {"claude-a": "CLAUDE-A"},
        }
    )


def test_skips_providers_without_chat_completion_models(patch_get):
    patch_get(
        {
            "providers": {
                "openai": {"chat_completion": [{"model_id": "gpt-a", "name": "GPT-A"}]},
                "embed-only": {
                    "vector_embedding": [{"model_id": "embed-a", "name": "EMBED-A"}]
                },
                "empty": {"chat_completion": []},
            }
        },
    )

    models = get_models("secret-key")

    assert models.providers == {"openai": {"gpt-a": "GPT-A"}}


def test_model_without_display_name_is_named_by_its_id(patch_get):
    patch_get(
        {
            "providers": {
                "openai": {
                    "chat_completion": [
                        {"model_id": "gpt-a", "name": None},
                        {"model_id": "gpt-b"},
                    ]
                }
            }
        },
    )

    models = get_models("secret-key")

    assert models.providers == {"openai": {"gpt-a": "gpt-a", "gpt-b": "gpt-b"}}


@pytest.mark.parametrize(
    ("typed", "expected"),
    [("gpt-a", "gpt-a"), ("GPT A", "gpt-a"), ("gpt a", "gpt-a"), ("GPT-A", None)],
)
def test_find_model_by_id_or_display_name(typed, expected):
    models = AvailableModels({"openai": {"gpt-a": "GPT A"}})

    assert models.find_model("openai", typed) == expected
    assert models.find_model("other", typed) is None


def test_display_name_falls_back_to_the_id():
    models = AvailableModels({"openai": {"gpt-a": "GPT A"}})

    assert models.display_name("openai", "gpt-a") == "GPT A"
    assert models.display_name("openai", "gone") == "gone"


def test_returns_empty_when_no_providers(patch_get):
    patch_get({"providers": {}})

    models = get_models("secret-key")

    assert models.providers == {}


def test_calls_models_endpoint_with_api_key_header(patch_get):
    mock_get = patch_get({"providers": {}})

    get_models(api_key="secret-key")

    mock_get.assert_called_once_with(
        url="https://synapse.test/api/v1/providers/models",
        headers={"X-API-Key": "secret-key"},
    )


def test_http_error_is_raised(patch_get):
    patch_get({}, status_code=500)

    with pytest.raises(requests.HTTPError):
        get_models("secret-key")
