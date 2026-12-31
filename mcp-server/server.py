"""AI News Aggregator — MCP Server.

Exposes progressive discovery tools over the processed news database.
Designed for nested search: discover sources → browse briefings → drill into articles.
"""

import html
import json
import logging
import os
import smtplib
import ssl
import threading
import time
import typing
from contextlib import contextmanager
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import parseaddr
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

import psycopg2

from shared.urls import is_safe_url
import psycopg2.extras
from mcp.server.fastmcp import FastMCP

log = logging.getLogger("mcp-server")

OUTPUT_DB_URL = os.environ["OUTPUT_DB_URL"]
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_MODE = os.environ.get("SMTP_MODE", "starttls").strip().lower()
SMTP_FROM = os.environ.get("SMTP_FROM", "").strip()
EMAIL_RECIPIENTS = [e.strip() for e in os.environ.get("EMAIL_RECIPIENTS", "").split(",") if e.strip()]
HEALTH_PORT = int(os.environ.get("MCP_HEALTH_PORT", os.environ.get("HEALTH_PORT", "9091")))
MCP_HOST = os.environ.get("MCP_HOST", "0.0.0.0")
MCP_PORT = int(os.environ.get("MCP_PORT", "8100"))


class EmailRateLimiter:
    """Token bucket rate limiter for email sending.

    Limits to max_emails_per_minute across all email functions (send_email, email_briefing).
    Default: 10 emails/minute (configurable via EMAIL_RATE_LIMIT env var).
    A rate of zero disables rate limiting.
    """

    def __init__(self, max_emails_per_minute: int = 10, max_burst: int = 15) -> None:
        """Initialize the email rate limiter."""
        self.max_emails = max(0, max_emails_per_minute)
        self.max_burst = max(1, max_burst)
        self.tokens = float(max_burst)
        self.last_refill = time.monotonic()
        self.lock = threading.Lock()

    def _refill(self) -> None:
        """Refill the token bucket based on elapsed time."""
        now = time.monotonic()
        elapsed = now - self.last_refill
        refill_rate = self.max_emails / 60.0  # tokens per second
        self.tokens = min(self.max_burst, self.tokens + elapsed * refill_rate)
        self.last_refill = now

    def acquire(self) -> bool:
        """Acquire a token. Returns False if rate limited."""
        with self.lock:
            if self.max_emails == 0:
                return True
            self._refill()
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False

    def wait_time(self) -> float:
        """Seconds until next token is available."""
        with self.lock:
            if self.max_emails == 0:
                return 0.0
            self._refill()
            if self.tokens >= 1.0:
                return 0.0
            deficit = 1.0 - self.tokens
            refill_rate = self.max_emails / 60.0
            return deficit / refill_rate


# Global rate limiter instance — shared by all email-sending tools
_email_rate_limit = int(os.environ.get("EMAIL_RATE_LIMIT", "10"))
_email_limiter = EmailRateLimiter(max_emails_per_minute=_email_rate_limit, max_burst=_email_rate_limit + 5)

mcp = FastMCP(
    "NewsLLM",
    host=MCP_HOST,
    port=MCP_PORT,
    instructions=(
        "News aggregator with processed and summarized articles from RSS feeds. "
        "Start with list_sources() to discover available categories and feeds, "
        "then use get_briefing() or search_news() to find relevant articles. "
        "Use get_article() to read full details on a specific article. "
        "Use get_breaking() to check for urgent/breaking news alerts."
    ),
)


@contextmanager
def get_db() -> typing.Generator[psycopg2.extras.RealDictCursor, None, None]:
    """Yield a database connection with RealDictCursor."""
    conn = psycopg2.connect(OUTPUT_DB_URL)
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            yield cur
    finally:
        conn.close()


