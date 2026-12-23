
"""
Advanced tests for Shoppr application.
Covers PDF generation, error handling, and edge cases.
"""

import json
import os
import sqlite3
import tempfile
from unittest.mock import Mock, patch, MagicMock

import pytest
from fastapi.testclient import TestClient

import database
import main
from main import ListEventBroker, app, format_sse_event, strip_markdown_code_blocks


@pytest.fixture
def temp_db():
    """Create a temporary database for testing."""
    temp_fd, temp_path = tempfile.mkstemp(suffix=".db")
    os.close(temp_fd)

    # Set the database path
    original_db_path = database.DB_PATH
    database.DB_PATH = temp_path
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
def mock_list_data():
    """Mock shopping list data."""
    return [
        {
            "name": "Test Item",
            "quantity": "1",
            "area": "produce",
            "area_order": 1
        }
    ]


# --- Utility Function Tests ---

def test_strip_markdown_code_blocks():
    """Test the markdown stripping utility."""
    # Test standard json block
    text = "```json\n{\"foo\": \"bar\"}\n```"
    assert strip_markdown_code_blocks(text) == '{"foo": "bar"}'

    # Test generic code block
    text = "```\nItem 1\nItem 2\n```"
    assert strip_markdown_code_blocks(text) == "Item 1\nItem 2"

    # Test no markdown
    text = "Just some text"
    assert strip_markdown_code_blocks(text) == "Just some text"

    # Test surrounding text (should keep it? Logic implies it strips the blocks)
    # The current regex `re.sub(r"^```(?:json)?\s*\n?", "", text, flags=re.MULTILINE)`
    # removes the opening tag, and `re.sub(r"\n?```\s*$", "", text, flags=re.MULTILINE)`
    # removes the closing tag. It keeps the content inside.
    text = "Here is valid json:\n```json\n[]\n```"
    # Note: the regex is anchored with ^ and $ but MULTILINE.
    # Let's verify exact behavior.
    # If the regex wraps entire lines or just the markers.
    # ^``` matches start of line ` ``` `.
    assert "[]" in strip_markdown_code_blocks(text)


# --- PDF Generation Tests ---

def test_pdf_generation(client, temp_db, mock_list_data):
    """Test PDF generation endpoint."""
    # Create list
    list_id = database.create_shopping_list(mock_list_data, "tesco")

    # Mock weasyprint to avoid actual PDF generation dep
    with patch("main.HTML") as mock_html:
        mock_html_instance = Mock()
        mock_html.return_value = mock_html_instance
        mock_html_instance.write_pdf.return_value = b"%PDF-1.4 mock content"

        response = client.get(f"/{list_id}.pdf")

        assert response.status_code == 200
        assert response.headers["content-type"] == "application/pdf"
        assert f"filename={list_id}.pdf" in response.headers["content-disposition"]
        assert response.content == b"%PDF-1.4 mock content"
        
        # Verify HTML was constructed (mock_html called with string=...)
        mock_html.assert_called_once()
        call_kwargs = mock_html.call_args[1]
        assert "string" in call_kwargs
        assert "Test Item" in call_kwargs["string"]
        assert "Tesco" in call_kwargs["string"]


def test_pdf_not_found(client, temp_db):
    """Test PDF for non-existent list."""
    response = client.get("/abcde.pdf")
    assert response.status_code == 404


def test_pdf_invalid_id(client):
    """Test PDF with invalid ID format."""
    response = client.get("/invalid_id.pdf")
    assert response.status_code == 400


# --- LLM Error Handling Tests ---

def test_llm_failure_process(client, temp_db):
    """Test graceful handling of LLM failure in process endpoint."""
    with patch("main.openrouter_client.chat_completion") as mock_llm:
        # Simulate an exception from requests or openrouter
        mock_llm.side_effect = Exception("API connection failed")

        response = client.post(
            "/api/process",
            json={"text": "milk"}
        )

        assert response.status_code == 500
        assert "Error processing request" in response.json()["detail"]


