import json
import os
import time
from typing import Any, List, Optional

from pydantic import BaseModel, Field


class ImageData(BaseModel):
    url: Optional[str] = None
    b64_json: Optional[str] = None


class ImageResponse(BaseModel):
    created: int = Field(default_factory=lambda: int(time.time()))
    data: List[ImageData]


def load_cookies_file(cookies_file: str, session: Any, provider_label: str = "provider") -> None:
    """Load cookies from a JSON file into an HTTP session.

    Supports both Netscape format (list of cookie objects) and a simple
    ``{name: value}`` dict.

    Args:
        cookies_file: Path to cookies.json.
        session: Session whose ``.cookies`` receives the values.
        provider_label: Provider name used in error messages.

    Raises:
        FileNotFoundError: If the file does not exist.
        ValueError: If the JSON shape is unsupported.
        json.JSONDecodeError: If the file is not valid JSON.
    """
    if not os.path.exists(cookies_file):
        raise FileNotFoundError(
            f"Cookies file not found: {cookies_file}. "
            f"Please export your {provider_label} cookies to a cookies.json file. "
            "You can export cookies from your browser's developer tools."
        )

    try:
        with open(cookies_file, "r", encoding="utf-8") as f:
            cookies_data = json.load(f)
    except json.JSONDecodeError as e:
        raise json.JSONDecodeError(
            f"Invalid JSON in cookies file: {cookies_file}", e.doc, e.pos
        )

    if isinstance(cookies_data, list):
        for cookie in cookies_data:
            if cookie.get("name") and cookie.get("value"):
                try:
                    session.cookies.set(cookie["name"], cookie["value"])
                except Exception:
                    pass
    elif isinstance(cookies_data, dict):
        for name, value in cookies_data.items():
            try:
                session.cookies.set(name, value)
            except Exception:
                pass
    else:
        raise ValueError(
            "Invalid cookies format. Expected a list (Netscape format) "
            "or dict (simple format)."
        )
