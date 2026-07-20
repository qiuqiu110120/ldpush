#!/usr/bin/env python3
"""Monitor a Discourse topic list and push newly appearing topics."""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import random
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any


LOG = logging.getLogger("linuxdo-monitor")
STOP = False
DEFAULT_SOURCE_URL = "https://linux.do/hot.json"
DEFAULT_TOPIC_BASE_URL = "https://linux.do/t/topic"
DEFAULT_DETAIL_URL_TEMPLATE = "https://linux.do/t/{id}.json?track_visit=true&forceLoad=true"


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int, minimum: int = 1) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if parsed < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return parsed


def parse_keywords(value: str) -> tuple[str, ...]:
    """Parse comma, Chinese-comma, semicolon, or newline separated keywords."""
    return tuple(keyword.strip() for keyword in re.split(r"[,，;；\r\n]+", value) if keyword.strip())


def parse_list(value: str) -> list[str]:
    return list(parse_keywords(value))


@dataclass(frozen=True)
class Config:
    source_url: str
    topic_base_url: str
    poll_interval: int
    request_timeout: int
    retry_interval: int
    state_file: Path
    heartbeat_file: Path
    initial_push: bool
    max_initial_push: int
    max_seen_topics: int
    cookie: str
    user_agent: str
    browser_impersonate: str
    proxy_url: str
    tls_verify: bool
    whitelist_keywords: tuple[str, ...]
    blacklist_keywords: tuple[str, ...]
    filter_case_sensitive: bool
    include_content: bool
    content_max_length: int
    detail_url_template: str

    @classmethod
    def from_env(cls) -> "Config":
        state_file = Path(os.getenv("STATE_FILE", "/data/state.json"))
        detail_url_template = (os.getenv("DETAIL_URL_TEMPLATE") or DEFAULT_DETAIL_URL_TEMPLATE).strip()
        if "{id}" not in detail_url_template:
            raise ValueError("DETAIL_URL_TEMPLATE must contain {id}")
        return cls(
            source_url=os.getenv("SOURCE_URL", DEFAULT_SOURCE_URL).rstrip(),
            topic_base_url=os.getenv("TOPIC_BASE_URL", DEFAULT_TOPIC_BASE_URL).rstrip("/"),
            poll_interval=env_int("POLL_INTERVAL", 300, 15),
            request_timeout=env_int("REQUEST_TIMEOUT", 30, 1),
            retry_interval=env_int("RETRY_INTERVAL", 60, 5),
            state_file=state_file,
            heartbeat_file=Path(os.getenv("HEARTBEAT_FILE", str(state_file.parent / "heartbeat"))),
            initial_push=env_bool("INITIAL_PUSH", False),
            max_initial_push=env_int("MAX_INITIAL_PUSH", 10, 1),
            max_seen_topics=env_int("MAX_SEEN_TOPICS", 5000, 100),
            cookie=os.getenv("LINUXDO_COOKIE", "").strip(),
            user_agent=os.getenv("USER_AGENT", "").strip(),
            browser_impersonate=os.getenv("BROWSER_IMPERSONATE", "chrome").strip() or "chrome",
            proxy_url=(
                os.getenv("HTTPS_PROXY")
                or os.getenv("https_proxy")
                or os.getenv("ALL_PROXY")
                or os.getenv("all_proxy")
                or ""
            ).strip(),
            tls_verify=env_bool("TLS_VERIFY", True),
            whitelist_keywords=parse_keywords(os.getenv("WHITELIST_KEYWORDS", "")),
            blacklist_keywords=parse_keywords(os.getenv("BLACKLIST_KEYWORDS", "")),
            filter_case_sensitive=env_bool("FILTER_CASE_SENSITIVE", False),
            include_content=env_bool("INCLUDE_CONTENT", True),
            content_max_length=env_int("CONTENT_MAX_LENGTH", 1200, 100),
            detail_url_template=detail_url_template,
        )


@dataclass(frozen=True)
class Topic:
    topic_id: int
    title: str
    link: str
    created_at: str = ""
    content: str = ""


