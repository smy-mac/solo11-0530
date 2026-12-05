from .store import init, read, write


def chambers(a='35', b=None, *, outside='7/2', K='0', pumps=True):
    curve = [['0', '10'], ['2', '10'], ['4', '0']]
    return {'chambers': {name: {'area': '10', 'capacity': '40', 'volume': volume}
                         for name, volume in {'A': a, 'B': a if b is None else b}.items()},
            'outside': outside, 'K': K,
            'pumps': [{'id': name, 'chamber': name, 'curve': curve} for name in ('A', 'B')] if pumps else []}


def door(**changes):
    return dict(mass='4', area='4', sill='7/4', depth='3', clearance='1/4', tilt='1/2',
                open_head='1/4', seal_head='3', margin='1',
                left=dict(capacity='4', volume='2'), right=dict(capacity='4', volume='2')) | changes


def ship(left='1', right=None, rating='50', **changes):
    return dict(weight='100', buoyancy='50', eccentricity='2/5', clearance='1/4', blocks=[
        dict(id='L', top=left, offset='0', x='-1', stiffness='50', rating=rating),
        dict(id='R', top=left if right is None else right, offset='0', x='1', stiffness='50', rating='50'),
    ]) | changes


class Route:
    def __init__(self, db, scene):
        self.db, self.scene, self.version = db, scene, 0
        self.receipts = {}
        self.observations = {}

    def send(self, name, action, reason='OK', **payload):
        receipt = write(self.db, dict(scene=self.scene, command_id=f'demo/{self.scene}/{name}',
                                      expected_version=self.version, action=action, payload=payload))
        if receipt['reason'] != reason:
            raise RuntimeError(f'{self.scene}/{name}: {receipt}')
        self.version = receipt['version'] or 0
        self.receipts[name] = receipt
        return receipt

    def query(self, name, action):
        seq = next(reversed(self.receipts.values()))['seq']
        result = read(self.db, self.scene, action, seq)['result']
        self.observations[name] = result
        return result

    def setup(self, basin=None, gate=None, hull=None):
        if basin is not None:
            self.send('chambers', 'basin configure', **basin)
        if gate is not None:
            self.send('gate', 'gate configure', **gate)
        if hull is not None:
            self.send('hull', 'hull register', **hull)

    def arm(self, steps, direction='drain', pumps=('A', 'B')):
        self.send('arm', 'basin arm', job_id='job', steps=steps, direction=direction, pumps=list(pumps))

    def tick(self, step, reason='OK', name=None):
        return self.send(name or f'tick-{step}', 'basin tick', reason, job_id='job', step=step)

    def audit(self):
        return read(self.db, self.scene)['result']


def landing(db):
    route = Route(db, 'landing')
    route.setup(chambers(), door(), ship('3/2', rating='40'))
    route.arm(3)
    route.tick(1)
    route.tick(2)
    route.tick(3, 'BLOCK_OVERLOAD', 'overload')
    route.query('blocked_handoff', 'hull certify')
    route.send('failed_resume', 'basin resume', 'BLOCK_OVERLOAD')
    route.send('rating', 'hull rate', rating_version=1, ratings={'L': '50'})
    route.send('resume', 'basin resume')
    route.tick(3)
    route.query('handoff', 'hull certify')
    return route


def rising(db):
    route = Route(db, 'rising')
    route.setup(chambers('15'), door(), ship())
    route.arm(2, 'fill')
    route.tick(1)
    route.tick(2)
    route.query('clear', 'hull release')
    route.send('asymmetric', 'gate ballast', left='2', right='0')
    route.send('tilted', 'gate move', 'GATE_TILT', target='float_locked')
    route.send('balanced', 'gate ballast', left='1', right='1')
    route.send('float', 'gate move', target='float_locked')
    route.send('open', 'gate move', target='removed')
    route.send('return', 'gate move', target='float_locked')
    route.send('seat', 'gate move', target='seated', left='2', right='2')
    return route


def fault(db, control=False):
    route = Route(db, 'control' if control else 'fault')
    route.setup(chambers(), door(), ship())
    route.arm(2)
    first = route.tick(1)
    if not control:
        route.send('fault', 'gate fault', generation=0)
        denied = route.tick(2, 'JOB_NOT_RUNNABLE', 'paused_tick')
        route.send('old', 'gate restore', 'GATE_GENERATION', generation=0, seated=True, evidence_id='old')
        route.send('restore', 'gate restore', generation=1, seated=True, evidence_id='inspection')
        route.send('resume', 'basin resume')
        route.tick(2)
        for receipt in (first, denied):
            replay = write(db, dict(scene=route.scene, command_id=receipt['command_id'],
                                    expected_version=receipt['input_version'], action='basin tick',
                                    payload={'job_id': 'job', 'step': 1 if receipt == first else 2}))
            if replay != receipt:
                raise RuntimeError('Historical receipt changed')
    else:
        route.tick(2)
    return route


