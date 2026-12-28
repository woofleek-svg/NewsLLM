"""AI News Aggregator — LLM Processing Script.

Polls Miniflux for unread articles, sends them to Qwen 3.5 via llama.cpp,
and writes structured output to the output Postgres database.
"""

import json
import logging
import os
import random
import re
import sys
import time
import threading
import typing
import urllib.parse
import itertools
from datetime import timezone
from email.utils import parsedate_to_datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

import psycopg2

from shared.urls import is_safe_url, parse_safe_url
import psycopg2.extras
import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("news-processor")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

class ConfigurationError(ValueError):
    """Raised when the processor environment is not usable."""


class LLMRequestError(requests.RequestException):
    """Base error for an LLM request that needs article-level handling."""

    def __init__(self, message: str, *, retry_after: float | None = None, response=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.response = response


class LLMTransientError(LLMRequestError):
    """An LLM failure that can be retried without dead-lettering the article."""


class LLMPermanentError(LLMRequestError):
    """An LLM request failure that cannot be fixed by retrying."""


_PLACEHOLDER_CREDENTIALS = {"***", "password", "password123", "todo", "tbd"}
_PLACEHOLDER_CREDENTIAL_PREFIXES = (
    "changeme",
    "change_me",
    "change-me",
    "replace_me",
    "replace-me",
    "your_",
    "your-",
)


def _is_placeholder_credential(value: str) -> bool:
    """Return whether a credential still contains an example value."""
    normalized = value.strip().lower()
    return normalized in _PLACEHOLDER_CREDENTIALS or normalized.startswith(_PLACEHOLDER_CREDENTIAL_PREFIXES)


def _required_env(name: str) -> str:
    """Read a required, non-empty environment variable."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigurationError(f"{name} is required; set it in .env before starting the processor.")
    return value


def _reject_placeholder(name: str, value: str) -> None:
    """Reject example credentials with an actionable error."""
    if _is_placeholder_credential(value):
        raise ConfigurationError(f"{name} contains a placeholder credential; replace it in .env.")


def _int_env(name: str, default: int, minimum: int, maximum: int | None = None) -> int:
    """Read an integer setting and enforce its allowed range."""
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ConfigurationError(f"{name} must be an integer; got {raw!r}.") from None
    if value < minimum or (maximum is not None and value > maximum):
        range_description = f"{minimum}..{maximum}" if maximum is not None else f">= {minimum}"
        raise ConfigurationError(f"{name} must be {range_description}; got {value}.")
    return value


def _validate_database_url(url: str) -> None:
    """Reject a placeholder password embedded in OUTPUT_DB_URL."""
    try:
        password = urllib.parse.urlparse(url).password
    except ValueError as exc:
        raise ConfigurationError(f"OUTPUT_DB_URL is malformed: {exc}") from exc
    if password and _is_placeholder_credential(urllib.parse.unquote(password)):
        raise ConfigurationError(
            "OUTPUT_DB_URL contains placeholder OUTPUT_DB_PASSWORD; set a real password in .env."
        )


def _validate_credentials() -> None:
    """Validate database credentials supplied directly or through Compose."""
    for name in ("MINIFLUX_DB_PASSWORD", "MINIFLUX_ADMIN_PASSWORD", "OUTPUT_DB_PASSWORD"):
        value = os.environ.get(name)
        if value:
            _reject_placeholder(name, value)


MINIFLUX_URL = _required_env("MINIFLUX_URL")
MINIFLUX_API_KEY = _required_env("MINIFLUX_API_KEY")
_reject_placeholder("MINIFLUX_API_KEY", MINIFLUX_API_KEY)
OUTPUT_DB_URL = _required_env("OUTPUT_DB_URL")
_validate_database_url(OUTPUT_DB_URL)
_validate_credentials()

# Support multiple LLM endpoints for load balancing
_raw_llm_urls = (os.environ.get("LLM_URLS") or
                 os.environ.get("LLM_URL") or
                 os.environ.get("LLAMA_CPP_URL") or
                 "http://10.0.0.5:8000/v1/chat/completions")
LLM_URLS = [u.strip() for u in _raw_llm_urls.split(",") if u.strip()]
LLM_URL_CYCLE = itertools.cycle(LLM_URLS)
LLM_URL_LOCK = threading.Lock()

def get_next_llm_url() -> str:
    """Thread-safe selection of the next LLM endpoint."""
    with LLM_URL_LOCK:
        return next(LLM_URL_CYCLE)

LLM_MODEL = os.environ.get("LLM_MODEL") or os.environ.get("LLAMA_MODEL", "qwen3.5-35b")
LLM_BACKEND = os.environ.get("LLM_BACKEND", "llama.cpp")  # llama.cpp | litellm | ollama | vllm | generic
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")  # Required for vLLM with auth, optional otherwise
POLL_INTERVAL = _int_env("POLL_INTERVAL", 300, minimum=1)
MAX_CONTENT_LENGTH = _int_env("MAX_CONTENT_LENGTH", 64000, minimum=1)
MAX_RETRIES = _int_env("MAX_RETRIES", 1, minimum=0)
MAX_WORKERS = _int_env("MAX_WORKERS", 3, minimum=1)
PURGE_INTERVAL_HOURS = _int_env("PURGE_INTERVAL_HOURS", 48, minimum=1)
SYSTEM_PROMPT_FILE = os.environ.get("SYSTEM_PROMPT_FILE", "")
PROMPT_VERSION = os.environ.get("PROMPT_VERSION", "1")
if os.environ.get("PROCESSOR_HEALTH_PORT"):
    HEALTH_PORT = _int_env("PROCESSOR_HEALTH_PORT", 9090, minimum=1, maximum=65535)
else:
    HEALTH_PORT = _int_env("HEALTH_PORT", 9090, minimum=1, maximum=65535)

SYSTEM_PROMPT = """\
You are a news analysis assistant. You will receive a news article and must \
respond with ONLY a valid JSON object — no markdown, no explanation, no preamble.

The JSON must contain exactly these fields:

{
  "summary": "A 2-3 sentence summary of the article's key facts. No opinions.",
  "tags": ["tag1", "tag2", "tag3"],
  "entities": [
    {"name": "Entity Name", "type": "person|org|location|event|product"}
  ],
  "urgency_score": 1
}

Urgency scoring rules:
- 1 (routine): Scheduled announcements, opinion pieces, feature stories, \
product reviews, industry trends, earnings reports meeting expectations.
- 2 (notable): Unexpected policy changes, significant leadership changes, \
major product launches, surprising data releases, legal actions against major entities.
- 3 (breaking): Events with immediate widespread impact — armed conflicts, \
natural disasters, major government collapses, critical infrastructure failures, \
pandemic-level health emergencies, assassination or death of a head of state.

If in doubt between two levels, choose the LOWER one. \
Alert fatigue is worse than a missed notification.

Respond with ONLY the JSON object."""

if SYSTEM_PROMPT_FILE:
    try:
        with open(SYSTEM_PROMPT_FILE) as f:
            SYSTEM_PROMPT = f.read().strip()
        log.info('Loaded system prompt from %s', SYSTEM_PROMPT_FILE)
    except (FileNotFoundError, PermissionError) as exc:
        log.error('Failed to load prompt file %s: %s — using default', SYSTEM_PROMPT_FILE, exc)

# ---------------------------------------------------------------------------
# Health Server
# ---------------------------------------------------------------------------

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    """Handle requests in a separate thread."""

def _database_connected() -> bool:
    """Check output Postgres without letting health requests fail."""
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        return True
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        """Serve liveness and database-backed readiness responses."""
        if self.path not in ("/healthz", "/readyz"):
            self.send_response(404)
            self.end_headers()
            return

        db_connected = _database_connected() if self.path == "/readyz" else None
        if self.path == "/readyz" and not db_connected:
            self.send_response(503)
        else:
            self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()

        masked_db_url = OUTPUT_DB_URL
        try:
            parsed = urllib.parse.urlparse(OUTPUT_DB_URL)
            if parsed.password:
                masked_db_url = OUTPUT_DB_URL.replace(":" + parsed.password + "@", ":***@")
        except Exception:
            masked_db_url = "***"

        resp = {
            "status": "ok" if self.path == "/healthz" else ("ready" if db_connected else "not_ready"),
            "llm_urls": LLM_URLS,
            "db_url": masked_db_url,
        }
        if db_connected is not None:
            resp["db_connected"] = db_connected
        self.wfile.write(json.dumps(resp).encode('utf-8'))

    def log_message(self, format: str, *args: typing.Any) -> None:
        """Suppress access logs for health checks."""
        pass

def start_health_server() -> None:
    """Start the background HTTP health server."""
    server = ThreadedHTTPServer(('0.0.0.0', HEALTH_PORT), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    log.info("Started health server on port %d", HEALTH_PORT)

# ---------------------------------------------------------------------------
# Miniflux client
# ---------------------------------------------------------------------------

_miniflux_session = requests.Session()
_miniflux_session.headers["X-Auth-Token"] = MINIFLUX_API_KEY


def fetch_unread_entries(limit: int = 50) -> list[dict]:
    """Fetch unread entries from Miniflux."""
    resp = _miniflux_session.get(
        f"{MINIFLUX_URL}/entries",
        params={"status": "unread", "limit": limit},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json().get("entries", [])


def _put_entries_read(entry_ids: list[int]) -> None:
    """Send a Miniflux read acknowledgement for the supplied entries."""
    resp = _miniflux_session.put(
        f"{MINIFLUX_URL}/entries",
        json={"entry_ids": entry_ids, "status": "read"},
        timeout=15,
    )
    resp.raise_for_status()


def mark_entries_read(entry_ids: list[int]) -> None:
    """Mark a batch of Miniflux entries as read."""
    if not entry_ids:
        return
    try:
        _put_entries_read(entry_ids)
    except requests.RequestException as exc:
        log.warning("Failed to mark entries %s as read: %s", entry_ids, exc)


def mark_entry_read(entry_id: int) -> None:
    """Mark a single Miniflux entry as read."""
    try:
        _put_entries_read([entry_id])
    except requests.RequestException as exc:
        log.warning("Failed to mark entry %d as read: %s", entry_id, exc)


# ---------------------------------------------------------------------------
# LLM client
# ---------------------------------------------------------------------------


LLM_RETRY_BACKOFF_BASE = 0.25
LLM_RETRY_BACKOFF_MAX = 2.0
_TRANSIENT_HTTP_STATUSES = {408, 425, 429, 500, 502, 503, 504}


def _parse_retry_after(value: str | None) -> float | None:
    """Return Retry-After seconds, accepting delta-seconds and HTTP dates."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    return max(0.0, retry_at.timestamp() - time.time())


def _sleep_before_retry(retry_after: float | None, attempt: int) -> None:
    """Sleep for bounded exponential backoff with jitter and server guidance."""
    backoff = min(LLM_RETRY_BACKOFF_MAX, LLM_RETRY_BACKOFF_BASE * (2 ** min(attempt, 16)))
    delay = max(backoff, min(retry_after or 0.0, LLM_RETRY_BACKOFF_MAX))
    delay = min(LLM_RETRY_BACKOFF_MAX, delay + random.uniform(0, delay * 0.1))
    if delay > 0:
        time.sleep(delay)


def _parse_llm_response(resp: requests.Response) -> tuple[dict | None, str]:
    """Extract message text and parse its JSON payload without assuming shape."""
    try:
        body = resp.json()
    except ValueError:
        return None, resp.text

    choices = body.get("choices") if isinstance(body, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None, resp.text
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return None, resp.text

    raw_text = message.get("content")
    if not isinstance(raw_text, str) or not raw_text.strip():
        reasoning = message.get("reasoning_content")
        raw_text = reasoning if isinstance(reasoning, str) else ""

    # Strip thinking/reasoning/reserved blocks from a working copy.
    cleaned = raw_text
    for pattern in [
        r'<thinking[^>]*>.*?</thinking>',
        r'<reasoning[^>]*>.*?</reasoning>',
        r'<think>.*?</think>',
        r'<\|reserved_[0-9]+\|>',
    ]:
        cleaned = re.sub(pattern, '', cleaned, flags=re.DOTALL)
    cleaned = cleaned.strip()

    # Extract JSON from potential surrounding text or markdown fences.
    json_match = re.search(r"({.*})", cleaned, re.DOTALL)
    if json_match:
        cleaned = json_match.group(1)
    elif cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        return json.loads(cleaned), raw_text
    except json.JSONDecodeError:
        return None, raw_text


def call_llm(category: str, title: str, feed_name: str, content: str) -> tuple[dict | None, str]:
    """Send an article to an available LLM endpoint and parse its JSON response.

    Transient HTTP and connection failures fail over to the remaining endpoints.
    Permanent HTTP failures raise LLMPermanentError for dead-letter handling.
    Malformed successful responses return (None, raw_text) for dead-letter handling.
    """
    user_message = (
        f"Category: {category}\n"
        f"Title: {title}\n"
        f"Source: {feed_name}\n"
        f"Content: {content[:MAX_CONTENT_LENGTH]}"
    )

    payload = {
        "model": LLM_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_message},
        ],
        "temperature": 0.1,
    }

    # Backend-specific options
    supports_response_format = "tencent/hy3-preview" not in (LLM_MODEL or "").lower()

    if LLM_BACKEND == "litellm":
        payload["max_tokens"] = 1024
        if supports_response_format:
            payload["response_format"] = {"type": "json_object"}
    elif LLM_BACKEND == "llama.cpp":
        payload["chat_template_kwargs"] = {"enable_thinking": False}
        if supports_response_format:
            payload["response_format"] = {"type": "json_object"}
    elif LLM_BACKEND == "vllm":
        payload["max_tokens"] = 1024
        if supports_response_format:
            payload["response_format"] = {"type": "json_object"}
    elif LLM_BACKEND == "ollama":
        payload["options"] = {"num_predict": 1024}
        payload["format"] = "json"

    headers = {"Content-Type": "application/json"}
    if LLM_API_KEY:
        headers["Authorization"] = f"Bearer {LLM_API_KEY}"

    last_error = None
    if not LLM_URLS:
        raise LLMTransientError("No LLM endpoints configured")
    preferred_url = get_next_llm_url()
    start_index = LLM_URLS.index(preferred_url) if preferred_url in LLM_URLS else 0
    ordered_urls = LLM_URLS[start_index:] + LLM_URLS[:start_index]
    for endpoint_index, llm_url in enumerate(ordered_urls):
        resp = None
        try:
            resp = requests.post(llm_url, json=payload, headers=headers, timeout=300)
            resp.raise_for_status()
        except requests.HTTPError as exc:
            error_response = exc.response if exc.response is not None else resp
            if error_response is None:
                last_error = LLMTransientError(str(exc))
            else:
                status = error_response.status_code
                retry_after = _parse_retry_after(error_response.headers.get("Retry-After"))
                message = f"LLM endpoint {llm_url} returned HTTP {status}"
                if status in _TRANSIENT_HTTP_STATUSES or status >= 500:
                    last_error = LLMTransientError(
                        message, retry_after=retry_after, response=error_response
                    )
                else:
                    raise LLMPermanentError(message, response=error_response) from exc
        except requests.RequestException as exc:
            last_error = LLMTransientError(str(exc), response=exc.response)
        else:
            return _parse_llm_response(resp)

        if endpoint_index + 1 < len(LLM_URLS):
            _sleep_before_retry(last_error.retry_after, endpoint_index)

    if last_error is None:
        last_error = LLMTransientError("No LLM endpoints configured")
    raise last_error


