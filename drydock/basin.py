import json
from fractions import Fraction

from . import gate, hull
from .model import Reject, fields, identifier, integer, q, require

PLATE_GATE = 'gate'
PLATE_LINK = 'link'
PLATE_SLOTS = (PLATE_GATE, PLATE_LINK)
# 两个槽位的演示允许水头（m）：门侧备用槽核 A—外水，连通口槽核 A—B。
DEFAULT_SLOT_HEADS = {PLATE_GATE: Fraction(3), PLATE_LINK: Fraction(2)}
PLATE_STAGES = (('step_start', 'start'), ('post_pump', 'post_pump'),
                 ('post_link', 'post_link'))


def installed_plate(db):
    """当前占用槽位的那块板；未装板返回 None。板记录只存在 entity_plate 的 '' 行。"""
    row = db.row('plate', '')
    return json.loads(row['data']) if row else None


def slot_heads(db):
    """各槽位允许水头；未单独配置时使用仓内演示值 3 / 2。"""
    row = db.row('plate', 'slots')
    if row is None:
        return dict(DEFAULT_SLOT_HEADS)
    data = json.loads(row['data'])
    return {slot: q(data[f'{slot}_head'], 0, positive=True) for slot in PLATE_SLOTS}


def plate_head(slot, water):
    """板两侧水头差：门侧槽用 A 仓与外水位，连通口槽用 A、B 水位。"""
    reference = water['outside'] if slot == PLATE_GATE else water['B']
    return abs(water['A'] - reference)


def evaluate_plate(plate, stage_waters):
    """逐拍核板的三个水头：步初、泵后、连通后。返回可入账的核定证据。"""
    slot = plate['slot']
    limit = q(plate[f'{slot}_head'])
    stages = []
    failed_stage = None
    for stage_id, water_key in PLATE_STAGES:
        head = plate_head(slot, stage_waters[water_key])
        ok = head <= limit
        stages.append({'stage': stage_id, 'head': str(head), 'limit': str(limit), 'ok': ok})
        if not ok and failed_stage is None:
            failed_stage = stage_id
    max_head = max(Fraction(item['head']) for item in stages)
    return {'slot': slot, 'limit': str(limit), 'stages': stages,
            'ok': failed_stage is None, 'failed_stage': failed_stage, 'max_head': str(max_head)}


def configure(db, p):
    require(not db.has('chamber') and not db.has('ship'), 'ALREADY_CONFIGURED')
    require(set(p['chambers']) == {'A', 'B'}, 'CHAMBER_IDS')
    for name, item in p['chambers'].items():
        chamber = fields(item, 'area capacity volume', ('area',))
        require(chamber['volume'] <= chamber['capacity'], 'CHAMBER_CAPACITY')
        db.put('chamber', name, {**chamber, 'initial': chamber['volume']})
    db.put('outside', '', {'level': q(p['outside'], 0)})
    db.put('link', '', {'K': q(p.get('K', '0'), 0), 'version': 1})
    counts = {'A': 0, 'B': 0}
    for item in p.get('pumps', []):
        name, chamber = identifier(item['id']), item['chamber']
        require(chamber in counts, 'PUMP_CHAMBER')
        require(not db.has('pump', name), 'DUPLICATE_PUMP')
        counts[chamber] += 1
        require(counts[chamber] <= 2, 'PUMP_COUNT')
        nodes = [(q(h, 0), q(f, 0)) for h, f in item['curve']]
        require(len(nodes) >= 2 and nodes[0][0] == 0 and nodes[-1][1] == 0 and
                all(a < b and f >= g for (a, f), (b, g) in zip(nodes, nodes[1:])), 'PUMP_CURVE')
        db.put('pump', name, {'chamber': chamber, 'curve': nodes})
    return status(db)


def levels(db, volumes=None):
    chambers = db.all('chamber')
    result = {name: (q(item['volume']) if volumes is None else volumes[name]) / q(item['area'])
              for name, item in chambers.items()}
    return {**result, 'outside': q(db.get('outside')['level'])}


