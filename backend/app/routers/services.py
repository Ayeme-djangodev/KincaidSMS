import logging
import time

from fastapi import APIRouter, Depends, HTTPException

from app import models, schemas
from app.config import settings
from app.deps import get_current_user
from app.fx import get_usd_to_ngn_rate
from app.getatext_client import prices_info, GetatextError
from app.fetchsms_client import list_services as fetchsms_list_services, FetchSMSClientError
from app.herosms_client import (
    list_prices as hero_list_prices,
    list_service_names as hero_list_service_names,
    list_countries as hero_list_countries,
    HeroSMSError,
)
from app.sms_activate import SupplierError
from app.tigersms_client import client as tiger
from app.darasms_client import client as dara
from app.bloomsms_client import (
    list_services as bloom_list_services,
    list_countries as bloom_list_countries,
    BloomSMSError,
)

router = APIRouter(prefix="/services", tags=["services"])

logger = logging.getLogger("uvicorn.error")

# FETCH SMS INTEGRATION (previously TextVerified -- swapped 2026-09).
# Unlike TextVerified, Fetch SMS's GET /v1/services returns price_cents
# directly for every row in one call -- no per-service pricing calls
# needed, so this no longer needs the search-driven, rate-limit-avoidance
# design TextVerified required. Cached the same way as BloomSMS below,
# purely as good manners under concurrent page loads.
_fetchsms_cache = {"data": None, "fetched_at": 0.0}
_FETCHSMS_CACHE_TTL_SECONDS = 300  # 5 minutes

# BLOOMSMS ADDITION. BloomSMS returns price and stock directly in one call
# per country. Service lists differ by country, so the cache is keyed by
# country id: {"187": {"data": [...], "fetched_at": 123.4}, ...}.
# NOTE: BloomSMS's 60 requests/min limit is per API key, i.e. shared by
# ALL your customers, so this cache is what keeps you under it.
_bloom_cache: dict = {}
_BLOOM_CACHE_TTL_SECONDS = 300  # 5 minutes

# The country list barely changes, so cache it for an hour.
_bloom_countries_cache = {"data": None, "fetched_at": 0.0}
_BLOOM_COUNTRIES_TTL_SECONDS = 3600

# HEROSMS: same caching idea. One price call per country (5 min), plus the
# service-name list and country list, which rarely change (1 hour).
_hero_prices_cache: dict = {}
_HERO_PRICES_TTL_SECONDS = 300
_hero_names_cache = {"data": None, "fetched_at": 0.0}
_hero_countries_cache = {"data": None, "fetched_at": 0.0}
_HERO_STATIC_TTL_SECONDS = 3600

# TIGER SMS / DARASMS: prices per country (5 min) and Tiger's service-name
# list (1 hour). daraSMS only sells US numbers, so it has a single entry.
_tiger_prices_cache: dict = {}
_tiger_names_cache = {"data": None, "fetched_at": 0.0}
_dara_prices_cache = {"data": None, "fetched_at": 0.0}
_SUPPLIER_PRICES_TTL_SECONDS = 300


def _to_cents(value) -> int:
    return round(float(value) * 100)


def _first_present(row: dict, *keys):
    for k in keys:
        if k in row and row[k] is not None:
            return row[k]
    return None


def _build_service_out(
    provider: str,
    api_name: str,
    display_name: str,
    base_cents: int,
    fx_rate: float,
    stock: int,
    multiple_sms: bool,
) -> schemas.ServiceOut:
    """
    Shared conversion logic for both providers so the naira/markup math
    stays identical regardless of which one a row came from.
    """
    customer_cents = round(base_cents * (1 + settings.MARKUP_PERCENT))
    base_naira = (base_cents / 100.0) * fx_rate
    customer_naira = base_naira * (1 + settings.MARKUP_PERCENT)

    return schemas.ServiceOut(
        provider=provider,
        api_name=api_name,
        display_name=display_name,
        base_price_cents=base_cents,
        customer_price_cents=customer_cents,
        base_price_naira=round(base_naira, 2),
        customer_price_naira=round(customer_naira, 2),
        fx_rate_used=fx_rate,
        stock=stock,
        multiple_sms=multiple_sms,
    )