def validate_llm_output(data: dict) -> str | None:
    """Return an error message if the LLM output is missing required fields."""
    if not isinstance(data, dict):
        return "LLM output must be a JSON object"

    required = {"summary", "tags", "entities", "urgency_score"}
    missing = required - set(data.keys())
    if missing:
        return f"Missing fields: {missing}"

    if not isinstance(data["tags"], list):
        return "tags must be a list"

    if not isinstance(data["entities"], list):
        return "entities must be a list"

    if data["urgency_score"] not in (1, 2, 3):
        return f"urgency_score must be 1-3, got {data['urgency_score']}"

    return None


# ---------------------------------------------------------------------------
# Image extraction
# ---------------------------------------------------------------------------


def _optimize_image_url(url: str, parsed: urllib.parse.ParseResult | None = None) -> str:
    """Rewrite image URLs to request a smaller version where the CDN supports it."""
    if parsed is None:
        parsed = urllib.parse.urlparse(url)
    if not parsed.hostname:
        return url

    params = urllib.parse.parse_qs(parsed.query)

    # WordPress (wp.com / i0.wp.com) — use w= or resize= param
    if "wp.com" in parsed.hostname or "wordpress.com" in parsed.hostname:
        params["w"] = ["600"]
        params.pop("fit", None)
        params.pop("resize", None)
        new_query = urllib.parse.urlencode(params, doseq=True)
        return urllib.parse.urlunparse(parsed._replace(query=new_query))

    # NBC / Tegna media — use fit= param
    if "nbcnews.com" in parsed.hostname or "nbcchicago.com" in parsed.hostname or "tegna-media.com" in parsed.hostname:
        params["fit"] = ["600,400"]
        params["quality"] = ["75"]
        new_query = urllib.parse.urlencode(params, doseq=True)
        return urllib.parse.urlunparse(parsed._replace(query=new_query))

    # Atlantic CDN — thumbor URLs support path-based resizing
    if "cdn.theatlantic.com" in parsed.hostname and "/thumbor/" in parsed.path:
        # Replace existing size spec with a bounded one
        optimized_path = re.sub(r'/thumbor/[^/]+/', '/thumbor/600x0/', parsed.path)
        return urllib.parse.urlunparse(parsed._replace(path=optimized_path))

    return url