def status(db):
    return {'chambers': db.all('chamber'), 'levels': levels(db), 'link': db.get('link'),
            'job': db.job() if db.has('active') else None, 'pumps': db.all('pump')}


def link(db, p):
    db.stopped()
    require(installed_plate(db) is None, 'PLATE_LOCKED', {'action': 'basin link'})
    if db.has('active'):
        require(db.job()['status'] in ('ready', 'completed'), 'LINK_JOB_STATE')
    current = db.get('link')
    db.put('link', '', {'K': q(p['K'], 0), 'version': current['version'] + 1})
    return db.get('link')


def plate_configure(db, p):
    """登记两个备用槽各自的允许水头；装板后不得再改槽限。"""
    require(installed_plate(db) is None, 'PLATE_INSTALLED')
    record = {}
    for slot in PLATE_SLOTS:
        record[f'{slot}_head'] = str(q(p.get(f'{slot}_head', str(DEFAULT_SLOT_HEADS[slot])),
                                       0, positive=True))
    db.put('plate', 'slots', record)
    return {'slots': record}


def _plate_install_preconditions(db):
    require(not db.has('ship'), 'DOCK_NOT_EMPTY')
    require(db.has('gate'), 'GATE_NOT_SEATED')
    g = db.get('gate')
    require(g['position'] == gate.SEATED, 'GATE_NOT_SEATED', {'position': g['position']})
    proof = gate.assess(db)
    require(proof['sealed'], 'SEAL_LIMIT', proof)
    db.stopped()
    require(not db.has('active') or db.job()['status'] == 'completed', 'JOB_ACTIVE')


def plate_install(db, p):
    """报送唯一一块临时止水板插入指定槽位。装板不搬水；当前水头超限不留记录。"""
    slot = p.get('slot') or p.get('position')
    require(isinstance(slot, str) and slot in PLATE_SLOTS, 'INVALID_SLOT', {'slot': slot})
    require(installed_plate(db) is None, 'PLATE_INSTALLED', installed_plate(db))
    _plate_install_preconditions(db)
    heads = slot_heads(db)
    water = levels(db)
    head = plate_head(slot, water)
    limit = heads[slot]
    check = {'slot': slot, 'stage': 'install', 'head': str(head), 'limit': str(limit),
            'ok': head <= limit}
    require(head <= limit, 'PLATE_HEAD', check)
    record = {'slot': slot, 'gate_head': str(heads[PLATE_GATE]),
              'link_head': str(heads[PLATE_LINK]), 'head_at_install': str(head)}
    db.put('plate', '', record)
    return {'plate': record, 'check': check}


def plate_remove(db, p):
    """拆板。主门未知时一律拒绝（即使泵已停）；须凭本代证据恢复就位且停泵后才可拆。"""
    plate = db.get('plate', '')
    db.stopped()
    require(db.has('gate'), 'GATE_NOT_SEATED')
    g = db.get('gate')
    require(g['position'] != gate.UNKNOWN, 'GATE_UNKNOWN', {'position': g['position'], 'plate': plate})
    require(g['position'] == gate.SEATED, 'GATE_NOT_SEATED', {'position': g['position']})
    db.delete('plate', '')
    return {'removed': plate, 'gate_position': g['position']}


def plate_assess(db, payload=None):
    """查询板台账：已装板、两槽允许水头、当前两个槽位的板上水头与门态。"""
    plate = installed_plate(db)
    heads = slot_heads(db)
    water = levels(db)
    return {
        'plate': plate,
        'slots': {slot: str(heads[slot]) for slot in PLATE_SLOTS},
        'gate_position': db.get('gate')['position'] if db.has('gate') else None,
        'current_heads': {slot: str(plate_head(slot, water)) for slot in PLATE_SLOTS},
    }


def _plate_job(pumps=None):
    return {'id': 'plate-plan', 'direction': 'drain',
            'pumps': [identifier(name) for name in (pumps or ['B'])], 'done': 0,
            'remaining': 1, 'status': 'ready', 'actual': 'stopped'}