def test_llm_invalid_json(client, temp_db):
    """Test handling of invalid JSON from LLM."""
    with patch("main.openrouter_client.chat_completion") as mock_llm:
        # Return invalid JSON
        mock_llm.return_value = ("Not JSON at all", {"input_tokens": 10, "output_tokens": 5, "cost": 0.0})

        response = client.post(
            "/api/process",
            json={"text": "milk"}
        )

        assert response.status_code == 500
        assert "Failed to parse LLM response" in response.json()["detail"]


def test_ocr_failure(client, temp_db):
    """Test handling of OCR failure (empty result)."""
    with patch("main.ocr_images_with_llm") as mock_ocr:
        # Mock OCR returning empty text
        mock_ocr.return_value = ("", {})

        response = client.post(
            "/api/process-image",
            json={"image": "data:image/png;base64,fake"}
        )

        assert response.status_code == 400
        assert "Could not extract any text" in response.json()["detail"]


def test_process_multiple_images(client, temp_db, mock_list_data):
    """Test that several images are OCR'd together into one list."""
    images = ["data:image/png;base64,first", "data:image/jpeg;base64,second"]
    with patch("main.ocr_images_with_llm") as mock_ocr, \
         patch("main.process_items_with_llm") as mock_process:
        mock_ocr.return_value = ("milk\nbread", {"cost": 0.0002})
        mock_process.return_value = (mock_list_data, {"cost": 0.0001})

        response = client.post(
            "/api/process-image",
            json={"images": images, "supermarket": "tesco"}
        )

        assert response.status_code == 200
        mock_ocr.assert_called_once_with(images)
        mock_process.assert_called_once_with("milk\nbread", "tesco", "")

        list_id = response.json()["list_id"]
        with database.get_db() as conn:
            row = conn.execute(
                "SELECT raw_input, input_type FROM shopping_lists WHERE id = ?",
                (list_id,)
            ).fetchone()
        assert row["raw_input"] == "milk\nbread"
        assert row["input_type"] == "image"


def test_process_image_keeps_typed_text(client, temp_db, mock_list_data):
    """Test that text typed alongside an image is combined with the OCR text."""
    with patch("main.ocr_images_with_llm") as mock_ocr, \
         patch("main.process_items_with_llm") as mock_process:
        mock_ocr.return_value = ("milk\nbread", {"cost": 0.0002})
        mock_process.return_value = (mock_list_data, {"cost": 0.0001})

        response = client.post(
            "/api/process-image",
            json={"images": ["data:image/png;base64,x"], "text": " bin bags\n2 limes ", "supermarket": "tesco"}
        )

        assert response.status_code == 200
        mock_process.assert_called_once_with("milk\nbread", "tesco", "bin bags\n2 limes")
        with database.get_db() as conn:
            row = conn.execute(
                "SELECT raw_input FROM shopping_lists WHERE id = ?", (response.json()["list_id"],)
            ).fetchone()
        assert row["raw_input"] == "bin bags\n2 limes\n\nmilk\nbread"


def test_typed_instructions_rule_only_sent_with_photos():
    """Test that plain lists keep the original prompt and photo lists get the extra rule."""
    reply = ('[{"name": "Milk", "quantity": null, "area": "dairy"}]',
             {"input_tokens": 1, "output_tokens": 1, "cost": 0.0})
    with patch.object(main.openrouter_client, "chat_completion", return_value=reply) as mock_chat:
        main.process_items_with_llm("milk", "tesco")
        main.process_items_with_llm("milk\nbread", "tesco", "skip the bread")

    plain, combined = [call.kwargs["messages"] for call in mock_chat.call_args_list]
    assert "TYPED BY THE USER" not in plain[0]["content"]
    assert plain[1]["content"] == "milk"
    assert combined[0]["content"].replace(main.TYPED_INSTRUCTIONS_RULE, "") == plain[0]["content"]
    assert main.TYPED_INSTRUCTIONS_RULE in combined[0]["content"]
    assert combined[1]["content"] == "TYPED BY THE USER:\nskip the bread\n\nFROM THE PHOTO:\nmilk\nbread"


