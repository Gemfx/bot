import os
import tempfile
import unittest
from unittest.mock import patch

import social_media_manager as sm


class SocialMediaWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp.name, "social.db")
        self.path_patch = patch.object(sm, "DB_PATH", self.path)
        self.path_patch.start()
        sm.init_db()

    def tearDown(self):
        self.path_patch.stop()
        self.temp.cleanup()

    def test_workspaces_are_isolated_between_users_and_platforms(self):
        sm.add_brand("telegram", 100, "Alpha")
        sm.add_brand("discord", 100, "Beta")
        self.assertEqual([b["name"] for b in sm.list_brands("telegram", 100)], ["Alpha"])
        self.assertEqual([b["name"] for b in sm.list_brands("telegram", 200)], [])
        self.assertEqual([b["name"] for b in sm.list_brands("discord", 100)], ["Beta"])

    def test_approval_required_before_scheduling(self):
        brand_id = sm.add_brand("telegram", 100, "Alpha")
        draft_id = sm.create_draft("telegram", 100, brand_id, "instagram", "Hello world")
        with self.assertRaisesRegex(ValueError, "Only approved"):
            sm.schedule_draft("telegram", 100, draft_id, "2099-01-01T10:00+01:00")
        sm.submit_for_approval("telegram", 100, draft_id)
        self.assertEqual(sm.list_drafts("telegram", 100)[0]["status"], "pending_approval")
        sm.decide_approval("telegram", 100, draft_id, True)
        sm.schedule_draft("telegram", 100, draft_id, "2099-01-01T10:00+01:00")
        self.assertEqual(sm.list_drafts("telegram", 100)[0]["status"], "scheduled")

    def test_other_user_cannot_approve_or_schedule_draft(self):
        brand_id = sm.add_brand("telegram", 100, "Alpha")
        draft_id = sm.create_draft("telegram", 100, brand_id, "x", "A post")
        sm.submit_for_approval("telegram", 100, draft_id)
        with self.assertRaisesRegex(ValueError, "No pending approval"):
            sm.decide_approval("telegram", 200, draft_id, True)
        with self.assertRaisesRegex(ValueError, "not found"):
            sm.schedule_draft("telegram", 200, draft_id, "2099-01-01T10:00+01:00")

    def test_metrics_are_scoped_to_workspace(self):
        brand_id = sm.add_brand("telegram", 100, "Alpha")
        sm.record_metrics("telegram", 100, brand_id, "instagram", 1200, 5000, 4.5, "December 2026")
        self.assertEqual(len(sm.get_analytics("telegram", 100)), 1)
        self.assertEqual(sm.get_analytics("telegram", 200), [])

    def test_invalid_platform_is_rejected(self):
        brand_id = sm.add_brand("telegram", 100, "Alpha")
        with self.assertRaisesRegex(ValueError, "Platform must"):
            sm.create_draft("telegram", 100, brand_id, "unknown", "A post")


if __name__ == "__main__":
    unittest.main()