def demo(db):
    init(db)
    routes = [landing(db), rising(db), fault(db), fault(db, True)]
    low = Route(db, 'ordinary_landing')
    low.setup(chambers(), door(), ship())
    low.arm(3)
    for step in (1, 2, 3):
        low.tick(step)
    routes.append(low)
    for name, height, geometry, reason in (
        ('fully_supported', '1/2', ship('3/2'), 'OK'),
        ('tangent', '3', ship(), 'OK'),
        ('eccentric', '3/2', ship('1', '1/2'), 'ECCENTRICITY'),
    ):
        route = Route(db, name)
        route.setup(hull=geometry)
        route.send('sample', 'hull sample', reason, A=height, B=height)
        routes.append(route)
    for K in ('5', '10'):
        route = Route(db, f'link_{K}')
        route.setup(chambers('20', '10', pumps=False))
        route.send('link', 'basin link', K=K)
        route.arm(1, pumps=())
        route.tick(1)
        routes.append(route)
    gate_only = Route(db, 'gate_only')
    gate_only.setup(chambers(pumps=False), door())
    gate_only.send('unload', 'gate ballast', left='1', right='1')
    gate_only.send('float', 'gate move', target='float_locked')
    gate_only.send('unsafe', 'gate ballast', 'GATE_TILT', left='2', right='0')
    routes.append(gate_only)
    routes.extend(plate_routes(db))
    return {route.scene: {'receipts': route.receipts, 'observations': route.observations,
                          'audit': route.audit()} for route in routes}


def plate_routes(db):
    """同一班前水情（A=25,B=15,外水 7/2,K=5）下，一块板的两个槽位布置。"""
    basin = chambers('25', '15', K='5')
    routes = []

    gate_route = Route(db, 'plate_gate')
    gate_route.setup(basin, door())
    gate_route.send('slots', 'plate configure', gate_head='3', link_head='2')
    gate_route.query('precheck', 'plate plan')
    gate_route.send('install', 'plate install', slot='gate')
    gate_route.send('install_other', 'plate install', 'PLATE_INSTALLED', slot='link')
    gate_route.send('fault', 'gate fault', generation=0)
    gate_route.send('remove_while_unknown', 'plate remove', 'GATE_UNKNOWN')
    gate_route.send('arm_j1', 'basin arm', job_id='j1', steps=1, direction='drain', pumps=['B'])
    gate_route.send('tick_j1', 'basin tick', job_id='j1', step=1)
    gate_route.send('arm_j2', 'basin arm', job_id='j2', steps=1, direction='drain', pumps=['B'])
    gate_route.send('tick_j2', 'basin tick', job_id='j2', step=1)
    gate_route.send('link_locked', 'basin link', 'PLATE_LOCKED', K='9')
    gate_route.send('move_locked', 'gate move', 'PLATE_LOCKED', target='float_locked')
    gate_route.send('remove_still_unknown', 'plate remove', 'GATE_UNKNOWN')
    routes.append(gate_route)

    link_route = Route(db, 'plate_link')
    link_route.setup(basin, door())
    link_route.send('slots', 'plate configure', gate_head='3', link_head='2')
    link_route.query('precheck', 'plate plan')
    link_route.send('install', 'plate install', slot='link')
    link_route.send('fault', 'gate fault', generation=0)
    link_route.send('remove_while_unknown', 'plate remove', 'GATE_UNKNOWN')
    link_route.send('arm_j1', 'basin arm', job_id='j1', steps=1, direction='drain', pumps=['B'])
    link_route.send('tick_j1', 'basin tick', job_id='j1', step=1)
    link_route.send('arm_j2', 'basin arm', job_id='j2', steps=1, direction='drain', pumps=['B'])
    link_route.send('tick_j2_blocked', 'basin tick', 'PLATE_HEAD', job_id='j2', step=1)
    link_route.send('resume_with_plate', 'basin resume', 'PLATE_HEAD')
    link_route.send('restore_old_gen', 'gate restore', 'GATE_GENERATION',
                    generation=0, seated=True, evidence_id='plate-link-old')
    link_route.send('restore', 'gate restore', generation=1, seated=True,
                    evidence_id='plate-link-evidence')
    link_route.send('remove', 'plate remove')
    link_route.send('resume', 'basin resume')
    link_route.send('tick_j2_redo', 'basin tick', job_id='j2', step=1)
    link_route.query('plate_after_remove', 'plate assess')
    routes.append(link_route)
    return routes
