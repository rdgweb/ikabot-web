"""
HTMX Boost middleware — extracts #page-content from full HTML responses
for boosted (hx-boost) navigation requests.

When hx-boost is active, HTMX sends HX-Boosted: true. We render the full
page normally (so all template blocks work), then strip everything outside
the #page-content div before sending the response.
"""

import re
from functools import lru_cache

from django.utils.deprecation import MiddlewareMixin


# Regex to extract content of <div id="page-content">...</div>
# We use a simple approach: find the opening tag and then match to the
# corresponding closing </div> by counting nesting depth.
_PAGE_CONTENT_START = re.compile(
    r'<div\s+id=["\']page-content["\'][^>]*>',
    re.IGNORECASE,
)


_BRIDGE_TOAST = re.compile(
    r'<div data-toast="([^"]*)"\s+data-toast-type="([^"]*)"(?:\s+data-toast-duration="(\d+)")?')


def _bridge_toasts(html_text: str) -> list[dict]:
    import html as _html

    items = []
    for message, kind, duration in _BRIDGE_TOAST.findall(html_text):
        item = {"type": kind or "info", "message": _html.unescape(message)}
        if duration:
            item["duration"] = int(duration)
        items.append(item)
    return items


def add_hub_messages(response, items) -> None:
    """N-322: notices go in the HX-Trigger header as a hubMessages event (app.js shows them as toasts)."""
    if not items:
        return
    import json

    current = response.get("HX-Trigger", "").strip()
    if current.startswith("{"):
        try:
            triggers = json.loads(current)
        except ValueError:
            triggers = {}
    else:
        triggers = {name.strip(): True for name in current.split(",") if name.strip()}
    existing = (triggers.get("hubMessages") or {}).get("items") if isinstance(triggers.get("hubMessages"), dict) else None
    triggers["hubMessages"] = {"items": (existing or []) + list(items)}
    response["HX-Trigger"] = json.dumps(triggers)


class HtmxBoostMiddleware(MiddlewareMixin):
    """
    For HX-Boosted requests, extract only the #page-content innerHTML
    from the full HTML response. This avoids rendering the sidebar/head/body
    wrapper while keeping all Django template block inheritance working.
    """

    def process_response(self, request, response):
        # Process any HTMX HTML response that contains a #page-content div.
        # Covers both hx-boost (HX-Boosted) and explicit hx-get/hx-post (HX-Request).
        is_htmx = (
            request.headers.get("HX-Boosted") == "true"
            or request.headers.get("HX-Request") == "true"
        )
        is_html = "text/html" in response.get("Content-Type", "")

        if not is_htmx or not is_html:
            return response

        content = response.content.decode(response.charset)

        # Find #page-content div
        match = _PAGE_CONTENT_START.search(content)
        if not match:
            return response

        # Extract innerHTML by counting div nesting
        start_pos = match.end()  # Position right after <div id="page-content">
        inner_html = self._extract_inner_html(content, start_pos)

        if inner_html is not None:
            # N-321: a page that extends "base.html" by name renders the toast bridge, which consumes the
            # messages and then is cut off with everything outside #page-content -- carry them in HX-Trigger
            outside = content[:match.start()] + content[start_pos + len(inner_html):]
            add_hub_messages(response, _bridge_toasts(outside))
            response.content = inner_html.encode(response.charset)
            response["Content-Length"] = len(response.content)

        return response

    @staticmethod
    def _extract_inner_html(html: str, start: int) -> str | None:
        """Extract content between the opening tag (at `start`) and its
        matching closing </div>, handling nested divs."""
        depth = 1
        pos = start
        length = len(html)

        while pos < length and depth > 0:
            # Find next <div or </div>
            next_open = html.find("<div", pos)
            next_close = html.find("</div>", pos)

            if next_close == -1:
                # No closing tag found — malformed HTML
                return None

            if next_open != -1 and next_open < next_close:
                # Found a nested <div before the next </div>
                depth += 1
                pos = next_open + 4  # Skip past "<div"
            else:
                # Found </div>
                depth -= 1
                if depth == 0:
                    return html[start:next_close]
                pos = next_close + 6  # Skip past "</div>"

        return None


