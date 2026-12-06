from fractions import Fraction

from .model import Reject, fields, identifier, integer, q, require

SEATED = 'seated'
LOCKED = 'float_locked'
OPEN = 'removed'
UNKNOWN = 'unknown'

ORDER_KIND = 'transfer_order'
ORDER_OPEN = 'open'
ORDER_COMPLETED = 'completed'
SIDES = ('left', 'right')
NODES = ('A', 'outside')
DIRECTIONS = ('in', 'out')
MAX_ORDER_LEGS = 8
POLICY_MIN_OUTSIDE = 'minimize_outside'
POLICY_KEEP_A = 'preserve_A_stock'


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


def evaluate(g, levels, left, right):
    """Pure gate assessment for hypothetical water levels and ballast volumes."""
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
            'float_blockers': reasons, 'released': g['position'] == OPEN}


def assess(db, levels=None):
    from .basin import levels as current_levels

    g = db.get('gate')
    levels = current_levels(db) if levels is None else levels
    left, right = (q(db.get('ballast', side)['volume']) for side in ('left', 'right'))
    evidence = evaluate(g, levels, left, right)
    evidence['frame_version'] = db.get('frame').get('version') if db.has('frame') else None
    return evidence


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
    active = open_order(db)
    if active is not None:
        require(False, 'ORDER_ACTIVE', {'order_id': active['id']})
    set_ballast(db, p)
    evidence = assess(db)
    if evidence['position'] in (LOCKED, OPEN):
        require(not evidence['float_blockers'], evidence['float_blockers'][0] if evidence['float_blockers'] else '', evidence)
    db.put('gate_evidence', '', evidence)
    return evidence


def move(db, p):
    from .hull import release

    db.stopped()
    g = db.get('gate')
    active = open_order(db)
    if active is not None:
        require(False, 'ORDER_ACTIVE', {'order_id': active['id']})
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


# ---------------------------------------------------------------------------
# 倒水单 (directed ballast-transfer order)
#
# A ticket fixes: the left/right targets, the directed pipes each side may use
# (a pipe is (side, node, direction) with node A chamber or the fixed outside
# level and direction in = node -> tank / out = tank -> node), the fixed amount
# of every reported leg, the total number of legs (<= 8) and the gross amount
# that may cross the outside end in either direction (the two directions share
# one quota and never offset). Opening only validates and recommends a complete
# legal routing; no water moves until a `gate pour` leg is actually reported.
# ---------------------------------------------------------------------------

def Q(value):
    return value if isinstance(value, Fraction) else q(value)


def open_order(db):
    """The single unsettled order of the scene, if any."""
    for order in db.all(ORDER_KIND).values():
        if order.get('status') == ORDER_OPEN:
            return order
    return None


def orders(db):
    return {'orders': db.all(ORDER_KIND)}


def _first(payload, names):
    for name in names:
        if name in payload and payload[name] is not None:
            return payload[name]
    return None


def _parse_targets(p, current):
    raw = _first(p, ('targets', 'target'))
    if isinstance(raw, dict):
        left = raw.get('left', p.get('left'))
        right = raw.get('right', p.get('right'))
    else:
        left, right = p.get('left'), p.get('right')
    require(left is not None and right is not None, 'ORDER_TARGET_REQUIRED')
    targets = {'left': Q(left), 'right': Q(right)}
    for side in SIDES:
        require(targets[side] >= 0, 'NUMBER_RANGE')
    return targets


