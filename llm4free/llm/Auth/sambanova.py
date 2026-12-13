"""
Sambanova OpenAI-compatible provider.
https://api.sambanova.ai/v1/chat/completions
"""

from typing import List, Optional

from llm4free.browser_requests._http.compat import Session

from llm4free.litagent import LitAgent
from llm4free.llm.base import (
    BaseChat,
    OpenAICompatCompletions,
    OpenAICompatibleProvider,
    SimpleModelList,
)
from llm4free.llm.utils import (
    ChatCompletion,
)


class Completions(OpenAICompatCompletions):
    """OpenAI-compatible completions for SambaNova's cloud API."""

    default_max_tokens = 4096
    error_label = "Sambanova"
    count_prompt_tokens = False
    count_delta_tokens = False
    non_stream_delta_fallback = True
    non_stream_echo_ids = True
    catch_curl_errors = True


class Chat(BaseChat):
    def __init__(self, client: "Sambanova"):
        self.completions = Completions(client)


class Sambanova(OpenAICompatibleProvider):
    """
    OpenAI-compatible client for Sambanova API.
    Requires API key from https://cloud.sambanova.ai/
    """

    required_auth = True

    AVAILABLE_MODELS = []

    @classmethod
    def get_models(cls, api_key: Optional[str] = None) -> List[str]:
        """Fetch available models from Sambanova API."""
        if not api_key:
            raise ValueError("API key is required to fetch models.")

        try:
            temp_session = Session()
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            }

            response = temp_session.get(
                "https://api.sambanova.ai/v1/models", headers=headers, impersonate="chrome120"
            )

            if response.status_code == 200:
                data = response.json()
                if "data" in data and isinstance(data["data"], list):
                    return [model["id"] for model in data["data"] if "id" in model]

            return cls.AVAILABLE_MODELS

        except Exception:
            return cls.AVAILABLE_MODELS

    def __init__(self, api_key: str, timeout: int = 60, browser: str = "chrome"):
        """
        Initialize the Sambanova OpenAI-compatible client.

        Args:
            api_key: Your Sambanova API key (required)
            timeout: Request timeout in seconds
            browser: Browser type for fingerprinting
        """
        if not api_key:
            raise ValueError("API key is required for Sambanova")

        self.api_key = api_key
        self.timeout = timeout
        self.base_url = "https://api.sambanova.ai/v1/chat/completions"

        self.session = Session()

        # Generate browser fingerprint
        if LitAgent:
            agent = LitAgent()
            fingerprint = agent.generate_fingerprint(browser)
            self.headers = {
                "Accept": fingerprint.get("accept", "*/*"),
                "Accept-Language": fingerprint.get("accept_language", "en-US,en;q=0.9"),
                "Content-Type": "application/json",
                "User-Agent": fingerprint.get("user_agent", ""),
                "Sec-CH-UA": fingerprint.get("sec_ch_ua", ""),
                "Sec-CH-UA-Mobile": "?0",
                "Sec-CH-UA-Platform": f'"{fingerprint.get("platform", "Windows")}"',
                "Authorization": f"Bearer {api_key}",
            }
        else:
            self.headers = {
                "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            }

        self.session.headers.update(self.headers)

        # Update models list dynamically
        self.update_available_models(api_key)

        # Initialize chat interface
        self.chat = Chat(self)

    @classmethod
    def update_available_models(cls, api_key: Optional[str] = None):
        """Update the available models list from Sambanova API."""
        if api_key:
            models = cls.get_models(api_key)
            if models:
                cls.AVAILABLE_MODELS = models

    @property
    def models(self) -> SimpleModelList:
        return SimpleModelList(type(self).AVAILABLE_MODELS)


if __name__ == "__main__":
    # Example usage - requires API key
    import os

    api_key = os.environ.get("SAMBANOVA_API_KEY", "")
    if not api_key:
        print("Set SAMBANOVA_API_KEY environment variable to test")
    else:
        client = Sambanova(api_key=api_key)
        print(f"Available models: {client.models.list()}")

        # Test non-streaming
        response = client.chat.completions.create(
            model="Meta-Llama-3.1-8B-Instruct",
            messages=[{"role": "user", "content": "Hello!"}],
            max_tokens=100,
            stream=False,
        )
        if isinstance(response, ChatCompletion):
            message = response.choices[0].message if response.choices else None
            print(f"Response: {message.content if message else ''}")
        else:
            print(f"Response: {response}")

        # Test streaming
        print("\nStreaming response:")
        stream_resp = client.chat.completions.create(
            model="Meta-Llama-3.1-8B-Instruct",
            messages=[{"role": "user", "content": "Say hello briefly"}],
            max_tokens=100,
            stream=True,
        )
        if hasattr(stream_resp, "__iter__") and not isinstance(
            stream_resp, (str, bytes, ChatCompletion)
        ):
            for chunk in stream_resp:
                delta = chunk.choices[0].delta if chunk.choices else None
                if delta and delta.content:
                    print(delta.content, end="", flush=True)
        else:
            print(stream_resp)
        print()
