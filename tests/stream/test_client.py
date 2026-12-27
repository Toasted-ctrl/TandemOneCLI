import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock

import pytest
import requests
from rich.console import Console, Group
from rich.markdown import Markdown
from rich.text import Text

from tandemonecli.stream import client
from tandemonecli.stream.client import (
    ServerToolActivity,
    ToolCall,
    ToolResult,
    extract_server_tool,
    extract_tool_call,
    iter_events,
    iter_sse_data,
    parse_event,
    stream_response,
)

RESPONSE_A = "resp_aaaa"
RESPONSE_B = "resp_bbbb"


def sse(type_: str, **fields) -> list[str]:
    """The SSE lines of one event, in the format SynapseAPI sends."""
    payload = {"type": type_, "sequence_number": 0, **fields}
    return [f"event: {type_}", f"data: {json.dumps(payload)}", ""]


def text_events(*deltas: str) -> list[str]:
    """The events of a message that is still being written."""
    item = {"id": "msg_1", "type": "message", "role": "assistant", "content": []}
    lines = sse("response.output_item.added", output_index=0, item=item)
    for delta in deltas:
        lines += sse("response.output_text.delta", item_id="msg_1", delta=delta)
    return lines


def completed(response_id: str = RESPONSE_A) -> list[str]:
    return sse(
        "response.completed", response={"id": response_id, "status": "completed"}
    )


def incomplete(reason: str | None = "max_output_tokens") -> list[str]:
    return sse(
        "response.incomplete",
        response={
            "id": RESPONSE_A,
            "status": "incomplete",
            "incomplete_details": {"reason": reason},
        },
    )


def reply(*deltas: str) -> list[str]:
    """A whole reply with only text."""
    return [
        *sse("response.created", response={"id": RESPONSE_A}),
        *text_events(*deltas),
        *completed(),
    ]


def error_events(message: str) -> list[str]:
    """A failed run: SynapseAPI sends the error twice."""
    return [
        *sse("error", error={"type": "server_error", "message": message}),
        *sse(
            "response.failed",
            response={
                "id": RESPONSE_B,
                "status": "failed",
                "error": {"code": "server_error", "message": message},
            },
        ),
    ]


# --- iter_sse_data -----------------------------------------------------------


def test_sse_yields_one_payload_per_event():
    lines = ["data: one", "", "data: two", ""]

    assert list(iter_sse_data(lines)) == ["one", "two"]


def test_sse_joins_multiline_data():
    lines = ["data: first", "data: second", ""]

    assert list(iter_sse_data(lines)) == ["first\nsecond"]


def test_sse_ignores_comments_and_other_fields():
    lines = [": keep-alive", "event: message", "id: 1", "data: payload", ""]

    assert list(iter_sse_data(lines)) == ["payload"]


def test_sse_accepts_data_without_space():
    assert list(iter_sse_data(["data:payload", ""])) == ["payload"]


def test_sse_flushes_last_event_without_trailing_blank_line():
    assert list(iter_sse_data(["data: last"])) == ["last"]


def test_sse_skips_extra_blank_lines():
    assert list(iter_sse_data(["", "", "data: x", "", ""])) == ["x"]


# --- stream_response ---------------------------------------------------------


@pytest.fixture
def console(monkeypatch) -> Console:
    recording = Console(record=True, width=80, force_terminal=False)
    monkeypatch.setattr(client, "console", recording)
    return recording


def output(console: Console) -> str:
    """The printed text, without the spaces Rich pads Markdown lines with."""
    return "\n".join(line.rstrip() for line in console.export_text().split("\n"))


def fake_post(
    monkeypatch,
    lines: list[str],
    status_code: int = 200,
    error_body: dict | None = None,
) -> MagicMock:
    response = MagicMock()
    response.__enter__.return_value = response
    response.status_code = status_code
    response.iter_lines.return_value = iter(lines)
    response.json.return_value = error_body or {}
    if status_code >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(
            f"{status_code} Error", response=response
        )
    post = MagicMock(return_value=response)
    monkeypatch.setattr(client.requests, "post", post)
    return post