def _check_email_rate_limit() -> dict | None:
    """Check if email rate limit is exceeded. Returns error dict or None."""
    if not _email_limiter.acquire():
        wait = _email_limiter.wait_time()
        log.warning("Email rate limit exceeded — try again in %.1fs", wait)
        return {
            "success": False,
            "error": f"Rate limited — maximum {_email_rate_limit} emails/minute. Try again in {wait:.1f}s.",
        }
    return None


def _validate_email_address(value: str) -> None:
    """Require one plain email address without header-injection characters."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Email addresses must be non-empty strings.")
    if value != value.strip() or "\r" in value or "\n" in value:
        raise ValueError(f"Invalid email address: {value!r}")
    _, parsed_address = parseaddr(value)
    if (
        not parsed_address
        or parsed_address != value
        or value.count("@") != 1
        or any(char.isspace() for char in value)
    ):
        raise ValueError(f"Invalid email address: {value!r}")


def _validate_subject(subject: str) -> None:
    """Reject empty subjects and CR/LF header injection."""
    if not isinstance(subject, str) or not subject.strip():
        raise ValueError("Email subject must be a non-empty string.")
    if "\r" in subject or "\n" in subject:
        raise ValueError("Email subject must not contain CR or LF characters.")


def _check_email_config() -> dict | None:
    """Validate SMTP transport, authentication, and sender settings."""
    mode = SMTP_MODE.strip().lower() if isinstance(SMTP_MODE, str) else ""
    if mode not in {"starttls", "ssl", "plain"}:
        log.error("Invalid SMTP_MODE: %s", SMTP_MODE)
        return {"success": False, "error": "SMTP_MODE must be starttls, ssl, or plain."}
    if bool(SMTP_USER) != bool(SMTP_PASSWORD):
        log.error("SMTP authentication requires both SMTP_USER and SMTP_PASSWORD")
        return {
            "success": False,
            "error": "Set both SMTP_USER and SMTP_PASSWORD, or leave both empty for unauthenticated SMTP.",
        }
    sender = SMTP_FROM or SMTP_USER or "newsllm@localhost"
    try:
        _validate_email_address(sender)
    except ValueError as exc:
        log.error("Invalid SMTP sender: %s", exc)
        return {"success": False, "error": str(exc)}
    return None


def _check_recipients(to_addrs: list[str] | None) -> dict | None:
    """Validate that recipients are non-empty, plain email addresses."""
    if not isinstance(to_addrs, (list, tuple)) or not to_addrs:
        log.error("No recipients configured")
        return {"success": False, "error": "Set EMAIL_RECIPIENTS environment variable."}
    try:
        for recipient in to_addrs:
            _validate_email_address(recipient)
    except ValueError as exc:
        log.error("Invalid recipient: %s", exc)
        return {"success": False, "error": str(exc)}
    return None


def _format_article_summary(row: dict) -> dict:
    """Format an article row for summary listing (no raw LLM output)."""
    result = {
        "id": row["id"],
        "title": row["original_title"],
        "source": row["source_feed"],
        "category": row["category"],
        "url": row["original_url"],
        "published": row["published_at"].isoformat() if row["published_at"] else None,
        "summary": row["summary"],
        "tags": row["tags"],
        "urgency": row["urgency_score"],
    }
    if row.get("image_url"):
        result["image_url"] = row["image_url"]
    return result


def _format_article_full(row: dict) -> dict:
    """Format an article row with all details."""
    result = {
        "id": row["id"],
        "title": row["original_title"],
        "source": row["source_feed"],
        "category": row["category"],
        "url": row["original_url"],
        "image_url": row.get("image_url"),
        "published": row["published_at"].isoformat() if row["published_at"] else None,
        "processed": row["processed_at"].isoformat() if row["processed_at"] else None,
        "summary": row["summary"],
        "tags": row["tags"],
        "entities": row["entities"],
        "urgency": row["urgency_score"],
        "model": row["model_used"],
        "processing_ms": row["processing_ms"],
    }
    return result


# ---------------------------------------------------------------------------
# Tool 1: Discover what's available
# ---------------------------------------------------------------------------


@mcp.tool()
def list_sources() -> dict:
    """List all available news categories and feeds with article counts.

    Call this first to understand what sources are available before searching.
    Returns categories with their feeds and how many articles each has
    in the current 48-hour window.
    """
    with get_db() as cur:
        cur.execute("""
            SELECT
                coalesce(category, 'uncategorized') as category,
                source_feed,
                count(*) as article_count,
                max(published_at) as latest_article
            FROM processed_articles
            GROUP BY category, source_feed
            ORDER BY category, article_count DESC
        """)
        rows = cur.fetchall()

    sources = {}
    for row in rows:
        cat = row["category"]
        if cat not in sources:
            sources[cat] = {"feeds": [], "total_articles": 0}
        sources[cat]["feeds"].append({
            "name": row["source_feed"],
            "articles": row["article_count"],
            "latest": row["latest_article"].isoformat() if row["latest_article"] else None,
        })
        sources[cat]["total_articles"] += row["article_count"]

    return sources


# ---------------------------------------------------------------------------
# Tool 2: Briefing — recent notable articles
# ---------------------------------------------------------------------------


def _query_articles(cur: psycopg2.extensions.cursor, category: str = "", hours: int = 24, limit: int = 20) -> list[dict]:
    """Helper to query articles with category, time, and limit filters."""
    hours = min(max(hours, 1), 48)
    limit = min(max(limit, 1), 50)

    if category:
        cur.execute("""
            SELECT * FROM processed_articles
            WHERE processed_at > NOW() - make_interval(hours => %s)
              AND category ILIKE %s
            ORDER BY urgency_score DESC, processed_at DESC
            LIMIT %s
        """, (hours, category, limit))
    else:
        cur.execute("""
            SELECT * FROM processed_articles
            WHERE processed_at > NOW() - make_interval(hours => %s)
            ORDER BY urgency_score DESC, processed_at DESC
            LIMIT %s
        """, (hours, limit))

    return cur.fetchall()


@mcp.tool()
def get_briefing(category: str = "", hours: int = 24, limit: int = 20) -> list[dict]:
    """Get a briefing of recent articles, prioritized by urgency.

    Args:
        category: Filter by category name (e.g. "Local", "News"). Empty for all.
        hours: How far back to look (default 24, max 48).
        limit: Max articles to return (default 20, max 50).

    Returns articles sorted by urgency (highest first), then recency.
    """
    with get_db() as cur:
        articles = _query_articles(cur, category, hours, limit)
        return [_format_article_summary(row) for row in articles]


# ---------------------------------------------------------------------------
# Tool 3: Search — keyword and tag search
# ---------------------------------------------------------------------------


@mcp.tool()
def search_news(
    query: str,
    category: str = "",
    urgency_min: int = 1,
    limit: int = 10,
) -> list[dict]:
    """Search recent news by keyword or tag.

    Args:
        query: Search term — matched against tags, article titles, summaries, and entities.
        category: Filter by category name. Empty for all.
        urgency_min: Minimum urgency score (1=routine, 2=notable, 3=breaking).
        limit: Max results (default 10, max 30).

    Results are ranked by relevance: exact tag matches first, then title,
    then summary matches. Use get_article() to read full details on a result.
    """
    limit = min(max(limit, 1), 30)
    urgency_min = min(max(urgency_min, 1), 3)

    with get_db() as cur:
        params = [
            query, f"%{query}%", f"%{query}%",           # CASE
            query, f"%{query}%", f"%{query}%", f"%{query}%",  # WHERE
            urgency_min
        ]
        category_clause = ""
        if category:
            category_clause = "AND category ILIKE %s"
            params.append(category)
        params.append(limit)

        cur.execute(f"""
            SELECT *,
                CASE
                    WHEN %s = ANY(tags) THEN 3
                    WHEN original_title ILIKE %s THEN 2
                    WHEN summary ILIKE %s THEN 1
                    ELSE 0
                END as relevance
            FROM processed_articles
            WHERE (
                %s = ANY(tags)
                OR original_title ILIKE %s
                OR summary ILIKE %s
                OR entities::text ILIKE %s
            )
            AND urgency_score >= %s
            {category_clause}
            ORDER BY relevance DESC, urgency_score DESC, processed_at DESC
            LIMIT %s
        """, params)

        return [_format_article_summary(row) for row in cur.fetchall()]


# ---------------------------------------------------------------------------
# Tool 4: Get full article details
# ---------------------------------------------------------------------------


@mcp.tool()
def get_article(article_id: int) -> dict:
    """Get full details for a specific article by its ID.

    Args:
        article_id: The article ID from a briefing or search result.

    Returns complete article data including entities, processing metadata,
    and the original article URL.
    """
    with get_db() as cur:
        cur.execute("SELECT * FROM processed_articles WHERE id = %s", (article_id,))
        row = cur.fetchone()

    if not row:
        return {"error": f"Article {article_id} not found"}

    return _format_article_full(row)


# ---------------------------------------------------------------------------
# Tool 5: Breaking alerts
# ---------------------------------------------------------------------------


@mcp.tool()
def get_breaking(hours: int = 6) -> list[dict]:
    """Check for breaking news alerts (urgency score 3).

    Args:
        hours: How far back to look (default 6, max 48).

    Returns only articles scored as breaking/critical urgency.
    Empty list means no breaking news — which is good.
    """
    hours = min(max(hours, 1), 48)

    with get_db() as cur:
        cur.execute("""
            SELECT * FROM processed_articles
            WHERE urgency_score = 3
              AND processed_at > NOW() - make_interval(hours => %s)
            ORDER BY processed_at DESC
        """, (hours,))

        return [_format_article_summary(row) for row in cur.fetchall()]


# ---------------------------------------------------------------------------
# Tool 6: Stats overview
# ---------------------------------------------------------------------------


@mcp.tool()
def get_stats() -> dict:
    """Get a quick overview of the news database.

    Returns total article count, breakdown by urgency and category,
    and processing health stats. Useful for understanding the current
    state of the news pipeline.
    """
    with get_db() as cur:
        cur.execute("SELECT count(*) as total FROM processed_articles")
        total = cur.fetchone()["total"]

        cur.execute("""
            SELECT urgency_score, count(*) as count
            FROM processed_articles
            GROUP BY urgency_score ORDER BY urgency_score
        """)
        urgency = {row["urgency_score"]: row["count"] for row in cur.fetchall()}

        cur.execute("""
            SELECT coalesce(category, 'uncategorized') as category, count(*) as count
            FROM processed_articles
            GROUP BY category ORDER BY count DESC
        """)
        categories = {row["category"]: row["count"] for row in cur.fetchall()}

        cur.execute("SELECT count(*) as count FROM failed_articles")
        failed = cur.fetchone()["count"]

        cur.execute("""
            SELECT min(processed_at) as oldest, max(processed_at) as newest
            FROM processed_articles
        """)
        window = cur.fetchone()

    return {
        "total_articles": total,
        "failed_articles": failed,
        "urgency_breakdown": urgency,
        "categories": categories,
        "window": {
            "oldest": window["oldest"].isoformat() if window["oldest"] else None,
            "newest": window["newest"].isoformat() if window["newest"] else None,
        },
    }


# ---------------------------------------------------------------------------
# Email helpers
# ---------------------------------------------------------------------------

URGENCY_LABELS = {1: "Routine", 2: "Notable", 3: "Breaking"}

# ---------------------------------------------------------------------------
# Themes — loaded from themes.json, hot-reloaded on each email send
# ---------------------------------------------------------------------------

THEMES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "themes.json")

DEFAULT_THEME = {
    "name": "NewsLLM",
    "tagline": "Daily Intelligence Briefing",
    "font": "-apple-system, 'Segoe UI', Roboto, Arial, sans-serif",
    "bg_outer": "#0f172a",
    "header_from": "#1e293b",
    "header_to": "#0f172a",
    "header_text": "#ffffff",
    "header_sub": "#94a3b8",
    "badge_bg": "#2563eb",
    "accent": "#2563eb",
    "tag_bg": "#e2e8f0",
    "tag_text": "#475569",
    "footer_bg": "#f8fafc",
}


def _load_themes() -> dict:
    """Load themes from themes.json. Re-reads each call so edits take effect without restart."""
    try:
        with open(THEMES_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        log.warning("Could not load themes.json (%s), using default theme only", exc)
        return {"default": DEFAULT_THEME}


def _get_theme(theme_name: str = "default") -> dict:
    """Get a theme by name, falling back to default."""
    themes = _load_themes()
    theme = themes.get(theme_name.lower())
    if theme:
        # Merge with default so missing keys don't break the template
        merged = {**DEFAULT_THEME, **theme}
        return merged
    return {**DEFAULT_THEME, **themes.get("default", {})}


def _build_briefing_html(articles: list[dict], intro: str = "", theme_name: str = "default") -> str:
    """Build a news-site styled HTML email from a list of article dicts."""
    t = _get_theme(theme_name)

    # Separate by urgency for sectioned layout
    breaking = [a for a in articles if a.get("urgency_score", a.get("urgency", 1)) == 3]
    notable = [a for a in articles if a.get("urgency_score", a.get("urgency", 1)) == 2]
    routine = [a for a in articles if a.get("urgency_score", a.get("urgency", 1)) == 1]

    out = f"""\
