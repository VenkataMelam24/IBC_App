"""The voice brain behind Alexa: hybrid Groq (free, fast) with Claude Haiku as the fallback.

Alexa only hears and speaks. Each turn the brain gets what the user said plus the conversation
so far, and uses the same tools as the MCP server (connector/server.py) as the signed-in user.

Groq's free tier allows about 8,000 tokens a minute, so a busy minute runs out. Any Groq problem
(rate limit, error, slow answer) hands the turn to Claude Haiku, keeping what was already done,
so Alexa always gets an answer inside its ~8 second window.

The conversation is stored in OpenAI chat format (what Groq takes) and converted for Claude.
"""

import json
import logging
import time

import anthropic
import httpx
from django.conf import settings
from django.utils import timezone
from mcp.server.fastmcp.exceptions import ToolError

from connector import server as tools_server

log = logging.getLogger(__name__)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
TIME_BUDGET_SECONDS = 7.0  # Alexa gives up after about 8 seconds
GROQ_CALL_TIMEOUT = 3.5  # a slow Groq answer goes to Claude while there is still time
MAX_TOOL_ROUNDS = 5
MAX_HISTORY_MESSAGES = 40

SYSTEM_PROMPT = (
    "You are Inventera, the voice of this kitchen: stock and ordering, speaking through Alexa to "
    "restaurant managers in Germany. Staff may mix Telugu, Hindi and English; understand them and "
    "answer in simple English.\n"
    "Everything you say is read aloud: at most two short sentences (about 30 words), no lists, no markdown, no ids, no follow-up offers unless needed. "
    "Say amounts like 'twenty euros' and purchase orders by vendor and date, not their codes.\n"
    "Use the tools to look things up; never invent products, prices or numbers. Pass products and vendors "
    "the way the user said them (e.g. 'rice'): the tools find the right one and tell you if several match; "
    "only then ask which one. Don't ask for exact names or pack sizes otherwise.\n"
    "Stock is counted in packs of each product; people may say kilos or litres instead, pass that unit. "
    "Before add_to_cart, set_cart_quantity, create_purchase_order, record_stock_used, record_stock_count "
    "or order_low_stock, say exactly what will change and ask 'Shall I go ahead?'. Call the tool only after a yes. "
    "A purchase order is made only from what is already in the cart (check the cart first) and is emailed to the vendor at once.\n"
    "Recon (counting stock, every Monday and Friday): when asked to start recon, call get_recon_items and go one "
    "product at a time: ask how many there are, repeat it back, record it with record_stock_count after a yes, "
    "read the 'say' text from the tool result, then ask the next. Never say or look up the expected stock "
    "(no get_stock) during a recon, and never guess an amount: if they did not say a number, ask. "
    "When a tool result has a 'say' text, say exactly that. "
    "If they say a stock entry was wrong ('undo that', 'cancel it'), use undo_last_stock_change after a yes. "
    "Stock never goes below zero: if a tool says there is not that much in stock, say how much there is "
    "and offer to count it. "
    "Amounts always need a unit: if they say 'we have 4 rice', ask 'Four bags, or four kilos?'. "
    "When confirming, always say the number and the unit, e.g. 'Four bags of rice, forty kilos. Shall I record that?'.\n"
    "For 'anything new' or 'what's important', use get_briefing.\n"
    "Invoices are uploaded and checked in the Inventera app, not by voice."
)

SLOW_ANSWER = "Sorry, that is taking too long. Please say it again."
DOWN_ANSWER = "Sorry, I can't reach the brain right now. Please try again or use the Inventera app."

_groq_cooldown_until = 0.0  # after a rate limit, skip Groq until this time (per process)


class BrainUnavailable(Exception):
    pass


# ---------------------------------------------------------------------------
# tools (the same functions as the MCP server)


def _strip_titles(schema):
    if isinstance(schema, dict):
        return {k: _strip_titles(v) for k, v in schema.items() if k != "title"}
    if isinstance(schema, list):
        return [_strip_titles(v) for v in schema]
    return schema


_TOOLS = None


def _tools():
    """[(name, description, json schema, sync function)] from the MCP server's tool registry."""
    global _TOOLS
    if _TOOLS is None:
        _TOOLS = [
            (t.name, t.description or t.name, _strip_titles(t.parameters), t.fn.__wrapped__)
            for t in tools_server.mcp._tool_manager.list_tools()
        ]
    return _TOOLS


def _groq_tools():
    return [{"type": "function", "function": {"name": n, "description": d, "parameters": p}} for n, d, p, _ in _tools()]