def test_stream_response_prints_content(monkeypatch, console):
    fake_post(monkeypatch, reply("Hello", " there", "!"))

    stream_response("key", "hi", "openai", "kimi-k3")

    assert output(console) == "Hello there!\n"


def test_stream_response_does_not_interpret_markup(monkeypatch, console):
    fake_post(monkeypatch, reply("use [bold]this[/bold]"))

    stream_response("key", "hi", "openai", "kimi-k3")

    assert output(console) == "use [bold]this[/bold]\n"


def test_stream_response_sends_expected_request(monkeypatch, console):
    post = fake_post(monkeypatch, completed())

    stream_response("secret-key", "hello", "openai", "kimi-k3")

    post.assert_called_once_with(
        "https://synapse.test/api/v1/responses",
        headers={
            "X-API-Key": "secret-key",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
        json={
            "model": "openai/kimi-k3",
            "instructions": client.SYSTEM_PROMPT,
            "input": [{"type": "message", "role": "user", "content": "hello"}],
            "tools": [client.BASH_TOOL_SPEC],
            "stream": True,
        },
        stream=True,
        timeout=600,
    )


def test_stream_response_sends_max_output_tokens(monkeypatch, console):
    post = fake_post(monkeypatch, completed())

    stream_response("key", "hi", "openai", "kimi-k3", max_output_tokens=256)

    assert post.call_args.kwargs["json"]["max_output_tokens"] == 256


def test_web_search_is_sent_as_a_tool(monkeypatch, console):
    post = fake_post(monkeypatch, completed())

    stream_response("key", "hi", "openai", "kimi-k3", web_search=True)

    assert sent_payload(post)["tools"] == [
        client.BASH_TOOL_SPEC,
        {"type": "synapse:web_search"},
    ]


def test_stream_response_decodes_as_utf8(monkeypatch, console):
    post = fake_post(monkeypatch, completed())

    stream_response("key", "hi", "openai", "kimi-k3")

    response = post.return_value
    assert response.encoding == "utf-8"
    response.iter_lines.assert_called_once_with(decode_unicode=True)


def test_stream_response_prints_http_error(monkeypatch, console):
    fake_post(monkeypatch, [], status_code=401)

    stream_response("bad-key", "hi", "openai", "kimi-k3")

    assert "Error streaming response: 401 Error" in console.export_text()


def test_stream_response_prints_connection_error(monkeypatch, console):
    monkeypatch.setattr(
        client.requests,
        "post",
        MagicMock(side_effect=requests.ConnectionError("unreachable")),
    )

    stream_response("key", "hi", "openai", "kimi-k3")

    assert "Error streaming response: unreachable" in console.export_text()


# --- Spinner -----------------------------------------------------------------


def render_lines(renderable) -> list[str]:
    """The lines a renderable shows, as plain text."""
    console = Console(width=40, force_terminal=True, height=10)
    return [
        "".join(segment.text for segment in line)
        for line in console.render_lines(renderable, pad=False)
    ]


def describe(renderable) -> str:
    """The text of a printed string or Markdown block."""
    if isinstance(renderable, Group):
        renderable = renderable.renderables[-1]
    if isinstance(renderable, Markdown):
        return renderable.markup
    return str(renderable)


class SpinnerSpy:
    """Records when the spinner starts and stops relative to printed output."""

    def __init__(self, monkeypatch, console: Console):
        self.events: list[str] = []
        spinner = MagicMock()
        spinner.start.side_effect = lambda: self.events.append("start")
        spinner.stop.side_effect = lambda: self.events.append("stop")
        self.thinking_call = MagicMock(return_value=spinner)
        monkeypatch.setattr(client, "_thinking", self.thinking_call)

        original_print = console.print

        def recording_print(*args, **kwargs):
            if args:
                self.events.append(f"print:{describe(args[0])}")
            original_print(*args, **kwargs)

        monkeypatch.setattr(console, "print", recording_print)


@pytest.fixture
def spinner(monkeypatch, console) -> SpinnerSpy:
    return SpinnerSpy(monkeypatch, console)


def test_spinner_starts_before_request(monkeypatch, console, spinner):
    post = fake_post(monkeypatch, reply("Hi"))
    post.side_effect = lambda *a, **kw: (
        spinner.events.append("request"),
        post.return_value,
    )[1]

    stream_response("key", "hi", "openai", "kimi-k3")

    assert spinner.events.index("start") < spinner.events.index("request")
    spinner.thinking_call.assert_called_once_with()


# --- Pinned footer -----------------------------------------------------------


class FakeFooter:
    """Stands in for ``PinnedFooter``, recording what it's asked to do."""

    def __init__(self, console, footer):
        self.footer = footer
        self.events: list[str] = []
        self.lines = 4


@pytest.fixture
def footers(monkeypatch) -> list[FakeFooter]:
    made: list[FakeFooter] = []

    def make(console, footer):
        fake = FakeFooter(console, footer)
        for name in ("pin", "refresh", "unpin"):
            setattr(fake, name, lambda name=name: fake.events.append(name))
        made.append(fake)
        return fake

    monkeypatch.setattr(client, "PinnedFooter", make)
    return made


def test_footer_is_pinned_while_the_reply_streams(monkeypatch, console, footers):
    fake_post(monkeypatch, reply("Hi"))
    footer = Text("openai / gpt-a")

    stream_response("key", "hi", "openai", "kimi-k3", footer=footer)

    assert footers[0].footer is footer
    assert footers[0].events[0] == "pin"
    assert footers[0].events[-1] == "unpin"


def test_printer_leaves_room_for_the_pinned_footer(monkeypatch, console, footers):
    fake_post(monkeypatch, reply("Hi"))
    printers = []
    original = client.MarkdownPrinter
    monkeypatch.setattr(
        client,
        "MarkdownPrinter",
        lambda *a, **kw: printers.append(original(*a, **kw)) or printers[-1],
    )

    stream_response("key", "hi", "openai", "kimi-k3", footer=Text("x"))

    assert printers[0].reserved_lines == 4


def test_footer_is_checked_for_resizes_as_text_arrives(monkeypatch, console, footers):
    fake_post(monkeypatch, reply("Hi", " there"))

    stream_response("key", "hi", "openai", "kimi-k3", footer=Text("x"))

    assert footers[0].events.count("refresh") == 2


@pytest.mark.parametrize(
    "error",
    [requests.ConnectionError("unreachable"), KeyboardInterrupt()],
)
def test_footer_is_unpinned_when_the_stream_ends_early(
    monkeypatch, console, footers, error
):
    monkeypatch.setattr(client.requests, "post", MagicMock(side_effect=error))

    try:
        stream_response("key", "hi", "openai", "kimi-k3", footer=Text("x"))
    except KeyboardInterrupt:
        pass

    assert footers[0].events == ["pin", "unpin"]


def test_footer_is_unpinned_after_an_error_from_the_server(
    monkeypatch, console, footers
):
    fake_post(monkeypatch, [], status_code=500)

    stream_response("key", "hi", "openai", "kimi-k3", footer=Text("x"))

    assert footers[0].events == ["pin", "unpin"]


def test_spinner_stops_before_first_text(monkeypatch, console, spinner):
    fake_post(monkeypatch, reply("Hello", " there"))

    stream_response("key", "hi", "openai", "kimi-k3")

    assert spinner.events.index("stop") < spinner.events.index("print:Hello there")
    assert output(console) == "Hello there\n"


def test_spinner_stops_when_stream_has_no_text(monkeypatch, console, spinner):
    fake_post(monkeypatch, completed())

    stream_response("key", "hi", "openai", "kimi-k3")

    assert "stop" in spinner.events
    assert output(console) == ""


def test_spinner_stops_before_error_message(monkeypatch, console, spinner):
    fake_post(monkeypatch, [], status_code=500)

    stream_response("key", "hi", "openai", "kimi-k3")

    first_print = next(e for e in spinner.events if e.startswith("print:"))
    assert spinner.events.index("stop") < spinner.events.index(first_print)
    assert output(console) == "Error streaming response: 500 Error\n"


def test_error_mid_stream_starts_on_new_line(monkeypatch, console, spinner):
    def broken_stream():
        yield from text_events("partial")
        raise requests.ConnectionError("dropped")

    post = fake_post(monkeypatch, completed())
    post.return_value.iter_lines.return_value = broken_stream()

    stream_response("key", "hi", "openai", "kimi-k3")

    assert output(console) == "partial\nError streaming response: dropped\n"


def test_spinner_stops_on_ctrl_c(monkeypatch, console, spinner):
    def interrupted_stream():
        yield from text_events("partial")
        raise KeyboardInterrupt

    post = fake_post(monkeypatch, completed())
    post.return_value.iter_lines.return_value = interrupted_stream()

    with pytest.raises(KeyboardInterrupt):
        stream_response("key", "hi", "openai", "kimi-k3")

    # The spinner stops, and the text received so far is still printed
    assert spinner.events[-2:] == ["stop", "print:partial"]


def test_spinner_stops_on_ctrl_c_before_first_text(monkeypatch, console, spinner):
    monkeypatch.setattr(
        client.requests, "post", MagicMock(side_effect=KeyboardInterrupt)
    )

    with pytest.raises(KeyboardInterrupt):
        stream_response("key", "hi", "openai", "kimi-k3")

    assert spinner.events == ["start", "stop"]


# --- Continuing conversations ------------------------------------------------


def sent_payload(post: MagicMock) -> dict:
    return post.call_args.kwargs["json"]


def continue_from_a() -> client.StreamResult:
    return stream_response(
        "key", "hi", "openai", "kimi-k3", previous_response_id=RESPONSE_A
    )


def test_new_conversation_does_not_send_previous_response(monkeypatch, console):
    post = fake_post(monkeypatch, completed())

    stream_response("key", "hi", "openai", "kimi-k3")

    assert "previous_response_id" not in sent_payload(post)


def test_existing_conversation_sends_previous_response(monkeypatch, console):
    post = fake_post(monkeypatch, completed(RESPONSE_B))

    result = continue_from_a()

    assert sent_payload(post)["previous_response_id"] == RESPONSE_A
    assert result.response_id == RESPONSE_B


@pytest.mark.parametrize("status_code", [404, 500])
def test_http_error_keeps_previous_response(monkeypatch, console, status_code):
    fake_post(monkeypatch, [], status_code=status_code)

    assert continue_from_a().response_id == RESPONSE_A


def test_connection_error_keeps_previous_response(monkeypatch, console):
    monkeypatch.setattr(
        client.requests,
        "post",
        MagicMock(side_effect=requests.ConnectionError("unreachable")),
    )

    assert continue_from_a().response_id == RESPONSE_A


def test_failed_reply_keeps_previous_response(monkeypatch, console):
    fake_post(
        monkeypatch,
        [
            *sse("response.created", response={"id": RESPONSE_B}),
            *text_events("partial"),
            *error_events("failed"),
        ],
    )

    assert continue_from_a().response_id == RESPONSE_A


def test_reply_without_an_end_is_a_failure(monkeypatch, console):
    fake_post(
        monkeypatch,
        [
            *sse("response.created", response={"id": RESPONSE_B}),
            *text_events("partial"),
            *function_call_events("call-1", '{"command": "ls"}'),
        ],
    )

    result = continue_from_a()

    assert result.failed is True
    assert result.response_id == RESPONSE_A
    assert result.tool_calls == ()
    assert "partial\nThe connection closed before the reply ended." in output(console)


NOT_FOUND = {
    "error": {
        "type": "invalid_request",
        "code": "previous_response_not_found",
        "message": "Previous response with id 'resp_aaaa' not found",
        "param": "previous_response_id",
    }
}


def test_unknown_response_starts_new_conversation(monkeypatch, console):
    fake_post(monkeypatch, [], status_code=400, error_body=NOT_FOUND)

    result = continue_from_a()

    text = " ".join(console.export_text().split())
    assert result.response_id is None
    assert result.failed is True
    assert "could not be found" in text
    assert "next message will start a new conversation" in text


# --- Rejected requests -------------------------------------------------------


def test_message_of_a_rejected_request_is_shown(monkeypatch, console):
    body = {"error": {"type": "invalid_request", "message": "Invalid [b]key[/b]"}}
    fake_post(monkeypatch, [], status_code=401, error_body=body)

    stream_response("key", "hi", "openai", "kimi-k3")

    assert output(console) == "Error from SynapseAPI: Invalid [b]key[/b]\n"


def test_error_is_read_before_the_connection_closes(monkeypatch, console):
    # A real server, because a fake response can still be read once it's closed
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps(NOT_FOUND).encode()
            self.send_response(400)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(client.tocli_settings, "SYNAPSE_API_URL", url)
        result = continue_from_a()
        thread.join(timeout=5)

    assert result.response_id is None
    assert "could not be found" in output(console)


def test_rejected_input_suggests_a_new_conversation(monkeypatch, console):
    message = "No tool output found for call_id(s): call-1"
    fake_post(
        monkeypatch,
        [],
        status_code=400,
        error_body={"error": {"message": message, "param": "input"}},
    )

    result = continue_from_a()

    assert result.response_id == RESPONSE_A
    assert output(console) == (
        f"Error from SynapseAPI: {message}\nUse /new to start a new conversation.\n"
    )


@pytest.mark.parametrize(
    "body", [["x"], {"detail": "Not Found"}, {"error": "x"}, ValueError("not json")]
)
def test_error_in_another_format_shows_the_status(monkeypatch, console, body):
    post = fake_post(monkeypatch, [], status_code=404)
    post.return_value.json.side_effect = [body]

    stream_response("key", "hi", "openai", "kimi-k3")

    assert output(console) == "Error streaming response: 404 Error\n"


# --- Replies that are cut off ------------------------------------------------


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("max_output_tokens", "maximum number of tokens"),
        ("content_filter", "content filter"),
        (None, "The reply was cut off."),
    ],
)
def test_cut_off_reply_is_explained(monkeypatch, console, reason, expected):
    fake_post(
        monkeypatch,
        [
            *text_events("partial"),
            *function_call_events("call-1", '{"command": "rm -rf bu'),
            *incomplete(reason),
        ],
    )

    result = stream_response("key", "hi", "openai", "kimi-k3")

    assert expected in " ".join(output(console).split())
    # The conversation goes on from it, but its commands may be cut off as well
    assert result.failed is False
    assert result.response_id == RESPONSE_A
    assert result.tool_calls == ()


