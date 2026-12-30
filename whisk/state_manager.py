"""State management for list sync using SQLite - Version 2 Architecture

This version implements the redesigned 3-table schema to handle:
- Duplicate item names properly
- Synthetic timestamp management for Paprika items
- Foreign key relationships between systems
- Comprehensive audit logging
"""

import logging
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import List, Optional, Dict, Any, Tuple, NamedTuple
from dataclasses import dataclass

from .models import ListItem, RecipeSyncLink

logger = logging.getLogger(__name__)


@dataclass
class PaprikaItem:
    """Paprika item with synthetic timestamp management"""

    id: Optional[int]
    paprika_id: str
    list_uid: str
    name: str
    checked: bool
    aisle: Optional[str] = None
    ingredient: Optional[str] = None
    # Synthetic timestamp management
    created_at: Optional[datetime] = None
    last_seen_at: Optional[datetime] = None
    last_modified_at: Optional[datetime] = None
    # Sync state
    is_deleted: bool = False
    last_synced_at: Optional[datetime] = None


@dataclass
class SkylightItem:
    """Skylight item with real API timestamps"""

    id: Optional[int]
    skylight_id: str
    list_id: str
    name: str
    checked: bool
    # Real timestamps from API
    skylight_created_at: Optional[datetime] = None
    skylight_updated_at: Optional[datetime] = None
    # Sync state
    last_synced_at: Optional[datetime] = None


@dataclass
class ItemLink:
    """Link between Paprika and Skylight items"""

    id: Optional[int]
    paprika_item_id: int
    skylight_item_id: int
    linked_at: Optional[datetime]
    confidence_score: float = 1.0
    paprika_item: Optional[PaprikaItem] = None
    skylight_item: Optional[SkylightItem] = None

    def require_items(self) -> Tuple[PaprikaItem, SkylightItem]:
        """Return both linked items, raising if the link was loaded without them."""
        if self.paprika_item is None or self.skylight_item is None:
            raise ValueError(f"Item link {self.id} was loaded without its items")
        return self.paprika_item, self.skylight_item


@dataclass
class SyncLogEntry:
    """Audit log entry for sync operations"""

    id: Optional[int]
    operation: str  # 'CREATE', 'UPDATE', 'DELETE', 'CONFLICT', 'LINK'
    paprika_item_id: Optional[int]
    skylight_item_id: Optional[int]
    details: str  # JSON string
    created_at: datetime


