from fractions import Fraction

from . import gate, hull
from .model import Reject, fields, identifier, integer, q, require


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
    if db.has('active'):
        require(db.job()['status'] in ('ready', 'completed'), 'LINK_JOB_STATE')
    require(hull.open_damage(db) is None, 'DAMAGE_OPEN')
    current = db.get('link')
    db.put('link', '', {'K': q(p['K'], 0), 'version': current['version'] + 1})
    return db.get('link')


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
    require(hull.open_damage(db) is None, 'DAMAGE_OPEN')
    require(not db.has('active') or db.job()['status'] == 'completed', 'JOB_ACTIVE')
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
    db.put('active', '', {'id': job_id})
    db.put('job', job_id, job)
    return job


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


def equalize(db, volumes, capacities, areas):
    water = levels(db, volumes)
    high, low = ('A', 'B') if water['A'] >= water['B'] else ('B', 'A')
    difference = water[high] - water[low]
    coefficient = q(db.get('link')['K'])
    limits = {'coefficient': coefficient * difference,
              'equilibrium': difference / (1 / areas[high] + 1 / areas[low]),
              'inventory': volumes[high], 'space': capacities[low] - volumes[low]}
    transfer = min(limits.values())
    volumes[high] -= transfer
    volumes[low] += transfer
    return {'from': high if transfer else None, 'to': low if transfer else None, 'K': coefficient,
            'limits': limits, 'binding': [key for key, limit in limits.items() if transfer == limit],
            'amount': transfer, 'entries': {high: -transfer, low: transfer}}


def preview(db, job):
    chambers = db.all('chamber')
    start = {name: q(item['volume']) for name, item in chambers.items()}
    capacities = {name: q(item['capacity']) for name, item in chambers.items()}
    areas = {name: q(item['area']) for name, item in chambers.items()}
    volumes = start.copy()
    seal(db)
    pumps = pump_step(db, job, volumes, capacities)
    transfer = equalize(db, volumes, capacities, areas)
    exchange = sum((item["exchange"] for item in pumps.values()), Fraction(0))
    assert sum(volumes.values()) - sum(start.values()) == exchange
    water = levels(db, volumes)
    evidence = dict(start=start, volumes=volumes, levels=water, pumps=pumps, link=transfer, exchange=exchange)
    if db.has('gate'):
        evidence['gate'] = gate.assess(db, water)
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
    require(job.get('kind', 'ordinary') == 'ordinary', 'EMERGENCY_JOB')
    require(job['status'] == 'paused', 'JOB_NOT_PAUSED')
    candidate = preview(db, job)
    job.update(status='ready', actual='stopped', blocker=None, candidate=None)
    db.put('job', job['id'], job)
    return {'job': job, 'preview': candidate}


def tick(db, p):
    job_id, step = identifier(p['job_id']), integer(p['step'], 1)
    require(not db.tick_exists(job_id, step), 'STEP_COMMITTED')
    job = db.job()
    require(job.get('kind', 'ordinary') == 'ordinary', 'EMERGENCY_JOB')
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


# ---------------------------------------------------------------------------
# 离线应急卸载流程：报损墩降额后，在申报的有限供泵窗口内把船带回合格状态。
# 只受理已联合登记船体、门就位、泵已停、无未完排灌作业的合格落墩场景，
# 一次只处置一只实承载的损坏墩座。
# ---------------------------------------------------------------------------

def _geometry(db):
    chambers = db.all('chamber')
    volumes = {name: q(item['volume']) for name, item in chambers.items()}
    capacities = {name: q(item['capacity']) for name, item in chambers.items()}
    areas = {name: q(item['area']) for name, item in chambers.items()}
    return volumes, capacities, areas


def _num(value):
    return value if isinstance(value, Fraction) else q(value)


def _parse_windows(db, p):
    raw = p.get('windows')
    require(isinstance(raw, list) and 1 <= len(raw) <= 8, 'WINDOW_COUNT')
    windows = []
    for entry in raw:
        require(isinstance(entry, list) and entry, 'INVALID_WINDOW')
        pumps = [identifier(name) for name in entry]
        require(len(set(pumps)) == len(pumps), 'DUPLICATE_PUMP')
        for name in pumps:
            db.get('pump', name)
        windows.append(pumps)
    return windows