# --- Error events ------------------------------------------------------------


def test_error_event_is_printed(monkeypatch, console):
    fake_post(monkeypatch, error_events("Unable to connect to Provider"))

    stream_response("key", "hi", "openai", "kimi-k3")

    assert output(console) == ("Error from SynapseAPI: Unable to connect to Provider\n")


def test_error_event_after_text_starts_on_new_line(monkeypatch, console):
    fake_post(
        monkeypatch,
        [*text_events("partial"), *error_events("Agent run failed unexpectedly")],
    )

    stream_response("key", "hi", "openai", "kimi-k3")

    assert output(console) == (
        "partial\nError from SynapseAPI: Agent run failed unexpectedly\n"
    )


def test_error_event_detail_is_not_interpreted_as_markup(monkeypatch, console):
    fake_post(monkeypatch, error_events("bad [bold]input[/bold]"))

    stream_response("key", "hi", "openai", "kimi-k3")

    assert "bad [bold]input[/bold]" in console.export_text()


def test_failed_response_without_error_event_is_printed(monkeypatch, console):
    response = {"id": RESPONSE_A, "error": {"code": "x", "message": "it broke"}}
    fake_post(monkeypatch, sse("response.failed", response=response))

    assert stream_response("key", "hi", "openai", "kimi-k3").failed is True
    assert output(console) == "Error from SynapseAPI: it broke\n"


