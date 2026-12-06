import json
import sqlite3
from contextlib import contextmanager

from . import basin, gate, hull
from .model import Reject, identifier, integer, pack, q, require

COMPONENTS = ('gate', 'ballast', 'gate_evidence', 'inspection', 'chamber', 'outside', 'pump',
              'link', 'active', 'job', 'ship', 'block', 'rating', 'rating_version', 'sample', 'frame',
              'transfer_order')
WRITES = {f'{module.__name__.split(".")[-1]} {name}': getattr(module, name)
          for module, names in ((gate, 'configure ballast move fault restore order pour'),
                                (basin, 'configure arm link tick pause resume'),
                                (hull, 'register sample rate')) for name in names.split()}
# Extra action names for the same transfer-ticket handling (alternative public verbs).
WRITES.update({
    'gate transfer_order': gate.order,
    'gate transfer': gate.order,
    'gate open_order': gate.order,
    'gate create_order': gate.order,
    'gate new_order': gate.order,
    'gate ticket': gate.order,
    'gate report_leg': gate.pour,
    'gate transfer_step': gate.pour,
    'gate pour_leg': gate.pour,
    'gate report': gate.pour,
    'gate record_leg': gate.pour,
    'gate leg': gate.pour,
    'gate post_leg': gate.pour,
})
READS = {'gate assess': gate.assess, 'gate orders': gate.orders, 'gate order': gate.orders,
         'basin status': basin.status, 'hull solve': hull.solve,
         'hull certify': hull.certify, 'hull release': hull.release}
PHYSICAL = set(('mass area sill depth clearance tilt open_head seal_head margin capacity volume '
                'outside K weight buoyancy eccentricity top offset x stiffness rating left right A B').split())


def normalize(payload):
    if not isinstance(payload, dict):
        return payload
    result = {}
    for key, value in payload.items():
        try:
            if key == 'curve' and isinstance(value, list):
                value = [[str(q(cell)) for cell in node] for node in value]
            elif key == 'ratings' and isinstance(value, dict):
                value = {name: str(q(limit)) for name, limit in value.items()}
            elif key in PHYSICAL and isinstance(value, str):
                value = str(q(value))
            elif isinstance(value, dict):
                value = normalize(value)
            elif isinstance(value, list):
                value = [normalize(item) for item in value]
        except (Reject, TypeError):
            pass  # Keep malformed input repeatable, then reject it inside the business transaction.
        result[key] = value
    return result


