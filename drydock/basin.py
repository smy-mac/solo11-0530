from fractions import Fraction
from itertools import product

from . import gate, hull
from .model import Reject, fields, identifier, integer, q, require

TRIAL_MIN_CANDIDATES = 2
TRIAL_MAX_CANDIDATES = 4
TRIAL_MAX_STEPS = 6
TRIAL_DIRECTIONS = ('fill', 'drain')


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
            'trials': db.all('trial')}


def link(db, p):
    db.stopped()
    require(trial_active(db) is None, 'TRIAL_ACTIVE')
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
    require(trial_active(db) is None, 'TRIAL_ACTIVE')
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


def pump_beat(db, chamber, curve, direction, volumes, capacities, start):
    """One pump beat against the step-start level snapshot `start`.

    Uses the same head convention as ordinary water beats: fill lifts the
    chamber above the outside level, drain measures the outside head above the
    chamber. The requested flow is interpolated from the curve and then capped
    by free capacity (fill) or stock (drain). Mutates `volumes[chamber]`.
    """
    sign = 1 if direction == 'fill' else -1
    head = max(Fraction(0), sign * (start[chamber] - start['outside']))
    request = flow(curve, head)
    available = capacities[chamber] - volumes[chamber] if sign == 1 else volumes[chamber]
    actual = min(request, available)
    volumes[chamber] += sign * actual
    reason = ('WAREHOUSE_FULL' if sign == 1 else 'STOCK_LIMIT') if actual < request \
        else 'ZERO_CURVE' if not request else 'OK'
    return dict(chamber=chamber, curve=curve, head=head, requested=request,
                actual=actual, exchange=sign * actual, reason=reason)


def pump_step(db, job, volumes, capacities):
    start = levels(db, volumes)
    evidence = {}
    for name in job['pumps']:
        pump = db.get('pump', name)
        evidence[name] = pump_beat(db, pump['chamber'], pump['curve'], job['direction'],
                                   volumes, capacities, start)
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


# ---------------------------------------------------------------------------
# Pump-replacement trials （换泵试单）
#
# A trial order names one existing pump and 2-4 factory curves that might match
# the newly installed pump. The order fixes the beat quota (<=6), the directions
# allowed at every beat and the trial chamber's end-of-beat volume range.
# Opening an order moves no water. Each reported field reading is matched
# exactly against the same physical simulation ordinary ticks use (step-start
# head -> interpolated curve -> stock/space cap -> two-chamber link -> hull
# frame). Candidates that share a capped actual all stay alive; a reading that
# matches none of them rejects the beat with every ledger entry untouched.
# When one curve remains it is handed to the pump entity so ordinary jobs use
# it; earlier commands keep replaying against the then-current curve.
# ---------------------------------------------------------------------------

def validate_curve(raw):
    """Validate a candidate curve in the same format as basin configure."""
    nodes = [(q(h, 0), q(f, 0)) for h, f in raw]
    require(len(nodes) >= 2 and nodes[0][0] == 0 and nodes[-1][1] == 0 and
            all(a < b and f >= g for (a, f), (b, g) in zip(nodes, nodes[1:])), 'PUMP_CURVE')
    return [[str(h), str(f)] for h, f in nodes]


def trial_active(db):
    for trial in db.all('trial').values():
        if trial.get('status') == 'open':
            return trial
    return None


def trial_candidate(trial, candidate_id):
    return next(candidate for candidate in trial['candidates']
                if candidate['id'] == candidate_id)


