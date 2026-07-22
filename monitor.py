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
import uuid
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
SOURCE_URLS = {
    "hot": "https://linux.do/hot.json",
    "latest": "https://linux.do/latest.json",
    "new": "https://linux.do/new.json",
}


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


def parse_monitor_sources(value: str) -> tuple[str, ...]:
    names = tuple(name.casefold() for name in parse_keywords(value))
    if not names:
        return ()
    invalid = [name for name in names if name not in SOURCE_URLS]
    if invalid:
        allowed = ", ".join(SOURCE_URLS)
        raise ValueError(f"MONITOR_SOURCES contains invalid values: {', '.join(invalid)}; allowed: {allowed}")
    return tuple(dict.fromkeys(names))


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
    cookie_file: Path
    cookie_auto_refresh: bool
    flaresolverr_url: str
    flaresolverr_timeout: int
    cookie_refresh_min_interval: int
    source_urls: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> "Config":
        state_file = Path(os.getenv("STATE_FILE", "/data/state.json"))
        detail_url_template = (os.getenv("DETAIL_URL_TEMPLATE") or DEFAULT_DETAIL_URL_TEMPLATE).strip()
        if "{id}" not in detail_url_template:
            raise ValueError("DETAIL_URL_TEMPLATE must contain {id}")
        cookie_file = Path(os.getenv("COOKIE_FILE", str(state_file.parent / "cookie.txt")))
        flaresolverr_url = os.getenv("FLARESOLVERR_URL", "").strip().rstrip("/")
        source_names = parse_monitor_sources(os.getenv("MONITOR_SOURCES", ""))
        custom_source_url = os.getenv("SOURCE_URL", "").strip()
        if source_names:
            source_urls = tuple(SOURCE_URLS[name] for name in source_names)
        elif custom_source_url:
            source_urls = (custom_source_url,)
        else:
            source_urls = (DEFAULT_SOURCE_URL,)
        return cls(
            source_url=source_urls[0],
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
            cookie_file=cookie_file,
            cookie_auto_refresh=env_bool("COOKIE_AUTO_REFRESH", bool(flaresolverr_url)),
            flaresolverr_url=flaresolverr_url,
            flaresolverr_timeout=env_int("FLARESOLVERR_TIMEOUT", 60, 10),
            cookie_refresh_min_interval=env_int("COOKIE_REFRESH_MIN_INTERVAL", 120, 30),
            source_urls=source_urls,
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


_BROWSER_SESSION = None
_BROWSER_SESSION_KEY: tuple[Any, ...] | None = None
_BROWSER_WARMED = False
_RUNTIME_COOKIE = ""
_RUNTIME_USER_AGENT = ""
_COOKIE_FILE_MTIME: float | None = None
_LAST_COOKIE_REFRESH_AT = 0.0
_FLARESOLVERR_SESSION_ID = ""
_FLARESOLVERR_DIRECT_MODE = False
_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def website_origin(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return "https://linux.do"
    return f"{parsed.scheme}://{parsed.netloc}"


def normalize_cookie_header(value: str) -> str:
    cookie = value.strip()
    if cookie.lower().startswith("cookie:"):
        cookie = cookie.split(":", 1)[1].strip()
    cookie = re.sub(r"\s*;\s*", "; ", cookie)
    return cookie.strip().strip(";")


def cookies_list_to_header(cookies: list[Any]) -> str:
    pairs: list[str] = []
    for item in cookies:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        value = item.get("value")
        if not name or value is None:
            continue
        pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def set_runtime_cookie(cookie: str, user_agent: str = "") -> None:
    global _RUNTIME_COOKIE, _RUNTIME_USER_AGENT
    _RUNTIME_COOKIE = normalize_cookie_header(cookie)
    if user_agent:
        _RUNTIME_USER_AGENT = user_agent.strip()
    reset_browser_session()


def save_cookie_file(path: Path, cookie: str) -> None:
    global _COOKIE_FILE_MTIME
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(normalize_cookie_header(cookie) + "\n", encoding="utf-8")
    temporary.replace(path)
    try:
        _COOKIE_FILE_MTIME = path.stat().st_mtime
    except OSError:
        _COOKIE_FILE_MTIME = None


def load_cookie_file_if_changed(config: Config) -> bool:
    global _COOKIE_FILE_MTIME, _RUNTIME_COOKIE
    path = config.cookie_file
    if not path.exists():
        return False
    try:
        mtime = path.stat().st_mtime
        content = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        LOG.warning("cannot read cookie file %s: %s", path, exc)
        return False
    if not content:
        return False
    cookie = normalize_cookie_header(content)
    # Compare content as well as mtime: Windows mtime resolution can be 1 second.
    if cookie == _RUNTIME_COOKIE and _COOKIE_FILE_MTIME is not None and mtime == _COOKIE_FILE_MTIME:
        return False
    if cookie == _RUNTIME_COOKIE:
        _COOKIE_FILE_MTIME = mtime
        return False
    _RUNTIME_COOKIE = cookie
    _COOKIE_FILE_MTIME = mtime
    reset_browser_session()
    LOG.info("loaded cookie from %s", path)
    return True


def current_cookie(config: Config) -> str:
    load_cookie_file_if_changed(config)
    if _RUNTIME_COOKIE:
        return _RUNTIME_COOKIE
    return config.cookie


def current_user_agent(config: Config) -> str:
    if _RUNTIME_USER_AGENT:
        return _RUNTIME_USER_AGENT
    return config.user_agent


def browser_session_key(config: Config) -> tuple[Any, ...]:
    return (
        config.browser_impersonate,
        config.proxy_url,
        config.tls_verify,
        current_cookie(config),
        current_user_agent(config),
        website_origin(config.source_url),
    )


def reset_browser_session() -> None:
    global _BROWSER_SESSION, _BROWSER_SESSION_KEY, _BROWSER_WARMED
    session = _BROWSER_SESSION
    _BROWSER_SESSION = None
    _BROWSER_SESSION_KEY = None
    _BROWSER_WARMED = False
    if session is not None:
        close = getattr(session, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


def default_browser_headers(config: Config, extra_headers: dict[str, str] | None = None) -> dict[str, str]:
    origin = website_origin(config.source_url)
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Referer": f"{origin}/",
        "Origin": origin,
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "X-Requested-With": "XMLHttpRequest",
        "Discourse-Present": "true",
        "Discourse-Track-View": "true",
    }
    user_agent = current_user_agent(config)
    cookie = current_cookie(config)
    if user_agent:
        headers["User-Agent"] = user_agent
    if cookie:
        headers["Cookie"] = cookie
    headers.update(extra_headers or {})
    return headers


def cloudflare_hint(status_code: int | None = None) -> str:
    details = []
    if status_code is not None:
        details.append(f"HTTP {status_code}")
    details.append(
        "likely Cloudflare/WAF blocked this server IP. "
        "Update COOKIE_FILE/LINUXDO_COOKIE, enable FLARESOLVERR_URL for auto refresh, "
        "or set HTTPS_PROXY to a network that can open linux.do."
    )
    return " ".join(details)


def is_forbidden_error(exc: Exception, status_code: int | None = None) -> bool:
    if status_code is None:
        status_code = getattr(exc, "status", None) or getattr(exc, "code", None)
        response = getattr(exc, "response", None)
        if status_code is None and response is not None:
            status_code = getattr(response, "status_code", None)
    message = str(exc)
    return status_code == 403 or "403" in message or "cloudflare" in message.lower()


def raise_website_error(exc: Exception, status_code: int | None = None) -> None:
    if is_forbidden_error(exc, status_code):
        raise RuntimeError(f"website request failed: {cloudflare_hint(status_code or 403)}") from exc
    raise RuntimeError(f"website request failed: {exc}") from exc


def flaresolverr_endpoint(config: Config) -> str:
    endpoint = config.flaresolverr_url
    if not endpoint.endswith("/v1"):
        endpoint = f"{endpoint}/v1"
    return endpoint


def call_flaresolverr(config: Config, payload: dict[str, Any]) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        flaresolverr_endpoint(config),
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "linuxdo-monitor/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=config.flaresolverr_timeout + 15) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            result = json.loads(response.read().decode(charset))
    except urllib.error.HTTPError as exc:
        response_body = exc.read().decode("utf-8", errors="replace")
        try:
            error_result = json.loads(response_body)
            message = error_result.get("message") or response_body
        except json.JSONDecodeError:
            message = response_body or str(exc)
        raise RuntimeError(f"FlareSolverr HTTP {exc.code}: {message}") from exc
    if not isinstance(result, dict):
        raise RuntimeError("FlareSolverr returned non-object JSON")
    if result.get("status") != "ok":
        raise RuntimeError(f"FlareSolverr failed: {result.get('message') or result}")
    return result


def ensure_flaresolverr_session(config: Config) -> str:
    global _FLARESOLVERR_SESSION_ID
    if _FLARESOLVERR_SESSION_ID:
        return _FLARESOLVERR_SESSION_ID
    session_id = f"ldpush-{uuid.uuid4().hex[:16]}"
    call_flaresolverr(config, {"cmd": "sessions.create", "session": session_id})
    _FLARESOLVERR_SESSION_ID = session_id
    LOG.info("created FlareSolverr browser session")
    return session_id


def reset_flaresolverr_session(config: Config) -> None:
    global _FLARESOLVERR_SESSION_ID, _FLARESOLVERR_DIRECT_MODE
    session_id = _FLARESOLVERR_SESSION_ID
    _FLARESOLVERR_SESSION_ID = ""
    _FLARESOLVERR_DIRECT_MODE = False
    if not session_id or not config.flaresolverr_url:
        return
    try:
        call_flaresolverr(config, {"cmd": "sessions.destroy", "session": session_id})
    except Exception as exc:
        LOG.warning("cannot destroy FlareSolverr session: %s", exc)


def parse_flaresolverr_json(response_text: str) -> dict[str, Any]:
    text = response_text.strip()
    if text.startswith("{"):
        payload = json.loads(text)
    else:
        match = re.search(r"<pre[^>]*>(.*?)</pre>", text, flags=re.IGNORECASE | re.DOTALL)
        if not match:
            raise ValueError("FlareSolverr browser response is not JSON")
        payload = json.loads(html.unescape(match.group(1)))
    if not isinstance(payload, dict):
        raise ValueError("FlareSolverr target response is not a JSON object")
    return payload


def apply_flaresolverr_solution(config: Config, solution: dict[str, Any]) -> None:
    cookies = solution.get("cookies") or []
    cookie_header = cookies_list_to_header(cookies if isinstance(cookies, list) else [])
    user_agent = str(solution.get("userAgent") or "").strip()
    if cookie_header:
        set_runtime_cookie(cookie_header, user_agent)
        save_cookie_file(config.cookie_file, cookie_header)
        LOG.info("updated Cloudflare cookie from FlareSolverr")


def fetch_json_via_flaresolverr(config: Config, url: str) -> dict[str, Any]:
    global _FLARESOLVERR_DIRECT_MODE
    if not config.flaresolverr_url:
        raise RuntimeError("FLARESOLVERR_URL is not configured")
    session_id = ensure_flaresolverr_session(config)
    request_payload: dict[str, Any] = {
        "cmd": "request.get",
        "url": url,
        "session": session_id,
        "session_ttl_minutes": 15,
        "maxTimeout": config.flaresolverr_timeout * 1000,
        "waitInSeconds": 1,
        "disableMedia": True,
    }
    result = call_flaresolverr(config, request_payload)
    solution = result.get("solution") or {}
    if not isinstance(solution, dict):
        raise RuntimeError("FlareSolverr response missing solution")
    status = int(solution.get("status") or 0)
    if status != 200:
        raise RuntimeError(f"FlareSolverr target returned HTTP {status}")
    apply_flaresolverr_solution(config, solution)
    payload = parse_flaresolverr_json(str(solution.get("response") or ""))
    _FLARESOLVERR_DIRECT_MODE = True
    return payload


def refresh_cookie_via_flaresolverr(config: Config) -> str:
    if not config.flaresolverr_url:
        raise RuntimeError("FLARESOLVERR_URL is not configured")
    origin = website_origin(config.source_url)
    payload: dict[str, Any] = {
        "cmd": "request.get",
        "url": f"{origin}/",
        "maxTimeout": config.flaresolverr_timeout * 1000,
    }
    if config.proxy_url:
        payload["proxy"] = {"url": config.proxy_url}
    result = call_flaresolverr(config, payload)
    solution = result.get("solution") or {}
    if not isinstance(solution, dict):
        raise RuntimeError("FlareSolverr response missing solution")
    cookies = solution.get("cookies") or []
    cookie_header = cookies_list_to_header(cookies if isinstance(cookies, list) else [])
    if not cookie_header:
        raise RuntimeError("FlareSolverr returned empty cookies")
    user_agent = str(solution.get("userAgent") or "").strip()
    set_runtime_cookie(cookie_header, user_agent)
    save_cookie_file(config.cookie_file, cookie_header)
    LOG.info("refreshed cookie via FlareSolverr and saved to %s", config.cookie_file)
    return cookie_header


def maybe_refresh_cookie(config: Config, force: bool = False) -> bool:
    global _LAST_COOKIE_REFRESH_AT
    if not config.cookie_auto_refresh:
        return False
    if not config.flaresolverr_url:
        return False
    now = time.time()
    if not force and now - _LAST_COOKIE_REFRESH_AT < config.cookie_refresh_min_interval:
        LOG.info(
            "skip cookie refresh; minimum interval is %d seconds",
            config.cookie_refresh_min_interval,
        )
        return False
    _LAST_COOKIE_REFRESH_AT = now
    refresh_cookie_via_flaresolverr(config)
    return True


def get_browser_session(config: Config):
    global _BROWSER_SESSION, _BROWSER_SESSION_KEY, _BROWSER_WARMED
    key = browser_session_key(config)
    if _BROWSER_SESSION is not None and _BROWSER_SESSION_KEY == key:
        return _BROWSER_SESSION

    reset_browser_session()
    try:
        from curl_cffi import requests as browser_requests
    except ImportError:
        return None

    session = browser_requests.Session()
    session.impersonate = config.browser_impersonate
    session.verify = config.tls_verify
    if config.proxy_url:
        session.proxies = {"http": config.proxy_url, "https": config.proxy_url}
    user_agent = current_user_agent(config)
    cookie = current_cookie(config)
    if user_agent:
        session.headers["User-Agent"] = user_agent
    if cookie:
        session.headers["Cookie"] = cookie
    _BROWSER_SESSION = session
    _BROWSER_SESSION_KEY = key
    _BROWSER_WARMED = False
    return session


def warm_browser_session(config: Config, session) -> None:
    global _BROWSER_WARMED
    if _BROWSER_WARMED:
        return
    origin = website_origin(config.source_url)
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    }
    user_agent = current_user_agent(config)
    cookie = current_cookie(config)
    if user_agent:
        headers["User-Agent"] = user_agent
    if cookie:
        headers["Cookie"] = cookie
    try:
        response = session.get(f"{origin}/", headers=headers, timeout=config.request_timeout, allow_redirects=True)
        if response.status_code == 403:
            raise RuntimeError("HTTP Error 403: Forbidden")
        _BROWSER_WARMED = True
    except Exception as exc:
        reset_browser_session()
        raise


def fetch_json_payload(
    config: Config,
    url: str,
    extra_headers: dict[str, str] | None = None,
    *,
    allow_cookie_refresh: bool = True,
) -> dict[str, Any]:
    if _FLARESOLVERR_DIRECT_MODE and config.cookie_auto_refresh and config.flaresolverr_url:
        return fetch_json_via_flaresolverr(config, url)
    load_cookie_file_if_changed(config)
    headers = default_browser_headers(config, extra_headers)

    # linux.do is behind Cloudflare. curl_cffi supplies a real browser TLS/HTTP2
    # fingerprint; plain urllib commonly receives HTTP 403 even with the same headers.
    session = get_browser_session(config)
    try:
        if session is None:
            LOG.warning("curl_cffi is unavailable; falling back to urllib (Cloudflare may return 403)")
            headers.setdefault("User-Agent", current_user_agent(config) or _DEFAULT_USER_AGENT)
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=config.request_timeout) as response:
                charset = response.headers.get_content_charset() or "utf-8"
                payload = json.loads(response.read().decode(charset))
        else:
            warm_browser_session(config, session)
            response = session.get(
                url,
                headers=headers,
                timeout=config.request_timeout,
                allow_redirects=True,
            )
            if response.status_code == 403:
                reset_browser_session()
                raise RuntimeError("HTTP Error 403: Forbidden")
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:
        if allow_cookie_refresh and config.cookie_auto_refresh and config.flaresolverr_url:
            LOG.warning("direct website request failed; retrying through FlareSolverr: %s", exc)
            try:
                return fetch_json_via_flaresolverr(config, url)
            except Exception as solver_exc:
                reset_flaresolverr_session(config)
                LOG.error("FlareSolverr fetch failed: %s", solver_exc)
        if is_forbidden_error(exc) or getattr(getattr(exc, "response", None), "status_code", None) == 403:
            reset_browser_session()
        raise_website_error(exc)

    if not isinstance(payload, dict):
        raise ValueError("website returned a non-object JSON response")
    return payload


