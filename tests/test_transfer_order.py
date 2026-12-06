"""Acceptance tests for the directed ballast-transfer ticket (倒水单).

Every scenario is driven through the public write/read service on a local
SQLite database; rejected commands must leave inventory untouched and repeated
leg reports must return the original receipt.
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from drydock.demo import TRANSFER_ROUTES, door, transfer_config
from drydock.store import connect, init, read, write

ROOT = Path(__file__).resolve().parents[1]


class Ledger:
    """Small version-tracking client over the public write/read API."""

    def __init__(self, db, scene):
        self.db, self.scene = db, scene
        self.version = 0
        self.receipts = {}
        self.last_request = None

    def request(self, cid, action, payload, version=None):
        return dict(scene=self.scene, command_id=f'{self.scene}/{cid}',
                    expected_version=self.version if version is None else version,
                    action=action, payload=payload)

    def send(self, cid, action, payload=None, reason='OK'):
        request = self.request(cid, action, payload or {})
        self.last_request = request
        receipt = write(self.db, request)
        self.receipts[cid] = receipt
        if receipt['reason'] != reason:
            raise AssertionError(f'{self.scene}/{cid}: expected reason {reason!r}, '
                                 f'got {receipt["reason"]!r}: {receipt}')
        self.version = receipt['version'] or 0
        return receipt

    def raw(self, request):
        self.last_request = request
        return write(self.db, request)

    def audit(self):
        return read(self.db, self.scene)['result']

    def view(self, action, seq=None):
        return read(self.db, self.scene, action, seq)['result']

    def volumes(self):
        return self.audit()['water']['volumes']

    def order(self, oid):
        return self.audit()['state']['transfer_order'][oid]

    def pour(self, cid, oid, side, node, direction, reason='OK', **extra):
        payload = {'order_id': oid, 'side': side, 'node': node, 'direction': direction}
        payload.update(extra)
        return self.send(cid, 'gate pour', payload, reason)

    def open_order(self, cid='order', oid=None, quota='1', amount='1', max_steps=2,
                  routes=None, left='3', right='1', policy=None, reason='OK'):
        payload = {'order_id': oid or f'{self.scene}-o', 'left': left, 'right': right,
                   'amount': amount, 'max_steps': max_steps, 'outside_quota': quota,
                   'routes': TRANSFER_ROUTES if routes is None else routes}
        if policy is not None:
            payload['policy'] = policy
        return self.send(cid, 'gate order', payload, reason)

    def setup_dock(self, config=None, gate=None):
        self.send('cfg', 'basin configure', config or transfer_config())
        self.send('door', 'gate configure', gate or door())


class TransferOrderTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'transfer.sqlite'
        self.db = self.enterContext(connect(self.path))
        init(self.db)

    # ------------------------------------------------------------------ opening

    def test_opening_recommends_explicit_tradeoff_and_moves_nothing(self):
        led = Ledger(self.db, 'plan')
        led.setup_dock()
        receipt = led.open_order()
        self.assertEqual(receipt['status'], 'accepted')
        order = receipt['result']
        self.assertEqual(order['status'], 'open')
        self.assertEqual(order['steps_used'], 0)
        self.assertEqual(order['legs'], [])
        # Opening only approves the routing: no inventory moved.
        self.assertEqual(led.volumes(), {'A': '34', 'B': '35'})
        state = led.audit()['state']
        self.assertEqual(state['ballast']['left']['volume'], '2')
        self.assertEqual(state['ballast']['right']['volume'], '2')

        rec = order['recommendation']
        # Default取舍: least gross outside use -> borrow A first, repay A last.
        self.assertEqual(rec['policy'], 'minimize_outside')
        self.assertEqual([(s['side'], s['node'], s['direction']) for s in rec['legs']],
                         [('left', 'A', 'in'), ('right', 'A', 'out')])
        self.assertEqual(rec['metrics'], {
            'legs': 2, 'outside_used': '0', 'A_start': '34', 'A_after_first': '33',
            'A_min': '33', 'A_final': '34'})
        self.assertIn('外水', rec['tradeoff'])
        self.assertIn('33', rec['tradeoff'])

        # The other sign-off preserves A's existing stock (outside first).
        alt = order['alternative']
        self.assertEqual(alt['policy'], 'preserve_A_stock')
        self.assertEqual([(s['side'], s['node']) for s in alt['legs']],
                         [('left', 'outside'), ('right', 'A')])
        self.assertEqual(alt['metrics']['A_after_first'], '34')
        self.assertEqual(alt['metrics']['A_final'], '35')
        self.assertEqual(alt['metrics']['outside_used'], '1')

        # All three feasible sequences are listed; right-first is impossible
        # because the seat margin drops 1 -> 0 before the required seal margin.
        sequences = [[(s['side'], s['node'], s['direction']) for s in plan['legs']]
                     for plan in order['plans']]
        self.assertIn([('left', 'A', 'in'), ('right', 'A', 'out')], sequences)
        self.assertIn([('left', 'outside', 'in'), ('right', 'A', 'out')], sequences)
        self.assertIn([('left', 'A', 'in'), ('right', 'outside', 'out')], sequences)
        for seq in sequences:
            self.assertFalse(seq[0][0] == 'right')

        # Public query surfaces the ticket too.
        viewed = led.view('gate orders')['orders'][f'{led.scene}-o']
        self.assertEqual(viewed['id'], f'{led.scene}-o')
        status = read(self.db, led.scene, 'basin status')['result']
        self.assertIn(f'{led.scene}-o', status['transfer_orders'])

    def test_explicit_preserve_A_policy_becomes_recommendation(self):
        led = Ledger(self.db, 'keepA')
        led.setup_dock()
        order = led.open_order(policy='preserve_A_stock')['result']
        self.assertEqual(order['recommendation']['policy'], 'preserve_A_stock')
        self.assertEqual([(s['side'], s['node']) for s in order['recommendation']['legs']],
                         [('left', 'outside'), ('right', 'A')])

    def test_opening_validation_rejects_bad_shapes_without_entities(self):
        led = Ledger(self.db, 'badopen')
        led.setup_dock()
        before_scenes = self.db.execute('SELECT count(*) FROM scenarios').fetchone()[0]

        # Target gap not an integer multiple of the fixed leg amount.
        bad = led.open_order(cid='bad-div', amount='2', reason='ORDER_STEP_DIVISIBILITY')
        self.assertEqual(bad['status'], 'rejected')
        self.assertNotIn(f'{led.scene}-o', led.audit()['state']['transfer_order'])

        # More than eight operations are forbidden.
        bad = led.open_order(cid='bad-max', max_steps=9, reason='ORDER_STEP_LIMIT')
        self.assertEqual(bad['reason'], 'ORDER_STEP_LIMIT')

        # No compatible directed pipe for a moving side.
        routes = [{'side': 'left', 'node': 'A', 'direction': 'out'},
                  {'side': 'right', 'node': 'A', 'direction': 'in'}]
        bad = led.open_order(cid='bad-routes', routes=routes, reason='ORDER_ROUTE_INVALID')
        self.assertEqual(bad['reason'], 'ORDER_ROUTE_INVALID')

        # Malformed route endpoint.
        bad = led.open_order(cid='bad-node',
                             routes=[{'side': 'left', 'node': 'B', 'direction': 'in'}],
                             reason='ORDER_ROUTE_INVALID')
        self.assertEqual(bad['reason'], 'ORDER_ROUTE_INVALID')
        self.assertEqual(self.db.execute('SELECT count(*) FROM scenarios').fetchone()[0],
                         before_scenes)
        # The dock state is untouched.
        self.assertEqual(led.volumes(), {'A': '34', 'B': '35'})

    # ------------------------------------------------------- rejected leg safety

    def test_right_first_breaks_seal_and_moves_nothing(self):
        led = Ledger(self.db, 'rightfirst')
        led.setup_dock()
        led.open_order()
        receipt = led.pour('r-first-a', f'{led.scene}-o', 'right', 'A', 'out',
                           reason='SEAL_LIMIT')
        # Margin would be 0 t against the required 1 t.
        self.assertEqual(receipt['result']['gate']['seat_margin'], '0')
        audit = led.audit()
        self.assertEqual(audit['water']['volumes'], {'A': '34', 'B': '35'})
        self.assertEqual(audit['state']['ballast']['right']['volume'], '2')
        self.assertEqual(audit['state']['ballast']['left']['volume'], '2')
        self.assertEqual(led.order(f'{led.scene}-o')['legs'], [])

        # Unloading right to the outside end has the same seal consequence.
        led.pour('r-first-out', f'{led.scene}-o', 'right', 'outside', 'out',
                 reason='SEAL_LIMIT')
        self.assertEqual(led.order(f'{led.scene}-o')['legs'], [])
        self.assertEqual(led.volumes()['A'], '34')

    def test_quota_and_route_and_closed_order_rejections(self):
        led = Ledger(self.db, 'guard')
        led.setup_dock()
        led.open_order(quota='0')
        # Outside end has zero gross quota: both directions are blocked.
        led.pour('l-out', f'{led.scene}-o', 'left', 'outside', 'in',
                 reason='OUTSIDE_QUOTA_EXCEEDED')
        self.assertEqual(led.order(f'{led.scene}-o')['outside_used'], '0')
        # Undeclared endpoint and an undeclared directed pipe are rejected.
        led.pour('l-b', f'{led.scene}-o', 'left', 'B', 'in', reason='ORDER_ROUTE_INVALID')
        led.pour('l-wrong-dir', f'{led.scene}-o', 'left', 'A', 'out',
                 reason='ORDER_ROUTE_INVALID')
        self.assertEqual(led.order(f'{led.scene}-o')['legs'], [])
        self.assertEqual(led.volumes(), {'A': '34', 'B': '35'})

        # Settle via the zero-outside A route, then the ticket is closed.
        led.pour('l-a', f'{led.scene}-o', 'left', 'A', 'in')
        led.pour('r-a', f'{led.scene}-o', 'right', 'A', 'out')
        self.assertEqual(led.order(f'{led.scene}-o')['status'], 'completed')
        led.pour('again', f'{led.scene}-o', 'left', 'A', 'in', reason='ORDER_CLOSED')

    def test_leg_must_advance_toward_target(self):
        led = Ledger(self.db, 'toward')
        led.setup_dock()
        # The extra opposite-direction pipe is declared but can never serve the
        # left target (which needs +1); reporting it must be rejected.
        routes = TRANSFER_ROUTES + [{'side': 'left', 'node': 'A', 'direction': 'out'}]
        led.open_order(routes=routes)
        led.pour('l-backward', f'{led.scene}-o', 'left', 'A', 'out',
                 reason='ORDER_TARGET_STEP')
        self.assertEqual(led.order(f'{led.scene}-o')['legs'], [])
        self.assertEqual(led.volumes()['A'], '34')

    # --------------------------------------------- account 1: outside first, hold

    def test_outside_first_tick_held_then_repay_into_A(self):
        led = Ledger(self.db, 'acc_out')
        led.setup_dock()
        led.open_order(quota='1')
        first = led.pour('leg-out-left', f'{led.scene}-o', 'left', 'outside', 'in')
        self.assertEqual(first['result']['order']['outside_used'], '1')
        self.assertEqual(led.audit()['water']['volumes'], {'A': '34', 'B': '35'})
        # Intermediate balance stays closed: outside-direct leg is ticket-only.
        water = led.audit()['water']
        self.assertEqual(water['order_exchange'], 0)
        self.assertEqual(water['order_outside'], '1')
        self.assertEqual(water['difference'], '0')

        led.send('arm', 'basin arm',
                 {'job_id': 'job', 'direction': 'fill', 'pumps': ['fillA'], 'steps': 1})
        tick = led.send('tick-blocked', 'basin tick', {'job_id': 'job', 'step': 1},
                        reason='ORDER_UNREACHABLE')
        self.assertEqual(tick['status'], 'paused')
        self.assertEqual(tick['result']['candidate']['candidate_volumes']['A'], '35')

        audit = led.audit()
        # The beat is preserved: no tick evidence, no progress, inventories fixed.
        self.assertEqual(audit['steps'], [])
        self.assertEqual(audit['water']['volumes'], {'A': '34', 'B': '35'})
        self.assertEqual(audit['state']['ballast']['left']['volume'], '3')
        self.assertEqual(audit['state']['ballast']['right']['volume'], '2')
        job = audit['state']['job']['job']
        self.assertEqual(job['status'], 'paused')
        self.assertEqual(job['actual'], 'stopped')
        self.assertEqual(job['blocker'], 'ORDER_UNREACHABLE')
        self.assertIsNotNone(job['candidate'])

        # The original后半程 (right -> A) is still legal and settles the order.
        repay = led.pour('leg-right-A', f'{led.scene}-o', 'right', 'A', 'out')
        self.assertTrue(repay['result']['completed'])
        audit = led.audit()
        self.assertEqual(audit['water']['volumes'], {'A': '35', 'B': '35'})
        self.assertEqual(audit['state']['ballast']['left']['volume'], '3')
        self.assertEqual(audit['state']['ballast']['right']['volume'], '1')
        self.assertEqual(audit['state']['transfer_order'][f'{led.scene}-o']['status'],
                         'completed')
        self.assertEqual(audit['water']['difference'], '0')
        self.assertEqual(audit['water']['order_exchange'], '1')
        self.assertTrue(audit['replay_verified'])

    # ---------------------------------------------- account 2: A borrow + refill

    def test_A_borrow_pump_refill_then_repay(self):
        led = Ledger(self.db, 'acc_a')
        led.setup_dock()
        led.open_order(quota='1')
        borrow = led.pour('leg-A-left', f'{led.scene}-o', 'left', 'A', 'in')
        self.assertEqual(borrow['result']['leg']['after']['A'], '33')
        self.assertEqual(borrow['result']['gate']['seat_margin'], '2')
        water = led.audit()['water']
        self.assertEqual(water['volumes']['A'], '33')
        # A -> ballast is counted as negative dock-chamber exchange.
        self.assertEqual(water['order_exchange'], '-1')
        self.assertEqual(water['difference'], '0')

        led.send('arm', 'basin arm',
                 {'job_id': 'job', 'direction': 'fill', 'pumps': ['fillA'], 'steps': 1})
        tick = led.send('tick-1', 'basin tick', {'job_id': 'job', 'step': 1})
        water_ev = tick['result']['water']
        self.assertEqual(water_ev['pumps']['fillA']['head'], '0')
        self.assertEqual(water_ev['pumps']['fillA']['requested'], '1')
        self.assertEqual(water_ev['pumps']['fillA']['actual'], '1')
        self.assertEqual(water_ev['volumes']['A'], '34')
        reach = water_ev['transfer_order']
        self.assertTrue(reach['reachable'])
        self.assertEqual([(s['side'], s['node']) for s in reach['recommended']['legs']],
                         [('right', 'A')])

        repay = led.pour('leg-right-A', f'{led.scene}-o', 'right', 'A', 'out')
        self.assertTrue(repay['result']['completed'])
        audit = led.audit()
        self.assertEqual(audit['water']['volumes'], {'A': '35', 'B': '35'})
        self.assertEqual(audit['water']['difference'], '0')
        self.assertEqual(audit['water']['pump_exchange'], '1')
        self.assertEqual(audit['water']['order_exchange'], '0')
        self.assertTrue(audit['replay_verified'])
        legs = audit['state']['transfer_order'][f'{led.scene}-o']['legs']
        self.assertEqual([(l['index'], l['side'], l['node'], l['direction']) for l in legs],
                         [(1, 'left', 'A', 'in'), (2, 'right', 'A', 'out')])

    # --------------------------------- account 3: quota 2 unlocks route switch

    def test_quota_two_allows_switching_right_to_outside(self):
        led = Ledger(self.db, 'acc_q2')
        led.setup_dock()
        led.open_order(quota='2')
        led.pour('leg-out-left', f'{led.scene}-o', 'left', 'outside', 'in')
        led.send('arm', 'basin arm',
                  {'job_id': 'job', 'direction': 'fill', 'pumps': ['fillA'], 'steps': 1})
        tick = led.send('tick-1', 'basin tick', {'job_id': 'job', 'step': 1})
        # Candidate A is full; the only legal completion is right -> outside.
        self.assertEqual(tick['status'], 'accepted')
        self.assertEqual(tick['result']['water']['volumes']['A'], '35')
        reach = tick['result']['water']['transfer_order']
        self.assertEqual(reach['plans'], 1)
        self.assertEqual([(s['side'], s['node']) for s in reach['recommended']['legs']],
                         [('right', 'outside')])

        finish = led.pour('leg-right-out', f'{led.scene}-o', 'right', 'outside', 'out')
        self.assertTrue(finish['result']['completed'])
        order = finish['result']['order']
        self.assertEqual(order['outside_used'], '2')  # gross, both ends count
        audit = led.audit()
        self.assertEqual(audit['water']['volumes'], {'A': '35', 'B': '35'})
        self.assertEqual(audit['water']['order_outside'], '2')
        self.assertEqual(audit['water']['order_exchange'], 0)
        self.assertEqual(audit['water']['pump_exchange'], '1')
        self.assertEqual(audit['water']['difference'], '0')
        self.assertTrue(audit['replay_verified'])

    # ------------------------------------------------------------- idempotency

    def test_duplicate_leg_report_returns_original_receipt(self):
        led = Ledger(self.db, 'dup')
        led.setup_dock()
        led.open_order()
        request = led.request('leg-1', 'gate pour',
                              {'order_id': f'{led.scene}-o', 'side': 'left',
                               'node': 'A', 'direction': 'in'})
        first = write(self.db, request)
        self.assertEqual(first['status'], 'accepted')
        # Same command id and canonical payload -> the stored original receipt.
        second = write(self.db, dict(request))
        self.assertEqual(second, first)
        self.assertEqual(second['seq'], first['seq'])
        # Exactly one posted leg and one command row for the id.
        self.assertEqual(len(led.order(f'{led.scene}-o')['legs']), 1)
        count = self.db.execute('SELECT count(*) FROM commands WHERE id=?',
                                (f'{led.scene}/leg-1',)).fetchone()[0]
        self.assertEqual(count, 1)

    # --------------------------------------------- ordinary paths are guarded

    def test_open_order_blocks_ballast_and_move_but_fault_and_restore_work(self):
        led = Ledger(self.db, 'guardrail')
        led.setup_dock()
        led.open_order()

        led.send('ballast-try', 'gate ballast', {'left': '3', 'right': '1'},
                 reason='ORDER_ACTIVE')
        self.assertEqual(led.audit()['state']['ballast']['left']['volume'], '2')
        led.send('move-try', 'gate move', {'target': 'float_locked'}, reason='ORDER_ACTIVE')
        self.assertEqual(led.audit()['state']['gate']['']['position'], 'seated')

        # Fault registration is not part of the ticket办理 and still lands.
        fault = led.send('fault', 'gate fault', {'generation': 0, 'reason': 'TEST_FAULT'})
        self.assertEqual(fault['result']['position'], 'unknown')
        self.assertEqual(led.audit()['state']['gate']['']['generation'], 1)

        # Unknown gate position forbids further pouring.
        led.pour('pour-while-unknown', f'{led.scene}-o', 'left', 'A', 'in',
                 reason='GATE_UNKNOWN')
        self.assertEqual(led.order(f'{led.scene}-o')['legs'], [])

        # Stale generation evidence rejected; fresh inspection restores seated.
        led.send('restore-old', 'gate restore',
                 {'generation': 0, 'seated': True, 'evidence_id': 'old-ev'},
                 reason='GATE_GENERATION')
        led.send('restore', 'gate restore',
                 {'generation': 1, 'seated': True, 'evidence_id': 'new-ev'})
        self.assertEqual(led.audit()['state']['gate']['']['position'], 'seated')

        # The ticket can now run to completion, after which ordinary ballast works.
        led.pour('l-a', f'{led.scene}-o', 'left', 'A', 'in')
        led.pour('r-a', f'{led.scene}-o', 'right', 'A', 'out')
        self.assertEqual(led.order(f'{led.scene}-o')['status'], 'completed')
        led.send('ordinary-ballast', 'gate ballast', {'left': '3', 'right': '1'})
        self.assertEqual(led.audit()['state']['ballast']['left']['volume'], '3')

    # ------------------------------------------------- resume preview gating

    def test_resume_preview_also_enforces_reachability(self):
        led = Ledger(self.db, 'resume')
        led.setup_dock()
        led.open_order(quota='1')
        led.pour('leg-out-left', f'{led.scene}-o', 'left', 'outside', 'in')
        led.send('arm', 'basin arm',
                 {'job_id': 'job', 'direction': 'fill', 'pumps': ['fillA'], 'steps': 1})
        led.send('tick-blocked', 'basin tick', {'job_id': 'job', 'step': 1},
                 reason='ORDER_UNREACHABLE')

        # Resuming while the dead-end candidate still stands must be refused too.
        led.send('resume-blocked', 'basin resume', {}, reason='ORDER_UNREACHABLE')
        self.assertEqual(led.audit()['state']['job']['job']['status'], 'paused')

        # Repay into A closes the ticket and restores a legal pump beat (A full).
        led.pour('leg-right-A', f'{led.scene}-o', 'right', 'A', 'out')
        resumed = led.send('resume', 'basin resume', {})
        self.assertEqual(resumed['result']['job']['status'], 'ready')
        tick = led.send('tick-1', 'basin tick', {'job_id': 'job', 'step': 1})
        self.assertEqual(tick['status'], 'accepted')
        self.assertEqual(tick['result']['water']['pumps']['fillA']['actual'], '0')
        self.assertEqual(led.audit()['water']['volumes']['A'], '35')

    # ----------------------------------------------------------- audit replay

    def test_audit_replays_leg_order_and_point_in_time(self):
        led = Ledger(self.db, 'replay')
        led.setup_dock()
        led.open_order()
        p1 = led.pour('leg-1', f'{led.scene}-o', 'left', 'A', 'in')
        led.send('arm', 'basin arm',
                 {'job_id': 'job', 'direction': 'fill', 'pumps': ['fillA'], 'steps': 1})
        led.send('tick-1', 'basin tick', {'job_id': 'job', 'step': 1})
        led.pour('leg-2', f'{led.scene}-o', 'right', 'A', 'out')

        audit = led.audit()
        self.assertTrue(audit['replay_verified'])
        oid = f'{led.scene}-o'
        legs = audit['state']['transfer_order'][oid]['legs']
        self.assertEqual([l['index'] for l in legs], [1, 2])

        # The committed command stream records the actual-report order.
        rows = self.db.execute(
            'SELECT seq, request FROM commands WHERE scene=? ORDER BY seq',
            (led.scene,)).fetchall()
        pours = [(row['seq'], json.loads(row['request'])['payload'])
                 for row in rows if json.loads(row['request'])['action'] == 'gate pour']
        self.assertEqual([(p['side'], p['node']) for _, p in pours],
                         [('left', 'A'), ('right', 'A')])

        # Point-in-time audit at the first leg's seq shows exactly one posted leg
        # and A at 33 (the pump beat and second leg come later).
        cutoff = p1['seq']
        history = read(self.db, led.scene, 'audit', seq=cutoff)['result']
        self.assertEqual(len(history['state']['transfer_order'][oid]['legs']), 1)
        self.assertEqual(history['water']['volumes']['A'], '33')
        self.assertTrue(history['replay_verified'])

    def test_alternative_route_shapes_and_action_aliases(self):
        led = Ledger(self.db, 'alias')
        led.setup_dock()
        # Directed edges expressed as from/to pairs, opened through the alias verb.
        routes = [{'from': 'A', 'to': 'left'}, {'from': 'outside', 'to': 'left'},
                  {'from': 'right', 'to': 'A'}, {'from': 'right', 'to': 'outside'}]
        receipt = led.send('alias-open', 'gate transfer',
                           {'order_id': 'alias-o', 'left': '3', 'right': '1',
                            'step_amount': '1', 'max_legs': 2, 'outside_limit': '1',
                            'routes': routes})
        self.assertEqual(receipt['reason'], 'OK')
        self.assertEqual([(s['side'], s['node'], s['direction'])
                          for s in receipt['result']['recommendation']['legs']],
                         [('left', 'A', 'in'), ('right', 'A', 'out')])
        # Reporting through the `gate report` alias with inferred direction.
        pour = led.send('alias-leg', 'gate report',
                        {'order_id': 'alias-o', 'side': 'left', 'node': 'A'})
        self.assertEqual(pour['reason'], 'OK')
        self.assertEqual(pour['result']['leg']['direction'], 'in')
        self.assertEqual(led.order('alias-o')['legs'][0]['after']['A'], '33')

    # ------------------------------------------------------------------- CLI

    def test_cli_writes_and_query_for_ticket(self):
        def invoke(*args, request=None):
            cmd = [sys.executable or str(Path('/proc/self/exe').resolve()), '-B', '-m',
                   'drydock', *args, '--db', str(self.path)]
            if request is not None:
                req_path = self.path.with_suffix(f'.{args[0]}.json')
                req_path.write_text(json.dumps(request), encoding='utf-8')
                cmd += ['--request', str(req_path)]
            completed = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=True)
            return json.loads(completed.stdout)

        scene = 'cli_ticket'
        # In-process setup gives us the current scene version for the CLI writes.
        led = Ledger(self.db, scene)
        led.setup_dock()
        version = led.version
        order_request = dict(scene=scene, command_id=f'{scene}/cli-order', expected_version=version,
                             action='gate order',
                             payload={'order_id': 'cli-o', 'left': '3', 'right': '1',
                                      'amount': '1', 'max_steps': 2, 'outside_quota': '1',
                                      'routes': TRANSFER_ROUTES})
        receipt = invoke('gate', 'order', request=order_request)
        self.assertEqual(receipt['reason'], 'OK')
        version = receipt['version']
        pour_request = dict(scene=scene, command_id=f'{scene}/cli-pour', expected_version=version,
                           action='gate pour',
                           payload={'order_id': 'cli-o', 'side': 'left', 'node': 'A',
                                    'direction': 'in'})
        receipt = invoke('gate', 'pour', request=pour_request)
        self.assertEqual(receipt['reason'], 'OK')
        query = invoke('gate', 'orders', '--scene', scene)
        self.assertEqual(query['result']['orders']['cli-o']['legs'][0]['side'], 'left')


if __name__ == '__main__':
    unittest.main()
