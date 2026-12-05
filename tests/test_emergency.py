import unittest
from fractions import Fraction
from pathlib import Path
import tempfile

from drydock.demo import Route, chambers, door, ship
from drydock.store import connect, init, read, write

F = Fraction


def emergency_basin():
    config = chambers('0', outside='7/2', K='0')
    config['chambers']['A']['capacity'] = '35'
    config['chambers']['B']['capacity'] = '35'
    return config


def emergency_ship():
    return ship()


class EmergencyRoute(Route):
    def configure(self):
        self.setup(basin=emergency_basin(), gate=door(seal_head='7/2'), hull=emergency_ship())

    def report_damage(self, name='damage', block='L', rating='20', version=1, reason='OK'):
        return self.send(name, 'hull damage', reason, block=block,
                         rating_version=version, rating=rating)

    def earm(self, windows, name='earm', job_id='em', reason='OK', **extra):
        return self.send(name, 'basin earm', reason, job_id=job_id, windows=windows, **extra)

    def etick(self, step, pump, name=None, reason='OK', job_id='em'):
        return self.send(name or f'tick-{step}', 'basin etick', reason,
                         job_id=job_id, step=step, pump=pump)


class EmergencyUnloadingTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'dock.sqlite'
        self.db = self.enterContext(connect(self.path))
        init(self.db)

    def test_damage_records_derating_and_holds_handoff_without_moving_water(self):
        route = EmergencyRoute(self.db, 'damage')
        route.configure()
        self.assertTrue(route.query('landed', 'hull certify')['eligible'])
        receipt = route.report_damage()
        frame = receipt['result']['frame']
        self.assertEqual(frame['reactions']['L']['load'], '50')
        self.assertEqual(frame['reactions']['L']['rating']['limit'], '20')
        self.assertTrue(frame['reactions']['L']['overloaded'])
        self.assertEqual(frame['rating_version'], 2)
        held = route.query('held', 'hull certify')
        self.assertFalse(held['eligible'])
        self.assertEqual(held['reason'], 'BLOCK_OVERLOAD')
        audit = route.audit()
        self.assertEqual(F(audit['water']['exchange']), 0)
        self.assertEqual(F(audit['water']['difference']), 0)
        self.assertEqual(audit['water']['volumes'], {'A': '0', 'B': '0'})
        self.assertEqual(audit['steps'], [])
        damage = audit['state']['damage']['']
        self.assertEqual(damage['status'], 'open')
        self.assertEqual(damage['limit'], '20')
        self.assertEqual(damage['load'], '50')
        # 降额不注销原落墩实绩：原帧版本保留，新帧在同一实体上续号。
        self.assertEqual(frame['version'], audit['state']['frame']['']['version'])
        # 应急未结束前，普通改额、普通排灌、改连通都不能绕开。
        route.send('ordinary_rate', 'hull rate', 'DAMAGE_OPEN',
                   rating_version=2, ratings={'R': '49'})
        route.send('ordinary_arm', 'basin arm', 'DAMAGE_OPEN',
                   job_id='ordinary', direction='fill', pumps=['A'], steps=1)
        route.send('ordinary_link', 'basin link', 'DAMAGE_OPEN', K='1')
        # 报损校验：必须真降额、版本正确、实体存在。
        other = EmergencyRoute(self.db, 'damage_validation')
        other.configure()
        other.send('no_reduction', 'hull damage', 'DAMAGE_NOT_REDUCED',
                   block='L', rating_version=1, rating='50')
        other.send('stale_version', 'hull damage', 'RATING_VERSION',
                   block='L', rating_version=0, rating='20')
        other.send('unknown_block', 'hull damage', 'MISSING_RATING',
                   block='X', rating_version=1, rating='20')
        # 未启用流程的场景照旧：无门联合场景的普通进水作业不受影响。
        plain = Route(self.db, 'plain')
        plain.setup(basin=emergency_basin(), hull=emergency_ship())
        plain.arm(1, 'fill')
        plain.tick(1)
        self.assertTrue(plain.audit()['replay_verified'])
        self.assertEqual(plain.audit()['water']['exchange'], '20')

    def test_four_window_plan_gate_fault_resume_and_idempotent_first_tick(self):
        route = EmergencyRoute(self.db, 'four')
        route.configure()
        route.report_damage()
        windows = [['A', 'B'], ['A'], ['A'], ['B']]
        plan = route.earm(windows)['result']
        self.assertEqual(plan['plan'], ['B', 'A', 'A', 'B'])
        self.assertEqual(plan['remaining_windows'], 4)
        # 首窗选 A：不加重左墩，但 B 最终最多 10 方，左墩仍 100/3，无合格收尾。
        route.etick(1, 'A', 'first_a', 'NO_EMERGENCY_PLAN')
        rejected = route.receipts['first_a']
        self.assertEqual(route.audit()['steps'], [])
        # 首窗选 B 放行，且低水位未抬升时这一拍左墩反力保持 50。
        first = route.etick(1, 'B', 'first_b')
        self.assertEqual(first['result']['water']['volumes'], {'A': '0', 'B': '10'})
        self.assertEqual(first['result']['water']['frame']['reactions']['L']['load'], '50')
        self.assertEqual(first['result']['water']['window'], 1)
        # 门故障：已进的 10 方与已完成水拍保留，门态未知时下一拍不能办。
        route.send('fault', 'gate fault', generation=0)
        self.assertEqual(route.audit()['state']['gate']['']['position'], 'unknown')
        route.etick(2, 'A', 'blocked_by_gate', 'JOB_NOT_RUNNABLE')
        self.assertEqual(route.audit()['water']['volumes'], {'A': '0', 'B': '10'})
        self.assertEqual(len(route.audit()['steps']), 1)
        # 本代就位证据恢复并显式续作，从第二窗继续。
        route.send('restore', 'gate restore', generation=1, seated=True, evidence_id='inspection-1')
        resumed = route.send('eresume', 'basin eresume')
        self.assertEqual(resumed['result']['plan'], ['A', 'A', 'B'])
        self.assertEqual(resumed['result']['remaining_windows'], 3)
        for step, pump in ((2, 'A'), (3, 'A'), (4, 'B')):
            receipt = route.etick(step, pump)
        last_frame = receipt['result']['water']['frame']
        self.assertEqual(receipt['result']['water']['volumes'], {'A': '20', 'B': '20'})
        self.assertEqual(last_frame['reactions']['L']['load'], '50/3')
        self.assertLessEqual(F(last_frame['reactions']['L']['load']), F('20'))
        finish = receipt['result']['water']['finish']
        self.assertEqual(finish['reason'], 'EMERGENCY_GOAL_QUALIFIED')
        self.assertEqual(finish['remaining_windows'], 0)
        self.assertEqual(finish['step'], 4)
        audit = route.audit()
        self.assertTrue(audit['replay_verified'])
        self.assertEqual(audit['water']['exchange'], '40')
        self.assertEqual(audit['water']['difference'], '0')
        self.assertEqual(len(audit['steps']), 4)
        self.assertEqual([(s['window'], s['pump']) for s in audit['steps']],
                         [(1, 'B'), (2, 'A'), (3, 'A'), (4, 'B')])
        loads = [F(s['frame']['reactions']['L']['load']) for s in audit['steps']]
        self.assertEqual(loads, [F('50'), F('100/3'), F('100/3'), F('50/3')])
        self.assertTrue(all(a >= b for a, b in zip(loads, loads[1:])))
        damage = audit['state']['damage']['']
        self.assertEqual(damage['status'], 'closed')
        self.assertEqual(audit['state']['rating']['L']['limit'], '20')
        # 合格结束后，普通操作按降额后的值判定：帧合格，后续作业以 20 kN 限额校核。
        certify = route.query('final_certify', 'hull certify')
        self.assertEqual(certify['frame']['qualified'], True)
        self.assertEqual(certify['frame']['reasons'], [])
        self.assertEqual(route.query('frame', 'hull solve')['reactions']['L']['rating']['limit'], '20')
        # 重送已入账首拍与被拒首拍，均只取回原回执。
        first_replay = write(self.db, {
            'scene': route.scene, 'command_id': first['command_id'],
            'expected_version': first['input_version'], 'action': 'basin etick',
            'payload': {'job_id': 'em', 'step': 1, 'pump': 'B'}})
        self.assertEqual(first_replay, first)
        rejected_replay = write(self.db, {
            'scene': route.scene, 'command_id': rejected['command_id'],
            'expected_version': rejected['input_version'], 'action': 'basin etick',
            'payload': {'job_id': 'em', 'step': 1, 'pump': 'A'}})
        self.assertEqual(rejected_replay, rejected)
        self.assertEqual(len(route.audit()['steps']), 4)

    def test_infeasible_windows_reject_arm_but_keep_damage_record(self):
        route = EmergencyRoute(self.db, 'no_plan')
        route.configure()
        route.report_damage()
        route.earm([['A', 'B'], ['A'], ['A'], ['A']], 'dead_end', reason='NO_EMERGENCY_PLAN')
        audit = route.audit()
        self.assertEqual(audit['steps'], [])
        self.assertEqual(audit['state']['damage']['']['status'], 'open')
        self.assertEqual(audit['state']['damage']['']['limit'], '20')
        self.assertEqual(audit['state']['rating']['L']['limit'], '20')
        self.assertEqual(audit['water']['volumes'], {'A': '0', 'B': '0'})
        # 窗口与泵申报校验。
        route.earm([['A']] * 9, 'too_many', reason='WINDOW_COUNT')
        route.earm([], 'none', reason='WINDOW_COUNT')
        route.earm([[]], 'empty_window', reason='INVALID_WINDOW')
        route.earm([['A', 'A']], 'duplicated', reason='DUPLICATE_PUMP')
        route.earm([['Z']], 'unknown_pump', reason='MISSING_PUMP')
        route.earm([['A']], 'bad_goal', reason='INVALID_GOAL', goal='sail')
        # 即使后来没有办成卸载作业，损坏和新额定值仍可查。
        record = read(self.db, route.scene)['result']['state']['damage']['']
        self.assertEqual(record['history'][0]['limit'], '20')

    def _eight_window_scene(self, name, goal=None):
        route = EmergencyRoute(self.db, name)
        route.configure()
        route.report_damage()
        windows = [['A', 'B']] * 8
        extra = {'goal': goal} if goal else {}
        armed = route.earm(windows, f'arm-{name}', **extra)
        return route, armed['result']['plan']

    def test_default_finish_returns_pumps_at_first_qualified_frame(self):
        route, plan = self._eight_window_scene('eight_qualified')
        # 默认收尾：优先恢复合格便交还泵组，四拍在两仓各 20 方结束。
        self.assertEqual(plan, ['A', 'B', 'A', 'B'])
        for step, pump in enumerate(plan, 1):
            receipt = route.etick(step, pump)
        water = receipt['result']['water']
        self.assertEqual(water['volumes'], {'A': '20', 'B': '20'})
        self.assertEqual(water['finish']['reason'], 'EMERGENCY_GOAL_QUALIFIED')
        self.assertEqual(water['finish']['remaining_windows'], 4)
        self.assertEqual(water['finish']['goal'], 'qualified')
        self.assertEqual(route.audit()['water']['exchange'], '40')
        # 真实入账水位：内外水头差 3/2，起浮锁定被开门水头拒绝。
        route.send('ballast', 'gate ballast', left='1', right='1')
        denied = route.send('lock_denied', 'gate move', 'OPEN_HEAD', target='float_locked')
        self.assertEqual(denied['result']['head'], '3/2')
        self.assertEqual(denied['result']['position'], 'seated')

    def test_float_finish_allows_lock_and_gate_removal(self):
        route, plan = self._eight_window_scene('eight_float', goal='float')
        self.assertEqual(plan, ['A', 'B', 'A', 'B', 'A', 'B', 'A', 'B'])
        for step, pump in enumerate(plan, 1):
            receipt = route.etick(step, pump)
        water = receipt['result']['water']
        self.assertEqual(water['volumes'], {'A': '35', 'B': '35'})
        self.assertEqual(water['frame']['gap'], '1/2')
        self.assertEqual(water['finish']['reason'], 'EMERGENCY_GOAL_FLOAT')
        self.assertEqual(water['finish']['eligible'], True)
        release = route.query('release', 'hull release')
        self.assertTrue(release['eligible'])
        self.assertEqual(release['gap'], '1/2')
        route.send('ballast', 'gate ballast', left='1', right='1')
        locked = route.send('lock', 'gate move', target='float_locked')
        self.assertEqual(locked['result']['position'], 'float_locked')
        removed = route.send('remove', 'gate move', target='removed')
        self.assertTrue(removed['result']['released'])
        audit = route.audit()
        self.assertEqual(audit['water']['exchange'], '70')
        self.assertEqual(audit['water']['difference'], '0')
        self.assertTrue(audit['replay_verified'])

    def test_pump_must_belong_to_current_window_and_tick_rules(self):
        route = EmergencyRoute(self.db, 'window_rules')
        route.configure()
        route.report_damage()
        route.earm([['B'], ['A'], ['A'], ['B']])
        # 当前窗口只可选 B，申报 A 直接拒绝。
        route.etick(1, 'A', 'wrong_pump', 'PUMP_NOT_AVAILABLE')
        route.etick(1, 'B', 'first')
        # 普通 tick 不能驱动应急作业，应急续拍不能驱动普通作业语义。
        route.send('ordinary_tick', 'basin tick', 'EMERGENCY_JOB', job_id='em', step=2)
        route.send('ordinary_resume', 'basin resume', 'EMERGENCY_JOB')
        route.etick(3, 'A', 'bad_sequence', 'STEP_SEQUENCE')
        route.etick(2, 'A', 'second')
        # 预演、拒绝不消耗窗口：作业仍在第三窗。
        job = route.audit()['state']['job']['em']
        self.assertEqual(job['done'], 2)
        self.assertEqual(job['windows'][job['done']], ['A'])

    def test_lower_chamber_lag_allows_flat_reaction_and_full_pump_is_rejected(self):
        # 两仓中较低水位尚未抬升时，连续单仓进水可合法留下一拍反力不变。
        route = EmergencyRoute(self.db, 'flat_reaction')
        route.configure()
        route.report_damage()
        route.earm([['B'], ['B'], ['A', 'B'], ['A', 'B']], name='earm-flat')
        first = route.etick(1, 'B', name='flat-1')
        second = route.etick(2, 'B', name='flat-2')
        self.assertEqual(first['result']['water']['frame']['reactions']['L']['load'], '50')
        self.assertEqual(second['result']['water']['frame']['reactions']['L']['load'], '50')
        self.assertEqual(second['result']['water']['volumes'], {'A': '0', 'B': '20'})
        # A 仓容量只到 20：打满后再选 A 没有真实进水，拒绝且不消耗窗口。
        capped = EmergencyRoute(self.db, 'capped')
        config = emergency_basin()
        config['chambers']['A']['capacity'] = '20'
        capped.setup(basin=config, gate=door(seal_head='7/2'), hull=emergency_ship())
        capped.report_damage()
        capped.earm([['B'], ['A'], ['A', 'B'], ['B']])
        capped.etick(1, 'B', name='cap-1')
        capped.etick(2, 'A', name='cap-2')
        # 第二拍后 A=10；第三拍再进 A 到 20，第四窗若只有已满的 A 则无泵可推进。
        dead = EmergencyRoute(self.db, 'capped_dead')
        dead.setup(basin=config, gate=door(seal_head='7/2'), hull=emergency_ship())
        dead.report_damage()
        dead.earm([['B'], ['A'], ['A'], ['A']], 'no_finish', reason='NO_EMERGENCY_PLAN')
        self.assertEqual(dead.audit()['steps'], [])


if __name__ == '__main__':
    unittest.main()