# --- parse_event and iter_events ---------------------------------------------


def test_parse_event_returns_event_dict():
    assert parse_event('{"type": "x", "delta": "t"}') == {"type": "x", "delta": "t"}


@pytest.mark.parametrize(
    "payload", ["not json", "[DONE]", "[1, 2]", '{"type": 1}', '{"delta": "text"}']
)
def test_parse_event_rejects_non_events(payload):
    assert parse_event(payload) is None


def test_iter_events_yields_events_in_order_and_skips_invalid():
    lines = [*sse("a"), "data: garbage", "", *sse("b")]

    assert [e["type"] for e in iter_events(lines)] == ["a", "b"]


# --- Other event types -------------------------------------------------------


def other_events() -> list[str]:
    """Events the API sends that the CLI doesn't display."""
    reasoning = {"id": "rs_1", "type": "reasoning", "summary": []}
    return [
        *sse("response.in_progress", response={"id": RESPONSE_A}),
        *sse("response.output_item.added", item=reasoning),
        *sse("response.reasoning_summary_text.delta", delta="hidden thoughts"),
        *sse("response.output_item.done", item=reasoning),
        *sse("response.output_text.delta", delta=""),
        *sse("response.output_text.delta", delta=42),
        *sse("response.output_text.done", text="hidden repeat"),
        *sse("response.output_item.added", item="malformed"),
        *sse("synapse:something_new"),
    ]


