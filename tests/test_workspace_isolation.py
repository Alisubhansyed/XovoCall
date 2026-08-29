import os
import unittest
from unittest.mock import Mock, patch

import db


class WorkspaceIsolationTests(unittest.TestCase):
    def test_user_client_uses_low_privilege_key_and_jwt(self):
        client = Mock()
        with patch.dict(
            os.environ,
            {
                "SUPABASE_URL": "https://project.supabase.co",
                "SUPABASE_KEY": "publishable-key",
                "SUPABASE_SERVICE_ROLE_KEY": "server-secret-key",
            },
        ), patch("db.create_client", return_value=client) as create:
            result = db.get_supabase("user-jwt")

        self.assertIs(result, client)
        create.assert_called_once_with("https://project.supabase.co", "publishable-key")
        client.postgrest.auth.assert_called_once_with("user-jwt")

    def test_worker_client_uses_server_secret(self):
        client = Mock()
        with patch.dict(
            os.environ,
            {
                "SUPABASE_URL": "https://project.supabase.co",
                "SUPABASE_KEY": "publishable-key",
                "SUPABASE_SERVICE_ROLE_KEY": "server-secret-key",
            },
        ), patch("db.create_client", return_value=client) as create:
            result = db.get_supabase()

        self.assertIs(result, client)
        create.assert_called_once_with("https://project.supabase.co", "server-secret-key")
        client.postgrest.auth.assert_not_called()


if __name__ == "__main__":
    unittest.main()