def _emergency_candidate(db, job, volumes, pump_id):
    """按原有泵曲线、空容与连通规则预演一台泵的一分钟进水。"""
    _, capacities, _ = _geometry(db)
    single = dict(id=job['id'], direction='fill', pumps=[pump_id], done=job['done'],
                  remaining=job['remaining'], status=job['status'], actual='stopped',
                  blocker=None, kind='emergency', block=job['block'], goal=job['goal'])
    start = volumes.copy()
    trial = volumes.copy()
    pumps = pump_step(db, single, trial, capacities)
    transfer = equalize(db, trial, capacities, {name: q(item['area'])
                                                for name, item in db.all('chamber').items()})
    exchange = sum((item['exchange'] for item in pumps.values()), Fraction(0))
    water = levels(db, trial)
    evidence = dict(start=start, volumes=trial, levels=water, pumps=pumps, link=transfer,
                    exchange=exchange, window=job['done'] + 1, pump=pump_id)
    return evidence


def _goal_met(goal, frame):
    return frame['eligible'] if goal == 'float' else frame['qualified']


def _emergency_check(db, job, evidence, previous_load):
    """门封、其他墩额定、偏心、损坏墩单调与真实进水约束。"""
    if db.has('gate'):
        proof = gate.assess(db, evidence['levels'])
        evidence['gate'] = proof
        require(proof['sealed'], 'SEAL_LIMIT', evidence)
    frame = hull.solve(db, evidence['levels'])
    evidence['frame'] = frame
    damaged = job['block']
    # 只对报损的那一墩允许尚未卸掉的超载暂留；门封和其他墩座额定始终有效。
    for name, reaction in frame['reactions'].items():
        if name != damaged:
            require(not reaction['overloaded'], 'BLOCK_OVERLOAD', evidence)
    require('ECCENTRICITY' not in frame['reasons'], 'ECCENTRICITY', evidence)
    current_load = frame['reactions'][damaged]['load']
    require(current_load <= previous_load, 'LOAD_NOT_DECREASING', evidence)
    require(evidence['exchange'] > 0, 'NO_PROGRESS', evidence)
    return frame, current_load


def _plan(db, job, volumes, previous_load, windows, goal):
    """沿剩余窗口搜索一条可走到收尾帧的泵序列；纯只读，不写库。"""
    memo = {}

    def search(state, load, index):
        frame = hull.solve(db, levels(db, state))
        if _goal_met(goal, frame):
            return []
        if index == len(windows):
            return None
        key = (tuple(sorted(state.items())), load, index)
        if key in memo:
            return memo[key]
        # 默认收尾优先抬升较低水位的仓室，使两仓均衡进水、尽快回到合格帧。
        chambers = db.all('chamber')
        ordered = sorted(windows[index],
                         key=lambda pump_id: (state[db.get('pump', pump_id)['chamber']]
                                              / q(chambers[db.get('pump', pump_id)['chamber']]['area']),
                                              pump_id))
        for pump_id in ordered:
            trial_job = dict(job, done=index)
            evidence = _emergency_candidate(db, trial_job, state, pump_id)
            if not evidence['exchange']:
                continue
            try:
                next_frame, next_load = _emergency_check(db, trial_job, evidence, load)
            except Reject:
                continue
            tail = search(evidence['volumes'], next_load, index + 1)
            if tail is not None:
                memo[key] = [pump_id] + tail
                return memo[key]
        memo[key] = None
        return None

    return search(volumes, previous_load, 0)


def _load_damage(db):
    damage = hull.open_damage(db)
    require(damage is not None, 'DAMAGE_CLOSED')
    return damage


def earm(db, p):
    db.get('outside')
    db.stopped()
    damage = _load_damage(db)
    require(not db.has('active') or db.job()['status'] == 'completed', 'JOB_ACTIVE')
    proof = seal(db)
    job_id = identifier(p['job_id'])
    require(not db.has('job', job_id), 'DUPLICATE_JOB')
    goal = p.get('goal', 'qualified')
    require(goal in ('qualified', 'float'), 'INVALID_GOAL')
    windows = _parse_windows(db, p)
    volumes, _, _ = _geometry(db)
    frame = hull.solve(db)
    previous_load = _num(frame['reactions'][damage['block']]['load'])
    job = dict(id=job_id, kind='emergency', direction='fill', pumps=sorted({pump for row in windows for pump in row}),
               done=0, remaining=len(windows), status='ready', actual='stopped', blocker=None,
               block=damage['block'], goal=goal, windows=windows, planned=None, finished=None)
    planned = _plan(db, job, volumes, previous_load, windows, goal)
    require(planned is not None, 'NO_EMERGENCY_PLAN',
            {'damage': damage['block'], 'limit': damage['limit'], 'load': previous_load})
    job['planned'] = planned
    db.put('active', '', {'id': job_id})
    db.put('job', job_id, job)
    return {'job': job, 'plan': planned, 'gate': proof,
            'frame': frame, 'remaining_windows': len(windows)}