def test_other_events_print_nothing(monkeypatch, console):
    fake_post(monkeypatch, [*other_events(), *reply("Answer")])

    stream_response("key", "hi", "openai", "kimi-k3")

    assert output(console) == "Answer\n"


def test_spinner_keeps_running_during_other_events(monkeypatch, console, spinner):
    fake_post(monkeypatch, [*other_events(), *reply("Answer")])

    stream_response("key", "hi", "openai", "kimi-k3")

    assert spinner.events.index("stop") < spinner.events.index("print:Answer")
    assert spinner.events[:2] == ["start", "stop"]


def test_messages_of_one_reply_are_separate_paragraphs(monkeypatch, console):
    fake_post(monkeypatch, [*text_events("One."), *text_events("Two."), *completed()])

    result = stream_response("key", "hi", "openai", "kimi-k3")

    assert output(console) == "One.\n\nTwo.\n"
    assert result.text == "One.\n\nTwo."


# --- Byte lines --------------------------------------------------------------


def test_byte_lines_are_decoded_as_utf8(monkeypatch, console):
    post = fake_post(monkeypatch, completed())
    post.return_value.iter_lines.return_value = iter(
        line.encode("utf-8") for line in reply("café ☕")
    )

    stream_response("key", "hi", "openai", "kimi-k3")

    assert output(console) == "café ☕\n"


