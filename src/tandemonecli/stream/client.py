"""Client for SynapseAPI's Open Responses endpoint.

See https://www.openresponses.org/specification. Item and tool types that start with
``synapse:`` are SynapseAPI's own additions to that standard.
"""

import json
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import requests
from rich.console import Console, RenderableType
from rich.live import Live
from rich.spinner import Spinner

from tandemonecli.config.settings import tocli_settings
from tandemonecli.prompts.system import SYSTEM_PROMPT
from tandemonecli.stream.footer import PinnedFooter
from tandemonecli.stream.markdown import MarkdownPrinter
from tandemonecli.text import safe_markup
from tandemonecli.tools.bash import BASH_TOOL_SPEC

RESPONSES_PATH = "/api/v1/responses"
STATUS_MESSAGE = "[bold green]Thinking..."
# How often the spinner moves, as in Rich's own status spinner
_SPINNER_REFRESHES_PER_SECOND = 12.5
WEB_SEARCH_TOOL = {"type": "synapse:web_search"}
# Item type of the tools SynapseAPI runs itself, such as web search
SERVER_TOOL_CALL_TYPE = "synapse:tool_call"

# No automatic highlighting: it colours whatever looks like a number or path,
# such as "/model" in a hint, so only the styles set in markup are used
console = Console(highlight=False)


# Longest tool input or error shown in a server tool line, in characters
MAX_DETAIL_LENGTH = 120


def show_server_tool(activity: "ServerToolActivity") -> None:
    """Show that SynapseAPI itself is using a tool, such as reading a web page."""
    label = safe_markup(activity.name.replace("_", " "))
    detail = safe_markup(activity.detail)
    if activity.status == "started":
        line = f"[bold cyan]⟳ {label}[/bold cyan]"
        console.print(f"{line} {detail}" if detail else line)
    elif activity.status == "error":
        line = f"[bold red]✗ {label} failed[/bold red]"
        console.print(f"{line}: {detail}" if detail else line)
    else:
        console.print(f"[bold green]✓ {label}[/bold green]")


def iter_sse_data(lines: Iterable[str]) -> Iterator[str]:
    """Yield the data payload of each server-sent event.

    An event can span several ``data:`` lines, which are joined with newlines.
    A blank line ends the event. Comments (``:``) and other fields are ignored.
    """
    data_lines: list[str] = []
    for line in lines:
        if line == "":
            if data_lines:
                yield "\n".join(data_lines)
                data_lines = []
            continue

        if line.startswith(":"):
            continue

        field, _, value = line.partition(":")
        if field == "data":
            data_lines.append(value.removeprefix(" "))

    # Flush the last event if the stream ended without a blank line
    if data_lines:
        yield "\n".join(data_lines)


def parse_event(payload: str) -> dict[str, Any] | None:
    """Parse an event payload as JSON, returning None if it isn't an event object."""
    try:
        event: Any = json.loads(payload)
    except json.JSONDecodeError:
        return None

    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        return None
    return event


