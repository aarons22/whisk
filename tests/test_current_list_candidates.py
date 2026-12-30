import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from whisk.config import ListPairConfig
from whisk.item_linker import ItemLinker
from whisk.models import ListItem
from whisk.multi_sync_engine import WhiskSyncEngine
from whisk.state_manager import StateManager


class CurrentListCandidatesTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state = StateManager(str(Path(self.temp_dir.name) / "state.db"))
        self.pair = ListPairConfig("Groceries", "Grocery List")
        self.live_skylight = ListItem("new item", skylight_id="s-live")
        self.state.upsert_skylight_item(self.live_skylight, "Grocery List")
        self.state.upsert_skylight_item(
            ListItem("cleared item", skylight_id="s-old"), "Grocery List"
        )
        self.state.upsert_skylight_item(ListItem("other list", skylight_id="s-other"), "Costco")

    def tearDown(self):
        self.state.close()
        self.temp_dir.cleanup()

    def test_new_items_ignore_stale_and_other_list_rows(self):
        engine = WhiskSyncEngine.__new__(WhiskSyncEngine)
        engine.state_manager = self.state
        engine.paprika_client = Mock()
        engine.paprika_client.add_item.return_value = "p-new"
        engine.skylight_client = Mock()
        changes = {"paprika_created": [], "skylight_created": []}

        engine._handle_new_items(self.pair, [], [self.live_skylight], changes)

        self.assertEqual(changes["paprika_created"], ["new item"])
        engine.paprika_client.add_item.assert_called_once()

    def test_linker_ignores_stale_and_other_list_rows(self):
        live_paprika = ListItem("new item", paprika_id="p-live")
        self.state.upsert_paprika_item(live_paprika, "Groceries")
        self.state.upsert_paprika_item(ListItem("cleared item", paprika_id="p-old"), "Groceries")
        self.state.upsert_paprika_item(ListItem("other list", paprika_id="p-other"), "Other")

        matches = ItemLinker(self.state).link_all_items(
            "Groceries", "Grocery List", [live_paprika], [self.live_skylight]
        )

        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].paprika_item.paprika_id, "p-live")
        self.assertEqual(matches[0].skylight_item.skylight_id, "s-live")

    def test_deleted_skylight_item_is_not_recreated_from_same_fetch(self):
        paprika = self.state.upsert_paprika_item(
            ListItem("cleared item", paprika_id="p-old"), "Groceries"
        )
        skylight = next(
            item for item in self.state.get_unlinked_skylight_items() if item.skylight_id == "s-old"
        )
        self.state.create_item_link(paprika.id, skylight.id)
        engine = WhiskSyncEngine.__new__(WhiskSyncEngine)
        engine.state_manager = self.state
        engine.paprika_client = Mock()
        engine.skylight_client = Mock()
        engine.skylight_client.bulk_delete_items.return_value = None
        resolver = Mock()
        resolver.resolve_all_conflicts.return_value = []

        changes = engine._detect_and_apply_changes(
            self.pair, [], [ListItem("cleared item", skylight_id="s-old")], resolver
        )

        self.assertEqual(changes["skylight_deleted"], ["cleared item"])
        self.assertEqual(changes["paprika_created"], [])
        engine.paprika_client.add_item.assert_not_called()


if __name__ == "__main__":
    unittest.main()
