from typing import Optional

from llm4free.browser_requests._http.exceptions import CurlError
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
    """OpenAI-compatible completions for Cerebras' inference API."""

    default_max_tokens = 40000
    default_top_p = 0.8
    error_label = "Cerebras"
    stream_error_suffix = "request"
    proxies_on_session = True
    count_prompt_tokens = False
    count_delta_tokens = False
    non_stream_delta_fallback = True
    non_stream_echo_ids = True
    non_stream_print_errors = True


class Chat(BaseChat):
    def __init__(self, client: "Cerebras"):
        self.completions = Completions(client)


class Cerebras(OpenAICompatibleProvider):
    required_auth = True
    AVAILABLE_MODELS = []

    @classmethod
    def get_models(cls, api_key: Optional[str] = None):
        """Fetch available models from Cerebras API."""
        if not api_key:
            raise Exception("API key required to fetch models")

        try:
            # Use a temporary curl_cffi session for this class method
            temp_session = Session()
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            }

            response = temp_session.get(
                "https://api.cerebras.ai/v1/models", headers=headers, impersonate="chrome120"
            )

            if response.status_code != 200:
                raise Exception(f"Failed to fetch models: HTTP {response.status_code}")

            data = response.json()
            if "data" in data and isinstance(data["data"], list):
                return [model["id"] for model in data["data"]]
            raise Exception("Invalid response format from API")

        except (CurlError, Exception) as e:
            raise Exception(f"Failed to fetch models: {str(e)}")

    def __init__(self, browser: str = "chrome", api_key: Optional[str] = None):
        if not api_key:
            raise ValueError("API key is required for Cerebras")
        # Defer model fetch to background to avoid blocking initialization
        # The API requires api_key for fetching models, passed via background worker
        self._start_background_model_fetch(api_key=api_key)
        self.timeout = None
        self.base_url = "https://api.cerebras.ai/v1/chat/completions"
        self.session = Session()
        agent = LitAgent()
        fingerprint = agent.generate_fingerprint(browser)
        self.headers = {
            "Accept": fingerprint["accept"],
            "Accept-Language": fingerprint["accept_language"],
            "Content-Type": "application/json",
            "User-Agent": fingerprint.get("user_agent", ""),
            "Sec-CH-UA": fingerprint.get("sec_ch_ua", ""),
            "Sec-CH-UA-Mobile": "?0",
            "Sec-CH-UA-Platform": f'"{fingerprint.get("platform", "")}"',
            "Authorization": f"Bearer {api_key}",
        }
        self.session.headers.update(self.headers)
        self.chat = Chat(self)

    @property
    def models(self) -> SimpleModelList:
        return SimpleModelList(type(self).AVAILABLE_MODELS)


if __name__ == "__main__":
    # Requires API key
    client = Cerebras(api_key="csk-***************************")
    response = client.chat.completions.create(
        model="qwen-3-235b-a22b-instruct-2507",
        messages=[{"role": "user", "content": "Hello, how are you?"}],
        max_tokens=1000,
        stream=False,
    )
    if isinstance(response, ChatCompletion):
        if response.choices[0].message and response.choices[0].message.content:
            print(response.choices[0].message.content)
