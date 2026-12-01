"""WebSocket consumers for the lobby and individual game rooms.

Realtime fan-out uses the in-memory channel layer. Two groups exist:

* ``lobby``         - every client on the landing page; receives the list of
                      rooms that are waiting for an opponent.
* ``room_<id>``     - the (up to) two players in a single game; receives shared
                      game state and the game-over signal.

The server is authoritative: clients only send intents (``roll_dice`` /
``stage_move`` / ``unstage_move`` / ``arm_die`` / ``confirm_moves`` /
``pass_turn`` / ``fight_roll`` / ``resign``) and render whatever canonical
state the server broadcasts back.
"""
from __future__ import annotations

import asyncio
import json
import logging
from urllib.parse import parse_qs

from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings

from .store import normalize_room_id, store
from .version import current_build_id

logger = logging.getLogger(__name__)

LOBBY_GROUP = "lobby"

# How often (seconds) the turn clock is checked. The deadline itself lives
# in the room, so this only controls how close to the deadline the game
# ends.
TURN_TIMER_TICK_SECONDS = 1.0


async def _heartbeat(consumer):
    """Periodically ping a client with the current build id.

    Doubles as a keepalive and lets the client notice both a silently dropped
    connection (no ping arrives) and a server deploy (the build id changes).
    """
    try:
        while True:
            await asyncio.sleep(settings.HEARTBEAT_SECONDS)
            await consumer.send(
                text_data=json.dumps(
                    {"type": "ping", "build_id": current_build_id()}
                )
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        # Socket went away between checks; nothing useful to do here.
        return


async def _turn_timer(consumer):
    """End the game when the player who had to act ran out of time.

    The deadline lives in the room, so this only has to look it up. It runs
    for every connected client, and the store settles the room exactly
    once, so two clients watching the same room is harmless.
    """
    try:
        while True:
            await asyncio.sleep(TURN_TIMER_TICK_SECONDS)
            room = store.check_turn_timeout(consumer.room_id)
            if room is None:
                continue
            await consumer._broadcast_state()
            await consumer.channel_layer.group_send(
                consumer.group,
                {
                    "type": "game_over",
                    "winner": room.winner,
                    "reason": "timeout",
                },
            )
            return
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("the turn timer failed in room %s", consumer.room_id)
        return


async def _send_server_info(consumer):
    await consumer.send(
        text_data=json.dumps(
            {"type": "server_info", "build_id": current_build_id()}
        )
    )


def _start_heartbeat(consumer):
    consumer._heartbeat_task = asyncio.ensure_future(_heartbeat(consumer))


def _stop_heartbeat(consumer):
    task = getattr(consumer, "_heartbeat_task", None)
    if task is not None:
        task.cancel()
        consumer._heartbeat_task = None


def _start_turn_timer(consumer):
    consumer._turn_timer_task = asyncio.ensure_future(_turn_timer(consumer))


def _stop_turn_timer(consumer):
    task = getattr(consumer, "_turn_timer_task", None)
    if task is not None:
        task.cancel()
        consumer._turn_timer_task = None


class LobbyConsumer(AsyncWebsocketConsumer):
    """Pushes the live list of joinable rooms to the landing page."""

    async def connect(self):
        await self.channel_layer.group_add(LOBBY_GROUP, self.channel_name)
        await self.accept()
        await _send_server_info(self)
        await self._send_rooms()
        _start_heartbeat(self)

    async def disconnect(self, code):
        _stop_heartbeat(self)
        await self.channel_layer.group_discard(LOBBY_GROUP, self.channel_name)

    # Group event: something changed, re-read and push the fresh list.
    async def rooms_update(self, event):
        await self._send_rooms()

    async def _send_rooms(self):
        await self.send(
            text_data=json.dumps(
                {"type": "rooms", "rooms": store.waiting_rooms()}
            )
        )


class GameConsumer(AsyncWebsocketConsumer):
    """Drives a single room: seating, turns, resignation."""

    async def connect(self):
        # Canonical code: both players must land in the same channel group even
        # if one of them typed the room id in lower case.
        self.room_id = normalize_room_id(self.scope["url_route"]["kwargs"]["room_id"])
        self.group = f"room_{self.room_id}"
        self.role = None

        params = parse_qs(self.scope["query_string"].decode())
        self.token = (params.get("token") or [""])[0]

        await self.accept()

        # Announce the build id before any validation so even a rejected
        # connection (e.g. the room vanished on a redeploy) lets the client
        # detect the new build and reload instead of just erroring out.
        await _send_server_info(self)

        if not self.token:
            await self._send_error("missing token")
            await self.close()
            return

        result = store.attach(self.room_id, self.token)
        if result.room is None:
            await self._send_error("room not found")
            await self.close()
            return
        if result.role is None:
            await self._send_error("room full")
            await self.close()
            return

        self.role = result.role
        await self.channel_layer.group_add(self.group, self.channel_name)
        _start_heartbeat(self)
        _start_turn_timer(self)

        # A room whose fight was left unresolved (by an earlier server
        # error) is healed here, so a reconnecting player never comes back
        # to a fight that nobody is allowed to roll in.
        healed = store.heal_room(self.room_id)
        # A room whose clock ran out while nobody was watching is settled
        # before the client hears about it.
        expired = store.check_turn_timeout(self.room_id)

        # Private message so this client learns which side it is playing.
        await self.send(
            text_data=json.dumps(
                {"type": "welcome", "role": self.role, "room_id": self.room_id}
            )
        )

        if result.just_started:
            # A guest just filled the room: drop it from the lobby and tell both
            # players the game has begun.
            await self.channel_layer.group_send(
                LOBBY_GROUP, {"type": "rooms_update"}
            )
            await self._broadcast_state()
        elif healed or expired:
            await self._broadcast_state()
            if expired is not None:
                await self.channel_layer.group_send(
                    self.group,
                    {
                        "type": "game_over",
                        "winner": expired.winner,
                        "reason": "timeout",
                    },
                )
        else:
            # Host (or a reconnect): send the current state to this client only.
            await self._send_state_to_self()

    async def disconnect(self, code):
        _stop_heartbeat(self)
        _stop_turn_timer(self)
        if not getattr(self, "role", None):
            return
        await self.channel_layer.group_discard(self.group, self.channel_name)
        if store.handle_disconnect(self.room_id, self.role):
            await self.channel_layer.group_send(
                LOBBY_GROUP, {"type": "rooms_update"}
            )

    async def receive(self, text_data=None, bytes_data=None):
        if not self.role or not text_data:
            return
        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            return
        action = data.get("action")

        try:
            await self._dispatch(action, data)
        except Exception:
            # An internal error must not take the socket down with it: the
            # client would reconnect into the very same broken room and see a
            # frozen game. Report it and resync the room instead.
            logger.exception(
                "room action %r failed in room %s", action, self.room_id
            )
            try:
                await self._send_notice("Something went wrong. Please try again.")
                await self._broadcast_state()
            except Exception:
                logger.exception("could not report the failure in room %s", self.room_id)

    async def _dispatch(self, action, data):
        if action == "pong":
            # Client heartbeat reply; nothing to do.
            return
        if action == "roll_dice":
            if store.roll_dice(self.room_id, self.role) is not None:
                await self._broadcast_state()
        elif action == "stage_move":
            if store.stage_move(
                self.room_id, self.role, data.get("piece"), data.get("die_index")
            ) is not None:
                await self._broadcast_state()
        elif action == "unstage_move":
            if store.unstage_move(self.room_id, self.role, data.get("piece")) is not None:
                await self._broadcast_state()
        elif action == "arm_die":
            if store.arm_die(
                self.room_id, self.role, data.get("die_index")
            ) is not None:
                await self._broadcast_state()
        elif action == "confirm_moves":
            room = store.confirm_moves(self.room_id, self.role)
            if room is not None:
                await self._broadcast_state()
                if room.winner is not None:
                    await self.channel_layer.group_send(
                        self.group,
                        {
                            "type": "game_over",
                            "winner": room.winner,
                            "reason": "promotion",
                        },
                    )
        elif action == "pass_turn":
            room = store.pass_turn(self.room_id, self.role)
            if room is not None:
                await self._broadcast_state()
                if room.winner is not None:
                    await self.channel_layer.group_send(
                        self.group,
                        {
                            "type": "game_over",
                            "winner": room.winner,
                            "reason": "promotion",
                        },
                    )
        elif action == "fight_roll":
            if store.fight_roll(self.room_id, self.role) is not None:
                await self._broadcast_state()
        elif action == "resign":
            room = store.resign(self.room_id, self.role)
            if room is not None:
                await self._broadcast_state()
                await self.channel_layer.group_send(
                    self.group,
                    {
                        "type": "game_over",
                        "winner": room.winner,
                        "reason": "resign",
                    },
                )

    # -- group event handlers ---------------------------------------------
    async def state_msg(self, event):
        await self.send(
            text_data=json.dumps({"type": "state", **event["state"]})
        )

    async def game_over(self, event):
        await self.send(
            text_data=json.dumps(
                {
                    "type": "game_over",
                    "winner": event["winner"],
                    "reason": event.get("reason", "resign"),
                }
            )
        )

    # -- helpers -----------------------------------------------------------
    async def _broadcast_state(self):
        room = store.get(self.room_id)
        if room is None:
            return
        await self.channel_layer.group_send(
            self.group, {"type": "state_msg", "state": store.state_dict(room)}
        )

    async def _send_state_to_self(self):
        room = store.get(self.room_id)
        if room is None:
            return
        await self.send(
            text_data=json.dumps(
                {"type": "state", **store.state_dict(room)}
            )
        )

    async def _send_error(self, message):
        await self.send(
            text_data=json.dumps({"type": "error", "message": message})
        )

    async def _send_notice(self, message):
        """Report a recoverable problem without ending the game."""
        await self.send(
            text_data=json.dumps({"type": "notice", "message": message})
        )
