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
    """OpenAI-compatible completions for NVIDIA's hosted API."""

    error_label = "Nvidia"


class Chat(BaseChat):
    def __init__(self, client: "Nvidia"):
        self.completions = Completions(client)


class Nvidia(OpenAICompatibleProvider):
    """
    OpenAI-compatible client for Nvidia NIM API.
    """

    required_auth = True
    AVAILABLE_MODELS = []

    @classmethod
    def get_models(cls, api_key: Optional[str] = None) -> List[str]:
        """Fetch available models from Nvidia API."""
        url = "https://integrate.api.nvidia.com/v1/models"
        try:
            # Use a temporary curl_cffi session for this class method
            temp_session = Session()
            headers = {}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

            response = temp_session.get(url, headers=headers, timeout=10)
            if response.status_code == 200:
                data = response.json()
                if isinstance(data, dict) and "data" in data:
                    return [model["id"] for model in data["data"] if "id" in model]
            return cls.AVAILABLE_MODELS
        except Exception:
            return cls.AVAILABLE_MODELS

    @classmethod
    def update_available_models(cls, api_key: Optional[str] = None):
        """Update the available models list from Nvidia API dynamically."""
        try:
            models = cls.get_models(api_key)
            if models and len(models) > 0:
                cls.AVAILABLE_MODELS = models
        except Exception:
            # Fallback to default models list if fetching fails
            pass

    def __init__(self, api_key: str, browser: str = "chrome", timeout: int = 30):
        if not api_key:
            raise ValueError("API key is required for Nvidia")

        # Start background model fetch (non-blocking)
        self._start_background_model_fetch(api_key)

        self.api_key = api_key
        self.timeout = timeout
        self.base_url = "https://integrate.api.nvidia.com/v1/chat/completions"
        self.session = Session()

        if LitAgent:
            agent = LitAgent()
            fingerprint = agent.generate_fingerprint(browser)
        else:
            fingerprint = {
                "accept_language": "en-US,en;q=0.9",
                "user_agent": LitAgent().random(),
            }

        self.headers = {
            "Accept": "application/json",
            "Accept-Language": fingerprint["accept_language"],
            "Content-Type": "application/json",
            "User-Agent": fingerprint.get("user_agent", ""),
            "Authorization": f"Bearer {api_key}",
        }
        self.session.headers.update(self.headers)
        self.chat = Chat(self)

    @property
    def models(self) -> SimpleModelList:
        return SimpleModelList(type(self).AVAILABLE_MODELS)


if __name__ == "__main__":
    # Example usage:
    # client = Nvidia(api_key="nvapi-...")
    # response = client.chat.completions.create(
    #     model="meta/llama-3.3-70b-instruct",
    #     messages=[{"role": "user", "content": "Hello!"}]
    # )
    # if isinstance(response, ChatCompletion):
    #     if response.choices[0].message and response.choices[0].message.content:
    #         print(response.choices[0].message.content)
    pass