def _parse_routes(p, targets, start):
    raw = _first(p, ('routes', 'pipes', 'connections'))
    require(isinstance(raw, list) or isinstance(raw, dict), 'ORDER_ROUTE_INVALID')
    parsed = []

    def add(side, node, direction):
        side = identifier(str(side))
        require(side in SIDES, 'ORDER_ROUTE_INVALID', {'side': side})
        node = identifier(str(node))
        require(node in NODES, 'ORDER_ROUTE_INVALID', {'node': node})
        if direction is None:
            delta = targets[side] - start[side]
            require(delta != 0, 'ORDER_ROUTE_INVALID', {'side': side})
            direction = 'in' if delta > 0 else 'out'
        direction = identifier(str(direction))
        require(direction in DIRECTIONS, 'ORDER_ROUTE_INVALID', {'direction': direction})
        choice = (side, node, direction)
        if choice not in parsed:
            parsed.append(choice)

    def add_edge(item):
        # Directed edge forms: {'from': side/node, 'to': side/node} or
        # {'source': ..., 'destination': ...}.
        source = item.get('from', item.get('source'))
        destination = item.get('to', item.get('destination'))
        endpoints = [str(source), str(destination)]
        side = next((e for e in endpoints if e in SIDES), None)
        node = next((e for e in endpoints if e in NODES), None)
        require(side is not None and node is not None and source is not None
                and destination is not None, 'ORDER_ROUTE_INVALID', {'route': item})
        if str(source) == node and str(destination) == side:
            direction = 'in'      # node -> ballast tank
        elif str(source) == side and str(destination) == node:
            direction = 'out'     # ballast tank -> node
        else:
            require(False, 'ORDER_ROUTE_INVALID', {'route': item})
        add(side, node, direction)

    if isinstance(raw, dict):
        for side, nodes in raw.items():
            require(side in SIDES and isinstance(nodes, list), 'ORDER_ROUTE_INVALID')
            for node in nodes:
                add(side, node, None)
    else:
        for item in raw:
            if isinstance(item, dict):
                if 'side' in item or 'node' in item or 'chamber' in item or 'endpoint' in item:
                    add(item.get('side'),
                        item.get('node') or item.get('chamber') or item.get('endpoint')
                        or item.get('target_node'),
                        item.get('direction') or item.get('dir'))
                else:
                    add_edge(item)
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                add(item[0], item[1], None)
            else:
                require(False, 'ORDER_ROUTE_INVALID')
    require(parsed, 'ORDER_ROUTE_INVALID')
    return parsed


def order_context(order, gate, chamber_a, outside_level):
    """Build the Fraction-based search context from a stored/parsed order."""
    return {
        'targets': {side: Q(order['targets'][side]) for side in SIDES},
        'amount': Q(order['amount']),
        'quota': Q(order['outside_quota']),
        'max_steps': integer(order['max_steps'], 1),
        'routes': {tuple(r) if isinstance(r, (list, tuple)) else
                   (r['side'], r['node'], r['direction']) for r in order['routes']},
        'tank_caps': {side: Q(order['tank_capacity'][side]) for side in SIDES},
        'A_cap': Q(chamber_a['capacity']),
        'A_area': Q(chamber_a['area']),
        'outside_level': Q(outside_level),
        'gate': gate,
    }


def check_leg(ctx, state, choice):
    """Purely simulate one fixed-amount leg.

    state = (A volume, left volume, right volume, outside-used gross, legs used).
    Returns (new_state, proof, None) or (None, None, reason).
    """
    A, left, right, used_out, used_steps = state
    side, node, direction = choice
    amount = ctx['amount']
    targets, routes = ctx['targets'], ctx['routes']
    if choice not in routes:
        return None, None, 'ORDER_ROUTE_INVALID'
    cur = left if side == 'left' else right
    target = targets[side]
    if direction == 'in':
        if cur + amount > target:
            return None, None, 'ORDER_TARGET_STEP'
        new_tank = cur + amount
        if new_tank > ctx['tank_caps'][side]:
            return None, None, 'BALLAST_CAPACITY'
        if node == 'A':
            if A < amount:
                return None, None, 'STOCK_LIMIT'
            new_A = A - amount
        else:
            if used_out + amount > ctx['quota']:
                return None, None, 'OUTSIDE_QUOTA_EXCEEDED'
            new_A = A
            used_out += amount
    else:
        if cur - amount < target:
            return None, None, 'ORDER_TARGET_STEP'
        new_tank = cur - amount
        if new_tank < 0 or new_tank > ctx['tank_caps'][side]:
            return None, None, 'BALLAST_CAPACITY'
        if node == 'A':
            if A + amount > ctx['A_cap']:
                return None, None, 'WAREHOUSE_FULL'
            new_A = A + amount
        else:
            if used_out + amount > ctx['quota']:
                return None, None, 'OUTSIDE_QUOTA_EXCEEDED'
            new_A = A
            used_out += amount
    if used_steps + 1 > ctx['max_steps']:
        return None, None, 'ORDER_STEP_LIMIT'
    new_left = new_tank if side == 'left' else left
    new_right = new_tank if side == 'right' else right
    levels = {'A': new_A / ctx['A_area'], 'outside': ctx['outside_level']}
    proof = evaluate(ctx['gate'], levels, new_left, new_right)
    if not proof['sealed']:
        return None, proof, 'SEAL_LIMIT'
    return (new_A, new_left, new_right, used_out, used_steps + 1), proof, None