@router.get("", response_model=list[schemas.ServiceOut])
def list_services(current_user: models.User = Depends(get_current_user)):
    """
    Getatext-only. Fetch SMS and BloomSMS each have their own bulk
    listing endpoint below (/services/fetchsms, /services/bloomsms) --
    kept separate rather than merged into one big list/call, same
    reasoning as the original TextVerified split: each provider's own
    page only pays for the calls it actually needs.
    """
    fx_rate = get_usd_to_ngn_rate()

    try:
        data = prices_info()
    except GetatextError as e:
        raise HTTPException(status_code=502, detail=f"Getatext error: {e.message}")

    logger.info("Raw /api/v1/prices-info response: %r", data)

    if isinstance(data, dict) and "prices" in data:
        rows = data["prices"]
    elif isinstance(data, dict) and "services" in data:
        rows = data["services"]
    elif isinstance(data, list):
        rows = data
    else:
        rows = [data]

    out = []
    for row in rows:
        if len(row) == 1 and not any(
            k in row for k in ("price", "cost", "api_name", "service_name")
        ):
            api_name, inner = next(iter(row.items()))
            row = {**inner, "api_name": api_name}

        price = _first_present(row, "price", "cost")
        api_name = _first_present(row, "api_name")
        display_name = _first_present(row, "service_name", "name") or api_name

        if price is None or api_name is None:
            logger.warning("Skipping unrecognized Getatext service row: %r", row)
            continue

        base_cents = _to_cents(price)
        out.append(
            _build_service_out(
                provider="getatext",
                api_name=api_name,
                display_name=display_name,
                base_cents=base_cents,
                fx_rate=fx_rate,
                stock=int(_first_present(row, "stock", "count") or 0),
                multiple_sms=str(row.get("multiple_sms", "false")).lower() == "true",
            )
        )
    return out


@router.get("/fetchsms", response_model=list[schemas.ServiceOut])
def list_fetchsms_services(current_user: models.User = Depends(get_current_user)):
    """
    Bulk listing, like Getatext's and BloomSMS's -- Fetch SMS returns
    price directly in one call, so unlike the old TextVerified endpoint
    this needed no search-driven workaround. 5 min cache purely to be
    polite to their API under concurrent page loads.
    """
    fx_rate = get_usd_to_ngn_rate()

    now = time.time()
    if _fetchsms_cache["data"] is not None and (now - _fetchsms_cache["fetched_at"]) < _FETCHSMS_CACHE_TTL_SECONDS:
        rows = _fetchsms_cache["data"]
    else:
        try:
            rows = fetchsms_list_services()
            _fetchsms_cache["data"] = rows
            _fetchsms_cache["fetched_at"] = now
        except FetchSMSClientError as e:
            logger.error("Fetch SMS error while listing services: %s", e.message)
            # Same graceful-degradation pattern as the other providers --
            # serve a stale cache if we have one rather than erroring out.
            if _fetchsms_cache["data"] is not None:
                rows = _fetchsms_cache["data"]
            else:
                raise HTTPException(status_code=502, detail=f"Fetch SMS error: {e.message}")

    return [
        _build_service_out(
            provider="fetchsms",
            api_name=row["api_name"],
            display_name=row["display_name"],
            base_cents=_to_cents(row["base_price_usd"]),
            fx_rate=fx_rate,
            stock=int(row.get("short_available") or 0),
            multiple_sms=False,
        )
        for row in rows
    ]


