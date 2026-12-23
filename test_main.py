"""
Tests for Shoppr shopping list application.

Run with: pytest test_main.py -v
"""

import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from unittest.mock import Mock, patch, MagicMock

import pytest
from fastapi.testclient import TestClient

import database
import main
from main import app


@pytest.fixture
def temp_db():
    """Create a temporary database for testing."""
    temp_fd, temp_path = tempfile.mkstemp(suffix=".db")
    os.close(temp_fd)

    # Set the database path
    original_db_path = database.DB_PATH
    database.DB_PATH = temp_path

    # Initialize the database
    database.init_db()

    yield temp_path

    # Cleanup
    database.DB_PATH = original_db_path
    if os.path.exists(temp_path):
        os.unlink(temp_path)


@pytest.fixture
def client():
    """Create a test client for the FastAPI app."""
    return TestClient(app)


@pytest.fixture
def mock_llm_response():
    """Mock LLM response data for testing."""
    return [
        {
            "name": "Semi-skimmed milk",
            "quantity": "2L",
            "area": "dairy",
            "area_order": 3
        },
        {
            "name": "Bananas",
            "quantity": "6",
            "area": "produce",
            "area_order": 1
        },
        {
            "name": "Bread",
            "quantity": None,
            "area": "bakery",
            "area_order": 2
        }
    ]


@pytest.fixture
def mock_llm_usage():
    """Mock LLM usage stats."""
    return {
        "model": "gemini-2.5-flash-lite",
        "input_tokens": 150,
        "output_tokens": 75,
        "cost": 0.000123
    }


# Test 1: Database - Create and retrieve shopping list
def test_database_create_and_get_list(temp_db, mock_llm_response):
    """Test creating a shopping list and retrieving it from database."""
    # Create a list with raw_input and input_type
    raw_text = "Milk 2L\nBananas 6\nBread"
    list_id = database.create_shopping_list(
        mock_llm_response,
        "tesco",
        raw_input=raw_text,
        input_type="text"
    )

    # Verify list ID format (5-char alphanumeric)
    assert len(list_id) == 5
    assert list_id.isalnum()
    assert list_id.islower()

    # Retrieve the list
    list_data = database.get_shopping_list(list_id)

    assert list_data is not None
    assert list_data['list_id'] == list_id
    assert list_data['supermarket'] == 'tesco'
    assert list_data['raw_input'] == raw_text
    assert list_data['input_type'] == 'text'
    assert len(list_data['groups']) == 3  # 3 different areas

    # Verify items are grouped correctly
    areas = {group['area'] for group in list_data['groups']}
    assert areas == {'dairy', 'produce', 'bakery'}

    # Verify items are ordered by area_order
    area_orders = [group['area_order'] for group in list_data['groups']]
    assert area_orders == sorted(area_orders)  # Should be [1, 2, 3]


# Test 2: Database - Update item status
def test_database_update_item_status(temp_db, mock_llm_response):
    """Test updating checked status of items."""
    # Create a list
    list_id = database.create_shopping_list(mock_llm_response, "tesco")
    list_data = database.get_shopping_list(list_id)

    # Get first item
    first_item = list_data['groups'][0]['items'][0]
    item_id = first_item['id']

    # Initially unchecked
    assert first_item['checked'] is False

    # Update to checked
    updated = database.update_item(list_id, item_id, {"checked": True})
    assert updated == {"checked": True, "color": None, "revision": 1}

    # Verify update
    updated_list = database.get_shopping_list(list_id)
    updated_item = next(
        item for group in updated_list['groups']
        for item in group['items']
        if item['id'] == item_id
    )
    assert updated_item['checked'] is True

    # Test updating non-existent item
    assert database.update_item(list_id, 99999, {"checked": True}) is None