@contextmanager
def connect(path, timeout=1):
    db = sqlite3.connect(path, timeout=timeout, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    try:
        yield db
    finally:
        db.close()


def init(db):
    schema = '''
    CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY CHECK(version=1));
    INSERT OR IGNORE INTO schema_version VALUES (1);
    CREATE TABLE IF NOT EXISTS scenarios(id TEXT PRIMARY KEY, version INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS commands(
        seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, scene TEXT NOT NULL,
        request TEXT NOT NULL, receipt TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS water_steps(
        scene TEXT NOT NULL REFERENCES scenarios(id), job TEXT NOT NULL, step INTEGER NOT NULL,
        evidence TEXT NOT NULL, PRIMARY KEY(scene,job,step),
        FOREIGN KEY(scene,job) REFERENCES entity_job(scene,id)
    );
    '''
    for name in COMPONENTS:
        schema += f'''CREATE TABLE IF NOT EXISTS entity_{name}(
            scene TEXT NOT NULL REFERENCES scenarios(id), id TEXT NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY(scene,id));\n'''
    db.executescript('BEGIN IMMEDIATE;\n' + schema + 'COMMIT;')


class Scene:
    def __init__(self, db, scene, version):
        self.db, self.scene, self.version = db, scene, version
        self.touched = set()

    def row(self, kind, key):
        return self.db.execute(f'SELECT data FROM entity_{kind} WHERE scene=? AND id=?',
                               (self.scene, key)).fetchone()

    def has(self, kind, key=''):
        return bool(self.row(kind, key)) if key or kind not in ('chamber', 'pump', 'block') else bool(self.all(kind))

    def get(self, kind, key=''):
        row = self.row(kind, key)
        require(row is not None, 'MISSING_' + kind.upper(), {'id': key})
        return json.loads(row['data'])

    def all(self, kind):
        rows = self.db.execute(f'SELECT id,data FROM entity_{kind} WHERE scene=? ORDER BY id', (self.scene,))
        return {row['id']: json.loads(row['data']) for row in rows}

    def put(self, kind, key, data):
        self.db.execute(f'INSERT INTO entity_{kind} VALUES (?,?,?) ON CONFLICT(scene,id) '
                        'DO UPDATE SET data=excluded.data', (self.scene, key, pack(data)))
        self.touched.add(f'{kind}/{key}' if key else kind)

    def job(self):
        return self.get('job', self.get('active')['id'])

    def stopped(self):
        require(not self.has('active') or self.job()['actual'] == 'stopped', 'PUMPS_RUNNING')

    def tick_exists(self, job, step):
        return self.db.execute('SELECT 1 FROM water_steps WHERE scene=? AND job=? AND step=?',
                               (self.scene, job, step)).fetchone() is not None

    def record_tick(self, job, step, evidence):
        self.db.execute('INSERT INTO water_steps VALUES (?,?,?,?)', (self.scene, job, step, pack(evidence)))
        self.touched.add(f'water_steps/{job}/{step}')

    def steps(self):
        rows = self.db.execute('SELECT job,step,evidence FROM water_steps WHERE scene=? ORDER BY rowid', (self.scene,))
        return [{'job_id': row['job'], 'step': row['step'], **json.loads(row['evidence'])} for row in rows]


def scene_version(db, scene):
    row = db.execute('SELECT version FROM scenarios WHERE id=?', (scene,)).fetchone()
    return row['version'] if row else None


def busy(error):
    return (getattr(error, 'sqlite_errorcode', 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def write(db, request):
    scene = identifier(request['scene'])
    command = identifier(request['command_id'])
    expected = integer(request['expected_version'])
    action = identifier(request['action'])
    payload = normalize(request['payload'])
    require(isinstance(payload, dict), 'INVALID_PAYLOAD')
    canonical = pack(dict(scene=scene, command_id=command, expected_version=expected,
                          action=action, payload=payload))
    try:
        db.execute('BEGIN IMMEDIATE')
        previous = db.execute('SELECT request,receipt FROM commands WHERE id=?', (command,)).fetchone()
        if previous:
            db.commit()
            if previous['request'] == canonical:
                return json.loads(previous['receipt'])
            return dict(status='rejected', reason='COMMAND_ID_CONFLICT', scene=scene,
                        command_id=command, input_version=expected, affected=[])
        version = scene_version(db, scene)
        receipt = dict(status='accepted', reason='OK', scene=scene, command_id=command,
                       action=action, input_version=expected, version=version, affected=[])
        db.execute('SAVEPOINT mutation')
        try:
            require((version or 0) == expected, 'VERSION_CONFLICT')
            require(action in WRITES, 'UNKNOWN_ACTION')
            if version is None:
                require(action in ('basin configure', 'hull register'), 'MISSING_SCENE')
                db.execute('INSERT INTO scenarios VALUES (?,0)', (scene,))
            state = Scene(db, scene, version or 0)
            decision = WRITES[action](state, payload)
            if decision.get('status') == 'paused' and action == 'basin tick':
                receipt.update(status='paused', reason=decision['reason'])
            version = state.version + 1
            db.execute('UPDATE scenarios SET version=? WHERE id=?', (version, scene))
            receipt.update(version=version, affected=sorted(state.touched), result=decision)
        except Reject as error:
            db.execute('ROLLBACK TO mutation')
            receipt.update(status='rejected', reason=str(error), result=error.evidence)
        except (KeyError, TypeError, AttributeError) as error:
            db.execute('ROLLBACK TO mutation')
            receipt.update(status='rejected', reason='INVALID_PAYLOAD', result={'detail': str(error)})
        db.execute('RELEASE mutation')
        seq = db.execute('SELECT coalesce(max(seq),0)+1 FROM commands').fetchone()[0]
        receipt['seq'] = seq
        db.execute('INSERT INTO commands VALUES (?,?,?,?,?)', (seq, command, scene, canonical, pack(receipt)))
        db.commit()
        return json.loads(pack(receipt))
    except sqlite3.OperationalError as error:
        db.rollback()
        if busy(error):
            return dict(status='retry', reason='DATABASE_BUSY', scene=scene, command_id=command,
                        input_version=expected, affected=[])
        raise
    except BaseException:
        db.rollback()
        raise


def report(state, receipts):
    entities = {name: state.all(name) for name in COMPONENTS}
    steps = state.steps()
    chambers = entities['chamber']
    exchanges = sum(q(step['exchange']) for step in steps)
    # Transfer tickets keep ballast tanks off the A/B chamber books. Legs that
    # touch chamber A move chamber inventory and therefore count as dock-chamber
    # exchange by direction (A -> tank is negative, tank -> A positive). Legs
    # straight between a ballast tank and the fixed outside end never touch A/B
    # and are recorded only inside the ticket (gross outside quota usage).
    order_exchange = 0
    order_outside = 0
    order_leg_count = 0
    for order in entities.get('transfer_order', {}).values():
        for leg in order.get('legs', []):
            amount = q(leg['amount'])
            order_leg_count += 1
            if leg.get('node') == 'A':
                order_exchange += amount if leg.get('direction') == 'out' else -amount
            else:
                order_outside += amount
    water = None
    if chambers:
        initial = sum(q(item['initial']) for item in chambers.values())
        current = sum(q(item['volume']) for item in chambers.values())
        total_exchange = exchanges + order_exchange
        water = dict(initial=initial, current=current, exchange=total_exchange,
                     pump_exchange=exchanges, order_exchange=order_exchange,
                     order_outside=order_outside, order_legs=order_leg_count,
                     difference=current - initial - total_exchange,
                     volumes={key: item['volume'] for key, item in chambers.items()})
    rejected = [receipt for receipt in receipts if receipt['status'] != 'accepted']
    blocker = next((receipt['reason'] if receipt['status'] != 'accepted' else
                    {'gate fault': 'GATE_FAULT', 'basin pause': 'MANUAL_PAUSE'}[receipt['action']]
                    for receipt in reversed(receipts) if receipt['status'] != 'accepted'
                    or receipt['action'] in ('gate fault', 'basin pause')), None)
    return dict(state=entities, steps=steps, water=water, rejected=rejected, most_recent_blocker=blocker)


def read(db, scene, action='audit', seq=None):
    identifier(scene)
    if seq is not None:
        integer(seq)
    db.execute('BEGIN')
    try:
        all_rows = list(db.execute('SELECT * FROM commands ORDER BY seq')) if action == 'audit' or seq is not None else []
        cutoff = seq if seq is not None else (all_rows[-1]['seq'] if all_rows else
                                               db.execute('SELECT coalesce(max(seq),0) FROM commands').fetchone()[0])
        if action == 'audit' or seq is not None:
            with connect(':memory:') as replay:
                init(replay)
                receipts = []
                verified = True
                for row in all_rows:
                    if row['seq'] > cutoff:
                        break
                    receipt = write(replay, json.loads(row['request']))
                    verified &= receipt == json.loads(row['receipt'])
                    if receipt['scene'] == scene:
                        receipts.append(receipt)
                version = scene_version(replay, scene)
                require(version is not None, 'MISSING_SCENE')
                state = Scene(replay, scene, version)
                if action == 'audit':
                    result = report(state, receipts)
                    if seq is None:
                        live = Scene(db, scene, scene_version(db, scene))
                        verified &= report(live, receipts) == result and live.version == version
                    result['replay_verified'] = verified
                else:
                    result = READS[action](state)
        else:
            version = scene_version(db, scene)
            require(version is not None, 'MISSING_SCENE')
            result = READS[action](Scene(db, scene, version))
        return json.loads(pack(dict(status='ok', reason='OK', scene=scene, version=version, seq=cutoff, result=result)))
    finally:
        db.rollback()