def parse_directions(raw, steps):
    """Normalize the per-beat allowed directions.

    A bare direction string or a list of strings is the allowed set for every
    beat; a list of entries (string or list of strings) gives one spec per beat
    position and must have exactly `steps` entries.
    """
    if raw is None:
        return [list(TRIAL_DIRECTIONS) for _ in range(steps)]
    if isinstance(raw, str):
        require(raw in TRIAL_DIRECTIONS, 'PUMP_DIRECTION')
        return [[raw] for _ in range(steps)]
    require(isinstance(raw, list) and bool(raw), 'TRIAL_DIRECTION')
    if all(isinstance(item, str) for item in raw):
        for direction in raw:
            require(direction in TRIAL_DIRECTIONS, 'PUMP_DIRECTION')
        return [list(raw) for _ in range(steps)]
    require(len(raw) == steps, 'TRIAL_DIRECTION_COUNT')
    spec = []
    for entry in raw:
        items = [entry] if isinstance(entry, str) else entry
        require(isinstance(items, list) and bool(items), 'TRIAL_DIRECTION')
        directions = []
        for direction in items:
            direction = identifier(direction)
            require(direction in TRIAL_DIRECTIONS, 'PUMP_DIRECTION')
            if direction not in directions:
                directions.append(direction)
        spec.append(directions)
    return spec


def as_fraction(value):
    if isinstance(value, Fraction):
        return value
    if type(value) is int:
        return Fraction(value)
    if isinstance(value, str):
        return q(value)
    raise Reject('INVALID_NUMBER')


def chamber_state(db):
    chambers = db.all('chamber')
    volumes = {name: q(item['volume']) for name, item in chambers.items()}
    capacities = {name: q(item['capacity']) for name, item in chambers.items()}
    areas = {name: q(item['area']) for name, item in chambers.items()}
    return volumes, capacities, areas


def simulate_trial_beat(db, trial, candidate, direction, volumes=None):
    """Run one trial beat for one candidate curve through the ordinary physics."""
    committed, capacities, areas = chamber_state(db)
    volumes = dict(committed if volumes is None else volumes)
    start_volumes = dict(volumes)
    start = levels(db, volumes)
    pump_evidence = pump_beat(db, trial['chamber'], candidate['curve'], direction,
                              volumes, capacities, start)
    transfer = equalize(db, volumes, capacities, areas)
    water = levels(db, volumes)
    evidence = dict(start=start_volumes, volumes=volumes, levels=water,
                    pumps={trial['pump']: pump_evidence}, link=transfer,
                    exchange=pump_evidence['exchange'], trial_id=trial['id'],
                    direction=direction, candidate=candidate['id'])
    assert sum(volumes.values()) - sum(start_volumes.values()) == evidence['exchange']
    if db.has('gate'):
        evidence['gate'] = gate.assess(db, water)
    if db.has('ship'):
        evidence['frame'] = hull.solve(db, water)
    return evidence


def trial_outcome_safe(trial, evidence):
    end = evidence['volumes'][trial['chamber']]
    if not (q(trial['min_volume']) <= end <= q(trial['max_volume'])):
        return False
    frame = evidence.get('frame')
    if frame is not None and not frame['qualified']:
        return False
    gate_evidence = evidence.get('gate')
    if gate_evidence is not None and not gate_evidence['sealed']:
        return False
    return True


def extract_readings(payload, chamber):
    """Collect the synthetic field report as exact Fraction metrics.

    The canonical report is the trial chamber's end-of-beat volume
    (``volume``). Aliases accept a signed external exchange or the pump's
    delivered magnitude; a scalar ``reading``/``report`` is treated as the
    reported chamber volume, and a nested mapping may carry the same keys or
    a per-chamber value (``{'A': '34'}``).
    """
    readings = {}

    def consume(metric, value):
        if value is None:
            return
        readings[metric] = as_fraction(value)

    for key, metric in (('volume', 'volume'), ('end_volume', 'volume'),
                        ('reported_volume', 'volume'), ('final_volume', 'volume'),
                        ('water_volume', 'volume'), ('reading_volume', 'volume'),
                        ('exchange', 'exchange'), ('signed_exchange', 'exchange'),
                        ('signed', 'exchange'), ('reported_exchange', 'exchange'),
                        ('amount', 'magnitude'), ('actual', 'magnitude'),
                        ('flow', 'magnitude'), ('reported_actual', 'magnitude'),
                        ('level', 'level'), ('water_level', 'level')):
        if key in payload:
            consume(metric, payload[key])
    for nested_key in ('reading', 'report', 'observation', 'observed',
                       'measured', 'value'):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            if chamber in nested:
                consume('volume', nested[chamber])
            for key, metric in (('volume', 'volume'), ('end_volume', 'volume'),
                                ('exchange', 'exchange'), ('signed_exchange', 'exchange'),
                                ('amount', 'magnitude'), ('actual', 'magnitude'),
                                ('level', 'level')):
                if key in nested:
                    consume(metric, nested[key])
        elif nested is not None:
            consume('volume', nested)
    require(readings, 'MISSING_READING')
    return readings