# Test 3: Database - Update shopping list with edit
def test_database_update_shopping_list(temp_db, mock_llm_response):
    """Test updating a shopping list with new items."""
    # Create initial list
    list_id = database.create_shopping_list(mock_llm_response, "tesco")

    # Find and check the bananas item specifically
    list_data = database.get_shopping_list(list_id)
    bananas_item = next(
        item for group in list_data['groups']
        for item in group['items']
        if 'banana' in item['name'].lower()
    )
    database.update_item(list_id, bananas_item['id'], {"checked": True})

    # New items (remove bread, add eggs, keep milk and bananas)
    new_items = [
        {
            "name": "Semi-skimmed milk",
            "quantity": "2L",
            "area": "dairy",
            "area_order": 3
        },
        {
            "name": "Bananas",
            "quantity": "6",
            "area": "produce",
            "area_order": 1
        },
        {
            "name": "Free-range eggs",
            "quantity": "12",
            "area": "dairy",
            "area_order": 3
        }
    ]

    changes = {
        "kept": ["Semi-skimmed milk", "Bananas"],
        "added": ["Free-range eggs"],
        "removed": ["Bread"]
    }

    # Update list
    revision = database.update_shopping_list(list_id, new_items, changes)
    assert revision == 2

    # Verify update
    updated_list = database.get_shopping_list(list_id)
    all_items = [
        item for group in updated_list['groups']
        for item in group['items']
    ]

    # Should have 3 items now
    assert len(all_items) == 3

    # Bananas should still be checked (preserved status)
    bananas_item = next(item for item in all_items if 'banana' in item['name'].lower())
    assert bananas_item['checked'] is True

    # New eggs should be unchecked
    eggs_item = next(item for item in all_items if 'eggs' in item['name'].lower())
    assert eggs_item['checked'] is False


def test_database_edit_keeps_item_ids(temp_db):
    """An offline phone's saved ticks are addressed by id, so edits must keep ids."""
    def item(name, quantity=None, area="dairy", area_order=3):
        return {"name": name, "quantity": quantity, "area": area, "area_order": area_order}

    def items_by_order(list_id):
        return [i for g in database.get_shopping_list(list_id)["groups"] for i in g["items"]]

    list_id = database.create_shopping_list(
        [item("Milk"), item("Eggs"), item("Milk", "oat"), item("Butter")], "tesco"
    )
    milk, eggs, oat_milk, butter = items_by_order(list_id)
    database.update_item(list_id, oat_milk["id"], {"checked": True})

    database.update_shopping_list(
        list_id, [item("Cheese"), item("milk", "2L"), item("Milk", "oat"), item("Eggs")], {}
    )

    cheese, new_milk, new_oat_milk, new_eggs = items_by_order(list_id)
    assert (new_milk["id"], new_milk["name"], new_milk["quantity"]) == (milk["id"], "milk", "2L")
    assert (new_oat_milk["id"], new_oat_milk["checked"]) == (oat_milk["id"], True)
    assert new_eggs["id"] == eggs["id"]
    assert not new_milk["checked"] and not cheese["checked"]
    assert cheese["id"] not in {milk["id"], eggs["id"], oat_milk["id"], butter["id"]}

    # A tick saved before the edit still lands; one for a removed item does not
    assert database.update_item(list_id, eggs["id"], {"checked": True}) is not None
    assert database.update_item(list_id, butter["id"], {"checked": True}) is None


def test_database_edit_matches_duplicate_names_by_quantity(temp_db):
    """With two items of the same name, the one that stays keeps its own id."""
    def milk(quantity):
        return {"name": "Milk", "quantity": quantity, "area": "dairy", "area_order": 3}

    def items(list_id):
        return [i for g in database.get_shopping_list(list_id)["groups"] for i in g["items"]]

    list_id = database.create_shopping_list([milk("1L"), milk("2L")], "tesco")
    one_litre, two_litre = items(list_id)

    # Exact matches are claimed before a changed quantity takes what's left
    database.update_shopping_list(list_id, [milk("3L"), milk("2l ")], {})
    assert [(i["id"], i["quantity"]) for i in items(list_id)] == [
        (one_litre["id"], "3L"), (two_litre["id"], "2l ")
    ]

    database.update_shopping_list(list_id, [milk("2L")], {})
    assert [i["id"] for i in items(list_id)] == [two_litre["id"]]

    # A tick saved offline for the removed item doesn't land on the other one
    assert database.update_item(list_id, one_litre["id"], {"checked": True}) is None
    assert not items(list_id)[0]["checked"]


