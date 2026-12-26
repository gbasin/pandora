"""The worker's memory: which requests exist, which attempts ran, how they ended.

SQLite, one file, `isolation_level=None` with explicit transactions, because the
engine is several short-lived processes (one per SSH call) plus one detached
supervisor per run, and they must not disagree about whether a run is running.

Two identities, deliberately distinct:

  request_id   the client's idea of "this invocation". Submitting the same
               request_id twice returns the first attempt instead of starting a
               second, which is what makes submission safe to retry over a
               connection that may have dropped after the worker read it.
  run_id       one attempt at that request. A request has exactly one attempt.
               An infrastructure retry is a second request (`...:retry`) whose
               row names the attempt it repeats in `retry_of`, so both attempts
               stay visible under the one caller-visible run id.

States are a line, not a graph: queued -> admitted -> running -> collecting ->
finished. Only `finished` carries an outcome, and the outcome vocabulary is
closed, because "some other string" is how a system ends up reporting a pass it
did not observe.
"""
import fcntl
import json
import os
import sqlite3
import time

from ..errors import StaleRun

STATES = ('queued', 'admitted', 'running', 'collecting', 'finished')
OUTCOMES = ('passed', 'command_failed', 'oom', 'timed_out', 'cancelled', 'infra_failed')
LIVE = ('queued', 'admitted', 'running', 'collecting')

SCHEMA = '''
CREATE TABLE IF NOT EXISTS attempts (
  run_id TEXT PRIMARY KEY,
  request_id TEXT NOT NULL UNIQUE,
  repo TEXT NOT NULL,
  job TEXT NOT NULL,
  input_id TEXT NOT NULL,
  source_path TEXT NOT NULL,
  argv TEXT NOT NULL,
  env TEXT NOT NULL,
  cwd TEXT NOT NULL,
  outputs TEXT NOT NULL,
  size_class TEXT NOT NULL,
  state TEXT NOT NULL,
  outcome TEXT,
  exit_code INTEGER,
  instance TEXT,
  supervisor_pid INTEGER,
  reservation_mib INTEGER,
  ceiling_mib INTEGER,
  cpus_hint INTEGER,
  peak_mib INTEGER,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  role TEXT NOT NULL DEFAULT 'single',
  parent TEXT,
  shard_index INTEGER,
  shard_total INTEGER,
  same_input_as TEXT,          -- reported as `same_tree_as`: a tree digest, not argv
  retry_of TEXT,
  flaky_with TEXT,
  durations TEXT NOT NULL DEFAULT '{}',
  evidence TEXT NOT NULL DEFAULT '{}',
  receipt TEXT,
  created REAL NOT NULL,
  updated REAL NOT NULL,
  finished REAL
);
CREATE INDEX IF NOT EXISTS attempts_state ON attempts(state);
CREATE INDEX IF NOT EXISTS attempts_input ON attempts(repo, job, input_id);
'''
# The parent index is created by `migrate`, not here: on a ledger that predates
# sharding the table already exists, `CREATE TABLE IF NOT EXISTS` does nothing,
# and an index over a column that is one statement away from existing fails.

