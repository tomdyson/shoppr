import os
import secrets
import sqlite3
import string
from contextlib import contextmanager
from typing import List, Optional

# Characters for generating short slugs (alphanumeric, no ambiguous chars)
SLUG_CHARS = string.ascii_lowercase + string.digits
SLUG_LENGTH = 5


def generate_slug() -> str:
    """Generate a random 5-character alphanumeric slug."""
    return ''.join(secrets.choice(SLUG_CHARS) for _ in range(SLUG_LENGTH))

# Get database path from environment variable, default to local directory
DB_PATH = os.getenv('DB_PATH', 'shopping.db')

# Ensure the directory exists
if os.path.dirname(DB_PATH):
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        conn.execute('''
        CREATE TABLE IF NOT EXISTS shopping_lists (
            id TEXT PRIMARY KEY,
            supermarket TEXT,
            raw_input TEXT,
            input_type TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            revision INTEGER NOT NULL DEFAULT 0
        )
        ''')

        # Ensure versioning and raw_input columns exist (migration for existing DBs)
        cursor = conn.execute('PRAGMA table_info(shopping_lists)')
        columns = {row[1] for row in cursor.fetchall()}
        if 'updated_at' not in columns:
            # SQLite doesn't support non-constant defaults in ALTER TABLE
            conn.execute('ALTER TABLE shopping_lists ADD COLUMN updated_at TIMESTAMP')
            # Update existing rows to set the timestamp
            conn.execute('UPDATE shopping_lists SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL')
        if 'revision' not in columns:
            conn.execute(
                'ALTER TABLE shopping_lists ADD COLUMN revision INTEGER NOT NULL DEFAULT 0'
            )
        if 'raw_input' not in columns:
            conn.execute('ALTER TABLE shopping_lists ADD COLUMN raw_input TEXT')
        if 'input_type' not in columns:
            conn.execute('ALTER TABLE shopping_lists ADD COLUMN input_type TEXT')

        conn.execute('''
        CREATE TABLE IF NOT EXISTS shopping_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            list_id TEXT NOT NULL,
            name TEXT NOT NULL,
            area TEXT NOT NULL,
            area_order INTEGER NOT NULL,
            item_order INTEGER NOT NULL,
            quantity TEXT,
            checked BOOLEAN DEFAULT FALSE,
            color TEXT,
            FOREIGN KEY (list_id) REFERENCES shopping_lists (id)
        )
        ''')

        # Ensure the color column exists (migration for existing DBs)
        cursor = conn.execute('PRAGMA table_info(shopping_items)')
        if 'color' not in {row[1] for row in cursor.fetchall()}:
            conn.execute('ALTER TABLE shopping_items ADD COLUMN color TEXT')

        conn.execute('''
        CREATE INDEX IF NOT EXISTS idx_items_list_id
        ON shopping_items(list_id)
        ''')

        conn.execute('''
        CREATE INDEX IF NOT EXISTS idx_items_order
        ON shopping_items(area_order, item_order)
        ''')

        conn.commit()