def readings_match(readings, evidence, chamber):
    if 'volume' in readings and readings['volume'] != evidence['volumes'][chamber]:
        return False
    if 'exchange' in readings and readings['exchange'] != evidence['exchange']:
        return False
    if 'magnitude' in readings and readings['magnitude'] != abs(evidence['exchange']):
        return False
    if 'level' in readings and readings['level'] != evidence['levels'][chamber]:
        return False
    return True


def adaptive_search(db, trial, index, alive, volumes, left, spec, force_direction=None):
    """Find an adaptive policy that identifies one curve within `left` beats.

    Returns a decision tree, `{'identified': cid}` when already unique, or None
    when no safe branch can be resolved in the remaining quota.
    """
    alive = tuple(alive)
    if len(alive) == 1:
        return {'identified': alive[0], 'beats': 0}
    if left <= 0 or index >= len(spec):
        return None
    directions = [force_direction] if force_direction is not None else spec[index]
    for direction in directions:
        outcomes = {cid: simulate_trial_beat(db, trial, trial_candidate(trial, cid),
                                            direction, volumes)
                    for cid in alive}
        if not all(trial_outcome_safe(trial, outcomes[cid]) for cid in alive):
            continue
        groups, order = {}, []
        for cid in alive:
            key = outcomes[cid]['volumes'][trial['chamber']]
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(cid)
        branches = []
        for key in order:
            group = tuple(groups[key])
            branch_volumes = outcomes[group[0]]['volumes']
            next_tree = adaptive_search(db, trial, index + 1, group, branch_volumes,
                                        left - 1, spec)
            if next_tree is None:
                branches = None
                break
            branches.append({'reading': key, 'candidates': list(group), 'next': next_tree})
        if branches is not None:
            return {'direction': direction, 'position': index + 1, 'branches': branches}
    return None


def tree_cost(tree):
    if tree is None:
        return 10 ** 9
    if 'identified' in tree:
        return 0
    return 1 + max(tree_cost(branch['next']) for branch in tree['branches'])


def fixed_string_enumeration(db, trial):
    """Exhaustively enumerate pre-arranged direction strings from the current state."""
    committed, _, _ = chamber_state(db)
    spec = trial['directions']
    index, left = trial['done'], trial['remaining']
    alive = tuple(trial['alive'])
    positions = list(range(index, min(index + left, len(spec))))
    entries = []
    for length in range(1, len(positions) + 1):
        for sequence in product(*[spec[i] for i in positions[:length]]):
            transcripts, safe = {}, True
            for cid in alive:
                volumes = dict(committed)
                readings = []
                for direction in sequence:
                    evidence = simulate_trial_beat(db, trial, trial_candidate(trial, cid),
                                                    direction, volumes)
                    volumes = evidence['volumes']
                    readings.append(evidence['volumes'][trial['chamber']])
                    if not trial_outcome_safe(trial, evidence):
                        safe = False
                transcripts[cid] = readings
            resolves = len({tuple(values) for values in transcripts.values()}) == len(alive)
            entries.append({'directions': list(sequence), 'length': length, 'safe': safe,
                            'resolves': resolves, 'completes': safe and resolves,
                            'readings': {cid: list(values) for cid, values in transcripts.items()}})
    return entries


def _cn_direction(direction):
    return '进水' if direction == 'fill' else '外排'


def _policy_lines(tree, indent=0):
    pad = '  ' * indent
    if tree is None:
        return []
    if 'identified' in tree:
        return [pad + f'认定曲线 {tree["identified"]}，完成交接']
    lines = [pad + f'第 {tree["position"]} 拍选择{_cn_direction(tree["direction"])}（{tree["direction"]}）：']
    for branch in tree['branches']:
        reading = branch['reading']
        cids = '、'.join(branch['candidates'])
        lines.append(pad + f'  实报拍末水量 {reading} 方 → 保留候选 {cids}')
        lines.extend(_policy_lines(branch['next'], indent + 2))
    return lines


