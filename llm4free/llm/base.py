import json
import re
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from functools import wraps
from typing import (
    Any,
    Callable,
    Dict,
    Generator,
    Iterable,
    List,
    Literal,
    NoReturn,
    Optional,
    Sequence,
    TypedDict,
    Union,
    cast,
    overload,
)

from llm4free.browser_requests._http import compat as requests
from litprinter import ic

from llm4free.AIbase import ModelList, SimpleModelList  # noqa: F401 (re-exported to providers)

# Import the utils for response structures
from llm4free.browser_requests._http.exceptions import CurlError
from llm4free.llm.utils import (
    ChatCompletion,
    ChatCompletionChunk,
    ChatCompletionMessage,
    Choice,
    ChoiceDelta,
    CompletionUsage,
    ToolCall,
    count_tokens,
)
from llm4free.model_fetcher import BackgroundModelFetcher

DEFAULT_TIMEOUT = (10.0, 30.0)  # (connect, read) in seconds


# Define tool-related structures
class ToolDefinition(TypedDict):
    """Definition of a tool that can be called by the AI"""

    type: str
    function: Dict[str, Any]


class FunctionParameters(TypedDict):
    """Parameters for a function"""

    type: str
    properties: Dict[str, Dict[str, Any]]
    required: List[str]


class FunctionDefinition(TypedDict):
    """Definition of a function that can be called by the AI"""

    name: str
    description: str
    parameters: FunctionParameters


@dataclass
class Tool:
    """Tool class that can be passed to the provider"""
    name: str
    description: str
    parameters: Dict[str, Dict[str, Any]]
    required_params: Optional[List[str]] = None
    implementation: Optional[Callable] = None

    def to_dict(self) -> ToolDefinition:
        """Convert to OpenAI tool definition format"""
        function_def = {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": self.parameters,
                "required": self.required_params or list(self.parameters.keys()),
            },
        }

        return {"type": "function", "function": function_def}

    def execute(self, arguments: Dict[str, Any]) -> Any:
        """Execute the tool with the given arguments"""
        if not self.implementation:
            return f"Tool '{self.name}' does not have an implementation."

        try:
            return self.implementation(**arguments)
        except Exception as e:
            ic.configureOutput(prefix="ERROR| ")
            ic(f"Error executing tool '{self.name}': {str(e)}")
            return f"Error executing tool '{self.name}': {str(e)}"


# Tool definitions may be OpenAI-style dicts, ``Tool`` objects, or a mix.
# A ``list[dict[str, Any]]`` is not assignable to
# ``list[Union[Tool, dict[str, Any]]]`` because lists are invariant, so the
# public parameter stays loose and each entry is validated at runtime.
ToolList = Optional[List[Any]]