<html>
<body style="margin: 0; padding: 0; background-color: {t['bg_outer']}; font-family: {t['font']};">

<!-- Outer wrapper -->
<table width="100%" cellpadding="0" cellspacing="0" style="background-color: {t['bg_outer']}; padding: 24px 0;">
<tr><td align="center">

<!-- Main card -->
<table width="640" cellpadding="0" cellspacing="0" style="background-color: #ffffff; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 24px rgba(0,0,0,0.3);">

<!-- Header -->
<tr>
<td style="background: linear-gradient(135deg, {t['header_from']} 0%, {t['header_to']} 100%); padding: 32px 32px 24px 32px;">
  <table width="100%" cellpadding="0" cellspacing="0">
  <tr>
    <td>
      <h1 style="margin: 0; font-size: 28px; font-weight: 800; color: {t['header_text']}; letter-spacing: -0.5px;">{t['name']}</h1>
      <p style="margin: 4px 0 0 0; font-size: 13px; color: {t['header_sub']}; text-transform: uppercase; letter-spacing: 1.5px;">{t['tagline']}</p>
    </td>
    <td align="right" style="vertical-align: top;">
      <span style="display: inline-block; background: {t['badge_bg']}; color: #ffffff; font-size: 11px; font-weight: 700; padding: 6px 12px; border-radius: 20px; letter-spacing: 0.5px;">{len(articles)} STORIES</span>
    </td>
  </tr>
  </table>
