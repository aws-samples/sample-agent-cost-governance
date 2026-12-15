"""SEC EDGAR XBRL facts: what a filer reports, and one concept's reported series.

With no ``concept`` the tool answers with the entity name and the concepts this filer
reports, so the agent can choose one without guessing. With a ``concept`` it answers with
that concept's series as EDGAR publishes it.

The bounds below are the ones ``infra/tool-schemas/edgar_facts.json`` declares, and the two
have to agree — the schema is what the Gateway publishes to the agent, so a handler
enforcing anything else would reject input the agent was told was valid.

    event:  {"ticker": "AAPL", "concept": "Revenues"}
    answer: {"statusCode": 200, "body": {...}}
"""

try:  # Inside the Lambda zip, where deploy/artifacts.py places the shared layer at shared/.
    from shared import edgar
except ImportError:  # In the repository, where the same file is tools/shared/edgar.py.
    from tools.shared import edgar

# {property: (low, high)} — a string property's LENGTH, an integer property's VALUE, a list
# property's ENTRY COUNT. Keep in step with infra/tool-schemas/edgar_facts.json.
INPUT_BOUNDS = {"ticker": (1, 6), "concept": (1, 64)}
REQUIRED_FIELDS = ("ticker",)

# How many concept names the no-concept answer lists. The agent's context is the scarce
# resource here, not EDGAR's bandwidth.
CONCEPT_LIST_LIMIT = 100


def handler(event, _context=None):
    """One invocation. Every failure is a status and a message, never a traceback."""
    try:
        body = edgar.parse_event(event)
        ticker = edgar.ticker_field(body, INPUT_BOUNDS["ticker"])
        concept = edgar.text_field(body, "concept", INPUT_BOUNDS["concept"])
        user_agent = edgar.required_user_agent()
        cik = edgar.cik_for(ticker, user_agent=user_agent)
        if concept:
            return edgar.ok(_concept_series(cik, ticker, concept, user_agent))
        return edgar.ok(_available_concepts(cik, ticker, user_agent))
    except edgar.ToolError as exc:
        return exc.as_response()


def _concept_series(cik: str, ticker: str, concept: str, user_agent: str) -> dict:
    url = edgar.COMPANY_CONCEPT_URL.format(cik=cik, concept=concept)
    document = edgar.fetch_json(url, user_agent=user_agent)
    return {
        "ticker": ticker,
        "cik": cik,
        "concept": concept,
        "entityName": document.get("entityName", ""),
        "units": document.get("units", {}),
        "source": url,
    }


def _available_concepts(cik: str, ticker: str, user_agent: str) -> dict:
    url = edgar.COMPANY_FACTS_URL.format(cik=cik)
    document = edgar.fetch_json(url, user_agent=user_agent)
    us_gaap = (document.get("facts") or {}).get("us-gaap") or {}
    concepts = sorted(us_gaap)
    return {
        "ticker": ticker,
        "cik": cik,
        "entityName": document.get("entityName", ""),
        "available_concepts": concepts[:CONCEPT_LIST_LIMIT],
        "concepts_reported": len(concepts),
        "source": url,
    }
