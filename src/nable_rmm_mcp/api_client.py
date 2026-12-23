import asyncio
import logging
import re
from typing import Any
from urllib.parse import quote
from xml.etree import ElementTree as ET

import httpx

from ._json import error_envelope

DEFAULT_BASE_URL = "https://www.am.remote.management"

_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
_RETRYABLE_HTTP_STATUS = {429, 500, 502, 503, 504}
_MAX_RETRIES = 3
_MAX_BACKOFF_SECONDS = 20.0

# One shared connection pool for the process lifetime. No credentials are
# ever stored on it — api_key is passed per-request as a query parameter, so
# this is safe to share across tenants/requests (see server.py's contextvar-
# based credential isolation, which is what actually keeps tenants apart).
_http_client: httpx.AsyncClient | None = None
# Changing calls use a client that never follows redirects.
_write_client: httpx.AsyncClient | None = None

# The api key travels in the URL query, so it must never reach a log line, an
# exception text or an envelope.
_APIKEY_RE = re.compile(r"(apikey=)[^&\s\"'<>)]*", re.IGNORECASE)


def scrub(text: str, api_key: str | None = None) -> str:
    """Replace the api key (query form, raw and URL-encoded) with ***."""
    text = _APIKEY_RE.sub(r"\1***", str(text))
    if api_key:
        for variant in {api_key, quote(api_key, safe=""), quote(api_key)}:
            if variant:
                text = text.replace(variant, "***")
    return text


class _RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = scrub(record.getMessage())
            record.args = None
        except Exception:  # never break logging
            pass
        return True


for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).addFilter(_RedactFilter())
    logging.getLogger(_name).setLevel(logging.WARNING)

UNKNOWN_MESSAGE = (
    "Result unknown: the change may already have been carried out; check first "
    "(look in N-able RMM) and do not run it again before that."
)
NOT_RUN_MESSAGE = (
    "Not carried out: N-able RMM is rate limiting (HTTP 429). Nothing was changed. "
    "Retry later; it can be sent again."
)


def _get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True)
    return _http_client


def _get_write_client() -> httpx.AsyncClient:
    global _write_client
    if _write_client is None:
        _write_client = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False)
    return _write_client


# HTTP status_code -> (error code, retryable). status_code 0 means a network/
# connection-level failure (no response at all).
_STATUS_TO_CODE: dict[int, tuple[str, bool]] = {
    0: ("upstream_error", True),
    400: ("invalid_argument", False),
    401: ("unauthorized", False),
    403: ("unauthorized", False),
    404: ("not_found", False),
    422: ("invalid_argument", False),
    429: ("rate_limited", True),
}

# Fixed retryable default for each code in the SOP vocabulary, used when a
# NableError carries an explicit code_override instead of an HTTP status.
_CODE_RETRYABLE: dict[str, bool] = {
    "not_configured": False,
    "unauthorized": False,
    "not_found": False,
    "invalid_argument": False,
    "rate_limited": True,
    "upstream_error": True,
}

# N-able RMM's Data Extraction API frequently reports business-level failures
# as an <error> element inside an HTTP 200 XML body instead of an HTTP status
# code (e.g. a bad apikey or an unknown clientid still comes back 200 OK).
# N-able's own docs do not publish a fixed errorcode vocabulary for these
# embedded errors, so we classify them by keyword in the message text — this
# is a best-effort heuristic, not a documented contract.
_UNAUTHORIZED_HINTS = (
    "api key",
    "apikey",
    "not authoris",
    "not authoriz",
    "access denied",
    "permission",
)
_NOT_FOUND_HINTS = (
    "does not exist",
    "not exist",
    "not found",
    "no such",
    "unknown client",
    "unknown site",
    "unknown device",
)
_RATE_LIMIT_HINTS = ("rate limit", "too many requests", "throttle")


def _classify_http(status_code: int) -> tuple[str, bool]:
    if status_code in _STATUS_TO_CODE:
        return _STATUS_TO_CODE[status_code]
    if status_code >= 500:
        return "upstream_error", True
    return "invalid_argument", False


def _classify_embedded(message: str) -> tuple[str, bool]:
    lower = message.lower()
    if any(h in lower for h in _RATE_LIMIT_HINTS):
        return "rate_limited", True
    if any(h in lower for h in _UNAUTHORIZED_HINTS):
        return "unauthorized", False
    if any(h in lower for h in _NOT_FOUND_HINTS):
        return "not_found", False
    return "invalid_argument", False