</td>
</tr>
"""

    if intro:
        out += f"""\
<tr>
<td style="padding: 20px 32px 0 32px;">
  <p style="margin: 0; color: #64748b; font-size: 14px; line-height: 1.5;">{html.escape(intro)}</p>
</td>
</tr>
"""

    def _render_section(section_articles: list[dict], section_title: str, accent_color: str, bg_color: str, icon: str) -> str:
        """Render an HTML section for a group of articles."""
        if not section_articles:
            return ""
        s = f"""\
<tr>
<td style="padding: 24px 32px 8px 32px;">
  <table width="100%" cellpadding="0" cellspacing="0">
  <tr>
    <td style="border-bottom: 2px solid {accent_color}; padding-bottom: 8px;">
      <span style="font-size: 12px; font-weight: 800; color: {accent_color}; text-transform: uppercase; letter-spacing: 1.5px;">{icon} {section_title}</span>
    </td>
  </tr>
  </table>
</td>
</tr>
"""
        for i, a in enumerate(section_articles):
            title = html.escape(a.get("original_title", a.get("title", "Untitled")))
            raw_url = a.get("original_url", a.get("url", "#"))
            url = html.escape(raw_url, quote=True) if is_safe_url(raw_url) else "#"
            summary = html.escape(a.get("summary", ""))
            source = html.escape(a.get("source_feed", a.get("source", "")))
            raw_image = a.get("image_url")
            image_url = html.escape(raw_image, quote=True) if raw_image and is_safe_url(raw_image) else None
            tags = a.get("tags", [])
            tag_html = ""
            for tag in tags[:4]:
                tag_html += f'<span style="display: inline-block; background: {t["tag_bg"]}; color: {t["tag_text"]}; font-size: 10px; font-weight: 600; padding: 3px 8px; border-radius: 10px; margin-right: 4px; margin-bottom: 4px;">{html.escape(tag)}</span>'

            border_bottom = 'border-bottom: 1px solid #e2e8f0;' if i < len(section_articles) - 1 else ''

            # Image block — thumbnail floated right if available
            if image_url:
                image_block = f"""\
    <table cellpadding="0" cellspacing="0" width="100%" style="margin-bottom: 10px;">
    <tr>
      <td style="vertical-align: top; padding-right: 16px;">
        <a href="{url}" style="text-decoration: none; color: #0f172a; font-size: 16px; font-weight: 700; line-height: 1.3; display: block; margin-bottom: 6px;">{title}</a>
        <p style="margin: 0; color: #475569; font-size: 13px; line-height: 1.55;">{summary}</p>
      </td>
      <td width="120" style="vertical-align: top; min-width: 120px;">
        <a href="{url}"><img src="{image_url}" alt="" width="120" height="90" style="width: 120px; height: 90px; max-width: 120px; max-height: 90px; border-radius: 6px; object-fit: cover; display: block;" /></a>
      </td>
    </tr>
    </table>"""
            else:
                image_block = f"""\
    <a href="{url}" style="text-decoration: none; color: #0f172a; font-size: 16px; font-weight: 700; line-height: 1.3; display: block; margin-bottom: 6px;">{title}</a>
    <p style="margin: 0 0 10px 0; color: #475569; font-size: 13px; line-height: 1.55;">{summary}</p>"""

            s += f"""\
