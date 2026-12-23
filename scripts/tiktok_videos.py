#!/usr/bin/env python3
"""Scrape public TikTok videos through the Datapal MCP server.

The script discovers the endpoint catalog, endpoint details and option rules
from the hosted Datapal MCP server at runtime. No endpoint ids, REST paths,
option names or option values are hardcoded, so catalog changes on the server
do not break the skill.

Python 3.9+ standard library only -- no pip install required.

Usage:
    export DATAPAL_API_KEY=...
    python3 scripts/tiktok_videos.py @khaby.lame @charlidamelio
    python3 scripts/tiktok_videos.py --mode hashtag '#coffee' '#tea'
    python3 scripts/tiktok_videos.py --mode keywords 'coffee brewing'
    python3 scripts/tiktok_videos.py --mode video https://www.tiktok.com/@x/video/123

MCP tools used: list_endpoints, describe_endpoint, scrape, and explicitly
get_batch via --get-batch. This is a thin wrapper: it makes one scrape call per
run and prints the MCP response unchanged. It does not poll, split batches,
retry, or transform results. The API key is read from DATAPAL_API_KEY only and
is never printed or logged.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Any,
    Dict,
    List,
    Optional,
    Sequence,
    TextIO,
    Tuple,
)
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

__version__ = "1.0.0"

PLATFORM = "tiktok"
CLIENT_NAME = "tiktok-videos-scraper-api"
DEFAULT_MCP_URL = "https://datapal.dev/authed/mcp"
MCP_PROTOCOL_VERSION = "2025-06-18"
DEFAULT_REQUEST_TIMEOUT = 180.0


# ---------------------------------------------------------------------------
# Errors and small helpers
# ---------------------------------------------------------------------------


class ConfigError(Exception):
    """Missing or invalid local configuration."""


class InputError(Exception):
    """Invalid command-line input before any data call."""


class McpError(Exception):
    """MCP, transport or API failure."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def emit(stream: TextIO, text: str) -> None:
    stream.write(text if text.endswith("\n") else text + "\n")


def env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    return max(0.0, value)


_BEARER_RE = re.compile(r"(?i)\bBearer\s+\S+")
_X_API_KEY_RE = re.compile(r"(?i)(x-api-key\s*[:=]\s*)\S+")


def scrub_secret(text: Any, secret: Optional[str]) -> str:
    cleaned = str(text)
    if secret:
        cleaned = cleaned.replace(secret, "[redacted]")
    cleaned = _BEARER_RE.sub("Bearer [redacted]", cleaned)
    cleaned = _X_API_KEY_RE.sub(r"\1[redacted]", cleaned)
    return cleaned


def resolve_mcp_url(arg: Optional[str] = None) -> str:
    if arg is not None:
        source = arg
    else:
        env_value = os.environ.get("DATAPAL_MCP_URL")
        source = DEFAULT_MCP_URL if env_value is None else env_value
    raw = source.strip()
    if not raw:
        raise ConfigError("MCP URL must not be empty.")
    parsed = urlparse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError(
            f"Invalid MCP URL {raw!r}: expected an http(s) URL such as {DEFAULT_MCP_URL}."
        )
    return raw.rstrip("/")


def get_api_key() -> str:
    key = os.environ.get("DATAPAL_API_KEY", "").strip()
    if not key:
        raise ConfigError(
            "DATAPAL_API_KEY is not set. Export your Datapal API key in the shell "
            "(create one at https://datapal.dev/dashboard/keys). Do not paste keys into chat."
        )
    return key


# ---------------------------------------------------------------------------
# MCP client (Streamable HTTP, JSON-RPC 2.0, stateless)
# ---------------------------------------------------------------------------


def _parse_sse_messages(text: str) -> List[Any]:
    messages: List[Any] = []
    data_lines: List[str] = []

    def flush() -> None:
        if not data_lines:
            return
        payload = "\n".join(data_lines)
        data_lines.clear()
        try:
            messages.append(json.loads(payload))
        except ValueError:
            pass

    for line in text.splitlines():
        if line == "":
            flush()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif line.startswith(":"):
            continue
    flush()
    return messages