class StateManager:
    """Manages sync state using 3-table architecture with proper relationships"""

    def __init__(self, db_path: str = "sync_state.db"):
        """
        Initialize StateManager with SQLite database

        Args:
            db_path: Path to SQLite database file
        """
        self.db_path = Path(db_path)
        self._conn: Optional[sqlite3.Connection] = None
        self._initialize_database()

    @property
    def conn(self) -> sqlite3.Connection:
        """The open database connection (raises if the manager has been closed)."""
        if self._conn is None:
            raise RuntimeError("StateManager database connection is closed")
        return self._conn

    def _initialize_database(self) -> None:
        """Initialize SQLite database with new 3-table schema"""
        try:
            logger.info(f"Initializing StateManager database at {self.db_path}")

            self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row  # Enable dict-like access
            self.conn.execute("PRAGMA foreign_keys = ON")  # Enable foreign key constraints

            # Create tables
            self._create_paprika_items_table()
            self._create_skylight_items_table()
            self._create_item_links_table()
            self._create_sync_log_table()

            # Create meal tables
            self._create_paprika_meals_table()
            self._create_skylight_meals_table()
            self._create_meal_links_table()
            self._create_recipe_links_table()
            self._migrate_meal_schema()
            self._ensure_meal_indexes()

            self.conn.commit()
            logger.info("StateManager database initialized successfully")

        except Exception as e:
            logger.error(f"Failed to initialize StateManager database: {e}")
            raise

    def _create_paprika_items_table(self) -> None:
        """Create Paprika items table with synthetic timestamp management"""
        schema_sql = """
        CREATE TABLE IF NOT EXISTS paprika_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paprika_id TEXT NOT NULL UNIQUE,
            list_uid TEXT NOT NULL,
            name TEXT NOT NULL,
            checked INTEGER DEFAULT 0,  -- purchased field from API
            aisle TEXT,
            ingredient TEXT,
            -- Synthetic timestamp management
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            last_seen_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            last_modified_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            -- Sync state
            is_deleted INTEGER DEFAULT 0,
            last_synced_at DATETIME
        );

        CREATE INDEX IF NOT EXISTS idx_paprika_id ON paprika_items(paprika_id);
        CREATE INDEX IF NOT EXISTS idx_paprika_list_uid ON paprika_items(list_uid);
        CREATE INDEX IF NOT EXISTS idx_paprika_name ON paprika_items(name);
        CREATE INDEX IF NOT EXISTS idx_paprika_deleted ON paprika_items(is_deleted);
        CREATE INDEX IF NOT EXISTS idx_paprika_last_modified ON paprika_items(last_modified_at);
        """
        self.conn.executescript(schema_sql)

    def _create_skylight_items_table(self) -> None:
        """Create Skylight items table with real API timestamps"""
        schema_sql = """
        CREATE TABLE IF NOT EXISTS skylight_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            skylight_id TEXT NOT NULL UNIQUE,
            list_id TEXT NOT NULL,
            name TEXT NOT NULL,
            checked INTEGER DEFAULT 0,
            -- Real timestamps from API
            skylight_created_at DATETIME,
            skylight_updated_at DATETIME,
            -- Sync state
            last_synced_at DATETIME
        );

        CREATE INDEX IF NOT EXISTS idx_skylight_id ON skylight_items(skylight_id);
        CREATE INDEX IF NOT EXISTS idx_skylight_list_id ON skylight_items(list_id);
        CREATE INDEX IF NOT EXISTS idx_skylight_name ON skylight_items(name);
        CREATE INDEX IF NOT EXISTS idx_skylight_updated ON skylight_items(skylight_updated_at);
        """
        self.conn.executescript(schema_sql)

    def _create_item_links_table(self) -> None:
        """Create foreign key relationships between items"""
        schema_sql = """
        CREATE TABLE IF NOT EXISTS item_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paprika_item_id INTEGER NOT NULL REFERENCES paprika_items(id) ON DELETE CASCADE,
            skylight_item_id INTEGER NOT NULL REFERENCES skylight_items(id) ON DELETE CASCADE,
            linked_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            confidence_score REAL DEFAULT 1.0,  -- For fuzzy name matching
            UNIQUE(paprika_item_id, skylight_item_id)
        );

        CREATE INDEX IF NOT EXISTS idx_links_paprika ON item_links(paprika_item_id);
        CREATE INDEX IF NOT EXISTS idx_links_skylight ON item_links(skylight_item_id);
        CREATE INDEX IF NOT EXISTS idx_links_confidence ON item_links(confidence_score);
        """
        self.conn.executescript(schema_sql)

    def _create_sync_log_table(self) -> None:
        """Create sync operations log for debugging"""
        schema_sql = """
        CREATE TABLE IF NOT EXISTS sync_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operation TEXT NOT NULL,  -- 'CREATE', 'UPDATE', 'DELETE', 'CONFLICT', 'LINK'
            paprika_item_id INTEGER REFERENCES paprika_items(id),
            skylight_item_id INTEGER REFERENCES skylight_items(id),
            details TEXT,  -- JSON with before/after states
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_sync_log_operation ON sync_log(operation);
        CREATE INDEX IF NOT EXISTS idx_sync_log_created ON sync_log(created_at);
        CREATE INDEX IF NOT EXISTS idx_sync_log_paprika ON sync_log(paprika_item_id);
        CREATE INDEX IF NOT EXISTS idx_sync_log_skylight ON sync_log(skylight_item_id);
        """
        self.conn.executescript(schema_sql)

    def _create_paprika_meals_table(self) -> None:
        """Create Paprika meals table"""
        schema_sql = """
        CREATE TABLE IF NOT EXISTS paprika_meals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paprika_id TEXT NOT NULL UNIQUE,
            meal_name TEXT NOT NULL,
            meal_date TEXT NOT NULL,  -- ISO date format
            meal_type TEXT NOT NULL,  -- breakfast, lunch, dinner, snack
            recipe_uid TEXT,
            paprika_recipe_hash TEXT,
            linked_skylight_id TEXT,
            notes TEXT,
            -- Timestamps
            paprika_timestamp TEXT,  -- ISO 8601 format
            last_synced_at TEXT,     -- ISO 8601 format
            deleted INTEGER DEFAULT 0 -- Track deletions
        );

        CREATE INDEX IF NOT EXISTS idx_paprika_meals_id ON paprika_meals(paprika_id);
        CREATE INDEX IF NOT EXISTS idx_paprika_meals_date ON paprika_meals(meal_date);
        CREATE INDEX IF NOT EXISTS idx_paprika_meals_type ON paprika_meals(meal_type);
        CREATE INDEX IF NOT EXISTS idx_paprika_meals_deleted ON paprika_meals(deleted);
        """
        self.conn.executescript(schema_sql)

    def _create_skylight_meals_table(self) -> None:
        """Create Skylight meals table"""
        schema_sql = """
        CREATE TABLE IF NOT EXISTS skylight_meals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            skylight_id TEXT NOT NULL UNIQUE,
            meal_name TEXT NOT NULL,
            meal_date TEXT NOT NULL,  -- ISO date format
            meal_type TEXT NOT NULL,  -- breakfast, lunch, dinner, snack
            meal_recipe_id TEXT,
            notes TEXT,
            -- Timestamps
            skylight_timestamp TEXT, -- ISO 8601 format
            last_synced_at TEXT,     -- ISO 8601 format
            deleted INTEGER DEFAULT 0 -- Track deletions
        );

        CREATE INDEX IF NOT EXISTS idx_skylight_meals_id ON skylight_meals(skylight_id);
        CREATE INDEX IF NOT EXISTS idx_skylight_meals_date ON skylight_meals(meal_date);
        CREATE INDEX IF NOT EXISTS idx_skylight_meals_type ON skylight_meals(meal_type);
        CREATE INDEX IF NOT EXISTS idx_skylight_meals_deleted ON skylight_meals(deleted);
        """
        self.conn.executescript(schema_sql)

    def _create_meal_links_table(self) -> None:
        """Create foreign key relationships between meals"""
        schema_sql = """
        CREATE TABLE IF NOT EXISTS meal_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paprika_meal_id INTEGER NOT NULL REFERENCES paprika_meals(id) ON DELETE CASCADE,
            skylight_meal_id INTEGER NOT NULL REFERENCES skylight_meals(id) ON DELETE CASCADE,
            linked_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            confidence_score REAL DEFAULT 1.0,
            UNIQUE(paprika_meal_id, skylight_meal_id)
        );

        CREATE INDEX IF NOT EXISTS idx_meal_links_paprika ON meal_links(paprika_meal_id);
        CREATE INDEX IF NOT EXISTS idx_meal_links_skylight ON meal_links(skylight_meal_id);
        CREATE INDEX IF NOT EXISTS idx_meal_links_confidence ON meal_links(confidence_score);
        """
        self.conn.executescript(schema_sql)

    def _create_recipe_links_table(self) -> None:
        """Create Paprika->Skylight recipe mapping table"""
        schema_sql = """
        CREATE TABLE IF NOT EXISTS recipe_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paprika_recipe_uid TEXT NOT NULL UNIQUE,
            skylight_recipe_id TEXT NOT NULL,
            paprika_hash TEXT,
            last_synced_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_recipe_links_paprika_uid ON recipe_links(paprika_recipe_uid);
        CREATE INDEX IF NOT EXISTS idx_recipe_links_skylight_id ON recipe_links(skylight_recipe_id);
        """
        self.conn.executescript(schema_sql)

    def _migrate_meal_schema(self) -> None:
        """Add meal columns for newer sync behavior if missing in existing DBs."""
        self._ensure_column("paprika_meals", "paprika_recipe_hash", "TEXT")
        self._ensure_column("paprika_meals", "linked_skylight_id", "TEXT")
        self._ensure_column("skylight_meals", "meal_recipe_id", "TEXT")

    def _ensure_meal_indexes(self) -> None:
        """
        Create indexes that depend on migrated columns.
        This must run after _migrate_meal_schema for older DBs.
        """
        cursor = self.conn.cursor()
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_paprika_meals_linked_skylight_id ON paprika_meals(linked_skylight_id)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_skylight_meals_recipe_id ON skylight_meals(meal_recipe_id)"
        )

    def _ensure_column(self, table_name: str, column_name: str, column_type_sql: str) -> None:
        """Add a column if it does not exist."""
        cursor = self.conn.cursor()
        cursor.execute(f"PRAGMA table_info({table_name})")
        columns = {row["name"] for row in cursor.fetchall()}
        if column_name in columns:
            return
        cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type_sql}")

    def close(self) -> None:
        """Close database connection"""
        if self._conn:
            self._conn.close()
            self._conn = None
            logger.info("StateManager database connection closed")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    # Paprika Items Operations
    def upsert_paprika_item(self, item: ListItem, list_uid: str) -> PaprikaItem:
        """
        Insert or update Paprika item with synthetic timestamp management

        Args:
            item: ListItem from Paprika API
            list_uid: Paprika list UID

        Returns:
            PaprikaItem with synthetic timestamps
        """
        if not item.paprika_id:
            raise ValueError(f"Paprika item {item.name!r} has no paprika_id")
        try:
            cursor = self.conn.cursor()
            now = datetime.now(timezone.utc)

            # Check if item already exists
            cursor.execute(
                """
                SELECT * FROM paprika_items WHERE paprika_id = ?
            """,
                (item.paprika_id,),
            )
            existing = cursor.fetchone()

            if existing:
                # Update existing item - check if changed
                changed = existing["checked"] != item.checked or existing["name"] != item.name

                last_modified_at = now if changed else existing["last_modified_at"]

                cursor.execute(
                    """
                    UPDATE paprika_items
                    SET name = ?, checked = ?, aisle = ?, ingredient = ?,
                        last_seen_at = ?, last_modified_at = ?, is_deleted = 0
                    WHERE paprika_id = ?
                """,
                    (
                        item.name,
                        item.checked,
                        getattr(item, "aisle", None),
                        item.name.lower(),
                        now,
                        last_modified_at,
                        item.paprika_id,
                    ),
                )

                paprika_item = PaprikaItem(
                    id=existing["id"],
                    paprika_id=item.paprika_id,
                    list_uid=list_uid,
                    name=item.name,
                    checked=item.checked,
                    aisle=getattr(item, "aisle", None),
                    ingredient=item.name.lower(),
                    created_at=self._parse_datetime(existing["created_at"]),
                    last_seen_at=now,
                    last_modified_at=last_modified_at,
                    is_deleted=False,
                    last_synced_at=self._parse_datetime(existing["last_synced_at"]),
                )

                if changed:
                    self.log_sync_operation(
                        "UPDATE",
                        paprika_item_id=existing["id"],
                        details=f"Updated Paprika item: {item.name}",
                    )

            else:
                # Insert new item
                cursor.execute(
                    """
                    INSERT INTO paprika_items
                    (paprika_id, list_uid, name, checked, aisle, ingredient,
                     created_at, last_seen_at, last_modified_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        item.paprika_id,
                        list_uid,
                        item.name,
                        item.checked,
                        getattr(item, "aisle", None),
                        item.name.lower(),
                        now,
                        now,
                        now,
                    ),
                )

                paprika_item = PaprikaItem(
                    id=cursor.lastrowid,
                    paprika_id=item.paprika_id,
                    list_uid=list_uid,
                    name=item.name,
                    checked=item.checked,
                    aisle=getattr(item, "aisle", None),
                    ingredient=item.name.lower(),
                    created_at=now,
                    last_seen_at=now,
                    last_modified_at=now,
                    is_deleted=False,
                    last_synced_at=None,
                )

                self.log_sync_operation(
                    "CREATE",
                    paprika_item_id=paprika_item.id,
                    details=f"Created Paprika item: {item.name}",
                )

            self.conn.commit()
            return paprika_item

        except Exception as e:
            self.conn.rollback()
            logger.error(f"Failed to upsert Paprika item: {e}")
            raise

    def upsert_skylight_item(self, item: ListItem, list_id: str) -> SkylightItem:
        """
        Insert or update Skylight item with real API timestamps

        Args:
            item: ListItem from Skylight API
            list_id: Skylight list ID

        Returns:
            SkylightItem with real timestamps
        """
        if not item.skylight_id:
            raise ValueError(f"Skylight item {item.name!r} has no skylight_id")
        try:
            cursor = self.conn.cursor()

            # Check if item already exists
            cursor.execute(
                """
                SELECT * FROM skylight_items WHERE skylight_id = ?
            """,
                (item.skylight_id,),
            )
            existing = cursor.fetchone()

            if existing:
                # Update existing item
                cursor.execute(
                    """
                    UPDATE skylight_items
                    SET name = ?, checked = ?, skylight_created_at = ?,
                        skylight_updated_at = ?
                    WHERE skylight_id = ?
                """,
                    (
                        item.name,
                        item.checked,
                        item.skylight_timestamp,
                        item.skylight_timestamp,
                        item.skylight_id,
                    ),
                )

                skylight_item = SkylightItem(
                    id=existing["id"],
                    skylight_id=item.skylight_id,
                    list_id=list_id,
                    name=item.name,
                    checked=item.checked,
                    skylight_created_at=item.skylight_timestamp,
                    skylight_updated_at=item.skylight_timestamp,
                    last_synced_at=self._parse_datetime(existing["last_synced_at"]),
                )

                self.log_sync_operation(
                    "UPDATE",
                    skylight_item_id=existing["id"],
                    details=f"Updated Skylight item: {item.name}",
                )

            else:
                # Insert new item
                cursor.execute(
                    """
                    INSERT INTO skylight_items
                    (skylight_id, list_id, name, checked, skylight_created_at, skylight_updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                """,
                    (
                        item.skylight_id,
                        list_id,
                        item.name,
                        item.checked,
                        item.skylight_timestamp,
                        item.skylight_timestamp,
                    ),
                )

                skylight_item = SkylightItem(
                    id=cursor.lastrowid,
                    skylight_id=item.skylight_id,
                    list_id=list_id,
                    name=item.name,
                    checked=item.checked,
                    skylight_created_at=item.skylight_timestamp,
                    skylight_updated_at=item.skylight_timestamp,
                    last_synced_at=None,
                )

                self.log_sync_operation(
                    "CREATE",
                    skylight_item_id=skylight_item.id,
                    details=f"Created Skylight item: {item.name}",
                )

            self.conn.commit()
            return skylight_item

        except Exception as e:
            self.conn.rollback()
            logger.error(f"Failed to upsert Skylight item: {e}")
            raise

    def mark_unseen_paprika_items_as_deleted(self, cutoff_time: Optional[datetime] = None) -> int:
        """
        Mark Paprika items not seen recently as potentially deleted

        Args:
            cutoff_time: Items not seen after this time are marked deleted
                        (default: 1 minute ago)
        Returns:
            Number of items marked as deleted
        """
        if cutoff_time is None:
            cutoff_time = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=1)

        try:
            cursor = self.conn.cursor()
            cursor.execute(
                """
                UPDATE paprika_items
                SET is_deleted = 1
                WHERE last_seen_at < ? AND is_deleted = 0
            """,
                (cutoff_time,),
            )

            deleted_count = cursor.rowcount
            self.conn.commit()

            if deleted_count > 0:
                logger.info(
                    f"Marked {deleted_count} Paprika items as deleted (not seen since {cutoff_time})"
                )

            return deleted_count

        except Exception as e:
            self.conn.rollback()
            logger.error(f"Failed to mark unseen Paprika items: {e}")
            raise

    def retire_paprika_items(self, paprika_item_ids: List[int]) -> int:
        """
        Mark Paprika items as deleted and drop their links.

        Called once an item's disappearance from Paprika has been propagated
        to Skylight, so the same deletion isn't re-detected on every sync.
        If the item later reappears in Paprika, upsert clears is_deleted and
        the item is re-linked like any new item.

        Args:
            paprika_item_ids: Database row IDs (paprika_items.id)

        Returns:
            Number of Paprika items marked deleted
        """
        if not paprika_item_ids:
            return 0

        try:
            cursor = self.conn.cursor()
            placeholders = ",".join("?" * len(paprika_item_ids))
            cursor.execute(
                f"DELETE FROM item_links WHERE paprika_item_id IN ({placeholders})",
                paprika_item_ids,
            )
            cursor.execute(
                f"UPDATE paprika_items SET is_deleted = 1 WHERE id IN ({placeholders})",
                paprika_item_ids,
            )
            retired = cursor.rowcount
            self.conn.commit()
            return retired

        except Exception as e:
            self.conn.rollback()
            logger.error(f"Failed to retire Paprika items: {e}")
            raise

    def get_unlinked_paprika_items(self) -> List[PaprikaItem]:
        """Get Paprika items that are not linked to any Skylight items"""
        try:
            cursor = self.conn.cursor()
            cursor.execute("""
                SELECT p.* FROM paprika_items p
                LEFT JOIN item_links l ON p.id = l.paprika_item_id
                WHERE l.paprika_item_id IS NULL AND p.is_deleted = 0
            """)

            items = []
            for row in cursor.fetchall():
                items.append(self._row_to_paprika_item(row))

            return items

        except Exception as e:
            logger.error(f"Failed to get unlinked Paprika items: {e}")
            raise

    def get_unlinked_skylight_items(self) -> List[SkylightItem]:
        """Get Skylight items that are not linked to any Paprika items"""
        try:
            cursor = self.conn.cursor()
            cursor.execute("""
                SELECT s.* FROM skylight_items s
                LEFT JOIN item_links l ON s.id = l.skylight_item_id
                WHERE l.skylight_item_id IS NULL
            """)

            items = []
            for row in cursor.fetchall():
                items.append(self._row_to_skylight_item(row))

            return items

        except Exception as e:
            logger.error(f"Failed to get unlinked Skylight items: {e}")
            raise

    def get_current_unlinked_items(
        self,
        paprika_list: str,
        skylight_list: str,
        paprika_items: List[ListItem],
        skylight_items: List[ListItem],
    ) -> Tuple[List[PaprikaItem], List[SkylightItem]]:
        """Return unlinked rows that are present in the current API responses for this pair."""
        paprika_ids = {item.paprika_id for item in paprika_items if item.paprika_id}
        skylight_ids = {item.skylight_id for item in skylight_items if item.skylight_id}
        return (
            [
                item
                for item in self.get_unlinked_paprika_items()
                if item.list_uid == paprika_list and item.paprika_id in paprika_ids
            ],
            [
                item
                for item in self.get_unlinked_skylight_items()
                if item.list_id == skylight_list and item.skylight_id in skylight_ids
            ],
        )

    def create_item_link(
        self,
        paprika_item_id: Optional[int],
        skylight_item_id: Optional[int],
        confidence_score: float = 1.0,
    ) -> ItemLink:
        """
        Create a link between Paprika and Skylight items

        Args:
            paprika_item_id: ID of Paprika item
            skylight_item_id: ID of Skylight item
            confidence_score: Confidence in the match (0.0-1.0)

        Returns:
            Created ItemLink
        """
        if paprika_item_id is None or skylight_item_id is None:
            raise ValueError("Cannot link items that have not been saved to the database")
        try:
            cursor = self.conn.cursor()
            now = datetime.now(timezone.utc)

            cursor.execute(
                """
                INSERT INTO item_links (paprika_item_id, skylight_item_id, linked_at, confidence_score)
                VALUES (?, ?, ?, ?)
            """,
                (paprika_item_id, skylight_item_id, now, confidence_score),
            )

            link = ItemLink(
                id=cursor.lastrowid,
                paprika_item_id=paprika_item_id,
                skylight_item_id=skylight_item_id,
                linked_at=now,
                confidence_score=confidence_score,
            )

            self.conn.commit()

            self.log_sync_operation(
                "LINK",
                paprika_item_id=paprika_item_id,
                skylight_item_id=skylight_item_id,
                details=f"Linked items with confidence {confidence_score}",
            )

            return link

        except Exception as e:
            self.conn.rollback()
            logger.error(f"Failed to create item link: {e}")
            raise

    def get_linked_items_for_pair(
        self, paprika_list_uid: str, skylight_list_id: str
    ) -> List[ItemLink]:
        """
        Get all linked items for a specific list pair

        Args:
            paprika_list_uid: Paprika list UID
            skylight_list_id: Skylight list ID

        Returns:
            List of ItemLink objects with full item details
        """
        try:
            cursor = self.conn.cursor()
            cursor.execute(
                """
                SELECT l.*,
                       p.paprika_id, p.list_uid, p.name as p_name, p.checked as p_checked,
                       p.last_modified_at as p_modified, p.is_deleted as p_deleted,
                       s.skylight_id, s.list_id, s.name as s_name, s.checked as s_checked,
                       s.skylight_updated_at as s_updated
                FROM item_links l
                JOIN paprika_items p ON l.paprika_item_id = p.id
                JOIN skylight_items s ON l.skylight_item_id = s.id
                WHERE p.list_uid = ? AND s.list_id = ? AND p.is_deleted = 0
            """,
                (paprika_list_uid, skylight_list_id),
            )

            links = []
            for row in cursor.fetchall():
                link = ItemLink(
                    id=row["id"],
                    paprika_item_id=row["paprika_item_id"],
                    skylight_item_id=row["skylight_item_id"],
                    linked_at=self._parse_datetime(row["linked_at"]),
                    confidence_score=row["confidence_score"],
                )

                # Attach item details
                link.paprika_item = PaprikaItem(
                    id=row["paprika_item_id"],
                    paprika_id=row["paprika_id"],
                    list_uid=row["list_uid"],
                    name=row["p_name"],
                    checked=bool(row["p_checked"]),
                    last_modified_at=self._parse_datetime(row["p_modified"]),
                    is_deleted=bool(row["p_deleted"]),
                )

                link.skylight_item = SkylightItem(
                    id=row["skylight_item_id"],
                    skylight_id=row["skylight_id"],
                    list_id=row["list_id"],
                    name=row["s_name"],
                    checked=bool(row["s_checked"]),
                    skylight_updated_at=self._parse_datetime(row["s_updated"]),
                )

                links.append(link)

            return links

        except Exception as e:
            logger.error(f"Failed to get linked items for pair: {e}")
            raise

    def get_linked_items_with_conflicts(
        self, paprika_list_uid: Optional[str] = None, skylight_list_id: Optional[str] = None
    ) -> List[ItemLink]:
        """
        Get linked items where Paprika and Skylight have different checked states

        Args:
            paprika_list_uid: If given, only return conflicts for this Paprika list
            skylight_list_id: If given, only return conflicts for this Skylight list
        """
        try:
            filters = ""
            params: List[str] = []
            if paprika_list_uid is not None:
                filters += " AND p.list_uid = ?"
                params.append(paprika_list_uid)
            if skylight_list_id is not None:
                filters += " AND s.list_id = ?"
                params.append(skylight_list_id)

            cursor = self.conn.cursor()
            cursor.execute(
                """
                SELECT l.*,
                       p.name as p_name, p.checked as p_checked, p.last_modified_at as p_modified,
                       p.paprika_id as p_paprika_id, p.list_uid as p_list_uid,
                       s.name as s_name, s.checked as s_checked, s.skylight_updated_at as s_updated,
                       s.skylight_id as s_skylight_id, s.list_id as s_list_id
                FROM item_links l
                JOIN paprika_items p ON l.paprika_item_id = p.id
                JOIN skylight_items s ON l.skylight_item_id = s.id
                WHERE p.checked != s.checked AND p.is_deleted = 0
            """ + filters,
                params,
            )

            links = []
            for row in cursor.fetchall():
                link = ItemLink(
                    id=row["id"],
                    paprika_item_id=row["paprika_item_id"],
                    skylight_item_id=row["skylight_item_id"],
                    linked_at=self._parse_datetime(row["linked_at"]),
                    confidence_score=row["confidence_score"],
                )

                # Attach item details for conflict resolution
                link.paprika_item = PaprikaItem(
                    id=row["paprika_item_id"],
                    paprika_id=row["p_paprika_id"],  # Use actual paprika_id from DB
                    list_uid=row["p_list_uid"],  # Use actual list_uid from DB
                    name=row["p_name"],
                    checked=bool(row["p_checked"]),
                    last_modified_at=self._parse_datetime(row["p_modified"]),
                )

                link.skylight_item = SkylightItem(
                    id=row["skylight_item_id"],
                    skylight_id=row["s_skylight_id"],  # Use actual skylight_id from DB
                    list_id=row["s_list_id"],  # Use actual list_id from DB
                    name=row["s_name"],
                    checked=bool(row["s_checked"]),
                    skylight_updated_at=self._parse_datetime(row["s_updated"]),
                )

                links.append(link)

            return links

        except Exception as e:
            logger.error(f"Failed to get linked items with conflicts: {e}")
            raise

    def log_sync_operation(
        self,
        operation: str,
        paprika_item_id: Optional[int] = None,
        skylight_item_id: Optional[int] = None,
        details: str = "",
    ) -> None:
        """
        Log a sync operation for debugging and audit trail

        Args:
            operation: Type of operation ('CREATE', 'UPDATE', 'DELETE', 'CONFLICT', 'LINK')
            paprika_item_id: Optional Paprika item ID
            skylight_item_id: Optional Skylight item ID
            details: Additional details about the operation
        """
        try:
            cursor = self.conn.cursor()
            now = datetime.now(timezone.utc)

            cursor.execute(
                """
                INSERT INTO sync_log (operation, paprika_item_id, skylight_item_id, details, created_at)
                VALUES (?, ?, ?, ?, ?)
            """,
                (operation, paprika_item_id, skylight_item_id, details, now),
            )

            self.conn.commit()
            logger.debug(f"Logged sync operation: {operation} - {details}")

        except Exception as e:
            logger.error(f"Failed to log sync operation: {e}")
            # Don't raise - logging failures shouldn't break sync

    # Utility methods
    def _parse_datetime(self, dt_str) -> Optional[datetime]:
        """Parse datetime string to datetime object"""
        if not dt_str:
            return None
        try:
            return datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
        except:
            return None

    def _row_to_paprika_item(self, row) -> PaprikaItem:
        """Convert database row to PaprikaItem"""
        return PaprikaItem(
            id=row["id"],
            paprika_id=row["paprika_id"],
            list_uid=row["list_uid"],
            name=row["name"],
            checked=bool(row["checked"]),
            aisle=row["aisle"],
            ingredient=row["ingredient"],
            created_at=self._parse_datetime(row["created_at"]),
            last_seen_at=self._parse_datetime(row["last_seen_at"]),
            last_modified_at=self._parse_datetime(row["last_modified_at"]),
            is_deleted=bool(row["is_deleted"]),
            last_synced_at=self._parse_datetime(row["last_synced_at"]),
        )

    def _row_to_skylight_item(self, row) -> SkylightItem:
        """Convert database row to SkylightItem"""
        return SkylightItem(
            id=row["id"],
            skylight_id=row["skylight_id"],
            list_id=row["list_id"],
            name=row["name"],
            checked=bool(row["checked"]),
            skylight_created_at=self._parse_datetime(row["skylight_created_at"]),
            skylight_updated_at=self._parse_datetime(row["skylight_updated_at"]),
            last_synced_at=self._parse_datetime(row["last_synced_at"]),
        )

    def get_sync_statistics(self) -> Dict[str, Any]:
        """Get statistics about the sync state"""
        try:
            cursor = self.conn.cursor()

            # Get counts
            cursor.execute("SELECT COUNT(*) FROM paprika_items WHERE is_deleted = 0")
            paprika_count = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM skylight_items")
            skylight_count = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM item_links")
            linked_count = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM paprika_items WHERE is_deleted = 1")
            deleted_count = cursor.fetchone()[0]

            # Get recent sync activity
            cursor.execute("""
                SELECT operation, COUNT(*) as count
                FROM sync_log
                WHERE created_at > datetime('now', '-1 hour')
                GROUP BY operation
            """)
            recent_ops = dict(cursor.fetchall())

            return {
                "paprika_items": paprika_count,
                "skylight_items": skylight_count,
                "linked_items": linked_count,
                "deleted_items": deleted_count,
                "unlinked_paprika": paprika_count - linked_count,
                "unlinked_skylight": skylight_count - linked_count,
                "recent_operations": recent_ops,
                "database_path": str(self.db_path),
            }

        except Exception as e:
            logger.error(f"Failed to get sync statistics: {e}")
            return {"error": str(e)}

    # Meal Management Operations

    def save_meal(self, meal):
        """
        Save a MealItem to database

        Args:
            meal: MealItem instance to save

        Returns:
            Database ID of saved meal
        """
        try:
            cursor = self.conn.cursor()
            now = datetime.now(timezone.utc).isoformat()

            if meal.exists_in_paprika:
                # Save to paprika_meals table
                cursor.execute(
                    """
                    INSERT OR REPLACE INTO paprika_meals (
                        paprika_id, meal_name, meal_date, meal_type, recipe_uid,
                        paprika_recipe_hash, linked_skylight_id, notes,
                        paprika_timestamp, last_synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        meal.paprika_id,
                        meal.name,
                        meal.date.isoformat(),
                        meal.meal_type,
                        meal.recipe_uid,
                        meal.paprika_recipe_hash,
                        meal.skylight_id,
                        meal.notes,
                        meal.paprika_timestamp.isoformat() if meal.paprika_timestamp else None,
                        now,
                    ),
                )
                meal_id = cursor.lastrowid
                logger.debug(f"Saved Paprika meal: {meal.name} (id={meal_id})")

            if meal.exists_in_skylight:
                # Save to skylight_meals table
                cursor.execute(
                    """
                    INSERT OR REPLACE INTO skylight_meals (
                        skylight_id, meal_name, meal_date, meal_type, meal_recipe_id,
                        notes, skylight_timestamp, last_synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        meal.skylight_id,
                        meal.name,
                        meal.date.isoformat(),
                        meal.meal_type,
                        meal.skylight_recipe_id,
                        meal.notes,
                        meal.skylight_timestamp.isoformat() if meal.skylight_timestamp else None,
                        now,
                    ),
                )
                meal_id = cursor.lastrowid
                logger.debug(f"Saved Skylight meal: {meal.name} (id={meal_id})")

            self.conn.commit()
            return meal_id

        except Exception as e:
            logger.error(f"Failed to save meal: {e}")
            raise

    def get_meals(self, date_start=None, date_end=None):
        """
        Get meals from database, optionally filtered by date range

        Args:
            date_start: Start date for filtering (inclusive)
            date_end: End date for filtering (inclusive)

        Returns:
            List of MealItem objects
        """
        try:
            from .models import MealItem

            cursor = self.conn.cursor()
            meals = []

            # Build query with optional date filtering
            where_clause = "WHERE p.deleted = 0 OR s.deleted = 0"
            params = []

            if date_start:
                where_clause += " AND (p.meal_date >= ? OR s.meal_date >= ?)"
                params.extend([date_start.isoformat(), date_start.isoformat()])

            if date_end:
                where_clause += " AND (p.meal_date <= ? OR s.meal_date <= ?)"
                params.extend([date_end.isoformat(), date_end.isoformat()])

            query = f"""
                SELECT DISTINCT
                    COALESCE(p.meal_name, s.meal_name) as name,
                    COALESCE(p.meal_date, s.meal_date) as date,
                    COALESCE(p.meal_type, s.meal_type) as meal_type,
                    p.paprika_id,
                    s.skylight_id,
                    p.recipe_uid,
                    p.paprika_recipe_hash,
                    s.meal_recipe_id as skylight_recipe_id,
                    COALESCE(p.notes, s.notes) as notes,
                    p.paprika_timestamp,
                    s.skylight_timestamp
                FROM paprika_meals p
                FULL OUTER JOIN meal_links ml ON p.id = ml.paprika_meal_id
                FULL OUTER JOIN skylight_meals s ON s.id = ml.skylight_meal_id
                {where_clause}
                ORDER BY date, meal_type
            """

            cursor.execute(query, params)
            rows = cursor.fetchall()

            for row in rows:
                # Parse date
                meal_date = datetime.strptime(row["date"], "%Y-%m-%d").date()

                # Parse timestamps
                paprika_timestamp = None
                if row["paprika_timestamp"]:
                    paprika_timestamp = datetime.fromisoformat(row["paprika_timestamp"])

                skylight_timestamp = None
                if row["skylight_timestamp"]:
                    skylight_timestamp = datetime.fromisoformat(row["skylight_timestamp"])

                meal = MealItem(
                    name=row["name"],
                    date=meal_date,
                    meal_type=row["meal_type"],
                    paprika_id=row["paprika_id"],
                    skylight_id=row["skylight_id"],
                    recipe_uid=row["recipe_uid"],
                    paprika_recipe_hash=row["paprika_recipe_hash"],
                    skylight_recipe_id=row["skylight_recipe_id"],
                    notes=row["notes"],
                    paprika_timestamp=paprika_timestamp,
                    skylight_timestamp=skylight_timestamp,
                )
                meals.append(meal)

            logger.debug(f"Retrieved {len(meals)} meals from database")
            return meals

        except Exception as e:
            logger.error(f"Failed to get meals from database: {e}")
            raise

    def mark_meal_deleted(self, paprika_id=None, skylight_id=None):
        """
        Mark a meal as deleted without actually removing it from the database

        Args:
            paprika_id: Paprika meal ID to mark as deleted
            skylight_id: Skylight meal ID to mark as deleted
        """
        try:
            cursor = self.conn.cursor()
            now = datetime.now(timezone.utc).isoformat()

            if paprika_id:
                cursor.execute(
                    """
                    UPDATE paprika_meals
                    SET deleted = 1, last_synced_at = ?
                    WHERE paprika_id = ?
                """,
                    (now, paprika_id),
                )
                logger.debug(f"Marked Paprika meal as deleted: {paprika_id}")

            if skylight_id:
                cursor.execute(
                    """
                    UPDATE skylight_meals
                    SET deleted = 1, last_synced_at = ?
                    WHERE skylight_id = ?
                """,
                    (now, skylight_id),
                )
                logger.debug(f"Marked Skylight meal as deleted: {skylight_id}")

            self.conn.commit()

        except Exception as e:
            logger.error(f"Failed to mark meal as deleted: {e}")
            raise

    def get_paprika_meals_by_ids(self, paprika_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        """Get persisted Paprika meal rows keyed by Paprika meal UID."""
        if not paprika_ids:
            return {}

        placeholders = ",".join("?" for _ in paprika_ids)
        cursor = self.conn.cursor()
        cursor.execute(
            f"""
            SELECT paprika_id, meal_name, meal_date, meal_type, recipe_uid, paprika_recipe_hash,
                   linked_skylight_id, notes, paprika_timestamp, deleted
            FROM paprika_meals
            WHERE paprika_id IN ({placeholders})
            """,
            paprika_ids,
        )
        rows = cursor.fetchall()
        return {row["paprika_id"]: dict(row) for row in rows}

    def get_active_paprika_meals_in_range(self, date_start, date_end) -> Dict[str, Dict[str, Any]]:
        """Get non-deleted Paprika meal rows in date range keyed by Paprika meal UID."""
        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT paprika_id, meal_name, meal_date, meal_type, recipe_uid, paprika_recipe_hash,
                   linked_skylight_id, notes, paprika_timestamp, deleted
            FROM paprika_meals
            WHERE deleted = 0
              AND meal_date >= ?
              AND meal_date <= ?
            """,
            (date_start.isoformat(), date_end.isoformat()),
        )
        rows = cursor.fetchall()
        return {row["paprika_id"]: dict(row) for row in rows}

    def clear_meal_link_by_skylight_id(self, skylight_id: str) -> None:
        """Clear linked skylight ID from paprika_meals rows when a sitting is deleted."""
        cursor = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        cursor.execute(
            """
            UPDATE paprika_meals
            SET linked_skylight_id = NULL, last_synced_at = ?
            WHERE linked_skylight_id = ?
            """,
            (now, skylight_id),
        )
        self.conn.commit()

    def upsert_recipe_link(
        self,
        paprika_recipe_uid: str,
        skylight_recipe_id: str,
        paprika_hash: Optional[str] = None,
    ) -> RecipeSyncLink:
        """Create or update a Paprika->Skylight recipe link."""
        now = datetime.now(timezone.utc)
        cursor = self.conn.cursor()
        cursor.execute(
            """
            INSERT INTO recipe_links (paprika_recipe_uid, skylight_recipe_id, paprika_hash, last_synced_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(paprika_recipe_uid) DO UPDATE SET
                skylight_recipe_id = excluded.skylight_recipe_id,
                paprika_hash = excluded.paprika_hash,
                last_synced_at = excluded.last_synced_at
            """,
            (paprika_recipe_uid, skylight_recipe_id, paprika_hash, now.isoformat()),
        )
        self.conn.commit()
        return RecipeSyncLink(
            paprika_recipe_uid=paprika_recipe_uid,
            skylight_recipe_id=skylight_recipe_id,
            paprika_hash=paprika_hash,
            last_synced_at=now,
        )

    def get_recipe_link(self, paprika_recipe_uid: str) -> Optional[RecipeSyncLink]:
        """Get recipe link by Paprika recipe UID."""
        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT paprika_recipe_uid, skylight_recipe_id, paprika_hash, last_synced_at
            FROM recipe_links
            WHERE paprika_recipe_uid = ?
            """,
            (paprika_recipe_uid,),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return RecipeSyncLink(
            paprika_recipe_uid=row["paprika_recipe_uid"],
            skylight_recipe_id=row["skylight_recipe_id"],
            paprika_hash=row["paprika_hash"],
            last_synced_at=self._parse_datetime(row["last_synced_at"]),
        )

    def get_all_recipe_links(self) -> Dict[str, RecipeSyncLink]:
        """Get all recipe links keyed by Paprika recipe UID."""
        cursor = self.conn.cursor()
        cursor.execute("""
            SELECT paprika_recipe_uid, skylight_recipe_id, paprika_hash, last_synced_at
            FROM recipe_links
            """)
        rows = cursor.fetchall()
        links: Dict[str, RecipeSyncLink] = {}
        for row in rows:
            link = RecipeSyncLink(
                paprika_recipe_uid=row["paprika_recipe_uid"],
                skylight_recipe_id=row["skylight_recipe_id"],
                paprika_hash=row["paprika_hash"],
                last_synced_at=self._parse_datetime(row["last_synced_at"]),
            )
            links[link.paprika_recipe_uid] = link
        return links