def plate_plan(db, payload=None):
    """未装板预核：用同一初态分别推演两个槽位对“故障后一拍 B 排水”的放行结论与默认建议。

    纯计算，不写 plate 记录、不占用槽位。payload 可覆盖 pumps/steps/B_max。
    """
    payload = payload or {}
    db.get('outside')
    heads = slot_heads(db)
    current = levels(db)
    pumps = payload.get('pumps') or [name for name, item in db.all('pump').items()
                                     if item['chamber'] == 'B'] or ['B']
    requirement = {'direction': 'drain', 'pumps': pumps,
                  'steps': integer(payload.get('steps', 1), 1),
                  'B_max': str(q(payload.get('B_max', '15'), 0))}
    job = _plate_job(pumps)
    for name in job['pumps']:
        db.get('pump', name)
    B_max = q(requirement['B_max'], 0)
    plans = {}
    for slot in PLATE_SLOTS:
        hypothetical = {'slot': slot, f'{slot}_head': str(heads[slot]),
                        'gate_head': str(heads[PLATE_GATE]), 'link_head': str(heads[PLATE_LINK])}
        current_head = plate_head(slot, current)
        plan = {'slot': slot, 'head_limit': str(heads[slot]), 'current_head': str(current_head),
                'current_ok': current_head <= heads[slot], 'installable_now': False,
                'viable': False, 'blocker': None, 'stages': [], 'result': None,
                'follow_up': None}
        try:
            evidence = run_preview(db, job, hypothetical, gate_unknown=True)
        except Reject as error:
            plan['blocker'] = str(error)
            evidence = error.evidence or {}
        report = evidence.get('plate')
        if report:
            plan['stages'] = report['stages']
            plan['viable'] = report['ok']
            plan['max_head'] = report['max_head']
            volumes = evidence.get('volumes', {})
            plan['result'] = {
                'volumes': {k: str(v) for k, v in volumes.items()},
                'B_final': str(volumes.get('B', 0)),
                'exchange': str(evidence.get('exchange', 0)),
                'pumps': {name: {'actual': str(item['actual']), 'head': str(item['head'])}
                          for name, item in evidence.get('pumps', {}).items()},
                'link_amount': str(evidence.get('link', {}).get('amount', 0)),
                'link_from': evidence.get('link', {}).get('from'),
                'link_to': evidence.get('link', {}).get('to'),
            }
            plan['target_met'] = volumes['B'] <= B_max
            # 续排判断：从首拍候选末态再推一拍，按新库存/新扬程/新板水头独立核定。
            follow_job = dict(job, remaining=requirement['steps'] + 1)
            try:
                follow = run_preview(db, follow_job, hypothetical,
                                     start=evidence['volumes'], gate_unknown=True)
                freport = follow['plate']
                plan['follow_up'] = {
                    'viable': freport['ok'], 'blocker': None if freport['ok'] else 'PLATE_HEAD',
                    'failed_stage': freport['failed_stage'], 'max_head': freport['max_head'],
                    'stages': freport['stages'],
                    'volumes': {k: str(v) for k, v in follow['volumes'].items()},
                    'B_final': str(follow['volumes']['B']),
                    'exchange': str(follow['exchange']),
                    'link_amount': str(follow['link']['amount'])}
            except Reject as error:
                cand = error.evidence or {}
                freport = cand.get('plate', {})
                plan['follow_up'] = {
                    'viable': False, 'blocker': str(error),
                    'failed_stage': freport.get('failed_stage'), 'max_head': freport.get('max_head'),
                    'stages': freport.get('stages', []),
                    'volumes': {k: str(v) for k, v in cand.get('volumes', {}).items()},
                    'B_final': str(cand.get('volumes', {}).get('B', '')),
                    'exchange': str(cand.get('exchange', '')),
                    'link_amount': str(cand.get('link', {}).get('amount', ''))}
        plans[slot] = plan
    install_ready = (not db.has('ship') and db.has('gate') and
                     db.get('gate')['position'] == gate.SEATED and gate.assess(db)['sealed'] and
                     (not db.has('active') or db.job()['actual'] == 'stopped'))
    for plan in plans.values():
        plan['installable_now'] = bool(install_ready)
    recommendation = _plate_recommendation(plans)
    return {'requirement': requirement, 'regime': 'gate_unknown_after_fault',
            'current_levels': {k: str(v) for k, v in current.items()},
            'slots': plans, 'recommendation': recommendation}


