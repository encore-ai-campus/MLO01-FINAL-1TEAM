"""Route a GitHub card without logging webhook credentials or message bodies."""
import json
import os
import re
import socket
import math
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

CHANNELS = {
    "gururr-lab": "SEONGMIN",
    "rlaskaehd": "NAMDONG",
    "hansolsmart": "HANSOL",
    "natural0448": "GEONWOO",
}
SNOWFLAKE = re.compile(r"[0-9]{17,20}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def endpoint(raw, send=False):
    value = urlsplit(raw)
    if (value.scheme != "https" or value.netloc not in ("discord.com", "discordapp.com")
            or not re.fullmatch(r"/api(?:/v[0-9]+)?/webhooks/[0-9]+/[A-Za-z0-9._-]+/?", value.path)):
        raise ValueError("Invalid Discord destination")
    args = [] if not send else [(k, v) for k, v in parse_qsl(value.query)
                                if k.lower() != "wait"] + [("wait", "true")]
    return value._replace(fragment="", query=urlencode(args)).geturl()


def exchange(url, message=None):
    data = None if message is None else json.dumps(message).encode()
    req = Request(endpoint(url, data is not None), data=data, headers={
        "Content-Type": "application/json", "User-Agent": "TEAM1-GitHub-Notifications/1.0"})
    with build_opener(NoRedirect).open(req, timeout=4) as response:
        return json.load(response)


def destination(url):
    # Two different webhook IDs may point at the same channel.
    try:
        metadata = exchange(url)
        channel = metadata["channel_id"]
        if (metadata["type"] == 1 and SNOWFLAKE.fullmatch(channel)
                and metadata["id"] == urlsplit(url).path.rstrip("/").split("/")[-2]):
            return channel
    except Exception:
        pass  # No POST was attempted. Never log the URL or the metadata.
    return None


@dataclass(frozen=True)
class Delivery:
    state: str
    message_id: str = ""
    confirmed: int = 0
    retry_at: int = 0


def send(url, card, channel, users):
    if isinstance(card, dict):
        # Transitional support for the protected base's existing inline workflows.
        payload = card
        text = re.sub(r"^(?:<@!?\d+>\s*)+", "", payload["content"])
        message = dict(payload, content=" ".join([*(f"<@{uid}>" for uid in users), text]),
                       allowed_mentions={"parse": [], "users": users})
        if users:
            message["username"] = "GitHub Manager"
    else:
        message = card.render(channel, users)
    try:
        endpoint(url, True)
    except ValueError:
        return Delivery("FAILED")
    try:
        response = exchange(url, message)
        mid = response.get("id")
        if not isinstance(mid, str) or not SNOWFLAKE.fullmatch(mid):
            return Delivery("UNKNOWN")
        actual = {user["id"] for user in response.get("mentions", [])}
        if actual != set(users):
            return Delivery("UNKNOWN", mid, len(actual))
        return Delivery("SENT", mid, len(actual))
    except HTTPError as error:
        if error.code == 429:
            try:
                delay = float((error.headers or {}).get("Retry-After", 900))
                delay = delay if math.isfinite(delay) and delay > 0 else 900
            except (ValueError, TypeError, OverflowError):
                delay = 900
            return Delivery("FAILED", retry_at=math.ceil(time.time() + delay))
        if error.code in (400, 401, 403, 404, 405, 413, 415, 422):
            return Delivery("FAILED")
    except URLError as error:
        if isinstance(error.reason, (ConnectionRefusedError, socket.gaierror)):
            return Delivery("FAILED")
    except Exception:
        pass  # Includes timeouts, malformed responses and connection loss.
    return Delivery("UNKNOWN")


def dispatch(card, users, context):
    # Only IDs selected by the trusted event handler are eligible.
    legacy = isinstance(card, dict)
    requested = list(dict.fromkeys(card["allowed_mentions"]["users"] if legacy else card.targets))
    if not legacy and os.getenv("DISCORD_CHANNEL_ROUTING") != "enabled":
        requested = []
    fallback = []
    hooks = {}
    for login, record in users.items():
        route = CHANNELS.get(login.lower())
        uid = record.get("discord_id") if isinstance(record, dict) else None
        if route and uid in requested:
            hooks.setdefault(uid, os.environ.get("DISCORD_WEBHOOK_" + route, ""))
    archive = os.environ["DISCORD_WEBHOOK_URL"]
    urls = list(dict.fromkeys([archive, *filter(None, hooks.values())]))
    with ThreadPoolExecutor(max_workers=5) as pool:
        destinations = dict(zip(urls, pool.map(destination, urls)))
        public = destinations.get(archive)
        groups = {}
        failed = 0
        for uid in requested:
            url = hooks.get(uid)
            channel = destinations.get(url)
            if not public or not channel or channel == public:
                fallback.append(uid)
                failed += 1
            else:
                groups.setdefault(channel, (url, []))[1].append(uid)

        jobs = [(pool.submit(send, url, card, channel, ids), ids)
                for channel, (url, ids) in groups.items()]
        retry_at = sent = 0
        unknown = False
        for job, ids in jobs:
            delivery = job.result()
            if delivery.state == "FAILED":
                fallback.extend(ids)
                failed += len(ids)
                retry_at = max(retry_at, delivery.retry_at)
            elif delivery.state == "UNKNOWN":
                unknown = True
            else:
                sent += delivery.confirmed
            print(f"CHANNEL {delivery.state} {context} recipients={len(ids)}")

    # v1 never invokes users in the archive. Keep pre-v1 fallback until cutover. Do not replay
    # a partial fan-out. Only a wholly unsent event can use FAILED recovery.
    log = send(archive, card, public, fallback if legacy else [])
    state = log.state
    if unknown or (sent and state != "SENT") or (not legacy and failed and state == "SENT"):
        state = "UNKNOWN"
    sent += log.confirmed
    print(f"{state} {context}: discord_message_id={log.message_id or 'unconfirmed'}, "
          f"requested_mentions={len(requested)}, confirmed_mentions={sent}, "
          f"failed_mentions={failed}, public_mentions={len(fallback) if legacy else 0}, archive={log.state}")
    return Delivery(state, log.message_id, sent, max(retry_at, log.retry_at))