<tr>
<td style="padding: 0 32px;">
  <div style="padding: 16px 0; {border_bottom}">
    {image_block}
    <table cellpadding="0" cellspacing="0" width="100%">
    <tr>
      <td style="font-size: 11px; color: #94a3b8; font-weight: 600;">{source}</td>
      <td align="right">{tag_html}</td>
    </tr>
    </table>
  </div>
</td>
</tr>
"""
        return s

    out += _render_section(breaking, "Breaking News", "#ef4444", "#fef2f2", "&#9888;")
    out += _render_section(notable, "Notable Stories", "#f59e0b", "#fffbeb", "&#9733;")
    out += _render_section(routine, "Latest News", "#64748b", "#f8fafc", "&#9679;")

    out += f"""\
<!-- Footer -->
<tr>
<td style="background: {t['footer_bg']}; padding: 20px 32px; border-top: 1px solid #e2e8f0;">
  <table width="100%" cellpadding="0" cellspacing="0">
  <tr>
    <td>
      <p style="margin: 0; font-size: 11px; color: #94a3b8;">Powered by <strong style="color: #64748b;">{t['name']}</strong> &mdash; AI News Aggregator</p>
    </td>
    <td align="right">
      <p style="margin: 0; font-size: 11px; color: #94a3b8;">Automated briefing &bull; Do not reply</p>
    </td>
  </tr>
  </table>
