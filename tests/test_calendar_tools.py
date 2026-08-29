import os
import unittest
from unittest.mock import patch

import calendar_tools


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = ""

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeAsyncClient:
    def __init__(self, response):
        self.response = response
        self.request = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def get(self, url, **kwargs):
        self.request = ("GET", url, kwargs)
        return self.response

    async def post(self, url, **kwargs):
        self.request = ("POST", url, kwargs)
        return self.response


class CalendarToolTests(unittest.IsolatedAsyncioTestCase):
    def test_ist_time_is_converted_to_utc(self):
        self.assertEqual(
            calendar_tools._to_utc_iso("2026-09-01T10:00:00+05:30"),
            "2026-09-01T04:30:00Z",
        )

    def test_v2_slot_response_is_normalized_for_voice(self):
        slots = calendar_tools._parse_cal_slots(
            {"2026-09-01": [{"start": "2026-09-01T10:00:00+05:30"}]},
            "2026-09-01",
        )
        self.assertEqual(
            slots,
            [{"start_time": "2026-09-01T10:00:00+05:30", "label": "10:00 AM"}],
        )

    async def test_booking_uses_real_email_and_current_api_contract(self):
        fake_client = _FakeAsyncClient(
            _FakeResponse(201, {"status": "success", "data": {"uid": "booking-123"}})
        )
        with patch.dict(
            os.environ,
            {"CAL_API_KEY": "cal_test", "CAL_EVENT_TYPE_ID": "42"},
        ), patch("calendar_tools.httpx.AsyncClient", return_value=fake_client):
            result = await calendar_tools.async_create_booking(
                "2026-09-01T10:00:00+05:30",
                "Test Caller",
                "+919876543210",
                "caller@example.com",
                "Discovery call",
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["booking_id"], "booking-123")
        method, url, request = fake_client.request
        self.assertEqual((method, url), ("POST", "https://api.cal.com/v2/bookings"))
        self.assertEqual(request["headers"]["cal-api-version"], "2026-02-25")
        self.assertEqual(request["json"]["start"], "2026-09-01T04:30:00Z")
        self.assertEqual(request["json"]["attendee"]["email"], "caller@example.com")


if __name__ == "__main__":
    unittest.main()