# `CREATE TABLE IF NOT EXISTS` does nothing to a table that already exists, so a
# worker whose ledger predates sharding needs the columns added by hand. Every
# one of them is nullable or defaulted, so an old row reads as what it was: a
# single, unsharded attempt.
ADDED = (('role', "TEXT NOT NULL DEFAULT 'single'"),
         ('parent', 'TEXT'),
         ('shard_index', 'INTEGER'),
         ('shard_total', 'INTEGER'),
         # An infrastructure retry names the attempt it repeats; a verdict that
         # disagrees with an earlier one on the same input names that one.
         ('retry_of', 'TEXT'),
         ('flaky_with', 'TEXT'),
         # Which client daemon submitted the attempt: `user@host` by default,
         # `[client] name` when set. NULL on a row from a client that predates
         # it. Attribution and cancel scope only; never an isolation boundary.
         ('client', 'TEXT'),
         # The worker queue (`waitlist`). `queued_at` is when the row joined
         # the one queue and is its place in it; NULL means it never waited
         # (admitted at submit, or a shard not yet dispatched). The deadline
         # is wall-clock, fixed at submit from the job's own history.
         ('queued_at', 'REAL'),
         ('queue_deadline', 'REAL'),
         ('admitted_at', 'REAL'),
         # The detached process that waits for admission and then spawns the
         # supervisor. Kept apart from `supervisor_pid`, which means "the
         # command may be running": a waiting row has not started anything.
         ('waiter_pid', 'INTEGER'),
         # The size class `pandora.toml` declared. `size_class` is overwritten
         # at admission with the class actually used, which learning may move.
         ('size_declared', 'TEXT'),
         # The explicit host CPU list the run was pinned to (`limits.cpu`),
         # chosen on physical-core boundaries. NULL when the run was pinned by
         # count, which is every run before #201 and any run on a host whose
         # topology could not be read. Live rows' lists spread the next run.
         ('cpuset', 'TEXT'),
         # Sticky execution ownership. NULL is the original local worker path;
         # Boat ownership is never cleared, even after an uncertain submission.
         ('destination', 'TEXT'))

# A parent holds the fan-out and runs nothing itself; `plan` is the build-once
# attempt a tier-2 parent runs before there are any shards to dispatch.
ROLES = ('single', 'parent', 'plan', 'shard')


def now():
    return time.time()


