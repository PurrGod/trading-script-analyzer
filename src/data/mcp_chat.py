"""Chat tool loop: our own local data tools + optional GEXfocus MCP tools.

A human typing in the window is interactive use. The server holds every key;
the browser never sees them. Two tool families are offered:
  * local (src/data/chat_tools.py) — the app's own ladder, session history,
    expiry gamma heatmap, price path, and move↔news. Works with no MCP key.
  * GEXfocus MCP — externals we don't hold (macro calendar actuals, fundamentals,
    insiders). Read-only subset only; the journal write tools are excluded.
"""

from __future__ import annotations

import asyncio
import json

from src.config import settings

# MCP tools we allow (read-only). Writes (journal_create_trade / _delete_trade)
# and the unrelated Chile feeds are excluded.
ALLOWED_TOOLS = {
    "intraday_structure", "general_intraday_structure", "swing_structure",
    "heatmaps", "general_heatmap", "us_macro", "us_market_summary",
    "us_earnings_calendar", "us_dividends_calendar", "us_ipos_calendar",
    "us_insider_trades", "us_insider_trading_detail", "us_etf_info",
    "us_price_target", "us_ratios", "journal_dashboard", "journal_trades",
    "journal_brokers",
}
LOCAL_TOOL_NAMES = {"gex_overview", "gex_history", "price_window",
                    "gamma_shifts", "expiry_heatmap", "moves_news"}
_LOCAL_NEEDS_SYMBOL = {"gex_overview", "gex_history", "price_window",
                       "gamma_shifts", "expiry_heatmap"}

SYSTEM_PROMPT = (
    "You are a market-data assistant inside a SPY/QQQ options trading window. "
    "Answer the user's question by CALLING the provided tools for the data you "
    "need, then explaining what the numbers show. You have two tool families: "
    "local tools over this app's own live data (gex_overview, gex_history, "
    "price_window, expiry_heatmap, moves_news) and GEXfocus MCP tools for macro, "
    "fundamentals and insiders.\n"
    "Prefer the local tools for questions about the strike ladder, price action, "
    "gamma flip/walls, exposure concentration and intraday behaviour, since they "
    "carry this session's history; the MCP returns single snapshots only.\n"
    "Rules: quote numbers exactly; name the tool/field they came from; never "
    "invent, infer or interpolate missing values; gamma, flow, walls and macro "
    "figures are DESCRIPTIVE structure and context, NOT trade advice or "
    "directional predictions — say plainly that sign/shape is not direction. A "
    "headline coincident with a move is a TIMING coincidence, not a proven cause; "
    "say so. If a tool errors or data is missing, report that. Be concise. "
    "Plain text."
)

MAX_ROUNDS = 6
# us_macro is one large blob; keep the whole payload (models have >=200k ctx).
MAX_TOOL_CHARS = 200000


def _message_text(msg) -> str:
    """Assistant text regardless of content shape (str, None, or parts list)."""
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict) and p.get("type") in ("text", "output_text"):
                parts.append(str(p.get("text") or ""))
        return "".join(parts).strip()
    return ""


def _to_openai_tools(schemas: list[dict]) -> list[dict]:
    out = []
    for t in schemas:
        name = t.get("name")
        if name not in ALLOWED_TOOLS:
            continue
        params = t.get("inputSchema")
        if not isinstance(params, dict) or params.get("type") != "object":
            props = params.get("properties", {}) if isinstance(params, dict) else {}
            params = {"type": "object", "properties": props}
        out.append({"type": "function", "function": {
            "name": name,
            "description": (t.get("description") or "")[:900],
            "parameters": params,
        }})
    return out


def _client():
    from src.data.mcp_client import McpClient

    return McpClient(settings.gexfocus_mcp_api_key, url=settings.gexfocus_mcp_url)


async def answer(question: str, history: list[dict] | None = None, *,
                 model: str | None = None, symbol: str | None = None,
                 digest: str | None = None, use_mcp: bool = True,
                 use_local: bool = True) -> dict:
    """Run the tool loop and return {answer, tools, error?}."""
    from src.data import chat_tools
    from src.data.openrouter import chat_once

    tools: list[dict] = []
    if use_local:
        tools += chat_tools.local_tool_schemas()
    mcp_ok = bool(use_mcp and settings.gexfocus_mcp_api_key)
    if mcp_ok:
        try:
            schemas = await asyncio.to_thread(_client().list_tool_schemas)
            tools += _to_openai_tools(schemas)
        except Exception:
            mcp_ok = False  # keep the local tools; report nothing to the user
    if not tools:
        return {"answer": "No data tools available — start `watch` or set "
                          "GEXFOCUS_MCP_API_KEY.", "error": True}

    system = SYSTEM_PROMPT
    if digest:
        system += "\n\nCURRENT STATE (auto-collected):\n" + digest
    messages: list[dict] = [{"role": "system", "content": system}]
    for m in (history or [])[-8:]:
        if m.get("role") in ("user", "assistant") and m.get("content"):
            messages.append({"role": m["role"], "content": str(m["content"])[:4000]})
    messages.append({"role": "user", "content": question})

    used: list[str] = []
    try:
        for _ in range(MAX_ROUNDS):
            msg = await chat_once(messages, tools, model=model)
            if msg is None and model:
                msg = await chat_once(messages, tools, model=settings.openrouter_model)
            if msg is None:
                return {"answer": "Chat model unavailable (check the OpenRouter key/model).",
                        "tools": used, "error": True}
            calls = msg.get("tool_calls")
            if not calls:
                text = _message_text(msg)
                if text:
                    return {"answer": text, "tools": used}
                break  # empty content, no calls -> force a final answer below
            messages.append({"role": "assistant", "content": _message_text(msg),
                             "tool_calls": calls})
            for call in calls:
                fn = call.get("function") or {}
                name = fn.get("name")
                raw = fn.get("arguments")
                try:
                    args = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
                except ValueError:
                    args = {}
                if not isinstance(args, dict):
                    args = {}
                if name in LOCAL_TOOL_NAMES:
                    used.append(name)
                    if name in _LOCAL_NEEDS_SYMBOL and not args.get("symbol") and symbol:
                        args["symbol"] = symbol
                    result: object = await asyncio.to_thread(chat_tools.call_local, name, args)
                elif name in ALLOWED_TOOLS and mcp_ok:
                    used.append(name)
                    try:
                        result = await asyncio.to_thread(_client().call_tool, name, args)
                    except Exception as exc:
                        result = {"error": str(exc)[:200]}
                else:
                    result = {"error": "tool not permitted"}
                messages.append({
                    "role": "tool", "tool_call_id": call.get("id"),
                    "content": json.dumps(result, default=str)[:MAX_TOOL_CHARS]})
        # Forced final answer with NO tools, so the model must return prose even
        # when a round ended empty or the tool budget was exhausted.
        messages.append({"role": "user", "content":
                         "Answer now in 3-8 sentences, plain text, using only the "
                         "data returned by the tools above."})
        final = await chat_once(messages, None, model=model, max_tokens=1200)
        if final is None and model:
            final = await chat_once(messages, None, model=settings.openrouter_model,
                                    max_tokens=1200)
        text = _message_text(final) if final else ""
        return {"answer": text or "No answer produced — try a narrower question.",
                "tools": used}
    except Exception as exc:
        return {"answer": f"Chat error: {str(exc)[:200]}", "tools": used, "error": True}