class NableError(Exception):
    """Domain error for N-able RMM API failures.

    Covers three distinct failure shapes:
    - HTTP-level failures (``status_code`` set): connection errors
      (``status_code=0``), 4xx, 5xx.
    - Business-level failures embedded in an HTTP 200 XML ``<error>``
      element (``status_code`` is ``None``, classified from the message).
    - Cases with an unambiguous code known at raise time (``code_override``),
      e.g. malformed XML from the upstream service.
    """

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        xml_error_code: str | None = None,
        code_override: str | None = None,
        write: bool = False,
        outcome: str | None = None,
    ):
        message = scrub(message)
        self.message = message
        self.write = write
        # For a change: "unknown" (may have been carried out), "not_run" (429)
        # or "refused" (vendor's real reason). None for reads.
        self.outcome = outcome
        self.refused = outcome == "refused" if write else None
        self.status_code = status_code
        self.xml_error_code = xml_error_code
        self.code_override = code_override
        suffix = f" ({xml_error_code})" if xml_error_code else ""
        super().__init__(f"N-able RMM API error{suffix}: {message}")

    @property
    def _code(self) -> str:
        return self._classify()[0]

    @property
    def retryable(self) -> bool:
        return self._classify()[1]

    def _classify(self) -> tuple[str, bool]:
        if self.write:
            if self.outcome == "not_run":
                return "rate_limited", True
            if self.outcome == "unknown":
                return "upstream_error", False
            # refused: the vendor's real reason, never retryable
            if self.code_override is not None:
                return self.code_override, False
            if self.status_code:
                return _classify_http(self.status_code)[0], False
            return _classify_embedded(self.message)[0], False
        if self.code_override is not None:
            return self.code_override, _CODE_RETRYABLE[self.code_override]
        if self.status_code is not None:
            return _classify_http(self.status_code)
        return _classify_embedded(self.message)

    def is_retryable(self) -> bool:
        return self._classify()[1]

    def to_envelope(self) -> str:
        code, retryable = self._classify()
        return error_envelope(code, self.message, retryable)


def _elem_to_obj(elem: ET.Element) -> Any:
    """Recursively convert an XML element into a JSON-friendly dict/str.

    Repeated child tags (e.g. multiple <site> nodes under <items>) become a
    list. Leaf elements with no children collapse to their text content.
    """
    children = list(elem)
    if not children:
        text = (elem.text or "").strip()
        if elem.attrib:
            obj: dict[str, Any] = dict(elem.attrib)
            if text:
                obj["_text"] = text
            return obj
        return text

    obj = dict(elem.attrib)
    for child in children:
        value = _elem_to_obj(child)
        if child.tag in obj:
            existing = obj[child.tag]
            if isinstance(existing, list):
                existing.append(value)
            else:
                obj[child.tag] = [existing, value]
        else:
            obj[child.tag] = value
    return obj