def _step_record(choice, amount, new_state, proof, index):
    A, left, right, _, _ = new_state
    return {'index': index, 'side': choice[0], 'node': choice[1], 'direction': choice[2],
            'amount': str(amount), 'after': {'A': str(A), 'left': str(left), 'right': str(right)},
            'head': str(proof['head']), 'seat_margin': str(proof['seat_margin'])}


def search_plans(ctx, start, limit=128):
    """Enumerate every complete legal leg sequence from ``start``.

    Every leg is one declared directed pipe carrying the fixed amount toward the
    side target; each intermediate end state must pass inventory, free capacity
    and seated-seal checks, and the gross outside quota / leg cap are enforced.
    """
    plans = []

    def dfs(state, path):
        if len(plans) >= limit:
            return
        A, left, right, used_out, used_steps = state
        if left == ctx['targets']['left'] and right == ctx['targets']['right']:
            plans.append(path)
            return
        if used_steps >= ctx['max_steps']:
            return
        for side in SIDES:
            cur = left if side == 'left' else right
            target = ctx['targets'][side]
            if cur == target:
                continue
            wanted = 'in' if target > cur else 'out'
            choices = [c for c in sorted(ctx['routes']) if c[0] == side and c[2] == wanted]
            for choice in choices:
                new_state, proof, reason = check_leg(ctx, state, choice)
                if new_state is None:
                    continue
                step = _step_record(choice, ctx['amount'], new_state, proof, len(path) + 1)
                dfs(new_state, path + [step])

    dfs(start, [])
    return plans


def plan_metrics(plan, start_A):
    outside_used = sum((Q(step['amount']) for step in plan if step['node'] == 'outside'), Fraction(0))
    a_series = [Q(start_A)] + [Q(step['after']['A']) for step in plan]
    return {'legs': len(plan), 'outside_used': str(outside_used),
            'A_start': str(Q(start_A)), 'A_after_first': str(a_series[1]) if plan else str(Q(start_A)),
            'A_min': str(min(a_series)), 'A_final': str(a_series[-1])}


def choose_plan(plans, start_A, policy=POLICY_MIN_OUTSIDE):
    ranked = []
    for plan in plans:
        metrics = plan_metrics(plan, start_A)
        ou, amin = Q(metrics['outside_used']), Q(metrics['A_min'])
        if policy == POLICY_KEEP_A:
            key = (-amin, ou, metrics['legs'])
        else:
            key = (ou, -amin, metrics['legs'])
        ranked.append((key, plan, metrics))
    ranked.sort(key=lambda item: item[0])
    return ranked


def _tradeoff(policy, plan, metrics):
    first = plan[0] if plan else None
    if policy == POLICY_KEEP_A:
        lead = '默认取舍：先保住 A 仓现有库存——首笔不经 A 仓取水时 A 仓保持原量'
    else:
        lead = '默认取舍：少动用外水——优先走 A 仓互转，外水端额度尽量不动'
    if first is None:
        return lead + '；两侧目标开单时已达成，无需倒水量。'
    node_cn = 'A 仓' if first['node'] == 'A' else '外水'
    if first['direction'] == 'in':
        action = f"首笔从{node_cn}给左仓加水 {first['amount']} m³"
    else:
        action = f"首笔让右仓向{node_cn}卸水 {first['amount']} m³"
    return (f'{lead}；推荐过账顺序：{action}，首笔后 A 仓 {metrics["A_after_first"]} m³，'
            f'全程外水端收付 {metrics["outside_used"]} m³，结单时 A 仓 {metrics["A_final"]} m³。')


