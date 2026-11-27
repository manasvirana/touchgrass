"""A stand-in for an outside payment provider such as Razorpay or Stripe.

It writes no application logs: with a real provider, we could not read its logs.
"""

import os
import secrets
from typing import Annotated
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field, StringConstraints


class ChargeRequest(BaseModel):
    amount_cents: int = Field(gt=0)


class ApiKeyUpdate(BaseModel):
    api_key: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def create_app(api_key: str | None = None) -> FastAPI:
    """Build the provider. Run it with `uvicorn payment_provider.main:create_app --factory`."""
    accepted_key = (api_key or os.environ.get("PAYMENT_API_KEY", "")).strip()
    if not accepted_key:
        raise ValueError("PAYMENT_API_KEY is required")

    app = FastAPI(title="payment-provider")
    app.state.api_key = accepted_key

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/charges")
    async def charge(
        request: ChargeRequest, authorization: Annotated[str, Header()] = ""
    ) -> dict[str, str]:
        expected = f"Bearer {app.state.api_key}"
        # compare_digest takes equally long however wrong the key is, so timing
        # does not help anyone guess it.
        if not secrets.compare_digest(authorization.encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="invalid or expired API key")
        return {"payment_id": f"pay_{uuid4().hex[:16]}", "status": "approved"}

    # Our control switch, not part of a real provider's API. Only expose this
    # service on a private network or on 127.0.0.1.
    @app.put("/admin/api-key", status_code=204)
    async def replace_api_key(update: ApiKeyUpdate) -> None:
        app.state.api_key = update.api_key

    return app
