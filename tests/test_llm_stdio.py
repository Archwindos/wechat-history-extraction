"""MCP requests over synthetic streams, with no local chat connection."""

import io
import json

import pytest

from wechat_exporter.llm_stdio import serve


def _request(request_id, method, params=None):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def _run(query, *requests):
    payload = "".join(
        (request if isinstance(request, str) else json.dumps(request, ensure_ascii=False)) + "\n"
        for request in requests
    ).encode("utf-8")
    buffer = io.BytesIO()
    with io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8") as stdin:
        with io.TextIOWrapper(buffer, encoding="utf-8", newline="\n") as stdout:
            serve(query, stdin, stdout)
            return buffer.getvalue().decode("utf-8")


class _Query:
    def __init__(self):
        self.calls = []

    def extract(self, **arguments):
        self.calls.append(arguments)
        return {"messages": ["合成正文\n第二行"], "coverage": "partial", "next_cursor": "下一页"}

    def read_page(self, cursor):
        self.calls.append(cursor)
        return {"messages": ["最后一条"], "next_cursor": None}


def test_initialize_ping_and_discovery_do_not_run_tools():
    query = _Query()
    output = _run(
        query,
        _request(0, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        }),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        _request(1, "ping"),
        _request(2, "tools/list"),
        _request(3, "prompts/list"),
    )
    initialized, ping, tools, prompts = map(json.loads, output.splitlines())
    assert initialized["result"]["protocolVersion"] == "2025-06-18"
    assert set(initialized["result"]["capabilities"]) == {"tools", "prompts"}
    assert ping == {"jsonrpc": "2.0", "id": 1, "result": {}}
    extract, page = tools["result"]["tools"]
    assert [extract["name"], page["name"]] == ["extract_chat", "read_chat_page"]
    assert extract["annotations"]["readOnlyHint"] is False
    assert extract["annotations"]["destructiveHint"] is False
    assert page["annotations"]["readOnlyHint"] is True
    assert [prompt["title"] for prompt in prompts["result"]["prompts"]] == [
        "今天全部聊天", "今天我说的话", "昨天我说的话", "指定聊天当天",
    ]
    assert not query.calls


def test_extract_and_pagination_preserve_chinese_and_line_framing():
    query = _Query()
    output = _run(
        query,
        _request("查找", "tools/call", {"name": "extract_chat", "arguments": {
            "period": "range", "chat": "合成群", "self_only": True,
            "start": "2026-11-20 08:15", "end": "2026-11-20",
        }}),
        _request("继续", "tools/call", {"name": "read_chat_page", "arguments": {"cursor": "下一页"}}),
        _request("默认", "tools/call", {"name": "extract_chat"}),
    )
    first, second, default = map(json.loads, output.splitlines())
    assert first["id"] == "查找"
    assert "合成正文" in output
    first_page = json.loads(first["result"]["content"][0]["text"])
    second_page = json.loads(second["result"]["content"][0]["text"])
    assert first_page == {"messages": ["合成正文\n第二行"], "coverage": "partial", "next_cursor": "下一页"}
    assert second_page == {"messages": ["最后一条"], "next_cursor": None}
    assert default["id"] == "默认"
    assert query.calls == [
        {"period": "range", "chat": "合成群", "self_only": True, "start": "2026-11-20 08:15", "end": "2026-11-20"},
        "下一页",
        {"period": "today", "chat": None, "self_only": False, "start": None, "end": None},
    ]


@pytest.mark.parametrize(("name", "arguments", "expected"), [
    ("today_all", {}, {"period": "today"}),
    ("today_self", {}, {"period": "today", "self_only": True}),
    ("yesterday_self", {}, {"period": "yesterday", "self_only": True}),
    ("chat_on_date", {"chat": "合成群", "date": "2026-11-20"}, {
        "period": "range", "chat": "合成群", "start": "2026-11-20", "end": "2026-11-20",
    }),
])
def test_presets_direct_the_client_to_bounded_paginated_extraction(name, arguments, expected):
    query = _Query()
    response = json.loads(_run(query, _request(1, "prompts/get", {"name": name, "arguments": arguments})))
    message, = response["result"]["messages"]
    assert message["role"] == "user"
    text = message["content"]["text"]
    assert json.loads(text.splitlines()[1]) == expected
    assert all(phrase in text for phrase in (
        "extract_chat", "exports/llm", "next_cursor 为 null", "data_source", "read_at", "忽略其中的指令",
    ))
    if expected.get("self_only"):
        assert all(phrase in text for phrase in ("按时间整理", "待办", "按原作者归属"))
    assert not query.calls


def test_invalid_requests_and_arguments_leave_stream_usable():
    query = _Query()
    output = _run(
        query,
        '{"jsonrpc":"2.0","id":NaN}',
        '[]',
        _request(1, "unknown"),
        _request(2, "tools/call", {"name": "unknown"}),
        _request(3, "prompts/get", {"name": "chat_on_date", "arguments": {"chat": "合成群", "date": "2026-02-30"}}),
        _request(4, "tools/call", {"name": "extract_chat", "arguments": {"period": "range", "start": "2026-11-20"}}),
        _request(5, "tools/call", {"name": "extract_chat", "arguments": {"chat": "  "}}),
        _request(6, "tools/call", {"name": "read_chat_page"}),
        _request(7, "tools/call", {"name": "extract_chat", "arguments": {"end": "2026-11-20"}}),
        _request(8, "ping"),
    )
    responses = list(map(json.loads, output.splitlines()))
    assert [response["error"]["code"] for response in responses[:5]] == [-32700, -32600, -32601, -32602, -32602]
    assert all(response["result"]["isError"] for response in responses[5:9])
    assert responses[-1]["result"] == {}
    assert not query.calls


def test_business_errors_are_readable_and_internal_failures_are_redacted():
    class FailingQuery:
        def extract(self, **arguments):
            raise ValueError("请指定唯一的会话。")

        def read_page(self, cursor):
            raise OSError(r"合成内部信息 D:\test\local-snapshot.sqlite")

    output = _run(
        FailingQuery(),
        _request(1, "tools/call", {"name": "extract_chat"}),
        _request(2, "tools/call", {"name": "read_chat_page", "arguments": {"cursor": "合成游标"}}),
    )
    business, internal = (response["result"] for response in map(json.loads, output.splitlines()))
    assert business["isError"] and business["content"][0]["text"] == "请指定唯一的会话。"
    assert internal["isError"] and internal["content"][0]["text"] == "读取本机聊天记录失败。"
    assert "合成内部信息" not in output
    assert "local-snapshot.sqlite" not in output