class BaseCompletions(ABC):
    @overload
    def create(
        self,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int] = None,
        stream: Literal[True],
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        tools: ToolList = None,
        tool_choice: Optional[Union[str, Dict[str, Any]]] = None,
        timeout: Optional[int] = None,
        proxies: Optional[dict] = None,
        **kwargs: Any,
    ) -> Generator[ChatCompletionChunk, None, None]: ...

    @overload
    def create(
        self,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int] = None,
        stream: Literal[False] = False,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        tools: ToolList = None,
        tool_choice: Optional[Union[str, Dict[str, Any]]] = None,
        timeout: Optional[int] = None,
        proxies: Optional[dict] = None,
        **kwargs: Any,
    ) -> ChatCompletion: ...

    @overload
    def create(
        self,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int] = None,
        stream: bool = False,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        tools: ToolList = None,
        tool_choice: Optional[Union[str, Dict[str, Any]]] = None,
        timeout: Optional[int] = None,
        proxies: Optional[dict] = None,
        **kwargs: Any,
    ) -> Any: ...

    @abstractmethod
    def create(
        self,
        *,
        model: str,
        messages: List[Dict[str, Any]],  # Changed to Any to support complex message structures
        max_tokens: Optional[int] = None,
        stream: bool = False,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        tools: ToolList = None,  # Support for tool definitions
        tool_choice: Optional[
            Union[str, Dict[str, Any]]
        ] = None,  # Support for tool_choice parameter
        timeout: Optional[int] = None,
        proxies: Optional[dict] = None,
        **kwargs: Any,
    ) -> Any:
        """
        Abstract method to create chat completions with tool support.

        Args:
            model: The model to use for completion
            messages: List of message dictionaries
            max_tokens: Maximum number of tokens to generate
            stream: Whether to stream the response
            temperature: Sampling temperature
            top_p: Nucleus sampling parameter
            tools: List of tool definitions available for the model to use
            tool_choice: Control over which tool the model should use
            **kwargs: Additional model-specific parameters

        Returns:
            Either a completion object or a generator of completion chunks if streaming
        """
        raise NotImplementedError

    def format_tool_calls(self, tools: List[Union[Tool, Dict[str, Any]]]) -> List[Dict[str, Any]]:
        """Convert tools to the format expected by the provider"""
        formatted_tools = []

        for tool in tools:
            if isinstance(tool, Tool):
                formatted_tools.append(tool.to_dict())
            elif isinstance(tool, dict):
                # Assume already formatted correctly
                formatted_tools.append(tool)
            else:
                ic.configureOutput(prefix="WARNING| ")
                ic(f"Skipping invalid tool type: {type(tool)}")

        return cast(List[Dict[str, Any]], formatted_tools)

    def process_tool_calls(
        self, tool_calls: List[Dict[str, Any]], available_tools: Dict[str, Tool]
    ) -> List[Dict[str, Any]]:
        """
        Process tool calls and execute the relevant tools.

        Args:
            tool_calls: List of tool calls from the model
            available_tools: Dictionary mapping tool names to their implementations

        Returns:
            List of results from executing the tools
        """
        results = []

        for call in tool_calls:
            try:
                function_call = call.get("function", {})
                tool_name = function_call.get("name")
                arguments_str = function_call.get("arguments", "{}")

                # Parse arguments
                try:
                    if isinstance(arguments_str, str):
                        arguments = json.loads(arguments_str)
                    else:
                        arguments = arguments_str
                except json.JSONDecodeError:
                    results.append(
                        {
                            "tool_call_id": call.get("id"),
                            "result": f"Error: Could not parse arguments JSON: {arguments_str}",
                        }
                    )
                    continue

                # Execute the tool if available
                if tool_name in available_tools:
                    tool_result = available_tools[tool_name].execute(arguments)
                    results.append({"tool_call_id": call.get("id"), "result": str(tool_result)})
                else:
                    results.append(
                        {
                            "tool_call_id": call.get("id"),
                            "result": f"Error: Tool '{tool_name}' not found.",
                        }
                    )
            except Exception as e:
                ic.configureOutput(prefix="ERROR| ")
                ic(f"Error processing tool call: {str(e)}")
                results.append(
                    {
                        "tool_call_id": call.get("id", "unknown"),
                        "result": f"Error processing tool call: {str(e)}",
                    }
                )

        return results

    _TOOL_INVOKE_RE = re.compile(
        r"<invoke>\s*<tool_name>(.*?)</tool_name>\s*<parameters>(.*?)</parameters>\s*</invoke>",
        re.DOTALL,
    )
    # Lenient fallbacks for models that wrap the block or mismatch closing tags
    _TOOL_INVOKE_BLOCK_RE = re.compile(r"<invoke>(.*?)(?:</invoke>|$)", re.DOTALL)
    _TOOL_NAME_RE = re.compile(r"<tool_name>(.*?)</tool_name>", re.DOTALL)
    _TOOL_PARAMS_RE = re.compile(
        r"<parameters>(.*?)(?:</parameters>|</tool_name>|</invoke>|$)", re.DOTALL
    )
    _TOOL_CALL_JSON_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)
    _TRAILING_TAG_RE = re.compile(r"</[^>]+>\s*$")

    def format_tools_for_prompt(self, tools: Optional[List[Tool]] = None) -> str:
        """Format tool definitions as an XML instruction block for the prompt.

        Injects tool definitions as XML instructions so the model knows how
        to call tools using the ``<invoke>`` format.
        """
        tool_list = tools or []
        if not tool_list:
            return ""

        parts = [
            "# Tools",
            "",
            "You may call one or more functions to assist with the user query.",
            "",
            "For each function call, output EXACTLY the following XML block:",
            "",
            "<invoke>",
            "  <tool_name>$TOOL_NAME</tool_name>",
            "  <parameters>$JSON_ARGUMENTS</parameters>",
            "</invoke>",
            "",
            "Where `$JSON_ARGUMENTS` is a valid JSON object of arguments.",
            "Output one `<invoke>...</invoke>` block per tool call.",
            "Emit the block directly: do not wrap it in `<tool_call>`, markdown",
            "fences, or any other tags, and do not add commentary inside it.",
            "If no tool is needed, respond normally without any `<invoke>` blocks.",
            "",
            "Example:",
            '<invoke><tool_name>TOOL_NAME</tool_name><parameters>{"argument": "value"}</parameters></invoke>',
            "",
            "Here are the available tools:",
            "",
        ]

        for tool in tool_list:
            parts.append(f"## {tool.name}")
            parts.append(f"Description: {tool.description}")
            parts.append("Parameters:")
            if tool.parameters:
                for pname, pinfo in tool.parameters.items():
                    ptype = pinfo.get("type", "any")
                    pdesc = pinfo.get("description", "")
                    req = tool.required_params is None or pname in (tool.required_params or [])
                    tag = " (required)" if req else " (optional)"
                    parts.append(f"  - {pname} ({ptype}){tag}: {pdesc}")
            else:
                parts.append("  (none)")
            parts.append("")

        return "\n".join(parts)

    @staticmethod
    def _parse_tool_arguments(raw: str) -> Optional[Dict[str, Any]]:
        """Parse tool arguments, tolerating tags and prose around the JSON."""
        raw = BaseCompletions._TRAILING_TAG_RE.sub("", raw.strip()).strip()
        if not raw:
            return {}

        candidates = [raw]
        start, end = raw.find("{"), raw.rfind("}")
        if start != -1 and end > start:
            candidates.append(raw[start : end + 1])

        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
        return None

    @staticmethod
    def extract_tool_calls(text: str) -> Optional[List[Dict[str, Any]]]:
        """Parse tool calls from LLM response text.

        Accepts the canonical ``<invoke>`` XML format plus variants some models
        emit: wrapped in ``<tool_call>`` tags, mismatched closing tags, or a
        ``<tool_call>{"name": ..., "arguments": {...}}</tool_call>`` JSON block.

        Returns:
            A list of ``{"name": ..., "arguments": ...}`` dicts, or ``None``
            when the response contains no usable tool calls.
        """
        calls: List[Dict[str, Any]] = []

        for block in BaseCompletions._TOOL_INVOKE_BLOCK_RE.findall(text):
            name_match = BaseCompletions._TOOL_NAME_RE.search(block)
            if not name_match:
                continue
            args_match = BaseCompletions._TOOL_PARAMS_RE.search(block)
            raw_args = args_match.group(1) if args_match else ""
            args = BaseCompletions._parse_tool_arguments(raw_args)
            if args is None:
                continue
            calls.append({"name": name_match.group(1).strip(), "arguments": args})

        if not calls:
            for raw_json in BaseCompletions._TOOL_CALL_JSON_RE.findall(text):
                try:
                    payload = json.loads(raw_json)
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue
                function = payload.get("function", payload)
                name = function.get("name")
                if not name:
                    continue
                args = function.get("arguments", {})
                if isinstance(args, str):
                    args = BaseCompletions._parse_tool_arguments(args)
                if not isinstance(args, dict):
                    continue
                calls.append({"name": name, "arguments": args})

        return calls or None

    @staticmethod
    def format_tool_results_xml(results: List[Dict[str, Any]]) -> str:
        """Format tool results as ``<tool_result>`` XML blocks."""
        parts: List[str] = []
        for r in results:
            parts.append(
                f"<tool_result>\n"
                f"  <tool_name>{r['tool_name']}</tool_name>\n"
                f"  <result>{r['result']}</result>\n"
                f"</tool_result>"
            )
        return "\n".join(parts)

    @staticmethod
    def _format_tool_call_for_prompt(call: Any) -> str:
        """Render a tool call (dict or ToolCall) in the XML prompt format."""
        if isinstance(call, dict):
            function = call.get("function", {})
            name = function.get("name", "unknown")
            arguments = function.get("arguments", "{}")
        else:
            function = getattr(call, "function", None)
            name = getattr(function, "name", "unknown")
            arguments = getattr(function, "arguments", "{}")
        return (
            f"<invoke><tool_name>{name}</tool_name>"
            f"<parameters>{arguments}</parameters></invoke>"
        )

    @classmethod
    def _normalize_messages_for_prompt(
        cls, messages: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Convert OpenAI tool messages into plain text for non-native providers.

        Providers on the XML tool loop often ignore ``role: "tool"`` messages
        and assistant ``tool_calls`` fields. Rendering both as text keeps the
        tool result visible to the model on the follow-up turn.
        """
        normalized: List[Dict[str, Any]] = []

        for message in messages:
            role = message.get("role")

            if role == "tool":
                call_id = message.get("tool_call_id", "unknown")
                content = message.get("content", "")
                normalized.append(
                    {
                        "role": "user",
                        "content": f"Tool result (call_id={call_id}):\n{content}",
                    }
                )
                continue

            tool_calls = message.get("tool_calls")
            if role == "assistant" and tool_calls:
                call_text = "\n".join(
                    cls._format_tool_call_for_prompt(call) for call in tool_calls
                )
                content = message.get("content") or ""
                normalized_message = {
                    key: value for key, value in message.items() if key != "tool_calls"
                }
                normalized_message["content"] = (
                    f"{content}\n{call_text}".strip() if content else call_text
                )
                normalized.append(normalized_message)
                continue

            normalized.append(message)

        return normalized

    def _run_non_native_tool_loop(
        self,
        original_create: Callable[..., Any],
        *,
        model: str,
        messages: List[Dict[str, Any]],
        tools: ToolList = None,
        stream: bool = False,
        **kwargs: Any,
    ) -> Any:
        """Inject tool definitions as XML prompt, call the model once, and
        return a native OpenAI-format ``ChatCompletion`` with ``tool_calls``
        populated — exactly like a native tool-supporting provider would.

        The caller is responsible for executing the tools and making a
        follow-up call to get the final answer (standard OpenAI pattern).

        Args:
            original_create: The provider's actual ``create()`` method.
            model: Model name.
            messages: Conversation messages.
            tools: Tool definitions.
            stream: Disabled when tools are present.
            **kwargs: Extra arguments forwarded to ``original_create``.
        """
        # Parse tools into Tool objects
        from llm4free.llm.utils import ToolCall, ToolFunction

        tool_objects: List[Tool] = []
        for t in tools or []:
            if isinstance(t, Tool):
                tool_objects.append(t)
                continue

            if not isinstance(t, dict):
                # Accept Tool dataclasses from llm4free.AIbase (a separate
                # class) and any object exposing an OpenAI-style to_dict().
                to_dict = getattr(t, "to_dict", None)
                if not callable(to_dict):
                    ic.configureOutput(prefix="WARNING| ")
                    ic(f"Skipping invalid tool type: {type(t)}")
                    continue
                t = to_dict()

            fn = t.get("function", t)
            parameters = fn.get("parameters") or {}
            tool_objects.append(
                Tool(
                    name=fn.get("name", "unknown"),
                    description=fn.get("description", ""),
                    parameters=parameters.get("properties", {}),
                    required_params=parameters.get("required"),
                )
            )

        if stream:
            ic("stream=True is ignored in non-native tool loop")
            stream = False

        # Inject tool definitions into the first system message (or prepend one)
        tool_block = self.format_tools_for_prompt(tool_objects)
        working_messages = self._normalize_messages_for_prompt(messages)
        if tool_block:
            if working_messages and working_messages[0].get("role") == "system":
                working_messages[0] = {
                    **working_messages[0],
                    "content": tool_block + "\n\n" + (working_messages[0].get("content") or ""),
                }
            else:
                working_messages = [{"role": "system", "content": tool_block}, *working_messages]

        response = original_create(
            model=model,
            messages=working_messages,
            stream=False,
            **kwargs,
        )

        text = ""
        if hasattr(response, "choices") and response.choices:
            msg = response.choices[0].message
            text = msg.content if hasattr(msg, "content") else (msg.get("content") or "")
        elif isinstance(response, dict):
            text = (response.get("choices") or [{}])[0].get("message", {}).get("content", "")

        calls = self.extract_tool_calls(text)
        if not calls:
            return response

        # Build native ToolCall list
        tool_calls: List[ToolCall] = []
        for call in calls:
            tool_calls.append(
                ToolCall(
                    id=f"call_{uuid.uuid4().hex}",
                    type="function",
                    function=ToolFunction(
                        name=call["name"],
                        arguments=json.dumps(call["arguments"]),
                    ),
                )
            )

        # Return a new ChatCompletion with native tool_calls format

        from llm4free.llm.utils import ChatCompletion, ChatCompletionMessage, Choice

        orig_choice = response.choices[0]
        new_message = ChatCompletionMessage(
            role="assistant",
            content=None,
            tool_calls=tool_calls,
        )
        new_choice = Choice(
            index=0,
            message=new_message,
            finish_reason="tool_calls",
            logprobs=getattr(orig_choice, "logprobs", None),
        )
        return ChatCompletion(
            id=getattr(response, "id", f"chatcmpl-{uuid.uuid4().hex}"),
            choices=[new_choice],
            created=getattr(response, "created", int(time.time())),
            model=getattr(response, "model", model),
            usage=getattr(response, "usage", None),
            system_fingerprint=getattr(response, "system_fingerprint", None),
        )


class OpenAICompatCompletions(BaseCompletions):
    """OpenAI-compatible ``/chat/completions`` plumbing shared by providers.

    JSON providers differ only in transport details and small response-mapping
    quirks, so those are expressed as class attributes instead of copied
    implementations:

    Attributes:
        default_max_tokens: Fallback ``max_tokens`` for :meth:`create`.
        default_top_p: Fallback ``top_p`` for :meth:`create`.
        error_label: Provider name used in raised ``IOError`` messages.
        post_impersonate: curl_cffi profile for the POST call (``None`` to omit).
        stream_via_module: Stream through the module-level compat client rather
            than ``client.session``.
        proxies_on_session: Push ``proxies`` into ``client.session.proxies``
            instead of passing them per request.
        count_prompt_tokens: Count prompt tokens locally before parsing.
        count_delta_tokens: Count tokens per streamed delta (else one per chunk).
        delta_content_keys: Keys checked, in order, for streamed text.
        non_stream_delta_fallback: Accept ``delta`` payloads in non-stream mode.
        non_stream_tool_calls: Propagate ``tool_calls`` in non-stream responses.
        non_stream_echo_ids: Reuse request id/created time over payload ids.
        non_stream_print_errors: Print errors before raising.
        catch_curl_errors: Report ``CurlError`` separately.
        format_tools_payload: Normalize ``tools`` with :meth:`format_tool_calls`.
    """

    default_max_tokens: Optional[int] = 2048
    default_top_p: Optional[float] = 0.9
    error_label: str = "provider"
    stream_error_suffix: str = "stream request"
    non_stream_error_suffix: str = "non-stream request"
    post_impersonate: Optional[str] = "chrome120"
    stream_via_module: bool = False
    proxies_on_session: bool = False
    count_prompt_tokens: bool = True
    count_delta_tokens: bool = True
    delta_content_keys: Sequence[str] = ("content",)
    non_stream_delta_fallback: bool = False
    non_stream_tool_calls: bool = False
    non_stream_echo_ids: bool = False
    non_stream_print_errors: bool = False
    catch_curl_errors: bool = False
    format_tools_payload: bool = False

    def __init__(self, client: Any) -> None:
        self._client = client

    def create(
        self,
        *,
        model: str,
        messages: List[Dict[str, str]],
        max_tokens: Optional[int] = None,
        stream: bool = False,
        temperature: Optional[float] = 0.7,
        top_p: Optional[float] = None,
        timeout: Optional[int] = None,
        proxies: Optional[Dict[str, str]] = None,
        tools: Optional[List[Any]] = None,
        tool_choice: Optional[Union[str, Dict[str, Any]]] = None,
        **kwargs: Any,
    ) -> Any:
        """Create a chat completion, streaming or not."""
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": self.default_max_tokens if max_tokens is None else max_tokens,
            "stream": stream,
        }
        top_p = self.default_top_p if top_p is None else top_p
        if temperature is not None:
            payload["temperature"] = temperature
        if top_p is not None:
            payload["top_p"] = top_p
        if tools:
            payload["tools"] = self.format_tool_calls(tools) if self.format_tools_payload else tools
        if tool_choice:
            payload["tool_choice"] = tool_choice
        payload.update(kwargs)

        request_id = f"chatcmpl-{uuid.uuid4()}"
        created_time = int(time.time())

        if stream:
            return self._create_stream(request_id, created_time, model, payload, timeout, proxies)
        return self._create_non_stream(
            request_id, created_time, model, payload, timeout, proxies
        )

    def _post(
        self,
        payload: Dict[str, Any],
        *,
        stream: bool,
        timeout: Optional[int],
        proxies: Optional[Dict[str, str]],
    ) -> Any:
        """POST the payload through the configured transport."""
        if self.proxies_on_session and proxies is not None:
            self._client.session.proxies.update(cast(Any, proxies))
        call_proxies = None if self.proxies_on_session else proxies
        timeout = timeout or self._client.timeout

        if stream and self.stream_via_module:
            return requests.post(
                self._client.base_url,
                headers=self._client.headers,
                json=payload,
                stream=True,
                timeout=timeout,
                proxies=call_proxies,
            )

        post_kwargs: Dict[str, Any] = {
            "headers": self._client.headers,
            "json": payload,
            "stream": stream,
            "timeout": timeout,
            "proxies": call_proxies,
        }
        if self.post_impersonate:
            post_kwargs["impersonate"] = self.post_impersonate
        return self._client.session.post(self._client.base_url, **post_kwargs)

    def _delta_text(self, delta_data: Dict[str, Any]) -> Any:
        """Extract streamed text from a delta, honouring provider-specific keys."""
        for key in self.delta_content_keys:
            value = delta_data.get(key)
            if value:
                return value
        return delta_data.get(self.delta_content_keys[0])

    def _raise_io_error(self, suffix: str, error: Exception) -> NoReturn:
        if self.non_stream_print_errors:
            print(f"Error during {self.error_label} {suffix}: {error}")
        if self.catch_curl_errors and isinstance(error, CurlError):
            raise IOError(f"{self.error_label} {suffix} failed (CurlError): {error}") from error
        raise IOError(f"{self.error_label} {suffix} failed: {error}") from error

    def _create_stream(
        self,
        request_id: str,
        created_time: int,
        model: str,
        payload: Dict[str, Any],
        timeout: Optional[int] = None,
        proxies: Optional[Dict[str, str]] = None,
    ) -> Generator[ChatCompletionChunk, None, None]:
        try:
            response = self._post(payload, stream=True, timeout=timeout, proxies=proxies)
            response.raise_for_status()

            prompt_tokens = (
                count_tokens([msg.get("content", "") for msg in payload.get("messages", [])])
                if self.count_prompt_tokens
                else 0
            )
            completion_tokens = 0
            total_tokens = 0

            for line in response.iter_lines(decode_unicode=True):
                if not line:
                    continue
                if not line.startswith("data: "):
                    continue
                json_str = line[6:]
                if json_str == "[DONE]":
                    break
                try:
                    data = json.loads(json_str)
                    choices = data.get("choices")
                    if not choices and choices is not None:
                        continue
                    choice_data = choices[0] if choices else {}
                    delta_data = choice_data.get("delta", {})
                    finish_reason = choice_data.get("finish_reason")

                    usage_data = data.get("usage", {})
                    if usage_data:
                        prompt_tokens = usage_data.get("prompt_tokens", prompt_tokens)
                        completion_tokens = usage_data.get(
                            "completion_tokens", completion_tokens
                        )
                        total_tokens = usage_data.get("total_tokens", total_tokens)

                    content = self._delta_text(delta_data)
                    if content:
                        completion_tokens += count_tokens(content) if self.count_delta_tokens else 1
                        total_tokens = prompt_tokens + completion_tokens

                    delta = ChoiceDelta(
                        content=content,
                        role=delta_data.get("role"),
                        tool_calls=delta_data.get("tool_calls"),
                    )
                    choice = Choice(
                        index=choice_data.get("index", 0),
                        delta=delta,
                        finish_reason=finish_reason,
                        logprobs=choice_data.get("logprobs"),
                    )
                    chunk = ChatCompletionChunk(
                        id=request_id,
                        choices=[choice],
                        created=created_time,
                        model=model,
                        system_fingerprint=data.get("system_fingerprint"),
                    )
                    chunk.usage = {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "total_tokens": total_tokens,
                        "estimated_cost": None,
                    }
                    yield chunk
                except json.JSONDecodeError:
                    continue

            delta = ChoiceDelta(content=None, role=None, tool_calls=None)
            choice = Choice(index=0, delta=delta, finish_reason="stop", logprobs=None)
            chunk = ChatCompletionChunk(
                id=request_id,
                choices=[choice],
                created=created_time,
                model=model,
                system_fingerprint=None,
            )
            chunk.usage = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "estimated_cost": None,
            }
            yield chunk

        except Exception as e:  # noqa: BLE001 - re-raised as a provider IOError
            self._raise_io_error(self.stream_error_suffix, e)

    def _message_from_choice(self, choice_d: Dict[str, Any]) -> ChatCompletionMessage:
        """Map one provider choice payload onto a ChatCompletionMessage."""
        message_d = choice_d.get("message")
        if not message_d and self.non_stream_delta_fallback and "delta" in choice_d:
            delta = choice_d["delta"]
            message_d = {
                "role": delta.get("role", "assistant"),
                "content": delta.get("content", ""),
            }
        if not message_d:
            message_d = {"role": "assistant", "content": ""}

        tool_calls = None
        if self.non_stream_tool_calls:
            raw_tool_calls = message_d.get("tool_calls")
            tool_calls = (
                [ToolCall.model_validate(call) for call in raw_tool_calls]
                if raw_tool_calls
                else None
            )
        return ChatCompletionMessage(
            role=message_d.get("role", "assistant"),
            content=message_d.get("content", ""),
            tool_calls=tool_calls,
        )

    def _create_non_stream(
        self,
        request_id: str,
        created_time: int,
        model: str,
        payload: Dict[str, Any],
        timeout: Optional[int] = None,
        proxies: Optional[Dict[str, str]] = None,
    ) -> ChatCompletion:
        try:
            response = self._post(payload, stream=False, timeout=timeout, proxies=proxies)
            response.raise_for_status()
            data = response.json()

            choices_data = data.get("choices", [])
            usage_data = data.get("usage", {})

            choices = []
            for choice_d in choices_data:
                choices.append(
                    Choice(
                        index=choice_d.get("index", 0),
                        message=self._message_from_choice(choice_d),
                        finish_reason=choice_d.get("finish_reason", "stop"),
                    )
                )

            usage = CompletionUsage(
                prompt_tokens=usage_data.get("prompt_tokens", 0),
                completion_tokens=usage_data.get("completion_tokens", 0),
                total_tokens=usage_data.get("total_tokens", 0),
            )

            return ChatCompletion(
                id=request_id if self.non_stream_echo_ids else data.get("id", request_id),
                choices=choices,
                created=created_time if self.non_stream_echo_ids else data.get("created", created_time),
                model=data.get("model", model),
                usage=usage,
            )
        except Exception as e:  # noqa: BLE001 - re-raised as a provider IOError
            self._raise_io_error(self.non_stream_error_suffix, e)


class BrowserStreamCompletions(BaseCompletions):
    """Completions for providers that stream plain text out of a browser session.

    Subclasses implement :meth:`_stream_conversation`, yielding text deltas for
    the given messages; the OpenAI-shaped objects are built here.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    def _stream_conversation(
        self, messages: List[Dict[str, Any]], timeout: int
    ) -> Iterable[str]:
        raise NotImplementedError

    def create(
        self,
        *,
        model: str,
        messages: List[Dict[str, str]],
        max_tokens: Optional[int] = None,
        stream: bool = False,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        timeout: Optional[int] = None,
        proxies: Optional[dict] = None,
        tools: Optional[List[Any]] = None,
        tool_choice: Optional[Union[str, Dict[str, Any]]] = None,
        **kwargs: Any,
    ) -> Any:
        """Create a chat completion from a browser-driven conversation."""
        del max_tokens, temperature, top_p, proxies, tools, tool_choice, kwargs
        request_id = f"chatcmpl-{uuid.uuid4()}"
        created_time = int(time.time())
        actual_timeout = timeout or self._client.timeout

        if stream:
            return self._create_stream(request_id, created_time, model, messages, actual_timeout)
        return self._create_non_stream(request_id, created_time, model, messages, actual_timeout)

    def _create_stream(
        self,
        request_id: str,
        created_time: int,
        model: str,
        messages: List[Dict[str, Any]],
        timeout: int,
    ) -> Generator[ChatCompletionChunk, None, None]:
        for delta_text in self._stream_conversation(messages, timeout):
            yield ChatCompletionChunk(
                id=request_id,
                choices=[
                    Choice(
                        index=0,
                        delta=ChoiceDelta(content=delta_text, role="assistant"),
                        finish_reason=None,
                    )
                ],
                created=created_time,
                model=model,
            )
        yield ChatCompletionChunk(
            id=request_id,
            choices=[Choice(index=0, delta=ChoiceDelta(content=None), finish_reason="stop")],
            created=created_time,
            model=model,
        )

    def _create_non_stream(
        self,
        request_id: str,
        created_time: int,
        model: str,
        messages: List[Dict[str, Any]],
        timeout: int,
    ) -> ChatCompletion:
        content = "".join(self._stream_conversation(messages, timeout))
        return ChatCompletion(
            id=request_id,
            choices=[
                Choice(
                    index=0,
                    message=ChatCompletionMessage(role="assistant", content=content),
                    finish_reason="stop",
                )
            ],
            created=created_time,
            model=model,
            usage=CompletionUsage(prompt_tokens=0, completion_tokens=0, total_tokens=0),
        )


class BaseChat(ABC):
    completions: BaseCompletions


class OpenAICompatibleProvider(ABC):
    """
    Abstract Base Class for providers mimicking the OpenAI Python client structure.
    Requires a nested 'chat.completions' structure with tool support.
    Users can provide their own proxies via the proxies parameter.
    """

    chat: BaseChat
    available_tools: Dict[str, Tool] = {}  # Dictionary of available tools
    supports_tools: bool = False  # Whether the provider supports tools
    supports_tool_choice: bool = False  # Whether the provider supports tool_choice
    required_auth: bool = False  # Whether the provider requires authentication

    def __init_subclass__(cls, **kwargs: Any):
        super().__init_subclass__(**kwargs)

        if cls.supports_tools:
            return

        orig_init = cls.__init__

        @wraps(orig_init)
        def _non_native_init(self, *args: Any, **kwargs: Any) -> None:
            orig_init(self, *args, **kwargs)
            # Subclasses often override __init__ without calling super(), so
            # ensure registered tools never fall back to the shared class dict.
            if "available_tools" not in self.__dict__:
                self.available_tools = {}
            completions = getattr(getattr(self, "chat", None), "completions", None)
            if completions is None:
                return
            original_create = completions.create

            @wraps(original_create)
            def _tool_aware_create(*a: Any, **kw: Any) -> Any:
                tools = kw.get("tools")
                if tools is None:
                    # Match AIbase.Provider: registered tools are implicitly
                    # available even when the request does not repeat them.
                    registered = getattr(self, "available_tools", None)
                    if registered:
                        tools = list(registered.values())
                if tools:
                    kw.pop("tools", None)
                    # tool_choice is irrelevant in the XML loop
                    kw.pop("tool_choice", None)
                    return completions._run_non_native_tool_loop(
                        original_create,
                        *a,
                        tools=tools,
                        **kw,
                    )
                return original_create(*a, **kw)

            completions.create = _tool_aware_create

        cls.__init__ = _non_native_init  # type: ignore

    def __init__(
        self,
        api_key: Optional[str] = None,
        tools: Optional[List[Tool]] = None,
        proxies: Optional[dict] = None,
        **kwargs: Any,
    ):
        self.available_tools = {}
        if tools:
            self.register_tools(tools)
        self.proxies = proxies or {}
        self.session = requests.Session()
        self.session.timeout = DEFAULT_TIMEOUT
        if self.proxies:
            self.session.proxies.update(cast(Any, self.proxies))
        # raise NotImplementedError  # <-- Commented out for metaclass test

    @property
    @abstractmethod
    def models(self) -> ModelList:
        """
        Property that returns an object with a .list() method returning available models.
        Subclasses must implement this property.
        """
        raise NotImplementedError

    def register_tools(self, tools: List[Tool]) -> None:
        """
        Register tools with the provider.

        Args:
            tools: List of Tool objects to register
        """
        for tool in tools:
            self.available_tools[tool.name] = tool

    def _start_background_model_fetch(self, api_key: Optional[str] = None) -> None:
        """Start non-blocking background fetch of available models.

        Fetches models from the provider's API in a background thread and caches
        the result. Immediately returns and allows initialization to continue.

        Args:
            api_key: Optional API key for authentication during model fetch.
        """
        # Use class name as provider identifier for caching
        provider_name = self.__class__.__name__

        # Define the fetch function that will run in the background
        def fetch_models() -> List[str]:
            """Fetch models via the classmethod and update cache/class var."""
            try:
                get_models_func = cast(
                    Callable[[Optional[str]], List[str]],
                    getattr(self.__class__, "get_models", None),
                )
                if get_models_func is not None:
                    models = get_models_func(api_key)
                    if models and isinstance(models, list):
                        # Also call update_available_models if available to update
                        # the class variable
                        update_func = cast(
                            Callable[[Optional[str]], None],
                            getattr(self.__class__, "update_available_models", None),
                        )
                        if update_func is not None:
                            update_func(api_key)
                        return models
            except Exception as e:
                ic(f"Failed to fetch models for {provider_name}: {e}")
            return []

        # Get current available models as fallback
        fallback_models = getattr(self.__class__, "AVAILABLE_MODELS", [])

        # Start async fetch
        fetcher = BackgroundModelFetcher()
        fetcher.fetch_async(
            provider_name=provider_name,
            fetch_func=fetch_models,
            fallback_models=list(fallback_models) if fallback_models else [],
        )

    def get_tool_by_name(self, name: str) -> Optional[Tool]:
        """Get a tool by name"""
        return self.available_tools.get(name)

    def format_tool_response(
        self, messages: List[Dict[str, Any]], tool_results: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """
        Format tool results as messages to be sent back to the provider.

        Args:
            messages: The original messages
            tool_results: Results from executing tools

        Returns:
            Updated message list with tool results
        """
        updated_messages = messages.copy()

        # Find the assistant message with tool calls
        for i, msg in enumerate(reversed(updated_messages)):
            if msg.get("role") == "assistant" and "tool_calls" in msg:
                # For each tool result, add a tool message
                for result in tool_results:
                    tool_message = {
                        "role": "tool",
                        "tool_call_id": result["tool_call_id"],
                        "content": result["result"],
                    }
                    updated_messages.append(tool_message)
                break

        return updated_messages