class McpClient:
    """Minimal Datapal MCP client: one request per tool call, no retries."""

    def __init__(
        self,
        mcp_url: str,
        api_key: Optional[str] = None,
        *,
        timeout: Optional[float] = None,
    ) -> None:
        self.mcp_url = mcp_url.rstrip("/")
        self._api_key = api_key.strip() if api_key else None
        self.timeout = (
            max(0.1, env_float("DATAPAL_MCP_TIMEOUT", DEFAULT_REQUEST_TIMEOUT))
            if timeout is None
            else max(0.1, timeout)
        )
        self._initialized = False
        self._session_id: Optional[str] = None
        self._protocol_version: Optional[str] = None
        self._next_id = 0

    def __repr__(self) -> str:  # never expose the key
        return f"McpClient(mcp_url={self.mcp_url!r})"

    def _scrub(self, text: Any) -> str:
        return scrub_secret(text, self._api_key)

    def _headers(self, auth: bool) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": f"{CLIENT_NAME}/{__version__}",
        }
        if auth:
            if not self._api_key:
                raise ConfigError("DATAPAL_API_KEY is required for Datapal data calls.")
            headers["Authorization"] = f"Bearer {self._api_key}"
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._protocol_version:
            headers["MCP-Protocol-Version"] = self._protocol_version
        return headers

    def _http_error(self, status: int, body: str) -> McpError:
        message = f"HTTP {status}"
        parsed: Any = None
        if body.strip():
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = None
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                raw_message = err.get("message")
                if isinstance(raw_message, str) and raw_message.strip():
                    message = raw_message.strip()
            elif isinstance(err, str) and err.strip():
                message = err.strip()
            elif isinstance(parsed.get("message"), str) and parsed["message"].strip():
                message = parsed["message"].strip()
        elif body.strip():
            message = f"HTTP {status}: {body.strip()[:300]}"
        code = "http_error"
        if status == 401:
            code = "unauthorized"
        elif status == 403:
            code = "forbidden"
        elif status == 429:
            code = "rate_limited"
        elif status >= 500:
            code = "server_error"
        return McpError(
            code,
            self._scrub(message),
            http_status=status,
        )

    def _post(
        self, payload: Dict[str, Any], *, auth: bool
    ) -> Tuple[int, Any, str]:
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        req = urlrequest.Request(
            self.mcp_url,
            data=data,
            headers=self._headers(auth=auth),
            method="POST",
        )
        try:
            with urlrequest.urlopen(req, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
                headers = response.headers
                status = getattr(response, "status", 200)
        except urlerror.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", "replace")
            except Exception:
                body = ""
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            raise self._http_error(exc.code, body) from None
        except (urlerror.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            text = str(reason)
            timed_out = isinstance(exc, TimeoutError) or "timed out" in text.lower()
            raise McpError(
                "request_timeout" if timed_out else "network_error",
                self._scrub(f"MCP request to {self.mcp_url} failed: {reason}"),
            ) from None
        session_id = headers.get("Mcp-Session-Id") if headers is not None else None
        if session_id:
            self._session_id = session_id
        return status, headers, body

    def _decode_rpc(self, body: str, content_type: str, request_id: int) -> Any:
        if not body.strip():
            raise McpError(
                "invalid_response", "MCP server returned an empty response to tools/call."
            )
        ct = (content_type or "").lower()
        is_sse = "text/event-stream" in ct or body.lstrip().startswith(
            ("event:", "data:")
        )
        if is_sse:
            for message in _parse_sse_messages(body):
                if isinstance(message, dict) and message.get("id") == request_id:
                    return message
            raise McpError(
                "invalid_response",
                "MCP event stream did not contain a matching JSON-RPC response.",
            )
        try:
            return json.loads(body)
        except ValueError:
            raise McpError(
                "invalid_response",
                self._scrub(
                    f"MCP server returned non-JSON (HTTP response): {body.strip()[:300]!r}"
                ),
            ) from None

    def _request_rpc(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        notification: bool = False,
        auth: bool = False,
    ) -> Any:
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        request_id = 0
        if not notification:
            self._next_id += 1
            request_id = self._next_id
            payload["id"] = request_id
        if params is not None:
            payload["params"] = params

        status, headers, body = self._post(payload, auth=auth)
        if notification:
            return None
        if status == 202 or not body.strip():
            raise McpError(
                "invalid_response", f"MCP server returned no JSON-RPC response to {method}."
            )
        message = self._decode_rpc(
            body,
            headers.get("Content-Type", "") if headers is not None else "",
            request_id,
        )
        if not isinstance(message, dict):
            raise McpError("invalid_response", f"MCP {method} response was not a JSON object.")
        if "error" in message:
            err = message.get("error")
            if isinstance(err, dict):
                err_code = err.get("code")
                err_message = err.get("message")
                if not isinstance(err_message, str) or not err_message.strip():
                    err_message = json.dumps(err)
                prefix = f"JSON-RPC error {err_code}: " if err_code is not None else "JSON-RPC error: "
                raise McpError("rpc_error", self._scrub(prefix + err_message))
            raise McpError("rpc_error", self._scrub(f"JSON-RPC error: {err}"))
        if "result" not in message:
            raise McpError("invalid_response", f"MCP {method} response had no result.")
        return message["result"]

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        params = {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": CLIENT_NAME, "version": __version__},
        }
        result = self._request_rpc("initialize", params, auth=False)
        if isinstance(result, dict):
            version = result.get("protocolVersion")
            if isinstance(version, str) and version.strip():
                self._protocol_version = version.strip()
        self._request_rpc(
            "notifications/initialized", None, notification=True, auth=False
        )
        self._initialized = True

    @staticmethod
    def _tool_text(result: Dict[str, Any]) -> Optional[str]:
        content = result.get("content")
        if not isinstance(content, list):
            return None
        parts: List[str] = []
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ):
                parts.append(block["text"])
        return "\n".join(parts) if parts else None

    def call_tool(
        self, name: str, arguments: Dict[str, Any], *, auth: bool = False
    ) -> str:
        if auth and not self._api_key:
            raise ConfigError("DATAPAL_API_KEY is required for Datapal data calls.")
        self._ensure_initialized()
        result = self._request_rpc(
            "tools/call", {"name": name, "arguments": arguments}, auth=auth
        )
        if not isinstance(result, dict):
            raise McpError(
                "invalid_response", f"MCP tool {name} returned an unexpected result."
            )
        text = self._tool_text(result)
        if result.get("isError") is True:
            raise McpError(
                "tool_error",
                self._scrub(text or f"MCP tool {name} failed."),
            )
        if text is None:
            structured = result.get("structuredContent")
            if structured is not None:
                return self._scrub(json.dumps(structured, indent=2, ensure_ascii=False))
            raise McpError(
                "invalid_response", f"MCP tool {name} returned no text content."
            )
        return self._scrub(text)


# ---------------------------------------------------------------------------
# Live catalog discovery and semantic endpoint resolution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EndpointInfo:
    id: str
    description: str
    input_key: str
    input_description: str


@dataclass(frozen=True)
class OptionSpec:
    name: str
    kind: str
    choices: Tuple[str, ...]
    nullable: bool
    description: str


@dataclass(frozen=True)
class EndpointSpec:
    id: str
    description: str
    input_key: str
    input_description: str
    options: Tuple[OptionSpec, ...]


@dataclass(frozen=True)
class Intent:
    name: str
    help: str
    all_of: Tuple[str, ...]
    prefer: Tuple[str, ...] = ()
    avoid: Tuple[str, ...] = ()


CATALOG_LINE_RE = re.compile(
    r"^-\s+(?P<id>\S+)\s+[—-]\s+(?P<description>.*?)\s+"
    r"\|\s+input:\s+(?P<input_key>\S+)\s+\((?P<input_description>.*)\)\s+"
    r"\|\s+options:\s+(?P<options>.*)$"
)
DESCRIBE_HEADER_RE = re.compile(r"^(?P<id>\S+)\s+[—-]\s+(?P<description>.*)$")
DESCRIBE_INPUT_RE = re.compile(r"^input:\s+(?P<key>\S+)\s+[—-]\s+(?P<description>.*)$")
OPTION_LINE_RE = re.compile(
    r"^-\s+(?P<name>[A-Za-z0-9_.-]+)\s+\((?P<spec>[^)]*)\)"
    r"(?:\s+[—-]\s+(?P<description>.*))?$"
)


def parse_catalog(text: str) -> List[EndpointInfo]:
    entries: List[EndpointInfo] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("- "):
            continue
        match = CATALOG_LINE_RE.match(line)
        if not match:
            continue
        entries.append(
            EndpointInfo(
                id=match.group("id"),
                description=match.group("description").strip(),
                input_key=match.group("input_key"),
                input_description=match.group("input_description").strip(),
            )
        )
    if not entries:
        raise McpError(
            "invalid_response",
            "Could not parse any endpoints from the MCP list_endpoints output.",
        )
    return entries


def _parse_option_spec(match: "re.Match[str]") -> OptionSpec:
    spec = match.group("spec").strip()
    parts = [part.strip() for part in spec.split(";") if part.strip()]
    kind = parts[0].lower() if parts else "string"
    choices: List[str] = []
    nullable = False
    for part in parts[1:]:
        lowered = part.lower()
        if lowered.startswith("one of:"):
            raw_choices = part.split(":", 1)[1]
            choices = [choice.strip() for choice in raw_choices.split(",") if choice.strip()]
        if "omit for no filter" in lowered or lowered in ("nullable", "null"):
            nullable = True
    return OptionSpec(
        name=match.group("name"),
        kind=kind,
        choices=tuple(choices),
        nullable=nullable,
        description=(match.group("description") or "").strip(),
    )


def parse_describe(text: str) -> EndpointSpec:
    lines = text.splitlines()
    if not lines:
        raise McpError("invalid_response", "MCP describe_endpoint returned an empty response.")
    header = DESCRIBE_HEADER_RE.match(lines[0].strip())
    if not header:
        raise McpError(
            "invalid_response",
            f"Could not parse MCP describe_endpoint header: {lines[0].strip()[:160]!r}",
        )
    input_key = ""
    input_description = ""
    options: List[OptionSpec] = []
    in_options = False
    for raw_line in lines[1:]:
        line = raw_line.strip()
        input_match = DESCRIBE_INPUT_RE.match(line)
        if input_match:
            input_key = input_match.group("key")
            input_description = input_match.group("description").strip()
            in_options = False
            continue
        if re.match(r"^options:\s*$", line, re.I):
            in_options = True
            continue
        if in_options:
            if not line.startswith("- "):
                in_options = False
                continue
            if line.lower().startswith("- none"):
                continue
            option_match = OPTION_LINE_RE.match(line)
            if option_match:
                options.append(_parse_option_spec(option_match))
    return EndpointSpec(
        id=header.group("id"),
        description=header.group("description").strip(),
        input_key=input_key,
        input_description=input_description,
        options=tuple(options),
    )


# Semantic groups are matched against endpoint id words and descriptions, never
# against hardcoded endpoint ids. A catalog rename or option change is picked up
# automatically as long as the endpoint still describes the same capability.
PROFILE = r"\b(?:profiles?|creators?|accounts?|usernames?|users?)\b"
VIDEO = r"\b(?:videos?|clips?|uploads?|shorts?)\b"
POST = r"\b(?:posts?)\b"
REEL = r"\b(?:reels?)\b"
HASHTAG = r"\b(?:hashtags?|tags?)\b"
DETAIL = r"\b(?:details?|info|information)\b"
KEYWORDS = (
    r"\b(?:keywords?|query|queries|search|searches|find|finds|discover|"
    r"popular|trending|topics?)\b"
)

INTENTS: Tuple[Intent, ...] = (
    Intent(
        "profile",
        "videos from TikTok profiles (handles, @handles or profile links)",
        all_of=(PROFILE, VIDEO),
        prefer=(r"\blist\b", r"\bfrom\b"),
        avoid=(
            r"\bcomments?\b",
            r"\bhashtags?\b",
            r"\bpopular\b",
            r"\bkeywords?\b",
            r"\bdetails?\b",
            r"\bfind\b",
        ),
    ),
    Intent(
        "hashtag",
        "videos from TikTok hashtags (#tag or hashtag links)",
        all_of=(HASHTAG, VIDEO),
        prefer=(r"\blist\b", r"\bfrom\b"),
        avoid=(
            r"\bcomments?\b",
            r"\bpopular\b",
            r"\bkeywords?\b",
            r"\bdetails?\b",
            r"\bfind\b",
            r"\bprofiles?\b",
        ),
    ),
    Intent(
        "keywords",
        "popular videos matching topic keywords",
        all_of=(VIDEO, KEYWORDS),
        prefer=(r"\bpopular\b", r"\bkeywords?\b"),
        avoid=(
            r"\bcomments?\b",
            r"\bprofiles?\b",
            r"\bhashtags?\b",
            r"\bdetails?\b",
        ),
    ),
    Intent(
        "video",
        "details for specific video IDs or links",
        all_of=(VIDEO, DETAIL),
        prefer=(r"\bdetails?\b",),
        avoid=(
            r"\bcomments?\b",
            r"\bprofiles?\b",
            r"\bhashtags?\b",
            r"\bpopular\b",
            r"\bkeywords?\b",
            r"\blist\b",
        ),
    ),
)


def get_intent(mode_arg: Optional[str], intents: Sequence[Intent] = INTENTS) -> Intent:
    if mode_arg is None:
        return intents[0]
    wanted = mode_arg.strip().lower()
    for intent in intents:
        if intent.name == wanted:
            return intent
    valid = ", ".join(intent.name for intent in intents)
    raise InputError(f"Unknown mode {mode_arg!r}. Valid modes: {valid}.")


def score_endpoint(endpoint: EndpointInfo, intent: Intent) -> Optional[int]:
    haystack = f"{endpoint.id.replace('.', ' ')} {endpoint.description}".lower()
    if not all(re.search(pattern, haystack, re.I) for pattern in intent.all_of):
        return None
    score = 10 * len(intent.all_of)
    score += 2 * sum(1 for pattern in intent.prefer if re.search(pattern, haystack, re.I))
    score -= 3 * sum(1 for pattern in intent.avoid if re.search(pattern, haystack, re.I))
    return score


def resolve_endpoint(entries: Sequence[EndpointInfo], intent: Intent) -> EndpointInfo:
    scored: List[Tuple[int, EndpointInfo]] = []
    for endpoint in entries:
        score = score_endpoint(endpoint, intent)
        if score is not None:
            scored.append((score, endpoint))
    if not scored:
        available = ", ".join(f"{ep.id} ({ep.description})" for ep in entries) or "none"
        raise InputError(
            f"No endpoint in the live {PLATFORM} catalog matched mode {intent.name!r}. "
            "Run --list to inspect the catalog and retry with --endpoint <id>. "
            f"Available: {available}"
        )
    scored.sort(key=lambda pair: (-pair[0], pair[1].id))
    best_score = scored[0][0]
    tied = [endpoint for score, endpoint in scored if score == best_score]
    if len(tied) > 1:
        ids = ", ".join(endpoint.id for endpoint in tied)
        raise InputError(
            f"Mode {intent.name!r} matched more than one endpoint equally: {ids}. "
            "Inspect them with --describe <id> and re-run with --endpoint <id>."
        )
    return scored[0][1]


# ---------------------------------------------------------------------------
# Inputs and options
# ---------------------------------------------------------------------------


COMMENT_LINE_RE = re.compile(r"^#(?:\s|$)")


def parse_option_args(raw_options: Sequence[str]) -> List[Tuple[str, str]]:
    parsed: List[Tuple[str, str]] = []
    seen: set = set()
    for raw in raw_options:
        if "=" not in raw:
            raise InputError(f"Invalid --option {raw!r}: expected NAME=VALUE.")
        name, value = raw.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name:
            raise InputError(f"Invalid --option {raw!r}: option name must not be empty.")
        if name in seen:
            raise InputError(f"Option {name!r} was given more than once.")
        seen.add(name)
        parsed.append((name, value))
    return parsed


def validate_options(
    spec: EndpointSpec, raw_options: Sequence[Tuple[str, str]]
) -> Dict[str, Any]:
    if not raw_options:
        return {}
    by_name = {option.name: option for option in spec.options}
    if not by_name:
        raise InputError(f"Endpoint {spec.id} does not accept any options.")
    validated: Dict[str, Any] = {}
    for name, value in raw_options:
        option = by_name.get(name)
        if option is None:
            available = ", ".join(option.name for option in spec.options)
            raise InputError(
                f"Endpoint {spec.id} does not accept option {name!r}. "
                f"Available options from the catalog: {available}."
            )
        if not value:
            raise InputError(f"Option {name!r} must not be empty.")
        if option.kind == "integer":
            if not re.match(r"^[0-9]+$", value):
                raise InputError(
                    f"Option {name!r} must be an integer >= 1 "
                    f"(catalog type: integer)."
                )
            number = int(value)
            if number < 1:
                raise InputError(f"Option {name!r} must be an integer >= 1.")
            validated[name] = number
        elif option.kind == "boolean":
            lowered = value.lower()
            if lowered in ("true", "1"):
                validated[name] = True
            elif lowered in ("false", "0"):
                validated[name] = False
            else:
                raise InputError(f"Option {name!r} must be true or false.")
        else:
            if option.choices and value not in option.choices:
                raise InputError(
                    f"Invalid {name}={value!r}. Valid values from the catalog: "
                    f"{', '.join(option.choices)}."
                )
            validated[name] = value
    return validated


def _read_list_lines(text: str) -> List[str]:
    values: List[str] = []
    for raw_line in text.splitlines():
        line = raw_line.replace("\ufeff", "").strip()
        if not line:
            continue
        if COMMENT_LINE_RE.match(line):
            continue
        values.append(line)
    return values


def _read_list_file(path_str: str) -> List[str]:
    try:
        text = Path(path_str).expanduser().read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise InputError(f"Could not read input list {path_str}: {exc}") from None
    return _read_list_lines(text)


def collect_inputs(raw_args: Sequence[str], stdin: Optional[TextIO] = None) -> List[str]:
    if not raw_args:
        raise InputError(
            "No inputs provided. Pass one or more inputs, a one-per-line file, or '-' for stdin."
        )
    tokens: List[str] = []
    for arg in raw_args:
        if arg == "-":
            if stdin is None:
                raise InputError("Cannot read inputs from stdin here.")
            tokens.extend(_read_list_lines(stdin.read()))
            continue
        stripped = arg.strip()
        if not stripped:
            continue
        path = Path(arg).expanduser()
        url_like = "://" in arg or stripped.startswith(("@", "#"))
        looks_like_path = not url_like and (
            os.sep in arg
            or arg.startswith("~")
            or arg.lower().endswith((".txt", ".csv", ".list", ".md"))
        )
        if path.is_dir():
            raise InputError(f"Input list path is a directory, not a file: {arg}")
        if path.is_file():
            tokens.extend(_read_list_file(arg))
        elif looks_like_path and not path.exists():
            raise InputError(f"Input list file not found: {arg}")
        else:
            tokens.append(stripped)
    unique: List[str] = []
    seen: set = set()
    for token in tokens:
        if token not in seen:
            seen.add(token)
            unique.append(token)
    if not unique:
        raise InputError(
            "No inputs found. Pass one or more inputs or a one-per-line input file."
        )
    return unique


# ---------------------------------------------------------------------------
# Output and dry-run planning
# ---------------------------------------------------------------------------


def write_output_file(path_value: str, text: str) -> None:
    path = Path(path_value).expanduser()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    except OSError as exc:
        raise McpError("output_error", f"Could not write {path_value}: {exc}") from None


def build_plan(
    mcp_url: str,
    spec: EndpointSpec,
    inputs: Sequence[str],
    options: Dict[str, Any],
    intent: Optional[Intent],
) -> Dict[str, Any]:
    return {
        "mcp_url": mcp_url,
        "tool": "scrape",
        "selected_by": (
            {"mode": intent.name} if intent is not None else {"endpoint_override": True}
        ),
        "endpoint": {
            "id": spec.id,
            "description": spec.description,
            "input": {"key": spec.input_key, "description": spec.input_description},
            "options": [
                {
                    "name": option.name,
                    "type": option.kind,
                    "choices": list(option.choices),
                    "nullable": option.nullable,
                    "description": option.description,
                }
                for option in spec.options
            ],
        },
        "arguments": {"endpoint": spec.id, "inputs": list(inputs), "options": options},
        "input_count": len(inputs),
        "note": "Dry run: no scrape call was made and no credits were spent.",
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    mode_help = "; ".join(f"{intent.name}: {intent.help}" for intent in INTENTS)
    parser = argparse.ArgumentParser(
        prog="tiktok_videos.py",
        description=(
            "Thin Datapal MCP wrapper for public TikTok videos. Endpoints and option "
            "rules are discovered from the live catalog; one scrape call is made per run."
        ),
        epilog=(
            "Modes:\n"
            f"  {mode_help}\n\n"
            "Environment:\n"
            "  DATAPAL_API_KEY        Datapal API key (required for scrape/get_batch; never printed)\n"
            "  DATAPAL_MCP_URL        Override MCP server URL (default https://datapal.dev/authed/mcp)\n"
            "  DATAPAL_MCP_TIMEOUT    Per-request HTTP timeout in seconds (default 180)\n\n"
            "Discover, preview and inspect without spending credits:\n"
            "  --list, --describe <id>, --dry-run\n\n"
            "Exit codes: 0 success, 1 MCP/API/network failure, 2 usage/configuration/input error."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "inputs",
        nargs="*",
        metavar="INPUT",
        help="Inputs for the endpoint (each argument is one input), a one-per-line input file, or '-' for stdin.",
    )
    parser.add_argument(
        "--mode",
        default=None,
        metavar="MODE",
        help=f"Capability to resolve from the live catalog (default: {INTENTS[0].name}). {mode_help}.",
    )
    parser.add_argument(
        "--endpoint",
        default=None,
        metavar="ENDPOINT_ID",
        help=(
            "Explicit catalog endpoint id or path from --list. Overrides --mode; "
            "still validated through describe_endpoint."
        ),
    )
    parser.add_argument(
        "-o",
        "--option",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="Endpoint option validated against the live catalog. Repeatable.",
    )
    parser.add_argument(
        "--list",
        dest="list_endpoints",
        action="store_true",
        help="Print the live MCP endpoint catalog for this platform and exit (no API key needed).",
    )
    parser.add_argument(
        "--describe",
        dest="describe_endpoint",
        default=None,
        metavar="ENDPOINT_ID",
        help="Print MCP describe_endpoint output for one endpoint and exit (no API key needed).",
    )
    parser.add_argument(
        "--get-batch",
        dest="get_batch",
        default=None,
        metavar="BATCH_ID",
        help="Fetch one batch result via MCP get_batch and exit (no scrape call; requires API key).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve the endpoint and validate options via MCP discovery, print the planned call, and exit without a key or data call.",
    )
    parser.add_argument(
        "--output",
        default=None,
        metavar="FILE",
        help="Also save the returned result to FILE.",
    )
    parser.add_argument(
        "--mcp-url",
        default=None,
        metavar="URL",
        help="MCP server URL (default: $DATAPAL_MCP_URL or https://datapal.dev/authed/mcp).",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress informational notes on stderr.",
    )
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    stdout: Optional[TextIO] = None,
    stderr: Optional[TextIO] = None,
    stdin: Optional[TextIO] = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    inp = stdin if stdin is not None else sys.stdin

    try:
        mcp_url = resolve_mcp_url(args.mcp_url)

        if args.list_endpoints:
            client = McpClient(mcp_url, None)
            emit(out, client.call_tool("list_endpoints", {"platform": PLATFORM}))
            return 0

        if args.describe_endpoint:
            client = McpClient(mcp_url, None)
            emit(
                out,
                client.call_tool(
                    "describe_endpoint", {"endpoint": args.describe_endpoint}
                ),
            )
            return 0

        if args.get_batch is not None:
            batch_id = args.get_batch.strip()
            if not batch_id:
                raise InputError("--get-batch requires a non-empty batch_id.")
            api_key = get_api_key()
            client = McpClient(mcp_url, api_key)
            text = client.call_tool("get_batch", {"batch_id": batch_id}, auth=True)
            if args.output:
                write_output_file(args.output, text)
            emit(out, text)
            return 0

        intent: Optional[Intent] = None
        endpoint_arg: Optional[str] = None
        if args.endpoint:
            endpoint_arg = args.endpoint.strip()
            if not endpoint_arg:
                raise InputError("--endpoint must not be empty.")
        else:
            intent = get_intent(args.mode)

        inputs = collect_inputs(args.inputs, inp)
        raw_options = parse_option_args(args.option)
        api_key = None if args.dry_run else get_api_key()

        client = McpClient(mcp_url, api_key)
        if endpoint_arg:
            describe_text = client.call_tool(
                "describe_endpoint", {"endpoint": endpoint_arg}
            )
            spec = parse_describe(describe_text)
        else:
            assert intent is not None
            catalog_text = client.call_tool(
                "list_endpoints", {"platform": PLATFORM}
            )
            entries = parse_catalog(catalog_text)
            chosen = resolve_endpoint(entries, intent)
            describe_text = client.call_tool(
                "describe_endpoint", {"endpoint": chosen.id}
            )
            spec = parse_describe(describe_text)

        options = validate_options(spec, raw_options)

        if args.dry_run:
            plan = build_plan(mcp_url, spec, inputs, options, intent)
            emit(out, json.dumps(plan, indent=2, ensure_ascii=False))
            return 0

        if not args.quiet:
            if intent is not None:
                emit(
                    err,
                    f"note: mode {intent.name} resolved to {spec.id} — {spec.description}",
                )
            else:
                emit(
                    err,
                    f"note: using endpoint override {spec.id} — {spec.description}",
                )

        scrape_args: Dict[str, Any] = {
            "endpoint": spec.id,
            "inputs": list(inputs),
        }
        if options:
            scrape_args["options"] = options
        output_text = client.call_tool("scrape", scrape_args, auth=True)

        if args.output:
            write_output_file(args.output, output_text)
            if not args.quiet:
                emit(err, f"note: saved output to {args.output}")
        emit(out, output_text)
        return 0
    except (ConfigError, InputError) as exc:
        emit(err, f"Error: {exc}")
        return 2
    except McpError as exc:
        emit(err, f"Error: {exc.code}: {exc.message}")
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        try:
            sys.stdout.close()
        except Exception:
            pass
        sys.exit(0)
