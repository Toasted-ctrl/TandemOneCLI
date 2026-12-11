from dataclasses import dataclass
from typing import Dict, Optional

import requests

from tandemonecli.config.settings import tocli_settings


@dataclass(frozen=True)
class AvailableModels:
    """Container for available chat completion models organized by provider.

    Each provider maps its model IDs to their display names, in the order the API
    lists them. The ID is what the API needs; the name is what is shown.
    """

    providers: Dict[str, Dict[str, str]]

    def display_name(self, provider: str, model_id: str) -> str:
        """The display name of a model, or its ID if it has none."""
        return self.providers.get(provider, {}).get(model_id, model_id)

    def find_model(self, provider: str, typed: str) -> Optional[str]:
        """The ID of the provider's model with ``typed`` as its ID or display name.

        The ID must match exactly; the name in any case. None if there is no match.
        """
        models = self.providers.get(provider, {})
        if typed in models:
            return typed
        for model_id, name in models.items():
            if name.casefold() == typed.casefold():
                return model_id
        return None


def get_models(api_key: str) -> AvailableModels:
    """Fetch all available models and return only chat_completion models per provider."""

    headers: dict = {"X-API-Key": api_key}
    response = requests.get(
        url=f"{tocli_settings.SYNAPSE_API_URL}/api/v1/providers/models",
        headers=headers,
    )
    response.raise_for_status()
    data = response.json()

    # Extract the chat_completion models for each provider. Each model is an
    # object like {"model_id": "glm-5.4", "name": "GLM-5.4"}.
    providers_models = {}
    for provider_name, model_types in data["providers"].items():
        chat_models = model_types.get("chat_completion") or []
        if chat_models:
            providers_models[provider_name] = {
                m["model_id"]: m.get("name") or m["model_id"] for m in chat_models
            }

    return AvailableModels(providers=providers_models)