def configured_source_urls(config: Config) -> tuple[str, ...]:
    return config.source_urls or (config.source_url,)


def fetch_payload(config: Config, url: str | None = None) -> dict[str, Any]:
    return fetch_json_payload(config, url or config.source_url)


def source_name(url: str) -> str:
    path = urllib.parse.urlparse(url).path.rstrip("/")
    name = path.rsplit("/", 1)[-1]
    return name.removesuffix(".json") or url


def fetch_topics_from_sources(config: Config) -> list[Topic]:
    merged: dict[int, Topic] = {}
    failures: list[str] = []
    successful_sources = 0
    for url in configured_source_urls(config):
        try:
            payload = fetch_payload(config, url)
            topics = extract_topics(payload, config.topic_base_url)
            successful_sources += 1
            LOG.info("source %s returned %d topics", source_name(url), len(topics))
            for topic in topics:
                merged.setdefault(topic.topic_id, topic)
        except Exception as exc:
            failures.append(f"{source_name(url)}: {exc}")
            LOG.error("source %s failed: %s", source_name(url), exc)

    if successful_sources == 0:
        raise RuntimeError("all monitoring sources failed: " + "; ".join(failures))
    if failures:
        LOG.warning("continuing with %d successful source(s); %d failed", successful_sources, len(failures))
    return list(merged.values())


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
    topics = fetch_topics_from_sources(config)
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
    if config.cookie:
        set_runtime_cookie(config.cookie, config.user_agent)
    load_cookie_file_if_changed(config)
    if config.cookie_auto_refresh and config.flaresolverr_url:
        LOG.info(
            "cookie auto-refresh enabled via FlareSolverr (%s); cookie file=%s",
            config.flaresolverr_url,
            config.cookie_file,
        )
    elif config.cookie_file:
        LOG.info("cookie file watched at %s", config.cookie_file)
    LOG.info(
        "monitoring sources=%s every %d seconds; channels=%s",
        [source_name(url) for url in configured_source_urls(config)],
        config.poll_interval,
        channels,
    )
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
