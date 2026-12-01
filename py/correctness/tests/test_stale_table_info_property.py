"""Randomized sequences for the table info recheck (`e6-table-info-recheck`, README change 6).

The hand-written cases in `test_stale_table_info.py` each reproduce one bug that review found. Every review round
found another, always an unusual sequence of transactions, savepoints, rollbacks and schema changes across two
connections. This test generates such sequences and checks what must always hold:

- no valid operation fails (a stale table list fails an insert with `table ... not found`, or an UPDATE with
  `expected N values`);
- every value a committed write set has a clock entry (a stale list silently records none);
- no clock entry names a column that does not exist (a stale list after a rollback records one, and
  `crsql_changes` then fails);
- a fresh connection can read `crsql_changes`.

A model tracks the schema and the committed writes, including what ROLLBACK and ROLLBACK TO undo. Hypothesis
shrinks a failing sequence to a short one, printed with the failure.

Connection A runs transactions, savepoints, alter windows and schema changes. Connection B runs single operations
and its own transactions (committed or rolled back), between A's transactions (B would otherwise wait on A's lock).

Not generated: merges (`INSERT INTO crsql_changes`), deletes, automigrate, and a `crsql_changes` read kept open
across other statements; the named tests cover the open read.

The fork README documents two sequences as not covered; both need plain DDL to land the schema counter on exactly a
stored value. The model flags a sequence that enters either shape, and a failure in a flagged sequence is rejected
(counted as a Hypothesis event), not reported, so a search finds new bugs instead of stopping at a known one. Both
conditions are needed: the sequence has one of the two shapes, (a) plain DDL after a ROLLBACK TO that undid a CRR
change in the same transaction, or (b) plain DDL that is itself undone, after an earlier undone CRR change; AND the
schema counter, read after every operation, then (after the shape) returned to a value already seen over a different
CRR schema.
"""
import os
import shutil
import sqlite3
import tempfile

from hypothesis import HealthCheck, event, given, reject, settings, strategies as st

from crsql_correctness import connect, close

# A sequence is a list of STEPS. A step is a transaction block on A (its operations, then COMMIT or ROLLBACK),
# or one autocommit operation on A or on B. Inside a block, a savepoint block nests operations and ends with
# RELEASE or with ROLLBACK TO then RELEASE. Every generated element is valid where it appears, so the search
# spends its examples on orderings rather than on skipped operations.
LEAF = st.one_of(
    st.tuples(st.just("read")),
    st.tuples(st.just("write"), st.integers(0, 255)),
    st.tuples(st.just("update"), st.integers(0, 255)),
    st.tuples(st.just("add_column"), st.integers(0, 255)),
    st.tuples(st.just("add_crr"), st.integers(0, 255)),
    st.tuples(st.just("as_table"), st.integers(0, 255)),
    # 1 to 8 plain tables: each moves the schema counter by one, so the search can bring it back to a value a
    # connection stored earlier, over a different schema (the collisions two reviews found by hand).
    # Biased toward 4, 7 and 8 tables: the steps of crsql_begin_alter + ALTER, of a whole column
    # add, and of a new CRR, so the counter lands on an old value often enough to be searched.
    st.tuples(st.just("plain_ddl"), st.one_of(st.sampled_from([3, 6, 7]), st.integers(0, 7))),
)
BLOCK_OPS = st.recursive(
    st.lists(LEAF, min_size=1, max_size=4),
    lambda inner: st.lists(
        st.one_of(
            LEAF,
            st.tuples(st.just("savepoint"), inner, st.sampled_from(["release", "rollback_to"])),
            # crsql_begin_alter, ADD COLUMN, some operations, then crsql_commit_alter ("commit") or an
            # abandoned alteration, `ROLLBACK TO alter_crr` ("abandon").
            st.tuples(
                st.just("alter_window"),
                st.integers(0, 255),
                st.lists(LEAF, max_size=3),
                st.sampled_from(["commit", "abandon"]),
            ),
        ),
        min_size=1,
        max_size=4,
    ),
    max_leaves=8,
)
STEP = st.one_of(
    st.tuples(st.just("A_tx"), BLOCK_OPS, st.sampled_from(["commit", "rollback"])),
    # B's own transactions, between A's, so another connection also rolls back.
    st.tuples(st.just("B_tx"), st.lists(LEAF, min_size=1, max_size=4), st.sampled_from(["commit", "rollback"])),
    st.tuples(st.just("A"), LEAF),
    st.tuples(st.just("B"), LEAF),
)


