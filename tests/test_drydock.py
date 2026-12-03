import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import drydock
from drydock.demo import Route, chambers, demo, door, ship
from drydock.store import connect, init, read, write

ROOT = Path(__file__).resolve().parents[1]


def step_request(route, name, step=1):
    return dict(scene=route.scene, command_id=name, expected_version=route.version,
                action='basin tick', payload={'job_id': 'job', 'step': step})


class DockTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'dock.sqlite'
        self.db = self.enterContext(connect(self.path))
        init(self.db)

    def test_demo_routes_numbers_and_historical_replay(self):
        print(f'loaded {drydock.__file__}')
        self.assertEqual(Path(drydock.__file__).resolve().parent, ROOT / 'drydock')
        result = demo(self.db)
        with connect(self.path) as reopened:
            self.assertEqual(demo(reopened), result)
            for route in result.values():
                self.assertTrue(route['audit']['replay_verified'])
                if route['audit']['water'] is not None:
                    self.assertEqual(route['audit']['water']['difference'], '0')
            landing = result['landing']
            overload = landing['receipts']['overload']
            history = read(reopened, 'landing', seq=overload['seq'])['result']
            self.assertEqual(history['water']['volumes'], {'A': '15', 'B': '15'})
            self.assertEqual(history['state']['job']['job']['done'], 2)
            self.assertEqual(history['state']['job']['job']['actual'], 'stopped')
            self.assertEqual(overload['result']['candidate']['volumes'], {'A': '5', 'B': '5'})
            self.assertEqual(overload['result']['candidate']['frame']['reactions']['L']['load'], '50')
            self.assertFalse(landing['observations']['blocked_handoff']['eligible'])
            self.assertTrue(landing['observations']['handoff']['eligible'])
            self.assertEqual(landing['audit']['water']['exchange'], '-60')
            self.assertEqual([s['frame']['z'] for s in landing['audit']['steps']], ['7/6', '5/6', '1/2'])
            ordinary = result['ordinary_landing']['audit']['steps']
            self.assertEqual([s['frame']['z'] for s in ordinary], ['5/6', '1/2', '1/6'])
            self.assertEqual([s['frame']['reactions']['L']['load'] for s in ordinary], ['25/3', '25', '125/3'])
            self.assertEqual(ordinary[-1]['frame']['buoyancy'], '50/3')
            rising = result['rising']
            self.assertEqual(rising['audit']['water']['exchange'], '40')
            self.assertEqual(rising['observations']['clear']['gap'], '1/2')
            self.assertEqual(rising['receipts']['asymmetric']['result']['difference'], '1')
            self.assertEqual(rising['receipts']['float']['result']['net_clearance'], '1/4')
            self.assertTrue(rising['receipts']['open']['result']['released'])
            self.assertFalse(rising['receipts']['seat']['result']['released'])
            fault = result['fault']
            for event in ('fault', 'paused_tick', 'old', 'restore'):
                held = read(reopened, 'fault', seq=fault['receipts'][event]['seq'])['result']
                self.assertEqual(held['water']['exchange'], '-20')
                self.assertEqual(held['water']['volumes'], {'A': '25', 'B': '25'})
                self.assertEqual(held['state']['job']['job']['status'], 'paused')
                self.assertEqual(held['state']['job']['job']['actual'], 'stopped')
                self.assertEqual(held['state']['frame']['']['reactions']['L']['load'], '25/3')
            self.assertEqual(fault['audit']['water'], result['control']['audit']['water'])
            actual = fault['audit']['state']['frame'][''].copy()
            control = result['control']['audit']['state']['frame'][''].copy()
            actual.pop('version')
            control.pop('version')
            self.assertEqual(actual, control)
            self.assertEqual(fault['audit']['state']['frame']['']['reactions']['L']['load'], '25')
            self.assertIsNone(result['control']['audit']['most_recent_blocker'])
            eccentric = result['eccentric']['receipts']['sample']['result']
            self.assertEqual((eccentric['z'], eccentric['eccentricity']), ('1/3', '3/5'))
            self.assertEqual(eccentric['reactions']['R']['load'], '25/3')
            for key in ('link_5', 'link_10'):
                self.assertEqual(result[key]['audit']['steps'][0]['link']['amount'], '5')
                self.assertEqual(result[key]['audit']['water']['volumes'], {'A': '15', 'B': '15'})

    def test_pump_curve_limits_allocation_and_link_closed(self):
        config = chambers('5', '0', outside='7/2')
        config['pumps'].append({'id': '0', 'chamber': 'A', 'curve': [['0', '4'], ['4', '4'], ['5', '0']]})
        route = Route(self.db, 'stock')
        route.setup(config)
        route.arm(1, pumps=('B', 'A', '0'))
        water = route.tick(1)['result']['water']
        self.assertEqual(water['pumps']['A']['head'], '3')
        self.assertEqual(water['pumps']['A']['requested'], '5')
        self.assertEqual(water['pumps']['A']['actual'], '1')
        self.assertEqual(water['pumps']['A']['reason'], 'STOCK_LIMIT')
        self.assertEqual(water['link']['amount'], '0')
        full = Route(self.db, 'full')
        full.setup(chambers('39', '40'))
        full.arm(1, 'fill')
        result = full.tick(1)['result']['water']['pumps']
        self.assertEqual((result['A']['actual'], result['B']['actual']), ('1', '0'))
        self.assertEqual(result['A']['reason'], 'WAREHOUSE_FULL')
        cutoff = Route(self.db, 'cutoff')
        cutoff.setup(chambers('10', '5', outside='5'))
        cutoff.arm(2)
        blocked = cutoff.tick(1, 'NO_PROGRESS')['result']['candidate']['pumps']
        self.assertEqual((blocked['A']['head'], blocked['B']['head']), ('4', '9/2'))
        self.assertEqual((blocked['A']['requested'], blocked['B']['requested']), ('0', '0'))
        self.assertEqual(cutoff.audit()['steps'], [])

    def test_gate_head_seal_and_zero_clearance(self):
        for name, volume, reason in (('edge', '65/2', 'OK'), ('outside', '32', 'OPEN_HEAD')):
            route = Route(self.db, name)
            route.setup(chambers(volume), door(sill='3/2', margin='0'))
            route.send('ballast', 'gate ballast', left='1', right='1')
            route.send('move', 'gate move', reason, target='float_locked')
        route = Route(self.db, 'seal')
        route.setup(chambers(), door(seal_head='3/4'))
        route.arm(2)
        blocked = route.tick(1, 'SEAL_LIMIT')['result']['candidate']
        self.assertEqual(blocked['gate']['head'], '1')
        self.assertEqual(route.audit()['water']['volumes'], {'A': '35', 'B': '35'})
        route = Route(self.db, 'tangent_open')
        route.setup(chambers('30', outside='3'), door(sill='5/4', margin='0'), ship())
        self.assertEqual(route.query('release', 'hull release')['gap'], '0')
        self.assertEqual(route.query('frame', 'hull solve')['reactions']['L']['contact'], 'tangent')
        route.send('ballast', 'gate ballast', left='1', right='1')
        route.send('float', 'gate move', target='float_locked')
        route.send('open', 'gate move', 'HULL_NOT_CLEAR', target='removed')
        route.send('sample', 'hull sample', 'JOINT_WATER_ONLY', A='4', B='4')
        route.send('arm', 'basin arm', 'GATE_NOT_SEATED', job_id='job', direction='fill', pumps=[], steps=1)

    def test_manual_pause_conflicts_and_idempotency(self):
        route = Route(self.db, 'pause')
        route.setup(chambers(), door(), ship())
        route.arm(2)
        route.tick(1)
        route.send('pumps', 'gate ballast', 'PUMPS_RUNNING', left='1', right='1')
        route.send('pause', 'basin pause')
        route.send('link', 'basin link', 'LINK_JOB_STATE', K='1')
        route.send('rating_stale', 'hull rate', 'RATING_VERSION', rating_version=0, ratings={'L': '50'})
        route.send('rating_bad', 'hull rate', 'BLOCK_OVERLOAD', rating_version=1, ratings={'L': '8'})
        route.send('resume', 'basin resume')
        stale = step_request(route, 'stale', 2)
        stale['expected_version'] -= 1
        self.assertEqual(write(self.db, stale)['reason'], 'VERSION_CONFLICT')
        route.tick(2)
        route.tick(2, 'STEP_COMMITTED', 'changed_id')
        rejected = write(self.db, stale)
        self.assertEqual(rejected['reason'], 'VERSION_CONFLICT')
        stale['payload']['step'] = 1
        self.assertEqual(write(self.db, stale)['reason'], 'COMMAND_ID_CONFLICT')
        self.assertEqual(route.audit()['water']['exchange'], '-40')

    def test_exact_rating_eccentricity_and_validation(self):
        route = Route(self.db, 'hull')
        route.setup(hull=ship('1', '1/2', eccentricity='3/5'))
        accepted = route.send('sample', 'hull sample', A='1.50', B='3/2')
        canonical = dict(scene=route.scene, command_id=accepted['command_id'], expected_version=1,
                         action='hull sample', payload={'A': '3/2', 'B': '1.5'})
        self.assertEqual(write(self.db, canonical), accepted)
        route.send('invalid', 'hull sample', 'INVALID_NUMBER', A='Infinity', B='1')
        route.send('overloaded', 'hull sample', 'BLOCK_OVERLOAD', A='0', B='0')
        self.assertEqual(route.query('frame', 'hull solve')['z'], '1/3')
        invalid = Route(self.db, 'invalid')
        config = chambers()
        config['pumps'][1]['id'] = 'A'
        invalid.send('duplicate', 'basin configure', 'DUPLICATE_PUMP', **config)
        self.assertEqual(self.db.execute("SELECT count(*) FROM scenarios WHERE id='invalid'").fetchone()[0], 0)
        route = Route(self.db, 'ballast')
        route.setup(chambers(), door())
        route.send('bad', 'gate ballast', 'BALLAST_CAPACITY', left='1', right='5')
        self.assertEqual(route.query('gate', 'gate assess')['left'], '2')

    def test_fault_wins_before_tick_and_reopens_paused(self):
        with connect(self.path) as writer:
            route = Route(writer, 'fault_first')
            route.setup(chambers(), door(), ship())
            route.arm(2)
            route.tick(1)
            stale = step_request(route, 'queued_before_fault', 2)
            route.send('fault', 'gate fault', generation=0)
        with connect(self.path) as reopened:
            route.db = reopened
            self.assertEqual(write(reopened, stale)['reason'], 'VERSION_CONFLICT')
            held = route.audit()
            self.assertEqual(held['state']['gate']['']['position'], 'unknown')
            self.assertEqual(held['water']['exchange'], '-20')
            self.assertEqual(held['state']['frame']['']['reactions']['L']['load'], '25/3')
            route.tick(2, 'JOB_NOT_RUNNABLE', 'while_paused')
            route.send('old', 'gate restore', 'GATE_GENERATION', generation=0, seated=True, evidence_id='old')
            route.send('restore', 'gate restore', generation=1, seated=True, evidence_id='new')
            self.assertEqual(route.audit()['state']['job']['job']['actual'], 'stopped')
            route.send('resume', 'basin resume')
            self.assertEqual(route.audit()['water']['exchange'], '-20')
            route.tick(2)
            self.assertEqual(route.audit()['water']['exchange'], '-40')

    def test_concurrent_ticks_and_database_busy(self):
        route = Route(self.db, 'race')
        route.setup(chambers(), door(), ship())
        route.arm(2)
        blocked = step_request(route, 'busy')
        self.db.execute('BEGIN IMMEDIATE')
        try:
            with connect(self.path, timeout=0) as independent:
                self.assertEqual(write(independent, blocked)['reason'], 'DATABASE_BUSY')
        finally:
            self.db.rollback()
        barrier = Barrier(2)

        def contender(name):
            with connect(self.path) as db:
                barrier.wait(timeout=3)
                return write(db, step_request(route, name))['reason']

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(contender, ('first', 'second')), ['OK', 'VERSION_CONFLICT'])
        self.assertEqual(route.audit()['water']['exchange'], '-20')
        self.assertEqual(len(route.audit()['steps']), 1)

    def test_interrupted_cross_table_write_and_retry(self):
        route = Route(self.db, 'rollback')
        route.setup(chambers(), door(), ship())
        route.arm(1)
        request = step_request(route, 'interrupt')
        self.db.execute("CREATE TRIGGER interrupt BEFORE INSERT ON water_steps BEGIN SELECT RAISE(ABORT,'injected'); END")
        with connect(self.path) as writer:
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected'):
                write(writer, request)
        with connect(self.path) as reopened:
            self.assertEqual(reopened.execute("SELECT count(*) FROM commands WHERE id='interrupt'").fetchone()[0], 0)
            state = read(reopened, route.scene)['result']
            self.assertEqual(state['state']['frame']['']['h'], '7/2')
            self.assertEqual(state['water']['volumes'], {'A': '35', 'B': '35'})
            self.assertEqual(state['steps'], [])
            reopened.execute('DROP TRIGGER interrupt')
            self.assertEqual(write(reopened, request)['reason'], 'OK')
            self.assertEqual(read(reopened, route.scene)['result']['water']['exchange'], '-20')

    def test_cli_request_and_query(self):
        def invoke(*args):
            completed = subprocess.run([sys.executable or str(Path('/proc/self/exe').resolve()), '-B', '-m', 'drydock', *args, '--db', str(self.path)],
                                       cwd=ROOT, capture_output=True, text=True, check=True)
            return json.loads(completed.stdout)

        self.assertEqual(invoke('init')['schema_version'], 1)
        for command, action, payload in (('basin', 'configure', chambers()), ('gate', 'configure', door()),
                                          ('hull', 'register', ship())):
            version = {'basin': 0, 'gate': 1, 'hull': 2}[command]
            request = self.path.with_suffix('.json')
            request.write_text(json.dumps(dict(scene='cli', command_id=command, expected_version=version,
                                               action=f'{command} {action}', payload=payload)), encoding='utf-8')
            self.assertEqual(invoke(command, action, '--request', str(request))['version'], version + 1)
        self.assertEqual(invoke('gate', 'assess', '--scene', 'cli')['result']['seat_margin'], '1')
        self.assertEqual(invoke('hull', 'solve', '--scene', 'cli')['result']['z'], '3/2')
        self.assertTrue(invoke('audit', '--scene', 'cli')['result']['replay_verified'])
