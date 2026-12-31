import json
import re
from html import unescape
from typing import Any, Union
from urllib.parse import unquote

from .exceptions import LLM4FreeE

REGEX_STRIP_TAGS = re.compile("<.*?>")


def json_loads(obj: Union[str, bytes]) -> Any:
    """Deserialize JSON string to Python object.

    Args:
        obj: JSON string or bytes to deserialize

    Returns:
        Deserialized Python object

    Raises:
        LLM4FreeE: If deserialization fails
    """
    try:
        return json.loads(obj)
    except Exception as ex:
        raise LLM4FreeE(f"{type(ex).__name__}: {ex}") from ex


def _extract_vqd(html_bytes: bytes, keywords: str) -> str:
    """Extract vqd from html bytes."""
    for c1, c1_len, c2 in (
        (b'vqd="', 5, b'"'),
        (b"vqd=", 4, b"&"),
        (b"vqd='", 5, b"'"),
    ):
        try:
            start = html_bytes.index(c1) + c1_len
            end = html_bytes.index(c2, start)
            return html_bytes[start:end].decode()
        except ValueError:
            pass
    raise LLM4FreeE(f"_extract_vqd() {keywords=} Could not extract vqd.")


def _normalize(raw_html: str) -> str:
    """Strip HTML tags from the raw_html string."""
    return unescape(REGEX_STRIP_TAGS.sub("", raw_html)) if raw_html else ""


def _normalize_url(url: str) -> str:
    """Unquote URL and replace spaces with '+'."""
    return unquote(url.replace(" ", "+")) if url else ""