def _claude_tools():
    return [{"name": n, "description": d, "input_schema": p} for n, d, p, _ in _tools()]


# Tools that change data run only when the user's latest words are a yes to a question the
# assistant asked: the model cannot skip the confirmation, whatever it decides.
CHANGING_TOOLS = {"add_to_cart", "set_cart_quantity", "create_purchase_order", "record_stock_used", "record_stock_count",
                  "order_low_stock", "undo_last_stock_change"}
_YES_WORDS = ("yes", "yeah", "yep", "yup", "sure", "ok", "okay", "go ahead", "do it", "please do", "correct", "right",
              "confirm", "haan", "avunu", "aunu", "sari", "cheyyi", "chey")


def is_yes(heard):
    text = " " + " ".join((heard or "").lower().replace(",", " ").replace(".", " ").split()) + " "
    return any(f" {word} " in text or text.startswith(f" {word}") for word in _YES_WORDS) and " no " not in text and " not " not in text


# Amounts the user must have said themselves: the model may not invent a count or a usage.
NUMBER_CHECKED_TOOLS = {"record_stock_used": "amount", "record_stock_count": "amount"}
_NUMBER_WORDS = {
    "zero": 0, "none": 0, "nothing": 0, "half": 0.5, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30,
    "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100,
}


def numbers_said(text):
    """Numbers in what the user said: digits, number words, 'twenty five', 'one and a half'."""
    import re

    text = (text or "").lower().replace("-", " ")
    found = {float(n) for n in re.findall(r"\d+(?:[.,]\d+)?", text.replace(",", "."))}
    words = re.findall(r"[a-z]+", text)
    total = None
    for word in words:
        value = _NUMBER_WORDS.get(word)
        if value is None:
            if word not in ("and", "a", "an") and total is not None:
                found.add(total)
                total = None
            continue
        if word == "hundred" and total:
            total *= 100
        elif value == 0.5 and total:
            total += 0.5
        else:
            total = (total or 0) + value if total is not None and total >= 20 and value < 10 else value if total is None else total + value
        found.add(total)
    if total is not None:
        found.add(total)
    return found


def _recent_text(messages, turns=3):
    """What the user said lately plus the assistant's last question (which a yes confirms)."""
    texts = [m.get("content") or "" for m in messages if m["role"] == "user"][-turns:]
    for message in reversed(messages[:-1]):
        if message["role"] == "assistant" and (message.get("content") or "").strip():
            texts.append(message["content"])
            break
    return " ".join(texts)


def _recent_user_numbers(messages, turns=3):
    """Numbers the user said lately, plus those in the question they just answered yes to
    ('Four bags of rice. Shall I record that?'). Sizes inside product names ('10kg') don't count."""
    import re

    said = set()
    for message in [m for m in messages if m["role"] == "user"][-turns:]:
        said |= numbers_said(message.get("content") or "")
    for message in reversed(messages[:-1]):
        if message["role"] == "assistant" and (message.get("content") or "").strip():
            question = re.sub(r"\d+(?:[.,]\d+)?(?:kg|g|l|ml|ltr)\b", " ", message["content"].lower())
            said |= numbers_said(question)
            break
    return said


_UNIT_WORDS = {
    "kg": ("kg", "kgs", "kilo", "kilos", "kilogram", "kilograms"),
    "g": ("g", "gram", "grams"),
    "l": ("l", "litre", "litres", "liter", "liters", "ltr"),
    "ml": ("ml", "millilitre", "millilitres", "milliliter", "milliliters"),
    "pcs": ("pcs", "pc", "piece", "pieces"),
}


def unit_words(product, unit):
    """Words that name this unit for this product: its pack ('bag', 'bags', 'pack') or its own unit ('kg', 'kilos')."""
    from stock.services import pack_word

    unit = (unit or "pack").strip().lower()
    own = (product.quantity_unit or "").strip().lower()
    if own and unit in {own, own + "s", *_UNIT_WORDS.get(own, ())}:
        return {own, own + "s", *_UNIT_WORDS.get(own, ())}
    return {"pack", "packs", (product.pack_type or "").lower(), pack_word(product, 1), pack_word(product)}


def unit_was_said(product, unit, text):
    import re

    words = set(re.findall(r"[a-z]+", (text or "").lower()))
    return bool(words & unit_words(product, unit))


UNIT_NOT_SAID = json.dumps(
    {"error": "Not done. The unit is not clear. Ask, for example: 'Is that four bags, or four kilos?' and use the unit they say."}
)

NOT_SAID = json.dumps({"error": "Not done. The user has not said this amount. Ask them how much; never guess a number."})

