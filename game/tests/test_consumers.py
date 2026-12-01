"""WebSocket consumer tests: seating, random first turn, moves, resignation.

These wrap ``URLRouter`` directly (bypassing the origin validator used in
production) and run on a single event loop so the in-memory channel layer can
route messages between the two players.
"""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import time

from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator

from game import game_logic as gl
from game.routing import websocket_urlpatterns
from game.store import store


def build_app():
    return URLRouter(websocket_urlpatterns)


async def recv_until(comm, msg_type, timeout=2):
    """Read messages until one of ``msg_type`` arrives."""
    while True:
        msg = await comm.receive_json_from(timeout=timeout)
        if msg.get("type") == msg_type:
            return msg


class GameConsumerTests(IsolatedAsyncioTestCase):
    def setUp(self):
        store.reset()

    async def _connect(self, room_id, token):
        comm = WebsocketCommunicator(
            build_app(), f"/ws/room/{room_id}/?token={token}"
        )
        connected, _ = await comm.connect()
        self.assertTrue(connected)
        return comm

    async def _start_game(self):
        """Create a room, connect host + guest, return (host, guest, playing
        state as seen on the guest socket)."""
        room = store.create_room("host-token")
        host = await self._connect(room.id, "host-token")
        # Host: welcome + waiting state.
        self.assertEqual((await recv_until(host, "welcome"))["role"], "host")
        await recv_until(host, "state")

        guest = await self._connect(room.id, "guest-token")
        self.assertEqual((await recv_until(guest, "welcome"))["role"], "guest")
        playing = await recv_until(guest, "state")
        # Host also receives the game-start broadcast.
        await recv_until(host, "state")
        return room, host, guest, playing

    async def test_host_then_guest_starts_game(self):
        _, host, guest, playing = await self._start_game()
        self.assertEqual(playing["status"], "playing")
        self.assertIn(playing["turn"], ("host", "guest"))
        self.assertEqual(playing["phase"], "roll")
        self.assertIsNone(playing["dice"])
        self.assertEqual(playing["staged"], [])
        self.assertFalse(playing["can_confirm"])
        self.assertFalse(playing["can_pass"])
        self.assertIsNone(playing["last_mover"])
        self.assertIsNone(playing["moved_piece"])
        self.assertFalse(playing["no_legal_move"])
        self.assertIsNone(playing["move_from"])
        self.assertEqual(playing["previews"], [])
        self.assertEqual(playing["path"], [])
        # Both sides start with four disks along their own bottom-left row.
        self.assertEqual(
            playing["disks"]["host"],
            [[3, 0], [3, 1], [3, 2], [3, 3]],
        )
        self.assertEqual(
            playing["disks"]["guest"],
            [[0, 5], [0, 4], [0, 3], [0, 2]],
        )
        await host.disconnect()
        await guest.disconnect()

    async def test_roll_dice_enters_selection_phase(self):
        _, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest

        with patch("game.game_logic.roll_dice", return_value=[4, 2]):
            await comm.send_json_to({"action": "roll_dice"})
            state = await recv_until(host, "state")
            await recv_until(guest, "state")  # opponent sees it too

        self.assertEqual(state["turn"], mover)
        self.assertEqual(state["phase"], "select")
        self.assertEqual(state["dice"], [4, 2])
        self.assertEqual(state["staged"], [])
        self.assertFalse(state["can_pass"])
        self.assertFalse(state["can_confirm"])
        self.assertEqual(state["last_mover"], mover)
        self.assertFalse(state["no_legal_move"])
        self.assertEqual(len(state["previews"]), 4)
        self.assertTrue(all(len(p["dice"]) == 2 for p in state["previews"]))

        await host.disconnect()
        await guest.disconnect()

    async def test_stage_and_confirm_advances_and_alternates(self):
        _, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest

        with patch("game.game_logic.roll_dice", return_value=[4, 3]):
            await comm.send_json_to({"action": "roll_dice"})
            await recv_until(host, "state")
            await recv_until(guest, "state")

        await comm.send_json_to({"action": "stage_move", "piece": 0, "die_index": 0})
        await recv_until(host, "state")
        await recv_until(guest, "state")
        await comm.send_json_to({"action": "stage_move", "piece": 2, "die_index": 1})
        staged_state = await recv_until(host, "state")
        await recv_until(guest, "state")
        self.assertTrue(staged_state["can_confirm"])

        await comm.send_json_to({"action": "confirm_moves"})
        state = await recv_until(host, "state")
        await recv_until(guest, "state")

        self.assertEqual(state["phase"], "roll")
        self.assertEqual(state["turn"], "guest" if mover == "host" else "host")
        self.assertIsNone(state["dice"])

        expected_indices = list(gl.START_INDICES)
        expected_indices[0] = gl.advance(expected_indices[0], 4)
        expected_indices[2] = gl.advance(expected_indices[2], 3)
        expected_disks = [
            list(gl.canonical_position(mover, idx))
            for idx in expected_indices
        ]
        self.assertEqual(state["disks"][mover], expected_disks)

        await host.disconnect()
        await guest.disconnect()

    async def test_arm_die_tells_the_opponent_which_die_is_in_hand(self):
        room, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest
        idle = guest if mover == "host" else host
        idle_role = "guest" if mover == "host" else "host"

        with patch("game.game_logic.roll_dice", return_value=[4, 2]):
            await comm.send_json_to({"action": "roll_dice"})
            rolled = await recv_until(host, "state")
            await recv_until(guest, "state")

        # Nothing is in hand yet.
        self.assertIsNone(rolled["armed_dice"][mover])
        self.assertIsNone(rolled["armed_dice"][idle_role])

        # Picking a die up tells the other player which die is in hand.
        await comm.send_json_to({"action": "arm_die", "die_index": 0})
        state = await recv_until(idle, "state")
        await recv_until(comm, "state")
        self.assertEqual(state["armed_dice"][mover], 0)
        self.assertIsNone(state["armed_dice"][idle_role])

        # The player who is not on turn cannot arm a die.
        await idle.send_json_to({"action": "arm_die", "die_index": 1})
        self.assertTrue(await idle.receive_nothing(timeout=0.3))

        # An unknown die index is rejected.
        await comm.send_json_to({"action": "arm_die", "die_index": 7})
        self.assertTrue(await comm.receive_nothing(timeout=0.3))

        # Putting the die back down clears it again.
        await comm.send_json_to({"action": "arm_die", "die_index": -1})
        state = await recv_until(idle, "state")
        await recv_until(comm, "state")
        self.assertIsNone(state["armed_dice"][mover])

        # A die that still sits on a piece is not in hand.
        await comm.send_json_to({"action": "stage_move", "piece": 2, "die_index": 1})
        state = await recv_until(idle, "state")
        await recv_until(comm, "state")
        self.assertEqual(state["staged"], [[2, 1]])
        self.assertIsNone(store.arm_die(room.id, mover, 1))

        # Picking that die back up releases it first, so the arm is accepted.
        await comm.send_json_to({"action": "unstage_move", "piece": 2})
        state = await recv_until(idle, "state")
        await recv_until(comm, "state")
        self.assertEqual(state["staged"], [])
        await comm.send_json_to({"action": "arm_die", "die_index": 1})
        state = await recv_until(idle, "state")
        await recv_until(comm, "state")
        self.assertEqual(state["armed_dice"][mover], 1)

        # Staging the die in hand puts it back on a piece, so it is no longer
        # in hand.
        await comm.send_json_to({"action": "stage_move", "piece": 3, "die_index": 1})
        state = await recv_until(idle, "state")
        await recv_until(comm, "state")
        self.assertEqual(state["staged"], [[3, 1]])
        self.assertIsNone(state["armed_dice"][mover])

        await host.disconnect()
        await guest.disconnect()

    async def test_state_version_increases_each_accepted_turn(self):
        _, host, guest, playing = await self._start_game()
        first_version = playing["version"]
        self.assertIsInstance(first_version, int)

        mover = playing["turn"]
        comm = host if mover == "host" else guest

        with patch("game.game_logic.roll_dice", return_value=[2, 5]):
            await comm.send_json_to({"action": "roll_dice"})
            state_after_roll = await recv_until(host, "state")
            await recv_until(guest, "state")

        self.assertGreater(state_after_roll["version"], first_version)
        self.assertEqual(state_after_roll["phase"], "select")

        await comm.send_json_to({"action": "stage_move", "piece": 3, "die_index": 0})
        state_after_confirm = await recv_until(host, "state")
        await recv_until(guest, "state")

        self.assertGreater(state_after_confirm["version"], state_after_roll["version"])

        await host.disconnect()
        await guest.disconnect()

    async def test_out_of_turn_roll_is_ignored(self):
        _, host, guest, playing = await self._start_game()
        waiter = "guest" if playing["turn"] == "host" else "host"
        comm = host if waiter == "host" else guest

        await comm.send_json_to({"action": "roll_dice"})
        # Nothing should be broadcast for an illegal move.
        self.assertTrue(await comm.receive_nothing(timeout=0.3))

        await host.disconnect()
        await guest.disconnect()

    async def test_confirm_before_roll_is_ignored(self):
        _, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest

        await comm.send_json_to({"action": "confirm_moves"})
        self.assertTrue(await comm.receive_nothing(timeout=0.3))

        await host.disconnect()
        await guest.disconnect()

    async def test_illegal_stage_is_ignored(self):
        _, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest

        with patch("game.game_logic.roll_dice", return_value=[1, 1]):
            await comm.send_json_to({"action": "roll_dice"})
            await recv_until(host, "state")
            await recv_until(guest, "state")

        # From [7,8,9,10] with die=1 only piece 3 can move; piece 1 is blocked.
        await comm.send_json_to({"action": "stage_move", "piece": 1, "die_index": 0})
        self.assertTrue(await comm.receive_nothing(timeout=0.3))

        await host.disconnect()
        await guest.disconnect()

    async def test_roll_during_select_is_ignored(self):
        _, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest

        with patch("game.game_logic.roll_dice", return_value=[4, 2]):
            await comm.send_json_to({"action": "roll_dice"})
            await recv_until(host, "state")
            await recv_until(guest, "state")

        await comm.send_json_to({"action": "roll_dice"})
        self.assertTrue(await comm.receive_nothing(timeout=0.3))

        await host.disconnect()
        await guest.disconnect()

    async def test_no_legal_move_allows_pass(self):
        room, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest

        state = store.get(room.id)
        blocked = [0, 3, 6, 9]
        if mover == "host":
            state.host_indices = blocked[:]
        else:
            state.guest_indices = blocked[:]

        with patch("game.game_logic.roll_dice", return_value=[3, 3]):
            await comm.send_json_to({"action": "roll_dice"})
            after = await recv_until(host, "state")
            await recv_until(guest, "state")

        self.assertEqual(after["phase"], "select")
        self.assertTrue(after["no_legal_move"])
        self.assertTrue(after["can_pass"])

        await comm.send_json_to({"action": "pass_turn"})
        passed = await recv_until(host, "state")
        await recv_until(guest, "state")
        self.assertEqual(passed["phase"], "roll")
        self.assertEqual(passed["turn"], "guest" if mover == "host" else "host")

        await host.disconnect()
        await guest.disconnect()

    async def test_pass_is_ignored_while_legal_assignment_exists(self):
        _, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest

        with patch("game.game_logic.roll_dice", return_value=[4, 2]):
            await comm.send_json_to({"action": "roll_dice"})
            after_roll = await recv_until(host, "state")
            await recv_until(guest, "state")

        self.assertFalse(after_roll["can_pass"])

        await comm.send_json_to({"action": "pass_turn"})
        self.assertTrue(await comm.receive_nothing(timeout=0.3))

        await host.disconnect()
        await guest.disconnect()

    async def test_pass_allowed_when_second_die_has_no_remaining_placement(self):
        room, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest

        state = store.get(room.id)
        constrained = [0, 1, 2, 3]
        if mover == "host":
            state.host_indices = constrained[:]
        else:
            state.guest_indices = constrained[:]

        with patch("game.game_logic.roll_dice", return_value=[1, 4]):
            await comm.send_json_to({"action": "roll_dice"})
            after_roll = await recv_until(host, "state")
            await recv_until(guest, "state")

        self.assertFalse(after_roll["can_pass"])

        await comm.send_json_to({"action": "stage_move", "piece": 0, "die_index": 1})
        staged = await recv_until(host, "state")
        await recv_until(guest, "state")

        self.assertTrue(staged["can_pass"])

        await comm.send_json_to({"action": "pass_turn"})
        passed = await recv_until(host, "state")
        await recv_until(guest, "state")
        self.assertEqual(passed["phase"], "roll")
        self.assertEqual(passed["turn"], "guest" if mover == "host" else "host")

        await host.disconnect()
        await guest.disconnect()

    async def test_resign_sets_winner_to_opponent(self):
        room, host, guest, _ = await self._start_game()

        await host.send_json_to({"action": "resign"})

        host_over = await recv_until(host, "game_over")
        guest_over = await recv_until(guest, "game_over")
        # Opponent (guest) wins when host resigns.
        self.assertEqual(host_over["winner"], "guest")
        self.assertEqual(guest_over["winner"], "guest")
        self.assertEqual(host_over["reason"], "resign")
        self.assertEqual(guest_over["reason"], "resign")

        state = store.get(room.id)
        self.assertEqual(state.status, "over")
        self.assertEqual(state.winner, "guest")

        await host.disconnect()
        await guest.disconnect()

    async def test_promotion_crossing_sets_promoted_flag(self):
        room, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest

        state = store.get(room.id)
        # Piece 0 sits on index 6 (own top-left), one step before the
        # promotion threshold at index 7 (own bottom-left).
        indices = [6, 0, 2, 4]
        if mover == "host":
            state.host_indices = indices[:]
        else:
            state.guest_indices = indices[:]

        with patch("game.game_logic.roll_dice", return_value=[2, 3]):
            await comm.send_json_to({"action": "roll_dice"})
            after = await recv_until(host, "state")
            await recv_until(guest, "state")

        # Previews flag options whose path crosses the threshold, with the
        # 0-based path index of the crossing for mid-animation recoloring.
        self.assertTrue(after["previews"][0]["dice"][0]["promotes"])
        self.assertEqual(after["previews"][0]["dice"][0]["promotes_at"], 0)
        self.assertFalse(after["previews"][1]["dice"][0]["promotes"])
        self.assertIsNone(after["previews"][1]["dice"][0]["promotes_at"])
        # Nothing is promoted until the move is committed.
        self.assertEqual(after["promoted"][mover], [False] * 4)

        await comm.send_json_to({"action": "stage_move", "piece": 0, "die_index": 0})
        staged = await recv_until(host, "state")
        await recv_until(guest, "state")
        self.assertEqual(staged["promoted"][mover], [False] * 4)

        await comm.send_json_to({"action": "stage_move", "piece": 1, "die_index": 1})
        await recv_until(host, "state")
        await recv_until(guest, "state")

        await comm.send_json_to({"action": "confirm_moves"})
        confirmed = await recv_until(host, "state")
        await recv_until(guest, "state")

        self.assertEqual(
            confirmed["promoted"][mover], [True, False, False, False]
        )
        self.assertEqual(confirmed["status"], "playing")
        # No game over: only one piece has promoted.
        self.assertTrue(await comm.receive_nothing(timeout=0.3))

        await host.disconnect()
        await guest.disconnect()

    async def test_promoting_all_four_pieces_wins(self):
        room, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest

        state = store.get(room.id)
        # Three pieces already promoted; piece 0 is one step short.
        indices = [6, 9, 11, 2]
        promoted = [False, True, True, True]
        if mover == "host":
            state.host_indices = indices[:]
            state.host_promoted = promoted[:]
        else:
            state.guest_indices = indices[:]
            state.guest_promoted = promoted[:]

        with patch("game.game_logic.roll_dice", return_value=[1, 2]):
            await comm.send_json_to({"action": "roll_dice"})
            await recv_until(host, "state")
            await recv_until(guest, "state")

        await comm.send_json_to({"action": "stage_move", "piece": 0, "die_index": 0})
        await recv_until(host, "state")
        await recv_until(guest, "state")
        await comm.send_json_to({"action": "stage_move", "piece": 3, "die_index": 1})
        await recv_until(host, "state")
        await recv_until(guest, "state")

        await comm.send_json_to({"action": "confirm_moves"})
        final = await recv_until(host, "state")
        await recv_until(guest, "state")

        self.assertEqual(final["status"], "over")
        self.assertEqual(final["winner"], mover)
        self.assertIsNone(final["turn"])
        self.assertEqual(final["promoted"][mover], [True] * 4)

        host_over = await recv_until(host, "game_over")
        guest_over = await recv_until(guest, "game_over")
        self.assertEqual(host_over["winner"], mover)
        self.assertEqual(guest_over["winner"], mover)
        self.assertEqual(host_over["reason"], "promotion")
        self.assertEqual(guest_over["reason"], "promotion")

        room_state = store.get(room.id)
        self.assertEqual(room_state.status, "over")
        self.assertEqual(room_state.winner, mover)

        await host.disconnect()
        await guest.disconnect()

    async def test_confirm_can_enter_fight_phase_and_resolve_after_two_rolls(self):
        room, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest
        defender = guest if mover == "host" else host
        loser_role = "guest" if mover == "host" else "host"

        state = store.get(room.id)
        mover_setup = [11, 3, 7, 9]
        defender_setup = [6, 8, 9, 10]
        if mover == "host":
            state.host_indices = mover_setup[:]
            state.guest_indices = defender_setup[:]
        else:
            state.guest_indices = mover_setup[:]
            state.host_indices = defender_setup[:]

        with patch("game.game_logic.roll_dice", return_value=[2, 1]):
            await comm.send_json_to({"action": "roll_dice"})
            await recv_until(host, "state")
            await recv_until(guest, "state")

        await comm.send_json_to({"action": "stage_move", "piece": 0, "die_index": 0})
        await recv_until(host, "state")
        await recv_until(guest, "state")
        await comm.send_json_to({"action": "stage_move", "piece": 1, "die_index": 1})
        await recv_until(host, "state")
        await recv_until(guest, "state")

        await comm.send_json_to({"action": "confirm_moves"})
        fight_state = await recv_until(host, "state")
        await recv_until(guest, "state")
        self.assertEqual(fight_state["phase"], "fight")
        self.assertIsNotNone(fight_state["fight"])
        self.assertEqual(fight_state["fight"]["attacker"], mover)
        self.assertEqual(fight_state["fight"]["defender"], loser_role)
        self.assertTrue(fight_state["can_fight_roll"][mover])
        self.assertTrue(fight_state["can_fight_roll"][loser_role])
        fight_column = fight_state["fight"]["column"]

        with patch("game.game_logic.roll_die", side_effect=[6, 2]):
            await comm.send_json_to({"action": "fight_roll"})
            after_first = await recv_until(host, "state")
            await recv_until(guest, "state")
            self.assertEqual(after_first["phase"], "fight")
            self.assertIsNotNone(after_first["fight"]["attacker_dice"])
            self.assertIsNone(after_first["fight"]["defender_dice"])

            await defender.send_json_to({"action": "fight_roll"})
            final_state = await recv_until(host, "state")
            await recv_until(guest, "state")

        self.assertEqual(final_state["phase"], "roll")
        self.assertEqual(final_state["turn"], loser_role)
        self.assertIsNone(final_state["fight"])
        expected_row = 0 if loser_role == "guest" else 3
        self.assertEqual(final_state["disks"][loser_role][0], [expected_row, fight_column])

        await host.disconnect()
        await guest.disconnect()

    async def test_unpromoted_attacker_tie_wins_and_demotes_promoted_defender(self):
        room, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest
        defender = guest if mover == "host" else host
        defender_role = "guest" if mover == "host" else "host"

        state = store.get(room.id)
        mover_setup = [11, 3, 7, 9]
        defender_setup = [6, 8, 9, 10]
        if mover == "host":
            state.host_indices = mover_setup[:]
            state.guest_indices = defender_setup[:]
            state.guest_promoted = [True, False, False, False]
        else:
            state.guest_indices = mover_setup[:]
            state.host_indices = defender_setup[:]
            state.host_promoted = [True, False, False, False]

        with patch("game.game_logic.roll_dice", return_value=[2, 1]):
            await comm.send_json_to({"action": "roll_dice"})
            await recv_until(host, "state")
            await recv_until(guest, "state")

        await comm.send_json_to({"action": "stage_move", "piece": 0, "die_index": 0})
        await recv_until(host, "state")
        await recv_until(guest, "state")
        await comm.send_json_to({"action": "stage_move", "piece": 1, "die_index": 1})
        await recv_until(host, "state")
        await recv_until(guest, "state")
        await comm.send_json_to({"action": "confirm_moves"})
        await recv_until(host, "state")
        await recv_until(guest, "state")

        with patch("game.game_logic.roll_die", side_effect=[4, 4, 1]):
            await comm.send_json_to({"action": "fight_roll"})
            await recv_until(host, "state")
            await recv_until(guest, "state")
            await defender.send_json_to({"action": "fight_roll"})
            await recv_until(host, "state")
            await recv_until(guest, "state")

        room_state = store.get(room.id)
        self.assertFalse(getattr(room_state, defender_role + "_promoted")[0])
        self.assertTrue(room_state.fight_result["demoted"])
        self.assertEqual(room_state.fight_result["winner"], mover)

        await host.disconnect()
        await guest.disconnect()

    async def test_fight_roll_outside_fight_phase_is_ignored(self):
        _, host, guest, playing = await self._start_game()
        comm = host if playing["turn"] == "host" else guest

        await comm.send_json_to({"action": "fight_roll"})
        self.assertTrue(await comm.receive_nothing(timeout=0.3))

        await host.disconnect()
        await guest.disconnect()

    async def test_fight_knockback_does_not_shift_committed_move_arrow(self):
        room, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest
        defender = guest if mover == "host" else host

        state = store.get(room.id)
        mover_setup = [11, 3, 7, 9]
        defender_setup = [6, 8, 9, 10]
        if mover == "host":
            state.host_indices = mover_setup[:]
            state.guest_indices = defender_setup[:]
        else:
            state.guest_indices = mover_setup[:]
            state.host_indices = defender_setup[:]

        with patch("game.game_logic.roll_dice", return_value=[2, 1]):
            await comm.send_json_to({"action": "roll_dice"})
            await recv_until(host, "state")
            await recv_until(guest, "state")

        # Stage non-fight move first so the fighting move is the final committed move.
        await comm.send_json_to({"action": "stage_move", "piece": 1, "die_index": 1})
        await recv_until(host, "state")
        await recv_until(guest, "state")
        await comm.send_json_to({"action": "stage_move", "piece": 0, "die_index": 0})
        await recv_until(host, "state")
        await recv_until(guest, "state")

        await comm.send_json_to({"action": "confirm_moves"})
        pre_fight = await recv_until(host, "state")
        await recv_until(guest, "state")
        self.assertEqual(pre_fight["phase"], "fight")
        self.assertTrue(pre_fight["path"])
        locked_move_from = pre_fight["move_from"]
        locked_path = pre_fight["path"]

        # Defender wins; attacker (last moved piece) is knocked back.
        with patch("game.game_logic.roll_die", side_effect=[1, 6]):
            await comm.send_json_to({"action": "fight_roll"})
            await recv_until(host, "state")
            await recv_until(guest, "state")

            await defender.send_json_to({"action": "fight_roll"})
            post_fight = await recv_until(host, "state")
            await recv_until(guest, "state")

        self.assertEqual(post_fight["phase"], "roll")
        self.assertEqual(post_fight["move_from"], locked_move_from)
        self.assertEqual(post_fight["path"], locked_path)

        await host.disconnect()
        await guest.disconnect()

    async def test_imminent_fights_preview_matches_the_real_fight(self):
        room, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest
        defender_role = "guest" if mover == "host" else "host"

        state = store.get(room.id)
        mover_setup = [11, 3, 7, 9]
        defender_setup = [6, 8, 9, 10]
        if mover == "host":
            state.host_indices = mover_setup[:]
            state.guest_indices = defender_setup[:]
        else:
            state.guest_indices = mover_setup[:]
            state.host_indices = defender_setup[:]

        with patch("game.game_logic.roll_dice", return_value=[2, 1]):
            await comm.send_json_to({"action": "roll_dice"})
            rolled = await recv_until(host, "state")
            await recv_until(guest, "state")

        # Nothing is staged yet, so no fight is imminent.
        self.assertEqual(rolled["imminent_fights"], [])

        # Staging the fighting move previews the fight that will start.
        await comm.send_json_to({"action": "stage_move", "piece": 0, "die_index": 0})
        staged = await recv_until(host, "state")
        await recv_until(guest, "state")
        self.assertEqual(len(staged["imminent_fights"]), 1)
        preview = staged["imminent_fights"][0]
        self.assertEqual(preview["attacker_role"], mover)
        self.assertEqual(preview["defender_role"], defender_role)
        preview_column = preview["column"]

        # Unstaging removes the preview again.
        await comm.send_json_to({"action": "unstage_move", "piece": 0})
        unstaged = await recv_until(host, "state")
        await recv_until(guest, "state")
        self.assertEqual(unstaged["imminent_fights"], [])

        # Restage it and commit: the previewed column is the one that fights.
        await comm.send_json_to({"action": "stage_move", "piece": 0, "die_index": 0})
        await recv_until(host, "state")
        await recv_until(guest, "state")
        # The second die goes to a piece that cannot start a fight.
        await comm.send_json_to({"action": "stage_move", "piece": 1, "die_index": 1})
        both = await recv_until(host, "state")
        await recv_until(guest, "state")
        self.assertEqual(len(both["imminent_fights"]), 1)
        self.assertEqual(both["imminent_fights"][0]["column"], preview_column)

        await comm.send_json_to({"action": "confirm_moves"})
        fight_state = await recv_until(host, "state")
        await recv_until(guest, "state")
        self.assertEqual(fight_state["phase"], "fight")
        self.assertEqual(fight_state["fight"]["column"], preview_column)

        # The preview is gone once the fight phase starts.
        self.assertEqual(fight_state["imminent_fights"], [])

        await host.disconnect()
        await guest.disconnect()

    async def test_imminent_fights_are_empty_outside_the_select_phase(self):
        _, host, guest, playing = await self._start_game()
        self.assertEqual(playing["imminent_fights"], [])

        comm = host if playing["turn"] == "host" else guest
        with patch("game.game_logic.roll_dice", return_value=[4, 2]):
            await comm.send_json_to({"action": "roll_dice"})
            await recv_until(host, "state")
            await recv_until(guest, "state")

        # Both dice are staged on pieces that stay on their own back row, so
        # no fight is imminent.
        await comm.send_json_to({"action": "stage_move", "piece": 0, "die_index": 0})
        await recv_until(host, "state")
        await recv_until(guest, "state")
        await comm.send_json_to({"action": "stage_move", "piece": 3, "die_index": 1})
        staged = await recv_until(host, "state")
        await recv_until(guest, "state")
        self.assertEqual(staged["imminent_fights"], [])

        await comm.send_json_to({"action": "confirm_moves"})
        confirmed = await recv_until(host, "state")
        await recv_until(guest, "state")
        self.assertEqual(confirmed["phase"], "roll")
        self.assertEqual(confirmed["imminent_fights"], [])

        await host.disconnect()
        await guest.disconnect()

    async def test_fight_in_the_corner_column_resolves_and_pushes_the_occupant(self):
        # Regression: the last column of the outer row is loop index 0, but
        # the landing index used to be computed as 7 + 5 == 12. Index 12 is
        # the same cell as index 0, so the occupant was never pushed and the
        # loser was stacked on top of it. The next knockback for that player
        # then raised a KeyError, which killed the socket with both fight
        # dice already spent and left the room stuck in the fight phase with
        # nobody able to roll.
        room, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest
        defender = guest if mover == "host" else host
        defender_role = "guest" if mover == "host" else "host"

        state = store.get(room.id)
        # The attacker is one step before the cell across the centre line.
        mover_setup = [5, 3, 8, 9]
        # The defender sits across, and another piece already occupies the
        # corner cell the loser is knocked back to.
        defender_setup = [1, 0, 8, 9]
        if mover == "host":
            state.host_indices = mover_setup[:]
            state.guest_indices = defender_setup[:]
        else:
            state.guest_indices = mover_setup[:]
            state.host_indices = defender_setup[:]

        with patch("game.game_logic.roll_dice", return_value=[1, 2]):
            await comm.send_json_to({"action": "roll_dice"})
            await recv_until(host, "state")
            await recv_until(guest, "state")

            await comm.send_json_to({"action": "stage_move", "piece": 0, "die_index": 0})
            await recv_until(host, "state")
            await recv_until(guest, "state")
            await comm.send_json_to({"action": "stage_move", "piece": 1, "die_index": 1})
            await recv_until(host, "state")
            await recv_until(guest, "state")

            await comm.send_json_to({"action": "confirm_moves"})
            fight_state = await recv_until(host, "state")
            await recv_until(guest, "state")

        self.assertEqual(fight_state["phase"], "fight")
        expected_column = gl.canonical_position(mover, gl.advance(5, 1))[1]
        self.assertEqual(fight_state["fight"]["column"], expected_column)

        # The attacker wins, so the defender is knocked back.
        with patch("game.game_logic.roll_die", side_effect=[6, 2]):
            await comm.send_json_to({"action": "fight_roll"})
            await recv_until(host, "state")
            await recv_until(guest, "state")
            await defender.send_json_to({"action": "fight_roll"})
            final_state = await recv_until(host, "state")
            await recv_until(guest, "state")

        self.assertEqual(final_state["phase"], "roll")
        self.assertEqual(final_state["turn"], defender_role)
        self.assertIsNone(final_state["fight"])
        self.assertIsNotNone(final_state["fight_result"])

        # The loser ends up on the corner cell of its own outer row, and the
        # piece that was already there is pushed aside instead of being
        # stacked on.
        disks = final_state["disks"][defender_role]
        self.assertEqual(len({tuple(d) for d in disks}), 4)
        self.assertIn(list(gl.canonical_position(defender_role, 0)), disks)
        self.assertIn(list(gl.canonical_position(defender_role, 11)), disks)

        await host.disconnect()
        await guest.disconnect()

    async def test_reconnect_heals_a_fight_that_cannot_be_resolved(self):
        # A fight with both dice spent but no result can never be resolved
        # by the players, because neither side is allowed to roll again. The
        # server heals the room as soon as a player reconnects.
        room, host, guest, playing = await self._start_game()

        state = store.get(room.id)
        state.host_indices = [6, 3, 8, 9]
        state.guest_indices = [1, 0, 8, 9]
        state.phase = "fight"
        state.turn = "host"
        state.fights = [
            {
                "attacker_role": "host",
                "defender_role": "guest",
                "attacker_piece": 0,
                "defender_piece": 0,
                "column": 0,
            }
        ]
        # Both sides have spent their die, but the fight was never resolved.
        state.fight_attacker_dice = [6]
        state.fight_defender_dice = [2]
        state.fight_result = None

        await host.disconnect()
        await guest.disconnect()

        healed = await self._connect(room.id, "host-token")
        await recv_until(healed, "welcome")
        state_msg = await recv_until(healed, "state")
        self.assertEqual(state_msg["phase"], "roll")
        self.assertEqual(state_msg["turn"], "guest")
        self.assertIsNotNone(state_msg["fight_result"])

        await healed.disconnect()

    async def test_internal_error_does_not_kill_the_socket(self):
        # An unexpected failure while handling an action must not take the
        # socket down: the client would reconnect into the very same broken
        # room and the game would look frozen.
        _, host, guest, playing = await self._start_game()
        comm = host if playing["turn"] == "host" else guest

        with patch.object(store, "fight_roll", side_effect=RuntimeError("boom")):
            await comm.send_json_to({"action": "fight_roll"})
            notice = await recv_until(comm, "notice")
        self.assertIn("went wrong", notice["message"])

        # The connection is still alive and the room still works.
        await comm.send_json_to({"action": "resign"})
        over = await recv_until(comm, "game_over")
        self.assertEqual(over["reason"], "resign")

        await host.disconnect()
        await guest.disconnect()

    async def test_the_clock_is_armed_for_the_player_on_turn(self):
        room, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest

        state = store.get(room.id)
        self.assertEqual(state.turn_deadline_role, mover)
        self.assertIsNotNone(state.turn_deadline)

        # The clock belongs to the phase, not to the individual actions:
        # staging a die does not buy the player more time.
        deadline = state.turn_deadline
        with patch("game.game_logic.roll_dice", return_value=[4, 2]):
            await comm.send_json_to({"action": "roll_dice"})
            await recv_until(host, "state")
            await recv_until(guest, "state")
        rolled = store.get(room.id)
        self.assertEqual(rolled.turn_deadline_role, mover)
        # Rolling restarts the clock for the new phase.
        self.assertGreater(rolled.turn_deadline, deadline)

        deadline = rolled.turn_deadline
        await comm.send_json_to({"action": "stage_move", "piece": 0, "die_index": 0})
        await recv_until(host, "state")
        await recv_until(guest, "state")
        self.assertEqual(store.get(room.id).turn_deadline, deadline)

        await host.disconnect()
        await guest.disconnect()

    async def test_the_clock_ends_the_game_for_a_player_who_is_too_slow(self):
        room, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        idle_role = "guest" if mover == "host" else "host"

        state = store.get(room.id)
        state.turn_deadline = time.time() - 1
        state.turn_deadline_role = mover

        # The turn timer settles the room and tells both players.
        over = await recv_until(host, "game_over", timeout=5)
        idle_over = await recv_until(guest, "game_over", timeout=5)

        self.assertEqual(over["reason"], "timeout")
        self.assertEqual(over["winner"], idle_role)
        self.assertEqual(idle_over["winner"], idle_role)

        room_state = store.get(room.id)
        self.assertEqual(room_state.status, "over")
        self.assertEqual(room_state.winner, idle_role)
        self.assertEqual(room_state.end_reason, "timeout")
        self.assertIsNone(room_state.turn_deadline)
        self.assertIsNone(room_state.turn_deadline_role)

        await host.disconnect()
        await guest.disconnect()

    async def test_the_clock_follows_the_side_that_has_to_roll_the_fight_die(self):
        room, host, guest, playing = await self._start_game()
        mover = playing["turn"]
        comm = host if mover == "host" else guest
        defender = guest if mover == "host" else host
        defender_role = "guest" if mover == "host" else "host"

        state = store.get(room.id)
        mover_setup = [11, 3, 7, 9]
        defender_setup = [6, 8, 9, 10]
        if mover == "host":
            state.host_indices = mover_setup[:]
            state.guest_indices = defender_setup[:]
        else:
            state.guest_indices = mover_setup[:]
            state.host_indices = defender_setup[:]

        with patch("game.game_logic.roll_dice", return_value=[2, 1]):
            await comm.send_json_to({"action": "roll_dice"})
            await recv_until(host, "state")
            await recv_until(guest, "state")
            await comm.send_json_to({"action": "stage_move", "piece": 0, "die_index": 0})
            await recv_until(host, "state")
            await recv_until(guest, "state")
            await comm.send_json_to({"action": "stage_move", "piece": 1, "die_index": 1})
            await recv_until(host, "state")
            await recv_until(guest, "state")
            await comm.send_json_to({"action": "confirm_moves"})
            await recv_until(host, "state")
            await recv_until(guest, "state")

        # The attacker rolls the first fight die.
        self.assertEqual(store.get(room.id).turn_deadline_role, mover)

        with patch("game.game_logic.roll_die", side_effect=[6, 2]):
            await comm.send_json_to({"action": "fight_roll"})
            await recv_until(host, "state")
            await recv_until(guest, "state")

            # Now the defender is the one who has to roll.
            self.assertEqual(store.get(room.id).turn_deadline_role, defender_role)

            await defender.send_json_to({"action": "fight_roll"})
            await recv_until(host, "state")
            await recv_until(guest, "state")

        # The fight is over, so the clock belongs to the next player.
        self.assertEqual(store.get(room.id).turn_deadline_role, defender_role)

        await host.disconnect()
        await guest.disconnect()

    async def test_unknown_room_is_rejected(self):
        comm = await self._connect("does-not-exist", "tok")
        err = await recv_until(comm, "error")
        self.assertEqual(err["message"], "room not found")
        await comm.disconnect()

    async def test_third_player_is_rejected(self):
        room, host, guest, _ = await self._start_game()
        third = await self._connect(room.id, "third-token")
        err = await recv_until(third, "error")
        self.assertEqual(err["message"], "room full")
        await third.disconnect()
        await host.disconnect()
        await guest.disconnect()

    async def test_missing_token_is_rejected(self):
        room = store.create_room("host-token")
        comm = WebsocketCommunicator(build_app(), f"/ws/room/{room.id}/")
        connected, _ = await comm.connect()
        self.assertTrue(connected)
        err = await recv_until(comm, "error")
        self.assertEqual(err["message"], "missing token")
        await comm.disconnect()

    async def test_room_id_is_case_insensitive(self):
        # Both players must reach the same room (and the same channel group)
        # even when one of them types the code in lower case.
        room = store.create_room("host-token")
        host = await self._connect(room.id.lower(), "host-token")
        self.assertEqual((await recv_until(host, "welcome"))["role"], "host")
        await recv_until(host, "state")

        guest = await self._connect(room.id.lower(), "guest-token")
        self.assertEqual((await recv_until(guest, "welcome"))["role"], "guest")
        playing = await recv_until(guest, "state")
        self.assertEqual(playing["status"], "playing")
        await recv_until(host, "state")

        await host.disconnect()
        await guest.disconnect()


class LobbyConsumerTests(IsolatedAsyncioTestCase):
    def setUp(self):
        store.reset()

    async def test_lobby_lists_waiting_room(self):
        room = store.create_room("host-token")
        comm = WebsocketCommunicator(build_app(), "/ws/lobby/")
        connected, _ = await comm.connect()
        self.assertTrue(connected)

        msg = await recv_until(comm, "rooms")
        ids = [r["id"] for r in msg["rooms"]]
        self.assertIn(room.id, ids)

        await comm.disconnect()
