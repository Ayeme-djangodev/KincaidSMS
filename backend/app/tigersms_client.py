"""
app/tigersms_client.py

Tiger SMS (https://tiger-sms.com/api), numbers for many countries.

    GET https://api.tiger-sms.com/stubs/handler_api.php?action=...&api_key=...

Notes from the Tiger SMS API spec:
- Countries use the SMS-Activate numeric ids (187 = USA), the same scheme
  the country picker already uses.
- getNumberV2 is used to buy because its JSON reply includes the cost
  (activationCost) and the end of the SMS window (activationEndTime).
- A number cannot be cancelled right after purchase (EARLY_CANCEL_DENIED).
  If the SMS arrives while a cancel is being made, the SMS wins: the reply
  is STATUS_OK:<code> and nothing is refunded.
- getCountries and getServicesList can be switched off for an account; the
  callers treat them as optional.
"""

from typing import Optional

from app.config import settings
from app.sms_activate import SmsActivateClient, SupplierError, format_price, parse_json, with_plus


class TigerSMSClient(SmsActivateClient):
    def get_number(self, service: str, country: str, max_price: Optional[float] = None) -> dict:
        """
        Buys a number. Spends money: do NOT auto-retry.
        Returns {"activation_id", "phone_number", "price", "expires_at"}.
        """
        text = self.request_text(
            "getNumberV2",
            service=service,
            country=country,
            maxPrice=format_price(max_price),
        )
        data = parse_json(text)
        if not (isinstance(data, dict) and data.get("activationId") is not None):
            raise self.error_from(text)

        activation_id = str(data["activationId"])
        return {
            "activation_id": activation_id,
            "phone_number": with_plus(data.get("phoneNumber")),
            "price": self.price_paid(data.get("activationCost"), service, country, max_price, activation_id),
            "expires_at": data.get("activationEndTime"),
        }

    def list_countries(self) -> list[dict]:
        """[{"code": "187", "name": "USA"}, ...]"""
        text = self.request_text("getCountries")
        data = parse_json(text)
        if data is None:
            raise self.fail(text)
        if isinstance(data, dict):
            data = list(data.values())
        return [
            {"code": str(c["id"]), "name": c.get("eng") or str(c["id"])}
            for c in (data if isinstance(data, list) else [])
            if isinstance(c, dict) and c.get("id") is not None and c.get("visible") != 0
        ]

    def list_service_names(self) -> dict[str, str]:
        """{service code: display name}"""
        text = self.request_text("getServicesList")
        data = parse_json(text)
        if data is None:
            raise self.fail(text)
        rows = data.get("services", []) if isinstance(data, dict) else data
        return {
            str(r["code"]): r.get("name") or str(r["code"])
            for r in (rows if isinstance(rows, list) else [])
            if isinstance(r, dict) and r.get("code")
        }


client = TigerSMSClient(
    "TigerSMS",
    base_url=lambda: settings.TIGERSMS_BASE_URL,
    api_key=lambda: settings.TIGERSMS_API_KEY,
)

__all__ = ["client", "SupplierError"]