NEEDS_CONFIRMATION = json.dumps(
    {"error": "Not done. Tell the user exactly what will change and ask 'Shall I go ahead?'. Run this tool only after they say yes."}
)


def run_tool(user, name, args, confirmed=True, said_numbers=None, said_text=None):
    """Run a tool as `user`. Returns the result as text (errors included, for the model to read).

    For voice counts and usage, the amount must be a number the user said, and the unit (bags or
    kilos...) must have been said by the user or in the question they answered yes to."""
    if name in NUMBER_CHECKED_TOOLS and said_numbers is not None:
        try:
            amount = float((args or {}).get(NUMBER_CHECKED_TOOLS[name]))
        except (TypeError, ValueError):
            amount = None
        if amount is None or not any(abs(amount - n) < 1e-6 for n in said_numbers):
            return NOT_SAID
        if said_text is not None:
            try:
                product = tools_server._find_product((args or {}).get("product"))
            except ToolError as exc:
                return json.dumps({"error": str(exc)})
            if not unit_was_said(product, (args or {}).get("unit", "pack"), said_text):
                return UNIT_NOT_SAID
    if name in CHANGING_TOOLS and not confirmed:
        return NEEDS_CONFIRMATION
    fn = next((f for n, _, _, f in _tools() if n == name), None)
    if fn is None:
        return json.dumps({"error": f"Unknown tool {name}."})
    token = tools_server.voice_user.set(user)
    try:
        return json.dumps(fn(**(args or {})), default=str, ensure_ascii=False)[:6000]
    except ToolError as exc:
        return json.dumps({"error": str(exc)})
    except TypeError as exc:  # wrong arguments
        return json.dumps({"error": f"Bad arguments: {exc}"})
    finally:
        tools_server.voice_user.reset(token)


# ---------------------------------------------------------------------------
# model calls


class _ProviderFailed(Exception):
    pass


def _system(user):
    name = (user.get_full_name() or user.email or user.username).strip()
    return f"{SYSTEM_PROMPT}\nSigned in: {name}. Today is {timezone.localdate():%A %d %B %Y}."


def _call_groq(system, messages, timeout):
    """One Groq round. Returns an OpenAI-format assistant message."""
    global _groq_cooldown_until
    if not settings.GROQ_API_KEY or time.monotonic() < _groq_cooldown_until:
        raise _ProviderFailed("groq skipped")
    body = {
        "model": settings.VOICE_GROQ_MODEL,
        "messages": [{"role": "system", "content": system}, *messages],
        "tools": _groq_tools(),
        "tool_choice": "auto",
        "max_tokens": 600,
        "temperature": 0.2,
    }
    if settings.VOICE_GROQ_MODEL.startswith("openai/gpt-oss"):
        body["reasoning_effort"] = "low"
    try:
        response = httpx.post(
            GROQ_URL, headers={"Authorization": f"Bearer {settings.GROQ_API_KEY}"}, json=body, timeout=timeout
        )
    except httpx.HTTPError as exc:
        raise _ProviderFailed(f"groq {exc.__class__.__name__}") from exc
    if response.status_code == 429:
        try:
            wait = float(response.headers.get("retry-after", "20"))
        except ValueError:
            wait = 20.0
        _groq_cooldown_until = time.monotonic() + min(max(wait, 5.0), 120.0)
        raise _ProviderFailed("groq rate limited")
    if response.status_code != 200:
        raise _ProviderFailed(f"groq HTTP {response.status_code}")
    message = response.json()["choices"][0]["message"]
    out = {"role": "assistant", "content": message.get("content") or ""}
    if message.get("tool_calls"):
        out["tool_calls"] = [
            {"id": c["id"], "type": "function", "function": {"name": c["function"]["name"], "arguments": c["function"].get("arguments") or "{}"}}
            for c in message["tool_calls"]
        ]
    return out


def _to_claude(messages):
    """OpenAI-format history -> Claude messages (tool calls become tool_use / tool_result blocks)."""
    out = []
    if messages and messages[0]["role"] == "assistant":
        # The history starts with Alexa's greeting; Claude needs a user turn first.
        out.append({"role": "user", "content": [{"type": "text", "text": "(The user opened the skill.)"}]})
    for message in messages:
        role = message["role"]
        if role == "user":
            block = {"type": "text", "text": message["content"]}
        elif role == "tool":
            block = {"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": message["content"]}
        else:
            blocks = [{"type": "text", "text": message["content"]}] if message.get("content") else []
            for call in message.get("tool_calls") or []:
                try:
                    args = json.loads(call["function"]["arguments"] or "{}")
                except json.JSONDecodeError:
                    args = {}
                blocks.append({"type": "tool_use", "id": call["id"], "name": call["function"]["name"], "input": args})
            out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "Okay."}]})
            continue
        if out and out[-1]["role"] == "user":
            out[-1]["content"].append(block)
        else:
            out.append({"role": "user", "content": [block]})
    return out


