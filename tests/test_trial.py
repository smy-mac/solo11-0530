"""Acceptance tests for the pump-replacement trial workflow.

Every scenario is driven through the public entries only:
``drydock.store.write`` / ``drydock.store.read`` (the same entries the CLI and
``audit`` use), with synthetic field readings. The numeric scripts mirror the
two drill sheets in the task brief:

* four candidate curves on chamber A (area 5, capacity 42, start 30, outside 4,
  link closed) with a three-beat adaptive order;
* a joint-hull scene (A/B area 10, capacity 40, outside 2) where a one-beat
  fill route and a three-beat drain route both identify the fast curve and
  hand it to ordinary irrigation/drainage.
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from drydock.demo import ship
from drydock.store import connect, init, read, write

ROOT = Path(__file__).resolve().parents[1]

# Scenario 1 curves (head 0..4, flows as given in the brief).
C1 = [['0', '12'], ['1', '4'], ['2', '4'], ['3', '3'], ['4', '0']]
C2 = [['0', '12'], ['1', '7'], ['2', '5'], ['3', '2'], ['4', '0']]
C3 = [['0', '12'], ['1', '7'], ['2', '5'], ['3', '3'], ['4', '0']]
C4 = [['0', '12'], ['1', '6'], ['2', '4'], ['3', '3'], ['4', '0']]
S1_CURVES = {'C1': C1, 'C2': C2, 'C3': C3, 'C4': C4}
# Stale curve still recorded for the replaced pump before the trial hands over.
S1_OLD_CURVE = [['0', '10'], ['2', '6'], ['4', '0']]

# Scenario 2 curves.
SLOW = [['0', '10'], ['1', '2'], ['2', '0']]
FAST = [['0', '10'], ['1', '6'], ['2', '0']]


def s1_config():
    return {'outside': '4', 'K': '0',
            'chambers': {
                'A': {'area': '5', 'capacity': '42', 'volume': '30'},
                'B': {'area': '10', 'capacity': '40', 'volume': '35'}},
            'pumps': [{'id': 'A', 'chamber': 'A', 'curve': S1_OLD_CURVE}]}


def s1_trial_payload(candidates=('C1', 'C2', 'C3', 'C4'), steps=3,
                     directions=None, low='16', high='42', trial_id='t1'):
    curves = [{'id': cid, 'curve': S1_CURVES[cid]} for cid in candidates]
    return {'trial_id': trial_id, 'pump': 'A', 'steps': steps,
            'directions': [['fill', 'drain'] for _ in range(steps)]
            if directions is None else directions,
            'min_volume': low, 'max_volume': high, 'candidates': curves}


def s2_config():
    return {'outside': '2', 'K': '0',
            'chambers': {
                'A': {'area': '10', 'capacity': '40', 'volume': '20'},
                'B': {'area': '10', 'capacity': '40', 'volume': '35'}},
            'pumps': [{'id': 'A', 'chamber': 'A', 'curve': SLOW}]}


def s2_trial_payload(trial_id='t', directions=None, steps=3):
    return {'trial_id': trial_id, 'pump': 'A', 'steps': steps,
            'directions': ['fill', 'drain'] if directions is None else directions,
            'min_volume': '4', 'max_volume': '40',
            'candidates': [{'id': 'slow', 'curve': SLOW}, {'id': 'fast', 'curve': FAST}]}


class PublicRoute:
    """Tracks scene version/command ids while calling the public write entry."""

    def __init__(self, db, scene):
        self.db, self.scene = db, scene
        self.version = 0
        self.receipts = {}
        self.requests = {}

    def send(self, name, action, payload, reason='OK', command_id=None):
        request = dict(scene=self.scene, command_id=command_id or f'{self.scene}/{name}',
                       expected_version=self.version, action=action, payload=payload)
        self.requests[name] = request
        receipt = write(self.db, request)
        self.receipts[name] = receipt
        if receipt['reason'] != reason:
            raise AssertionError(f'{self.scene}/{name}: expected {reason}, '
                                 f'got {receipt["reason"]}: {json.dumps(receipt, default=str)[:800]}')
        self.version = receipt['version'] if receipt.get('version') is not None else self.version
        return receipt

    def query(self, action, seq=None):
        return read(self.db, self.scene, action, seq)['result']

    def audit(self, seq=None):
        return read(self.db, self.scene, 'audit', seq)['result']

    def release_at(self, seq):
        return read(self.db, self.scene, 'hull release', seq)['result']


class TrialScenarioOneTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'dock.sqlite'
        self.db = self.enterContext(connect(self.path))
        init(self.db)

    def test_adaptive_tree_and_no_fixed_three_beat_string(self):
        route = PublicRoute(self.db, 'plan_s1')
        route.send('configure', 'basin configure', s1_config())
        opened = route.send('open', 'basin trial', s1_trial_payload())
        advice = opened['result']['advice']

        trial = opened['result']['trial']
        self.assertEqual(trial['status'], 'open')
        self.assertEqual((trial['done'], trial['remaining']), (0, 3))
        self.assertEqual(trial['alive'], ['C1', 'C2', 'C3', 'C4'])
        # Opening moves no water and writes no beat account.
        audit = route.audit()
        self.assertEqual(audit['steps'], [])
        self.assertEqual(audit['water']['volumes'], {'A': '30', 'B': '35'})
        self.assertEqual(audit['water']['exchange'], 0)

        rec = advice['recommendation']
        self.assertEqual(rec['direction'], 'fill')
        self.assertEqual(rec['worst_case_beats'], 3)
        self.assertIn('建议第 1 拍进水', '\n'.join(rec['explanation']))
        self.assertIn('154/5', '\n'.join(rec['explanation']))
        self.assertIn('38', '\n'.join(rec['explanation']))
        tree = rec['tree']
        self.assertEqual(tree['direction'], 'fill')
        first = {branch['reading']: branch['candidates'] for branch in tree['branches']}
        self.assertEqual(first, {'34': ['C1', 'C4'], '35': ['C2', 'C3']})

        branch34 = next(b for b in tree['branches'] if b['reading'] == '34')
        self.assertEqual(branch34['next']['direction'], 'drain')
        second = branch34['next']['branches'][0]
        self.assertEqual((second['reading'], second['candidates']), ('22', ['C1', 'C4']))
        self.assertEqual(second['next']['direction'], 'fill')
        finals = {b['reading']: b['candidates'] for b in second['next']['branches']}
        self.assertEqual(finals, {'154/5': ['C1'], '158/5': ['C4']})

        branch35 = next(b for b in tree['branches'] if b['reading'] == '35')
        self.assertEqual(branch35['next']['direction'], 'fill')
        finals35 = {b['reading']: b['candidates'] for b in branch35['next']['branches']}
        self.assertEqual(finals35, {'37': ['C2'], '38': ['C3']})

        # Exhaustive fixed direction strings: within the 3-beat order no string
        # keeps every candidate in [16, 42] and distinguishes all four curves.
        entries3 = [e for e in advice['fixed_strings'] if e['length'] == 3]
        self.assertEqual(len(entries3), 8)
        self.assertFalse(any(e['completes'] for e in entries3))
        self.assertFalse(any(e['completes'] for e in advice['fixed_strings']))

        # The status query exposes the same explainable plan.
        status = route.query('basin trial_status')
        self.assertEqual(status['active_id'], 't1')
        self.assertEqual(status['plan']['recommendation']['direction'], 'fill')

    def test_branch_34_bad_reading_rollback_then_c1_handoff_and_ordinary_job(self):
        route = PublicRoute(self.db, 'trial34_c1')
        route.send('configure', 'basin configure', s1_config())
        opened = route.send('open', 'basin trial', s1_trial_payload())
        open_seq = opened['seq']

        # While the order is open the pump is locked out of ordinary work and
        # the link parameters cannot be changed.
        route.send('arm_blocked', 'basin arm',
                   {'job_id': 'ordinary', 'direction': 'fill', 'pumps': ['A'], 'steps': 1},
                   reason='TRIAL_ACTIVE')
        route.send('link_blocked', 'basin link', {'K': '1'}, reason='TRIAL_ACTIVE')

        # A synthetic reading matching no candidate is rejected outright.
        bad_request = dict(scene=route.scene, command_id=f'{route.scene}/bad',
                          expected_version=route.version, action='basin trial_report',
                          payload={'trial_id': 't1', 'step': 1, 'direction': 'fill',
                                   'volume': '33'})
        bad = write(self.db, bad_request)
        self.assertEqual(bad['status'], 'rejected')
        self.assertEqual(bad['reason'], 'TRIAL_READING_NO_MATCH')
        self.assertEqual(set(bad['result']['candidates']), {'C1', 'C2', 'C3', 'C4'})
        # Re-issuing the identical command returns the historical rejection.
        self.assertEqual(write(self.db, bad_request), bad)

        # Nothing was booked: water, frames (none here), candidates and quota
        # are exactly as before the rejected beat.
        audit = route.audit()
        self.assertEqual(audit['steps'], [])
        self.assertEqual(audit['water']['volumes'], {'A': '30', 'B': '35'})
        self.assertEqual(audit['water']['exchange'], 0)
        status = route.query('basin trial_status')
        self.assertEqual((status['trials']['t1']['done'],
                          status['trials']['t1']['remaining']), (0, 3))
        self.assertEqual(status['trials']['t1']['alive'], ['C1', 'C2', 'C3', 'C4'])
        # The rejected command is part of the audit trail and replay still verifies.
        self.assertTrue(route.audit()['replay_verified'])
        hist_bad = route.audit(seq=bad['seq'])
        self.assertEqual(hist_bad['steps'], [])
        self.assertEqual(hist_bad['water']['volumes'], {'A': '30', 'B': '35'})

        # Correct first reading: A reaches 34 -> C1/C4 (head 2, request 4).
        r1 = route.send('beat1', 'basin trial_report',
                        {'trial_id': 't1', 'step': 1, 'direction': 'fill', 'volume': '34'})
        self.assertEqual(r1['result']['matches'], ['C1', 'C4'])
        p1 = r1['result']['water']['pumps']['A']
        self.assertEqual((p1['head'], p1['requested'], p1['actual'], p1['exchange']),
                         ('2', '4', '4', '4'))
        self.assertEqual(r1['result']['water']['volumes']['A'], '34')
        self.assertEqual(r1['result']['water']['link']['amount'], '0')
        self.assertEqual(r1['result']['trial']['remaining'], 2)

        # Second beat is drain; at the step-start level 34/5 the drain head is
        # clamped to 0, so every candidate moves 12 and A reaches 22.
        r2 = route.send('beat2', 'basin trial_report',
                        {'trial_id': 't1', 'step': 2, 'direction': 'drain', 'volume': '22'})
        self.assertEqual(r2['result']['matches'], ['C1', 'C4'])
        p2 = r2['result']['water']['pumps']['A']
        self.assertEqual((p2['head'], p2['requested'], p2['actual'], p2['exchange']),
                         ('0', '12', '12', '-12'))
        self.assertEqual(r2['result']['water']['volumes']['A'], '22')
        self.assertEqual(r2['result']['trial']['remaining'], 1)

        # Third beat fill at head 2/5 separates C1 (44/5 -> 154/5) from C4.
        r3 = route.send('beat3', 'basin trial_report',
                        {'trial_id': 't1', 'step': 3, 'direction': 'fill', 'volume': '154/5'})
        self.assertEqual(r3['result']['matches'], ['C1'])
        self.assertEqual(r3['result']['chosen'], 'C1')
        self.assertEqual(r3['result']['trial']['status'], 'completed')
        self.assertEqual(r3['result']['trial']['remaining'], 0)
        self.assertEqual(r3['result']['water']['volumes']['A'], '154/5')
        self.assertEqual(r3['result']['water']['pumps']['A']['curve'], C1)

        # Quota only ever decreased with booked beats; exactly three accounts.
        audit = route.audit()
        self.assertEqual([(s['job_id'], s['step']) for s in audit['steps']],
                         [('t1', 1), ('t1', 2), ('t1', 3)])
        self.assertEqual([s['exchange'] for s in audit['steps']], ['4', '-12', '44/5'])
        self.assertEqual(audit['water']['exchange'], '4/5')
        self.assertEqual(audit['water']['volumes'], {'A': '154/5', 'B': '35'})
        self.assertEqual(audit['water']['difference'], '0')
        self.assertTrue(audit['replay_verified'])
        self.assertIn('TRIAL_READING_NO_MATCH', [r['reason'] for r in audit['rejected']])

        # Handoff: the pump entity now carries C1 and ordinary work uses it.
        self.assertEqual(route.query('basin status')['pumps']['A']['curve'], C1)
        route.send('after_arm', 'basin arm',
                   {'job_id': 'ordinary_after', 'direction': 'fill', 'pumps': ['A'], 'steps': 1})
        after = route.send('after_tick', 'basin tick',
                           {'job_id': 'ordinary_after', 'step': 1})
        pa = after['result']['water']['pumps']['A']
        self.assertEqual(pa['curve'], C1)
        self.assertEqual((pa['head'], pa['actual']), ('54/25', '96/25'))
        self.assertEqual(after['result']['water']['volumes']['A'], '866/25')

        # Audit across the handoff: mass balance and full replay still hold, and
        # the pre-trial open checkpoint replays with the order still open.
        audit = route.audit()
        self.assertTrue(audit['replay_verified'])
        self.assertEqual(audit['water']['exchange'], '116/25')
        self.assertEqual(audit['water']['volumes'], {'A': '866/25', 'B': '35'})
        self.assertEqual(audit['water']['difference'], '0')
        open_hist = route.audit(seq=open_seq)
        self.assertEqual(open_hist['steps'], [])
        self.assertEqual(open_hist['state']['trial']['t1']['status'], 'open')

    def test_branch_34_terminal_c4(self):
        route = PublicRoute(self.db, 'trial34_c4')
        route.send('configure', 'basin configure', s1_config())
        route.send('open', 'basin trial', s1_trial_payload())
        route.send('beat1', 'basin trial_report',
                   {'trial_id': 't1', 'step': 1, 'direction': 'fill', 'volume': '34'})
        route.send('beat2', 'basin trial_report',
                   {'trial_id': 't1', 'step': 2, 'direction': 'drain', 'volume': '22'})
        r3 = route.send('beat3', 'basin trial_report',
                        {'trial_id': 't1', 'step': 3, 'direction': 'fill', 'volume': '158/5'})
        self.assertEqual(r3['result']['matches'], ['C4'])
        self.assertEqual(r3['result']['chosen'], 'C4')
        self.assertEqual(r3['result']['water']['volumes']['A'], '158/5')
        self.assertEqual(route.query('basin status')['pumps']['A']['curve'], C4)
        route.send('after_arm', 'basin arm',
                   {'job_id': 'ordinary_after', 'direction': 'fill', 'pumps': ['A'], 'steps': 1})
        after = route.send('after_tick', 'basin tick',
                           {'job_id': 'ordinary_after', 'step': 1})
        pa = after['result']['water']['pumps']['A']
        self.assertEqual((pa['head'], pa['actual']), ('58/25', '92/25'))
        self.assertEqual(after['result']['water']['volumes']['A'], '882/25')
        audit = route.audit()
        self.assertTrue(audit['replay_verified'])
        self.assertEqual(audit['water']['exchange'], '132/25')
        self.assertEqual(audit['water']['difference'], '0')

    def test_branch_35_continues_fill_and_distinguishes_c2_c3(self):
        for scene, terminal, cid, next_actual, final_a in (
                ('trial35_c2', '37', 'C2', '6/5', '191/5'),
                ('trial35_c3', '38', 'C3', '6/5', '196/5')):
            route = PublicRoute(self.db, scene)
            route.send('configure', 'basin configure', s1_config())
            route.send('open', 'basin trial', s1_trial_payload())
            r1 = route.send('beat1', 'basin trial_report',
                            {'trial_id': 't1', 'step': 1, 'direction': 'fill', 'volume': '35'})
            self.assertEqual(r1['result']['matches'], ['C2', 'C3'])
            self.assertEqual(r1['result']['water']['pumps']['A']['actual'], '5')
            r2 = route.send('beat2', 'basin trial_report',
                             {'trial_id': 't1', 'step': 2, 'direction': 'fill', 'volume': terminal})
            self.assertEqual(r2['result']['matches'], [cid])
            self.assertEqual(r2['result']['chosen'], cid)
            # Identified at beat 2 of a 3-beat quota: one beat stays unused.
            self.assertEqual(r2['result']['trial']['done'], 2)
            self.assertEqual(r2['result']['trial']['remaining'], 1)
            self.assertEqual(route.query('basin status')['pumps']['A']['curve'], S1_CURVES[cid])
            route.send('after_arm', 'basin arm',
                       {'job_id': 'ordinary_after', 'direction': 'fill', 'pumps': ['A'], 'steps': 1})
            after = route.send('after_tick', 'basin tick',
                               {'job_id': 'ordinary_after', 'step': 1})
            pa = after['result']['water']['pumps']['A']
            self.assertEqual(pa['curve'], S1_CURVES[cid])
            self.assertEqual(pa['actual'], next_actual)
            self.assertEqual(after['result']['water']['volumes']['A'], final_a)
            audit = route.audit()
            self.assertTrue(audit['replay_verified'])
            self.assertEqual(audit['water']['difference'], '0')


class TrialHullAcceptanceTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'dock.sqlite'
        self.db = self.enterContext(connect(self.path))
        init(self.db)

    def _prepare(self, scene):
        route = PublicRoute(self.db, scene)
        route.send('configure', 'basin configure', s2_config())
        route.send('hull', 'hull register', ship())
        route.send('topup_arm', 'basin arm',
                   {'job_id': 'topup', 'direction': 'fill', 'pumps': ['A'], 'steps': 1})
        topup = route.send('topup_tick', 'basin tick',
                           {'job_id': 'topup', 'step': 1})
        self.assertEqual(topup['result']['water']['volumes']['A'], '30')
        self.assertEqual(topup['result']['water']['pumps']['A']['curve'], SLOW)
        self.assertEqual(topup['result']['water']['frame']['z'], '1')
        return route, topup['seq']

    def test_fill_route_identifies_fast_and_release_opens(self):
        route, topup_seq = self._prepare('hull_fill')
        opened = route.send('trial_open', 'basin trial', s2_trial_payload())
        plan = opened['result']['advice']

        rec = plan['recommendation']
        self.assertEqual(rec['direction'], 'fill')
        self.assertEqual(rec['worst_case_beats'], 1)
        preds = plan['directions']['fill']['predictions']
        self.assertEqual(preds['slow']['end_volume'], '32')
        self.assertEqual(preds['fast']['end_volume'], '36')
        self.assertFalse(preds['slow']['hull_eligible'])
        self.assertTrue(preds['fast']['hull_eligible'])
        # The drain route remains a viable alternative with the exact script.
        drain_fixed = next(e for e in plan['fixed_strings']
                           if e['directions'] == ['drain', 'drain', 'drain'])
        self.assertTrue(drain_fixed['completes'])
        self.assertEqual(drain_fixed['readings']['fast'], ['20', '10', '4'])
        self.assertEqual(drain_fixed['readings']['slow'], ['20', '10', '8'])
        self.assertIn('drain', [a['direction'] for a in plan['alternatives']])

        report = route.send('trial_fill', 'basin trial_report',
                            {'trial_id': 't', 'step': 1, 'direction': 'fill', 'volume': '36'})
        self.assertEqual(report['result']['matches'], ['fast'])
        self.assertEqual(report['result']['chosen'], 'fast')
        water = report['result']['water']
        self.assertEqual(water['volumes']['A'], '36')
        self.assertEqual(water['exchange'], '6')
        self.assertEqual(water['frame']['z'], '3/2')
        self.assertTrue(water['frame']['eligible'])
        release = route.release_at(report['seq'])
        self.assertTrue(release['eligible'])
        self.assertEqual(release['reason'], 'OK')
        self.assertEqual(release['gap'], '1/2')

        route.send('after_arm', 'basin arm',
                   {'job_id': 'after_fill', 'direction': 'fill', 'pumps': ['A'], 'steps': 1})
        after = route.send('after_tick', 'basin tick',
                           {'job_id': 'after_fill', 'step': 1})
        pa = after['result']['water']['pumps']['A']
        self.assertEqual(pa['curve'], FAST)
        self.assertEqual((pa['head'], pa['actual']), ('8/5', '12/5'))
        # The slow curve would only give 4/5 at this head.
        self.assertNotEqual(pa['actual'], '4/5')
        self.assertEqual(after['result']['water']['volumes']['A'], '192/5')

        audit = route.audit()
        self.assertTrue(audit['replay_verified'])
        self.assertEqual([(s['job_id'], s['step']) for s in audit['steps']],
                         [('topup', 1), ('t', 1), ('after_fill', 1)])
        self.assertEqual([s['exchange'] for s in audit['steps']], ['10', '6', '12/5'])
        self.assertEqual(audit['water']['exchange'], '92/5')
        self.assertEqual(audit['water']['volumes'], {'A': '192/5', 'B': '35'})
        self.assertEqual(audit['water']['difference'], '0')
        self.assertEqual(audit['steps'][1]['matches'], ['fast'])
        self.assertEqual(audit['steps'][1]['frame']['z'], '3/2')
        self.assertEqual(audit['state']['frame']['']['z'], '3/2')

        # Old submission seq replay: the pre-replacement top-up is still
        # explained by the old slow curve and its hull frame.
        history = route.audit(seq=topup_seq)
        self.assertEqual(history['steps'][-1]['pumps']['A']['curve'], SLOW)
        self.assertEqual(history['state']['pump']['A']['curve'], SLOW)
        self.assertEqual(history['water']['volumes'], {'A': '30', 'B': '35'})
        self.assertEqual(history['state']['frame']['']['z'], '1')
        old_release = read(self.db, 'hull_fill', 'hull release', topup_seq)['result']
        self.assertFalse(old_release['eligible'])
        self.assertEqual(old_release['reason'], 'HULL_NOT_CLEAR')

    def test_drain_route_identifies_fast_but_release_stays_held(self):
        route, topup_seq = self._prepare('hull_drain')
        route.send('trial_open', 'basin trial', s2_trial_payload())

        r1 = route.send('drain1', 'basin trial_report',
                         {'trial_id': 't', 'step': 1, 'direction': 'drain', 'volume': '20'})
        self.assertEqual(r1['result']['matches'], ['slow', 'fast'])
        self.assertEqual(r1['result']['water']['frame']['z'], '2/3')
        r2 = route.send('drain2', 'basin trial_report',
                         {'trial_id': 't', 'step': 2, 'direction': 'drain', 'volume': '10'})
        self.assertEqual(r2['result']['matches'], ['slow', 'fast'])
        self.assertEqual(r2['result']['water']['frame']['z'], '1/3')
        r3 = route.send('drain3', 'basin trial_report',
                         {'trial_id': 't', 'step': 3, 'direction': 'drain', 'volume': '4'})
        self.assertEqual(r3['result']['matches'], ['fast'])
        self.assertEqual(r3['result']['chosen'], 'fast')
        water3 = r3['result']['water']
        self.assertEqual(water3['volumes']['A'], '4')
        self.assertEqual(water3['exchange'], '-6')
        self.assertEqual(water3['frame']['z'], '2/15')
        self.assertTrue(water3['frame']['qualified'])
        self.assertFalse(water3['frame']['eligible'])

        release = route.release_at(r3['seq'])
        self.assertFalse(release['eligible'])
        self.assertEqual(release['reason'], 'HULL_NOT_CLEAR')
        self.assertEqual(release['gap'], '-13/15')
        certify = route.query('hull certify')
        self.assertFalse(certify['eligible'])
        self.assertEqual(certify['reason'], 'NOT_LANDED')
        self.assertEqual(certify['frame']['regime'], 'mixed')

        # The last trial beat direction is drain; the new ordinary job drains
        # with the identified fast curve and moves exactly 12/5.
        route.send('after_arm', 'basin arm',
                   {'job_id': 'after_drain', 'direction': 'drain', 'pumps': ['A'], 'steps': 1})
        after = route.send('after_tick', 'basin tick',
                           {'job_id': 'after_drain', 'step': 1})
        pa = after['result']['water']['pumps']['A']
        self.assertEqual(pa['curve'], FAST)
        self.assertEqual((pa['head'], pa['actual']), ('8/5', '12/5'))
        self.assertNotEqual(pa['actual'], '4/5')
        self.assertEqual(after['result']['water']['volumes']['A'], '8/5')
        self.assertEqual(after['result']['water']['frame']['z'], '4/75')
        self.assertEqual(after['result']['water']['frame']['reactions']['L']['load'], '142/3')

        audit = route.audit()
        self.assertTrue(audit['replay_verified'])
        self.assertEqual([s['job_id'] for s in audit['steps']],
                         ['topup', 't', 't', 't', 'after_drain'])
        self.assertEqual([s['exchange'] for s in audit['steps']],
                         ['10', '-10', '-10', '-6', '-12/5'])
        self.assertEqual([s['frame']['z'] for s in audit['steps'] if 'frame' in s],
                         ['1', '2/3', '1/3', '2/15', '4/75'])
        self.assertEqual(audit['water']['exchange'], '-92/5')
        self.assertEqual(audit['water']['volumes'], {'A': '8/5', 'B': '35'})
        self.assertEqual(audit['water']['difference'], '0')

        history = route.audit(seq=topup_seq)
        self.assertEqual(history['steps'][-1]['pumps']['A']['curve'], SLOW)
        self.assertEqual(history['state']['pump']['A']['curve'], SLOW)


class TrialValidationTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'dock.sqlite'
        self.db = self.enterContext(connect(self.path))
        init(self.db)
        self.route = PublicRoute(self.db, 'validate')
        self.route.send('configure', 'basin configure', s1_config())

    def open_expect(self, name, payload, reason):
        return self.route.send(name, 'basin trial', payload, reason=reason)

    def test_order_parameter_validation(self):
        base = s1_trial_payload()
        bad = dict(base, candidates=[{'id': 'C1', 'curve': C1}])
        self.open_expect('one_candidate', bad, 'TRIAL_CANDIDATES')
        bad = dict(base, candidates=[{'id': f'C{i}', 'curve': C1} for i in range(5)])
        self.open_expect('five_candidates', bad, 'TRIAL_CANDIDATES')

        for label, curve in (
                ('head_start', [['1', '12'], ['2', '4'], ['4', '0']]),
                ('tail_flow', [['0', '12'], ['1', '4'], ['4', '1']]),
                ('non_monotone', [['0', '12'], ['1', '5'], ['2', '6'], ['4', '0']])):
            payload = dict(base, candidates=[{'id': 'X', 'curve': curve},
                                              {'id': 'Y', 'curve': C2}])
            self.open_expect(f'curve_{label}', payload, 'PUMP_CURVE')

        self.open_expect('steps_zero', dict(base, steps=0), 'INVALID_INTEGER')
        self.open_expect('steps_seven', dict(base, steps=7), 'TRIAL_STEPS')
        self.open_expect('dirs_count', dict(base, directions=[['fill'], ['drain']]),
                         'TRIAL_DIRECTION_COUNT')
        self.open_expect('dirs_bad', dict(base, directions=[['fill', 'sideways']] * 3),
                         'PUMP_DIRECTION')
        self.open_expect('bounds_order', dict(base, min_volume='42', max_volume='16'),
                         'TRIAL_LIMITS')
        self.open_expect('bounds_negative', dict(base, min_volume='-1', max_volume='42'),
                         'NUMBER_RANGE')
        unknown = dict(base, pump='ghost')
        self.open_expect('unknown_pump', unknown, 'MISSING_PUMP')

    def test_one_open_trial_at_a_time_and_running_job_blocks_open(self):
        self.route.send('open1', 'basin trial', s1_trial_payload(trial_id='t1'))
        self.route.send('open2_dup', 'basin trial', s1_trial_payload(trial_id='t1'),
                        reason='DUPLICATE_TRIAL')
        self.route.send('open2_other', 'basin trial', s1_trial_payload(trial_id='t2'),
                        reason='TRIAL_ACTIVE')

        route2 = PublicRoute(self.db, 'running')
        route2.send('configure', 'basin configure', s1_config())
        route2.send('arm', 'basin arm',
                    {'job_id': 'job', 'direction': 'drain', 'pumps': ['A'], 'steps': 2})
        route2.send('tick1', 'basin tick', {'job_id': 'job', 'step': 1})
        route2.send('trial_while_running', 'basin trial', s1_trial_payload(),
                    reason='PUMPS_RUNNING')

    def test_report_guards_and_closed_trial(self):
        # The default order allows both directions at every beat and is the
        # feasible adaptive sheet from the brief.
        self.route.send('open', 'basin trial', s1_trial_payload())
        # Wrong step sequence.
        self.route.send('step2_first', 'basin trial_report',
                        {'trial_id': 't1', 'step': 2, 'direction': 'fill', 'volume': '34'},
                        reason='STEP_SEQUENCE')
        # Missing synthetic reading.
        self.route.send('no_reading', 'basin trial_report',
                        {'trial_id': 't1', 'step': 1, 'direction': 'fill'},
                        reason='MISSING_READING')
        # Unknown trial.
        self.route.send('unknown_trial', 'basin trial_report',
                        {'trial_id': 'nope', 'step': 1, 'direction': 'drain', 'volume': '22'},
                        reason='MISSING_TRIAL')

        # A per-beat direction whitelist is enforced.
        dir_route = PublicRoute(self.db, 'dirguard')
        dir_route.send('configure', 'basin configure', s1_config())
        dir_route.send('open', 'basin trial',
                       s1_trial_payload(trial_id='d', directions=[['drain']] * 3))
        dir_route.send('wrong_direction', 'basin trial_report',
                       {'trial_id': 'd', 'step': 1, 'direction': 'fill', 'volume': '34'},
                       reason='TRIAL_DIRECTION')

        # After unique identification the order is closed and further reports
        # are rejected; the handed-off pump serves the ordinary job.
        route = PublicRoute(self.db, 'closed')
        route.send('configure', 'basin configure', s2_config())
        route.send('topup_arm', 'basin arm',
                   {'job_id': 'topup', 'direction': 'fill', 'pumps': ['A'], 'steps': 1})
        route.send('topup_tick', 'basin tick', {'job_id': 'topup', 'step': 1})
        route.send('open', 'basin trial',
                   s2_trial_payload(trial_id='t2', directions=[['fill']], steps=1))
        identify = route.send('identify', 'basin trial_report',
                              {'trial_id': 't2', 'step': 1, 'direction': 'fill', 'volume': '36'})
        self.assertEqual(identify['result']['matches'], ['fast'])
        route.send('after_closed', 'basin trial_report',
                   {'trial_id': 't2', 'step': 1, 'direction': 'fill', 'volume': '36'},
                   reason='TRIAL_CLOSED')
        # The lock is released: an ordinary job can arm and use the fast curve.
        route.send('ordinary_arm', 'basin arm',
                   {'job_id': 'ordinary', 'direction': 'fill', 'pumps': ['A'], 'steps': 1})
        tick = route.send('ordinary_tick', 'basin tick',
                          {'job_id': 'ordinary', 'step': 1})
        self.assertEqual(tick['result']['water']['pumps']['A']['curve'], FAST)
        self.assertEqual(tick['result']['water']['pumps']['A']['actual'], '12/5')

    def test_unresolvable_beat_is_rejected_before_booking(self):
        route = PublicRoute(self.db, 'unresolvable')
        route.send('configure', 'basin configure', s2_config())
        route.send('open', 'basin trial', s2_trial_payload(trial_id='t', steps=1,
                                                            directions=[['drain']]))
        route.send('illegal_beat', 'basin trial_report',
                   {'trial_id': 't', 'step': 1, 'direction': 'drain', 'volume': '20'},
                   reason='TRIAL_PLAN_UNRESOLVABLE')
        audit = route.audit()
        self.assertEqual(audit['steps'], [])
        self.assertEqual(audit['water']['volumes'], {'A': '20', 'B': '35'})
        status = route.query('basin trial_status')
        self.assertEqual(status['trials']['t']['remaining'], 1)

    def test_short_trial_action_dispatches_report_and_scalar_reading(self):
        # The short ``basin trial`` action opens with an order payload...
        self.route.send('open', 'basin trial', s1_trial_payload(trial_id='d1'))
        # ...and routes a report-shaped payload to the report handler, where a
        # scalar ``reading`` is the reported chamber end volume.
        receipt = self.route.send(
            'via_short_action', 'basin trial',
            {'trial_id': 'd1', 'step': 1, 'direction': 'fill', 'reading': '34'})
        self.assertEqual(receipt['result']['matches'], ['C1', 'C4'])
        self.assertEqual(receipt['result']['water']['volumes']['A'], '34')
        # A magnitude-style actual reading on the next drain beat also matches
        # the capped/clamped prediction (12 moved, A 34 -> 22).
        receipt = self.route.send(
            'magnitude_reading', 'basin trial_report',
            {'trial_id': 'd1', 'step': 2, 'direction': 'drain', 'actual': '12'})
        self.assertEqual(receipt['result']['matches'], ['C1', 'C4'])
        self.assertEqual(receipt['result']['water']['volumes']['A'], '22')


class TrialCliTests(unittest.TestCase):
    def test_cli_trial_entries_and_audit(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        work = Path(folder)
        db = work / 'dock.sqlite'
        exe = sys.executable or str(Path('/proc/self/exe').resolve())

        def invoke(*args, request=None):
            cmd = [exe, '-B', '-m', 'drydock', '--db', str(db), *args]
            if request is not None:
                path = work / 'request.json'
                path.write_text(json.dumps(request), encoding='utf-8')
                cmd += ['--request', str(path)]
            completed = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
            return completed

        completed = invoke('init')
        self.assertEqual(completed.returncode, 0, completed.stderr)
        request = dict(scene='cli_trial', command_id='cli/configure', expected_version=0,
                       action='basin configure', payload=s1_config())
        completed = invoke('basin', 'configure', request=request)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        receipt = json.loads(completed.stdout)
        version = receipt['version']

        request = dict(scene='cli_trial', command_id='cli/open', expected_version=version,
                       action='basin trial', payload=s1_trial_payload(trial_id='cli-t'))
        completed = invoke('basin', 'trial', request=request)
        self.assertEqual(completed.returncode, 0, completed.stdout)
        receipt = json.loads(completed.stdout)
        self.assertEqual(receipt['result']['trial']['status'], 'open')
        version = receipt['version']

        # The trial_tick alias reaches the same report handler.
        request = dict(scene='cli_trial', command_id='cli/beat1', expected_version=version,
                       action='basin trial_tick',
                       payload={'trial_id': 'cli-t', 'step': 1, 'direction': 'fill',
                                'volume': '34'})
        completed = invoke('basin', 'trial_tick', request=request)
        self.assertEqual(completed.returncode, 0, completed.stdout)
        receipt = json.loads(completed.stdout)
        self.assertEqual(receipt['result']['matches'], ['C1', 'C4'])
        version = receipt['version']

        completed = invoke('basin', 'trial_status', '--scene', 'cli_trial')
        self.assertEqual(completed.returncode, 0, completed.stderr)
        status = json.loads(completed.stdout)['result']
        self.assertEqual(status['active_id'], 'cli-t')
        self.assertEqual(status['plan']['alive'], ['C1', 'C4'])

        # A bad reading exits 2 and is rejected through the CLI too.
        request = dict(scene='cli_trial', command_id='cli/bad', expected_version=version,
                       action='basin trial_report',
                       payload={'trial_id': 'cli-t', 'step': 2, 'direction': 'drain',
                                'volume': '99'})
        completed = invoke('basin', 'trial_report', request=request)
        self.assertEqual(completed.returncode, 2)
        self.assertEqual(json.loads(completed.stdout)['reason'], 'TRIAL_READING_NO_MATCH')

        completed = invoke('audit', '--scene', 'cli_trial')
        self.assertEqual(completed.returncode, 0, completed.stderr)
        audit = json.loads(completed.stdout)['result']
        self.assertTrue(audit['replay_verified'])
        self.assertEqual(len(audit['steps']), 1)


if __name__ == '__main__':
    unittest.main()