def clean_title(value: Any) -> str:
    title = html.unescape(str(value or ""))
    title = re.sub(r"<[^>]+>", "", title)
    return re.sub(r"\s+", " ", title).strip()


class PostContentParser(HTMLParser):
    BLOCK_TAGS = {
        "address",
        "article",
        "aside",
        "blockquote",
        "div",
        "figcaption",
        "figure",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tr",
        "ul",
    }
    SKIP_TAGS = {"script", "style", "svg"}
    VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if self.skip_depth:
            if tag not in self.VOID_TAGS:
                self.skip_depth += 1
            return
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())
        if tag in self.SKIP_TAGS or (tag == "div" and "meta" in classes):
            self.skip_depth = 1
            return
        if tag == "br":
            self.parts.append("\n")
        elif tag == "li":
            self.parts.append("\n• ")
        elif tag in self.BLOCK_TAGS:
            self.parts.append("\n")
        elif tag == "img":
            alt = clean_title(attributes.get("alt"))
            self.parts.append(f"[图片：{alt}]" if alt and alt.lower() != "image" else "[图片]")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self.skip_depth:
            self.skip_depth -= 1
            return
        if not self.skip_depth and (tag in self.BLOCK_TAGS or tag == "li"):
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            self.parts.append(data)

    def text(self) -> str:
        raw = "".join(self.parts).replace("\xa0", " ")
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        output: list[str] = []
        for line in lines:
            if line:
                output.append(line)
            elif output and output[-1] != "":
                output.append("")
        return "\n".join(output).strip()


def html_to_text(cooked: Any) -> str:
    parser = PostContentParser()
    parser.feed(str(cooked or ""))
    parser.close()
    return parser.text()


def extract_topic_content(payload: dict[str, Any]) -> str:
    posts = payload.get("post_stream", {}).get("posts", [])
    if not isinstance(posts, list) or not posts:
        raise ValueError("topic response does not contain post_stream.posts")
    valid_posts = [post for post in posts if isinstance(post, dict)]
    if not valid_posts:
        raise ValueError("topic response contains no valid posts")
    first_post = min(valid_posts, key=lambda post: int(post.get("post_number") or 999999))
    return html_to_text(first_post.get("cooked"))


def truncate_content(content: str, max_length: int) -> str:
    content = content.strip()
    if len(content) <= max_length:
        return content
    shortened = content[: max_length - 14].rstrip()
    return f"{shortened}\n……（正文已截断）"


def extract_topics(payload: dict[str, Any], topic_base_url: str = DEFAULT_TOPIC_BASE_URL) -> list[Topic]:
    raw_topics = payload.get("topic_list", {}).get("topics", [])
    if not isinstance(raw_topics, list):
        raise ValueError("response does not contain topic_list.topics")

    topics: list[Topic] = []
    for item in raw_topics:
        if not isinstance(item, dict):
            continue
        try:
            topic_id = int(item["id"])
        except (KeyError, TypeError, ValueError):
            continue
        title = clean_title(item.get("title") or item.get("fancy_title"))
        if not title:
            title = f"Topic {topic_id}"
        topics.append(
            Topic(
                topic_id=topic_id,
                title=title,
                link=f"{topic_base_url.rstrip('/')}/{topic_id}",
                created_at=str(item.get("created_at") or ""),
            )
        )
    return topics


def parse_capture_file(path: Path) -> dict[str, Any]:
    """Parse a file containing request text followed by a JSON response."""
    content = path.read_text(encoding="utf-8")
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", content):
        try:
            value, _ = decoder.raw_decode(content[match.start() :])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and ("topic_list" in value or "post_stream" in value):
            return value
    raise ValueError(f"no Discourse JSON response found in {path}")


