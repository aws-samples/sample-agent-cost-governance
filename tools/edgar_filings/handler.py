"""SEC EDGAR recent filings: form type, filing date and the primary-document URL.

``market_data`` opens the first ``primaryDocUrl`` with the Browser, so the URL this tool
returns is the one input to the Browser step — which is why it is assembled here from the
accession number rather than taken from the document, where it does not exist.

The bounds below are the ones ``infra/tool-schemas/edgar_filings.json`` declares.

    event:  {"ticker": "AAPL", "forms": ["10-K", "10-Q"], "limit": 5}
    answer: {"statusCode": 200, "body": {"cik": ..., "filings": [...]}}
"""

import re

try:  # Inside the Lambda zip, where deploy/artifacts.py places the shared layer at shared/.
    from shared import edgar
except ImportError:  # In the repository, where the same file is tools/shared/edgar.py.
    from tools.shared import edgar

INPUT_BOUNDS = {"ticker": (1, 6), "forms": (1, 10), "limit": (1, 50)}
REQUIRED_FIELDS = ("ticker",)

DEFAULT_FORMS = ("10-K", "10-Q", "8-K")
DEFAULT_LIMIT = 5

# A form type's shape, not a closed list of form types. The schema declares a count bound
# and gives examples, so rejecting anything outside a hand-written set here would refuse
# input the schema told the agent was valid — and SEC publishes well over a hundred forms.
FORM_SHAPE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z./\- ]{0,19}$")


def handler(event, _context=None):
    try:
        body = edgar.parse_event(event)
        ticker = edgar.ticker_field(body, INPUT_BOUNDS["ticker"])
        forms = _forms(body)
        limit = edgar.integer_field(body, "limit", INPUT_BOUNDS["limit"], DEFAULT_LIMIT)
        user_agent = edgar.required_user_agent()
        cik = edgar.cik_for(ticker, user_agent=user_agent)
        document = edgar.submissions(cik, user_agent=user_agent)
        return edgar.ok({
            "ticker": ticker,
            "cik": cik,
            "forms": list(forms),
            "filings": _recent_filings(document, cik, forms, limit),
        })
    except edgar.ToolError as exc:
        return exc.as_response()


def _forms(body: dict) -> tuple:
    forms = edgar.list_field(body, "forms", INPUT_BOUNDS["forms"], DEFAULT_FORMS)
    for form in forms:
        if not FORM_SHAPE.match(form):
            raise edgar.ToolError(
                400,
                f"{form!r} is not shaped like an SEC form type (for example 10-K or 8-K).",
                field="forms",
            )
    return tuple(form.upper() for form in forms)


def _recent_filings(document: dict, cik: str, forms: tuple, limit: int) -> list:
    """The most recent filings of the requested types, newest first as EDGAR orders them."""
    recent = ((document.get("filings") or {}).get("recent") or {})
    columns = ("form", "accessionNumber", "primaryDocument", "filingDate")
    if not all(column in recent for column in columns):
        raise edgar.ToolError(
            502,
            "the submissions document carries no filings.recent index, so no filing URL "
            "can be assembled.",
            missing=[column for column in columns if column not in recent],
        )
    found = []
    for form, accession, primary_document, filing_date in zip(*(recent[c] for c in columns)):
        if form.upper() not in forms:
            continue
        found.append({
            "form": form,
            "filingDate": filing_date,
            "primaryDocUrl": edgar.FILING_DOCUMENT_URL.format(
                cik=int(cik), accession=accession.replace("-", ""),
                document=primary_document),
        })
        if len(found) >= limit:
            break
    return found
