from .model import fields, identifier, integer, q, require

SEATED = 'seated'
LOCKED = 'float_locked'
OPEN = 'removed'
UNKNOWN = 'unknown'


def configure(db, p):
    require(not db.has('gate'), 'ALREADY_CONFIGURED')
    require(db.has('chamber'), 'NO_CHAMBERS')
    require(not db.has('active'), 'JOB_EXISTS')
    gate = fields(p, 'mass area sill depth clearance tilt open_head seal_head margin', ('mass', 'area', 'depth'))
    gate.update(position=SEATED, generation=0)
    for side in ('left', 'right'):
        tank = fields(p[side], 'capacity volume')
        require(tank['volume'] <= tank['capacity'], 'BALLAST_CAPACITY')
        db.put('ballast', side, tank)
    db.put('gate', '', gate)
    evidence = assess(db)
    require(evidence['sealed'], 'SEAL_LIMIT', evidence)
    db.put('gate_evidence', '', evidence)
    return evidence


def assess(db, levels=None):
    from .basin import levels as current_levels

    g = db.get('gate')
    levels = current_levels(db) if levels is None else levels
    left, right = (q(db.get('ballast', side)['volume']) for side in ('left', 'right'))
    area, mass, sill, depth = (q(g[key]) for key in ('area', 'mass', 'sill', 'depth'))
    dl, dr = (mass + 2 * left) / area, (mass + 2 * right) / area
    head = abs(levels['A'] - levels['outside'])
    clearance = min(levels['A'], levels['outside']) - sill - max(dl, dr)
    margin = mass + left + right - area * min(depth, max(0, max(levels['A'], levels['outside']) - sill))
    physical = 0 < dl <= depth and 0 < dr <= depth
    balanced = abs(dl - dr) <= q(g['tilt'])
    reasons = []
    for condition, reason in ((physical, 'IMMERSION'), (balanced, 'GATE_TILT'),
                              (head <= q(g['open_head']), 'OPEN_HEAD'),
                              (clearance >= q(g['clearance']), 'FLOAT_CLEARANCE')):
        if not condition:
            reasons.append(reason)
    return {**g, 'left': left, 'right': right, 'DL': dl, 'DR': dr, 'D': (dl + dr) / 2,
            'difference': dl - dr, 'physical_float': physical, 'float_ok': physical and balanced,
            'head': head, 'net_clearance': clearance, 'seat_margin': margin,
            'sealed': head <= q(g['seal_head']) and margin >= q(g['margin']),
            'float_blockers': reasons, 'released': g['position'] == OPEN,
            'frame_version': db.get('frame').get('version') if db.has('frame') else None}


def set_ballast(db, p):
    tanks = {side: db.get('ballast', side) for side in ('left', 'right')}
    for side, tank in tanks.items():
        volume = q(p[side], 0)
        require(volume <= q(tank['capacity']), 'BALLAST_CAPACITY')
        tank['volume'] = volume
    for side, tank in tanks.items():
        db.put('ballast', side, tank)


def ballast(db, p):
    db.stopped()
    require(db.get('gate')['position'] != UNKNOWN, 'GATE_UNKNOWN')
    set_ballast(db, p)
    evidence = assess(db)
    if evidence['position'] in (LOCKED, OPEN):
        require(not evidence['float_blockers'], evidence['float_blockers'][0] if evidence['float_blockers'] else '', evidence)
    db.put('gate_evidence', '', evidence)
    return evidence


def move(db, p):
    from .hull import release
    from .basin import installed_plate

    db.stopped()
    require(installed_plate(db) is None, 'PLATE_LOCKED', {'action': 'gate move'})
    g = db.get('gate')
    target = p['target']
    require((g['position'], target) in {(SEATED, LOCKED), (LOCKED, OPEN), (OPEN, LOCKED), (LOCKED, SEATED)},
            'GATE_TRANSITION')
    before = assess(db)
    if before['float_blockers']:
        require(False, before['float_blockers'][0], before)
    if target == OPEN and db.has('ship'):
        qualification = release(db)
        require(qualification['eligible'], 'HULL_NOT_CLEAR', qualification)
    if target == SEATED:
        set_ballast(db, p)
        evidence = assess(db)
        require(evidence['sealed'], 'SEAL_LIMIT', evidence)
    g['position'] = target
    db.put('gate', '', g)
    evidence = assess(db)
    evidence['before'] = before
    db.put('gate_evidence', '', evidence)
    return evidence


def fault(db, p):
    from .basin import hold

    g = db.get('gate')
    require(integer(p['generation']) == g['generation'], 'GATE_GENERATION')
    g.update(position=UNKNOWN, generation=g['generation'] + 1)
    db.put('gate', '', g)
    if db.has('active') and db.job()['status'] != 'completed':
        hold(db, 'GATE_FAULT')
    evidence = assess(db)
    evidence['fault'] = p.get('reason', 'GATE_FAULT')
    db.put('gate_evidence', '', evidence)
    return evidence


def restore(db, p):
    db.stopped()
    g = db.get('gate')
    require(integer(p['generation']) == g['generation'], 'GATE_GENERATION')
    require(g['position'] == UNKNOWN and p['seated'] is True, 'RESTORE_EVIDENCE')
    identity = identifier(p['evidence_id'])
    require(not db.has('inspection', identity), 'EVIDENCE_REUSED')
    evidence = assess(db)
    require(evidence['sealed'], 'SEAL_LIMIT', evidence)
    db.put('inspection', identity, p)
    g['position'] = SEATED
    db.put('gate', '', g)
    evidence = assess(db)
    evidence['inspection'] = identity
    db.put('gate_evidence', '', evidence)
    return evidence