# --- Terminal escape sequences -----------------------------------------------


def test_escape_sequences_in_content_are_stripped(monkeypatch, console):
    fake_post(monkeypatch, reply("safe\x1b[2J", "\x1b]0;pwned\x07 text"))

    stream_response("key", "hi", "openai", "kimi-k3")

    assert "\x1b" not in console.export_text(clear=False)
    assert output(console) == "safe[2J]0;pwned text\n"


def test_escape_sequences_in_error_detail_are_stripped(monkeypatch, console):
    fake_post(monkeypatch, error_events("bad\x1b[2J"))

    stream_response("key", "hi", "openai", "kimi-k3")

    assert "\x1b" not in console.export_text(clear=False)


# --- Response text -----------------------------------------------------------


def test_returns_full_reply_text(monkeypatch, console):
    fake_post(monkeypatch, reply("Listing ", "the files."))

    result = stream_response("key", "hi", "openai", "kimi-k3")

    assert result.text == "Listing the files."
    assert result.failed is False


def test_reply_text_keeps_control_chars(monkeypatch, console):
    # The terminal shows them stripped, but the text is returned as received
    fake_post(monkeypatch, reply("a\x1bb"))

    assert stream_response("key", "hi", "openai", "kimi-k3").text == "a\x1bb"


def test_error_event_marks_result_failed(monkeypatch, console):
    fake_post(monkeypatch, [*text_events("Partial rep"), *error_events("failed")])

    result = stream_response("key", "hi", "openai", "kimi-k3")

    assert result.failed is True
    assert result.text == "Partial rep"