</td>
</tr>

</table>
<!-- /Main card -->

</td></tr>
</table>
<!-- /Outer wrapper -->

</body>
</html>"""
    return out


def _build_plain_text(articles: list[dict], intro: str = "") -> str:
    """Build a plain text fallback from a list of article dicts."""
    lines = ["NewsLLM Briefing", "=" * 40, ""]
    if intro:
        lines += [intro, ""]

    for a in articles:
        urgency = a.get("urgency_score", a.get("urgency", 1))
        label = URGENCY_LABELS.get(urgency, "Routine")
        title = a.get("original_title", a.get("title", "Untitled"))
        url = a.get("original_url", a.get("url", ""))
        summary = a.get("summary", "")
        source = a.get("source_feed", a.get("source", ""))

        lines += [
            f"[{label}] {title}",
            summary,
            f"Source: {source}",
            url,
            "",
        ]

    return "\n".join(lines)


def _send_smtp_worker(subject: str, html: str, plain: str, to_addrs: list[str]) -> dict:
    """Send one message and return its actual delivery result."""
    result = {"recipients": to_addrs, "subject": subject}
    try:
        _validate_subject(subject)
        if not to_addrs:
            raise ValueError("No recipients configured.")
        for recipient in to_addrs:
            _validate_email_address(recipient)

        mode = SMTP_MODE.strip().lower() if isinstance(SMTP_MODE, str) else ""
        if mode not in {"starttls", "ssl", "plain"}:
            raise ValueError("SMTP_MODE must be starttls, ssl, or plain.")
        sender = SMTP_FROM or SMTP_USER or "newsllm@localhost"
        _validate_email_address(sender)

        msg = MIMEMultipart("alternative")
        msg["From"] = f"NewsLLM <{sender}>"
        msg["To"] = ", ".join(to_addrs)
        msg["Subject"] = subject
        msg.attach(MIMEText(plain, "plain"))
        msg.attach(MIMEText(html, "html"))

        if mode == "ssl":
            connection = smtplib.SMTP_SSL(
                SMTP_HOST,
                SMTP_PORT,
                timeout=30,
                context=ssl.create_default_context(),
            )
        else:
            connection = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30)

        with connection as server:
            if mode == "starttls":
                server.starttls(context=ssl.create_default_context())
            if SMTP_USER and SMTP_PASSWORD:
                server.login(SMTP_USER, SMTP_PASSWORD)
            refused = server.sendmail(sender, to_addrs, msg.as_string())

        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)
    except (smtplib.SMTPException, OSError, ValueError) as exc:
        log.error("Failed to send email to %s: %s", to_addrs, exc)
        return {
            "success": False,
            "status": "failed",
            "error": f"SMTP delivery failed: {exc}",
            **result,
        }

    log.info("Email sent to %s: %s", to_addrs, subject)
    return {"success": True, "status": "sent", **result}


def _send_smtp(subject: str, html: str, plain: str, to_addrs: list[str]) -> dict:
    """Send an email synchronously and return confirmed delivery status."""
    config_err = _check_email_config()
    if config_err:
        return config_err
    recipient_err = _check_recipients(to_addrs)
    if recipient_err:
        return recipient_err
    return _send_smtp_worker(subject, html, plain, to_addrs)


# ---------------------------------------------------------------------------
# Tool 7: List available themes
# ---------------------------------------------------------------------------


@mcp.tool()
def list_themes() -> dict:
    """List available email themes with their names and color descriptions.

    Call this to see what themes are available for email_briefing().
    Themes are defined in themes.json and can be added/edited without code changes.
    """
    themes = _load_themes()
    return {
        name: {"name": t.get("name", name), "tagline": t.get("tagline", ""), "accent": t.get("accent", "")}
        for name, t in themes.items()
    }


# ---------------------------------------------------------------------------
# Tool 8: Email a briefing
# ---------------------------------------------------------------------------


@mcp.tool()
def email_briefing(
    subject: str,
    category: str = "",
    hours: int = 24,
    limit: int = 20,
    intro: str = "",
    theme: str = "default",
    recipients: list[str] | None = None,
) -> dict:
    """Build and email a news briefing directly from the database.

    Queries recent articles, formats them into a styled HTML email, and
    sends to all configured recipients. This is the primary tool for
    scheduled briefing emails.

    Args:
        subject: Email subject line (e.g. "Morning News Briefing — March 29").
        category: Filter by category (e.g. "Cleveland", "Chicago", "News"). Empty for all.
        hours: How far back to look (default 24, max 48).
        limit: Max articles to include (default 20, max 50).
        intro: Optional intro paragraph for the email.
        theme: Visual theme for the email. Available themes:
               "default" (dark navy/blue), "cleveland" (purple/violet),
               "chicago" (navy/red), "tech" (green/emerald),
               "national" (gray/crimson). Default is "default".
        recipients: Optional override list of email addresses. Omit to use defaults.

    Returns send status with recipient list.
    """
    # Rate limit check first
    rate_limit_err = _check_email_rate_limit()
    if rate_limit_err:
        return rate_limit_err

    config_err = _check_email_config()
    if config_err:
        return config_err

    to_addrs = recipients if recipients else EMAIL_RECIPIENTS
    recipient_err = _check_recipients(to_addrs)
    if recipient_err:
        return recipient_err

    with get_db() as cur:
        articles = _query_articles(cur, category, hours, limit)

    if not articles:
        return {"error": "No articles found for the given filters"}

    html = _build_briefing_html(articles, intro, theme_name=theme)
    plain = _build_plain_text(articles, intro)

    return _send_smtp(subject, html, plain, to_addrs)


# ---------------------------------------------------------------------------
# Tool 8: Send a custom email
# ---------------------------------------------------------------------------


@mcp.tool()
def send_email(subject: str, body: str, recipients: list[str] | None = None) -> dict:
    """Send a short custom email. For briefings, prefer email_briefing() instead.

    Use this for custom messages, alerts, or short notifications — not full
    briefings. Keep the body short (a few sentences).

    Args:
        subject: Email subject line.
        body: Plain text email body. Keep it brief.
        recipients: Optional override list. Omit to use defaults.
    """
    # Rate limit check first
    rate_limit_err = _check_email_rate_limit()
    if rate_limit_err:
        return rate_limit_err

    config_err = _check_email_config()
    if config_err:
        return config_err

    to_addrs = recipients if recipients else EMAIL_RECIPIENTS
    recipient_err = _check_recipients(to_addrs)
    if recipient_err:
        return recipient_err

    html_body = f"""\
