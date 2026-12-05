"""Generation endpoints and provider-specific request options."""
import ipaddress
import re
from urllib.parse import urlsplit

OFFICIAL_URLS = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com"}


def origin(url: str) -> tuple[str, str, int]:
    try:
        parsed = urlsplit(url)
        if (parsed.scheme in ("http", "https") and parsed.hostname and parsed.username is None
                and parsed.password is None and not parsed.query and not parsed.fragment
                and not any(c.isspace() or ord(c) < 32 or c == "\\" for c in url)):
            port = parsed.port
            if port != 0:
                return parsed.scheme, parsed.hostname, port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        pass
    raise ValueError("LLM_BASE_URL must be an HTTP(S) URL without credentials, query or fragment")


def is_loopback(destination: tuple[str, str, int]) -> bool:
    host = destination[1]
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def request_options(cfg) -> dict:
    """Return options actually sent on the wire. Official profiles cover documented structured-output models."""
    provider, model, effort = cfg.llm_provider, cfg.llm_model, cfg.llm_reasoning_effort
    sampling = {"temperature": cfg.llm_temperature, "top_p": cfg.llm_top_p}
    if provider == "compatible":
        return dict(max_tokens=cfg.llm_max_tokens, **sampling, **({"reasoning_effort": effort} if effort else {}))
    if provider == "anthropic":
        if not re.fullmatch(r"claude-(?:(?:sonnet|opus|haiku)-4-5|(?:sonnet|opus)-4-6)(?:-\d{8})?", model):
            raise ValueError("LLM_MODEL is outside the verified Anthropic Messages profile")
        if effort not in ("", "none") or cfg.llm_top_p != .9 or cfg.llm_temperature > 1:
            raise ValueError("Anthropic profile accepts LLM_TEMPERATURE 0–1 and no top_p or reasoning override")
        return dict(max_tokens=cfg.llm_max_tokens, temperature=cfg.llm_temperature)
    options = {"max_completion_tokens": cfg.llm_max_tokens, "store": False}
    sampling_pattern = r"gpt-(?:4\.1(?:-mini|-nano)?(?:-2025-04-14)?|4o(?:-2024-(?:08-06|11-20))?|4o-mini(?:-2024-07-18)?)"
    if re.fullmatch(sampling_pattern, model):
        if effort not in ("", "none") or cfg.llm_temperature > 2:
            raise ValueError("OpenAI sampling profile does not accept reasoning effort and requires temperature 0–2")
        return options | sampling
    if re.fullmatch(r"(?:o3(?:-mini)?|o4-mini|gpt-5(?:-mini|-nano)?)(?:-\d{4}-\d{2}-\d{2})?", model):
        if sampling != {"temperature": 0.0, "top_p": .9} or effort not in ("", "low", "medium", "high"):
            raise ValueError("OpenAI reasoning profile requires default sampling settings and optional low/medium/high effort")
        return options | ({"reasoning_effort": effort} if effort else {})
    raise ValueError("LLM_MODEL is outside the verified OpenAI Chat Completions profiles")