def trial_plan(db, trial):
    """Explainable planning for the next beat and the whole remaining order."""
    committed, _, _ = chamber_state(db)
    spec = trial['directions']
    index, left = trial['done'], trial['remaining']
    alive = tuple(trial['alive'])
    allowed = spec[index] if index < len(spec) else []
    analysis, options = {}, []
    for direction in allowed:
        predictions, safe = {}, True
        for cid in alive:
            evidence = simulate_trial_beat(db, trial, trial_candidate(trial, cid),
                                           direction, committed)
            pump_evidence = evidence['pumps'][trial['pump']]
            end = evidence['volumes'][trial['chamber']]
            safe = safe and trial_outcome_safe(trial, evidence)
            predictions[cid] = {
                'head': pump_evidence['head'], 'requested': pump_evidence['requested'],
                'actual': pump_evidence['actual'], 'exchange': pump_evidence['exchange'],
                'end_volume': end,
                'in_bounds': q(trial['min_volume']) <= end <= q(trial['max_volume']),
                'frame_qualified': None if 'frame' not in evidence else evidence['frame']['qualified'],
                'hull_eligible': None if 'frame' not in evidence else evidence['frame']['eligible']}
        analysis[direction] = {'safe': safe, 'predictions': predictions}
        if safe and len(alive) > 1:
            tree = adaptive_search(db, trial, index, alive, committed, left, spec,
                                   force_direction=direction)
            if tree is not None:
                options.append({'direction': direction, 'tree': tree,
                                'worst_case_beats': tree_cost(tree)})
    options.sort(key=lambda option: (option['worst_case_beats'],
                                     allowed.index(option['direction'])))
    strategy = adaptive_search(db, trial, index, alive, committed, left, spec)
    plan = {'trial_id': trial['id'], 'chamber': trial['chamber'], 'step': trial['done'] + 1,
            'remaining': left, 'alive': list(alive), 'allowed_directions': allowed,
            'bounds': {'min_volume': trial['min_volume'], 'max_volume': trial['max_volume']},
            'directions': analysis, 'strategy': strategy, 'feasible': strategy is not None,
            'recommendation': None, 'alternatives': [],
            'fixed_strings': fixed_string_enumeration(db, trial)}
    if options:
        recommended = options[0]
        lines = [f'建议第 {trial["done"] + 1} 拍{_cn_direction(recommended["direction"])}'
                 f'（{recommended["direction"]}）：该方向对全部 {len(alive)} 条未排除曲线均安全，'
                 f'且最坏 {recommended["worst_case_beats"]} 拍内可认准。']
        for cid in alive:
            prediction = analysis[recommended['direction']]['predictions'][cid]
            lines.append(f'  候选 {cid}：步初扬程 {prediction["head"]}，'
                         f'请求 {prediction["requested"]}、实量 {prediction["actual"]}，'
                         f'拍末 {trial["chamber"]}={prediction["end_volume"]} 方')
        lines.extend(_policy_lines(recommended['tree']))
        recommended['explanation'] = lines
        plan['recommendation'] = recommended
        for option in options[1:]:
            alt_lines = [f'备选首拍{_cn_direction(option["direction"])}'
                         f'（{option["direction"]}）：最坏 {option["worst_case_beats"]} 拍可完成。']
            alt_lines.extend(_policy_lines(option['tree']))
            option['explanation'] = alt_lines
            plan['alternatives'].append(option)
    return plan