<html><body style="font-family: -apple-system, Arial, sans-serif; max-width: 680px; margin: 0 auto;">
<h2 style="border-bottom: 2px solid #2563eb; padding-bottom: 8px;">NewsLLM</h2>
<p>{html.escape(body)}</p>
<hr style="border: none; border-top: 1px solid #e5e7eb;">
<p style="font-size: 11px; color: #9ca3af;">Sent by NewsLLM — AI News Aggregator</p>
</body></html>"""

    return _send_smtp(subject, html_body, body, to_addrs)


# ---------------------------------------------------------------------------
# Health Server
# ---------------------------------------------------------------------------

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    """Handle requests in a separate thread."""

def _database_connected() -> bool:
    """Check output Postgres without letting health requests fail."""
    try:
        with get_db() as cur:
            cur.execute("SELECT 1")
        return True
    except Exception:
        return False


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        """Serve liveness and database-backed readiness responses."""
        if self.path not in ("/healthz", "/readyz"):
            self.send_response(404)
            self.end_headers()
            return

        db_connected = _database_connected()
        if self.path == "/readyz" and not db_connected:
            self.send_response(503)
        else:
            self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()

        resp = {
            "status": "ok" if self.path == "/healthz" else ("ready" if db_connected else "not_ready"),
            "db_connected": db_connected,
        }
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


if __name__ == "__main__":
    start_health_server()
    mcp.run(transport="streamable-http")