class Model:
    """The schema and the writes, with what a rollback undoes, and whether the sequence has entered one of
    the two shapes the fork README documents as not covered (`residual`)."""

    def __init__(self):
        self.schema = {"t0": ["c0"]}  # table -> value columns (pk is always `id`)
        self.writes = []  # committed: (table, id, column), one entry per write of that cell
        self.next_id = 1
        self.names = 0
        self.tx = None  # the open transaction: a stack of frames {schema, pending, plain}
        self.altering = set()  # tables inside an open alter window: their triggers are gone
        self.undone_crr_change = False  # some rollback has undone a CRR change
        self.undone_crr_change_in_tx = False  # ...inside the open transaction, by ROLLBACK TO
        self.residual = False
        self.seen = {}  # schema counter value -> the CRR schemas observed at that value
        self.collision = False  # after a residual shape: the counter returned to a value seen over another CRR schema

    def observe(self, conn):
        """Records the counter and the CRR schema; a value seen before with a different CRR schema is the
        collision both documented residuals need."""
        value = conn.execute("PRAGMA schema_version").fetchone()[0]
        key = tuple(sorted((t, tuple(cs)) for t, cs in self.schema.items()))
        keys = self.seen.setdefault(value, set())
        # Only a collision AFTER the sequence entered a residual shape can be that residual's cause.
        if self.residual and keys and key not in keys:
            self.collision = True
        keys.add(key)

    def name(self, prefix):
        self.names += 1
        return f"{prefix}{self.names}"

    def snapshot(self):
        return {t: list(cs) for t, cs in self.schema.items()}

    def frame(self):
        return {"schema": self.snapshot(), "pending": [], "plain": False}

    def begin(self):
        self.tx = [self.frame()]
        self.undone_crr_change_in_tx = False

    def savepoint(self):
        self.tx.append(self.frame())

    def plain_ddl(self):
        if self.tx:
            self.tx[-1]["plain"] = True
        # Residual (a): plain DDL after a ROLLBACK TO that undid a CRR change in this transaction.
        if self.tx and self.undone_crr_change_in_tx:
            self.residual = True

    def _undo(self, frames, schema):
        # Residual (b): plain DDL that is itself undone, after an earlier undone CRR change.
        if self.undone_crr_change and any(f["plain"] for f in frames):
            self.residual = True
        if schema != self.schema:
            self.undone_crr_change = True
            return True
        return False

    def rollback_to(self):
        top = self.tx[-1]
        if self._undo([top], top["schema"]):
            self.undone_crr_change_in_tx = True
        self.schema = {t: list(cs) for t, cs in top["schema"].items()}
        self.tx[-1] = self.frame()

    def release(self):
        top = self.tx.pop()
        self.tx[-1]["pending"].extend(top["pending"])
        self.tx[-1]["plain"] = self.tx[-1]["plain"] or top["plain"]

    def commit(self):
        for f in self.tx:
            self.writes.extend(f["pending"])
        self.tx = None

    def rollback(self):
        self._undo(self.tx, self.tx[0]["schema"])
        self.schema = self.tx[0]["schema"]
        self.tx = None

    def record(self, table, row_id, columns):
        target = self.tx[-1]["pending"] if self.tx else self.writes
        for c in columns:
            target.append((table, row_id, c))


def setup_db(path):
    c = connect(path)
    c.isolation_level = None
    c.execute("PRAGMA journal_mode = WAL")
    c.execute("CREATE TABLE t0 (id PRIMARY KEY NOT NULL, c0)")
    c.execute("SELECT crsql_as_crr('t0')")
    close(c)


def open_conn(path):
    c = connect(path)
    c.isolation_level = None
    return c