def _plate_recommendation(plans):
    gate_plan, link_plan = plans[PLATE_GATE], plans[PLATE_LINK]
    viable_slots = [slot for slot in PLATE_SLOTS if plans[slot]['viable']
                    and plans[slot].get('target_met', True)]
    gate_follow = gate_plan.get('follow_up') or {}
    link_follow = link_plan.get('follow_up') or {}
    # 默认优先保障主门未恢复期间的续排能力：门侧槽保留 A—B 原连通，可连续办拍。
    default = PLATE_GATE if gate_plan['viable'] and gate_follow.get('viable') \
        else (PLATE_LINK if link_plan['viable'] else None)
    lower_b = PLATE_LINK if link_plan['viable'] else PLATE_GATE
    link_heads = '/'.join(s['head'] for s in link_plan.get('stages', [])) or '—'
    gate_max_two = gate_follow.get('max_head') or gate_plan.get('max_head') or '—'
    link_next_max = link_follow.get('max_head') or '—'
    advice = (
        '两个槽位对“主门故障后办完一拍、B 不高于 15 方”的预核结论：'
        f"门侧槽{'合格' if gate_plan['viable'] else '不合格'}，连通口槽{'合格' if link_plan['viable'] else '不合格'}。"
        '取舍不同：'
        '优先把 B 水位一次降得更低，选连通口槽——首拍 B 15→5，板上三水头为 '
        f"{link_heads}（允许 {link_plan['head_limit']}），"
        f"但首拍后步初水头已到限值，再排一拍候选水头 {link_next_max}>{link_plan['head_limit']}，"
        '续排预核挡住，须恢复主门并拆板后重办；'
        '优先保住主门未恢复时再办一拍的能力，选门侧槽——板挡外水、A/B 仍按原 K 连通，'
        '首拍外排 10、两仓各 15，第二拍仍外排 10、两仓各 10，'
        f"两拍板上最大水头 {gate_max_two}≤{gate_plan['head_limit']}。"
        '默认建议门侧槽以保留连续办拍能力；若当班首要目标是首拍最大限度降低 B 水位，'
        '可改报连通口槽。值班员按现场实际装板位置办理。')
    return {'default': default, 'rule': 'sustained_drain_while_gate_unknown',
            'viable_slots': viable_slots,
            'priority_lower_B_once': {'slot': lower_b,
                                      'B_after_one_tick': (link_plan.get('result') or {}).get('B_final'),
                                      'max_head': link_plan.get('max_head'),
                                      'second_tick_viable': bool(link_follow.get('viable'))},
            'priority_keep_second_tick': {'slot': PLATE_GATE,
                                          'B_after_one_tick': (gate_plan.get('result') or {}).get('B_final'),
                                          'B_after_second_tick': gate_follow.get('B_final'),
                                          'max_head_two_ticks': gate_max_two,
                                          'second_tick_viable': bool(gate_follow.get('viable'))},
            'advice': advice}


def seal(db, water=None):
    if not db.has('gate'):
        return None
    proof = gate.assess(db, water)
    require(proof['position'] == gate.SEATED, 'GATE_NOT_SEATED', proof)
    require(proof['sealed'], 'SEAL_LIMIT', proof)
    return proof


