import unittest
from unittest.mock import Mock, patch

import access_control


class AccessControlStoreTests(unittest.TestCase):
    def setUp(self):
        self.get_response = Mock()
        self.post_response = Mock()
        self.url = "https://example.supabase.co/storage/v1/object/generated-websites/access-control/user-access.json"
        self.headers = {"apikey": "test-key", "Authorization": "Bearer test-key"}

    @patch.dict("os.environ", {
        "SUPABASE_URL": "https://example.supabase.co",
        "SUPABASE_SERVICE_ROLE_KEY": "test-key",
        "SUPABASE_STORAGE_BUCKET": "generated-websites",
    }, clear=False)
    @patch("access_control.requests.post")
    @patch("access_control.requests.get")
    def test_new_request_persists_pending_record(self, get, post):
        # Supabase Storage can return HTTP 400 + NoSuchKey for an absent object.
        get.return_value.status_code = 400
        get.return_value.json.return_value = {
            "statusCode": "404", "error": "not_found",
            "message": "Object not found", "code": "NoSuchKey",
        }
        get.return_value.text = (
            '{"statusCode":"404","error":"not_found",'
            '"message":"Object not found","code":"NoSuchKey"}'
        )
        post.return_value.raise_for_status.return_value = None
        record, created = access_control.request_access(
            "telegram", 123, "Test User", "testuser"
        )
        self.assertTrue(created)
        self.assertEqual(record["status"], "pending")
        self.assertEqual(record["platform"], "telegram")
        self.assertEqual(record["user_id"], "123")
        self.assertEqual(len(record["request_id"]), 10)
        post.assert_called_once()
        self.assertIn(b'"pending"', post.call_args.kwargs["data"])

    @patch.dict("os.environ", {
        "SUPABASE_URL": "https://example.supabase.co",
        "SUPABASE_SERVICE_ROLE_KEY": "test-key",
        "SUPABASE_STORAGE_BUCKET": "generated-websites",
    }, clear=False)
    @patch("access_control.requests.post")
    @patch("access_control.requests.get")
    def test_existing_pending_request_is_not_duplicated(self, get, post):
        get.return_value.status_code = 200
        get.return_value.json.return_value = {
            "version": 1,
            "users": {"discord:456": {
                "request_id": "abc1234567", "platform": "discord",
                "user_id": "456", "status": "pending"
            }},
        }
        record, created = access_control.request_access("discord", 456, "User", "user")
        self.assertFalse(created)
        self.assertEqual(record["request_id"], "abc1234567")
        post.assert_not_called()

    @patch.dict("os.environ", {
        "SUPABASE_URL": "https://example.supabase.co",
        "SUPABASE_SERVICE_ROLE_KEY": "test-key",
        "SUPABASE_STORAGE_BUCKET": "generated-websites",
    }, clear=False)
    @patch("access_control.requests.post")
    @patch("access_control.requests.get")
    def test_decision_updates_only_pending_matching_request(self, get, post):
        get.return_value.status_code = 200
        get.return_value.json.return_value = {
            "version": 1,
            "users": {"telegram:123": {
                "request_id": "abc1234567", "platform": "telegram",
                "user_id": "123", "status": "pending"
            }},
        }
        post.return_value.raise_for_status.return_value = None
        record = access_control.decide_access("abc1234567", "approved", "owner")
        self.assertEqual(record["status"], "approved")
        self.assertEqual(record["decided_by"], "owner")
        self.assertEqual(record["user_id"], "123")

    @patch.dict("os.environ", {}, clear=True)
    def test_missing_storage_configuration_fails_closed(self):
        with self.assertRaises(access_control.AccessStoreError):
            access_control.is_approved("telegram", 123)


if __name__ == "__main__":
    unittest.main()
