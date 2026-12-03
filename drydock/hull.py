from .model import fields, identifier, integer, q, require


def register(db, p):
    require(not db.has('ship'), 'ALREADY_CONFIGURED')
    db.stopped()
    require(not db.has('active'), 'JOB_EXISTS')
    ship = fields(p, 'weight buoyancy eccentricity clearance', ('weight', 'buoyancy', 'clearance'))
    ship['joint'] = db.has('chamber')
    require(2 <= len(p['blocks']) <= 8, 'BLOCK_COUNT')
    db.put('ship', '', ship)
    for item in p['blocks']:
        name = identifier(item['id'])
        require(not db.has('block', name), 'DUPLICATE_BLOCK')
        geometry = fields(item, 'top offset x stiffness', ('stiffness',), ('offset', 'x'))
        db.put('block', name, geometry)
        db.put('rating', name, {'limit': q(item['rating'], 0), 'version': 1})
    db.put('rating_version', '', {'version': 1})
    if ship['joint']:
        frame = solve(db)
        require(frame['qualified'], frame['reason'], frame)
        save(db, frame)
        return frame
    return ship


def solve(db, levels=None):
    ship = db.get('ship')
    if levels is None:
        if ship['joint']:
            from .basin import levels as basin_levels
            levels = basin_levels(db)
        else:
            levels = {key: q(value) for key, value in db.get('sample').items()}
    water = min(levels['A'], levels['B'])
    c, weight = q(ship['buoyancy']), q(ship['weight'])
    blocks = db.all('block')
    tops = {name: q(item['top']) - q(item['offset']) for name, item in blocks.items()}
    terms = [(water, c)] + [(tops[name], q(item['stiffness'])) for name, item in blocks.items()]
    breaks = sorted({height for height, _ in terms}, reverse=True)
    slope = intercept = 0
    for index, upper in enumerate(breaks):
        for height, coefficient in terms:
            if height == upper:
                slope += coefficient
                intercept += coefficient * height
        z = (intercept - weight) / slope
        if z <= upper and (index == len(breaks) - 1 or z >= breaks[index + 1]):
            break
    buoyancy = c * max(0, water - z)
    reactions = {}
    moment = 0
    for name, item in blocks.items():
        contact_height = tops[name]
        load = q(item['stiffness']) * max(0, contact_height - z)
        rating = db.get('rating', name)
        moment += load * q(item['x'])
        reactions[name] = {'load': load, 'height': contact_height, 'rating': rating,
                           'contact': 'bearing' if load else 'tangent' if z == contact_height else 'clear',
                           'overloaded': load > q(rating['limit'])}
    support = sum(item['load'] for item in reactions.values())
    assert buoyancy + support == weight
    eccentricity = abs(moment) / support if support else None
    reasons = []
    if any(item['overloaded'] for item in reactions.values()):
        reasons.append('BLOCK_OVERLOAD')
    if support and eccentricity > q(ship['eccentricity']):
        reasons.append('ECCENTRICITY')
    gap = min(z - top for top in tops.values())
    return dict(h=water, z=z, buoyancy=buoyancy, support=support, weight=weight,
                eccentricity=eccentricity, gap=gap, reactions=reactions, qualified=not reasons,
                reasons=reasons, reason=reasons[0] if reasons else 'OK',
                regime='floating' if not support else 'mixed' if buoyancy else 'landed',
                rating_version=db.get('rating_version')['version'],
                eligible=not reasons and not support and gap >= q(ship['clearance']))


def save(db, frame):
    frame['version'] = db.version + 1
    db.put('frame', '', frame)


def sample(db, p):
    require(not db.get('ship')['joint'], 'JOINT_WATER_ONLY')
    water = fields(p, 'A B')
    frame = solve(db, water)
    require(frame['qualified'], frame['reason'], frame)
    db.put('sample', '', water)
    save(db, frame)
    return frame


def rate(db, p):
    db.get('ship')
    db.stopped()
    version = db.get('rating_version')['version']
    require(integer(p['rating_version']) == version, 'RATING_VERSION')
    require(p['ratings'], 'EMPTY_RATINGS')
    for name, limit in p['ratings'].items():
        db.get('rating', name)
        db.put('rating', name, {'limit': q(limit, 0), 'version': version + 1})
    db.put('rating_version', '', {'version': version + 1})
    frame = solve(db) if db.has('frame') else None
    if frame is not None:
        require(frame['qualified'], frame['reason'], frame)
        save(db, frame)
    return {'rating_version': version + 1, 'frame': frame}


def certify(db):
    frame = db.get('frame')
    passed = frame['qualified'] and frame['regime'] == 'landed'
    return {'eligible': passed, 'reason': 'OK' if passed else 'NOT_LANDED', 'frame': frame}


def release(db):
    frame = db.get('frame')
    return {'eligible': frame['eligible'], 'gap': frame['gap'], 'frame_version': frame['version'],
            'reason': 'OK' if frame['eligible'] else 'HULL_NOT_CLEAR'}