def create_shopping_list(
    items: List[dict],
    supermarket: Optional[str] = None,
    raw_input: Optional[str] = None,
    input_type: Optional[str] = None
) -> str:
    """Create a new shopping list with items."""
    list_id = generate_slug()

    with get_db() as conn:
        conn.execute(
            'INSERT INTO shopping_lists (id, supermarket, raw_input, input_type) VALUES (?, ?, ?, ?)',
            (list_id, supermarket, raw_input, input_type)
        )

        for i, item in enumerate(items):
            conn.execute('''
            INSERT INTO shopping_items
            (list_id, name, area, area_order, item_order, quantity, checked)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (
                list_id,
                item['name'],
                item['area'],
                item['area_order'],
                i,
                item.get('quantity'),
                False
            ))

        conn.commit()

    return list_id


def get_shopping_list(list_id: str) -> Optional[dict]:
    """Get a shopping list with all items grouped by area."""
    with get_db() as conn:
        # Check if list exists and get supermarket
        list_row = conn.execute(
            'SELECT id, supermarket, raw_input, input_type, updated_at, revision FROM shopping_lists WHERE id = ?',
            (list_id,)
        ).fetchone()

        if not list_row:
            return None

        # Get all items ordered by area_order then item_order
        items = conn.execute('''
        SELECT id, name, area, area_order, quantity, checked, color
        FROM shopping_items
        WHERE list_id = ?
        ORDER BY area_order, item_order
        ''', (list_id,)).fetchall()

        # Group items by area
        groups = {}
        for item in items:
            area = item['area']
            if area not in groups:
                groups[area] = {
                    'area': area,
                    'area_order': item['area_order'],
                    'items': []
                }
            groups[area]['items'].append({
                'id': item['id'],
                'name': item['name'],
                'quantity': item['quantity'],
                'checked': bool(item['checked']),
                'color': item['color']
            })

        # Sort groups by area_order and convert to list
        sorted_groups = sorted(groups.values(), key=lambda g: g['area_order'])

        return {
            'list_id': list_row['id'],
            'supermarket': list_row['supermarket'],
            'raw_input': list_row['raw_input'],
            'input_type': list_row['input_type'],
            'updated_at': list_row['updated_at'],
            'revision': list_row['revision'],
            'groups': sorted_groups
        }


def update_item(list_id: str, item_id: int, changes: dict) -> Optional[dict]:
    """
    Change an item's checked status, colour or both.

    Args:
        list_id: The list the item belongs to
        item_id: The item to update
        changes: New values for 'checked' and/or 'color' (None clears the colour)

    Returns:
        The item's resulting checked and color, with the list's new revision,
        or None if the item isn't on the list
    """
    with get_db() as conn:
        # Write only what changed, before reading anything, so that someone else's
        # change to the item's other field at the same moment is never undone.
        fields = [field for field in ('checked', 'color') if field in changes]
        updated = conn.execute(
            f"UPDATE shopping_items SET {', '.join(f'{field} = ?' for field in fields)} "
            'WHERE id = ? AND list_id = ?',
            (*(changes[field] for field in fields), item_id, list_id)
        )
        if not updated.rowcount:
            return None

        item = conn.execute(
            'SELECT checked, color FROM shopping_items WHERE id = ?',
            (item_id,)
        ).fetchone()
        # Increment the revision in the same transaction as the item change.
        conn.execute(
            '''
            UPDATE shopping_lists
            SET updated_at = CURRENT_TIMESTAMP, revision = revision + 1
            WHERE id = ?
            ''',
            (list_id,)
        )
        revision = conn.execute(
            'SELECT revision FROM shopping_lists WHERE id = ?',
            (list_id,)
        ).fetchone()['revision']
        conn.commit()
        return {'checked': bool(item['checked']), 'color': item['color'], 'revision': revision}


def get_list_progress(list_id: str) -> Optional[dict]:
    """Get the progress (checked/total) for a list."""
    with get_db() as conn:
        result = conn.execute('''
        SELECT
            COUNT(*) as total,
            SUM(CASE WHEN checked THEN 1 ELSE 0 END) as checked
        FROM shopping_items
        WHERE list_id = ?
        ''', (list_id,)).fetchone()

        if result['total'] == 0:
            return None

        return {
            'total': result['total'],
            'checked': result['checked'] or 0
        }


def get_list_version(list_id: str) -> Optional[str]:
    """Get just the updated_at timestamp for polling."""
    with get_db() as conn:
        result = conn.execute(
            'SELECT updated_at FROM shopping_lists WHERE id = ?',
            (list_id,)
        ).fetchone()

        if not result:
            return None
        return result['updated_at']


def get_list_revision(list_id: str) -> Optional[int]:
    """Get the monotonic revision used for realtime synchronization."""
    with get_db() as conn:
        result = conn.execute(
            'SELECT revision FROM shopping_lists WHERE id = ?',
            (list_id,)
        ).fetchone()

        if not result:
            return None
        return result['revision']


def _match_item_ids(existing_items: List[sqlite3.Row], new_items: List[dict]) -> List[Optional[int]]:
    """
    Find which existing item, if any, each new item continues.

    A list can hold two items of the same name, such as 1L and 2L of milk, so
    items with the same name and quantity are paired first. What is left is
    paired by name alone, which covers a changed quantity.
    """
    def name_and_quantity(item):
        return item['name'].strip().lower(), str(item['quantity'] or '').strip().lower()

    def name_only(item):
        return item['name'].strip().lower()

    new_items = [{'name': item['name'], 'quantity': item.get('quantity')} for item in new_items]
    unmatched = list(existing_items)
    matched_ids: List[Optional[int]] = [None] * len(new_items)

    for key in (name_and_quantity, name_only):
        for i, item in enumerate(new_items):
            if matched_ids[i] is not None:
                continue
            match = next((row for row in unmatched if key(row) == key(item)), None)
            if match is not None:
                matched_ids[i] = match['id']
                unmatched.remove(match)

    return matched_ids


def update_shopping_list(list_id: str, new_items: List[dict], changes: dict) -> Optional[int]:
    """
    Update a shopping list with new items, keeping the ids, checked status and
    colours of items whose names still match.

    Ids must survive an edit: phones that are offline hold ticks to send later,
    addressed by item id.

    Args:
        list_id: The list ID to update
        new_items: List of new items from LLM with name, quantity, area, area_order
        changes: Dict with 'kept', 'added', 'removed' item names for tracking

    Returns:
        The resulting list revision if successful, otherwise None
    """
    with get_db() as conn:
        # Verify list exists
        list_row = conn.execute(
            'SELECT id FROM shopping_lists WHERE id = ?',
            (list_id,)
        ).fetchone()

        if not list_row:
            return None

        existing_items = conn.execute('''
        SELECT id, name, quantity FROM shopping_items WHERE list_id = ? ORDER BY item_order
        ''', (list_id,)).fetchall()
        kept_ids = _match_item_ids(existing_items, new_items)

        for i, item in enumerate(new_items):
            if kept_ids[i] is not None:
                conn.execute('''
                UPDATE shopping_items
                SET name = ?, area = ?, area_order = ?, item_order = ?, quantity = ?
                WHERE id = ?
                ''', (
                    item['name'],
                    item['area'],
                    item['area_order'],
                    i,
                    item.get('quantity'),
                    kept_ids[i]
                ))
                continue

            conn.execute('''
            INSERT INTO shopping_items
            (list_id, name, area, area_order, item_order, quantity, checked)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (
                list_id,
                item['name'],
                item['area'],
                item['area_order'],
                i,
                item.get('quantity'),
                False
            ))

        # Whatever was not matched is no longer on the list
        for existing in existing_items:
            if existing['id'] not in kept_ids:
                conn.execute('DELETE FROM shopping_items WHERE id = ?', (existing['id'],))

        # Increment the revision in the same transaction as the list change.
        conn.execute(
            '''
            UPDATE shopping_lists
            SET updated_at = CURRENT_TIMESTAMP, revision = revision + 1
            WHERE id = ?
            ''',
            (list_id,)
        )
        revision = conn.execute(
            'SELECT revision FROM shopping_lists WHERE id = ?',
            (list_id,)
        ).fetchone()['revision']

        conn.commit()
        return revision


