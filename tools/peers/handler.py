"""A peer set derived from the SIC industry code SEC publishes for the filer.

There is no curated map here, and that is the point. A published reference implementation
whose "peers" tool is a hardcoded dictionary of five tickers is the detail a reader notices
and distrusts, especially next to three siblings that make real calls. So the peer set is
derived — ticker to CIK, CIK to SIC, SIC to other filers, back to tickers — and every
answer carries its provenance:

* ``source: "edgar_sic_peer_group"`` with a ``note`` saying same-SIC ordering is a weak
  peer signal, so nobody mistakes it for a business-similarity ranking;
* ``source: "none"`` with a ``reason`` when the listing fails or names no other listed
  filer. An empty peer list is a valid answer, and the agent's prompt lets a caller pass
  explicit peers when it is not good enough.

The bounds below are the ones ``infra/tool-schemas/peers.json`` declares.

    event:  {"ticker": "AAPL", "limit": 4}
    answer: {"statusCode": 200, "body": {"peers": [...], "source": ..., "note": ...}}
"""

try:  # Inside the Lambda zip, where deploy/artifacts.py places the shared layer at shared/.
    from shared import edgar
except ImportError:  # In the repository, where the same file is tools/shared/edgar.py.
    from tools.shared import edgar

INPUT_BOUNDS = {"ticker": (1, 6), "limit": (1, 20)}
REQUIRED_FIELDS = ("ticker",)

DEFAULT_LIMIT = 4


def handler(event, _context=None):
    try:
        body = edgar.parse_event(event)
        ticker = edgar.ticker_field(body, INPUT_BOUNDS["ticker"])
        limit = edgar.integer_field(body, "limit", INPUT_BOUNDS["limit"], DEFAULT_LIMIT)
        user_agent = edgar.required_user_agent()
        return edgar.ok(edgar.derive_peers(ticker, limit, user_agent=user_agent))
    except edgar.ToolError as exc:
        return exc.as_response()
