"""Small, server-side Telnyx client for searching and ordering phone numbers."""

from __future__ import annotations

from typing import Any

import httpx


TELNYX_API_BASE = "https://api.telnyx.com/v2"


class TelnyxAPIError(RuntimeError):
    """A sanitized Telnyx error that is safe to show to an authenticated user."""

    def __init__(self, message: str, status_code: int = 502, uncertain: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.uncertain = uncertain


def _error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return "Telnyx rejected the request."

    errors = payload.get("errors") if isinstance(payload, dict) else None
    if isinstance(errors, list) and errors:
        first = errors[0] if isinstance(errors[0], dict) else {}
        detail = first.get("detail") or first.get("title")
        if detail:
            return str(detail)[:300]
    return "Telnyx rejected the request."


async def _request(
    method: str,
    path: str,
    api_key: str,
    *,
    params: dict[str, Any] | None = None,
    json: dict[str, Any] | None = None,
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(base_url=TELNYX_API_BASE, timeout=20.0) as client:
            response = await client.request(method, path, headers=headers, params=params, json=json)
    except (httpx.TimeoutException, httpx.NetworkError) as exc:
        # A timed-out POST may still have reached Telnyx, so callers must not
        # blindly retry a purchase.
        raise TelnyxAPIError(
            "Telnyx could not be reached. Check the Telnyx portal before retrying a purchase.",
            uncertain=method.upper() == "POST",
        ) from exc

    if response.is_error:
        public_status = response.status_code if response.status_code in {400, 401, 403, 404, 409, 422, 429} else 502
        raise TelnyxAPIError(_error_message(response), status_code=public_status)

    try:
        payload = response.json()
    except ValueError as exc:
        raise TelnyxAPIError("Telnyx returned an invalid response.") from exc
    if not isinstance(payload, dict):
        raise TelnyxAPIError("Telnyx returned an invalid response.")
    return payload


async def search_available_numbers(
    api_key: str,
    *,
    country_code: str,
    area_code: str = "",
    locality: str = "",
    phone_number_type: str = "local",
    limit: int = 20,
    phone_number: str = "",
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "filter[country_code]": country_code,
        "filter[phone_number_type]": phone_number_type,
        "filter[features]": "voice",
        "filter[limit]": limit,
        "filter[exclude_held_numbers]": "true",
    }
    if area_code:
        params["filter[national_destination_code]"] = area_code
    if locality:
        params["filter[locality]"] = locality
    if phone_number:
        params["filter[phone_number]"] = phone_number

    payload = await _request("GET", "/available_phone_numbers", api_key, params=params)
    results = []
    for item in payload.get("data") or []:
        if not isinstance(item, dict) or not item.get("phone_number"):
            continue
        cost = item.get("cost_information") or {}
        features = [
            feature.get("name")
            for feature in item.get("features") or []
            if isinstance(feature, dict) and feature.get("name")
        ]
        regions = [
            region.get("region_name")
            for region in item.get("region_information") or []
            if isinstance(region, dict) and region.get("region_name")
        ]
        results.append(
            {
                "phone_number": str(item["phone_number"]),
                "monthly_cost": str(cost.get("monthly_cost", "")),
                "upfront_cost": str(cost.get("upfront_cost", "")),
                "currency": str(cost.get("currency", "USD")),
                "features": features,
                "regions": regions,
                "quickship": bool(item.get("quickship")),
            }
        )
    return results


async def create_number_order(
    api_key: str,
    *,
    phone_number: str,
    connection_id: str = "",
    messaging_profile_id: str = "",
    customer_reference: str = "",
) -> dict[str, Any]:
    body: dict[str, Any] = {"phone_numbers": [{"phone_number": phone_number}]}
    if connection_id:
        body["connection_id"] = connection_id
    if messaging_profile_id:
        body["messaging_profile_id"] = messaging_profile_id
    if customer_reference:
        body["customer_reference"] = customer_reference[:128]

    payload = await _request("POST", "/number_orders", api_key, json=body)
    data = payload.get("data") or {}
    ordered_numbers = data.get("phone_numbers") or []
    number_data = ordered_numbers[0] if ordered_numbers and isinstance(ordered_numbers[0], dict) else {}
    return {
        "id": str(data.get("id", "")),
        "status": str(data.get("status") or number_data.get("status") or "pending"),
        "phone_number": str(number_data.get("phone_number") or phone_number),
        "requirements_met": data.get("requirements_met"),
        "regulatory_requirements": number_data.get("regulatory_requirements") or [],
    }