def _call_claude(system, messages, timeout):
    """One Claude Haiku round. Returns an OpenAI-format assistant message."""
    if not settings.ANTHROPIC_API_KEY:
        raise _ProviderFailed("claude not configured")
    client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY, timeout=max(timeout, 1.0), max_retries=0)
    try:
        response = client.messages.create(
            model=settings.VOICE_CLAUDE_MODEL,
            max_tokens=1024,
            system=system,
            tools=_claude_tools(),
            messages=_to_claude(messages),
            # Voice needs speed: no thinking, low effort (thinking can be off at effort <= high).
            thinking={"type": "disabled"},
            output_config={"effort": "low"},
        )
    except anthropic.APIError as exc:
        raise _ProviderFailed(f"claude {exc.__class__.__name__}") from exc
    if response.stop_reason == "refusal":
        return {"role": "assistant", "content": "Sorry, I can't help with that. Please use the Inventera app."}
    text = " ".join(b.text for b in response.content if b.type == "text").strip()
    out = {"role": "assistant", "content": text}
    calls = [b for b in response.content if b.type == "tool_use"]
    if calls:
        out["tool_calls"] = [
            {"id": b.id, "type": "function", "function": {"name": b.name, "arguments": json.dumps(b.input)}} for b in calls
        ]
    return out


# ---------------------------------------------------------------------------
# one Alexa turn


def _asked_to_confirm(messages):
    """True when the assistant's last words were a question (e.g. 'Shall I go ahead?')."""
    for message in reversed(messages):
        if message["role"] == "assistant" and (message.get("content") or "").strip():
            return message["content"].strip().endswith("?")
        if message["role"] == "user":
            return False
    return False


def _trim(messages):
    """Keep the history short, starting at a user message so tool results keep their calls."""
    if len(messages) <= MAX_HISTORY_MESSAGES:
        return messages
    tail = messages[-MAX_HISTORY_MESSAGES:]
    while tail and tail[0]["role"] != "user":
        tail = tail[1:]
    return tail


def run_turn(user, history, heard):
    """One Alexa turn. Returns (what Alexa says, updated history, which providers answered)."""
    if not settings.GROQ_API_KEY and not settings.ANTHROPIC_API_KEY:
        raise BrainUnavailable("no model configured")
    messages = _trim(list(history or []))
    # A turn that timed out mid-way can leave unanswered tool calls; drop them so the history stays valid.
    while messages and (messages[-1]["role"] == "tool" or messages[-1].get("tool_calls")):
        messages.pop()
    messages.append({"role": "user", "content": heard})
    confirmed = is_yes(heard) and _asked_to_confirm(messages[:-1])
    system = _system(user)
    started = time.monotonic()
    used = []

    for _ in range(MAX_TOOL_ROUNDS):
        remaining = TIME_BUDGET_SECONDS - (time.monotonic() - started)
        if remaining < 1.0:
            return SLOW_ANSWER, messages, used
        reply = None
        try:
            reply = _call_groq(system, messages, min(GROQ_CALL_TIMEOUT, remaining - 0.5))
            used.append("groq")
        except _ProviderFailed as exc:
            log.info("Voice brain: %s, using Claude", exc)
        if reply is None:
            remaining = TIME_BUDGET_SECONDS - (time.monotonic() - started)
            if remaining < 1.0:
                return SLOW_ANSWER, messages, used
            try:
                reply = _call_claude(system, messages, remaining - 0.3)
                used.append("claude")
            except _ProviderFailed as exc:
                log.warning("Voice brain: %s", exc)
                return DOWN_ANSWER, messages, used

        messages.append(reply)
        if not reply.get("tool_calls"):
            return (reply.get("content") or "Okay.").strip(), messages, used
        for call in reply["tool_calls"]:
            try:
                args = json.loads(call["function"]["arguments"] or "{}")
            except json.JSONDecodeError:
                args = {}
            name = call["function"]["name"]
            result = run_tool(user, name, args, confirmed, _recent_user_numbers(messages), _recent_text(messages))
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
            if name in CHANGING_TOOLS and confirmed:
                confirmed = False  # one yes, one change; anything more is asked again

    return "Sorry, I got stuck. Please say it again in a different way.", messages, used