@router.get("/bloomsms/countries")
def list_bloomsms_countries(current_user: models.User = Depends(get_current_user)):
    """
    Returns [{"code": "187", "name": "United States"}, ...] -- the shape
    the BloomSMSServices.jsx country picker expects. Requires the updated
    bloomsms_client.py that includes list_countries().
    """
    now = time.time()
    cache = _bloom_countries_cache
    if cache["data"] is not None and (now - cache["fetched_at"]) < _BLOOM_COUNTRIES_TTL_SECONDS:
        return cache["data"]

    try:
        data = bloom_list_countries()
    except BloomSMSError as e:
        logger.error("BloomSMS error while listing countries: %s", e.message)
        if cache["data"] is not None:
            return cache["data"]  # stale beats nothing
        raise HTTPException(status_code=502, detail=f"BloomSMS error: {e.message}")

    cache["data"] = data
    cache["fetched_at"] = now
    return data


@router.get("/bloomsms", response_model=list[schemas.ServiceOut])
def list_bloomsms_services(
    country: str = "187",
    current_user: models.User = Depends(get_current_user),
):
    """
    Services for ONE country (defaults to 187 / US, BloomSMS's own
    default). Previously this ignored the `country` query param the
    frontend sends and always returned US services from a single global
    cache, so the country picker could never change anything.
    """
    if not country.isdigit():
        raise HTTPException(status_code=422, detail="Invalid country")

    fx_rate = get_usd_to_ngn_rate()

    now = time.time()
    entry = _bloom_cache.get(country)
    if entry is not None and (now - entry["fetched_at"]) < _BLOOM_CACHE_TTL_SECONDS:
        rows = entry["data"]
    else:
        try:
            rows = bloom_list_services(country)
            _bloom_cache[country] = {"data": rows, "fetched_at": now}
        except BloomSMSError as e:
            logger.error("BloomSMS error while listing services (country %s): %s", country, e.message)
            # Same graceful-degradation pattern as the other providers --
            # serve a stale cache for this country if we have one.
            if entry is not None:
                rows = entry["data"]
            else:
                raise HTTPException(status_code=502, detail=f"BloomSMS error: {e.message}")

    out = []
    for row in rows:
        code = row.get("code")
        name = row.get("name") or code
        price = row.get("price")
        if code is None or price is None:
            logger.warning("Skipping unrecognized BloomSMS service row: %r", row)
            continue

        out.append(
            _build_service_out(
                provider="bloomsms",
                api_name=code,
                display_name=name,
                base_cents=_to_cents(price),
                fx_rate=fx_rate,
                stock=int(row.get("stock") or 0),
                multiple_sms=False,
            )
        )
    return out


def _hero_cached(cache: dict, ttl: int, fetch):
    """Fetch with a TTL cache; on failure serve stale data if there is any."""
    now = time.time()
    if cache["data"] is not None and (now - cache["fetched_at"]) < ttl:
        return cache["data"]
    try:
        data = fetch()
    except HeroSMSError:
        if cache["data"] is not None:
            return cache["data"]
        raise
    cache["data"] = data
    cache["fetched_at"] = now
    return data


@router.get("/herosms/countries")
def list_herosms_countries(current_user: models.User = Depends(get_current_user)):
    """[{"code": "187", "name": "USA"}, ...] for the country picker."""
    try:
        return _hero_cached(_hero_countries_cache, _HERO_STATIC_TTL_SECONDS, hero_list_countries)
    except HeroSMSError as e:
        raise HTTPException(status_code=502, detail=e.message)


# Old path kept so a browser tab running the previous frontend keeps working.
@router.get("/bloomsms/countries")
def list_bloomsms_countries_legacy(current_user: models.User = Depends(get_current_user)):
    return list_herosms_countries(current_user)