def recategorise_list(
    list_id: str,
    supermarket: Optional[str],
    assignments: List[dict],
) -> Optional[int]:
    """
    Change a list's supermarket and move its existing items into new areas.

    Items are updated in place, so their ids and checked status are kept.

    Args:
        list_id: The list ID to update
        supermarket: The new supermarket key, or None for any supermarket
        assignments: One dict per item with id, area, area_order and item_order

    Returns:
        The resulting list revision if successful, otherwise None
    """
    with get_db() as conn:
        list_row = conn.execute(
            'SELECT id FROM shopping_lists WHERE id = ?',
            (list_id,)
        ).fetchone()

        if not list_row:
            return None

        for assignment in assignments:
            conn.execute(
                '''
                UPDATE shopping_items
                SET area = ?, area_order = ?, item_order = ?
                WHERE id = ? AND list_id = ?
                ''',
                (
                    assignment['area'],
                    assignment['area_order'],
                    assignment['item_order'],
                    assignment['id'],
                    list_id,
                )
            )

        conn.execute(
            '''
            UPDATE shopping_lists
            SET supermarket = ?, updated_at = CURRENT_TIMESTAMP, revision = revision + 1
            WHERE id = ?
            ''',
            (supermarket, list_id)
        )
        revision = conn.execute(
            'SELECT revision FROM shopping_lists WHERE id = ?',
            (list_id,)
        ).fetchone()['revision']

        conn.commit()
        return revision