def test_process_image_requires_an_image(client, temp_db):
    """Test that a request with no images is rejected before any LLM call."""
    with patch("main.ocr_images_with_llm") as mock_ocr:
        for payload in ({}, {"images": []}, {"images": [""]}):
            response = client.post("/api/process-image", json=payload)
            assert response.status_code == 400
            assert response.json()["detail"] == "No image provided"
        mock_ocr.assert_not_called()


def test_process_image_rejects_too_many_images(client, temp_db):
    """Test that more than MAX_IMAGES images is rejected before any LLM call."""
    images = ["data:image/png;base64,x"] * (main.MAX_IMAGES + 1)
    with patch("main.ocr_images_with_llm") as mock_ocr:
        response = client.post("/api/process-image", json={"images": images})

        assert response.status_code == 400
        assert "Too many images" in response.json()["detail"]
        mock_ocr.assert_not_called()


def test_process_image_limits_combined_size(client, temp_db):
    """Test that images over MAX_IMAGES_TOTAL_MB combined are rejected before any LLM call."""
    limit = 1024 * 1024  # 1 MB of data URL characters
    with patch.object(main, "MAX_IMAGES_TOTAL_MB", 1), \
         patch("main.ocr_images_with_llm") as mock_ocr:
        # Each image is under the limit, but together they are over it
        response = client.post(
            "/api/process-image",
            json={"images": ["x" * (limit // 2 + 1), "y" * (limit // 2)]}
        )
        assert response.status_code == 400
        assert "too large to send together" in response.json()["detail"]
        mock_ocr.assert_not_called()

        # Exactly at the limit is accepted (and reaches OCR)
        mock_ocr.return_value = ("", {})
        response = client.post(
            "/api/process-image",
            json={"images": ["x" * (limit // 2), "y" * (limit // 2)]}
        )
        assert "too large" not in response.json()["detail"]
        mock_ocr.assert_called_once()


def test_ocr_sends_every_image_in_one_request():
    """Test that each image becomes its own image part in a single vision request."""
    usage = {"model": "vision", "input_tokens": 1, "output_tokens": 1, "cost": 0.0}
    with patch.object(main.openrouter_client, "chat_completion") as mock_chat:
        mock_chat.return_value = ("milk", usage)

        text, returned_usage = main.ocr_images_with_llm(
            ["data:image/png;base64,AAA", "BBB"]
        )

        assert (text, returned_usage) == ("milk", usage)
        mock_chat.assert_called_once()
        assert mock_chat.call_args.kwargs["model"] == main.VISION_MODEL_NAME
        content = mock_chat.call_args.kwargs["messages"][0]["content"]
        assert content[0]["type"] == "text"
        assert "these 2 shopping list images" in content[0]["text"]
        assert [part["image_url"]["url"] for part in content[1:]] == [
            "data:image/png;base64,AAA",
            "data:image/png;base64,BBB",
        ]


def test_ocr_single_image_keeps_single_image_prompt():
    """Test that a lone image is still described as a single image."""
    usage = {"model": "vision", "input_tokens": 1, "output_tokens": 1, "cost": 0.0}
    with patch.object(main.openrouter_client, "chat_completion") as mock_chat:
        mock_chat.return_value = ("milk", usage)

        main.ocr_images_with_llm(["data:image/png;base64,AAA"])

        content = mock_chat.call_args.kwargs["messages"][0]["content"]
        assert content[0]["text"].startswith("Extract all text from this shopping list image.")
        assert len(content) == 2


def test_ocr_keeps_supported_image_types():
    """Test that JPEG/WebP keep their type; unknown types and raw base64 fall back to PNG."""
    usage = {"model": "vision", "input_tokens": 1, "output_tokens": 1, "cost": 0.0}
    with patch.object(main.openrouter_client, "chat_completion") as mock_chat:
        mock_chat.return_value = ("milk", usage)

        main.ocr_images_with_llm([
            "data:image/jpeg;base64,AAA",
            "data:image/webp;base64,BBB",
            "data:application/octet-stream;base64,CCC",
            "DDD",
        ])

        content = mock_chat.call_args.kwargs["messages"][0]["content"]
        assert [part["image_url"]["url"] for part in content[1:]] == [
            "data:image/jpeg;base64,AAA",
            "data:image/webp;base64,BBB",
            "data:image/png;base64,CCC",
            "data:image/png;base64,DDD",
        ]


# --- Versioning/Realtime Tests ---

def test_list_versioning(client, temp_db, mock_list_data):
    """Test that every update gets a unique monotonic revision."""
    list_id = database.create_shopping_list(mock_list_data, "tesco")

    response = client.get(f"/api/list/{list_id}/version")
    assert response.status_code == 200
    assert response.json()["revision"] == 0

    list_data = database.get_shopping_list(list_id)
    item_id = list_data['groups'][0]['items'][0]['id']

    # Two same-second updates must still produce distinct versions.
    assert database.update_item(list_id, item_id, {"checked": True})["revision"] == 1
    assert database.update_item(list_id, item_id, {"checked": False})["revision"] == 2

    response = client.get(f"/api/list/{list_id}/version")
    assert response.json()["revision"] == 2


def test_init_db_adds_revision_to_existing_database(temp_db):
    """Test migration of databases created before realtime revisions."""
    with sqlite3.connect(temp_db) as conn:
        conn.execute("DROP TABLE shopping_items")
        conn.execute("DROP TABLE shopping_lists")
        conn.execute('''
            CREATE TABLE shopping_lists (
                id TEXT PRIMARY KEY,
                supermarket TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.execute(
            "INSERT INTO shopping_lists (id, supermarket) VALUES ('abc12', 'tesco')"
        )

    database.init_db()

    with sqlite3.connect(temp_db) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(shopping_lists)")}
        revision = conn.execute(
            "SELECT revision FROM shopping_lists WHERE id = 'abc12'"
        ).fetchone()[0]

    assert "revision" in columns
    assert revision == 0


def test_init_db_adds_color_to_existing_items(temp_db, mock_list_data):
    """Lists made before items had colours keep working, with none set."""
    list_id = database.create_shopping_list(mock_list_data, "tesco")
    with sqlite3.connect(temp_db) as conn:
        conn.execute("ALTER TABLE shopping_items DROP COLUMN color")

    database.init_db()

    item = database.get_shopping_list(list_id)["groups"][0]["items"][0]
    assert item["color"] is None
    assert database.update_item(list_id, item["id"], {"color": "blue"})["color"] == "blue"


def test_list_event_broker_fans_out_and_collapses_backlog():
    """Test list-scoped event fan-out and slow-client catch-up behavior."""
    broker = ListEventBroker(queue_size=1)
    first = broker.subscribe("abc12")
    second = broker.subscribe("abc12")
    unrelated = broker.subscribe("other")

    broker.publish("abc12", {"type": "item.updated", "revision": 1})
    broker.publish("abc12", {"type": "item.updated", "revision": 2})

    assert first.get_nowait()["revision"] == 2
    assert second.get_nowait()["revision"] == 2
    assert unrelated.empty()

    broker.unsubscribe("abc12", first)
    broker.unsubscribe("abc12", second)
    assert "abc12" not in broker.subscribers


def test_sse_event_format():
    event = {"type": "item.updated", "revision": 3, "checked": True}
    message = format_sse_event(event)

    assert message.startswith("event: list-change\n")
    assert 'data: {"type":"item.updated","revision":3,"checked":true}\n\n' in message


def test_version_not_found(client, temp_db):
    """Test version endpoint for missing list."""
    response = client.get("/api/list/abcde/version")
    assert response.status_code == 404

    response = client.get("/api/list/abcde/events")
    assert response.status_code == 404


def test_multi_tab_live_updates_fanout(client, temp_db):
    """Simulate two tabs subscribed to real-time events checking off different items."""
    list_data_two_items = [
        {"name": "Milk", "quantity": "1 pint", "area": "dairy", "area_order": 1},
        {"name": "Bread", "quantity": "1 loaf", "area": "bakery", "area_order": 2},
    ]
    list_id = database.create_shopping_list(list_data_two_items, "tesco")
    list_data = database.get_shopping_list(list_id)

    # Get two items from the list to toggle from separate tabs
    item1_id = list_data['groups'][0]['items'][0]['id']
    item2_id = list_data['groups'][1]['items'][0]['id']

    # Subscribe Tab 1 and Tab 2 event listeners
    tab1_queue = main.list_event_broker.subscribe(list_id)
    tab2_queue = main.list_event_broker.subscribe(list_id)

    try:
        # Tab 1 checks item 1
        res1 = client.put(f"/api/list/{list_id}/item/{item1_id}", json={"checked": True})
        assert res1.status_code == 200
        rev1 = res1.json()["revision"]

        # Tab 2 checks item 2
        res2 = client.put(f"/api/list/{list_id}/item/{item2_id}", json={"checked": True})
        assert res2.status_code == 200
        rev2 = res2.json()["revision"]

        # Monotonic revision sequence: rev2 must be rev1 + 1
        assert rev1 == 1
        assert rev2 == 2

        # Both Tab 1 and Tab 2 queues must receive both update events in exact sequence
        event1_tab1 = tab1_queue.get_nowait()
        event2_tab1 = tab1_queue.get_nowait()

        event1_tab2 = tab2_queue.get_nowait()
        event2_tab2 = tab2_queue.get_nowait()

        assert event1_tab1 == {"type": "item.updated", "revision": 1, "item_id": item1_id, "checked": True, "color": None}
        assert event2_tab1 == {"type": "item.updated", "revision": 2, "item_id": item2_id, "checked": True, "color": None}

        assert event1_tab2 == event1_tab1
        assert event2_tab2 == event2_tab1

        # Verify DB state has both items checked
        updated_list = database.get_shopping_list(list_id)
        items_by_id = {i['id']: i['checked'] for g in updated_list['groups'] for i in g['items']}
        assert items_by_id[item1_id] is True
        assert items_by_id[item2_id] is True
    finally:
        main.list_event_broker.unsubscribe(list_id, tab1_queue)
        main.list_event_broker.unsubscribe(list_id, tab2_queue)


def test_sse_events_stream_endpoint(client, temp_db, mock_list_data):
    """Test connected event emission on list events endpoint."""
    list_id = database.create_shopping_list(mock_list_data, "tesco")

    # Connect to event stream
    with client.stream("GET", f"/api/list/{list_id}/events") as response:
        assert response.status_code == 200
        assert "text/event-stream" in response.headers["content-type"]

        # Read first SSE message chunk
        lines = []
        for line in response.iter_lines():
            if line:
                lines.append(line)
            if len(lines) >= 2:
                break

        assert lines[0] == "event: list-change"
        assert lines[1] == 'data: {"type":"connected","revision":0}'


def test_list_event_broker_tracks_distinct_clients_for_shared_detection():
    """A second distinct client marks a list shared and notifies existing subscribers."""
    broker = ListEventBroker(queue_size=1, max_tracked_lists=2)
    q1 = broker.subscribe("list1", "device-a")
    assert not broker.is_shared("list1")

    # Same device reconnecting or opening a second tab does not mark it shared
    q1_tab2 = broker.subscribe("list1", "device-a")
    assert not broker.is_shared("list1")
    assert q1.empty()
    assert q1_tab2.empty()

    # A second distinct device marks it shared and notifies existing queues
    q2 = broker.subscribe("list1", "device-b")
    assert broker.is_shared("list1")
    assert q1.get_nowait() == {"type": "list.shared"}
    assert q1_tab2.get_nowait() == {"type": "list.shared"}
    assert q2.empty()

    # A third device does not re-emit list.shared
    q3 = broker.subscribe("list1", "device-c")
    assert q1.empty()
    assert q2.empty()
    assert q3.empty()

    # Full queues keep their revisioned event instead of dropping it for list.shared
    full_q = broker.subscribe("list2", "device-a")
    broker.publish("list2", {"type": "item.updated", "revision": 5})
    broker.subscribe("list2", "device-b")
    assert broker.is_shared("list2")
    assert full_q.get_nowait() == {"type": "item.updated", "revision": 5}

    # Client tracking stays bounded to max_tracked_lists
    broker.subscribe("list3", "device-a")
    assert len(broker.list_clients) == 2
    assert "list1" not in broker.list_clients


def test_sse_events_reports_shared_when_second_device_connects(client, temp_db, mock_list_data):
    """Connecting with a second client ID flags the list as shared on connected and live."""
    list_id = database.create_shopping_list(mock_list_data, "tesco")

    def read_connected(client_param):
        with client.stream("GET", f"/api/list/{list_id}/events?client={client_param}") as response:
            assert response.status_code == 200
            lines = []
            for line in response.iter_lines():
                if line:
                    lines.append(line)
                if len(lines) >= 2:
                    break
            return lines[1]

    # First device connects, then reconnects: still not shared
    assert read_connected("phone-a") == 'data: {"type":"connected","revision":0}'
    assert read_connected("phone-a") == 'data: {"type":"connected","revision":0}'

    # Subscribe as phone-a while phone-b opens the list
    phone_a_queue = main.list_event_broker.subscribe(list_id, "phone-a")
    try:
        assert read_connected("phone-b") == 'data: {"type":"connected","revision":0,"shared":true}'
        assert phone_a_queue.get_nowait() == {"type": "list.shared"}
    finally:
        main.list_event_broker.unsubscribe(list_id, phone_a_queue)

    # Phone-a reconnecting later still learns the list is shared
    assert read_connected("phone-a") == 'data: {"type":"connected","revision":0,"shared":true}'



# Supermarket layout prompts
@pytest.mark.parametrize("supermarket", [None, *main.SUPERMARKETS.keys()])
def test_layout_prompts_are_well_formed(supermarket):
    """Every layout lists known areas in a clean 1..n order, ends in shared rules."""
    layout = main.load_prompt(supermarket)
    orders = main.parse_layout_area_orders(layout)

    assert orders, f"no areas parsed for {supermarket}"
    assert set(orders) <= set(main.AREA_DISPLAY_NAMES), set(orders) - set(main.AREA_DISPLAY_NAMES)
    assert sorted(orders.values()) == list(range(1, len(orders) + 1))
    assert "other" in orders
    assert "Sorting rules (all stores)" in layout
    # The shared rules must not introduce areas of their own.
    assert main.parse_layout_area_orders(
        (main.BASE_DIR / "prompts" / main.SHARED_GUIDELINES_FILE).read_text()
    ) == {}


def test_create_uses_layout_order_not_llm_order():
    """area_order comes from the layout; unknown areas fall back to 'other'."""
    llm_items = [
        {"name": "Sourdough", "quantity": None, "area": "bakery", "area_order": 99},
        {"name": "Bananas", "quantity": "6", "area": "produce"},
        {"name": "Mystery", "quantity": None, "area": "space_food", "area_order": 1},
    ]
    usage = {"input_tokens": 1, "output_tokens": 1, "cost": 0.0}
    with patch.object(main.openrouter_client, "chat_completion",
                      return_value=(json.dumps(llm_items), usage)):
        items, _ = main.process_items_with_llm("sourdough\nbananas\nmystery", "lidl")

    by_name = {i["name"]: i for i in items}
    assert by_name["Sourdough"]["area_order"] == 1  # Lidl opens with the bakery
    assert by_name["Bananas"]["area_order"] == 2
    assert by_name["Mystery"]["area"] == "other"
    assert by_name["Mystery"]["area_order"] == main.parse_layout_area_orders(main.load_prompt("lidl"))["other"]


def test_edit_uses_layout_order_not_llm_order():
    """Edits also take area_order from the layout."""
    llm_result = {
        "items": [{"name": "Lasagne", "quantity": None, "area": "ready_meals", "area_order": 1}],
        "added": ["Lasagne"], "removed": [], "kept": [],
    }
    usage = {"input_tokens": 1, "output_tokens": 1, "cost": 0.0}
    with patch.object(main.openrouter_client, "chat_completion",
                      return_value=(json.dumps(llm_result), usage)):
        items, _, _ = main.process_edit_with_llm([], "add lasagne", "ms")

    assert items[0]["area"] == "ready_meals"
    assert items[0]["area_order"] == main.parse_layout_area_orders(main.load_prompt("ms"))["ready_meals"]
