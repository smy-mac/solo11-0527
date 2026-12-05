"""Time-boxed gap inspection rounds: planning, receipts, authorization and witness rules."""
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from basculebook import handover
from basculebook.audit import audit
from basculebook.ledger import connect, initialize, query, submit
from basculebook.model import SIDES, State, exact
from fractions import Fraction


def req(op, key, at, data, fact=False):
    request = dict(request_id=key, op=op, at=at, expected_versions={}, data=data)
    if fact:
        request.update(source_id='watch', receipt_id=key)
    return request


class InspectionTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / 'inspection.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)
        observations = dict(angle=0, stationary=True, held=True, sealed=True, road_empty=True,
                            channel_empty=True, barriers=dict.fromkeys(SIDES, 'down'),
                            pins=dict.fromkeys(SIDES, 'in'), gap_limit=5)
        self.send('opening', 'open', 0, {'observations': observations}, fact=True, verb='register')
        self.send('configure', 'cfg', 0,
                  {'sections': ['west', 'middle', 'east'], 'gap_limit': 5}, fact=True, verb='register')

    def send(self, op, key, at, data, fact=False, code='OK', verb='execute'):
        result = submit(self.db, 'road', verb, req(op, key, at, data, fact))
        self.assertEqual(result['code'], code, (op, result.get('missing'), result.get('details')))
        return result

    def round_data(self, checks=None):
        scenarios = [
            {'id': 'A', 'label': '甲', 'gaps': {'left': 4, 'right': 4}},
            {'id': 'B', 'label': '乙', 'gaps': {'left': 5, 'right': 5}},
            {'id': 'C', 'label': '甲', 'gaps': {'left': 4, 'right': 6}},
            {'id': 'D', 'label': '乙', 'gaps': {'left': 6, 'right': 5}},
        ]
        checks = checks or [
            {'id': 'quick', 'kind': 'label', 'seconds': 1},
            {'id': 'left', 'kind': 'side', 'side': 'left', 'seconds': 3},
            {'id': 'right', 'kind': 'side', 'side': 'right', 'seconds': 3},
        ]
        return {'generation': 0, 'start': 10, 'end': 16, 'scenarios': scenarios, 'checks': checks}

    def open_round(self, **overrides):
        data = self.round_data(**overrides)
        self.send('inspect', 'round', 10, data)
        return query(self.db, 'inspection_rounds/0')['objects']['inspection_rounds/0']

    def receipt(self, key, at, check_id, reading, code='OK', action_no=None):
        data = {'generation': 0, 'id': check_id, 'reading': reading}
        if action_no is not None:
            data['action_no'] = action_no
        return self.send('inspection_receipt', key, at, data, fact=True, code=code)

    def view(self, at=None):
        return query(self.db, 'inspection_rounds/0', at=at)['objects']['inspection_rounds/0']

    def control(self, at=None):
        return query(self.db, 'road_control/bridge', at=at)['objects']['road_control/bridge']

    def authorize_and_raise(self, at):
        self.send('authorize', f'az-{at}', at, {})
        self.send('raise', f'raise-{at}', at, {})
        return self.control()['barrier_cycle']

    def raise_barrier(self, side, at, cycle, code='OK'):
        self.send('barrier', f'b-{side}-{at}', at,
                  {'side': side, 'position': 'up', 'generation': 0, 'cycle': cycle},
                  fact=True, code=code)

    def enter_car(self, at, code='OK', key=None):
        self.send('vehicle', key or f'car-{at}', at,
                  {'id': key or 'car', 'trip': 1, 'section': 'west', 'action': 'enter',
                   'direction': 'forward'}, fact=True, code=code)

    def test_default_policy_prefers_quick_check_and_explains_branches(self):
        rnd = self.open_round()
        self.assertEqual(rnd['next_check'], 'quick')
        ranking = [(c['check'], c['opens'], c['earliest_authorization_at'])
                   for c in rnd['plan']['candidates']]
        # Quick check lets two scenarios open; either single precise check only lets one.
        self.assertEqual(ranking, [('quick', 2, 14), ('left', 1, 13), ('right', 1, 13)])
        self.assertEqual(rnd['policy'], 'max_scenarios_then_earliest')
        outcomes = rnd['scenario_outcomes']
        self.assertEqual({sid: outcomes[sid]['earliest_authorization_at'] for sid in 'ABCD'},
                         {'A': 14, 'B': 14, 'C': 14, 'D': 14})
        # None is certifiable before any named receipt comes back.
        self.assertFalse(rnd['can_authorize'])
        self.assertCountEqual(rnd['remaining'], list('ABCD'))

    def test_only_completed_named_receipts_narrow_scenarios(self):
        self.open_round()
        # A reading from an unknown check is rejected and changes nothing.
        self.receipt('bad', 11, 'middle', 4, code='UNKNOWN_CHECK')
        rnd = self.view()
        self.assertCountEqual(rnd['remaining'], list('ABCD'))
        # A receipt before its check can complete is rejected too.
        self.receipt('early', 10, 'left', 4, code='INSPECTION_NOT_DUE')
        rnd = self.view()
        self.assertCountEqual(rnd['remaining'], list('ABCD'))
        # The same check can only run once.
        self.receipt('q', 11, 'quick', '甲')
        self.receipt('q2', 12, 'quick', '甲', code='CHECK_DONE', action_no=2)
        rnd = self.view()
        self.assertCountEqual(rnd['remaining'], ['A', 'C'])

    def test_duplicate_receipt_returns_original_result(self):
        self.open_round()
        original = req('inspection_receipt', 'q1', 11,
                       {'generation': 0, 'id': 'quick', 'reading': '甲'}, True)
        first = submit(self.db, 'road', 'execute', original)
        replayed = submit(self.db, 'road', 'execute', dict(original, request_id='q1-copy'))
        self.assertEqual(first, replayed)
        # A contradicted retransmission under the same fact identity is a conflict.
        conflict = dict(original, request_id='q1-other',
                        data={'generation': 0, 'id': 'quick', 'reading': '乙'})
        self.assertEqual(submit(self.db, 'road', 'execute', conflict)['code'], 'FACT_CONFLICT')

    def test_plan_recomputed_after_each_reading_and_table_swap(self):
        self.open_round()
        self.receipt('q', 11, 'quick', '甲')
        rnd = self.view()
        # Right precise splits A (4) from C (6); the left precise cannot split them.
        self.assertEqual(rnd['next_check'], 'right')
        right = next(c for c in rnd['plan']['candidates'] if c['check'] == 'right')
        self.assertEqual(right['opens'], 1)
        # A slower duration table recomputes the branches in an independent book.
        with closing(connect(self._build_slow_book())) as db:
            self.assertEqual(submit(db, 'road', 'execute', req('inspect', 'r', 10,
                             self._slow_round_data()))['code'], 'OK')
            rnd = query(db, 'inspection_rounds/0')['objects']['inspection_rounds/0']
            # quick (11) + a 4s precise finishes at 15 < 16: two scenarios still open.
            self.assertEqual(rnd['next_check'], 'quick')
            self.assertEqual(next(c for c in rnd['plan']['candidates']
                                  if c['check'] == 'quick')['opens'], 2)
            submit(db, 'road', 'execute', req('inspection_receipt', 'q', 11,
                   {'generation': 0, 'id': 'quick', 'reading': '甲'}, True))
            rnd = query(db, 'inspection_rounds/0')['objects']['inspection_rounds/0']
            # After 甲 (A/C), the 4-second precise finishes at 15 and still saves A.
            self.assertEqual(rnd['next_check'], 'right')
            self.assertEqual(rnd['plan']['candidates'][0]['earliest_authorization_at'], 15)
            # At 5 seconds the follow-up would finish at 16: nothing remains feasible after 甲.
        with closing(connect(self._build_slow_book(5))) as db:
            submit(db, 'road', 'execute', req('inspect', 'r', 10, self._slow_round_data(5)))
            submit(db, 'road', 'execute', req('inspection_receipt', 'q', 11,
                   {'generation': 0, 'id': 'quick', 'reading': '甲'}, True))
            rnd = query(db, 'inspection_rounds/0')['objects']['inspection_rounds/0']
            self.assertEqual(rnd['feasible_checks'], [])
            self.assertEqual(rnd['effective_status'], 'no_feasible_check')

    def _slow_round_data(self, seconds=4):
        return self.round_data(checks=[
            {'id': 'quick', 'kind': 'label', 'seconds': 1},
            {'id': 'left', 'kind': 'side', 'side': 'left', 'seconds': seconds},
            {'id': 'right', 'kind': 'side', 'side': 'right', 'seconds': seconds}])

    def _build_slow_book(self, seconds=4):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(tmp) / 'slow.sqlite'
        with closing(connect(path)) as db:
            initialize(db)
            observations = dict(angle=0, stationary=True, held=True, sealed=True, road_empty=True,
                                channel_empty=True, barriers=dict.fromkeys(SIDES, 'down'),
                                pins=dict.fromkeys(SIDES, 'in'), gap_limit=5)
            submit(db, 'road', 'register', req('opening', 'open', 0,
                   {'observations': observations}, True))
            submit(db, 'road', 'register', req('configure', 'cfg', 0,
                   {'sections': ['west', 'middle', 'east'], 'gap_limit': 5}, True))
        return path

    def test_quick_first_strategy_opens_scenario_b_at_14(self):
        self.open_round()
        self.receipt('q', 11, 'quick', '乙')
        rnd = self.view()
        self.assertCountEqual(rnd['remaining'], ['B', 'D'])
        self.assertEqual(rnd['next_check'], 'left')
        self.receipt('l', 14, 'left', 5)
        rnd = self.view()
        self.assertEqual(rnd['remaining'], ['B'])
        self.assertTrue(rnd['certifiable'])
        cycle = self.authorize_and_raise(14)
        self.raise_barrier('left', 14, cycle)
        self.raise_barrier('right', 15, cycle)
        self.enter_car(15)
        self.assertEqual(self.control()['sealed'], False)

    def test_right_precise_first_opens_scenario_a_at_13(self):
        self.open_round()
        # The planner records the alternative explicitly even though quick is the default.
        rnd = self.view()
        right = next(c for c in rnd['plan']['candidates'] if c['check'] == 'right')
        self.assertEqual(right['earliest_authorization_at'], 13)
        self.receipt('r', 13, 'right', 4)
        rnd = self.view()
        self.assertEqual(rnd['remaining'], ['A'])
        self.assertTrue(rnd['certifiable'])
        cycle = self.authorize_and_raise(13)
        self.raise_barrier('left', 13, cycle)
        self.raise_barrier('right', 13, cycle)
        self.enter_car(13)

    def test_right_precise_first_keeps_b_and_d_sealed_until_expiry(self):
        self.open_round()
        self.receipt('r', 13, 'right', 5)
        rnd = self.view()
        self.assertCountEqual(rnd['remaining'], ['B', 'D'])
        # No check can both finish in time and split B from D (left finishes exactly at 16).
        self.assertEqual(rnd['feasible_checks'], [])
        self.assertEqual(rnd['effective_status'], 'no_feasible_check')
        self.receipt('l', 16, 'left', 5, code='INSPECTION_WINDOW_EXPIRED')
        self.send('authorize', 'az', 16, {}, code='GAP_UNPROVEN')
        expired = self.view(at=16)
        self.assertEqual(expired['effective_status'], 'expired')
        self.assertFalse(expired['can_authorize'])

    def test_over_limit_surviving_scenario_fails_the_round(self):
        # Two scenarios grouped by a label; a valid receipt chain that leaves only an
        # over-limit scenario must keep the road sealed.
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(tmp) / 'exhaust.sqlite'
        with closing(connect(path)) as db:
            initialize(db)
            observations = dict(angle=0, stationary=True, held=True, sealed=True, road_empty=True,
                                channel_empty=True, barriers=dict.fromkeys(SIDES, 'down'),
                                pins=dict.fromkeys(SIDES, 'in'), gap_limit=5)
            submit(db, 'road', 'register', req('opening', 'open', 0,
                   {'observations': observations}, True))
            submit(db, 'road', 'register', req('configure', 'cfg', 0,
                   {'sections': ['west', 'middle', 'east'], 'gap_limit': 5}, True))
            # X=(4,4) within the 5 mm limit, Y=(6,6) over it; the label groups them.
            data = {'generation': 0, 'start': 10, 'end': 16,
                    'scenarios': [
                        {'id': 'X', 'label': '甲', 'gaps': {'left': 4, 'right': 4}},
                        {'id': 'Y', 'label': '乙', 'gaps': {'left': 6, 'right': 6}}],
                    'checks': [
                        {'id': 'quick', 'kind': 'label', 'seconds': 1},
                        {'id': 'left', 'kind': 'side', 'side': 'left', 'seconds': 2},
                        {'id': 'right', 'kind': 'side', 'side': 'right', 'seconds': 2}]}
            self.assertEqual(submit(db, 'road', 'execute', req('inspect', 'r', 10, data))['code'], 'OK')
            # Readings inconsistent with the table's own scenarios are refused outright.
            bad = submit(db, 'road', 'execute', req('inspection_receipt', 'bad', 12,
                        {'generation': 0, 'id': 'left', 'reading': 9}, True))
            self.assertEqual(bad['code'], 'IMPOSSIBLE_READING')
            # A valid chain that leaves only the over-limit scenario keeps the road sealed.
            submit(db, 'road', 'execute', req('inspection_receipt', 'q', 11,
                   {'generation': 0, 'id': 'quick', 'reading': '乙'}, True))
            submit(db, 'road', 'execute', req('inspection_receipt', 'l', 13,
                   {'generation': 0, 'id': 'left', 'reading': 6}, True))
            rnd = query(db, 'inspection_rounds/0')['objects']['inspection_rounds/0']
            self.assertEqual(rnd['remaining'], ['Y'])
            self.assertFalse(rnd['certifiable'])
            # The over-limit precise receipt is also a hard gap witness, so the round fails.
            self.assertEqual(rnd['effective_status'], 'failed')
            self.assertEqual(rnd['fail_reason'], 'witness_over_limit')
            self.assertEqual(submit(db, 'road', 'execute',
                             req('authorize', 'az', 13, {}))['code'], 'GAP_UNPROVEN')
            self.assertEqual(audit(db)['code'], 'OK')

    def test_successive_named_receipts_narrow_to_one_certifiable_scenario(self):
        # Two in-limit scenarios with a label split: the left precise reading is shared,
        # then the right precise reading disambiguates and certifies the surviving scenario.
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(tmp) / 'exhaust.sqlite'
        with closing(connect(path)) as db:
            initialize(db)
            observations = dict(angle=0, stationary=True, held=True, sealed=True, road_empty=True,
                                channel_empty=True, barriers=dict.fromkeys(SIDES, 'down'),
                                pins=dict.fromkeys(SIDES, 'in'), gap_limit=5)
            submit(db, 'road', 'register', req('opening', 'open', 0,
                   {'observations': observations}, True))
            submit(db, 'road', 'register', req('configure', 'cfg', 0,
                   {'sections': ['west', 'middle', 'east'], 'gap_limit': 5}, True))
            # P=(4,4) and Q=(4,5): identical labels and identical left gaps, distinct right.
            data = {'generation': 0, 'start': 10, 'end': 16,
                    'scenarios': [
                        {'id': 'P', 'label': '甲', 'gaps': {'left': 4, 'right': 4}},
                        {'id': 'Q', 'label': '甲', 'gaps': {'left': 4, 'right': 5}}],
                    'checks': [
                        {'id': 'left', 'kind': 'side', 'side': 'left', 'seconds': 1},
                        {'id': 'right', 'kind': 'side', 'side': 'right', 'seconds': 1}]}
            submit(db, 'road', 'execute', req('inspect', 'r', 10, data))
            # Left 4 is compatible with both; right 5 then leaves only Q.
            submit(db, 'road', 'execute', req('inspection_receipt', 'l', 11,
                   {'generation': 0, 'id': 'left', 'reading': 4}, True))
            submit(db, 'road', 'execute', req('inspection_receipt', 'rr', 12,
                   {'generation': 0, 'id': 'right', 'reading': 5}, True))
            rnd = query(db, 'inspection_rounds/0')['objects']['inspection_rounds/0']
            self.assertEqual(rnd['remaining'], ['Q'])
            self.assertTrue(rnd['certifiable'])
            self.assertEqual(audit(db)['code'], 'OK')

    def test_over_limit_hard_witness_revokes_authorization_and_raise_tasks(self):
        self.open_round()
        self.receipt('q', 11, 'quick', '乙')
        self.receipt('l', 14, 'left', 5)
        cycle = self.authorize_and_raise(14)
        self.raise_barrier('left', 14, cycle)
        # New hard witness through the original gap entry: right side 6 mm exceeds the 5 mm limit.
        self.send('gap', 'g6', 15, {'side': 'right', 'generation': 0, 'gap': 6}, fact=True)
        control = self.control()
        self.assertFalse(control['opening_authorized'])
        self.assertEqual(control['raise_tasks'], [])
        rnd = self.view()
        self.assertEqual(rnd['status'], 'failed')
        self.assertEqual(rnd['fail_reason'], 'witness_over_limit')
        # An ordinary right-barrier receipt cannot complete the opening.
        self.raise_barrier('right', 15, cycle, code='NO_RAISE_TASK')
        # The left barrier fact remains on record.
        left = query(self.db, 'barrier_receipts/left')['objects']['barrier_receipts/left']
        self.assertEqual(left['position'], 'up')
        self.enter_car(15, code='ROAD_CLOSED')

    def test_reopened_book_replay_of_old_receipt_cannot_restore_round(self):
        self.open_round()
        self.receipt('q', 11, 'quick', '乙')
        self.receipt('l', 14, 'left', 5)
        self.authorize_and_raise(14)
        self.send('gap', 'g6', 15, {'side': 'right', 'generation': 0, 'gap': 6}, fact=True)
        old = req('inspection_receipt', 'l', 14,
                  {'generation': 0, 'id': 'left', 'reading': 5}, True)
        self.db.close()
        with closing(connect(self.path)) as db:
            replayed = submit(db, 'road', 'execute', dict(old, request_id='l-again'))
            self.assertEqual(replayed['code'], 'OK')
            rnd = query(db, 'inspection_rounds/0')['objects']['inspection_rounds/0']
            self.assertEqual(rnd['status'], 'failed')
            self.assertEqual(submit(db, 'road', 'execute',
                             req('authorize', 'az2', 15, {}))['code'], 'GAP_UNPROVEN')
            self.assertEqual(audit(db)['code'], 'OK')

    def test_expired_witness_blocks_late_right_barrier_and_entry(self):
        self.open_round()
        self.receipt('q', 11, 'quick', '乙')
        self.receipt('l', 14, 'left', 5)
        cycle = self.authorize_and_raise(14)
        self.raise_barrier('left', 14, cycle)
        # No over-limit report; the right barrier is simply delayed to the expiry second.
        self.raise_barrier('right', 16, cycle, code='GAP_UNPROVEN')
        projected = self.control(at=16)
        self.assertFalse(projected.get('effective_opening_authorized', True))
        self.assertEqual(projected['raise_tasks'], [])
        self.enter_car(16, code='ROAD_CLOSED')

    def test_book_without_time_boxed_round_uses_ordinary_two_side_gaps(self):
        # No inspection round: the original bilateral gap receipts remain the only valid basis.
        self.send('gap', 'gl', 9, {'side': 'left', 'generation': 0, 'gap': 4}, fact=True)
        self.send('authorize', 'az1', 9, {}, code='GAP_UNPROVEN')
        self.send('gap', 'gr', 9, {'side': 'right', 'generation': 0, 'gap': 6}, fact=True)
        self.send('authorize', 'az2', 9, {}, code='GAP_UNPROVEN')
        self.send('gap', 'gr2', 10, {'side': 'right', 'generation': 0, 'gap': 5,
                                     'action_no': 2}, fact=True)
        self.send('authorize', 'az3', 10, {})
        self.send('raise', 'raise', 10, {})
        cycle = self.control()['barrier_cycle']
        self.raise_barrier('left', 10, cycle)
        self.raise_barrier('right', 10, cycle)
        self.enter_car(10)
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_ordinary_entry_refused_before_both_barriers_raised_under_round(self):
        self.open_round()
        self.receipt('r', 13, 'right', 4)
        self.authorize_and_raise(13)
        cycle = self.control()['barrier_cycle']
        self.raise_barrier('left', 13, cycle)
        # Only one barrier is up: ordinary entry stays refused.
        self.enter_car(13, code='ROAD_CLOSED', key='early-car')
        self.raise_barrier('right', 13, cycle)
        self.enter_car(13, key='late-car')


    def test_exhausted_state_when_no_original_scenario_survives(self):
        # Defensive branch: valid inputs cannot produce this, but a tampered projection must
        # still report the round as unusable rather than certify an empty remainder.
        gap = exact(Fraction(4))
        round_row = {'id': '0', 'generation': 0, 'start': 10, 'end': 16, 'status': 'active',
                     'scenarios': [{'id': 'P', 'label': '甲', 'gaps': {'left': gap, 'right': gap}},
                                   {'id': 'Q', 'label': '乙', 'gaps': {'left': gap, 'right': gap}}],
                     'checks': [{'id': 'quick', 'kind': 'label', 'side': None, 'seconds': 1}]}
        rows = {
            ('road_control', 'bridge'): {'gap_limit': exact(Fraction(5))},
            ('inspection_rounds', '0'): round_row,
            ('inspection_receipts', '0:quick'): {'round': '0', 'check': 'quick', 'reading': '丙',
                                                  'completed_at': 11, 'at': 11, 'seq': 1},
        }
        state = State(rows, {'at': 12})
        result = handover.round_state(state, round_row)
        self.assertEqual(result['remaining'], [])
        self.assertEqual(result['effective_status'], 'exhausted')
        self.assertFalse(result['certifiable'])
        with self.assertRaises(handover.Denied) as caught:
            handover.gap_gate(state, 0)
        self.assertEqual(caught.exception.code, 'GAP_UNPROVEN')


if __name__ == '__main__':
    unittest.main()