class MemoryWatchMiddleware:
    """N-132: notes the requests after which this process grew a lot (RSS), to find the page that swells it.

    Only the path, the method, the status and the sizes — never the query string or the body.
    The last notes stay in the cache (memwatch:events) and in the log.
    """

    GROWTH_MB = 25
    KEEP = 300

    def __init__(self, get_response):
        self.get_response = get_response
        try:
            self._page = __import__("resource").getpagesize()
        except Exception:  # noqa: BLE001
            self._page = 4096

    def _rss_mb(self) -> float:
        try:
            with open("/proc/self/statm") as fh:
                return int(fh.read().split()[1]) * self._page / 1048576
        except Exception:  # noqa: BLE001 - not Linux: nothing to watch
            return 0.0

    def __call__(self, request):
        before = self._rss_mb()
        response = self.get_response(request)
        after = self._rss_mb()
        grew = after - before
        if before and grew >= self.GROWTH_MB:
            import logging
            import time

            from django.core.cache import cache

            note = {"t": int(time.time()), "path": request.path[:200], "method": request.method,
                    "status": getattr(response, "status_code", 0), "grew_mb": round(grew, 1), "rss_mb": round(after, 1)}
            logging.getLogger(__name__).warning("Memory: %s %s grew %.0f MB (process now %.0f MB)", request.method, note["path"], grew, after)
            try:
                events = cache.get("memwatch:events") or []
                events.append(note)
                cache.set("memwatch:events", events[-self.KEEP:], timeout=7 * 86400)
            except Exception:  # noqa: BLE001
                pass
        return response


_TOAST_TYPES = {"error": "error", "warning": "warning", "success": "success"}


class HtmxMessagesMiddleware:
    """N-322: the hub's notices show up when the action happens, not on the next full page load.

    A full page shows Django messages through the toast bridge in base.html; an HTMX response (a boosted
    navigation renders base_partial.html, a partial renders no bridge at all) used to leave them stored
    until some later full load. Here what is still unread goes in the HX-Trigger header as a hubMessages
    event, which app.js turns into toasts."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.headers.get("HX-Request") != "true" or 300 <= response.status_code < 400:
            return response
        if response.has_header("HX-Redirect") or response.has_header("HX-Refresh"):
            return response                     # the page reloads and the bridge shows them
        storage = getattr(request, "_messages", None)
        if storage is None or storage.used:
            return response                     # the page already showed them itself
        items = []
        for message in storage:
            item = {"type": _TOAST_TYPES.get(message.level_tag, "info"), "message": str(message)}
            if "long" in (message.extra_tags or "").split():
                item["duration"] = 9000             # N-320: a result worth reading stays longer
            items.append(item)
        add_hub_messages(response, items)
        return response


@lru_cache(maxsize=1)
def _time_zones() -> frozenset:
    from zoneinfo import available_timezones

    return frozenset(available_timezones())


class BrowserTimezoneMiddleware:
    """Each user sees the times in the time zone of their own device.

    The browser writes the ikahub_tz cookie (e.g. America/Sao_Paulo). Without it, or with a name that is not a
    time zone, the installation's zone (TIME_ZONE) applies.

    Never on the pages of the organization and of the system: plan, due dates, access grants, backups and
    maintenance are deadlines of the hub, kept as the end of a day in its own zone. The agent API has no cookie.
    """

    COOKIE = "ikahub_tz"
    HUB_TIME = ("/organizacao/", "/sistema/", "/settings/", "/django-admin/", "/telemetry/", "/api/")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from zoneinfo import ZoneInfo

        from django.utils import timezone

        name = request.COOKIES.get(self.COOKIE) or ""
        if not name or request.path.startswith(self.HUB_TIME) or name not in _time_zones():
            return self.get_response(request)
        with timezone.override(ZoneInfo(name)):
            return self.get_response(request)