def run_sequence(path, steps, log, m):
    a = open_conn(path)
    b = open_conn(path)

    def name_of(conn):
        return "A" if conn is a else "B"

    def pick(seq, n):
        return seq[n % len(seq)]

    def leaf(conn, op):
        leaf_op(conn, op)
        m.observe(conn)

    def leaf_op(conn, op):
        kind = op[0]
        n = op[1] if len(op) > 1 else 0
        who = name_of(conn)
        if kind == "read":
            log.append(f"{who}: read crsql_changes")
            conn.execute("SELECT * FROM crsql_changes").fetchall()
        elif kind == "write":
            writable = sorted(set(m.schema) - m.altering)
            if not writable:
                return
            table = pick(writable, n)
            all_cols = m.schema[table]
            # Half the time every column, so the newest one is set often.
            if n & 1:
                cols = list(all_cols)
            else:
                cols = [c for i, c in enumerate(all_cols) if (n >> (i + 1)) & 1] or all_cols[-1:]
            row_id = m.next_id
            m.next_id += 1
            sql = f"INSERT INTO {table} (id, {', '.join(cols)}) VALUES (?, {', '.join('?' for _ in cols)})"
            log.append(f"{who}: {sql} -- id {row_id}")
            conn.execute(sql, [row_id] + [f"v{row_id}{c}" for c in cols])
            m.record(table, row_id, cols)
        elif kind == "update":
            rows = [(t, i) for (t, i, _) in m.writes if t in m.schema and t not in m.altering]
            if not rows:
                return
            table, row_id = pick(rows, n)
            col = pick(m.schema[table], n >> 2)
            log.append(f"{who}: UPDATE {table} SET {col} WHERE id = {row_id}")
            # A value never written before, so the update always changes the cell (cr-sqlite records
            # only changed values) and the cell's col_version must rise.
            m.next_id += 1
            conn.execute(f"UPDATE {table} SET {col} = ? WHERE id = ?", (f"u{m.next_id}", row_id))
            m.record(table, row_id, [col])
        elif kind == "add_column":
            alterable = sorted(set(m.schema) - m.altering)
            if not alterable:
                return
            table = pick(alterable, n)
            col = m.name("c")
            log.append(f"{who}: add column {table}.{col}")
            conn.execute(f"SELECT crsql_begin_alter('{table}')")
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
            conn.execute(f"SELECT crsql_commit_alter('{table}')")
            m.schema[table].append(col)
        elif kind == "add_crr":
            table = m.name("t")
            cols = [m.name("c") for _ in range(1 + n % 2)]
            log.append(f"{who}: add crr {table}({', '.join(cols)})")
            conn.execute(f"CREATE TABLE {table} (id PRIMARY KEY NOT NULL, {', '.join(cols)})")
            conn.execute(f"SELECT crsql_as_crr('{table}')")
            m.schema[table] = cols
        elif kind == "as_table":
            # Downgrade a CRR other than t0 (so one always remains).
            downgradable = sorted(set(m.schema) - m.altering - {"t0"})
            if not downgradable:
                return
            table = pick(downgradable, n)
            log.append(f"{who}: crsql_as_table('{table}')")
            conn.execute(f"SELECT crsql_as_table('{table}')")
            del m.schema[table]
        elif kind == "plain_ddl":
            for _ in range(1 + n):
                table = m.name("plain")
                log.append(f"{who}: CREATE TABLE {table} (x)")
                conn.execute(f"CREATE TABLE {table} (x)")
            m.plain_ddl()

    def block(ops):
        for op in ops:
            if op[0] == "savepoint":
                _, inner, end = op
                sp = f"s{len(m.tx)}"
                log.append(f"A: SAVEPOINT {sp}")
                a.execute(f"SAVEPOINT {sp}")
                m.savepoint()
                block(inner)
                if end == "rollback_to":
                    log.append(f"A: ROLLBACK TO {sp}")
                    a.execute(f"ROLLBACK TO {sp}")
                    m.rollback_to()
                    m.observe(a)
                log.append(f"A: RELEASE {sp}")
                a.execute(f"RELEASE {sp}")
                m.release()
            elif op[0] == "alter_window":
                _, n, inner, end = op
                table = pick(sorted(set(m.schema) - m.altering), n)
                col = m.name("c")
                log.append(f"A: crsql_begin_alter('{table}'); ALTER TABLE {table} ADD COLUMN {col}")
                a.execute(f"SELECT crsql_begin_alter('{table}')")
                m.savepoint()
                a.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
                m.schema[table].append(col)
                m.altering.add(table)
                for leaf_op in inner:
                    leaf(a, leaf_op)
                m.altering.discard(table)
                if end == "commit":
                    log.append(f"A: crsql_commit_alter('{table}')")
                    a.execute(f"SELECT crsql_commit_alter('{table}')")
                    m.release()
                else:
                    log.append("A: ROLLBACK TO alter_crr; RELEASE alter_crr")
                    a.execute("ROLLBACK TO alter_crr")
                    a.execute("RELEASE alter_crr")
                    m.rollback_to()
                    m.release()
                    m.observe(a)
            else:
                leaf(a, op)

    for step in steps:
        if step[0] == "A_tx":
            _, ops, end = step
            log.append("A: BEGIN")
            a.execute("BEGIN")
            m.begin()
            block(ops)
            log.append(f"A: {end.upper()}")
            a.execute(end.upper())
            m.commit() if end == "commit" else m.rollback()
            m.observe(a)
        elif step[0] == "B_tx":
            _, ops, end = step
            log.append("B: BEGIN")
            b.execute("BEGIN")
            m.begin()
            for op in ops:
                leaf(b, op)
            log.append(f"B: {end.upper()}")
            b.execute(end.upper())
            m.commit() if end == "commit" else m.rollback()
            m.observe(b)
        elif step[0] == "A":
            leaf(a, step[1])
        else:
            leaf(b, step[1])

    check(path, m, a, log)
    close(a)
    close(b)