def order_reachability(db, volumes):
    """Dynamic completion check used by basin ticks/resume after physical checks.

    ``volumes`` are the candidate chamber volumes after pump and link steps.
    Returns a reachability evidence dict, or None when no order is open.
    Raises Reject('ORDER_UNREACHABLE') when no legal continuation exists.
    """
    order = open_order(db)
    if order is None:
        return None
    chamber_a = db.get('chamber', 'A')
    outside_level = db.get('outside')['level']
    ctx = order_context(order, db.get('gate'), chamber_a, outside_level)
    start = (Q(volumes['A']), Q(db.get('ballast', 'left')['volume']),
             Q(db.get('ballast', 'right')['volume']),
             Q(order['outside_used']), integer(order['steps_used'], 0))
    plans = search_plans(ctx, start)
    if not plans:
        raise Reject('ORDER_UNREACHABLE', {
            'reason': 'ORDER_UNREACHABLE',
            'order_id': order['id'],
            'candidate_volumes': {name: str(Q(value)) for name, value in volumes.items()},
            'order': {'id': order['id'], 'targets': order['targets'], 'amount': order['amount'],
                      'max_steps': order['max_steps'], 'steps_used': order['steps_used'],
                      'outside_quota': order['outside_quota'], 'outside_used': order['outside_used'],
                      'routes': order['routes']},
        })
    policy = order.get('policy', POLICY_MIN_OUTSIDE)
    ranked = choose_plan(plans, start[0], policy)
    _, chosen, metrics = ranked[0]
    return {'order_id': order['id'], 'reachable': True, 'plans': len(plans),
            'policy': policy, 'recommended': {'legs': chosen, 'metrics': metrics}}


