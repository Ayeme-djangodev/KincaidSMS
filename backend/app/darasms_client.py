"""
app/darasms_client.py

daraSMS (https://darasms.com/docs/api), US numbers only.

    GET https://darasms.com/stubs/handler_api.php?action=...&api_key=...

Notes from the daraSMS API docs:
- getNumber takes no country (every number is American) and the ceiling
  parameter is max_price, in dollars, inclusive.
- The success reply is plain text, ACCESS_NUMBER:<id>:<number>; the price
  actually charged is in the X-Price response header.
- Errors: NO_NUMBERS, MAX_PRICE_EXCEEDED, TOO_MANY_ACTIVE_RENTALS (more
  than 20 open rentals on our account), NO_MONEY (our balance), BAD_KEY.
- Cancel (setStatus 8) answers ACCESS_READY when the code has already
  arrived; the rental is then not cancelled.
- No country list or service-name list is published, so display names come
  from the other suppliers' lists (the service codes are the same).
"""

from typing import Optional

from app.config import settings
from app.sms_activate import SmsActivateClient, SupplierError, format_price, with_plus


class DaraSMSClient(SmsActivateClient):
    def get_number(self, service: str, max_price: Optional[float] = None) -> dict:
        """
        Buys a US number. Spends money: do NOT auto-retry.
        Returns {"activation_id", "phone_number", "price", "expires_at"}.
        """
        resp = self.request("getNumber", service=service, max_price=format_price(max_price))
        text = resp.text.strip()
        parts = text.split(":", 2)
        if parts[0] != "ACCESS_NUMBER" or len(parts) != 3 or not parts[1]:
            raise self.error_from(text)

        activation_id = parts[1]
        return {
            "activation_id": activation_id,
            "phone_number": with_plus(parts[2]),
            "price": self.price_paid(resp.headers.get("X-Price"), service, None, max_price, activation_id),
            "expires_at": None,
        }


client = DaraSMSClient(
    "daraSMS",
    base_url=lambda: settings.DARASMS_BASE_URL,
    api_key=lambda: settings.DARASMS_API_KEY,
)

__all__ = ["client", "SupplierError"]