def extract_image_url(entry: dict) -> str | None:
    """Extract an image URL from a Miniflux entry using a fallback chain.

    1. Enclosure with image mime type
    2. First <img src="..."> in content HTML
    3. None

    URLs are optimized to request smaller versions where supported.
    """
    # Check enclosures first
    for enc in entry.get("enclosures") or []:
        mime = enc.get("mime_type", "")
        url = enc.get("url", "")
        if mime.startswith("image/") and url:
            parsed = parse_safe_url(url)
            if parsed:
                return _optimize_image_url(url, parsed)

    # Fall back to first valid img tag in content
    content = entry.get("content", "")
    for match in re.finditer(r'<img[^>]+src=["\']([^"\']+)', content):
        url = match.group(1)
        parsed = parse_safe_url(url)
        if parsed:
            return _optimize_image_url(url, parsed)

    return None


# ---------------------------------------------------------------------------
# Database operations
# ---------------------------------------------------------------------------


def get_db_connection() -> psycopg2.extensions.connection:
    """Create a new database connection."""
    return psycopg2.connect(OUTPUT_DB_URL)


def get_already_processed_ids(cur: psycopg2.extensions.cursor, miniflux_ids: list[int]) -> set[int]:
    """Check which of the given Miniflux IDs have already been processed."""
    if not miniflux_ids:
        return set()
    cur.execute(
        "SELECT miniflux_id FROM processed_articles WHERE miniflux_id = ANY(%s)",
        (miniflux_ids,),
    )
    return {row[0] for row in cur.fetchall()}