def order(db, p):
    """Open (受理) a transfer ticket: validate routing and recommend a plan, move nothing."""
    db.stopped()
    g = db.get('gate')
    require(g['position'] == SEATED,
            'GATE_UNKNOWN' if g['position'] == UNKNOWN else 'GATE_NOT_SEATED', assess(db))
    evidence = assess(db)
    require(evidence['sealed'], 'SEAL_LIMIT', evidence)
    active = open_order(db)
    if active is not None:
        require(False, 'ORDER_ACTIVE', {'order_id': active['id']})

    order_id = identifier(_first(p, ('order_id', 'id', 'ticket_id')))
    require(not db.has(ORDER_KIND, order_id), 'DUPLICATE_ORDER')

    start = {'left': Q(db.get('ballast', 'left')['volume']),
             'right': Q(db.get('ballast', 'right')['volume'])}
    targets = _parse_targets(p, start)
    for side in SIDES:
        capacity = Q(db.get('ballast', side)['capacity'])
        require(targets[side] <= capacity, 'BALLAST_CAPACITY')

    amount = Q(_first(p, ('amount', 'step_amount', 'step', 'leg_amount',
                          'unit_amount', 'per_leg', 'leg_volume', 'unit')))
    require(amount > 0, 'NUMBER_RANGE')
    max_steps = integer(_first(p, ('max_steps', 'max_legs', 'max_count', 'steps',
                                  'max_operations', 'legs_limit')), 1)
    require(1 <= max_steps <= MAX_ORDER_LEGS, 'ORDER_STEP_LIMIT', {'max_steps': max_steps})
    quota = Q(_first(p, ('outside_quota', 'outside_limit', 'outside_total', 'quota',
                         'outside', 'outside_capacity', 'external_quota')) or '0')
    require(quota >= 0, 'NUMBER_RANGE')

    routes = _parse_routes(p, targets, start)

    required_legs = 0
    for side in SIDES:
        delta = targets[side] - start[side]
        if delta == 0:
            continue
        quotient = abs(delta) / amount
        require(quotient.denominator == 1 and quotient >= 1, 'ORDER_STEP_DIVISIBILITY',
                {'side': side, 'delta': str(delta), 'amount': str(amount)})
        required_legs += int(quotient)
        wanted = 'in' if delta > 0 else 'out'
        require(any(r[0] == side and r[2] == wanted for r in routes), 'ORDER_ROUTE_INVALID',
                {'side': side, 'needed_direction': wanted})
    require(required_legs <= max_steps, 'ORDER_STEP_LIMIT',
            {'required_legs': required_legs, 'max_steps': max_steps})

    chamber_a = db.get('chamber', 'A')
    outside_level = db.get('outside')['level']
    policy = _first(p, ('policy', 'prefer', 'strategy')) or POLICY_MIN_OUTSIDE
    policy = {'min_outside': POLICY_MIN_OUTSIDE, 'minimize_outside': POLICY_MIN_OUTSIDE,
              'outside': POLICY_MIN_OUTSIDE, 'keep_a': POLICY_KEEP_A,
              'preserve_a': POLICY_KEEP_A, 'preserve_A_stock': POLICY_KEEP_A}.get(str(policy), policy)
    require(policy in (POLICY_MIN_OUTSIDE, POLICY_KEEP_A), 'ORDER_POLICY_INVALID', {'policy': policy})

    order_doc = {
        'id': order_id,
        'status': ORDER_OPEN,
        'targets': {side: str(targets[side]) for side in SIDES},
        'start': {side: str(start[side]) for side in SIDES},
        'amount': str(amount),
        'max_steps': max_steps,
        'outside_quota': str(quota),
        'routes': [{'side': side, 'node': node, 'direction': direction}
                   for side, node, direction in sorted(routes)],
        'tank_capacity': {side: db.get('ballast', side)['capacity'] for side in SIDES},
        'policy': policy,
        'legs': [],
        'outside_used': '0',
        'steps_used': 0,
    }
    ctx = order_context(order_doc, g, chamber_a, outside_level)
    start_state = (Q(chamber_a['volume']), start['left'], start['right'], Fraction(0), 0)
    plans = search_plans(ctx, start_state)
    require(plans, 'ORDER_UNREACHABLE', {'order_id': order_id, 'state': {
        'A': chamber_a['volume'], 'left': str(start['left']), 'right': str(start['right']),
        'outside_level': outside_level}})

    ranked = choose_plan(plans, start_state[0], policy)
    chosen_key, chosen_plan, chosen_metrics = ranked[0]
    alt_policy = POLICY_KEEP_A if policy == POLICY_MIN_OUTSIDE else POLICY_MIN_OUTSIDE
    _, alt_plan, alt_metrics = choose_plan(plans, start_state[0], alt_policy)[0]

    signature = lambda plan: tuple((s['side'], s['node'], s['direction']) for s in plan)
    chosen_sig, alt_sig = signature(chosen_plan), signature(alt_plan)
    plan_docs = []
    seen = set()
    for _, plan, metrics in choose_plan(plans, start_state[0], POLICY_MIN_OUTSIDE):
        sig = signature(plan)
        if sig in seen:
            continue
        seen.add(sig)
        tags = []
        if sig == chosen_sig:
            tags.append('recommended')
        if sig == alt_sig:
            tags.append('preserve_A_stock')
        plan_docs.append({'legs': plan, 'metrics': metrics, 'tags': tags})

    order_doc['recommendation'] = {
        'policy': policy,
        'criterion': 'minimize_gross_outside_usage' if policy == POLICY_MIN_OUTSIDE
        else 'maximize_minimum_A_stock',
        'tradeoff': _tradeoff(policy, chosen_plan, chosen_metrics),
        'legs': chosen_plan,
        'metrics': chosen_metrics,
    }
    order_doc['alternative'] = {'policy': alt_policy, 'legs': alt_plan, 'metrics': alt_metrics,
                               'tradeoff': _tradeoff(alt_policy, alt_plan, alt_metrics)}
    order_doc['plans'] = plan_docs
    db.put(ORDER_KIND, order_id, order_doc)
    return order_doc


def _resolve_order(db, p):
    order_id = _first(p, ('order_id', 'id', 'ticket_id'))
    if order_id is None:
        order = open_order(db)
        require(order is not None, 'ORDER_NOT_OPEN')
        return order
    order = db.get(ORDER_KIND, identifier(order_id))
    return order


