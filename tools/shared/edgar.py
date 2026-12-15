"""SEC EDGAR and upstream HTTP access, owned once for all three Lambda tools.

The three handlers are thin: they validate their input against the bounds their MCP schema
in ``infra/tool-schemas/`` declares, call one or two functions in here, and shape the
answer. Everything that is easy to get wrong lives here instead, in one copy:

* **User-Agent enforcement, fail closed.** SEC's fair-access policy requires a descriptive
  contact in ``User-Agent``. ``EDGAR_USER_AGENT`` must be set, must contain ``@``, and must
  not look like a placeholder — because a published repository whose default is
  ``you@example.com`` means every reader hits SEC with the same contact, which is a fast
  route to being blocked and an impolite one. Unset or placeholder raises **before** any
  request is built (AC-16).
* **A 10 requests/second ceiling**, which is the rate SEC publishes for automated access.
  ``peers`` is the heaviest caller here: one ticker-map read, one submissions read, one SIC
  listing and then one submissions read per candidate, so it is the tool that can approach
  the ceiling inside a single invocation.
* **Retry on the two shapes a rate limit arrives in.** SEC answers an over-rate client with
  ``429`` *and* with ``403`` carrying a rate-limit body, so a classifier that looks only at
  the status code retries half the cases and fails the rest as authorization errors.
* **The ticker map, cached for the life of the Lambda container.** It is a multi-megabyte
  document and all three tools need it.

The HTTP call itself goes through one seam, the module-level ``TRANSPORT`` callable, which
is what lets the whole layer be tested against recorded fixtures with no network
(the handlers' own validation).
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

# --------------------------------------------------------------------------------------
# Upstream addresses
# --------------------------------------------------------------------------------------

TICKER_MAP_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
COMPANY_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
COMPANY_CONCEPT_URL = (
    "https://data.sec.gov/api/xbrl/companyconcept/CIK{cik}/us-gaap/{concept}.json"
)
# The company browse endpoint, asked for atom so the answer is parseable. Its long-term
# availability is not guaranteed, which is why an empty peer list is a first-class outcome
# rather than an error.
SIC_BROWSE_URL = (
    "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&SIC={sic}"
    "&type=10-K&dateb=&owner=include&count=100&output=atom"
)
FILING_DOCUMENT_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/{document}"

JSON_ACCEPT = "application/json"
CSV_ACCEPT = "text/csv"

TIMEOUT_SECONDS = 25
MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = (1.0, 2.0)

# --------------------------------------------------------------------------------------
# User-Agent
# --------------------------------------------------------------------------------------

USER_AGENT_ENV = "EDGAR_USER_AGENT"
USER_AGENT_FORMAT = "<project or company name> <contact email>"

# A value containing any of these is a placeholder rather than a contact. ``<`` catches the
# format string itself being pasted in; ``example.com`` and ``example.org`` catch the
# documentation address; ``you@`` catches the one this repository used to default to.
USER_AGENT_PLACEHOLDERS = ("example.com", "example.org", "<", "you@")


class ToolError(Exception):
    """A tool-level failure that already knows which HTTP status it answers with.

    Every handler turns one of these into its response, so the status and the operator-
    facing wording are decided where the failure is detected rather than restated in four
    handlers.
    """

    def __init__(self, status: int, message: str, **detail):
        super().__init__(message)
        self.status = status
        self.message = message
        self.detail = detail

    def as_response(self) -> dict:
        return {"statusCode": self.status, "body": {"error": self.message, **self.detail}}


def required_user_agent(environ=None) -> str:
    """The ``User-Agent`` SEC requires, or a ``ToolError`` before any request is built."""
    value = (environ if environ is not None else os.environ).get(USER_AGENT_ENV, "").strip()
    if not value:
        raise ToolError(
            400,
            f"{USER_AGENT_ENV} is not set, so no request was made to SEC. SEC's "
            "fair-access policy requires a descriptive User-Agent naming a contact.",
            required_format=USER_AGENT_FORMAT,
            variable=USER_AGENT_ENV,
        )
    lowered = value.lower()
    if "@" not in value or any(marker in lowered for marker in USER_AGENT_PLACEHOLDERS):
        raise ToolError(
            400,
            f"{USER_AGENT_ENV}={value!r} looks like a placeholder, so no request was made "
            "to SEC. Set it to your own project name and contact email.",
            required_format=USER_AGENT_FORMAT,
            variable=USER_AGENT_ENV,
        )
    return value


# --------------------------------------------------------------------------------------
# Rate limiting
# --------------------------------------------------------------------------------------

REQUESTS_PER_SECOND = 10.0


class RateLimiter:
    """A token bucket at SEC's published ceiling, shared by every call this layer makes.

    The clock and the sleep are parameters so the limiter is testable without spending the
    wall-clock time it exists to spend.
    """

    def __init__(self, rate: float = REQUESTS_PER_SECOND, clock=time.monotonic,
                 sleep=time.sleep):
        self.rate = rate
        self.capacity = rate
        self._tokens = rate
        self._clock = clock
        self._sleep = sleep
        self._last = clock()

    def acquire(self) -> float:
        """Take one token, waiting if the bucket is empty. Returns the seconds waited."""
        now = self._clock()
        self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate)
        self._last = now
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return 0.0
        wait = (1.0 - self._tokens) / self.rate
        self._sleep(wait)
        self._last = self._clock()
        self._tokens = 0.0
        return wait


LIMITER = RateLimiter()


# --------------------------------------------------------------------------------------
# The transport seam
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Response:
    """One upstream answer, reduced to what the retry classifier and the callers read."""

    status: int
    body: str
    url: str


def urllib_transport(url: str, headers: dict, timeout: int) -> Response:
    """The real HTTP call. The only place in this layer that touches the network."""
    if urllib.parse.urlsplit(url).scheme != "https":
        raise ToolError(400, f"Refusing to fetch a non-https URL: {url}", url=url)
    request = urllib.request.Request(url, headers=headers)
    try:
        # Scheme is pinned to https above, so file: and custom schemes cannot reach urlopen.
        with urllib.request.urlopen(request, timeout=timeout) as answer:  # nosec B310
            return Response(answer.status, answer.read().decode("utf-8", "replace"), url)
    except urllib.error.HTTPError as exc:
        # An error status is data here, not an exception: the classifier decides whether a
        # 403 is an authorization failure or a rate limit, and it needs the body to tell.
        return Response(exc.code, exc.read().decode("utf-8", "replace"), url)
    except urllib.error.URLError as exc:
        raise ToolError(504, f"{url} did not answer within {timeout}s: {exc.reason}",
                        url=url) from exc
    except TimeoutError as exc:
        raise ToolError(504, f"{url} did not answer within {timeout}s.", url=url) from exc


TRANSPORT = urllib_transport

# --------------------------------------------------------------------------------------
# Retry classification
# --------------------------------------------------------------------------------------

RATE_LIMIT_STATUSES = (429,)

# SEC returns 403 with one of these in the body when a client exceeds the fair-access rate,
# which is indistinguishable from an authorization failure by status alone.
RATE_LIMIT_BODY_MARKERS = (
    "request rate",
    "undeclared automated tool",
    "exceeded the sec's traffic limit",
    "too many requests",
    "rate limit",
)


def is_rate_limited(status: int, body: str) -> bool:
    """True for ``429`` and for a ``403`` whose body says the rate was the problem."""
    if status in RATE_LIMIT_STATUSES:
        return True
    if status != 403:
        return False
    lowered = (body or "").lower()
    return any(marker in lowered for marker in RATE_LIMIT_BODY_MARKERS)


def is_retryable(status: int, body: str) -> bool:
    return is_rate_limited(status, body) or 500 <= status < 600


# --------------------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------------------


def fetch(url: str, *, user_agent: str, accept: str = JSON_ACCEPT,
          timeout: int = TIMEOUT_SECONDS, attempts: int = MAX_ATTEMPTS,
          transport=None, limiter=None, sleep=None) -> str:
    """One upstream document as text, rate limited and retried.

    Retries a rate limit and a ``5xx`` up to ``attempts`` times, then answers with the
    status the error table specifies: ``503`` with a ``retry_after`` for a rate limit,
    ``502`` naming the upstream for anything else.
    """
    call = transport or TRANSPORT
    bucket = limiter if limiter is not None else LIMITER
    wait = sleep or time.sleep
    headers = {"User-Agent": user_agent, "Accept": accept}
    last = None
    for attempt in range(attempts):
        if bucket is not None:
            bucket.acquire()
        last = call(url, dict(headers), timeout)
        if 200 <= last.status < 300:
            return last.body
        if attempt + 1 < attempts and is_retryable(last.status, last.body):
            wait(RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)])
            continue
        break
    if is_rate_limited(last.status, last.body):
        raise ToolError(
            503,
            f"{url} rate-limited this client after {attempts} attempts. SEC publishes a "
            f"{REQUESTS_PER_SECOND:.0f} requests/second ceiling for automated access.",
            retry_after=int(sum(RETRY_BACKOFF_SECONDS)),
            upstream_status=last.status,
            url=url,
        )
    raise ToolError(
        502,
        f"{url} answered {last.status} after {attempts} attempt(s).",
        upstream_status=last.status,
        upstream_excerpt=(last.body or "")[:200],
        url=url,
    )


def fetch_json(url: str, *, user_agent: str = "", **kwargs) -> dict:
    """``fetch`` plus a parse, where a malformed document is a ``502`` and not a traceback."""
    text = fetch(url, user_agent=user_agent or required_user_agent(), **kwargs)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ToolError(
            502,
            f"{url} did not return parseable JSON: {exc}",
            upstream_excerpt=text[:200],
            url=url,
        ) from None


# --------------------------------------------------------------------------------------
# Input validation — the same bounds each tool's MCP schema declares
# --------------------------------------------------------------------------------------

TICKER_CHARACTERS = re.compile(r"^[A-Za-z.\-]+$")


def parse_event(event) -> dict:
    """The invocation body as a mapping, whatever the caller wrapped it in."""
    if isinstance(event, dict):
        return event
    if isinstance(event, (str, bytes)):
        try:
            parsed = json.loads(event)
        except ValueError as exc:
            raise ToolError(400, f"the event is not a JSON object: {exc}") from None
        if isinstance(parsed, dict):
            return parsed
    raise ToolError(400, "the event must be a JSON object with at least a ticker.")


def ticker_field(body: dict, bounds: tuple) -> str:
    """``ticker``: required, length within bounds, ``[A-Za-z.-]`` only, upper-cased."""
    value = str(body.get("ticker") or "").strip()
    low, high = bounds
    if not value:
        raise ToolError(400, "ticker is required.", field="ticker")
    if not low <= len(value) <= high:
        raise ToolError(
            400,
            f"ticker must be {low}..{high} characters; {value!r} is {len(value)}.",
            field="ticker",
        )
    if not TICKER_CHARACTERS.match(value):
        raise ToolError(
            400,
            f"ticker {value!r} contains characters no exchange symbol uses; allowed: "
            "letters, '.' and '-'.",
            field="ticker",
        )
    return value.upper()


def text_field(body: dict, name: str, bounds: tuple, default: str = "") -> str:
    """An optional string whose length must sit within its declared bounds."""
    raw = body.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    value = str(raw).strip()
    low, high = bounds
    if not low <= len(value) <= high:
        raise ToolError(
            400, f"{name} must be {low}..{high} characters; it is {len(value)}.", field=name
        )
    return value


def integer_field(body: dict, name: str, bounds: tuple, default: int) -> int:
    """An optional integer whose VALUE must sit within its declared bounds."""
    raw = body.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ToolError(400, f"{name} must be an integer; got {raw!r}.", field=name) from None
    low, high = bounds
    if not low <= value <= high:
        raise ToolError(400, f"{name} must be {low}..{high}; got {value}.", field=name)
    return value


def list_field(body: dict, name: str, bounds: tuple, default: tuple) -> tuple:
    """An optional list whose ENTRY COUNT must sit within its declared bounds."""
    raw = body.get(name)
    if raw is None or raw == []:
        return tuple(default)
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise ToolError(400, f"{name} must be a list of strings.", field=name)
    entries = tuple(str(entry).strip() for entry in raw if str(entry).strip())
    low, high = bounds
    if not low <= len(entries) <= high:
        raise ToolError(
            400, f"{name} must have {low}..{high} entries; it has {len(entries)}.", field=name
        )
    return entries


# --------------------------------------------------------------------------------------
# The ticker map, cached for the life of the container
# --------------------------------------------------------------------------------------

_TICKER_MAP: dict = {}
_CIK_TO_TICKER: dict = {}


def reset_cache() -> None:
    """Forget the cached ticker map. Called by tests; never by a handler."""
    _TICKER_MAP.clear()
    _CIK_TO_TICKER.clear()


def ticker_map(*, user_agent: str = "", **kwargs) -> dict:
    """``{TICKER: {"cik": "0000320193", "title": ...}}``, fetched at most once per container."""
    if _TICKER_MAP:
        return _TICKER_MAP
    document = fetch_json(TICKER_MAP_URL, user_agent=user_agent, **kwargs)
    rows = document.values() if isinstance(document, dict) else document
    for row in rows:
        symbol = str(row.get("ticker") or "").upper()
        if not symbol:
            continue
        cik = str(row.get("cik_str") or row.get("cik") or "").zfill(10)
        _TICKER_MAP[symbol] = {"cik": cik, "title": row.get("title") or ""}
        _CIK_TO_TICKER.setdefault(cik, symbol)
    return _TICKER_MAP


def cik_for(ticker: str, *, user_agent: str = "", **kwargs) -> str:
    """The zero-padded CIK for a ticker, or a ``404`` naming the map it looked in."""
    mapping = ticker_map(user_agent=user_agent, **kwargs)
    entry = mapping.get(ticker.upper())
    if not entry:
        raise ToolError(
            404,
            f"{ticker.upper()} is not in SEC's ticker map, so it has no CIK and no filings "
            "to read.",
            ticker=ticker.upper(),
            ticker_map=TICKER_MAP_URL,
        )
    return entry["cik"]


def ticker_for_cik(cik: str) -> str:
    """The ticker a CIK maps back to, or ``""`` for a filer with no listed symbol."""
    return _CIK_TO_TICKER.get(str(cik).zfill(10), "")


def submissions(cik: str, *, user_agent: str = "", **kwargs) -> dict:
    """One filer's submissions document, which carries both its SIC and its filing index."""
    return fetch_json(SUBMISSIONS_URL.format(cik=str(cik).zfill(10)),
                      user_agent=user_agent, **kwargs)