# Test 4: API - Process text endpoint
def test_api_process_text(client, temp_db, mock_llm_response, mock_llm_usage):
    """Test the /api/process endpoint for text input."""
    with patch('main.process_items_with_llm') as mock_process:
        mock_process.return_value = (mock_llm_response, mock_llm_usage)

        response = client.post(
            "/api/process",
            json={
                "text": "milk\nbread\nbananas",
                "supermarket": "tesco"
            }
        )

        assert response.status_code == 200
        data = response.json()

        # Verify response structure
        assert 'list_id' in data
        assert len(data['list_id']) == 5
        assert data['supermarket'] == 'tesco'
        assert data['supermarket_display'] == 'Tesco'
        assert data['revision'] == 0
        assert 'groups' in data
        assert len(data['groups']) == 3

        # Verify metadata includes usage stats
        assert 'meta' in data
        assert 'planning' in data['meta']
        assert data['meta']['planning']['cost'] == 0.000123

        # Verify LLM was called correctly
        mock_process.assert_called_once_with("milk\nbread\nbananas", "tesco")


# Test 5: API - Process image endpoint
def test_api_process_image(client, temp_db, mock_llm_response, mock_llm_usage):
    """Test the /api/process-image endpoint for OCR + categorization."""
    mock_ocr_usage = {
        "model": "gemini-2.5-flash",
        "input_tokens": 1200,
        "output_tokens": 50,
        "cost": 0.000456
    }

    with patch('main.ocr_images_with_llm') as mock_ocr, \
         patch('main.process_items_with_llm') as mock_process:

        mock_ocr.return_value = ("milk\nbread\nbananas", mock_ocr_usage)
        mock_process.return_value = (mock_llm_response, mock_llm_usage)

        # Fake base64 image
        fake_image = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="

        response = client.post(
            "/api/process-image",
            json={
                "image": fake_image,
                "supermarket": "tesco"
            }
        )

        assert response.status_code == 200
        data = response.json()

        # Verify response includes both OCR and planning metadata
        assert 'meta' in data
        assert 'ocr' in data['meta']
        assert 'planning' in data['meta']
        assert data['meta']['ocr']['cost'] == 0.000456
        assert data['meta']['planning']['cost'] == 0.000123

        # Verify OCR was called with the single (legacy "image" field) image
        mock_ocr.assert_called_once_with([fake_image])


# Test 6: API - Edit list endpoint
def test_api_edit_list(client, temp_db, mock_llm_response, mock_llm_usage):
    """Test the /api/list/{list_id}/edit endpoint for natural language editing."""
    # First create a list
    list_id = database.create_shopping_list(mock_llm_response, "tesco")

    # Mock edited items (added salmon, removed bread)
    edited_items = [
        {
            "name": "Semi-skimmed milk",
            "quantity": "2L",
            "area": "dairy",
            "area_order": 3
        },
        {
            "name": "Bananas",
            "quantity": "6",
            "area": "produce",
            "area_order": 1
        },
        {
            "name": "Salmon fillets",
            "quantity": "400g",
            "area": "meat",
            "area_order": 4
        }
    ]

    changes = {
        "kept": ["Semi-skimmed milk", "Bananas"],
        "added": ["Salmon fillets"],
        "removed": ["Bread"]
    }

    with patch('main.process_edit_with_llm') as mock_edit:
        mock_edit.return_value = (edited_items, changes, mock_llm_usage)

        response = client.post(
            f"/api/list/{list_id}/edit",
            json={
                "text": "remove bread, add salmon fillets 400g"
            }
        )

        assert response.status_code == 200
        data = response.json()

        # Verify changes are included in response
        assert 'changes' in data
        assert data['changes']['added'] == ["Salmon fillets"]
        assert data['changes']['removed'] == ["Bread"]
        assert data['changes']['kept'] == ["Semi-skimmed milk", "Bananas"]

        # Verify metadata
        assert 'meta' in data
        assert 'edit' in data['meta']
        assert data['revision'] == 1


# Test 7: API - Get list endpoint
def test_api_get_list(client, temp_db, mock_llm_response):
    """Test the /api/list/{list_id} endpoint."""
    # Create a list
    list_id = database.create_shopping_list(mock_llm_response, "sainsburys")

    # Get the list via API
    response = client.get(f"/api/list/{list_id}")

    assert response.status_code == 200
    data = response.json()

    assert data['list_id'] == list_id
    assert data['supermarket'] == 'sainsburys'
    assert data['supermarket_display'] == "Sainsbury's"
    assert len(data['groups']) == 3

    # Test non-existent list
    response = client.get("/api/list/zzzzz")
    assert response.status_code == 404