def pour(db, p):
    """Report and post one actual leg of an open ticket (分笔实报)."""
    db.stopped()
    g = db.get('gate')
    require(g['position'] == SEATED,
            'GATE_UNKNOWN' if g['position'] == UNKNOWN else 'GATE_NOT_SEATED', assess(db))
    order = _resolve_order(db, p)
    require(order['status'] == ORDER_OPEN, 'ORDER_CLOSED', {'order_id': order['id']})

    side = identifier(_first(p, ('side', 'tank', 'ballast_side')))
    require(side in SIDES, 'ORDER_ROUTE_INVALID', {'side': side})
    node = identifier(_first(p, ('node', 'chamber', 'endpoint', 'node_id',
                               'target_node', 'to_node')))
    require(node in NODES, 'ORDER_ROUTE_INVALID', {'node': node})

    current = {'left': Q(db.get('ballast', 'left')['volume']),
               'right': Q(db.get('ballast', 'right')['volume'])}[side]
    target = Q(order['targets'][side])
    direction = _first(p, ('direction', 'dir'))
    if direction is None:
        require(target != current, 'ORDER_TARGET_REACHED')
        direction = 'in' if target > current else 'out'
    direction = identifier(str(direction))
    require(direction in DIRECTIONS, 'ORDER_ROUTE_INVALID', {'direction': direction})
    choice = (side, node, direction)
    declared = {(r['side'], r['node'], r['direction']) for r in order['routes']}
    require(choice in declared, 'ORDER_ROUTE_INVALID',
            {'choice': list(choice), 'allowed': [list(r) for r in sorted(declared)]})

    if _first(p, ('amount', 'leg_amount')) is not None:
        require(Q(_first(p, ('amount', 'leg_amount'))) == Q(order['amount']), 'ORDER_AMOUNT_MISMATCH')

    chamber_a = db.get('chamber', 'A')
    outside_level = db.get('outside')['level']
    ctx = order_context(order, g, chamber_a, outside_level)
    state = (Q(chamber_a['volume']), Q(db.get('ballast', 'left')['volume']),
             Q(db.get('ballast', 'right')['volume']),
             Q(order['outside_used']), integer(order['steps_used'], 0))

    new_state, proof, reason = check_leg(ctx, state, choice)
    require(new_state is not None, reason,
            {'choice': list(choice), 'state': {'A': str(state[0]), 'left': str(state[1]),
                                              'right': str(state[2]), 'outside_used': str(state[3]),
                                              'steps_used': state[4]},
             'gate': proof})

    # Only record the actual leg when a legal completion still exists afterwards.
    continuation = search_plans(ctx, new_state)
    require(continuation, 'ORDER_UNREACHABLE', {
        'order_id': order['id'], 'posted': list(choice),
        'candidate': {'A': str(new_state[0]), 'left': str(new_state[1]), 'right': str(new_state[2]),
                      'outside_used': str(new_state[3]), 'steps_used': new_state[4]}})

    new_A, new_left, new_right, new_outside_used, new_steps = new_state
    amount = Q(order['amount'])

    # Commit the synchronized inventory changes (the simulation already proved legality).
    left_tank = db.get('ballast', 'left')
    right_tank = db.get('ballast', 'right')
    left_tank['volume'] = str(new_left)
    right_tank['volume'] = str(new_right)
    db.put('ballast', 'left', left_tank)
    db.put('ballast', 'right', right_tank)
    if node == 'A':
        chamber = db.get('chamber', 'A')
        chamber['volume'] = str(new_A)
        db.put('chamber', 'A', chamber)

    evidence = assess(db)
    require(evidence['sealed'], 'SEAL_LIMIT', evidence)
    db.put('gate_evidence', '', evidence)

    leg_record = _step_record(choice, amount, new_state, evidence, new_steps)
    leg_record['leg_id'] = _first(p, ('leg_id', 'report_id'))
    order['legs'].append(leg_record)
    order['outside_used'] = str(new_outside_used)
    order['steps_used'] = new_steps
    completed = new_left == ctx['targets']['left'] and new_right == ctx['targets']['right']
    if completed:
        order['status'] = ORDER_COMPLETED
        order['completed_at_legs'] = new_steps
        order['continuation'] = []
    else:
        policy = order.get('policy', POLICY_MIN_OUTSIDE)
        ranked = choose_plan(continuation, new_A, policy)
        _, plan, metrics = ranked[0]
        order['continuation'] = {'policy': policy, 'legs': plan, 'metrics': metrics}
    db.put(ORDER_KIND, order['id'], order)
    return {'order': order, 'leg': leg_record, 'gate': evidence,
            'continuation': order.get('continuation'), 'completed': completed}
