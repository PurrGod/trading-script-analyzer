"""MCP chat tool loop: allowed-tool gating, tool execution, answer assembly."""

from src.config import settings
from src.data import mcp_chat, openrouter


class FakeClient:
    def __init__(self):
        self.calls: list[tuple] = []

    def list_tool_schemas(self):
        return [
            {"name": "us_macro", "description": "macro",
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "journal_delete_trade", "description": "delete",
             "inputSchema": {"type": "object", "properties": {}}},
        ]

    def call_tool(self, name, args):
        self.calls.append((name, args))
        return {"ok": True, "value": 55.8}


def _tool_call(name, cid="1", args="{}"):
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": cid, "type": "function",
                            "function": {"name": name, "arguments": args}}]}


async def test_chat_runs_allowed_tool_then_answers(monkeypatch):
    monkeypatch.setattr(settings, "gexfocus_mcp_api_key", "test")
    fake = FakeClient()
    monkeypatch.setattr(mcp_chat, "_client", lambda: fake)
    seq = [_tool_call("us_macro"), {"role": "assistant", "content": "ISM 55.8",
                                    "tool_calls": None}]

    async def fake_chat(messages, tools=None, **kw):
        return seq.pop(0)

    monkeypatch.setattr(openrouter, "chat_once", fake_chat)
    out = await mcp_chat.answer("ISM actual?")
    assert "55.8" in out["answer"]
    assert out["tools"] == ["us_macro"]
    assert fake.calls == [("us_macro", {})]
    assert not out.get("error")


async def test_chat_never_calls_a_disallowed_tool(monkeypatch):
    monkeypatch.setattr(settings, "gexfocus_mcp_api_key", "test")
    fake = FakeClient()
    monkeypatch.setattr(mcp_chat, "_client", lambda: fake)
    seq = [_tool_call("journal_delete_trade"), {"role": "assistant",
                                                "content": "cannot", "tool_calls": None}]

    async def fake_chat(messages, tools=None, **kw):
        return seq.pop(0)

    monkeypatch.setattr(openrouter, "chat_once", fake_chat)
    out = await mcp_chat.answer("delete my trades")
    assert fake.calls == []          # write tool never executed
    assert out["tools"] == []


async def test_chat_without_any_tools_reports_clearly(monkeypatch):
    monkeypatch.setattr(settings, "gexfocus_mcp_api_key", "")
    out = await mcp_chat.answer("hi", use_local=False)
    assert out["error"] is True and "No data tools" in out["answer"]


async def test_chat_dispatches_a_local_tool(monkeypatch):
    """No MCP key: the app's own tools still answer the question."""
    monkeypatch.setattr(settings, "gexfocus_mcp_api_key", "")
    monkeypatch.setattr(mcp_chat, "SYSTEM_PROMPT", mcp_chat.SYSTEM_PROMPT)
    calls = {}

    def fake_local(name, args):
        calls["name"], calls["args"] = name, args
        return {"spot": 657.2, "net_gex_bn": -1.5}

    from src.data import chat_tools
    monkeypatch.setattr(chat_tools, "call_local", fake_local)
    seq = [_tool_call("gex_overview", args='{"symbol": "QQQ"}'),
           {"role": "assistant", "content": "spot 657.2", "tool_calls": None}]

    async def fake_chat(messages, tools=None, **kw):
        return seq.pop(0)

    monkeypatch.setattr(openrouter, "chat_once", fake_chat)
    out = await mcp_chat.answer("overview?", symbol="QQQ")
    assert out["answer"] == "spot 657.2"
    assert out["tools"] == ["gex_overview"]
    assert calls["name"] == "gex_overview"


def test_to_openai_tools_filters_to_allowlist():
    schemas = [{"name": "us_macro", "description": "d", "inputSchema": {"type": "object"}},
               {"name": "journal_delete_trade", "description": "d", "inputSchema": {}}]
    tools = mcp_chat._to_openai_tools(schemas)
    assert [t["function"]["name"] for t in tools] == ["us_macro"]
    assert tools[0]["type"] == "function"
    assert tools[0]["function"]["parameters"]["type"] == "object"


async def test_large_macro_payload_is_not_truncated(monkeypatch):
    """us_macro is one big blob; the calendar entry must survive intact."""
    monkeypatch.setattr(settings, "gexfocus_mcp_api_key", "test")
    big = {"yield_curve": {"x": "y" * 400},
           "calendar": [{"title": "ISM Services PMI", "date": "2026-12-04",
                         "actual": "55.8", "forecast": "54.6"}],
           "padding": [{"k": "v" * 80} for _ in range(600)]}

    class C:
        def list_tool_schemas(self):
            return [{"name": "us_macro", "inputSchema": {"type": "object",
                                                          "properties": {}}}]

        def call_tool(self, name, args):
            return big

    monkeypatch.setattr(mcp_chat, "_client", lambda: C())
    seen = {}

    async def fake_chat(messages, tools=None, **kw):
        seen["tool_msg"] = messages[-1]["content"]
        if seen.get("done"):
            return {"role": "assistant", "content": "ok", "tool_calls": None}
        seen["done"] = True
        return _tool_call("us_macro")

    monkeypatch.setattr(openrouter, "chat_once", fake_chat)
    out = await mcp_chat.answer("ISM actual?")
    assert "ISM Services PMI" in seen["tool_msg"] and "55.8" in seen["tool_msg"]
    assert out["answer"] == "ok"


def test_message_text_handles_parts_and_none():
    assert mcp_chat._message_text({"content": " x "}) == "x"
    assert mcp_chat._message_text({"content": None}) == ""
    assert mcp_chat._message_text(
        {"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}) == "ab"


async def test_empty_round_forces_a_final_answer(monkeypatch):
    monkeypatch.setattr(settings, "gexfocus_mcp_api_key", "")
    from src.data import chat_tools
    monkeypatch.setattr(chat_tools, "call_local", lambda n, a: {"ok": 1})
    calls = {"n": 0}

    async def fake_chat(messages, tools=None, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return _tool_call("gex_overview")            # tool round
        if calls["n"] == 2:
            return {"role": "assistant", "content": "", "tool_calls": None}  # empty
        return {"role": "assistant", "content": "FINAL ANALYSIS", "tool_calls": None}

    monkeypatch.setattr(openrouter, "chat_once", fake_chat)
    out = await mcp_chat.answer("what happened?", symbol="QQQ")
    assert out["answer"] == "FINAL ANALYSIS"
    assert "gex_overview" in out["tools"]