def check(path, m, a, log):
    fresh = open_conn(path)
    try:
        fresh.execute("SELECT count(*) FROM crsql_changes").fetchone()
    except sqlite3.Error as e:
        raise AssertionError(f"a fresh connection cannot read crsql_changes: {e}")

    for table, cols in m.schema.items():
        stray = {
            r[0]
            for r in fresh.execute(f"SELECT DISTINCT col_name FROM {table}__crsql_clock").fetchall()
        } - set(cols) - {"-1"}
        assert not stray, f"{table}__crsql_clock has entries for columns that do not exist: {stray}"

    # Every committed write of a cell must have been recorded: the cell has a clock entry, and its
    # col_version is at least the number of committed writes to it (each changed the value).
    counts = {}
    for table, row_id, col in m.writes:
        if table in m.schema and col in m.schema[table]:
            counts[(table, row_id, col)] = counts.get((table, row_id, col), 0) + 1
    missing = []
    for (table, row_id, col), writes in sorted(counts.items()):
        found = fresh.execute(
            'SELECT col_version FROM crsql_changes WHERE "table" = ? AND pk = crsql_pack_columns(?) AND cid = ?',
            (table, row_id, col),
        ).fetchone()
        if not found or found[0] < writes:
            missing.append((table, row_id, col, writes, found and found[0]))
    assert not missing, f"writes with no clock entry, or too low a col_version (cell, writes, col_version): {missing}"
    close(fresh)


steps_strategy = st.lists(STEP, min_size=1, max_size=8)


# The default run is the same 5,000 sequences every time (a regression guard, stable in CI). To search
# for new ones, set STALE_TABLE_INFO_EXAMPLES, which also draws fresh sequences on each run:
#   STALE_TABLE_INFO_EXAMPLES=20000 python -m pytest tests/test_stale_table_info_property.py
EXPLORE = int(os.environ.get("STALE_TABLE_INFO_EXAMPLES", "0"))


@settings(
    max_examples=EXPLORE or 5000,
    deadline=None,
    derandomize=not EXPLORE,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(steps=steps_strategy)
def test_random_sequences_keep_every_clock_entry_right(steps):
    d = tempfile.mkdtemp(prefix="stale_table_info_")
    path = os.path.join(d, "db.db")
    log = []
    m = Model()
    try:
        setup_db(path)
        try:
            run_sequence(path, steps, log, m)
        except (sqlite3.Error, AssertionError) as e:
            if m.residual and m.collision:
                # One of the two shapes the fork README documents as not covered: not a new bug.
                event("failed inside a documented residual")
                reject()
            raise AssertionError(f"{e}\nsequence:\n  " + "\n  ".join(log)) from None
    finally:
        shutil.rmtree(d, ignore_errors=True)