def trial_open(db, p):
    db.get('outside')
    trial_id = identifier(p.get('trial_id') or p.get('order_id') or p.get('id')
                          or p.get('trial') or 'trial')
    require(not db.has('trial', trial_id), 'DUPLICATE_TRIAL')
    require(not db.has('job', trial_id), 'DUPLICATE_TRIAL')
    pump_name = identifier(p.get('pump') or p.get('pump_id') or p.get('pump_name'))
    pump = db.get('pump', pump_name)
    chamber = pump['chamber']
    db.stopped()
    require(not db.has('active') or db.job()['status'] == 'completed', 'JOB_ACTIVE')
    require(trial_active(db) is None, 'TRIAL_ACTIVE')
    raw_candidates = p.get('candidates', p.get('curves'))
    require(isinstance(raw_candidates, list) and
            TRIAL_MIN_CANDIDATES <= len(raw_candidates) <= TRIAL_MAX_CANDIDATES, 'TRIAL_CANDIDATES')
    candidates, seen = [], set()
    for index, raw in enumerate(raw_candidates, 1):
        if isinstance(raw, dict):
            cid = raw.get('id') or raw.get('name') or raw.get('label') or f'c{index}'
            raw_curve = raw.get('curve')
        else:
            cid, raw_curve = f'c{index}', raw
        cid = identifier(cid)
        require(cid not in seen, 'DUPLICATE_CANDIDATE')
        seen.add(cid)
        candidates.append({'id': cid, 'curve': validate_curve(raw_curve)})
    steps = integer(p.get('steps', 3), 1)
    require(steps <= TRIAL_MAX_STEPS, 'TRIAL_STEPS')
    spec = parse_directions(p.get('directions'), steps)
    chamber_item = db.get('chamber', chamber)
    lower_raw = p.get('min_volume', p.get('min', p.get('low', p.get('volume_min',
                             p.get('lower', '0')))))
    upper_default = str(q(chamber_item['capacity']))
    upper_raw = p.get('max_volume', p.get('max', p.get('high', p.get('volume_max',
                              p.get('upper', upper_default)))))
    lower, upper = q(lower_raw, 0), q(upper_raw, 0)
    require(lower <= upper, 'TRIAL_LIMITS')
    trial = {'id': trial_id, 'pump': pump_name, 'chamber': chamber,
             'candidates': candidates, 'steps': steps, 'directions': spec,
             'min_volume': str(lower), 'max_volume': str(upper),
             'done': 0, 'remaining': steps, 'status': 'open',
             'alive': [candidate['id'] for candidate in candidates], 'chosen': None}
    db.put('trial', trial_id, trial)
    # Mirror the order into entity_job so trial beat accounts share water_steps
    # (whose foreign key points at entity_job) and the audit beat ledger is uniform.
    db.put('job', trial_id, {'id': trial_id, 'kind': 'trial', 'trial': trial_id,
                             'status': 'open', 'done': 0, 'remaining': steps,
                             'pump': pump_name, 'alive': trial['alive']})
    advice = trial_plan(db, trial)
    return {'trial': trial, 'advice': advice}


