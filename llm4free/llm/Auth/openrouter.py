from typing import List, Optional

from llm4free.browser_requests._http.compat import Session

from llm4free.litagent import LitAgent
from llm4free.llm.base import (
    BaseChat,
    OpenAICompatCompletions,
    OpenAICompatibleProvider,
    SimpleModelList,
)


class Completions(OpenAICompatCompletions):
    """OpenAI-compatible completions for the OpenRouter API."""

    error_label = "OpenRouter"
    stream_via_module = True
    delta_content_keys = ("content", "reasoning_content")
    non_stream_tool_calls = True
    format_tools_payload = True


class Chat(BaseChat):
    def __init__(self, client: "OpenRouter"):
        self.completions = Completions(client)


class OpenRouter(OpenAICompatibleProvider):
    """
    OpenAI-compatible client for OpenRouter API.

    Requires an API key from https://openrouter.ai/keys
    """

    required_auth = True
    AVAILABLE_MODELS = []
    supports_tools = True
    supports_tool_choice = True

    @classmethod
    def get_models(cls, api_key: Optional[str] = None) -> List[str]:
        """Fetch available models from OpenRouter."""
        url = "https://openrouter.ai/api/v1/models"
        try:
            # Use a temporary curl_cffi session for this class method
            temp_session = Session()
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            headers["Content-Type"] = "application/json"

            response = temp_session.get(url, headers=headers, timeout=10)
            if response.status_code == 200:
                data = response.json()
                if isinstance(data, dict) and "data" in data:
                    return [model["id"] for model in data["data"] if "id" in model]
                return [model["id"] for model in data if "id" in model]
            return cls.AVAILABLE_MODELS
        except Exception:
            return cls.AVAILABLE_MODELS

    @classmethod
    def update_available_models(cls, api_key: Optional[str] = None):
        """Update the available models list from OpenRouter API dynamically."""
        try:
            models = cls.get_models(api_key)
            if models and len(models) > 0:
                cls.AVAILABLE_MODELS = models
        except Exception:
            # Fallback to default models list if fetching fails
            pass

    def __init__(self, api_key: str, browser: str = "chrome", timeout: int = 30):
        if not api_key:
            raise ValueError("API key is required for OpenRouter")

        # Defer model fetch to background to avoid blocking initialization
        self._start_background_model_fetch(api_key=api_key)

        self.api_key = api_key
        self.timeout = timeout
        self.base_url = "https://openrouter.ai/api/v1/chat/completions"
        self.session = Session()

        agent = LitAgent()
        fingerprint = agent.generate_fingerprint(browser)

        self.headers = {
            "Accept": fingerprint["accept"],
            "Accept-Language": fingerprint["accept_language"],
            "Content-Type": "application/json",
            "User-Agent": fingerprint.get("user_agent", ""),
            "Authorization": f"Bearer {api_key}",
            "Sec-CH-UA": fingerprint.get("sec_ch_ua", ""),
            "Sec-CH-UA-Mobile": "?0",
            "Sec-CH-UA-Platform": f'"{fingerprint.get("platform", "")}"',
        }
        self.session.headers.update(self.headers)
        self.chat = Chat(self)

    @property
    def models(self) -> SimpleModelList:
        return SimpleModelList(type(self).AVAILABLE_MODELS)


if __name__ == "__main__":
    # Example usage:
    # client = OpenRouter(api_key="sk-or-v1-...")
    # response = client.chat.completions.create(
    #     model="openai/gpt-4o-mini",
    #     messages=[{"role": "user", "content": "Hello!"}]
    # )
    # if not isinstance(response, Generator):
    #     print(response.choices[0].message.content)
    pass