# Test 8: API - Update item status endpoint
def test_api_update_item(client, temp_db, mock_llm_response):
    """Test the /api/list/{list_id}/item/{item_id} endpoint."""
    # Create a list
    list_id = database.create_shopping_list(mock_llm_response, "tesco")
    list_data = database.get_shopping_list(list_id)
    item_id = list_data['groups'][0]['items'][0]['id']
    event_queue = main.list_event_broker.subscribe(list_id)

    # Check the item
    try:
        response = client.put(
            f"/api/list/{list_id}/item/{item_id}",
            json={"checked": True}
        )
        event = event_queue.get_nowait()
    finally:
        main.list_event_broker.unsubscribe(list_id, event_queue)

    assert response.status_code == 200
    assert response.json()['success'] is True
    assert response.json()['revision'] == 1
    assert event == {
        "type": "item.updated",
        "revision": 1,
        "item_id": item_id,
        "checked": True,
        "color": None,
    }

    # Verify it was updated
    list_data = database.get_shopping_list(list_id)
    updated_item = next(
        item for group in list_data['groups']
        for item in group['items']
        if item['id'] == item_id
    )
    assert updated_item['checked'] is True

    # Test invalid item
    response = client.put(
        f"/api/list/{list_id}/item/99999",
        json={"checked": True}
    )
    assert response.status_code == 404


def test_api_color_item(client, temp_db, mock_llm_response):
    """Colours and ticks change independently, and events carry both."""
    list_id = database.create_shopping_list(mock_llm_response, "tesco")
    item_id = database.get_shopping_list(list_id)["groups"][0]["items"][0]["id"]
    url = f"/api/list/{list_id}/item/{item_id}"

    def saved():
        item = client.get(f"/api/list/{list_id}").json()["groups"][0]["items"][0]
        return item["checked"], item["color"]

    event_queue = main.list_event_broker.subscribe(list_id)
    try:
        assert client.put(url, json={"color": "blue"}).json()["revision"] == 1
        assert saved() == (False, "blue")
        assert client.put(url, json={"checked": True}).status_code == 200
        assert saved() == (True, "blue")
        event_queue.get_nowait()
        assert event_queue.get_nowait() == {
            "type": "item.updated", "revision": 2, "item_id": item_id, "checked": True, "color": "blue",
        }
    finally:
        main.list_event_broker.unsubscribe(list_id, event_queue)

    for bad in ({"color": "beige"}, {"checked": None}, {}):
        assert client.put(url, json=bad).status_code == 422
    assert saved() == (True, "blue")

    assert client.put(url, json={"color": None}).status_code == 200
    assert saved() == (True, None)


def test_coloring_keeps_a_tick_made_at_the_same_moment(temp_db, monkeypatch):
    """Someone ticks the item just before a colour change to it is written."""
    list_id = database.create_shopping_list(
        [{"name": "Milk", "area": "dairy", "area_order": 3}], "tesco"
    )
    item_id = database.get_shopping_list(list_id)["groups"][0]["items"][0]["id"]
    real_get_db = database.get_db

    class InterruptedConnection:
        """Lets another shopper's tick in ahead of the first write."""
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            if sql.split()[0] == "UPDATE":
                monkeypatch.setattr(database, "get_db", real_get_db)
                database.update_item(list_id, item_id, {"checked": True})
                self.execute = self.conn.execute
            return self.conn.execute(sql, *args)

        def commit(self):
            self.conn.commit()

    @contextmanager
    def interrupted_get_db():
        with real_get_db() as conn:
            yield InterruptedConnection(conn)

    monkeypatch.setattr(database, "get_db", interrupted_get_db)
    updated = database.update_item(list_id, item_id, {"color": "blue"})

    assert updated == {"checked": True, "color": "blue", "revision": 2}
    item = database.get_shopping_list(list_id)["groups"][0]["items"][0]
    assert (item["checked"], item["color"]) == (True, "blue")


def test_colors_survive_edits_and_a_change_of_supermarket(temp_db):
    list_id = database.create_shopping_list(
        [{"name": "Milk", "area": "dairy", "area_order": 3}], "tesco"
    )
    item_id = database.get_shopping_list(list_id)["groups"][0]["items"][0]["id"]
    database.update_item(list_id, item_id, {"color": "yellow"})

    database.update_shopping_list(list_id, [
        {"name": "Bread", "area": "bakery", "area_order": 2},
        {"name": "Milk", "quantity": "2L", "area": "dairy", "area_order": 3},
    ], {})
    items = {i["name"]: i for g in database.get_shopping_list(list_id)["groups"] for i in g["items"]}
    assert (items["Milk"]["color"], items["Bread"]["color"]) == ("yellow", None)

    database.recategorise_list(list_id, "aldi", [
        {"id": i["id"], "area": "other", "area_order": 9, "item_order": n}
        for n, i in enumerate(items.values())
    ])
    items = {i["name"]: i for g in database.get_shopping_list(list_id)["groups"] for i in g["items"]}
    assert items["Milk"]["color"] == "yellow"