def get_failed_ids(cur: psycopg2.extensions.cursor, miniflux_ids: list[int]) -> set[int]:
    """Check which Miniflux IDs already have a dead-letter record."""
    if not miniflux_ids:
        return set()
    cur.execute(
        "SELECT miniflux_id FROM failed_articles WHERE miniflux_id = ANY(%s)",
        (miniflux_ids,),
    )
    return {row[0] for row in cur.fetchall()}


def insert_processed_article(cur: psycopg2.extensions.cursor, entry: dict, llm_output: dict, raw_text: str, processing_ms: int) -> None:
    """Insert a successfully processed article."""
    image_url = extract_image_url(entry)
    original_url = entry.get("url")
    if not original_url or not is_safe_url(original_url):
        original_url = "#"

    cur.execute(
        """
        INSERT INTO processed_articles
            (miniflux_id, source_feed, category, original_title, original_url,
             published_at, image_url, summary, tags, entities, urgency_score,
             model_used, processing_ms, raw_llm_output)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (miniflux_id) DO NOTHING
        """,
        (
            entry["id"],
            entry.get("feed", {}).get("title", "unknown"),
            entry.get("feed", {}).get("category", {}).get("title"),
            entry["title"],
            original_url,
            entry["published_at"],
            image_url,
            llm_output["summary"],
            llm_output["tags"],
            json.dumps(llm_output["entities"]),
            llm_output["urgency_score"],
            LLM_MODEL,
            processing_ms,
            json.dumps({"raw": raw_text}),
        ),
    )


