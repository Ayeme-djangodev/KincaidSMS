"""
app/sms_activate.py

Shared client for suppliers that speak the SMS-Activate protocol:

    GET <base_url>?action=...&api_key=...

Replies are mostly plain text ("ACCESS_NUMBER:<id>:<phone>",
"STATUS_OK:<code>", "NO_NUMBERS"), and errors usually arrive as HTTP 200
with an error word as the body, so the body is always inspected.

Each supplier differs in small ways (parameter names, how the price of a
bought number is reported, which reply means "cancelled"); those live in
the supplier modules (tigersms_client.py, darasms_client.py).

SECURITY: the key travels in the query string, so request URLs are never
logged or put into error messages.

getNumber spends money and is never retried: the protocol has no
idempotency key, so a retry after a timeout could buy a second number.
"""

import json
import logging
from typing import Any, Callable, Optional

import httpx

# httpx logs full request URLs at INFO, which would include api_key.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger("uvicorn.error")

UNAVAILABLE = "This option is temporarily unavailable. Please try another option."
TIMEOUT_MESSAGE = "The provider timed out. Please try again."


class SupplierError(Exception):
    """A supplier returned an error word, a bad HTTP status, or could not be reached."""

    def __init__(self, message: str, status_code: int = 400, code: Optional[str] = None):
        self.message = message
        self.status_code = status_code
        self.code = code
        super().__init__(message)


# supplier error word -> (HTTP status for our API, customer-safe message).
# Problems with OUR account at the supplier (key, balance, limits) are hidden
# from customers behind a generic message; the real word is logged.
_ERRORS: dict[str, tuple[int, str]] = {
    "NO_NUMBERS": (409, "No numbers are available for this option right now. Please try another option."),
    "WRONG_MAX_PRICE": (409, "The price just changed. Please refresh and try again."),
    "MAX_PRICE_EXCEEDED": (409, "The price just changed. Please refresh and try again."),
    "EARLY_CANCEL_DENIED": (400, "This number can't be cancelled yet. Please wait a little and try again."),
    "NO_ACTIVATION": (404, "Activation not found."),
    "NOT_FOUND": (404, "Activation not found."),
    "BAD_SERVICE": (422, "This service is not available."),
    "BAD_COUNTRY": (422, "This country is not available."),
    "TOO_MANY_ACTIVE_RENTALS": (429, "Too many requests right now. Please try again in a moment."),
    "NO_BALANCE": (502, UNAVAILABLE),
    "NO_MONEY": (502, UNAVAILABLE),
    "BAD_KEY": (502, UNAVAILABLE),
    "BAD_ACTION": (502, UNAVAILABLE),
    "BAD_STATUS": (502, UNAVAILABLE),
    "NO_PROVIDERS": (409, "No numbers are available for this option right now. Please try another option."),
}
_GENERIC = (502, "This option is temporarily unavailable. Please try again.")


def format_price(value: Optional[float]) -> Optional[str]:
    """0.15 -> "0.15", None -> None (left out of the request)."""
    if value is None:
        return None
    return f"{value:.4f}".rstrip("0").rstrip(".")


def with_plus(phone: Optional[str]) -> Optional[str]:
    phone = str(phone or "").strip()
    if not phone:
        return None
    return phone if phone.startswith("+") else "+" + phone


