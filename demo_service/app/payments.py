"""Client for the external payment provider."""

import asyncio

import httpx
from pydantic import BaseModel, Field, ValidationError

from app.config import Settings
from app.metrics import track_dependency


class PaymentError(Exception):
    """Base class for every payment failure."""


class PaymentTimeout(PaymentError):
    """The provider did not answer in time."""


class PaymentUnavailable(PaymentError):
    """The provider could not be reached, or it failed with a server error."""


class PaymentAuthError(PaymentError):
    """The provider rejected our API key."""


class PaymentRejected(PaymentError):
    """The provider refused this charge."""


class PaymentBadResponse(PaymentError):
    """The provider answered in a way we do not understand."""


class _ChargeResponse(BaseModel):
    payment_id: str = Field(min_length=1)


class PaymentClient:
    def __init__(
        self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        """`transport` lets tests replace the network with a fake provider."""
        self._timeout = settings.payment_timeout_seconds
        api_key = settings.payment_api_key.get_secret_value().strip()
        self._client = httpx.AsyncClient(
            base_url=str(settings.payment_url),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=self._timeout,
            # Service-to-service traffic: ignore HTTP_PROXY variables on the machine.
            trust_env=False,
            transport=transport,
        )

    async def charge(self, amount_cents: int) -> str:
        """Make one charge and return its payment ID.

        Never retried: after a timeout the charge may already have gone through,
        so trying again could take the money twice.
        """
        with track_dependency("payments"):
            response = await self._post_charge(amount_cents)
            return _read_payment_id(response)

    async def close(self) -> None:
        await self._client.aclose()

    async def _post_charge(self, amount_cents: int) -> httpx.Response:
        try:
            # httpx limits each network step separately. This limits the whole call.
            async with asyncio.timeout(self._timeout):
                return await self._client.post("/charges", json={"amount_cents": amount_cents})
        except (httpx.TimeoutException, TimeoutError) as error:
            raise PaymentTimeout(
                f"payment provider did not answer within {self._timeout}s"
            ) from error
        except httpx.LocalProtocolError:
            # The library's message can quote request headers, which hold the API key.
            raise PaymentError("payment request could not be sent: invalid request") from None
        except httpx.HTTPError as error:
            raise PaymentUnavailable(
                f"could not reach the payment provider: {type(error).__name__} {error}"
            ) from error


def _read_payment_id(response: httpx.Response) -> str:
    status = response.status_code
    if status in (401, 403):
        raise PaymentAuthError(f"payment provider rejected the API key (HTTP {status})")
    if status >= 500:
        raise PaymentUnavailable(f"payment provider failed (HTTP {status})")
    if status >= 400:
        raise PaymentRejected(f"payment provider refused the charge (HTTP {status})")
    if not response.is_success:
        raise PaymentBadResponse(f"unexpected reply from payment provider (HTTP {status})")
    try:
        return _ChargeResponse.model_validate_json(response.content).payment_id
    except ValidationError as error:
        raise PaymentBadResponse("payment provider reply has no valid payment_id") from error