# Test 9: Slug validation
def test_slug_validation():
    """Test the is_valid_slug function."""
    # Valid slugs
    assert main.is_valid_slug("abc12") is True
    assert main.is_valid_slug("zzz99") is True
    assert main.is_valid_slug("00000") is True

    # Invalid slugs
    assert main.is_valid_slug("ABC12") is False  # uppercase
    assert main.is_valid_slug("abc-2") is False  # hyphen
    assert main.is_valid_slug("abc_2") is False  # underscore
    assert main.is_valid_slug("abcd") is False   # too short
    assert main.is_valid_slug("abcdef") is False # too long
    assert main.is_valid_slug("") is False       # empty


# Test 10: Error handling - Invalid supermarket
def test_api_invalid_supermarket(client, temp_db, mock_llm_response, mock_llm_usage):
    """Test that invalid supermarket values are rejected."""
    with patch('main.process_items_with_llm') as mock_process:
        mock_process.return_value = (mock_llm_response, mock_llm_usage)

        response = client.post(
            "/api/process",
            json={
                "text": "milk\nbread",
                "supermarket": "invalid_store"
            }
        )

        assert response.status_code == 400
        assert "Invalid supermarket" in response.json()['detail']


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


# Changing a list's supermarket
def _item_ids_by_name(list_id):
    data = database.get_shopping_list(list_id)
    return {
        item['name']: item
        for group in data['groups']
        for item in group['items']
    }


def _llm_areas(items_by_name, areas_by_name):
    """Build a fake LLM recategorise response as a JSON string."""
    return json.dumps([
        {"id": items_by_name[name]['id'], "area": area}
        for name, area in areas_by_name.items()
    ])


def test_api_change_supermarket_resorts_in_place(client, temp_db, mock_llm_response, mock_llm_usage):
    """Changing supermarket re-sorts items, keeps ids and ticks, and bumps the revision."""
    list_id = database.create_shopping_list(mock_llm_response, None)
    before = _item_ids_by_name(list_id)
    database.update_item(list_id, before['Bananas']['id'], {"checked": True})

    llm_answer = _llm_areas(before, {
        "Semi-skimmed milk": "dairy",
        "Bananas": "produce",
        "Bread": "bakery",
    })
    with patch.object(main.openrouter_client, 'chat_completion',
                      return_value=(llm_answer, mock_llm_usage)) as mock_chat:
        response = client.put(f"/api/list/{list_id}/supermarket", json={"supermarket": "waitrose"})

    assert response.status_code == 200
    mock_chat.assert_called_once()
    assert "Waitrose" in mock_chat.call_args.kwargs['messages'][0]['content']

    data = response.json()
    assert data['supermarket'] == 'waitrose'
    assert data['supermarket_display'] == 'Waitrose'
    assert data['revision'] == 2  # one tick + one re-sort
    assert 'recategorise' in data['meta']
    assert [g['area'] for g in data['groups']] == ['produce', 'bakery', 'dairy']

    after = _item_ids_by_name(list_id)
    assert {n: i['id'] for n, i in after.items()} == {n: i['id'] for n, i in before.items()}
    assert after['Bananas']['checked'] is True
    assert database.get_shopping_list(list_id)['supermarket'] == 'waitrose'


def test_api_change_supermarket_uses_layout_order(client, temp_db, mock_llm_usage):
    """Area order comes from the chosen layout, not from the LLM."""
    items = [
        {"name": "Frozen peas", "quantity": None, "area": "frozen", "area_order": 6},
        {"name": "Basmati rice", "quantity": None, "area": "pantry", "area_order": 7},
    ]
    list_id = database.create_shopping_list(items, None)
    before = _item_ids_by_name(list_id)

    # Waitrose puts frozen (14) after world_foods (7).
    llm_answer = _llm_areas(before, {"Frozen peas": "frozen", "Basmati rice": "world_foods"})
    with patch.object(main.openrouter_client, 'chat_completion',
                      return_value=(llm_answer, mock_llm_usage)):
        response = client.put(f"/api/list/{list_id}/supermarket", json={"supermarket": "waitrose"})

    assert response.status_code == 200
    assert [g['area'] for g in response.json()['groups']] == ['world_foods', 'frozen']


