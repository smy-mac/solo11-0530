"""临时止水板两种槽位布置的放行核定与两条水账走向。

全部用例只经过公开入口 ``drydock.store.write`` / ``drydock.store.read``
（以及 CLI 子进程）报装板、报门故障、办排水、拆板，不直接改写实体表。
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from drydock.demo import chambers, door, ship
from drydock.store import connect, init, read, write

ROOT = Path(__file__).resolve().parents[1]


class Ledger:
    """按场景跟踪 expected_version 的公开写/查客户端。"""

    def __init__(self, db, scene):
        self.db = db
        self.scene = scene
        self.version = 0
        self.calls = 0

    def send(self, action, reason='OK', **payload):
        self.calls += 1
        request = dict(scene=self.scene, command_id=f'{self.scene}/cmd-{self.calls}',
                       expected_version=self.version, action=action, payload=payload)
        receipt = write(self.db, request)
        if reason is not None:
            assert receipt['reason'] == reason, (
                f'{self.scene} {action}: expected {reason}, got {receipt["reason"]} :: '
                f'{json.dumps(receipt.get("result"), ensure_ascii=False, default=str)[:600]}')
        self.version = receipt['version'] or self.version
        return receipt

    def query(self, action='audit', seq=None, payload=None):
        return read(self.db, self.scene, action, seq=seq, payload=payload)['result']

    def audit(self):
        return self.query('audit')

    def step(self, job_id, step=1):
        return self.send('basin tick', job_id=job_id, step=step)


def baseline_payload():
    """题目指定的同一份班前水情与仓内演示参数。"""
    return dict(basin=chambers('25', '15', K='5'), gate=door(),
                slots=dict(gate_head='3', link_head='2'))


def load_baseline(ledger, *, with_ship=False, slots=True):
    data = baseline_payload()
    ledger.send('basin configure', **data['basin'])
    if with_ship:
        ledger.send('hull register', **ship(rating='100'))
    ledger.send('gate configure', **data['gate'])
    if slots:
        ledger.send('plate configure', **data['slots'])
    return data


class PlatePlanTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'dock.sqlite'
        self.db = self.enterContext(connect(self.path))
        init(self.db)

    def test_precheck_both_slots_without_occupying_slot_and_default(self):
        led = Ledger(self.db, 'precheck')
        load_baseline(led)

        plan = led.query('plate plan')
        self.assertEqual(plan['regime'], 'gate_unknown_after_fault')
        self.assertEqual(plan['requirement'],
                         {'direction': 'drain', 'pumps': ['B'], 'steps': 1, 'B_max': '15'})
        # 未装板：台账里只有槽限配置行，没有已装板记录。
        self.assertEqual(led.audit()['state']['plate'],
                         {'slots': {'gate_head': '3', 'link_head': '2'}})
        assess = led.query('plate assess')
        self.assertIsNone(assess['plate'])
        self.assertEqual(assess['gate_position'], 'seated')
        self.assertEqual(assess['current_heads'], {'gate': '1', 'link': '1'})

        slots = plan['slots']
        # 门侧槽：步初/泵后/连通后水头 1/1/2，均 ≤3；首拍外排 10，A→B 调水 10，两仓各 15。
        gate = slots['gate']
        self.assertTrue(gate['viable'])
        self.assertEqual([(s['stage'], s['head'], s['ok']) for s in gate['stages']],
                         [('step_start', '1', True), ('post_pump', '1', True), ('post_link', '2', True)])
        self.assertEqual(gate['result']['volumes'], {'A': '15', 'B': '15'})
        self.assertEqual(gate['result']['exchange'], '-10')
        self.assertEqual(gate['result']['pumps']['B']['actual'], '10')
        self.assertEqual((gate['result']['link_from'], gate['result']['link_to'],
                          gate['result']['link_amount']), ('A', 'B', '10'))
        self.assertTrue(gate['target_met'])
        # 续排独立核定：第二拍仍可排 10，两仓各 10，两拍最大板头 5/2 ≤3。
        self.assertTrue(gate['follow_up']['viable'])
        self.assertEqual(gate['follow_up']['volumes'], {'A': '10', 'B': '10'})
        self.assertEqual(gate['follow_up']['max_head'], '5/2')

        # 连通口槽：三水头 1/2/2（泵后恰好到限 2）；首拍外排 10、连通量为 0，A=25/B=5。
        link = slots['link']
        self.assertTrue(link['viable'])
        self.assertEqual([(s['stage'], s['head'], s['ok']) for s in link['stages']],
                         [('step_start', '1', True), ('post_pump', '2', True), ('post_link', '2', True)])
        self.assertEqual(link['result']['volumes'], {'A': '25', 'B': '5'})
        self.assertEqual(link['result']['exchange'], '-10')
        self.assertEqual(link['result']['link_amount'], '0')
        self.assertTrue(link['target_met'])
        # 续排按首拍库存重算：B 见底时候选板头 5/2 > 2，预核挡住（触限阶段为泵后）。
        self.assertFalse(link['follow_up']['viable'])
        self.assertEqual(link['follow_up']['blocker'], 'PLATE_HEAD')
        self.assertEqual(link['follow_up']['failed_stage'], 'post_pump')
        self.assertEqual(link['follow_up']['max_head'], '5/2')
        self.assertEqual(link['follow_up']['volumes'], {'A': '25', 'B': '0'})

        rec = plan['recommendation']
        self.assertEqual(rec['default'], 'gate')
        self.assertEqual(rec['viable_slots'], ['gate', 'link'])
        self.assertEqual(rec['priority_lower_B_once']['slot'], 'link')
        self.assertEqual(rec['priority_lower_B_once']['B_after_one_tick'], '5')
        self.assertFalse(rec['priority_lower_B_once']['second_tick_viable'])
        self.assertEqual(rec['priority_keep_second_tick']['slot'], 'gate')
        self.assertTrue(rec['priority_keep_second_tick']['second_tick_viable'])
        self.assertEqual(rec['priority_keep_second_tick']['B_after_second_tick'], '10')
        self.assertIn('连通口', rec['advice'])
        self.assertIn('门侧', rec['advice'])
        self.assertIn('5/2', rec['advice'])

        # 带载荷的预核与默认预核同结论；预核始终不写板。
        custom = led.query('plate plan', payload={'pumps': ['B'], 'B_max': '15'})
        self.assertTrue(custom['slots']['gate']['viable'])
        self.assertTrue(custom['slots']['link']['viable'])
        self.assertIsNone(led.query('plate assess')['plate'])


class GateSlotTrajectoryTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'dock.sqlite'
        self.db = self.enterContext(connect(self.path))
        init(self.db)

    def test_gate_side_plate_two_viable_ticks_and_removal_blocked(self):
        led = Ledger(self.db, 'plate_gate')
        load_baseline(led)
        led.query('plate plan')  # 预核不占槽

        installed = led.send('plate install', slot='gate')
        self.assertEqual(installed['result']['plate']['slot'], 'gate')
        self.assertEqual(installed['result']['check'],
                         {'slot': 'gate', 'stage': 'install', 'head': '1', 'limit': '3', 'ok': True})
        # 同一块板只能占一个槽：重复报送/换槽一律拒绝，且记录仍是门侧。
        led.send('plate install', 'PLATE_INSTALLED', slot='link')
        led.send('plate install', 'PLATE_INSTALLED', slot='gate')
        self.assertEqual(led.audit()['state']['plate']['']['slot'], 'gate')

        led.send('gate fault', generation=0)
        self.assertEqual(led.audit()['state']['gate']['']['position'], 'unknown')
        # 门位未知期间即使无泵运行也不能拆板。
        led.send('plate remove', 'GATE_UNKNOWN')

        led.send('basin arm', job_id='j1', steps=1, direction='drain', pumps=['B'])
        tick1 = led.step('j1')
        t1 = tick1['result']['water']
        self.assertEqual(t1['volumes'], {'A': '15', 'B': '15'})
        self.assertEqual(t1['exchange'], '-10')
        self.assertEqual(t1['pumps']['B']['actual'], '10')
        self.assertEqual(t1['link']['amount'], '10')
        self.assertEqual((t1['link']['from'], t1['link']['to']), ('A', 'B'))
        self.assertEqual([s['head'] for s in t1['plate']['stages']], ['1', '1', '2'])
        self.assertTrue(t1['plate']['ok'])
        first_tick_seq = tick1['seq']

        # 另开一拍：从首拍实绩（两仓各 15）重新判断，不能沿用首拍结论。
        led.send('basin arm', job_id='j2', steps=1, direction='drain', pumps=['B'])
        t2 = led.step('j2')['result']['water']
        self.assertEqual(t2['volumes'], {'A': '10', 'B': '10'})
        self.assertEqual(t2['exchange'], '-10')
        self.assertEqual(t2['pumps']['B']['actual'], '10')
        self.assertEqual(t2['link']['amount'], '5')
        self.assertEqual([s['head'] for s in t2['plate']['stages']], ['2', '2', '5/2'])
        self.assertTrue(t2['plate']['ok'])

        # 装板期间不得改连通参数或普通移门来改变隔离路径。
        led.send('basin link', 'PLATE_LOCKED', K='9')
        led.send('gate move', 'PLATE_LOCKED', target='float_locked')
        led.send('plate remove', 'GATE_UNKNOWN')

        audit = led.audit()
        self.assertEqual(audit['water'],
                         {'initial': '40', 'current': '20', 'exchange': '-20', 'difference': '0',
                          'volumes': {'A': '10', 'B': '10'}})
        steps = audit['steps']
        self.assertEqual([(s['job_id'], s['step']) for s in steps], [('j1', 1), ('j2', 1)])
        self.assertTrue(all(s['plate']['slot'] == 'gate' for s in steps))

        # 时点查询能找回首拍隔离（门侧板下含原连通）实绩。
        history = led.query(seq=first_tick_seq)
        self.assertEqual(history['water']['volumes'], {'A': '15', 'B': '15'})
        self.assertEqual(history['water']['exchange'], '-10')
        self.assertEqual(len(history['steps']), 1)


class LinkSlotTrajectoryTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'dock.sqlite'
        self.db = self.enterContext(connect(self.path))
        init(self.db)

    def test_link_slot_blocked_second_tick_then_restore_remove_redo(self):
        led = Ledger(self.db, 'plate_link')
        load_baseline(led)
        led.query('plate plan')

        led.send('plate install', slot='link')
        led.send('gate fault', generation=0)
        led.send('plate remove', 'GATE_UNKNOWN')

        # 首拍真实入账：外排 10，连通量强制为 0，A=25/B=5；原 K=5 留在证据里。
        led.send('basin arm', job_id='j1', steps=1, direction='drain', pumps=['B'])
        t1 = led.step('j1')
        self.assertEqual(t1['status'], 'accepted')
        w1 = t1['result']['water']
        self.assertEqual(w1['volumes'], {'A': '25', 'B': '5'})
        self.assertEqual(w1['exchange'], '-10')
        self.assertEqual(w1['link']['amount'], '0')
        self.assertEqual(w1['link']['K'], '5')
        self.assertEqual(w1['link']['plate_blocked'], 'link')
        self.assertEqual(w1['link']['natural']['amount'], '10')
        self.assertEqual([s['head'] for s in w1['plate']['stages']], ['1', '2', '2'])
        first_seq = t1['seq']

        # 另开一拍继续排 B：开办预核算出 B 见底时候选板头 5/2 > 2，按保水口径挡住。
        led.send('basin arm', job_id='j2', steps=1, direction='drain', pumps=['B'])
        blocked = led.send('basin tick', 'PLATE_HEAD', job_id='j2', step=1)
        self.assertEqual(blocked['status'], 'paused')
        candidate = blocked['result']['candidate']
        self.assertEqual(candidate['volumes'], {'A': '25', 'B': '0'})
        self.assertEqual(candidate['plate']['failed_stage'], 'post_pump')
        self.assertEqual(candidate['plate']['max_head'], '5/2')
        bad_stage = next(s for s in candidate['plate']['stages'] if s['stage'] == 'post_pump')
        self.assertEqual((bad_stage['head'], bad_stage['limit'], bad_stage['ok']), ('5/2', '2', False))

        # 此前实绩保留：水量、累计外排、拍账都不变；j2 不记拍、进度不进。
        audit = led.audit()
        self.assertEqual(audit['water']['volumes'], {'A': '25', 'B': '5'})
        self.assertEqual(audit['water']['exchange'], '-10')
        self.assertEqual([(s['job_id'], s['step']) for s in audit['steps']], [('j1', 1)])
        job2 = audit['state']['job']['j2']
        self.assertEqual(job2['status'], 'paused')
        self.assertEqual(job2['actual'], 'stopped')
        self.assertEqual(job2['done'], 0)
        self.assertEqual(job2['blocker'], 'PLATE_HEAD')
        self.assertEqual(job2['candidate']['plate']['failed_stage'], 'post_pump')

        # 板仍在、门仍未知时显式续办，先核下一拍仍超限，续办被拒且保水候选不被清掉。
        led.send('basin resume', 'PLATE_HEAD')
        self.assertEqual(led.audit()['state']['job']['j2']['status'], 'paused')

        # 旧代次证据不能恢复；凭本代（故障后 generation=1）独立证据恢复主门就位。
        led.send('gate restore', 'GATE_GENERATION', generation=0, seated=True, evidence_id='old-ev')
        restored = led.send('gate restore', generation=1, seated=True, evidence_id='new-evidence')
        self.assertEqual(restored['result']['position'], 'seated')
        self.assertEqual(led.audit()['state']['gate']['']['generation'], 1)

        # 门已就位且泵停，才可拆板；拆板后板记录消失，原连通参数 K=5 仍在。
        removed = led.send('plate remove')
        self.assertEqual(removed['result']['removed']['slot'], 'link')
        self.assertEqual(set(led.audit()['state']['plate'].keys()), {'slots'})
        self.assertEqual(led.audit()['state']['link']['']['K'], '5')
        led.send('plate remove', 'MISSING_PLATE')

        # 显式续办原保水作业：无板预演重新按主门门封与原 K 办理，通过后下一拍积分。
        resumed = led.send('basin resume')
        self.assertNotIn('plate', resumed['result']['preview'])
        self.assertEqual(resumed['result']['preview']['link']['K'], '5')
        redo = led.step('j2')['result']['water']
        self.assertEqual(redo['volumes'], {'A': '25/2', 'B': '25/2'})
        self.assertEqual(redo['exchange'], '-5')
        self.assertEqual(redo['pumps']['B']['actual'], '5')
        self.assertEqual(redo['link']['amount'], '25/2')
        self.assertEqual((redo['link']['from'], redo['link']['to']), ('A', 'B'))
        self.assertNotIn('plate', redo)

        final = led.audit()
        self.assertEqual(final['water'],
                         {'initial': '40', 'current': '25', 'exchange': '-15', 'difference': '0',
                          'volumes': {'A': '25/2', 'B': '25/2'}})
        # 查询能同时找回首拍隔离实绩与拆板后的实绩。
        records = {(s['job_id'], s['step']): s for s in final['steps']}
        self.assertEqual(set(records), {('j1', 1), ('j2', 1)})
        first = records[('j1', 1)]
        self.assertEqual(first['plate']['slot'], 'link')
        self.assertEqual(first['volumes'], {'A': '25', 'B': '5'})
        self.assertEqual(first['exchange'], '-10')
        after = records[('j2', 1)]
        self.assertNotIn('plate', after)
        self.assertEqual(after['volumes'], {'A': '25/2', 'B': '25/2'})
        self.assertEqual(after['exchange'], '-5')

        # 首拍时点查询独立回到隔离实绩。
        history = led.query(seq=first_seq)
        self.assertEqual(history['water']['volumes'], {'A': '25', 'B': '5'})
        self.assertEqual(history['water']['exchange'], '-10')
        self.assertEqual(history['steps'][0]['plate']['slot'], 'link')

        # 审计回放仍然逐回执一致。
        self.assertTrue(final['replay_verified'])


class PlateInstallLimitTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'dock.sqlite'
        self.db = self.enterContext(connect(self.path))
        init(self.db)

    def test_install_preconditions_and_slot_limits(self):
        # 1) 空坞条件：有船（非空坞）拒绝留板。
        occupied = Ledger(self.db, 'occupied')
        load_baseline(occupied, with_ship=True)
        occupied.send('plate install', 'DOCK_NOT_EMPTY', slot='gate')
        self.assertEqual(occupied.audit()['state']['plate'],
                         {'slots': {'gate_head': '3', 'link_head': '2'}})

        # 2) 主门未配置/未就位：拒绝。
        no_gate = Ledger(self.db, 'no_gate')
        no_gate.send('basin configure', **chambers('25', '15', K='5'))
        no_gate.send('plate configure', gate_head='3', link_head='2')
        no_gate.send('plate install', 'GATE_NOT_SEATED', slot='gate')

        # 3) 泵仍在运行：PUMPS_RUNNING，不留板。
        running = Ledger(self.db, 'pumps_running')
        load_baseline(running)
        running.send('basin arm', job_id='run', steps=2, direction='drain', pumps=['B'])
        running.step('run')  # 首拍后仍有剩余拍，泵状态 running
        self.assertEqual(running.audit()['state']['job']['run']['actual'], 'running')
        running.send('plate install', 'PUMPS_RUNNING', slot='gate')
        self.assertNotIn('', running.audit()['state']['plate'])

        # 4) 有未完成保水作业：JOB_ACTIVE。
        held = Ledger(self.db, 'held_job')
        load_baseline(held)
        held.send('basin arm', job_id='p', steps=2, direction='drain', pumps=['B'])
        held.step('p')
        held.send('basin pause')
        held.send('plate install', 'JOB_ACTIVE', slot='gate')

        # 5) 当前水头超槽限：拒绝且不留已装板记录；换合规槽可装；停泵+就位时可拆可换。
        head = Ledger(self.db, 'head_limit')
        head.send('basin configure', **chambers('25', '15', K='5'))
        head.send('gate configure', **door())
        head.send('plate configure', gate_head='1/2', link_head='2')
        rejected = head.send('plate install', 'PLATE_HEAD', slot='gate')
        self.assertEqual(rejected['result']['head'], '1')
        self.assertEqual(rejected['result']['limit'], '1/2')
        self.assertEqual(set(head.audit()['state']['plate'].keys()), {'slots'})
        head.send('plate install', slot='link')  # A-B 初水头 1 ≤ 2
        self.assertEqual(head.audit()['state']['plate']['']['slot'], 'link')
        head.send('plate remove')  # 主门仍 seated、泵停、无作业 → 允许拆
        head.send('plate configure', gate_head='3', link_head='2')
        # basin 前缀同义入口同样可用。
        alias = head.send('basin plate_install', slot='gate')
        self.assertEqual(alias['result']['plate']['slot'], 'gate')
        head.send('basin plate_remove')
        self.assertNotIn('', head.audit()['state']['plate'])

        # 6) 非法槽位。
        bad = Ledger(self.db, 'bad_slot')
        load_baseline(bad)
        bad.send('plate install', 'INVALID_SLOT', slot='middle')
        bad.send('plate install', 'INVALID_SLOT')

    def test_no_plate_after_fault_still_uses_gate_seal(self):
        led = Ledger(self.db, 'no_plate')
        load_baseline(led, slots=False)
        led.send('gate fault', generation=0)
        # 没有止水板：新开办仍走原门封，门位未知直接 GATE_NOT_SEATED。
        led.send('basin arm', 'GATE_NOT_SEATED', job_id='j', steps=1,
                 direction='drain', pumps=['B'])
        audit = led.audit()
        self.assertEqual(audit['state']['gate']['']['position'], 'unknown')
        self.assertEqual(audit['state']['active'], {})
        self.assertEqual(audit['state']['job'], {})

    def test_plate_b_only_rule_under_unknown_gate(self):
        led = Ledger(self.db, 'b_only')
        load_baseline(led)
        led.send('plate install', slot='gate')
        led.send('gate fault', generation=0)
        # 门未知且有板：只放行 B 仓排水；带 A 泵或进水方向一律拒绝。
        led.send('basin arm', 'PLATE_B_ONLY', job_id='ja', steps=1,
                 direction='drain', pumps=['A'])
        led.send('basin arm', 'PLATE_B_ONLY', job_id='jf', steps=1,
                 direction='fill', pumps=['B'])
        led.send('basin arm', job_id='jb', steps=1, direction='drain', pumps=['B'])
        led.step('jb')  # B 单泵首拍在门侧板下成立
        self.assertEqual(led.audit()['water']['exchange'], '-10')


class PlateCliTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.dir = Path(folder)
        self.db = self.dir / 'cli_plate.sqlite'

    def invoke(self, *args):
        completed = subprocess.run(
            [sys.executable or str(Path('/proc/self/exe').resolve()), '-B', '-m', 'drydock',
             *args, '--db', str(self.db)],
            cwd=ROOT, capture_output=True, text=True)
        return completed

    def write_request(self, name, payload, action, version):
        path = self.dir / f'{name}.json'
        path.write_text(json.dumps(dict(scene='cliplate', command_id=f'cli/{name}',
                                        expected_version=version, action=action, payload=payload)),
                        encoding='utf-8')
        return path

    def test_cli_plate_plan_install_fault_remove_and_restore(self):
        result = self.invoke('init')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['schema_version'], 1)

        self.assertEqual(self.invoke('basin', 'configure', '--request',
                                    str(self.write_request('basin', chambers('25', '15', K='5'),
                                                           'basin configure', 0))).returncode, 0)
        self.assertEqual(self.invoke('gate', 'configure', '--request',
                                    str(self.write_request('gate', door(), 'gate configure', 1))).returncode, 0)
        self.assertEqual(self.invoke('plate', 'configure', '--request',
                                    str(self.write_request('slots', dict(gate_head='3', link_head='2'),
                                                           'plate configure', 2))).returncode, 0)

        plan = self.invoke('plate', 'plan', '--scene', 'cliplate')
        self.assertEqual(plan.returncode, 0, plan.stderr)
        plan_result = json.loads(plan.stdout)['result']
        self.assertTrue(plan_result['slots']['gate']['viable'])
        self.assertTrue(plan_result['slots']['link']['viable'])

        install = self.invoke('plate', 'install', '--request',
                              str(self.write_request('install', dict(slot='link'), 'plate install', 3)))
        self.assertEqual(install.returncode, 0, install.stderr)
        self.assertEqual(json.loads(install.stdout)['status'], 'accepted')

        fault = self.invoke('gate', 'fault', '--request',
                            str(self.write_request('fault', dict(generation=0), 'gate fault', 4)))
        self.assertEqual(fault.returncode, 0, fault.stderr)

        refused = self.invoke('plate', 'remove', '--request',
                              str(self.write_request('remove_blocked', {}, 'plate remove', 5)))
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(json.loads(refused.stdout)['reason'], 'GATE_UNKNOWN')

        restore = self.invoke('gate', 'restore', '--request',
                              str(self.write_request('restore',
                                                      dict(generation=1, seated=True, evidence_id='cli-ev'),
                                                      'gate restore', 5)))
        self.assertEqual(restore.returncode, 0, restore.stderr)
        removed = self.invoke('plate', 'remove', '--request',
                              str(self.write_request('remove_ok', {}, 'plate remove', 6)))
        self.assertEqual(removed.returncode, 0, removed.stderr)

        audit = self.invoke('audit', '--scene', 'cliplate')
        self.assertEqual(audit.returncode, 0, audit.stderr)
        body = json.loads(audit.stdout)['result']
        self.assertTrue(body['replay_verified'])
        self.assertIsNone(body['state']['plate'].get(''))


if __name__ == '__main__':
    unittest.main()