def insert_failed_article(cur: psycopg2.extensions.cursor, entry: dict, error: str, raw_text: str | None = None) -> None:
    """Insert a failed article into the dead letter table."""
    cur.execute(
        """
        INSERT INTO failed_articles (miniflux_id, original_title, original_url, error_message, raw_llm_output)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (miniflux_id) DO NOTHING
        """,
        (entry["id"], entry.get("title"), entry.get("url"), error, raw_text),
    )


def purge_old_records(cur: psycopg2.extensions.cursor) -> int:
    """Delete records older than the configured interval. Returns total rows deleted."""
    cur.execute("DELETE FROM processed_articles WHERE processed_at < NOW() - (%s || ' hours')::interval", (str(PURGE_INTERVAL_HOURS),))
    count = cur.rowcount
    cur.execute("DELETE FROM failed_articles WHERE failed_at < NOW() - (%s || ' hours')::interval", (str(PURGE_INTERVAL_HOURS),))
    count += cur.rowcount
    return count


# ---------------------------------------------------------------------------
# Processing loop
# ---------------------------------------------------------------------------


def process_article_task(entry: dict) -> dict:
    """Worker task to process a single article through the LLM.

    Returns a result dictionary to be handled by the main thread.
    """
    miniflux_id = entry["id"]
    title = entry.get("title", "(no title)")
    content = entry.get("content", "")
    category = entry.get("feed", {}).get("category", {}).get("title", "uncategorized")
    feed_name = entry.get("feed", {}).get("title", "unknown")

    last_error = None
    raw_text = None

    for attempt in range(1 + MAX_RETRIES):
        try:
            start = time.monotonic()
            llm_output, raw_text = call_llm(category, title, feed_name, content)
            processing_ms = int((time.monotonic() - start) * 1000)
        except LLMPermanentError as exc:
            raw_text = exc.response.text if exc.response is not None else None
            return {
                "entry": entry,
                "error": f"LLM request rejected: {exc}",
                "raw_text": raw_text,
                "type": "failed",
            }
        except LLMTransientError as exc:
            if attempt < MAX_RETRIES:
                _sleep_before_retry(exc.retry_after, attempt)
                continue
            return {"entry": entry, "error": f"LLM unreachable: {exc}", "type": "critical"}
        except requests.RequestException as exc:
            return {"entry": entry, "error": f"LLM unreachable: {exc}", "type": "critical"}

        if llm_output is None:
            last_error = "Failed to parse JSON from LLM response"
            log.warning("Attempt %d — parse error for %d (raw: %.200s)", attempt + 1, miniflux_id, raw_text)
            continue

        error = validate_llm_output(llm_output)
        if error:
            last_error = error
            log.warning("Attempt %d — validation failed for %d: %s", attempt + 1, miniflux_id, error)
            continue

        return {
            "type": "success",
            "entry": entry,
            "llm_output": llm_output,
            "raw_text": raw_text,
            "processing_ms": processing_ms
        }

    return {
        "type": "failed",
        "entry": entry,
        "error": last_error or "Unknown error",
        "raw_text": raw_text
    }


