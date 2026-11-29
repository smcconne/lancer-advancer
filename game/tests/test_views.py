"""HTTP view tests: lobby page, room creation, game page."""
import json
import re

from django.test import SimpleTestCase

from game.store import ROOM_ID_ALPHABET, ROOM_ID_LENGTH, store


class ViewTests(SimpleTestCase):
    def setUp(self):
        store.reset()

    def test_lobby_renders(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Lancer Advancer")

    def test_host_creates_room(self):
        response = self.client.post("/host", {"token": "host-token"})
        self.assertEqual(response.status_code, 200)
        room_id = json.loads(response.content)["room_id"]

        room = store.get(room_id)
        self.assertIsNotNone(room)
        self.assertEqual(room.host_token, "host-token")
        self.assertEqual(room.status, "waiting")

    def test_host_creates_short_readable_room_id(self):
        response = self.client.post("/host", {"token": "host-token"})
        room_id = json.loads(response.content)["room_id"]

        self.assertEqual(len(room_id), ROOM_ID_LENGTH)
        self.assertTrue(set(room_id) <= set(ROOM_ID_ALPHABET))
        self.assertEqual(room_id, room_id.upper())

    def test_host_requires_token(self):
        response = self.client.post("/host", {})
        self.assertEqual(response.status_code, 400)

    def test_host_rejects_get(self):
        response = self.client.get("/host")
        self.assertEqual(response.status_code, 405)

    def test_game_page_renders(self):
        response = self.client.get("/abc123")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ABC123")
        self.assertContains(response, "<canvas")

    def test_game_page_uppercases_room_id(self):
        # Players type room codes by hand; the canonical code is used for the
        # page and for the room's WebSocket URL.
        response = self.client.get("/k7qm")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "K7QM")

    def test_room_lookup_is_case_insensitive(self):
        response = self.client.post("/host", {"token": "host-token"})
        room_id = json.loads(response.content)["room_id"]

        self.assertIsNotNone(store.get(room_id.lower()))
        self.assertIsNotNone(store.get(" " + room_id.lower() + " "))
        self.assertTrue(re.fullmatch(r"[A-Z0-9]+", room_id))
