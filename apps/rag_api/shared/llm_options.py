"""Generation endpoints and provider-specific request options."""
import ipaddress
from urllib.parse import urlsplit

OFFICIAL_URLS = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com"}


def origin(url: str, *, env_name: str = "LLM_BASE_URL") -> tuple[str, str, int]:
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
    raise ValueError(f"{env_name} must be an HTTP(S) URL without credentials, query or fragment")


def is_loopback(destination: tuple[str, str, int]) -> bool:
    host = destination[1]
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def request_options(cfg) -> dict:
    """Validate the selected API profile and return exactly the options sent."""
    provider, profile, effort = cfg.llm_provider, cfg.llm_options_profile, cfg.llm_reasoning_effort
    sampling = {"temperature": cfg.llm_temperature, "top_p": cfg.llm_top_p}
    if provider == "compatible":
        if profile != "standard":
            raise ValueError("LLM_OPTIONS_PROFILE for compatible must be standard")
        return dict(max_tokens=cfg.llm_max_tokens, **sampling, **({"reasoning_effort": effort} if effort else {}))

    defaults = sampling == {"temperature": 0.0, "top_p": .9}
    no_effort = effort in ("", "none")
    options = ({"max_tokens": cfg.llm_max_tokens} if provider == "anthropic" else
               {"max_completion_tokens": cfg.llm_max_tokens, "store": False})
    if provider == "anthropic" and getattr(cfg, "llm_thinking", ""):
        options["thinking"] = {"type": cfg.llm_thinking}
    if profile == "standard":
        if not defaults or not no_effort:
            raise ValueError("Select an explicit LLM_OPTIONS_PROFILE to override official request options")
        return options
    if profile == "sampling":
        if provider == "anthropic":
            if getattr(cfg, "llm_thinking", "") == "adaptive":
                raise ValueError("Anthropic sampling profile cannot be combined with LLM_THINKING=adaptive")
            if not no_effort or cfg.llm_top_p != .9 or cfg.llm_temperature > 1:
                raise ValueError("Anthropic sampling accepts temperature 0–1 and no top_p or reasoning override")
            return options | {"temperature": cfg.llm_temperature}
        if not no_effort or cfg.llm_temperature > 2:
            raise ValueError("OpenAI sampling accepts temperature 0–2 and no reasoning override")
        return options | sampling
    if profile == "reasoning" and provider == "openai":
        if not defaults or effort not in ("low", "medium", "high"):
            raise ValueError("OpenAI reasoning requires default sampling and low/medium/high effort")
        return options | {"reasoning_effort": effort}
    raise ValueError("LLM_OPTIONS_PROFILE is unsupported for this provider")
