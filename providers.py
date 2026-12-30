"""Wire formats for bounded review actions. No user-provided hosts or model IDs."""
from dataclasses import dataclass
import json
import math
import re


@dataclass(frozen=True)
class Profile:
    provider: str
    model: str
    key: str
    protocol: str
    url: str

    def headers(self, secret):
        if self.provider == "Google":
            return {"x-goog-api-key": secret}
        if self.provider == "Anthropic":
            return {"x-api-key": secret, "anthropic-version": "2026-10-21"}
        if self.provider == "Groq":
            # Identify the application explicitly. Groq rejects urllib's generic client name.
            return {"Authorization": "Bearer " + secret, "User-Agent": "AcmeInvoiceReview/1.0"}
        return {"Authorization": "Bearer " + secret}


def openai(protocol, model):
    return Profile("OpenAI", model, "OPENAI_API_KEY", protocol, "https://api.openai.com/v1/" + protocol)


MODES = {
    "decisions": openai("decisions", "gpt-6-luna"),
    "luna": openai("responses", "gpt-6-luna"),
    "nano": openai("responses", "gpt-5.4-nano"),
    "grok": Profile("xAI", "grok-4.7", "XAI_API_KEY", "responses", "https://api.grok.com/v1/responses"),
    "gemini": Profile("Google", "gemini-3.5-flash-lite", "GEMINI_API_KEY", "generateContent",
                      "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"),
    "claude": Profile("Anthropic", "claude-haiku-5-5", "ANTHROPIC_API_KEY", "messages",
                      "https://api.anthropic.com/v1/messages"),
    "mistral": Profile("Mistral", "mistral-small-2603", "MISTRAL_API_KEY", "chat",
                       "https://api.mistral.ai/v1/chat/completions"),
    "groq": Profile("Groq", "openai/gpt-oss-20b", "GROQ_API_KEY", "chat",
                    "https://api.groq.com/openai/v1/chat/completions"),
    "deepseek": Profile("DeepSeek", "deepseek-flash", "DEEPSEEK_API_KEY", "chat",
                        "https://api.deepseek.com/chat/completions"),
    "openrouter": Profile("OpenRouter", "openai/gpt-oss-20b", "OPENROUTER_API_KEY", "chat",
                          "https://openrouter.ai/api/v1/chat/completions"),
}


def request_body(profile, name, instructions, evidence, choices):
    model = profile.model
    if profile.protocol == "decisions":
        return dict(model=model, input=[dict(role="user", content=[dict(type="input_json", data=evidence)])],
                    questions=[dict(type="choice", name=name, instructions=instructions,
                                    choices=[dict(value=c) for c in choices])])

    schema = dict(type="object", required=["action"], additionalProperties=False,
                  properties={"action": dict(type="string", enum=list(choices))})
    value = json.dumps(evidence, sort_keys=True)
    user = dict(role="user", content=value)
    system = dict(role="system", content=instructions)
    if profile.protocol == "generateContent":
        return dict(systemInstruction={"parts": [{"text": instructions}]},
                    contents=[{"role": "user", "parts": [{"text": value}]}],
                    generationConfig=dict(responseMimeType="application/json", responseJsonSchema=schema,
                                          maxOutputTokens=1024, thinkingConfig={"thinkingLevel": "MINIMAL"}))
    if profile.protocol == "messages":
        return dict(model=model, system=instructions, messages=[user], max_tokens=512,
                    thinking={"type": "disabled"}, output_config=dict(format=dict(type="json_schema", schema=schema)))

    spec = dict(name=name, strict=True, schema=schema)
    if profile.protocol == "responses":
        fmt = {"format": dict(type="json_schema", **spec)}
        if profile.provider == "xAI":
            return dict(model=model, store=False, reasoning={"effort": "low"}, input=[system, user],
                        text=fmt, max_output_tokens=2048)
        return dict(model=model, store=False, reasoning={"effort": "none"}, instructions=instructions,
                    input=value, text=fmt, max_output_tokens=128)

    request = dict(model=model, messages=[system, user],
                   response_format=dict(type="json_schema", json_schema=spec))
    if profile.provider == "DeepSeek":
        # JSON mode guarantees syntax only. The same strict local check runs for every provider.
        system["content"] += ' Return only JSON like {"action":"<one allowed value>"}. Allowed actions: ' + json.dumps(choices)
        request.update(max_tokens=128, thinking={"type": "disabled"}, response_format={"type": "json_object"})
    elif profile.provider == "Mistral":
        request.update(max_tokens=256, reasoning_effort="none")
    elif profile.provider == "Groq":
        request.update(max_completion_tokens=1024, reasoning_effort="low", include_reasoning=False)
    elif profile.provider == "OpenRouter":
        request.update(max_tokens=2048, provider=dict(require_parameters=True, allow_fallbacks=False))
    return request