def test_http_error_marks_result_failed(monkeypatch, console):
    fake_post(monkeypatch, [], status_code=500)

    assert stream_response("key", "hi", "openai", "kimi-k3").failed is True


def test_connection_error_marks_result_failed(monkeypatch, console):
    monkeypatch.setattr(
        client.requests,
        "post",
        MagicMock(side_effect=requests.exceptions.ConnectionError("down")),
    )

    assert stream_response("key", "hi", "openai", "kimi-k3").failed is True


# --- Client tools ------------------------------------------------------------


def function_call(call_id: str, arguments: str) -> dict:
    return {
        "id": f"fc_{call_id}",
        "type": "function_call",
        "status": "completed",
        "call_id": call_id,
        "name": "bash",
        "arguments": arguments,
    }


def function_call_events(call_id: str, arguments: str) -> list[str]:
    return [
        *sse("response.output_item.added", item=function_call(call_id, "")),
        *sse("response.function_call_arguments.delta", delta=arguments),
        *sse("response.function_call_arguments.done", arguments=arguments),
        *sse("response.output_item.done", item=function_call(call_id, arguments)),
    ]


def test_sends_tool_results_without_prompt(monkeypatch, console):
    post = fake_post(monkeypatch, completed())

    stream_response(
        "key",
        None,
        "openai",
        "kimi-k3",
        previous_response_id=RESPONSE_A,
        tool_results=[ToolResult("call-1", "out"), ToolResult("call-2", "declined")],
    )

    payload = sent_payload(post)
    assert payload["previous_response_id"] == RESPONSE_A
    assert payload["input"] == [
        {"type": "function_call_output", "call_id": "call-1", "output": "out"},
        {"type": "function_call_output", "call_id": "call-2", "output": "declined"},
    ]
    # These are sent again, so the model keeps them
    assert payload["tools"] == [client.BASH_TOOL_SPEC]
    assert payload["instructions"] == client.SYSTEM_PROMPT


def test_sends_tool_results_before_prompt(monkeypatch, console):
    post = fake_post(monkeypatch, completed())

    stream_response(
        "key",
        "go on",
        "openai",
        "kimi-k3",
        previous_response_id=RESPONSE_A,
        tool_results=[ToolResult("call-1", "out")],
    )

    assert sent_payload(post)["input"] == [
        {"type": "function_call_output", "call_id": "call-1", "output": "out"},
        {"type": "message", "role": "user", "content": "go on"},
    ]


def test_returns_tool_calls(monkeypatch, console):
    fake_post(
        monkeypatch,
        [
            *text_events("Let me look."),
            *function_call_events("call-1", '{"command": "ls"}'),
            *function_call_events("call-2", '{"command": "pwd"}'),
            *completed(),
        ],
    )

    result = stream_response("key", "hi", "openai", "kimi-k3")

    assert result.tool_calls == (
        ToolCall("call-1", "bash", {"command": "ls"}),
        ToolCall("call-2", "bash", {"command": "pwd"}),
    )
    assert result.failed is False
    assert output(console) == "Let me look.\n"


def test_reply_without_function_calls_has_no_tool_calls(monkeypatch, console):
    fake_post(monkeypatch, reply("Hi"))

    assert stream_response("key", "hi", "openai", "kimi-k3").tool_calls == ()


@pytest.mark.parametrize("arguments", ["", "not json", '"ls"', "[1]", None])
def test_tool_call_with_invalid_arguments_is_kept(arguments):
    event = {
        "type": "response.output_item.done",
        "item": {**function_call("call-1", ""), "arguments": arguments},
    }

    # The model waits for the result of every call
    assert extract_tool_call(event) == ToolCall("call-1", "bash", {})


@pytest.mark.parametrize(
    "event",
    [
        {"type": "response.output_item.added", "item": function_call("x", "{}")},
        {"type": "response.output_item.done", "item": {"type": "message"}},
        {"type": "response.output_item.done", "item": {"type": "function_call"}},
        {"type": "response.output_item.done"},
    ],
)
def test_other_events_have_no_tool_call(event):
    assert extract_tool_call(event) is None