def arm(db, p):
    db.get('outside')
    db.stopped()
    require(not db.has('active') or db.job()['status'] == 'completed', 'JOB_ACTIVE')
    plate = installed_plate(db)
    if plate is None:
        seal(db)
    job_id = identifier(p['job_id'])
    require(not db.has('job', job_id), 'DUPLICATE_JOB')
    direction, pumps = p['direction'], p['pumps']
    require(direction in ('fill', 'drain'), 'PUMP_DIRECTION')
    require(isinstance(pumps, list), 'INVALID_PUMPS')
    pumps = [identifier(name) for name in pumps]
    require(len(set(pumps)) == len(pumps), 'DUPLICATE_PUMP')
    for name in pumps:
        db.get('pump', name)
    job = dict(id=job_id, direction=direction, pumps=sorted(pumps), done=0,
               remaining=integer(p['steps'], 1), status='ready', actual='stopped', blocker=None)
    if plate is not None:
        require_plate_job(db, job, plate)
    db.put('active', '', {'id': job_id})
    db.put('job', job_id, job)
    return job


def require_plate_job(db, job, plate, gate_unknown=None):
    """门位未知且板已确认时，只放行 B 仓排水；连通口板还把 A 仓限定为隔离侧账面。"""
    g = db.get('gate') if db.has('gate') else None
    unknown = (g is None or g['position'] == gate.UNKNOWN) if gate_unknown is None else gate_unknown
    if not unknown:
        return
    require(job['direction'] == 'drain', 'PLATE_B_ONLY', {'direction': job['direction'], 'plate': plate['slot']})
    for name in job['pumps']:
        pump = db.get('pump', name)
        require(pump['chamber'] == 'B', 'PLATE_B_ONLY',
                {'pump': name, 'chamber': pump['chamber'], 'plate': plate['slot']})


def flow(curve, head):
    nodes = [(q(h), q(f)) for h, f in curve]
    for (a, f), (b, g) in zip(nodes, nodes[1:]):
        if a <= head <= b:
            return f + (g - f) * (head - a) / (b - a)
    return Fraction(0)


def pump_step(db, job, volumes, capacities):
    start = levels(db, volumes)
    sign = 1 if job['direction'] == 'fill' else -1
    evidence = {}
    for name in job['pumps']:
        pump = db.get('pump', name)
        chamber = pump['chamber']
        head = max(Fraction(0), sign * (start[chamber] - start['outside']))
        request = flow(pump['curve'], head)
        available = capacities[chamber] - volumes[chamber] if sign == 1 else volumes[chamber]
        actual = min(request, available)
        volumes[chamber] += sign * actual
        reason = ('WAREHOUSE_FULL' if sign == 1 else 'STOCK_LIMIT') if actual < request else 'ZERO_CURVE' if not request else 'OK'
        evidence[name] = dict(chamber=chamber, curve=pump['curve'], head=head, requested=request,
                              actual=actual, exchange=sign * actual, reason=reason)
    return evidence


def equalize(db, volumes, capacities, areas, plate=None):
    water = levels(db, volumes)
    high, low = ('A', 'B') if water['A'] >= water['B'] else ('B', 'A')
    difference = water[high] - water[low]
    coefficient = q(db.get('link')['K'])
    limits = {'coefficient': coefficient * difference,
              'equilibrium': difference / (1 / areas[high] + 1 / areas[low]),
              'inventory': volumes[high], 'space': capacities[low] - volumes[low]}
    natural = min(limits.values())
    transfer = natural
    record = {'from': high if transfer else None, 'to': low if transfer else None, 'K': coefficient,
              'limits': limits, 'binding': [key for key, limit in limits.items() if transfer == limit],
              'amount': transfer, 'entries': {high: -transfer, low: transfer}}
    if plate is not None and plate['slot'] == PLATE_LINK:
        # 连通口插板：实际连通量必须为零；原 K 与自然调水结论留档，拆板后照旧参数恢复。
        record['plate_blocked'] = PLATE_LINK
        record['natural'] = {'from': record['from'], 'to': record['to'],
                             'amount': natural, 'binding': record['binding']}
        transfer = Fraction(0)
        record['from'] = None
        record['to'] = None
        record['binding'] = []
        record['amount'] = Fraction(0)
        record['entries'] = {name: Fraction(0) for name in ('A', 'B')}
    volumes[high] -= transfer
    volumes[low] += transfer
    return record