def test_api_change_supermarket_falls_back_to_other(client, temp_db, mock_llm_response, mock_llm_usage):
    """A skipped item or unknown area goes to 'other' when most items are usable."""
    list_id = database.create_shopping_list(mock_llm_response, None)
    before = _item_ids_by_name(list_id)

    llm_answer = json.dumps([
        {"id": before['Semi-skimmed milk']['id'], "area": "dairy"},
        {"id": before['Bananas']['id'], "area": "produce"},
        {"id": before['Bread']['id'], "area": "not_an_area"},
    ])
    with patch.object(main.openrouter_client, 'chat_completion',
                      return_value=(llm_answer, mock_llm_usage)):
        response = client.put(f"/api/list/{list_id}/supermarket", json={"supermarket": "tesco"})

    assert response.status_code == 200
    groups = {g['area']: [i['name'] for i in g['items']] for g in response.json()['groups']}
    assert groups['other'] == ['Bread']


def test_api_change_supermarket_rejects_bad_llm_output(client, temp_db, mock_llm_response, mock_llm_usage):
    """Mostly unusable LLM output returns 500 and leaves the list unchanged."""
    list_id = database.create_shopping_list(mock_llm_response, None)
    before = database.get_shopping_list(list_id)

    with patch.object(main.openrouter_client, 'chat_completion',
                      return_value=('[{"id": 99999, "area": "dairy"}]', mock_llm_usage)):
        response = client.put(f"/api/list/{list_id}/supermarket", json={"supermarket": "tesco"})
    assert response.status_code == 500

    with patch.object(main.openrouter_client, 'chat_completion',
                      return_value=('not json', mock_llm_usage)):
        response = client.put(f"/api/list/{list_id}/supermarket", json={"supermarket": "tesco"})
    assert response.status_code == 500

    after = database.get_shopping_list(list_id)
    assert after['supermarket'] is None
    assert after['revision'] == before['revision']
    assert after['groups'] == before['groups']


def test_api_change_supermarket_same_value_skips_llm(client, temp_db, mock_llm_response):
    """Choosing the current supermarket again doesn't call the LLM."""
    list_id = database.create_shopping_list(mock_llm_response, "tesco")

    with patch.object(main.openrouter_client, 'chat_completion') as mock_chat:
        response = client.put(f"/api/list/{list_id}/supermarket", json={"supermarket": "tesco"})

    assert response.status_code == 200
    mock_chat.assert_not_called()
    assert response.json()['revision'] == 0


def test_api_change_supermarket_to_any(client, temp_db, mock_llm_response, mock_llm_usage):
    """Setting null switches the list back to the generic layout."""
    list_id = database.create_shopping_list(mock_llm_response, "tesco")
    before = _item_ids_by_name(list_id)
    llm_answer = _llm_areas(before, {
        "Semi-skimmed milk": "dairy",
        "Bananas": "produce",
        "Bread": "bakery",
    })

    with patch.object(main.openrouter_client, 'chat_completion',
                      return_value=(llm_answer, mock_llm_usage)) as mock_chat:
        response = client.put(f"/api/list/{list_id}/supermarket", json={"supermarket": None})

    assert response.status_code == 200
    assert "Generic Supermarket Layout" in mock_chat.call_args.kwargs['messages'][0]['content']
    assert response.json()['supermarket'] is None
    assert response.json()['supermarket_display'] is None


def test_api_change_supermarket_validation(client, temp_db, mock_llm_response):
    """Bad slug, unknown supermarket and missing list are rejected before any LLM call."""
    list_id = database.create_shopping_list(mock_llm_response, None)

    with patch.object(main.openrouter_client, 'chat_completion') as mock_chat:
        assert client.put("/api/list/BAD!/supermarket", json={"supermarket": "tesco"}).status_code == 400
        assert client.put(f"/api/list/{list_id}/supermarket", json={"supermarket": "costco"}).status_code == 400
        assert client.put("/api/list/zzzzz/supermarket", json={"supermarket": "tesco"}).status_code == 404
    mock_chat.assert_not_called()