def _finish(db, job, frame, consumed, reason):
    damage = db.get('damage')
    remaining = len(job['windows']) - consumed
    finished = dict(reason=reason, goal=job['goal'], step=consumed, remaining_windows=remaining,
                    block=damage['block'], limit=damage['limit'], load=frame['reactions'][damage['block']]['load'],
                    qualified=frame['qualified'], eligible=frame['eligible'])
    job.update(status='completed', actual='stopped', blocker=None, remaining=0, finished=finished)
    damage['status'] = 'closed'
    damage['finish'] = finished
    damage['history'].append({'rating_version': damage['rating_version'], 'limit': damage['limit'],
                              'load': finished['load'], 'job': job['id'], 'step': consumed})
    db.put('damage', '', damage)
    return finished


def etick(db, p):
    job_id, step = identifier(p['job_id']), integer(p['step'], 1)
    require(not db.tick_exists(job_id, step), 'STEP_COMMITTED')
    damage = _load_damage(db)
    job = db.job()
    require(job['id'] == job_id and job.get('kind') == 'emergency', 'JOB_KIND')
    require(step == job['done'] + 1, 'STEP_SEQUENCE')
    require(job['status'] in ('ready', 'running'), 'JOB_NOT_RUNNABLE', job)
    index = job['done']
    pump_id = identifier(p['pump'])
    require(pump_id in job['windows'][index], 'PUMP_NOT_AVAILABLE',
            {'window': index + 1, 'available': job['windows'][index]})
    volumes, _, _ = _geometry(db)
    previous_load = _num(db.get('frame')['reactions'][job['block']]['load'])
    evidence = _emergency_candidate(db, job, volumes, pump_id)
    frame, current_load = _emergency_check(db, job, evidence, previous_load)
    remaining_windows = job['windows'][index + 1:]
    if not _goal_met(job['goal'], frame):
        tail = _plan(db, job, evidence['volumes'], current_load, remaining_windows, job['goal'])
        require(tail is not None, 'NO_EMERGENCY_PLAN', evidence)
    else:
        tail = []
    evidence['plan'] = tail
    for name, volume in evidence['volumes'].items():
        chamber = db.get('chamber', name)
        chamber['volume'] = volume
        db.put('chamber', name, chamber)
    hull.save(db, frame)
    evidence['gate'] = gate.assess(db)
    db.put('gate_evidence', '', evidence['gate'])
    job['done'] = step
    job['remaining'] -= 1
    reached = _goal_met(job['goal'], frame)
    if reached or not job['remaining']:
        reason = ('EMERGENCY_GOAL_QUALIFIED' if job['goal'] == 'qualified' else 'EMERGENCY_GOAL_FLOAT') \
            if reached else 'WINDOWS_EXHAUSTED'
        evidence['finish'] = _finish(db, job, frame, step, reason)
        status = 'completed'
    else:
        job.update(status='running', actual='stopped', blocker=None)
        status = 'running'
    db.put('job', job_id, job)
    db.record_tick(job_id, step, evidence)
    return {'status': status, 'job': job, 'water': evidence}


def eresume(db, p):
    damage = _load_damage(db)
    job = db.job()
    require(job.get('kind') == 'emergency', 'JOB_KIND')
    require(job['status'] == 'paused', 'JOB_NOT_PAUSED')
    seal(db)
    volumes, _, _ = _geometry(db)
    previous_load = _num(db.get('frame')['reactions'][job['block']]['load'])
    remaining = job['windows'][job['done']:]
    planned = _plan(db, job, volumes, previous_load, remaining, job['goal'])
    require(planned is not None, 'NO_EMERGENCY_PLAN',
            {'damage': damage['block'], 'remaining_windows': len(remaining)})
    job.update(status='ready', actual='stopped', blocker=None, candidate=None, planned=planned)
    db.put('job', job['id'], job)
    return {'job': job, 'plan': planned, 'remaining_windows': len(remaining)}