def iter_events(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Yield the parsed events from a stream of SSE lines, skipping invalid ones."""
    for payload in iter_sse_data(lines):
        event = parse_event(payload)
        if event is not None:
            yield event


def _get(data: Any, *keys: str) -> Any:
    """Return the value at a path of keys in nested dicts, or None if it's missing."""
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _get_str(data: Any, *keys: str) -> str | None:
    """Return the value at a path of keys if it's a str, or None otherwise."""
    value = _get(data, *keys)
    return value if isinstance(value, str) else None


def _parse_arguments(arguments: Any) -> dict[str, Any]:
    """Parse the arguments of a tool call, which are sent as a JSON object in a str."""
    try:
        args: Any = json.loads(arguments)
    except TypeError, ValueError:
        return {}
    return args if isinstance(args, dict) else {}


@dataclass(frozen=True)
class ToolCall:
    """A call of a client tool the model made, waiting for its result."""

    tool_call_id: str
    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolResult:
    """The result of a tool call, sent back so the model can continue.

    Open Responses has no flag for errors, so ``content`` must say it if the tool
    failed or the user declined to run it.
    """

    tool_call_id: str
    content: str


def extract_tool_call(event: dict[str, Any]) -> ToolCall | None:
    """Return the client tool call that an event completes, or None if there is none."""
    if (
        event.get("type") != "response.output_item.done"
        or _get(event, "item", "type") != "function_call"
    ):
        return None
    call_id = _get_str(event, "item", "call_id")
    name = _get_str(event, "item", "name")
    if call_id is None or name is None:
        return None
    # Also returned if the arguments are invalid, as every call needs a result
    return ToolCall(call_id, name, _parse_arguments(_get(event, "item", "arguments")))


@dataclass(frozen=True)
class ServerToolActivity:
    """A tool that SynapseAPI runs itself, such as web search, starting or done."""

    name: str
    # "started", "success" or "error"
    status: str
    # For a start, the tool's input (such as the URL); for an error, the reason
    detail: str = ""


def _shorten(text: str) -> str:
    """Return the first non-blank line of text, cut to MAX_DETAIL_LENGTH."""
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if len(line) > MAX_DETAIL_LENGTH:
        return line[: MAX_DETAIL_LENGTH - 1] + "…"
    return line


def _summarize_args(args: dict[str, Any]) -> str:
    """Return the most telling part of a tool's input, such as its URL or query."""
    for key in ("query", "url", "urls"):
        value = args.get(key)
        if isinstance(value, str):
            return _shorten(value)
        if isinstance(value, list) and all(isinstance(v, str) for v in value):
            return _shorten(", ".join(value))
    return _shorten(json.dumps(args, ensure_ascii=False)) if args else ""


def extract_server_tool(event: dict[str, Any]) -> ServerToolActivity | None:
    """Return the server-side tool that an event starts or ends, or None.

    Server-side tools, such as web search, run inside SynapseAPI. Their item is added
    with the full input when the tool starts, and is done once it has the output.
    """
    item = event.get("item")
    name = _get_str(item, "name")
    if _get(item, "type") != SERVER_TOOL_CALL_TYPE or name is None:
        return None
    if event["type"] == "response.output_item.added":
        args = _parse_arguments(_get(item, "arguments"))
        return ServerToolActivity(name, "started", _summarize_args(args))
    if event["type"] == "response.output_item.done":
        if _get(item, "is_error") is True:
            reason = _shorten(_get_str(item, "output") or "")
            return ServerToolActivity(name, "error", reason)
        return ServerToolActivity(name, "success")
    return None


@dataclass(frozen=True)
class StreamResult:
    """The outcome of a streamed response."""

    # ID of the response to continue from with the next message, or None if the next
    # message should start a new conversation. Every reply has its own ID; after a
    # failed one, it's still the ID of the reply before it.
    response_id: str | None
    # The full text of the model's reply, as received (control chars not stripped)
    text: str = ""
    # True if the request failed or the stream reported an error, so the text
    # may be incomplete
    failed: bool = False
    # Tool calls the model is waiting on; send their results to continue
    tool_calls: tuple[ToolCall, ...] = ()


def _error_body(error: requests.HTTPError) -> dict[str, Any]:
    """Return the error SynapseAPI sent with a rejected request, or {} if none."""
    if error.response is None:
        return {}
    try:
        body = _get(error.response.json(), "error")
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _build_input(
    prompt: str | None, tool_results: Sequence[ToolResult]
) -> list[dict[str, Any]]:
    """Return the input items: the tool results first, as they answer the last reply."""
    items: list[dict[str, Any]] = [
        {
            "type": "function_call_output",
            "call_id": result.tool_call_id,
            "output": result.content,
        }
        for result in tool_results
    ]
    if prompt is not None:
        items.append({"type": "message", "role": "user", "content": prompt})
    return items


def _cut_off_message(event: dict[str, Any]) -> str:
    """Explain why a reply is incomplete, from its ``response.incomplete`` event."""
    reason = _get(event, "response", "incomplete_details", "reason")
    if reason == "max_output_tokens":
        return "The reply was cut off, because it reached the maximum number of tokens."
    if reason == "content_filter":
        return "The reply was cut off by the provider's content filter."
    return "The reply was cut off."


def _thinking() -> Live:
    """The spinner shown while the model works."""
    return Live(
        Spinner("dots", STATUS_MESSAGE),
        console=console,
        refresh_per_second=_SPINNER_REFRESHES_PER_SECOND,
        transient=True,
    )


def stream_response(
    api_key: str,
    prompt: str | None,
    provider: str,
    model_name: str,
    web_search: bool = False,
    previous_response_id: str | None = None,
    tool_results: Sequence[ToolResult] = (),
    max_output_tokens: int | None = None,
    footer: RenderableType | None = None,
) -> StreamResult:
    """Stream an inference response to the terminal as it arrives.

    Args:
        api_key: API key for authentication
        prompt: The user's input prompt, or None when only sending tool results
        provider: The model provider (e.g., "openai")
        model_name: The model name (e.g., "gpt-4")
        web_search: Whether the model may search the web
        previous_response_id: ID of the response to continue from, or None to start
            a new conversation
        tool_results: Results of the tool calls in the previous response. It can't
            be continued without the results of all its calls.
        max_output_tokens: Most tokens the model may generate, or None for the
            model's default
        footer: Lines kept at the bottom of the terminal while the reply is
            written, such as the empty input line with the selected provider
            and model

    Returns:
        The response ID for the next message (None to start a new conversation),
        the full text of the reply and the tool calls the model is waiting on.
    """
    headers = {
        "X-API-Key": api_key,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }

    # The instructions and tools only apply to one response, so they're always sent
    tools: list[dict[str, Any]] = [BASH_TOOL_SPEC]
    if web_search:
        tools.append(WEB_SEARCH_TOOL)
    payload: dict[str, Any] = {
        "model": f"{provider}/{model_name}",
        "instructions": SYSTEM_PROMPT,
        "input": _build_input(prompt, tool_results),
        "tools": tools,
        "stream": True,
    }
    if previous_response_id:
        payload["previous_response_id"] = previous_response_id
    if max_output_tokens is not None:
        payload["max_output_tokens"] = max_output_tokens

    # Show a spinner until the first chunk of text arrives
    pinned = PinnedFooter(console, footer)
    pinned.pin()
    status = _thinking()
    status.start()
    printer = MarkdownPrinter(console, reserved_lines=pinned.lines)
    chunks: list[str] = []
    tool_calls: list[ToolCall] = []
    # Only replaced once the reply has ended well, so a failed one can be retried
    response_id = previous_response_id
    ended = False
    failed = False

    def end_output() -> None:
        """Stop the spinner and print the rest of the reply."""
        status.stop()
        printer.finish()

    try:
        with requests.post(
            f"{tocli_settings.SYNAPSE_API_URL}{RESPONSES_PATH}",
            headers=headers,
            json=payload,
            stream=True,
            timeout=600,
        ) as response:
            if response.status_code >= 400:
                # Read the error now, as it can't be read once the connection closes
                _ = response.content
            response.raise_for_status()
            # SSE is always UTF-8, but requests defaults text/* to ISO-8859-1
            response.encoding = "utf-8"

            lines = (
                line if isinstance(line, str) else line.decode("utf-8")
                for line in response.iter_lines(decode_unicode=True)
            )
            for event in iter_events(lines):
                event_type = event["type"]

                if event_type == "response.output_text.delta":
                    if content := _get_str(event, "delta"):
                        chunks.append(content)
                        # The spinner and the reply can't be shown live at once
                        status.stop()
                        pinned.refresh()
                        printer.reserved_lines = pinned.lines
                        printer.add(content)

                elif tool_call := extract_tool_call(event):
                    tool_calls.append(tool_call)

                elif activity := extract_server_tool(event):
                    # Print below what's shown of the reply so far
                    status.stop()
                    printer.pause()
                    show_server_tool(activity)
                    # Keep the spinner going while the tools run or the model reads
                    # their results
                    status.start()

                elif (
                    event_type == "response.output_item.added"
                    and _get(event, "item", "type") == "message"
                    and chunks
                ):
                    # A new message, so not on the same line as the one before
                    printer.pause()
                    chunks.append("\n\n")

                elif event_type in ("response.completed", "response.incomplete"):
                    ended = True
                    response_id = _get_str(event, "response", "id") or response_id
                    if event_type == "response.incomplete":
                        # SynapseAPI drops the calls of a reply that was cut off, as
                        # they may be cut off too, so they must not be run
                        tool_calls.clear()
                        end_output()
                        console.print(f"[yellow]{_cut_off_message(event)}[/yellow]")

                elif event_type in ("error", "response.failed"):
                    # A failed response sends both, with the same message
                    if not failed:
                        failed = True
                        detail = (
                            _get_str(event, "error", "message")
                            or _get_str(event, "response", "error", "message")
                            or "The reply failed"
                        )
                        end_output()
                        console.print(
                            f"[red]Error from SynapseAPI:[/red] {safe_markup(detail)}"
                        )

            end_output()
            if not ended and not failed:
                failed = True
                console.print(
                    "[red]The connection closed before the reply ended.[/red]"
                )

    except requests.HTTPError as e:
        failed = True
        end_output()
        error = _error_body(e)
        if previous_response_id and error.get("code") == "previous_response_not_found":
            response_id = None
            console.print(
                "[red]This conversation could not be found.[/red] "
                "Your next message will start a new conversation."
            )
        elif message := _get_str(error, "message"):
            console.print(f"[red]Error from SynapseAPI:[/red] {safe_markup(message)}")
            if previous_response_id and error.get("param") == "input":
                # Such as a missing command result, which trying again won't solve
                console.print("Use /new to start a new conversation.")
        else:
            console.print(f"[red]Error streaming response: {safe_markup(str(e))}[/red]")

    except requests.exceptions.RequestException as e:
        failed = True
        end_output()
        console.print(f"[red]Error streaming response: {safe_markup(str(e))}[/red]")

    finally:
        # Also on Ctrl+C; stopping and finishing twice is harmless
        end_output()
        # Last, so the input line is drawn where the footer was
        pinned.unpin()

    return StreamResult(
        response_id=response_id,
        text="".join(chunks),
        failed=failed,
        # The calls of a failed reply can't be answered
        tool_calls=() if failed else tuple(tool_calls),
    )