def trial_report(db, p):
    trial_id = identifier(p.get('trial_id') or p.get('order_id') or p.get('id')
                          or p.get('trial'))
    trial = db.get('trial', trial_id)
    require(trial.get('status') == 'open', 'TRIAL_CLOSED', trial)
    step = integer(p['step'], 1)
    require(step == trial['done'] + 1, 'STEP_SEQUENCE', {'trial': trial['id'], 'done': trial['done']})
    require(step <= trial['steps'], 'TRIAL_QUOTA', trial)
    direction = identifier(p['direction'])
    require(direction in TRIAL_DIRECTIONS, 'PUMP_DIRECTION')
    allowed = trial['directions'][step - 1]
    require(direction in allowed, 'TRIAL_DIRECTION',
            {'step': step, 'allowed': allowed, 'requested': direction})
    readings = extract_readings(p, trial['chamber'])
    seal(db)
    committed, _, _ = chamber_state(db)
    # The crew may only arrange a beat that is safe for every still-possible
    # curve and whose every possible reading leaves an identifying policy inside
    # the remaining quota. The check is independent of the reported value.
    legal_tree = adaptive_search(db, trial, trial['done'], tuple(trial['alive']),
                                committed, trial['remaining'], trial['directions'],
                                force_direction=direction)
    require(legal_tree is not None, 'TRIAL_PLAN_UNRESOLVABLE',
            {'trial_id': trial_id, 'step': step, 'direction': direction,
             'alive': list(trial['alive']), 'remaining': trial['remaining']})
    outcomes = {}
    for cid in trial['alive']:
        candidate = trial_candidate(trial, cid)
        outcomes[cid] = simulate_trial_beat(db, trial, candidate, direction)
    matches = [cid for cid in trial['alive']
               if readings_match(readings, outcomes[cid], trial['chamber'])]
    if not matches:
        predictions = {cid: {'head': str(outcomes[cid]['pumps'][trial['pump']]['head']),
                             'requested': str(outcomes[cid]['pumps'][trial['pump']]['requested']),
                             'actual': str(outcomes[cid]['pumps'][trial['pump']]['actual']),
                             'exchange': str(outcomes[cid]['exchange']),
                             'end_volume': str(outcomes[cid]['volumes'][trial['chamber']]),
                             'level': str(outcomes[cid]['levels'][trial['chamber']])}
                       for cid in trial['alive']}
        raise Reject('TRIAL_READING_NO_MATCH',
                     {'trial_id': trial_id, 'step': step, 'direction': direction,
                      'reported': {key: str(value) for key, value in readings.items()},
                      'candidates': predictions, 'trial': dict(trial)})
    evidence = outcomes[matches[0]]
    evidence.update(trial_id=trial_id, trial_step=step, direction=direction,
                    reported={key: str(value) for key, value in readings.items()},
                    matches=list(matches), candidates_before=list(trial['alive']))
    require(trial_outcome_safe(trial, evidence), 'TRIAL_LIMITS',
            {'trial': trial, 'volumes': evidence['volumes'], 'frame': evidence.get('frame')})
    # Commit the booked beat exactly like an ordinary water tick.
    for name, volume in evidence['volumes'].items():
        chamber = db.get('chamber', name)
        chamber['volume'] = volume
        db.put('chamber', name, chamber)
    if 'frame' in evidence:
        hull.save(db, evidence['frame'])
    if 'gate' in evidence:
        evidence['gate'] = gate.assess(db)
        db.put('gate_evidence', '', evidence['gate'])
    trial['done'] = step
    trial['remaining'] = trial['steps'] - step
    trial['alive'] = list(matches)
    chosen = matches[0] if len(matches) == 1 else None
    if chosen is not None:
        trial['status'] = 'completed'
        trial['chosen'] = chosen
        trial['handoff_step'] = step
        pump = db.get('pump', trial['pump'])
        pump['curve'] = trial_candidate(trial, chosen)['curve']
        db.put('pump', trial['pump'], pump)
    db.put('trial', trial_id, trial)
    job_row = db.get('job', trial_id)
    job_row.update(status=trial['status'], done=step, remaining=trial['remaining'],
                   alive=list(matches), chosen=chosen)
    db.put('job', trial_id, job_row)
    db.record_tick(trial_id, step, evidence)
    return {'trial': trial, 'water': evidence, 'matches': list(matches), 'chosen': chosen}


def trial_status(db):
    trials = db.all('trial')
    active = trial_active(db)
    result = {'trials': trials, 'active_id': active['id'] if active is not None else None}
    if active is not None:
        result['plan'] = trial_plan(db, active)
    return result


def trial_advise(db, p):
    trial_id = p.get('trial_id') or p.get('order_id') or p.get('id')
    if trial_id:
        trial = db.get('trial', identifier(trial_id))
    else:
        trial = trial_active(db)
        require(trial is not None, 'NO_ACTIVE_TRIAL')
    return {'trial': trial, 'plan': trial_plan(db, trial)}


def trial_entry(db, p):
    """Dispatch the ``basin trial`` entry by payload shape.

    An order-opening payload carries candidate curves; a beat report carries
    ``step`` plus a direction/reading. This lets the short action name serve
    both sides of the workflow while ``trial_open``/``trial_report`` remain the
    explicit entry points.
    """
    if isinstance(p, dict) and ('step' in p or 'reading' in p or 'reported' in p):
        return trial_report(db, p)
    return trial_open(db, p)


# Short module-level aliases for callers that name the workflow after its beats.
trial = trial_open
trial_tick = trial_report
observe_trial = trial_report
trial_query = trial_status
