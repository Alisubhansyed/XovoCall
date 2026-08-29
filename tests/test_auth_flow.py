import os
import re
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import auth
import ui_server


def assert_inline_script_syntax(test_case, html):
    scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.DOTALL)
    test_case.assertTrue(scripts)
    result = subprocess.run(
        ["node", "--check", "-"], input=scripts[-1].encode("utf-8"), capture_output=True, check=False
    )
    test_case.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))


class AuthenticationFlowTests(unittest.TestCase):
    def test_workspace_settings_are_isolated_and_platform_keys_are_ignored(self):
        def settings_for_user(access_token=None, organization_id=None):
            return {
                "first_line": f"Private greeting for {access_token or organization_id}",
                "cal_event_type_id": "123",
                "supabase_url": "https://must-not-override.example",
            }

        with patch("db.fetch_workspace_settings", side_effect=settings_for_user):
            first = ui_server.read_config(access_token="user-one-token")
            second = ui_server.read_config(access_token="user-two-token")

        self.assertNotEqual(first["first_line"], second["first_line"])
        self.assertEqual(first["cal_event_type_id"], "123")
        self.assertNotEqual(first["supabase_url"], "https://must-not-override.example")

    def test_workspace_config_write_rejects_platform_credentials(self):
        with patch("db.save_workspace_settings", return_value=True) as save:
            saved = ui_server.write_config(
                {
                    "first_line": "My private greeting",
                    "cal_api_key": "cal_private",
                    "supabase_key": "must-not-save",
                    "livekit_api_secret": "must-not-save",
                },
                "user-token",
            )
        self.assertTrue(saved)
        settings = save.call_args.args[1]
        self.assertEqual(settings["first_line"], "My private greeting")
        self.assertEqual(settings["cal_api_key"], "cal_private")
        self.assertNotIn("supabase_key", settings)
        self.assertNotIn("livekit_api_secret", settings)

    def test_public_login_and_protected_dashboard_redirect(self):
        client = TestClient(ui_server.app)
        login_page = client.get("/login")
        self.assertEqual(login_page.status_code, 200)
        self.assertNotIn('id="full-name"', login_page.text)
        signup = client.get("/signup")
        self.assertEqual(signup.status_code, 200)
        self.assertIn("Create account", signup.text)
        self.assertIn('id="full-name"', signup.text)
        assert_inline_script_syntax(self, signup.text)
        login = client.get("/login?next=/%3C/script%3E%3Cscript%3Ealert(1)%3C/script%3E")
        self.assertNotIn("</script><script>alert(1)</script>", login.text)
        landing = client.get("/", follow_redirects=False)
        self.assertEqual(landing.status_code, 200)
        self.assertIn("RapidX AI", landing.text)
        response = client.get("/dashboard", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.headers["location"].startswith("/login"))

    def test_signup_requires_strong_password(self):
        client = TestClient(ui_server.app)
        response = client.post(
            "/auth/signup",
            json={"full_name": "New User", "email": "new@example.com", "password": "short"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("12 characters", response.json()["error"])

    def test_signup_handles_email_confirmation(self):
        result = SimpleNamespace(user=SimpleNamespace(id="user-1"), session=None)
        with patch("auth.sign_up", new=AsyncMock(return_value=result)):
            client = TestClient(ui_server.app)
            response = client.post(
                "/auth/signup",
                json={
                    "full_name": "New User",
                    "email": "new@example.com",
                    "password": "a-secure-password",
                },
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], "confirmation_required")

    def test_authenticated_api_requires_csrf(self):
        user = SimpleNamespace(id="user-1", email="owner@example.com", app_metadata={"role": "owner"})

        async def authenticated(access_token, refresh_token):
            if not access_token:
                return None
            return auth.AuthContext(user, access_token, refresh_token)

        with patch("auth.authenticate_tokens", new=authenticated), patch(
            "db.get_user_organization", return_value="organization-1"
        ), patch("db.fetch_workspace_settings", return_value={}), patch.dict(
            os.environ, {"DEMO_LINK_SECRET": "test-secret-with-enough-entropy"}
        ):
            client = TestClient(ui_server.app)
            client.cookies.set(auth.ACCESS_COOKIE, "access")
            client.cookies.set(auth.REFRESH_COOKIE, "refresh")
            client.cookies.set(auth.CSRF_COOKIE, "csrf")
            self.assertEqual(client.post("/api/demo-links").status_code, 403)
            response = client.post("/api/demo-links", headers={"X-CSRF-Token": "csrf"})
            self.assertEqual(response.status_code, 200)
            self.assertIn("/demo?share=", response.json()["url"])
            share = response.json()["url"].split("share=", 1)[1]
            self.assertEqual(auth.verify_demo_share(share)["org"], "organization-1")

            dashboard = client.get("/dashboard")
            self.assertEqual(dashboard.status_code, 200)
            self.assertIn("csrfHeaders", dashboard.text)
            self.assertNotIn("Outbound Calls", dashboard.text)
            assert_inline_script_syntax(self, dashboard.text)

    def test_outbound_call_routes_are_removed(self):
        paths = {route.path for route in ui_server.app.routes}
        self.assertNotIn("/api/call/single", paths)
        self.assertNotIn("/api/call/bulk", paths)

    def test_demo_share_is_expiring_and_required(self):
        with patch.dict(os.environ, {"DEMO_LINK_SECRET": "test-secret-with-enough-entropy"}):
            token = auth.create_demo_share("user-1", expires_minutes=1)
            self.assertEqual(auth.verify_demo_share(token)["scope"], "demo")
            self.assertIsNone(auth.verify_demo_share(""))
            client = TestClient(ui_server.app)
            self.assertEqual(client.get("/demo").status_code, 403)
            demo = client.get(f"/demo?share={token}")
            self.assertEqual(demo.status_code, 200)
            assert_inline_script_syntax(self, demo.text)

    def test_internal_metrics_endpoint_rejects_missing_token(self):
        with patch.dict(os.environ, {"INTERNAL_API_TOKEN": "internal-test-token"}):
            client = TestClient(ui_server.app)
            response = client.post("/internal/record-call", json={"duration": 1})
            self.assertEqual(response.status_code, 401)
            response = client.post(
                "/internal/record-call",
                json={"duration": 1},
                headers={"X-Internal-Token": "internal-test-token"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(client.get("/metrics").status_code, 401)
            metrics = client.get("/metrics", headers={"Authorization": "Bearer internal-test-token"})
            self.assertEqual(metrics.status_code, 200)


if __name__ == "__main__":
    unittest.main()