def fetch_json_payload(
    config: Config,
    url: str,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Encoding": "identity",
        "Referer": "https://linux.do/",
        "X-Requested-With": "XMLHttpRequest",
        "Discourse-Present": "true",
        "Discourse-Track-View": "true",
    }
    if config.user_agent:
        headers["User-Agent"] = config.user_agent
    if config.cookie:
        headers["Cookie"] = config.cookie
    headers.update(extra_headers or {})

    # linux.do is behind Cloudflare. curl_cffi supplies a real browser TLS/HTTP2
    # fingerprint; plain urllib commonly receives HTTP 403 even with the same headers.
    try:
        from curl_cffi import requests as browser_requests
    except ImportError:
        LOG.warning("curl_cffi is unavailable; falling back to urllib (Cloudflare may return 403)")
        headers.setdefault(
            "User-Agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        )
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=config.request_timeout) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            payload = json.loads(response.read().decode(charset))
    else:
        try:
            response = browser_requests.get(
                url,
                headers=headers,
                impersonate=config.browser_impersonate,
                timeout=config.request_timeout,
                proxy=config.proxy_url or None,
                verify=config.tls_verify,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            raise RuntimeError(f"website request failed: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("website returned a non-object JSON response")
    return payload


def fetch_payload(config: Config) -> dict[str, Any]:
    return fetch_json_payload(config, config.source_url)


def fetch_topic_content(topic: Topic, config: Config) -> str:
    detail_url = config.detail_url_template.format(id=topic.topic_id)
    payload = fetch_json_payload(
        config,
        detail_url,
        {
            "Discourse-Track-View-Topic-Id": str(topic.topic_id),
            "Referer": topic.link,
        },
    )
    content = extract_topic_content(payload)
    if not content:
        content = "（正文无可提取文字，请打开链接查看）"
    return truncate_content(content, config.content_max_length)


def format_topic_message(topic: Topic) -> str:
    parts = [topic.title]
    if topic.content:
        parts.append(topic.content)
    parts.append(topic.link)
    return "\n\n".join(parts)


def request_json(
    url: str,
    payload: dict[str, Any],
    timeout: int,
    headers: dict[str, str] | None = None,
) -> Any:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request_headers = {"Content-Type": "application/json", "User-Agent": "linuxdo-monitor/1.0"}
    request_headers.update(headers or {})
    request = urllib.request.Request(url, data=body, headers=request_headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        response_body = response.read()
    if not response_body:
        return None
    try:
        return json.loads(response_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def request_form(url: str, payload: dict[str, str], timeout: int) -> None:
    body = urllib.parse.urlencode(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "linuxdo-monitor/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        response.read()


def configured_channels() -> list[str]:
    channels: list[str] = []
    if os.getenv("PUSH_WEBHOOK_URL"):
        channels.append("webhook")
    if os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"):
        channels.append("telegram")
    if os.getenv("BARK_URL"):
        channels.append("bark")
    if os.getenv("SERVERCHAN_SENDKEY"):
        channels.append("serverchan")
    if os.getenv("NTFY_URL"):
        channels.append("ntfy")
    wxpusher_uids = parse_list(os.getenv("WXPUSHER_UIDS") or os.getenv("WXPUSHER_UID", ""))
    wxpusher_topic_ids = parse_list(os.getenv("WXPUSHER_TOPIC_IDS", ""))
    if os.getenv("WXPUSHER_APP_TOKEN") and (wxpusher_uids or wxpusher_topic_ids):
        channels.append("wxpusher")
    if env_bool("PUSH_STDOUT", not channels):
        channels.append("stdout")
    return channels


def push_topic(topic: Topic, timeout: int) -> None:
    channels = configured_channels()
    if not channels:
        raise RuntimeError("no push channel configured")

    failures: list[str] = []
    message = format_topic_message(topic)
    body = "\n\n".join(part for part in (topic.content, topic.link) if part)
    for channel in channels:
        try:
            if channel == "stdout":
                LOG.info("PUSH\n%s", message)
            elif channel == "webhook":
                request_json(
                    os.environ["PUSH_WEBHOOK_URL"],
                    {"title": topic.title, "content": topic.content, "link": topic.link, "text": message},
                    timeout,
                )
            elif channel == "telegram":
                token = os.environ["TELEGRAM_BOT_TOKEN"]
                request_json(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    {
                        "chat_id": os.environ["TELEGRAM_CHAT_ID"],
                        "text": message,
                        "disable_web_page_preview": True,
                    },
                    timeout,
                )
            elif channel == "bark":
                request_json(
                    os.environ["BARK_URL"].rstrip("/"),
                    {"title": topic.title, "body": body, "url": topic.link, "group": "linux.do"},
                    timeout,
                )
            elif channel == "serverchan":
                sendkey = os.environ["SERVERCHAN_SENDKEY"]
                request_form(
                    f"https://sctapi.ftqq.com/{urllib.parse.quote(sendkey, safe='')}.send",
                    {"title": topic.title[:32], "desp": f"{topic.content}\n\n[{topic.link}]({topic.link})"},
                    timeout,
                )
            elif channel == "ntfy":
                request = urllib.request.Request(
                    os.environ["NTFY_URL"],
                    data=body.encode("utf-8"),
                    headers={
                        "Title": topic.title.encode("utf-8").decode("latin-1", errors="ignore"),
                        "Click": topic.link,
                        "Tags": "newspaper",
                        "User-Agent": "linuxdo-monitor/1.0",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    response.read()
            elif channel == "wxpusher":
                uids = parse_list(os.getenv("WXPUSHER_UIDS") or os.getenv("WXPUSHER_UID", ""))
                raw_topic_ids = parse_list(os.getenv("WXPUSHER_TOPIC_IDS", ""))
                try:
                    topic_ids = [int(topic_id) for topic_id in raw_topic_ids]
                except ValueError as exc:
                    raise ValueError("WXPUSHER_TOPIC_IDS must contain integer topic IDs") from exc
                wx_payload: dict[str, Any] = {
                    "appToken": os.environ["WXPUSHER_APP_TOKEN"],
                    "content": message,
                    "summary": topic.title[:100],
                    "contentType": 1,
                    "url": topic.link,
                    "verifyPayType": 0,
                }
                if uids:
                    wx_payload["uids"] = uids
                if topic_ids:
                    wx_payload["topicIds"] = topic_ids
                result = request_json(
                    "https://wxpusher.zjiecode.com/api/send/message",
                    wx_payload,
                    timeout,
                )
                if not isinstance(result, dict) or result.get("code") != 1000 or result.get("success") is False:
                    raise RuntimeError(f"WxPusher rejected message: {result!r}")
        except Exception as exc:  # Continue so independent channels still receive the message.
            failures.append(f"{channel}: {exc}")

    if failures:
        raise RuntimeError("; ".join(failures))


def load_state(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"cannot read state file {path}: {exc}") from exc
    if not isinstance(value, dict) or not isinstance(value.get("seen_ids"), list):
        raise RuntimeError(f"invalid state file: {path}")
    return value


def save_state(path: Path, seen_ids: list[int], max_seen_topics: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    unique_ids = list(dict.fromkeys(int(value) for value in seen_ids))[-max_seen_topics:]
    value = {
        "version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "seen_ids": unique_ids,
    }
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def touch_heartbeat(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def topics_not_seen(topics: list[Topic], seen_ids: set[int]) -> list[Topic]:
    unseen = [topic for topic in topics if topic.topic_id not in seen_ids]
    return sorted(unseen, key=lambda topic: (topic.created_at, topic.topic_id))


def topic_filter_result(topic: Topic, config: Config) -> tuple[bool, str]:
    title = topic.title if config.filter_case_sensitive else topic.title.casefold()

    for keyword in config.blacklist_keywords:
        needle = keyword if config.filter_case_sensitive else keyword.casefold()
        if needle in title:
            return False, f"blacklist keyword: {keyword}"

    if config.whitelist_keywords:
        for keyword in config.whitelist_keywords:
            needle = keyword if config.filter_case_sensitive else keyword.casefold()
            if needle in title:
                return True, f"whitelist keyword: {keyword}"
        return False, "no whitelist keyword matched"

    return True, "filter disabled or blacklist not matched"


def run_once(config: Config) -> int:
    payload = fetch_payload(config)
    topics = extract_topics(payload, config.topic_base_url)
    if not topics:
        raise RuntimeError("website response contains no topics")
    touch_heartbeat(config.heartbeat_file)

    state = load_state(config.state_file)
    if state is None:
        if config.initial_push:
            candidates = topics_not_seen(topics, set())[-config.max_initial_push :]
            seen_order: list[int] = [topic.topic_id for topic in topics if topic not in candidates]
        else:
            save_state(config.state_file, [topic.topic_id for topic in topics], config.max_seen_topics)
            LOG.info("baseline created with %d topics; no initial push", len(topics))
            return 0
    else:
        seen_order = [int(value) for value in state["seen_ids"]]
        candidates = topics_not_seen(topics, set(seen_order))

    deliverable: list[Topic] = []
    filtered: list[Topic] = []
    for topic in candidates:
        allowed, reason = topic_filter_result(topic, config)
        if allowed:
            deliverable.append(topic)
        else:
            filtered.append(topic)
            LOG.info("filtered topic %d (%s): %s", topic.topic_id, reason, topic.title)

    if filtered:
        seen_order.extend(topic.topic_id for topic in filtered)
        save_state(config.state_file, seen_order, config.max_seen_topics)

    delivered = 0
    for topic in deliverable:
        if config.include_content:
            content = fetch_topic_content(topic, config)
            topic = Topic(
                topic_id=topic.topic_id,
                title=topic.title,
                link=topic.link,
                created_at=topic.created_at,
                content=content,
            )
        push_topic(topic, config.request_timeout)
        seen_order.append(topic.topic_id)
        save_state(config.state_file, seen_order, config.max_seen_topics)
        delivered += 1
        LOG.info("delivered topic %d: %s", topic.topic_id, topic.title)

    if not candidates:
        LOG.info("checked %d topics; no update", len(topics))
    elif filtered:
        LOG.info("filter result: %d delivered, %d discarded", delivered, len(filtered))
    return delivered


def sleep_interruptibly(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not STOP and time.monotonic() < deadline:
        time.sleep(min(1.0, deadline - time.monotonic()))


def healthcheck(config: Config) -> int:
    try:
        age = time.time() - config.heartbeat_file.stat().st_mtime
    except OSError:
        return 1
    max_age = max(config.poll_interval * 3, config.poll_interval + config.retry_interval * 3, 180)
    return 0 if age <= max_age else 1


def handle_signal(_signum: int, _frame: Any) -> None:
    global STOP
    STOP = True


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="check once and exit")
    parser.add_argument("--healthcheck", action="store_true", help="check monitor heartbeat")
    parser.add_argument("--parse-capture", type=Path, help="parse a saved request/response capture")
    args = parser.parse_args()

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        config = Config.from_env()
    except ValueError as exc:
        LOG.error("configuration error: %s", exc)
        return 2

    if args.healthcheck:
        return healthcheck(config)
    if args.parse_capture:
        topics = extract_topics(parse_capture_file(args.parse_capture), config.topic_base_url)
        for topic in topics:
            print(f"{topic.title}\n{topic.link}\n")
        return 0

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    channels = configured_channels()
    LOG.info("monitoring %s every %d seconds; channels=%s", config.source_url, config.poll_interval, channels)
    if not channels:
        LOG.warning("no push channel configured; new topics will be retried until a channel is configured")
    if os.getenv("WXPUSHER_APP_TOKEN") and "wxpusher" not in channels:
        LOG.warning("WxPusher app token is set, but no UID or topic ID target is configured")
    if config.whitelist_keywords:
        LOG.info("whitelist enabled with %d keyword(s)", len(config.whitelist_keywords))
    if config.blacklist_keywords:
        LOG.info("blacklist enabled with %d keyword(s)", len(config.blacklist_keywords))

    while not STOP:
        try:
            count = run_once(config)
            delay = config.poll_interval
            if count:
                LOG.info("cycle complete; %d update(s) delivered", count)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, RuntimeError, OSError) as exc:
            LOG.error("monitor cycle failed: %s", exc)
            delay = config.retry_interval
        if args.once:
            return 0 if "delay" in locals() and delay == config.poll_interval else 1
        sleep_interruptibly(delay + random.uniform(0, min(5, delay * 0.05)))
    LOG.info("monitor stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
