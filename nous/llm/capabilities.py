"""Model protocol differences shared by the runner, transports and usage accounting."""

import re
from urllib.parse import urlsplit

# On. The model ids a request may send deferred tools to. Each passed scripts/ops/tool_loading_smoke.py in production
# through the SDK client (deferred definitions, the loader's references, adaptive thinking, streaming and the
# aggregated stream): claude-sonnet-5-5 and claude-opus-5-5 the checks it holds, claude-fable-5-2, claude-opus-5-6 and
# claude-sonnet-5-6 the whole script. An id is added here only after the smoke script passes on it.
DEFERRING_MODELS: frozenset[str] = frozenset(
    {"claude-fable-5-2", "claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5", "claude-sonnet-5-6"}
)


def portable(model: str | None) -> bool:
    """A server or plan model uses ordinary tools and inclusive input accounting."""
    return "/" in (model or "")


def provider_name(model: str) -> str:
    if portable(model):
        server = model.partition("/")[0]
        return "ChatGPT plan" if server == "ChatGPT" else server
    return "Claude" if model.startswith("claude-") else "Other"


def native_loading(model: str | None, sdk: bool) -> bool:
    return sdk and model in DEFERRING_MODELS


def claude_effort(model, choice):
    """Native Messages API levels, including dated ids. 4.6 supports max but skips xhigh."""
    model = re.sub(r"-\d{8}$", "", model)
    if model == "claude-opus-4-5":
        return "high" if choice in ("xhigh", "max") else choice
    if model in ("claude-opus-4-6", "claude-sonnet-4-6", "claude-mythos-preview"):
        return "high" if choice == "xhigh" else choice
    if re.fullmatch(
        r"claude-(?:opus-4-[78]|(?:opus|sonnet)-5(?:-[56])?|haiku-5-5|(?:fable|mythos)-5(?:-[12])?)", model
    ):
        return choice
    return None


def effort(payload, data, address, mode=None, *, choice=""):
    """Only send levels supported at a known endpoint. Never infer capability from a local model name."""
    plan = address is None
    url = urlsplit(address or "")
    if not plan and (url.scheme != "https" or url.port not in (None, 443)):
        return None
    model = data["model"]
    levels = ("low", "medium", "high", "xhigh", "max")
    off = False
    if plan or url.hostname == "api.openai.com":
        if model in (
            "gpt-6-astra",
            "gpt-6.2-astra",
            "gpt-6.3-astra",
            "gpt-6-sol",
            "gpt-6.1-sol",
            "gpt-6.2-sol",
            "gpt-5.6",
            "gpt-5.6-sol",
        ):
            if not plan and data.get("tools") and model in ("gpt-6-sol", "gpt-6.1-sol"):
                return "none" if model == "gpt-6-sol" else None
            off = model in ("gpt-6-sol", "gpt-5.6", "gpt-5.6-sol")
            if not plan:
                levels = levels[:4]
        elif model in ("gpt-5.2", "gpt-5.4", "gpt-5.4-mini", "gpt-5.4-nano", "gpt-5.5"):
            levels, off = levels[:4], True
        elif model in ("gpt-5", "gpt-5-mini", "gpt-5-nano", "gpt-5.1", "o3", "o4-mini"):
            levels, off = levels[:3], model == "gpt-5.1"
        else:
            return None
    elif url.hostname == "generativelanguage.googleapis.com":
        if model in ("gemini-4-neon", "gemini-helium", "gemini-4-helium", "gemini-4-hydrogen"):
            levels = levels[:4]
        elif model in (
            "gemini-4-carbon",
            "gemini-3-flash-preview",
            "gemini-3.1-flash-lite",
            "gemini-2.5-flash",
            "gemini-2.5-flash-lite",
            "gemini-2.5-pro",
        ):
            levels, off = levels[:3], model in ("gemini-2.5-flash", "gemini-2.5-flash-lite")
        else:
            return None
    else:
        return None
    thinking = (payload.get("thinking") or {}).get("type")
    requested = choice or (payload.get("output_config") or {}).get("effort")
    # An explicit Models choice opts into reasoning here. Preserve the host policy for untouched jobs.
    if thinking == "disabled" or (not choice and not thinking and mode == "off"):
        return "none" if off else None
    if not requested and thinking not in ("adaptive", "enabled"):
        return None
    requested = requested or "high"
    if requested in levels:
        return requested
    return levels[-1] if requested in ("max", "xhigh") else None


def split_input(counts, details):
    """OpenAI-compatible totals include cache reads and writes. Return disjoint counts like Claude.

    Omitted or invalid measurements stay absent. A malformed breakdown cannot enlarge the reported total.
    """
    if not isinstance(details, dict):
        return
    for field, key in (
        ("cached_tokens", "cache_read_input_tokens"),
        ("cache_write_tokens", "cache_creation_input_tokens"),
    ):
        value = details.get(field)
        if type(value) is int and value >= 0:
            counts[key] = min(value, counts.get("input_tokens", value))
            if "input_tokens" in counts:
                counts["input_tokens"] -= counts[key]