# --- Server-side tools -------------------------------------------------------


def server_tool(
    name: str,
    args: dict | None = None,
    output: str | None = None,
    is_error: bool = False,
) -> dict:
    return {
        "id": "tc_1",
        "type": "synapse:tool_call",
        "call_id": "call_1",
        "name": name,
        "arguments": json.dumps(args or {}),
        "output": output,
        "is_error": is_error,
    }


def added(item: dict) -> dict:
    return {"type": "response.output_item.added", "item": item}


def done(item: dict) -> dict:
    return {"type": "response.output_item.done", "item": item}


SCRAPE_ARGS = {"url": "https://docs.example.com"}


def test_shows_server_tool_call_and_result(monkeypatch, console):
    fake_post(
        monkeypatch,
        [
            *text_events("Let me look that up."),
            *sse(
                "response.output_item.added",
                item=(server_tool("firecrawl_scrape", SCRAPE_ARGS)),
            ),
            *sse(
                "response.output_item.done",
                item=(server_tool("firecrawl_scrape", SCRAPE_ARGS, "page")),
            ),
            *text_events("Found it."),
            *completed(),
        ],
    )

    stream_response("key", "hi", "openai", "kimi-k3", web_search=True)

    text = output(console)
    started = "⟳ firecrawl scrape https://docs.example.com"
    assert text.index("Let me look that up.") < text.index(started)
    assert text.index(started) < text.index("✓ firecrawl scrape")
    assert text.index("✓ firecrawl scrape") < text.index("Found it.")
    assert "page" not in text


def test_shows_failed_server_tool_with_reason(monkeypatch, console):
    reason = "Tool 'firecrawl_scrape' failed with error: timeout\ntraceback"
    item = server_tool("firecrawl_scrape", output=reason, is_error=True)
    fake_post(
        monkeypatch, [*sse("response.output_item.done", item=(item)), *completed()]
    )

    stream_response("key", "hi", "openai", "kimi-k3", web_search=True)

    text = output(console)
    assert "✗ firecrawl scrape failed: Tool 'firecrawl_scrape' failed" in text
    assert "timeout" in text
    assert "traceback" not in text


def test_server_tool_names_and_details_escape_markup(monkeypatch, console):
    item = server_tool("web_[bold]search", {"query": "[red]x[/red]"})
    fake_post(
        monkeypatch, [*sse("response.output_item.added", item=(item)), *completed()]
    )

    stream_response("key", "hi", "openai", "kimi-k3")

    assert "⟳ web [bold]search [red]x[/red]" in output(console)


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (
            added(server_tool("scrape", SCRAPE_ARGS)),
            ServerToolActivity("scrape", "started", "https://docs.example.com"),
        ),
        (
            added(server_tool("crawl", {"urls": ["x", "y"]})),
            ServerToolActivity("crawl", "started", "x, y"),
        ),
        # Other inputs are shown as JSON
        (
            added(server_tool("t", {"n": 1})),
            ServerToolActivity("t", "started", '{"n": 1}'),
        ),
        (added(server_tool("t")), ServerToolActivity("t", "started")),
        (done(server_tool("t", output="ok")), ServerToolActivity("t", "success")),
        (done(server_tool("t", is_error=True)), ServerToolActivity("t", "error")),
        # The CLI shows its own tools itself
        (added(function_call("call-1", "{}")), None),
        (added({"type": "synapse:tool_call"}), None),
        ({"type": "response.created"}, None),
        ({"type": "other", "item": server_tool("t")}, None),
    ],
)
def test_extract_server_tool(event, expected):
    assert extract_server_tool(event) == expected


def test_long_tool_input_is_shortened():
    url = "https://example.com/" + "a" * 200

    activity = extract_server_tool(added(server_tool("t", {"url": url})))

    assert activity is not None
    assert len(activity.detail) == client.MAX_DETAIL_LENGTH
    assert activity.detail.endswith("…")