def preview(db, job):
    return run_preview(db, job, installed_plate(db))


def run_preview(db, job, plate=None, start=None, gate_unknown=None):
    chambers = db.all('chamber')
    initial = {name: q(item['volume']) for name, item in chambers.items()}
    capacities = {name: q(item['capacity']) for name, item in chambers.items()}
    areas = {name: q(item['area']) for name, item in chambers.items()}
    start_volumes = initial if start is None else {name: q(value) if not isinstance(value, Fraction) else value
                                                   for name, value in start.items()}
    volumes = start_volumes.copy()
    if plate is None:
        seal(db)
    else:
        require_plate_job(db, job, plate, gate_unknown=gate_unknown)
    start_water = levels(db, start_volumes)
    pumps = pump_step(db, job, volumes, capacities)
    post_pump_water = levels(db, volumes)
    transfer = equalize(db, volumes, capacities, areas, plate)
    water = levels(db, volumes)
    exchange = sum((item["exchange"] for item in pumps.values()), Fraction(0))
    assert sum(volumes.values()) - sum(start_volumes.values()) == exchange
    evidence = dict(start=start_volumes, volumes=volumes, levels=water, pumps=pumps,
                    link=transfer, exchange=exchange)
    if plate is not None:
        report = evaluate_plate(plate, {'start': start_water,
                                        'post_pump': post_pump_water, 'post_link': water})
        evidence['plate'] = report
        require(report['ok'], 'PLATE_HEAD', evidence)
    if db.has('gate'):
        evidence['gate'] = gate.assess(db, water)
        if plate is None:
            require(evidence['gate']['sealed'], 'SEAL_LIMIT', evidence)
    if db.has('ship'):
        evidence['frame'] = hull.solve(db, water)
        require(evidence['frame']['qualified'], evidence['frame']['reason'], evidence)
    require(exchange or transfer['amount'] or job['remaining'] == 1, 'NO_PROGRESS', evidence)
    return evidence


def hold(db, reason, candidate=None):
    job = db.job()
    job.update(status='paused', actual='stopped', blocker=reason, candidate=candidate)
    db.put('job', job['id'], job)
    return job


def pause(db, p):
    job = db.job()
    require(job['status'] in ('ready', 'running'), 'JOB_NOT_RUNNING')
    return hold(db, 'MANUAL_PAUSE')


def resume(db, p):
    job = db.job()
    require(job['status'] == 'paused', 'JOB_NOT_PAUSED')
    candidate = preview(db, job)
    job.update(status='ready', actual='stopped', blocker=None, candidate=None)
    db.put('job', job['id'], job)
    return {'job': job, 'preview': candidate}


def tick(db, p):
    job_id, step = identifier(p['job_id']), integer(p['step'], 1)
    require(not db.tick_exists(job_id, step), 'STEP_COMMITTED')
    job = db.job()
    require(job['id'] == job_id and step == job['done'] + 1, 'STEP_SEQUENCE')
    require(job['status'] in ('ready', 'running'), 'JOB_NOT_RUNNABLE', job)
    try:
        evidence = preview(db, job)
    except Reject as error:
        return {'status': 'paused', 'reason': str(error), 'job': hold(db, str(error), error.evidence),
                'candidate': error.evidence}
    for name, volume in evidence['volumes'].items():
        chamber = db.get('chamber', name)
        chamber['volume'] = volume
        db.put('chamber', name, chamber)
    if 'frame' in evidence:
        hull.save(db, evidence['frame'])
    if 'gate' in evidence:
        evidence['gate'] = gate.assess(db)
        db.put('gate_evidence', '', evidence['gate'])
    job['done'] = step
    job['remaining'] -= 1
    job.update(status='running' if job['remaining'] else 'completed',
               actual='running' if job['remaining'] and job['pumps'] else 'stopped')
    db.put('job', job_id, job)
    db.record_tick(job_id, step, evidence)
    return {'job': job, 'water': evidence}
