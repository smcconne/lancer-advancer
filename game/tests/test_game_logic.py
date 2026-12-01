"""Geometry tests: loop shape, counter-clockwise order, perspective symmetry."""
import itertools
from unittest.mock import patch

from django.test import SimpleTestCase

from game import game_logic as gl


class GameLogicTests(SimpleTestCase):
    def test_loop_basics(self):
        self.assertEqual(gl.LOOP_LEN, 12)
        self.assertEqual(gl.LOCAL_LOOP[0], (3, 5))  # bottom-right start
        self.assertEqual(gl.START_INDICES, [7, 8, 9, 10])
        self.assertEqual(gl.NUM_PIECES, 4)
        # No duplicate cells in the loop.
        self.assertEqual(len(set(gl.LOCAL_LOOP)), 12)

    def test_host_loop_is_canonical_identity(self):
        self.assertEqual(gl.canonical_loop(gl.HOST), gl.LOCAL_LOOP)

    def test_host_loop_is_counter_clockwise(self):
        # From bottom-right: up the right edge, left across the top, down the
        # left edge, right along the bottom.
        expected = [
            (3, 5), (2, 5), (2, 4), (2, 3), (2, 2), (2, 1),
            (2, 0), (3, 0), (3, 1), (3, 2), (3, 3), (3, 4),
        ]
        self.assertEqual(gl.canonical_loop(gl.HOST), expected)

    def test_guest_loop_is_180_rotation(self):
        expected = [
            (0, 0), (1, 0), (1, 1), (1, 2), (1, 3), (1, 4),
            (1, 5), (0, 5), (0, 4), (0, 3), (0, 2), (0, 1),
        ]
        self.assertEqual(gl.canonical_loop(gl.GUEST), expected)

    def test_start_positions(self):
        # Each player's four disks start along their own bottom-left row.
        self.assertEqual(
            [
                gl.canonical_position(gl.HOST, idx)
                for idx in gl.START_INDICES
            ],
            [(3, 0), (3, 1), (3, 2), (3, 3)],
        )
        self.assertEqual(
            [
                gl.canonical_position(gl.GUEST, idx)
                for idx in gl.START_INDICES
            ],
            [(0, 5), (0, 4), (0, 3), (0, 2)],
        )

    def test_guest_start_is_bottom_left_in_local_view(self):
        # Canonical (0,5) should map to the guest's local bottom-left (3,0).
        r, c = gl.canonical_position(gl.GUEST, gl.START_INDEX)
        self.assertEqual(gl.to_local(gl.GUEST, r, c), (3, 0))

    def test_transform_is_involution(self):
        for r in range(gl.ROWS):
            for c in range(gl.COLS):
                self.assertEqual(gl.transform(*gl.transform(r, c)), (r, c))

    def test_advance_wraps(self):
        self.assertEqual(gl.advance(0), 1)
        self.assertEqual(gl.advance(gl.LOOP_LEN - 1), 0)

    def test_advance_multi_step(self):
        self.assertEqual(gl.advance(0, 4), 4)
        self.assertEqual(gl.advance(10, 4), 2)

    def test_crosses_promotion(self):
        # The threshold is the seam between index 6 (own top-left cell) and
        # index 7 (own bottom-left cell); visiting index 7 crosses it.
        self.assertTrue(gl.crosses_promotion(6, 1))  # lands exactly on it
        self.assertTrue(gl.crosses_promotion(5, 3))  # passes through it
        self.assertTrue(gl.crosses_promotion(3, 4))  # reaches it on last step
        self.assertTrue(gl.crosses_promotion(1, 6))  # max roll reaches it
        self.assertFalse(gl.crosses_promotion(7, 6))  # starts just past it
        self.assertFalse(gl.crosses_promotion(8, 3))
        self.assertFalse(gl.crosses_promotion(10, 6))  # wraps but stops short
        self.assertFalse(gl.crosses_promotion(6, 0))  # no movement, no cross

    def test_promotion_step(self):
        # 1-based offset of the step that lands on the threshold cell.
        self.assertEqual(gl.promotion_step(6, 1), 1)
        self.assertEqual(gl.promotion_step(5, 3), 2)
        self.assertEqual(gl.promotion_step(3, 4), 4)
        self.assertEqual(gl.promotion_step(1, 6), 6)
        self.assertIsNone(gl.promotion_step(7, 6))
        self.assertIsNone(gl.promotion_step(8, 3))

    def test_roll_die_maps_randbelow_values(self):
        with patch("game.game_logic.secrets.randbelow", side_effect=[0, 1, 2, 3, 4, 5]):
            self.assertEqual([gl.roll_die() for _ in range(6)], [1, 2, 3, 4, 5, 6])

    def test_loop_path_wraps_and_includes_final_cell(self):
        path = gl.loop_path(gl.HOST, 10, 4)
        self.assertEqual(path, [(3, 4), (3, 5), (2, 5), (2, 4)])

    def test_full_lap_returns_to_start(self):
        for role in (gl.HOST, gl.GUEST):
            idx = gl.START_INDEX
            start = gl.canonical_position(role, idx)
            for _ in range(gl.LOOP_LEN):
                idx = gl.advance(idx)
            self.assertEqual(gl.canonical_position(role, idx), start)

    def test_loop_cells_are_adjacent(self):
        # Each counter-clockwise step moves to an orthogonally adjacent cell.
        loop = gl.canonical_loop(gl.HOST)
        for i in range(gl.LOOP_LEN):
            r1, c1 = loop[i]
            r2, c2 = loop[(i + 1) % gl.LOOP_LEN]
            self.assertEqual(abs(r1 - r2) + abs(c1 - c2), 1)

    def test_legal_piece_moves_single_legal_from_start(self):
        # Roll=1 from [7,8,9,10] only allows piece 3 -> index 11.
        self.assertEqual(gl.legal_piece_moves([7, 8, 9, 10], 1), [3])

    def test_legal_piece_moves_three_legal_from_start(self):
        # Roll=3 targets [10,11,0,1]; first target is occupied by piece 3.
        self.assertEqual(gl.legal_piece_moves([7, 8, 9, 10], 3), [1, 2, 3])

    def test_legal_piece_moves_none_legal(self):
        # Every target is occupied by another own piece.
        self.assertEqual(gl.legal_piece_moves([0, 3, 6, 9], 3), [])

    def test_roll_dice_returns_two_values(self):
        with patch("game.game_logic.secrets.randbelow", side_effect=[2, 5]):
            self.assertEqual(gl.roll_dice(), [3, 6])

    def test_can_stage_blocks_same_die_or_piece(self):
        indices = [7, 8, 9, 10]
        dice = [2, 4]
        # First assignment is fine.
        self.assertTrue(gl.can_stage(indices, dice, {}, 3, 0))
        # Same die can't be reused; same piece can't take two dice.
        self.assertFalse(gl.can_stage(indices, dice, {3: 0}, 1, 0))
        self.assertFalse(gl.can_stage(indices, dice, {3: 0}, 3, 1))

    def test_second_piece_may_land_on_first_piece_start(self):
        # Piece 3 at idx10 takes die0=2 -> idx0. Piece 1 at idx8 takes die1=2
        # -> idx10 (piece 3's vacated start) which is now free, so it is legal.
        indices = [7, 8, 9, 10]
        dice = [2, 2]
        self.assertTrue(gl.can_stage(indices, dice, {3: 0}, 1, 1))

    def test_unstage_first_makes_second_collide(self):
        # With both staged the pair is collision-free, but if piece 3 is
        # removed, piece 1's destination (idx10) collides with piece 3's start.
        indices = [7, 8, 9, 10]
        dice = [2, 2]
        staged = {3: 0, 1: 1}
        self.assertEqual(gl.staged_collisions(indices, dice, staged), set())
        del staged[3]
        self.assertEqual(gl.staged_collisions(indices, dice, staged), {1})

    def test_has_any_legal_assignment(self):
        self.assertTrue(gl.has_any_legal_assignment([7, 8, 9, 10], [1, 2], {}))
        self.assertFalse(gl.has_any_legal_assignment([0, 3, 6, 9], [3, 3], {}))

    def test_fight_dice_regular_and_promoted(self):
        with patch("game.game_logic.roll_die", side_effect=[2, 5, 6]):
            self.assertEqual(gl.fight_dice(False), [2])
            self.assertEqual(gl.fight_dice(True), [5, 6])
        self.assertEqual(gl.fight_value([4]), 4)
        self.assertEqual(gl.fight_value([2, 6]), 6)

    def test_detect_fights_host_and_guest(self):
        host_fights = gl.detect_fights(
            gl.HOST,
            [1, 8, 9, 10],
            [6, 8, 9, 10],
            [0],
        )
        self.assertEqual(
            host_fights,
            [{"attacker_piece": 0, "defender_piece": 0, "column": 5}],
        )

        guest_fights = gl.detect_fights(
            gl.GUEST,
            [1, 8, 9, 10],
            [6, 8, 9, 10],
            [0],
        )
        self.assertEqual(
            guest_fights,
            [{"attacker_piece": 0, "defender_piece": 0, "column": 0}],
        )

    def test_detect_fights_only_checks_moved_pieces(self):
        fights = gl.detect_fights(
            gl.HOST,
            [1, 8, 9, 10],
            [6, 8, 9, 10],
            [1],
        )
        self.assertEqual(fights, [])

    def test_apply_staged_advances_only_staged_pieces(self):
        indices = [7, 8, 9, 10]
        dice = [2, 4]
        new_indices, moves = gl.apply_staged(indices, dice, {3: 0})
        # Only the staged piece moves; the others stay put.
        self.assertEqual(new_indices, [7, 8, 9, 0])
        # The input list is never mutated.
        self.assertEqual(indices, [7, 8, 9, 10])
        self.assertEqual(len(moves), 1)
        move = moves[0]
        self.assertEqual(move["piece"], 3)
        self.assertEqual(move["die_index"], 0)
        self.assertEqual(move["steps"], 2)
        self.assertEqual(move["from_idx"], 10)
        self.assertEqual(move["to_idx"], 0)
        self.assertFalse(move["promotes"])

    def test_apply_staged_keeps_staging_order(self):
        indices = [7, 8, 9, 10]
        dice = [1, 2]
        new_indices, moves = gl.apply_staged(indices, dice, {2: 1, 0: 0})
        self.assertEqual([move["piece"] for move in moves], [2, 0])
        self.assertEqual(new_indices, [8, 8, 11, 10])

    def test_apply_staged_flags_promotion(self):
        indices = [6, 8, 9, 10]
        dice = [1, 2]
        _, moves = gl.apply_staged(indices, dice, {0: 0})
        self.assertTrue(moves[0]["promotes"])

    def test_project_fights_detects_imminent_fight(self):
        # Host piece 0 on index 1 sits on (2, 5); guest piece 0 on index 6 sits
        # on the cell across, (1, 5).
        projection = gl.project_fights(
            gl.HOST,
            [1, 8, 9, 10],
            [6, 8, 9, 10],
            [{"piece": 0, "promotes": False}],
            [False] * 4,
        )
        self.assertFalse(projection["wins"])
        self.assertEqual(
            projection["fights"],
            [{"attacker_piece": 0, "defender_piece": 0, "column": 5}],
        )

    def test_project_fights_ignores_unmoved_pieces(self):
        # The opponent is across the centre line, but no piece moved.
        projection = gl.project_fights(
            gl.HOST,
            [1, 8, 9, 10],
            [6, 8, 9, 10],
            [],
            [False] * 4,
        )
        self.assertEqual(projection["fights"], [])

    def test_project_fights_needs_the_piece_to_reach_the_centre(self):
        # The attacker is still on its own back row, so no fight starts.
        projection = gl.project_fights(
            gl.HOST,
            [0, 8, 9, 10],
            [6, 8, 9, 10],
            [{"piece": 0, "promotes": False}],
            [False] * 4,
        )
        self.assertEqual(projection["fights"], [])

    def test_project_fights_can_start_two_fights(self):
        # Host piece 0 ends on (2, 4) and piece 1 on (2, 5); the guest holds
        # the matching pieces on (1, 4) and (1, 5).
        projection = gl.project_fights(
            gl.HOST,
            [2, 1, 9, 10],
            [6, 5, 9, 10],
            [
                {"piece": 0, "promotes": False},
                {"piece": 1, "promotes": False},
            ],
            [False] * 4,
        )
        self.assertEqual(
            projection["fights"],
            [
                {"attacker_piece": 0, "defender_piece": 1, "column": 4},
                {"attacker_piece": 1, "defender_piece": 0, "column": 5},
            ],
        )

    def test_project_fights_wins_take_priority_over_fights(self):
        # Promoting the last piece ends the game, so no fight is fought.
        projection = gl.project_fights(
            gl.HOST,
            [1, 8, 9, 10],
            [6, 8, 9, 10],
            [{"piece": 0, "promotes": True}],
            [False, True, True, True],
        )
        self.assertTrue(projection["wins"])
        self.assertEqual(projection["fights"], [])
        self.assertEqual(projection["promoted"], [True, True, True, True])

    def test_project_fights_keeps_promoted_flags_in_sync(self):
        projection = gl.project_fights(
            gl.HOST,
            [1, 8, 9, 10],
            [6, 8, 9, 10],
            [{"piece": 0, "promotes": True}],
            [False] * 4,
        )
        self.assertEqual(projection["promoted"], [True, False, False, False])

    def test_apply_knockback_backward_push(self):
        # Landing on 9 pushes 9->8 and 8->7 (7 is free).
        indices = [0, 8, 9, 10]
        new_indices, pushes = gl.apply_knockback(indices, loser_piece=3, landing_idx=9)
        self.assertEqual(new_indices, [0, 7, 8, 9])
        self.assertEqual(pushes, [(1, 8, 7), (2, 9, 8)])

    def test_apply_knockback_flips_to_forward_at_center_boundary(self):
        # Backward chain 9->8->7 would force 7->6, so flip to forward.
        indices = [7, 8, 9, 10]
        new_indices, pushes = gl.apply_knockback(indices, loser_piece=3, landing_idx=9)
        self.assertEqual(new_indices, [7, 8, 10, 9])
        self.assertEqual(pushes, [(2, 9, 10)])

    def test_fight_landing_index_wraps_into_the_loop(self):
        # The outer row starts at index 7; the last column is the
        # bottom-right corner, which is index 0 of the loop.
        self.assertEqual(gl.fight_landing_index(0), 7)
        self.assertEqual(gl.fight_landing_index(4), 11)
        self.assertEqual(gl.fight_landing_index(5), 0)
        for col in range(gl.COLS):
            landing = gl.fight_landing_index(col)
            self.assertTrue(0 <= landing < gl.LOOP_LEN)

    def test_apply_knockback_into_the_last_column_pushes_the_occupant(self):
        # Landing on index 0 (the bottom-right corner) pushes the occupant
        # back to index 11.
        indices = [0, 11, 5, 9]
        new_indices, pushes = gl.apply_knockback(
            indices, loser_piece=2, landing_idx=gl.fight_landing_index(5)
        )
        self.assertEqual(new_indices, [11, 10, 0, 9])
        self.assertEqual(pushes, [(1, 11, 10), (0, 0, 11)])

    def test_apply_knockback_never_breaks_a_legal_board(self):
        # Every legal board and every landing column must survive a
        # knockback: no exception, no index outside the loop, and never two
        # pieces on the same cell.
        for cells in itertools.combinations(range(gl.LOOP_LEN), 4):
            for loser in range(4):
                for col in range(gl.COLS):
                    landing = gl.fight_landing_index(col)
                    new_indices, _ = gl.apply_knockback(list(cells), loser, landing)
                    self.assertTrue(
                        all(0 <= idx < gl.LOOP_LEN for idx in new_indices),
                        (cells, loser, col, new_indices),
                    )
                    self.assertEqual(
                        len(set(new_indices)), 4, (cells, loser, col, new_indices)
                    )

    def test_apply_knockback_normalizes_legacy_out_of_range_indices(self):
        # A board written before the landing index was normalised can still
        # hold index 12, which is the same cell as index 0. It must not
        # crash the next knockback.
        new_indices, pushes = gl.apply_knockback([1, 2, 3, 12], 0, 12)
        self.assertTrue(all(0 <= idx < gl.LOOP_LEN for idx in new_indices))
        self.assertEqual(len(set(new_indices)), 4)

