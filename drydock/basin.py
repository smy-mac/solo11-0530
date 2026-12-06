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
            'job': db.job() if db.has('active') else None, 'pumps': db.all('pump'),
            'transfer_orders': db.all(gate.ORDER_KIND)}


def link(db, p):
    db.stopped()
    if db.has('active'):
        require(db.job()['status'] in ('ready', 'completed'), 'LINK_JOB_STATE')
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
    # An open transfer ticket adds a dynamic reachability gate over the candidate
    # inventory (after pump and link): the ballast targets must still be completable
    # by some legal sequence, otherwise this beat is held as water-preserving.
    reach = gate.order_reachability(db, volumes)
    if reach is not None:
        evidence['transfer_order'] = reach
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