@router.get("/herosms", response_model=list[schemas.ServiceOut])
def list_herosms_services(
    country: str = "187",
    current_user: models.User = Depends(get_current_user),
):
    """Services for ONE country (187 = USA) with price and stock."""
    if not country.isdigit():
        raise HTTPException(status_code=422, detail="Invalid country")

    fx_rate = get_usd_to_ngn_rate()

    now = time.time()
    entry = _hero_prices_cache.get(country)
    if entry is not None and (now - entry["fetched_at"]) < _HERO_PRICES_TTL_SECONDS:
        rows = entry["data"]
    else:
        try:
            rows = hero_list_prices(country)
            _hero_prices_cache[country] = {"data": rows, "fetched_at": now}
        except HeroSMSError as e:
            logger.error("HeroSMS error while listing prices (country %s): %s", country, e.message)
            if entry is not None:
                rows = entry["data"]
            else:
                raise HTTPException(status_code=502, detail=e.message)

    # Names are cosmetic: if that call fails, fall back to the service code.
    try:
        names = _hero_cached(_hero_names_cache, _HERO_STATIC_TTL_SECONDS, hero_list_service_names)
    except HeroSMSError:
        names = {}

    out = []
    for row in rows:
        code = row["code"]
        out.append(
            _build_service_out(
                provider="herosms",
                api_name=code,
                display_name=names.get(code) or code.upper(),
                base_cents=_to_cents(row["price"]),
                fx_rate=fx_rate,
                stock=int(row.get("stock") or 0),
                multiple_sms=False,
            )
        )
    return out


def _cached(cache: dict, ttl: int, fetch):
    """Fetch with a TTL cache; on failure serve stale data if there is any."""
    now = time.time()
    if cache["data"] is not None and (now - cache["fetched_at"]) < ttl:
        return cache["data"]
    try:
        data = fetch()
    except SupplierError:
        if cache["data"] is not None:
            return cache["data"]
        raise
    cache["data"] = data
    cache["fetched_at"] = now
    return data


def _service_names() -> dict[str, str]:
    """
    {service code: display name}. The SMS-Activate suppliers share service
    codes, so one merged list names them all. Names are cosmetic: a list
    that can't be read is skipped and the code is shown instead.
    """
    names: dict[str, str] = {}
    try:
        names.update(_cached(_tiger_names_cache, _HERO_STATIC_TTL_SECONDS, tiger.list_service_names))
    except SupplierError:
        pass
    try:
        names.update(_hero_cached(_hero_names_cache, _HERO_STATIC_TTL_SECONDS, hero_list_service_names))
    except HeroSMSError:
        pass
    return names


def _supplier_services(provider: str, rows: list[dict]) -> list[schemas.ServiceOut]:
    fx_rate = get_usd_to_ngn_rate()
    names = _service_names()
    return [
        _build_service_out(
            provider=provider,
            api_name=row["code"],
            display_name=names.get(row["code"]) or row["code"].upper(),
            base_cents=_to_cents(row["price"]),
            fx_rate=fx_rate,
            stock=int(row.get("stock") or 0),
            multiple_sms=False,
        )
        for row in rows
    ]


@router.get("/tigersms", response_model=list[schemas.ServiceOut])
def list_tigersms_services(
    country: str = "187",
    current_user: models.User = Depends(get_current_user),
):
    """Services for ONE country (187 = USA) with price and stock."""
    if not country.isdigit():
        raise HTTPException(status_code=422, detail="Invalid country")
    cache = _tiger_prices_cache.setdefault(country, {"data": None, "fetched_at": 0.0})
    try:
        rows = _cached(cache, _SUPPLIER_PRICES_TTL_SECONDS, lambda: tiger.list_prices(country))
    except SupplierError as e:
        logger.error("TigerSMS error while listing prices (country %s): %s", country, e.code)
        raise HTTPException(status_code=502, detail=e.message)
    return _supplier_services("tigersms", rows)


@router.get("/darasms", response_model=list[schemas.ServiceOut])
def list_darasms_services(current_user: models.User = Depends(get_current_user)):
    """US services with price and stock."""
    try:
        rows = _cached(_dara_prices_cache, _SUPPLIER_PRICES_TTL_SECONDS, dara.list_prices)
    except SupplierError as e:
        logger.error("daraSMS error while listing prices: %s", e.code)
        raise HTTPException(status_code=502, detail=e.message)
    return _supplier_services("darasms", rows)
