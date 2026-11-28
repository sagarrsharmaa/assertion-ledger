"""REST API (FastAPI) with API-key auth ON by default (ADR-020).

    pip install "assertion-ledger[rest]"
    export ASSERTION_LEDGER_API_KEY=...            # required: no key, no server
    assertion-ledger --db sqlite:///ledger.db serve --port 8000

Every /v1 route needs the header `X-API-Key`. Graphiti's reference servers ship without
auth; this one refuses to start without a key unless you pass allow_no_auth=True
(tests, or a private network you control).
"""

import hmac
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field, JsonValue

from assertion_ledger.errors import LedgerError
from assertion_ledger.ledger import Ledger
from assertion_ledger.server import tools


class ProposalIn(BaseModel):
    subject: str
    predicate: str
    value: JsonValue
    evidence: str = Field(min_length=1, description="the exact text that supports the value")
    source_ref: str | None = None
    proposed_by: str = "rest-client"


def create_app(ledger: Ledger, *, api_key: str | None, allow_no_auth: bool = False) -> FastAPI:
    if not api_key and not allow_no_auth:
        raise LedgerError("set ASSERTION_LEDGER_API_KEY: the REST server won't run without auth")

    from assertion_ledger import __version__

    app = FastAPI(title="assertion-ledger", version=__version__)

    def require_key(x_api_key: str | None = Header(default=None)) -> None:
        if not api_key:
            return
        if not x_api_key or not hmac.compare_digest(x_api_key.encode(), api_key.encode()):
            raise HTTPException(status_code=401, detail="missing or invalid X-API-Key")

    @app.exception_handler(LedgerError)
    @app.exception_handler(ValueError)  # e.g. as_of=yesterday (not an ISO date)
    def _bad_request(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.get("/healthz")
    def healthz() -> dict[str, bool]:
        return {"ok": True}

    v1 = APIRouter(prefix="/v1", dependencies=[Depends(require_key)])

    @v1.get("/resolve")
    def resolve(
        subject: str, predicate: str, as_of: str | None = None, known_at: str | None = None
    ) -> dict[str, Any]:
        return tools.resolve_fact(
            ledger, subject, predicate, as_of=as_of, known_at=known_at, caller="rest"
        )

    @v1.get("/explain", response_class=PlainTextResponse)
    def explain(subject: str, predicate: str, as_of: str | None = None) -> str:
        return tools.explain_fact(ledger, subject, predicate, as_of=as_of)

    @v1.get("/history")
    def history(subject: str, predicate: str) -> list[dict[str, Any]]:
        return tools.fact_history(ledger, subject, predicate)

    @v1.get("/facts")
    def facts(subject: str) -> dict[str, Any]:
        return tools.list_facts(ledger, subject)

    @v1.get("/conflicts")
    def conflicts(subject: str | None = None) -> list[dict[str, Any]]:
        return tools.list_conflicts(ledger, subject)

    @v1.get("/proposals")
    def proposals() -> list[dict[str, Any]]:
        return tools.list_proposals(ledger)

    @v1.post("/proposals", status_code=201)
    def propose(body: ProposalIn) -> dict[str, Any]:
        return tools.propose_assertion(
            ledger,
            body.subject,
            body.predicate,
            body.value,
            body.evidence,
            proposed_by=body.proposed_by,
            source_ref=body.source_ref,
        )

    app.include_router(v1)
    return app