def run_cycle() -> None:
    """Run one processing cycle and always apply retention."""
    try:
        conn = get_db_connection()
        conn.autocommit = False
    except psycopg2.Error as exc:
        log.critical("Output database unreachable: %s — halting cycle", exc)
        return

    try:
        with conn.cursor() as cur:
            try:
                try:
                    entries = fetch_unread_entries()
                except requests.RequestException as exc:
                    log.warning("Miniflux API unreachable: %s — will retry next cycle", exc)
                    entries = []

                if not entries:
                    log.info("No unread entries")
                else:
                    log.info("Fetched %d unread entries", len(entries))
                    # Reconcile both output tables so a crashed mark-read operation
                    # cannot leave the same Miniflux page pinned forever.
                    entry_ids = [e["id"] for e in entries]
                    processed_ids = get_already_processed_ids(cur, entry_ids)
                    failed_ids = get_failed_ids(cur, entry_ids)
                    handled_ids = processed_ids | failed_ids
                    already_handled = [e for e in entries if e["id"] in handled_ids]
                    to_process = [e for e in entries if e["id"] not in handled_ids]

                    if already_handled:
                        mark_entries_read([e["id"] for e in already_handled])

                    if not to_process:
                        log.info("All fetched entries were already handled")
                    else:
                        log.info("Processing %d new articles using %d workers", len(to_process), MAX_WORKERS)

                        results = []
                        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
                            future_to_entry = {executor.submit(process_article_task, entry): entry for entry in to_process}
                            for future in as_completed(future_to_entry):
                                try:
                                    results.append(future.result())
                                except Exception as exc:
                                    entry = future_to_entry[future]
                                    log.error("Unhandled exception in worker for article %d: %s", entry["id"], exc)

                        # Serial database writes and Miniflux marking
                        for res in results:
                            entry = res["entry"]
                            res_type = res["type"]

                            if res_type == "success":
                                try:
                                    insert_processed_article(cur, entry, res["llm_output"], res["raw_text"], res["processing_ms"])
                                    conn.commit()
                                    mark_entry_read(entry["id"])
                                    log.info("Processed article %d: %s (urgency=%d, %dms)",
                                             entry["id"], entry.get("title"), res["llm_output"]["urgency_score"], res["processing_ms"])
                                except Exception as exc:
                                    conn.rollback()
                                    log.error("Failed to write success result for article %d: %s", entry["id"], exc)

                            elif res_type == "failed":
                                try:
                                    insert_failed_article(cur, entry, res["error"], res.get("raw_text"))
                                    conn.commit()
                                    mark_entry_read(entry["id"])
                                    log.warning("Article %d written to failed_articles: %s", entry["id"], res["error"])
                                except Exception as exc:
                                    conn.rollback()
                                    log.error("Failed to write failure result for article %d: %s", entry["id"], exc)

                            elif res_type == "critical":
                                log.error("Critical worker failure for article %d: %s — will retry next cycle", entry["id"], res["error"])
                                # We don't mark as read, so it will be retried
            finally:
                # Retention must run even when ingestion is idle or unavailable.
                try:
                    purged = purge_old_records(cur)
                    conn.commit()
                    if purged:
                        log.info("Purged %d records older than %d hours", purged, PURGE_INTERVAL_HOURS)
                except Exception as exc:
                    conn.rollback()
                    log.error("Purge failed: %s", exc)
    except Exception as exc:
        conn.rollback()
        log.error("Processing cycle failed: %s", exc)
    finally:
        conn.close()


def main() -> None:
    """Run the news processor service."""
    if not LLM_URLS:
        log.critical("No LLM endpoints configured (set LLM_URLS or LLM_URL) — cannot start")
        sys.exit(1)

    start_health_server()
    log.info("News processor starting (poll_interval=%ds, model=%s, workers=%d, backends=%d)", 
             POLL_INTERVAL, LLM_MODEL, MAX_WORKERS, len(LLM_URLS))

    while True:
        run_cycle()
        log.info("Sleeping %d seconds until next cycle", POLL_INTERVAL)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()