def parse_json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def parse_prices(data: Any, country: Optional[str] = None) -> list[dict]:
    """
    Flattens a getPrices reply into [{"code", "price", "stock"}].

    The documented shape is {country: {service: {"cost", "count"}}}; a reply
    without the country level, or a list of such objects, is accepted too.
    When `country` is given, other countries' rows are ignored.
    """
    merged: dict[str, dict] = {}

    def absorb(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                absorb(item)
            return
        if not isinstance(node, dict):
            return
        for key, val in node.items():
            if not isinstance(val, dict):
                continue
            if "cost" in val or "price" in val:
                merged[str(key)] = val
            elif country is None or str(key) == str(country):
                absorb(val)

    absorb(data)

    out = []
    for code, val in merged.items():
        price = val.get("cost", val.get("price"))
        if price is None:
            continue
        try:
            out.append({"code": code, "price": float(price), "stock": int(val.get("count") or 0)})
        except (TypeError, ValueError):
            logger.warning("Skipping unrecognized price row for %r", code)
    return out


class SmsActivateClient:
    """
    One supplier's connection. `api_key` and `base_url` are callables so the
    current settings are read on every call (and can be patched in tests).
    """

    def __init__(self, name: str, base_url: Callable[[], str], api_key: Callable[[], str]):
        self.name = name
        self._base_url = base_url
        self._api_key = api_key

    # ----- transport -------------------------------------------------------

    def fail(self, word: str) -> SupplierError:
        """Turns an error word like 'WRONG_MAX_PRICE:0.025' into a SupplierError."""
        code = word.split(":", 1)[0].strip()
        status, message = _ERRORS.get(code, _GENERIC)
        if status >= 500 or code not in _ERRORS:
            logger.error("%s returned %r", self.name, word[:200])
        return SupplierError(message, status, code=code)

    def request(self, action: str, **params) -> httpx.Response:
        key = self._api_key()
        if not key:
            logger.error("%s API key is not set", self.name)
            raise SupplierError(_GENERIC[1], 502, code="NO_KEY")

        query = {"action": action, "api_key": key}
        query.update({k: v for k, v in params.items() if v is not None})
        try:
            with httpx.Client(timeout=20.0) as client:
                resp = client.get(self._base_url(), params=query)
        except httpx.TimeoutException:
            raise SupplierError(TIMEOUT_MESSAGE, 504, code="TIMEOUT")
        except httpx.RequestError as exc:
            # type name only: str(exc) can contain the URL, and so the key
            logger.error("Could not reach %s (%s)", self.name, type(exc).__name__)
            raise SupplierError("Could not reach the provider. Please try again.", 502, code="UNREACHABLE")

        if resp.status_code == 429:
            raise SupplierError("Too many requests right now. Please try again in a moment.", 429, code="RATE_LIMITED")
        if resp.status_code >= 500:
            logger.error("%s HTTP %s for action=%s", self.name, resp.status_code, action)
            raise SupplierError(_GENERIC[1], 502, code=f"HTTP_{resp.status_code}")
        # 4xx replies still carry an error word (BAD_KEY, NO_BALANCE, ...)
        # in the body, which callers turn into the right message.
        return resp

    def request_text(self, action: str, **params) -> str:
        return self.request(action, **params).text.strip()

    def error_from(self, text: str) -> SupplierError:
        """Error reply as JSON ({"title": "NO_NUMBERS", ...}) or as a plain word."""
        data = parse_json(text)
        if isinstance(data, dict) and data.get("title"):
            return self.fail(str(data["title"]))
        return self.fail(text)

    # ----- catalogue -------------------------------------------------------

    def get_balance(self) -> float:
        text = self.request_text("getBalance")
        if text.startswith("ACCESS_BALANCE:"):
            return float(text.split(":", 1)[1])
        raise self.fail(text)

    def list_prices(self, country: Optional[str] = None) -> list[dict]:
        """[{"code", "price", "stock"}] for every service in one country."""
        text = self.request_text("getPrices", country=country)
        data = parse_json(text)
        if data is None:
            raise self.fail(text)
        return parse_prices(data, country)

    def listed_price(self, service: str, country: Optional[str] = None) -> Optional[float]:
        """Current list price of one service, or None if it can't be read."""
        try:
            rows = self.list_prices(country)
        except SupplierError:
            return None
        return next((r["price"] for r in rows if r["code"] == service), None)

    def price_paid(
        self,
        reported: Any,
        service: str,
        country: Optional[str],
        max_price: Optional[float],
        activation_id: str,
    ) -> float:
        """
        The cost of a number just bought. Uses the price the supplier reported;
        if it is missing, the current list price (capped at the ceiling we
        sent, which the supplier enforces), and failing that the ceiling.
        """
        try:
            if reported is not None and str(reported).strip() != "":
                return float(reported)
        except (TypeError, ValueError):
            pass
        price = self.listed_price(service, country)
        if max_price is not None and (price is None or price > max_price):
            price = max_price
        logger.error(
            "%s did not report the price of activation %s; using %s",
            self.name, activation_id, price,
        )
        if price is None:
            raise SupplierError(_GENERIC[1], 502, code="NO_PRICE")
        return price

    # ----- one activation --------------------------------------------------

    def get_status(self, activation_id: str) -> dict:
        """
        Returns {"state": "waiting" | "code_received" | "cancelled", "code": str | None}.

          STATUS_WAIT_CODE, STATUS_WAIT_RETRY:<last>   waiting for the SMS
          STATUS_OK:<code>                             code received
          STATUS_CANCEL / ACCESS_CANCEL                cancelled or expired
        """
        text = self.request_text("getStatus", id=activation_id)
        if text.startswith("STATUS_OK"):
            code = text.split(":", 1)[1].strip() if ":" in text else ""
            return {"state": "code_received", "code": code or None}
        if text.startswith(("STATUS_CANCEL", "ACCESS_CANCEL")):
            return {"state": "cancelled", "code": None}
        if text.startswith("STATUS_WAIT"):
            return {"state": "waiting", "code": None}
        raise self.fail(text)

    def cancel(self, activation_id: str) -> dict:
        """
        Asks the supplier to cancel (setStatus 8). Returns
        {"cancelled": True} only when the supplier confirmed with ACCESS_CANCEL.

        {"cancelled": False, "code": ...} means the SMS arrived first, so the
        number was not cancelled and the supplier keeps the money. Any other
        reply, or no reply, raises: the outcome is then unknown and nothing
        must be refunded.
        """
        text = self.request_text("setStatus", id=activation_id, status=8)
        if text.startswith("ACCESS_CANCEL"):
            return {"cancelled": True, "code": None}
        if text.startswith("STATUS_OK"):
            code = text.split(":", 1)[1].strip() if ":" in text else ""
            return {"cancelled": False, "code": code or None}
        if text.startswith("ACCESS_READY"):
            return {"cancelled": False, "code": None}
        raise self.error_from(text)

    def finish(self, activation_id: str) -> None:
        """Marks the activation as used (setStatus 6)."""
        text = self.request_text("setStatus", id=activation_id, status=6)
        if not text.startswith("ACCESS_ACTIVATION"):
            raise self.error_from(text)