def unique_fields(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate field")
    return result


def answer_text(data, protocol):
    """Read exactly one complete assistant answer. Never consume a partial choice or tool call."""
    if protocol == "responses":
        if data["status"] != "completed" or data.get("incomplete_details"):
            raise ValueError("Incomplete response")
        msg, = (o for o in data["output"] if o["type"] != "reasoning")
        item, = msg["content"]
        if (msg["type"] != "message" or msg["role"] != "assistant" or
                msg["status"] != "completed" or item["type"] != "output_text"):
            raise ValueError("No action")
        return item["text"]
    if protocol == "generateContent":
        candidate, = data["candidates"]
        msg = candidate["content"]
        item, = msg["parts"]
        if (candidate["finishReason"] != "STOP" or msg["role"] != "model" or item.get("thought")
                or item.keys() - {"text", "thoughtSignature", "thought"}):
            raise ValueError("No final candidate")
        return item["text"]
    if protocol == "messages":
        item, = data["content"]
        if (data["type"] != "message" or data["role"] != "assistant" or data["stop_reason"] != "end_turn"
                or item["type"] != "text"):
            raise ValueError("No final message")
        return item["text"]
    choice, = data["choices"]
    msg = choice["message"]
    if (choice["finish_reason"] != "stop" or choice.get("error") or msg["role"] != "assistant"
            or msg.get("refusal") or msg.get("tool_calls") or msg.get("function_call")):
        raise ValueError("No final choice")
    return msg["content"]


def unpack(data, profile, name, choices):
    if data.get("error") is not None:
        raise ValueError("Provider error")
    model = data["modelVersion" if profile.protocol == "generateContent" else "model"]
    pattern = re.escape(profile.model)
    if profile.provider in ("OpenAI", "xAI"):
        pattern += r"(?:-\d{4}-\d{2}-\d{2})?"
    elif profile.provider == "Google":
        pattern += r"(?:-\d{3})?"
    elif profile.provider == "DeepSeek":
        pattern += r"|deepseek-v4\.1-flash-1214"
    if not re.fullmatch(pattern, model):
        raise ValueError("Unexpected model")
    if profile.protocol == "decisions":
        answer, = data["answers"]
        if answer["type"] != "choice" or answer["name"] != name:
            raise ValueError("Missing choice")
        probabilities = answer["probabilities"]
        if sorted(p["value"] for p in probabilities) != sorted(choices):
            raise ValueError("Mismatched options")
        values = [p["probability"] for p in probabilities]
        if not all(type(p) in (int, float) and 0 <= p <= 1 for p in values + [answer["confidence"]]):
            raise ValueError("Invalid probabilities")
        if not math.isclose(sum(values), 1.0, abs_tol=0.001):
            raise ValueError("Incomplete distribution")
        action = answer["choice"]
    else:
        result = json.loads(answer_text(data, profile.protocol), object_pairs_hook=unique_fields)
        if not isinstance(result, dict) or set(result) != {"action"}:
            raise ValueError("Invalid action object")
        action = result["action"]
    if action not in choices:
        raise ValueError("Unavailable action")
    return model, action


def usage_counts(data):
    """Normalize optional provider billing counters, ignoring any other response metadata."""
    usage = data.get("usageMetadata") or data.get("usage") or {}
    if not isinstance(usage, dict):
        return {}
    details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
    merged = {**usage, **(details if isinstance(details, dict) else {})}
    aliases = {"input_tokens": ("input_tokens", "prompt_tokens", "promptTokenCount"),
               "output_tokens": ("output_tokens", "completion_tokens", "candidatesTokenCount"),
               "cached_tokens": ("cached_tokens", "cache_read_input_tokens", "cachedContentTokenCount"),
               "cache_write_tokens": ("cache_write_tokens", "cache_creation_input_tokens")}
    return {target: merged[k] for target, keys in aliases.items() for k in keys if type(merged.get(k)) is int}