class NableClient:
    """Async httpx client wrapping the N-able RMM (N-sight) query-param API.

    Every N-able RMM service call — reads and writes alike — is a GET request
    with the api key and all arguments passed as query parameters; the
    response is XML, which this client parses into a nested dict. Reuses the
    module-level connection pool (see _get_http_client) across every call
    made through this instance, rather than opening a new connection per
    request.
    """

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL):
        self._api_key = api_key
        self._base_url = self._normalize_base_url(base_url)

    @staticmethod
    def _normalize_base_url(base_url: str) -> str:
        base_url = base_url.strip().rstrip("/")
        # The "URL" field on the app.mspbots.ai integration form is freeform
        # text — real tenant configs may omit the scheme (e.g. "www.systemmonitor.us").
        if not base_url.startswith(("http://", "https://")):
            base_url = f"https://{base_url}"
        return base_url

    def _unknown(self, detail: str) -> NableError:
        return NableError(
            f"{UNKNOWN_MESSAGE} ({scrub(detail, self._api_key)})",
            status_code=0,
            write=True,
            outcome="unknown",
        )

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        side_effect: bool = False,
        **_kw: Any,
    ) -> Any:
        """Generic entry used by generated tools: "/api/<service>" -> service=<service>."""
        service = path.split("?", 1)[0].strip("/")
        if service.startswith("api/"):
            service = service[4:]
        return await self.call(service, params, side_effect=side_effect)

    async def _call_once(self, service: str, query: dict[str, Any]) -> Any:
        """A change: sent exactly once, no retry, no redirect following."""
        target = f"{self._base_url}/api/"
        try:
            resp = await _get_write_client().get(target, params=query)
        except httpx.RequestError as e:
            raise self._unknown(type(e).__name__) from None
        except Exception as e:  # anything else that stops the call leaves the outcome open
            raise self._unknown(type(e).__name__) from None

        status = resp.status_code
        if status == 429:
            raise NableError(NOT_RUN_MESSAGE, status_code=429, write=True, outcome="not_run")
        if 400 <= status < 500 and status != 408:
            body = scrub(resp.text[:300], self._api_key)
            raise NableError(
                f"HTTP {status}: {body}", status_code=status, write=True, outcome="refused"
            )
        if status != 200 and not (200 <= status < 300):
            raise self._unknown(f"HTTP {status}")
        if not resp.text.strip():
            raise self._unknown("empty response")
        try:
            root = ET.fromstring(resp.text)
        except ET.ParseError:
            raise self._unknown("response was not valid XML") from None
        error = root.find("error")
        if error is not None:
            message = scrub(error.findtext("message") or "Unknown error", self._api_key)
            raise NableError(
                message,
                xml_error_code=error.findtext("errorcode"),
                write=True,
                outcome="refused",
            )
        status_attr = (root.attrib.get("status") or "").strip().upper()
        if status_attr != "OK":
            # only an explicit OK confirms a change; FAIL without detail, a missing status or an
            # unexpected page leaves the outcome open
            raise self._unknown("response did not confirm the change")
        return _elem_to_obj(root)

    async def call(
        self, service: str, params: dict | None = None, *, side_effect: bool = False
    ) -> Any:
        query: dict[str, Any] = {"apikey": self._api_key, "service": service}
        for key, value in (params or {}).items():
            if value is not None:
                query[key] = value

        if side_effect:
            return await self._call_once(service, query)

        target = f"{self._base_url}/api/"
        client = _get_http_client()

        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                resp = await client.get(target, params=query)
            except httpx.RequestError as e:
                last_exc = e
                if attempt < _MAX_RETRIES:
                    await asyncio.sleep(min(2**attempt, _MAX_BACKOFF_SECONDS))
                    continue
                raise NableError(
                    f"Could not reach {target!r}: {scrub(str(e), self._api_key)}", status_code=0
                ) from None

            if resp.status_code in _RETRYABLE_HTTP_STATUS and attempt < _MAX_RETRIES:
                await asyncio.sleep(self._retry_delay(resp, attempt))
                continue

            if resp.status_code >= 400:
                raise NableError(
                    f"HTTP {resp.status_code}: {scrub(resp.text[:300], self._api_key)}",
                    status_code=resp.status_code,
                )

            try:
                return self._parse(resp.text)
            except NableError as e:
                if e.is_retryable() and attempt < _MAX_RETRIES:
                    await asyncio.sleep(min(2**attempt, _MAX_BACKOFF_SECONDS))
                    continue
                raise

        # Unreachable in practice (loop always returns or raises above), but
        # keeps type checkers happy and guards against future edits.
        if last_exc:
            raise NableError(scrub(str(last_exc), self._api_key), status_code=0) from None
        raise NableError("request failed with no response", status_code=0)

    def _retry_delay(self, resp: httpx.Response, attempt: int) -> float:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return min(float(retry_after), _MAX_BACKOFF_SECONDS)
            except ValueError:
                pass
        return min(2**attempt, _MAX_BACKOFF_SECONDS)

    def _parse(self, xml_text: str) -> Any:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as e:
            raise NableError(
                f"Malformed XML response: {scrub(str(e), self._api_key)}", code_override="upstream_error"
            ) from None

        error = root.find("error")
        if error is not None:
            message = scrub(error.findtext("message") or "Unknown error", self._api_key)
            code = error.findtext("errorcode")
            raise NableError(message, xml_error_code=code)

        status = root.attrib.get("status")
        if status and status.upper() == "FAIL":
            raise NableError(
                "Request failed with no error detail in response", code_override="invalid_argument"
            )

        return _elem_to_obj(root)