# --------------------------------------------------------------------------------------
# Peers, derived from the SIC code SEC publishes for the filer
# --------------------------------------------------------------------------------------

PEER_SOURCE_SIC = "edgar_sic_peer_group"
PEER_SOURCE_NONE = "none"

PEER_NOTE = (
    "Peers are same-SIC filers from EDGAR, ordered as EDGAR returns them. This is not a "
    "market-cap or business-similarity ranking."
)

# Both forms the browse endpoint has used for a filer's CIK, so the parse does not depend on
# which one a given response carries.
CIK_IN_LISTING = re.compile(r"CIK=(\d{1,10})|<cik>(\d{1,10})</cik>", re.IGNORECASE)


def ciks_in_sic_listing(text: str) -> list:
    """Every CIK a SIC listing names, zero-padded, in the order EDGAR returned them."""
    found = []
    for match in CIK_IN_LISTING.finditer(text or ""):
        cik = (match.group(1) or match.group(2)).zfill(10)
        if cik not in found:
            found.append(cik)
    return found


def derive_peers(ticker: str, limit: int, *, user_agent: str = "", **kwargs) -> dict:
    """The peer set for a ticker, with the provenance of every answer it can give.

    An empty peer list is a first-class outcome: the SIC listing can fail or return nothing,
    and a substituted guess would be worse than an honest empty answer. So the failure path
    reports ``source: "none"`` and the reason, and never a curated fallback.
    """
    contact = user_agent or required_user_agent()
    cik = cik_for(ticker, user_agent=contact, **kwargs)
    profile = submissions(cik, user_agent=contact, **kwargs)
    sic = str(profile.get("sic") or "").strip()
    answer = {
        "ticker": ticker.upper(),
        "cik": cik,
        "sic": sic,
        "sicDescription": profile.get("sicDescription") or "",
        "peers": [],
        "source": PEER_SOURCE_NONE,
    }
    if not sic:
        answer["reason"] = (
            f"SEC publishes no SIC code for CIK {cik}, so no same-industry peer group can "
            "be derived."
        )
        return answer
    try:
        listing = fetch(SIC_BROWSE_URL.format(sic=sic), user_agent=contact,
                        accept=JSON_ACCEPT, **kwargs)
    except ToolError as exc:
        answer["reason"] = f"the EDGAR SIC listing for {sic} failed: {exc.message}"
        return answer

    peers = []
    for candidate in ciks_in_sic_listing(listing):
        if candidate == cik:
            continue
        symbol = ticker_for_cik(candidate)
        if not symbol:
            # A private filer or a fund: in EDGAR by CIK, but with no exchange ticker, so
            # it is not a peer anyone can look up.
            continue
        if symbol not in peers:
            peers.append(symbol)
        if len(peers) >= limit:
            break
    if not peers:
        answer["reason"] = (
            f"the EDGAR SIC listing for {sic} returned no other filer with a listed ticker."
        )
        return answer
    answer["peers"] = peers
    answer["source"] = PEER_SOURCE_SIC
    answer["note"] = PEER_NOTE
    return answer


# --------------------------------------------------------------------------------------
# Response shaping
# --------------------------------------------------------------------------------------


def ok(body: dict) -> dict:
    return {"statusCode": 200, "body": body}