class Ledger:
    def __init__(self, path):
        self.path = str(path)
        self.db = sqlite3.connect(self.path, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        # One opener at a time sets the journal mode, creates the schema and
        # migrates it: two engine processes (two clients' calls, or one
        # client's concurrent runs) opening a fresh or older ledger at once got
        # `database is locked` from the WAL switch, or `duplicate column name`.
        fd = os.open(self.path + '.init.lock', os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.db.execute('PRAGMA busy_timeout=30000')
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.executescript(SCHEMA)
            self.migrate()
        finally:
            os.close(fd)

    def migrate(self):
        have = {row['name'] for row in self.db.execute('PRAGMA table_info(attempts)')}
        for name, declaration in ADDED:
            if name not in have:
                try:
                    self.db.execute('ALTER TABLE attempts ADD COLUMN %s %s'
                                    % (name, declaration))
                except sqlite3.OperationalError as error:
                    # Two engine processes opened an old ledger at once (two
                    # clients' calls, or one client's concurrent runs) and the
                    # other added it first. Found by the two-client test.
                    if 'duplicate column' not in str(error):
                        raise
        self.db.execute('CREATE INDEX IF NOT EXISTS attempts_parent ON attempts(parent)')
        # What the health poll counts every minute: outcomes, and attempts per
        # client. Without these each count read every row of a ledger that
        # keeps every finished run, payload columns included, and the poll
        # outran its own 20 s timeout on a worker that was up (2026-12-19).
        # With them both counts are answered from the index alone. Here and
        # not in SCHEMA because `client` is an added column.
        self.db.execute('CREATE INDEX IF NOT EXISTS attempts_outcome '
                        'ON attempts(state, outcome)')
        self.db.execute('CREATE INDEX IF NOT EXISTS attempts_client '
                        'ON attempts(role, client)')
        # `recent`, behind `pandora stats` and the engine's `ps`: the newest N
        # rows. Without an index on `created` it read and sorted the whole
        # ledger to return 200 rows, and `stats` outran its 60 s timeout on
        # the worker (2026-12-22). With it the read stops after N rows.
        self.db.execute('CREATE INDEX IF NOT EXISTS attempts_created ON attempts(created)')
        # The recent durations of one job (`history.samples`), which `submit`
        # reads under the admission lock whenever a row has to queue. Without
        # this it read every finished run of the job, evidence included: 20 GB
        # and 5 s for `unit` on the worker, while every upload waited for the
        # same lock and timed out as `worker-unreachable` (2026-12-23). It
        # covers the query, so no attempt row is read at all. `finished` comes
        # before `state` on purpose: with `state` third, `previous_verdict`
        # (also under the lock) leaves `attempts_input` for this index and
        # reads every verdict of the job.
        self.db.execute('CREATE INDEX IF NOT EXISTS attempts_history ON attempts('
                        'repo, job, finished, state, outcome, role, created, '
                        'admitted_at, durations)')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS overflow_settlements(run_id TEXT PRIMARY KEY);
            CREATE TRIGGER IF NOT EXISTS overflow_requires_settlement
            BEFORE UPDATE OF state,outcome,exit_code ON attempts
            WHEN OLD.destination='boat' AND NEW.state='finished'
                 AND NOT EXISTS(SELECT 1 FROM overflow_settlements WHERE run_id=OLD.run_id)
            BEGIN SELECT RAISE(ABORT,'Boat settlement requires the overflow relay'); END;
        ''')

    def close(self):
        self.db.close()

    # -- writing -----------------------------------------------------------

    def claim(self, request_id, run_id, *, repo, job, input_id, source_path, argv,
              env, cwd, outputs, size_class, role='single', parent=None,
              shard_index=None, shard_total=None, retry_of=None, client=None):
        """Insert a queued attempt, or return the existing one for this request.

        Returns (row, created). `created` false means the caller is a duplicate
        submission and must attach rather than start anything.
        """
        if role not in ROLES:
            raise StaleRun('unknown role %r' % role)
        existing = self.by_request(request_id)
        if existing is not None:
            return existing, False
        # A shard is not "the same tree as" its siblings in any useful sense:
        # they share a source tree and run different thirds of it, so linking
        # them would make a cache-hit claim Pandora has not earned. Only whole
        # attempts compare. The column keeps its old name, `same_input_as`,
        # because renaming it is a migration on every worker's ledger for a
        # word; everything a person reads calls it `same_tree_as`.
        previous = None if role == 'shard' else self.db.execute(
            "SELECT run_id FROM attempts WHERE repo=? AND job=? AND input_id=? "
            "AND run_id<>? AND role IN ('single','parent') ORDER BY created DESC LIMIT 1",
            (repo, job, input_id, run_id)).fetchone()
        stamp = now()
        try:
            self.db.execute(
                'INSERT INTO attempts (run_id, request_id, repo, job, input_id, source_path,'
                ' argv, env, cwd, outputs, size_class, state, same_input_as, created, updated,'
                ' role, parent, shard_index, shard_total, retry_of, client, size_declared)'
                ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (run_id, request_id, repo, job, input_id, source_path,
                 json.dumps(argv), json.dumps(env), cwd, json.dumps(outputs),
                 size_class, 'queued', previous['run_id'] if previous else None, stamp, stamp,
                 role, parent, shard_index, shard_total, retry_of, client, size_class))
        except sqlite3.IntegrityError:
            row = self.by_request(request_id)
            if row is None:
                raise
            return row, False
        return self.get(run_id), True

    def update(self, run_id, **fields):
        if not fields:
            return self.get(run_id)
        if 'state' in fields and fields['state'] not in STATES:
            raise StaleRun('unknown state %r' % fields['state'])
        if fields.get('outcome') is not None and fields['outcome'] not in OUTCOMES:
            raise StaleRun('unknown outcome %r' % fields['outcome'])
        for key in ('argv', 'env', 'outputs', 'durations', 'evidence', 'receipt'):
            if key in fields and not isinstance(fields[key], (str, type(None))):
                fields[key] = json.dumps(fields[key])
        fields['updated'] = now()
        assignments = ', '.join('%s=?' % key for key in fields)
        cursor = self.db.execute('UPDATE attempts SET %s WHERE run_id=?' % assignments,
                                 (*fields.values(), run_id))
        if cursor.rowcount == 0:
            raise StaleRun('no attempt %s in the ledger' % run_id)
        return self.get(run_id)

    def finish(self, run_id, *, outcome, exit_code, peak_mib=None, durations=None,
               evidence=None, receipt=None, finished=None, overflow=False):
        if outcome not in OUTCOMES:
            raise StaleRun('unknown outcome %r' % outcome)
        fields = dict(state='finished', outcome=outcome, exit_code=exit_code,
                           peak_mib=peak_mib, finished=finished or now(),
                           durations=durations if durations is not None else {},
                           evidence=ledger_evidence(evidence),
                           receipt=receipt)
        if not overflow:
            return self.update(run_id, **fields)
        # A stale engine bundle's reconciler must not fabricate supervisor-gone
        # for a remote attempt. The permit exists only in this transaction, so
        # old writers cannot race a later local completion over the relay.
        self.db.execute('BEGIN IMMEDIATE')
        try:
            self.db.execute('INSERT INTO overflow_settlements VALUES(?)',(run_id,))
            row = self.update(run_id, **fields)
            self.db.execute('DELETE FROM overflow_settlements WHERE run_id=?',(run_id,))
            self.db.execute('COMMIT')
            return row
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    def request_cancel(self, run_id):
        row = self.get(run_id)
        if row is None:
            raise StaleRun('no attempt %s in the ledger' % run_id)
        if row['state'] == 'finished':
            return row
        return self.update(run_id, cancel_requested=1)

    # -- reading -----------------------------------------------------------

    def get(self, run_id):
        return self.db.execute('SELECT * FROM attempts WHERE run_id=?', (run_id,)).fetchone()

    def by_request(self, request_id):
        return self.db.execute('SELECT * FROM attempts WHERE request_id=?',
                               (request_id,)).fetchone()

    def live(self):
        marks = ','.join('?' * len(LIVE))
        return self.db.execute('SELECT * FROM attempts WHERE state IN (%s) ORDER BY created'
                               % marks, LIVE).fetchall()

    def children(self, parent):
        return self.db.execute('SELECT * FROM attempts WHERE parent=? ORDER BY shard_index',
                               (parent,)).fetchall()

    def recent(self, limit=25):
        return self.db.execute('SELECT * FROM attempts ORDER BY created DESC LIMIT ?',
                               (limit,)).fetchall()

    def start_seconds(self, *, since, limit=100):
        """Container start times of the newest finished runs this machine hosted."""
        rows = self.db.execute("SELECT durations FROM attempts WHERE created > ? "
                               "AND state='finished' AND durations LIKE '%\"start\"%' "
                               "AND coalesce(destination, '') <> 'boat' "
                               'ORDER BY created DESC LIMIT ?', (since, limit)).fetchall()
        found = [json.loads(row['durations']).get('start') for row in rows]
        return [seconds for seconds in found if seconds is not None]

    def by_client(self, *, live=False):
        """{client: attempts} over whole runs (not shards), live ones only or all.

        A row from a client that predates attribution counts under None.
        """
        where = "role IN ('single','parent')"
        args = ()
        if live:
            where += ' AND state IN (%s)' % ','.join('?' * len(LIVE))
            args = LIVE
        rows = self.db.execute('SELECT client, COUNT(*) n FROM attempts WHERE %s '
                               'GROUP BY client' % where, args).fetchall()
        return {row['client']: row['n'] for row in rows}

    def counts(self):
        rows = self.db.execute('SELECT state, outcome, COUNT(*) n FROM attempts '
                               'GROUP BY state, outcome').fetchall()
        return [{'state': row['state'], 'outcome': row['outcome'], 'count': row['n']}
                for row in rows]


def ledger_evidence(evidence):
    """The evidence a row keeps: all of it but the per-file input inventory.

    The inventory names every file of the source tree, up to 1 MB a run, and
    rows are never deleted, so it had made the worker's ledger 57 GB
    (2026-12-23). The run's `result.json` holds it in full for as long as the
    run directory is retained, and that file is where every reader takes it
    from. The row keeps its digest. The caller's dict is left as it was: the
    result is written from it.
    """
    if not isinstance(evidence, dict):
        return evidence if evidence is not None else {}
    inventory = evidence.get('input_inventory')
    if not isinstance(inventory, dict) or 'entries' not in inventory:
        return evidence
    kept = {key: value for key, value in inventory.items() if key != 'entries'}
    kept['entry_count'] = len(inventory['entries'])
    return dict(evidence, input_inventory=kept)


def row_to_dict(row):
    if row is None:
        return None
    item = dict(row)
    for key in ('argv', 'env', 'outputs', 'durations', 'evidence', 'receipt'):
        if isinstance(item.get(key), str):
            try:
                item[key] = json.loads(item[key])
            except ValueError:
                pass
    return item
