"""Table info recheck (`e6-table-info-recheck`, the Write-Path-Only Flag; README change 6).

Each connection caches the CRR list and its columns. Before the fix, a READ that loaded the cache set
the per-transaction "already checked" flag, and because SQLite runs no commit or rollback hook for a
transaction that only read, the flag outlived it: the connection's next write trusted the old list.
After another connection added a column, that write recorded no clock entry for the new column
(silent); after another connection added a CRR, an insert into it failed with `table ... not found`.

Every test uses two connections to one database file, in autocommit mode (`isolation_level=None`),
so each transaction is exactly the one written here.

Most tests fail on stock cr-sqlite. Some pass there and guard instead against a bug that an earlier
version of this fix had (each says so): a fix for this cache must keep working in all of them. The
randomized test in `test_stale_table_info_property.py` searches for sequences none of these name.
"""
import pytest
from crsql_correctness import connect, close

COUNTER = "PRAGMA schema_version"


def open_pair(tmp_path):
    path = str(tmp_path / "stale.db")
    a = connect(path)
    a.isolation_level = None
    a.execute("CREATE TABLE t (id PRIMARY KEY NOT NULL, a)")
    a.execute("SELECT crsql_as_crr('t')")
    a.execute("INSERT INTO t VALUES (1, 'one')")
    b = connect(path)
    b.isolation_level = None
    return a, b


def close_all(*conns):
    for c in conns:
        close(c)


def cids(c, table, pk):
    rows = c.execute(
        'SELECT cid FROM crsql_changes WHERE "table" = ? AND pk = crsql_pack_columns(?)',
        (table, pk),
    ).fetchall()
    return {r[0] for r in rows}


def add_column(c, table, column):
    c.execute(f"SELECT crsql_begin_alter('{table}')")
    c.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
    c.execute(f"SELECT crsql_commit_alter('{table}')")


def add_crr(c, table):
    c.execute(f"CREATE TABLE {table} (id PRIMARY KEY NOT NULL, v)")
    c.execute(f"SELECT crsql_as_crr('{table}')")


# The two reads that load the cache: a scan of crsql_changes, and a connection's first use of it
# (the virtual table's connect step), even one that returns no rows.
READS = {
    "scan": "SELECT * FROM crsql_changes",
    "first_use": "SELECT count(*) FROM crsql_changes WHERE 1 = 0",
}


@pytest.mark.parametrize("read", READS.keys())
def test_new_column_from_another_connection_gets_its_clock_entry(tmp_path, read):
    path = str(tmp_path / "stale.db")
    setup = connect(path)
    setup.isolation_level = None
    setup.execute("CREATE TABLE t (id PRIMARY KEY NOT NULL, a)")
    setup.execute("SELECT crsql_as_crr('t')")
    close(setup)

    a = connect(path)
    a.isolation_level = None
    b = connect(path)
    b.isolation_level = None

    a.execute(READS[read]).fetchall()
    add_column(b, "t", "b")
    a.execute("INSERT INTO t (id, a, b) VALUES (2, 'two', 'new')")

    assert cids(a, "t", 2) == {"a", "b"}, "the new column's value has no clock entry"
    close_all(a, b)


@pytest.mark.parametrize("read", READS.keys())
def test_new_crr_from_another_connection_accepts_a_write(tmp_path, read):
    a, b = open_pair(tmp_path)
    a.execute(READS[read]).fetchall()
    add_crr(b, "u")

    a.execute("INSERT INTO u VALUES (1, 'x')")

    assert cids(a, "u", 1) == {"v"}
    close_all(a, b)


def test_a_read_inside_an_explicit_read_transaction_leaves_no_stale_list(tmp_path):
    # An explicit read-only BEGIN ... COMMIT runs no commit hook either.
    a, b = open_pair(tmp_path)
    a.execute("BEGIN")
    a.execute(READS["scan"]).fetchall()
    a.execute("COMMIT")
    add_column(b, "t", "b")

    a.execute("INSERT INTO t (id, a, b) VALUES (2, 'two', 'new')")

    assert cids(a, "t", 2) == {"a", "b"}
    close_all(a, b)


def test_a_merge_that_changes_nothing_leaves_no_stale_list(tmp_path):
    # Re-merging a change the database already has writes nothing. Its insert into crsql_changes
    # still uses the write path's flag, so the transaction must end with a hook that clears it.
    a, b = open_pair(tmp_path)
    change = a.execute(
        "SELECT \"table\", pk, cid, val, col_version, db_version, site_id, cl, seq "
        "FROM crsql_changes WHERE cid = 'a'"
    ).fetchone()
    before = a.execute("SELECT crsql_db_version()").fetchone()[0]
    a.execute(
        'INSERT INTO crsql_changes ("table", pk, cid, val, col_version, db_version, site_id, cl, seq) '
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        change,
    )
    assert a.execute("SELECT crsql_db_version()").fetchone()[0] == before

    add_column(b, "t", "b")
    a.execute("INSERT INTO t (id, a, b) VALUES (2, 'two', 'new')")

    assert cids(a, "t", 2) == {"a", "b"}
    close_all(a, b)


def test_a_new_crr_in_the_same_write_transaction_accepts_a_write(tmp_path):
    a, b = open_pair(tmp_path)
    a.execute("BEGIN")
    a.execute("INSERT INTO t VALUES (2, 'two')")
    add_crr(a, "u")
    a.execute("INSERT INTO u VALUES (1, 'x')")
    a.execute("COMMIT")

    assert cids(a, "u", 1) == {"v"}
    close_all(a, b)


def test_a_new_column_in_the_same_write_transaction_gets_its_clock_entry(tmp_path):
    a, b = open_pair(tmp_path)
    a.execute("BEGIN")
    a.execute("INSERT INTO t VALUES (2, 'two')")
    add_column(a, "t", "b")
    a.execute("INSERT INTO t (id, a, b) VALUES (3, 'three', 'new')")
    a.execute("COMMIT")

    assert cids(a, "t", 3) == {"a", "b"}
    close_all(a, b)


def test_a_rolled_back_schema_change_cannot_hide_a_later_one(tmp_path):
    # Connection A adds column x and reads (its stored counter becomes N), then rolls back (the
    # database's counter returns below N). A reads again. B then adds column y with the same steps,
    # bringing the counter back to N. Compared with `>`, A never reloads after its rollback, keeps
    # the list with x, and its insert setting y records no clock entry for y.
    a, b = open_pair(tmp_path)
    a.execute("BEGIN")
    add_column(a, "t", "x")
    a.execute(READS["scan"]).fetchall()
    rolled_back_counter = a.execute(COUNTER).fetchone()[0]
    a.execute("ROLLBACK")

    a.execute(READS["scan"]).fetchall()
    add_column(b, "t", "y")
    assert b.execute(COUNTER).fetchone()[0] == rolled_back_counter, (
        "the test needs B's change to bring the counter back to the rolled-back value"
    )

    a.execute("INSERT INTO t (id, a, y) VALUES (2, 'two', 'new')")

    assert cids(a, "t", 2) == {"a", "y"}
    close_all(a, b)


def test_bulk_writes_in_one_transaction_all_get_clock_entries(tmp_path):
    # The flag still spares the per-row check inside a write transaction; it must not lose rows.
    a, b = open_pair(tmp_path)
    a.execute(READS["scan"]).fetchall()
    add_column(b, "t", "b")
    a.execute("BEGIN")
    for i in range(2, 202):
        a.execute("INSERT INTO t (id, a, b) VALUES (?, 'x', 'y')", (i,))
    a.execute("COMMIT")

    missing = a.execute(
        "SELECT count(*) FROM t WHERE id >= 2 AND NOT EXISTS ("
        "SELECT 1 FROM crsql_changes c WHERE c.\"table\" = 't' AND c.cid = 'b' "
        "AND c.pk = crsql_pack_columns(t.id))"
    ).fetchone()[0]
    assert missing == 0
    close_all(a, b)


def test_a_rolled_back_savepoint_alter_does_not_leave_a_stale_list(tmp_path):
    # `ROLLBACK TO` undoes a schema change with no commit or rollback hook. A write that set the
    # flag after the alter (its list holds the new column) must not be trusted after the rollback:
    # it would record a clock entry for a column that no longer exists and break crsql_changes.
    a, b = open_pair(tmp_path)
    a.execute("BEGIN")
    a.execute("INSERT INTO t VALUES (2, 'two')")
    a.execute("SAVEPOINT s")
    add_column(a, "t", "b")
    a.execute("INSERT INTO t (id, a, b) VALUES (3, 'three', 'b3')")
    a.execute("ROLLBACK TO s")
    a.execute("RELEASE s")
    a.execute("INSERT INTO t (id, a) VALUES (4, 'four')")
    a.execute("UPDATE t SET a = 'two!' WHERE id = 2")
    a.execute("COMMIT")

    assert cids(a, "t", 4) == {"a"}
    assert a.execute("SELECT count(*) FROM t__crsql_clock WHERE col_name = 'b'").fetchone()[0] == 0
    fresh = connect(str(tmp_path / "stale.db"))
    assert fresh.execute("SELECT count(*) FROM crsql_changes").fetchone()[0] > 0
    close_all(a, b, fresh)


def test_a_rolled_back_savepoint_drop_does_not_lose_a_clock_entry(tmp_path):
    a, b = open_pair(tmp_path)
    add_column(a, "t", "c")
    a.execute("BEGIN")
    a.execute("INSERT INTO t (id, a, c) VALUES (2, 'two', 'c2')")
    a.execute("SAVEPOINT s")
    a.execute("SELECT crsql_begin_alter('t')")
    a.execute("ALTER TABLE t DROP COLUMN c")
    a.execute("SELECT crsql_commit_alter('t')")
    a.execute("INSERT INTO t (id, a) VALUES (3, 'three')")
    a.execute("ROLLBACK TO s")
    a.execute("RELEASE s")
    a.execute("INSERT INTO t (id, a, c) VALUES (4, 'four', 'c4')")
    a.execute("COMMIT")

    assert cids(a, "t", 4) == {"a", "c"}
    close_all(a, b)


def test_a_direct_call_of_a_trigger_function_leaves_no_stale_list(tmp_path):
    # The trigger functions can be called from plain SQL, outside any write transaction. Such a
    # call must not set the flag, or no hook would ever clear it.
    a, b = open_pair(tmp_path)
    with pytest.raises(Exception):
        a.execute("SELECT crsql_after_insert('nope', 1)").fetchall()
    add_column(b, "t", "b")

    a.execute("INSERT INTO t (id, a, b) VALUES (2, 'two', 'new')")

    assert cids(a, "t", 2) == {"a", "b"}
    close_all(a, b)


OPEN_CURSOR_SCRIPT = r"""
import sqlite3, sys
sys.path.insert(0, sys.argv[3])
from crsql_correctness import connect
a = connect(sys.argv[1])
a.isolation_level = None
a.execute("CREATE TABLE t (id PRIMARY KEY NOT NULL, a)")
a.execute("SELECT crsql_as_crr('t')")
for i in range(1, 50):
    a.execute("INSERT INTO t VALUES (?, ?)", (i, str(i)))
if sys.argv[2] == "tx":
    a.execute("BEGIN")
cur = a.execute("SELECT * FROM crsql_changes")
cur.fetchone()
a.execute("CREATE TABLE z (id PRIMARY KEY NOT NULL, x)")
if sys.argv[4] == "crr":
    a.execute("SELECT crsql_as_crr('z')")
try:
    a.execute("SELECT * FROM crsql_changes").fetchall()
    print("second read: ok")
except sqlite3.Error as e:
    print("second read: " + str(e))
try:
    cur.fetchall()
    print("first cursor: ok")
except sqlite3.Error as e:
    print("first cursor: " + str(e))
cur.close()
if sys.argv[2] == "tx":
    a.execute("COMMIT")
print("after close:", a.execute("SELECT count(*) FROM crsql_changes").fetchone()[0])
"""


@pytest.mark.parametrize("mode", ["autocommit", "tx"])
@pytest.mark.parametrize("ddl", ["plain", "crr"])
def test_a_schema_change_while_a_changes_read_is_open_is_an_error_not_a_crash(tmp_path, mode, ddl):
    # Reloading the cached list frees statements an open crsql_changes cursor still uses. A read
    # that would reload while another read is open on the connection must fail cleanly instead,
    # when the synced tables changed ("crr"); a change that leaves them as they were ("plain", a
    # new table that is not a CRR) keeps the cached list, so the read is not refused. Once the open
    # read is closed, reads see the new schema. Run in a child process: before the fix this
    # crashed the process.
    import os, subprocess, sys
    import crsql_correctness

    src = os.path.dirname(os.path.dirname(crsql_correctness.__file__))
    script = tmp_path / "open_cursor.py"
    script.write_text(OPEN_CURSOR_SCRIPT)
    proc = subprocess.run(
        [sys.executable, str(script), str(tmp_path / "c.db"), mode, src, ddl],
        capture_output=True, text=True, timeout=60, cwd=os.getcwd(),
    )

    assert proc.returncode == 0, f"child crashed ({proc.returncode}): {proc.stdout}{proc.stderr}"
    if ddl == "crr":
        assert "second read: schema changed while a crsql_changes read is open" in proc.stdout.replace(
            "second read: crsql - the ", "second read: "
        ), proc.stdout
    else:
        # Not refused. (The second read may still fail with SQLITE_MISUSE: two crsql_changes reads
        # open at once on one connection share cached statements, with or without this fix.)
        assert "schema changed while" not in proc.stdout, proc.stdout
    assert "after close: 49" in proc.stdout, proc.stdout


def test_a_rolled_back_transaction_cannot_hide_a_later_change_by_counter_collision(tmp_path):
    # A rolls back a transaction that added column x and wrote; B then adds column y in the same
    # number of steps, so the schema counter returns to the value A stored inside its rolled-back
    # transaction. A's next write, with no read in between, must still see y.
    a, b = open_pair(tmp_path)
    a.execute("BEGIN")
    add_column(a, "t", "x")
    a.execute("INSERT INTO t (id, a, x) VALUES (5, 'five', 'x5')")
    inside = a.execute(COUNTER).fetchone()[0]
    a.execute("ROLLBACK")
    add_column(b, "t", "y")
    assert b.execute(COUNTER).fetchone()[0] == inside, "the test needs the counters to collide"

    a.execute("INSERT INTO t (id, a, y) VALUES (2, 'two', 'new')")

    assert cids(a, "t", 2) == {"a", "y"}
    assert a.execute("SELECT count(*) FROM t__crsql_clock WHERE col_name = 'x'").fetchone()[0] == 0
    fresh = connect(str(tmp_path / "stale.db"))
    assert fresh.execute("SELECT count(*) FROM crsql_changes").fetchone()[0] > 0
    close_all(a, b, fresh)


def test_a_committed_transaction_with_a_rolled_back_savepoint_cannot_hide_a_later_change(tmp_path):
    # As above, but the alter is undone by ROLLBACK TO (no hook) and the transaction COMMITS.
    a, b = open_pair(tmp_path)
    a.execute("BEGIN")
    a.execute("INSERT INTO t VALUES (2, 'two')")
    a.execute("SAVEPOINT s")
    add_column(a, "t", "x")
    a.execute("INSERT INTO t (id, a, x) VALUES (5, 'five', 'x5')")
    inside = a.execute(COUNTER).fetchone()[0]
    a.execute("ROLLBACK TO s")
    a.execute("RELEASE s")
    a.execute("COMMIT")
    add_column(b, "t", "y")
    assert b.execute(COUNTER).fetchone()[0] == inside, "the test needs the counters to collide"

    a.execute("INSERT INTO t (id, a, y) VALUES (3, 'three', 'new')")

    assert cids(a, "t", 3) == {"a", "y"}
    close_all(a, b)


def test_a_crr_recreated_after_rollback_to_in_one_transaction_gets_its_clock_entries(tmp_path):
    # SAVEPOINT, make u a CRR with one value column, write, ROLLBACK TO, recreate u with two value
    # columns and make it a CRR again: the counter is back at the same value, over a different u.
    a, b = open_pair(tmp_path)
    a.execute("BEGIN")
    a.execute("INSERT INTO t VALUES (2, 'two')")
    a.execute("SAVEPOINT s")
    add_crr(a, "u")
    a.execute("INSERT INTO u VALUES (1, 'x')")
    a.execute("ROLLBACK TO s")
    a.execute("CREATE TABLE u (id PRIMARY KEY NOT NULL, v, w)")
    a.execute("SELECT crsql_as_crr('u')")
    a.execute("INSERT INTO u VALUES (2, 'v2', 'w2')")
    a.execute("RELEASE s")
    a.execute("COMMIT")

    assert cids(a, "u", 2) == {"v", "w"}
    close_all(a, b)


def test_a_refused_commit_alter_keeps_the_callers_earlier_writes(tmp_path):
    # crsql_commit_alter cannot reload while a crsql_changes read is open on the connection. It
    # must then undo only the alteration, not the caller's whole transaction.
    a, b = open_pair(tmp_path)
    a.execute("BEGIN")
    a.execute("INSERT INTO t VALUES (100, 'earlier write')")
    cur = a.execute("SELECT * FROM crsql_changes")
    cur.fetchone()
    a.execute("SELECT crsql_begin_alter('t')")
    a.execute("ALTER TABLE t ADD COLUMN b")
    with pytest.raises(Exception):
        a.execute("SELECT crsql_commit_alter('t')").fetchall()
    cur.close()

    assert a.in_transaction, "the caller's transaction was rolled back"
    a.execute("COMMIT")
    assert a.execute("SELECT a FROM t WHERE id = 100").fetchone() == ("earlier write",)
    assert [r[1] for r in a.execute("PRAGMA table_info(t)")] == ["id", "a"], "the alteration was not undone"
    a.execute("INSERT INTO t VALUES (101, 'after')")
    assert cids(a, "t", 101) == {"a"}
    close_all(a, b)


@pytest.mark.parametrize("then", ["read", "write"])
def test_a_rolled_back_plain_ddl_transaction_cannot_hide_a_later_change(tmp_path, then):
    # No crsql function marks this transaction: A runs plain DDL, reads (storing the raised
    # counter), and rolls back. B then adds a column in exactly as many schema steps, so the
    # counter returns to the value A stored. A's next write must still see the new column.
    probe = connect(str(tmp_path / "probe.db"))
    probe.execute("CREATE TABLE t (id PRIMARY KEY NOT NULL, a)")
    probe.execute("SELECT crsql_as_crr('t')")
    before = probe.execute(COUNTER).fetchone()[0]
    add_column(probe, "t", "y")
    steps = probe.execute(COUNTER).fetchone()[0] - before
    close(probe)

    a, b = open_pair(tmp_path)
    a.execute("BEGIN")
    for i in range(steps):
        a.execute(f"CREATE TABLE q{i} (x)")
    # A write here is the transaction's first, so the write path must keep the mark its own check
    # set, not overwrite it with "checked".
    if then == "read":
        a.execute(READS["scan"]).fetchall()
    else:
        a.execute("INSERT INTO t VALUES (9, 'nine')")
    inside = a.execute(COUNTER).fetchone()[0]
    a.execute("ROLLBACK")
    add_column(b, "t", "y")
    assert b.execute(COUNTER).fetchone()[0] == inside, "the test needs the counters to collide"

    a.execute("INSERT INTO t (id, a, y) VALUES (2, 'two', 'new')")

    assert cids(a, "t", 2) == {"a", "y"}
    close_all(a, b)


def test_a_rolled_back_alter_on_the_same_connection_leaves_crsql_changes_readable(tmp_path):
    # Found by the randomized test (`test_stale_table_info_property.py`); fails on the unfixed code.
    # A migration that adds a column and then rolls back left this connection's list holding the
    # column, so its next write recorded a clock entry for a column that does not exist, and
    # crsql_changes could no longer be read on any connection.
    a, b = open_pair(tmp_path)
    a.execute("BEGIN")
    add_column(a, "t", "x")
    a.execute("ROLLBACK")

    a.execute("INSERT INTO t VALUES (2, 'two')")

    assert cids(a, "t", 2) == {"a"}
    fresh = connect(str(tmp_path / "stale.db"))
    assert fresh.execute("SELECT count(*) FROM crsql_changes").fetchone()[0] > 0
    close_all(a, b, fresh)


@pytest.mark.parametrize("inside", ["read", "write_other_crr"])
def test_an_abandoned_alter_leaves_no_stale_list(tmp_path, inside):
    # Between crsql_begin_alter and an abandoning ROLLBACK TO, a read, or a write to another CRR,
    # reloads the list with the new column. The write path must not trust it after the rollback.
    a, b = open_pair(tmp_path)
    add_crr(a, "u")
    a.execute("BEGIN")
    a.execute("INSERT INTO t VALUES (2, 'two')")
    a.execute("SELECT crsql_begin_alter('t')")
    a.execute("ALTER TABLE t ADD COLUMN x")
    if inside == "read":
        a.execute("SELECT count(*) FROM crsql_changes").fetchall()
    else:
        a.execute("INSERT INTO u VALUES (1, 'u1')")
    a.execute("ROLLBACK TO alter_crr")
    a.execute("RELEASE alter_crr")
    a.execute("INSERT INTO t VALUES (3, 'three')")
    a.execute("COMMIT")

    assert cids(a, "t", 3) == {"a"}
    assert a.execute("SELECT count(*) FROM t__crsql_clock WHERE col_name = 'x'").fetchone()[0] == 0
    fresh = connect(str(tmp_path / "stale.db"))
    assert fresh.execute("SELECT count(*) FROM crsql_changes").fetchone()[0] > 0
    close_all(a, b, fresh)


def test_plain_ddl_undone_by_rollback_to_then_committed_cannot_hide_a_later_change(tmp_path):
    # A stores the counter raised by plain DDL inside a savepoint, undoes the DDL with ROLLBACK TO
    # and commits. B then adds a column in as many steps, so the counter returns to A's value.
    probe = connect(str(tmp_path / "probe.db"))
    probe.execute("CREATE TABLE t (id PRIMARY KEY NOT NULL, a)")
    probe.execute("SELECT crsql_as_crr('t')")
    before = probe.execute(COUNTER).fetchone()[0]
    add_column(probe, "t", "y")
    steps = probe.execute(COUNTER).fetchone()[0] - before
    close(probe)

    a, b = open_pair(tmp_path)
    a.execute("BEGIN")
    a.execute("SAVEPOINT s")
    for i in range(steps):
        a.execute(f"CREATE TABLE q{i} (x)")
    a.execute(READS["scan"]).fetchall()
    inside = a.execute(COUNTER).fetchone()[0]
    a.execute("ROLLBACK TO s")
    a.execute("RELEASE s")
    a.execute("COMMIT")
    add_column(b, "t", "y")
    assert b.execute(COUNTER).fetchone()[0] == inside, "the test needs the counters to collide"

    a.execute("INSERT INTO t (id, a, y) VALUES (2, 'two', 'new')")

    assert cids(a, "t", 2) == {"a", "y"}
    close_all(a, b)


def test_transactions_after_a_schema_change_cost_what_they_did_before(tmp_path):
    # A schema change makes the stored counter suspect once. If re-reading a suspect value that the
    # counter still equals counted as adopting a new one, every later write transaction would mark
    # itself, make the value suspect again at its end, and reload the whole CRR list: measured at
    # about 25 times slower with 63 CRRs. Compared in one process, before and after an alter, with
    # a generous bound so a busy machine does not fail it.
    import time

    setup = connect(str(tmp_path / "perf.db"))
    setup.isolation_level = None
    for i in range(63):
        setup.execute(f"CREATE TABLE p{i} (id PRIMARY KEY NOT NULL, a, b)")
        setup.execute(f"SELECT crsql_as_crr('p{i}')")
    close(setup)
    # A fresh connection whose first look at the schema is a read, outside any transaction.
    c = connect(str(tmp_path / "perf.db"))
    c.isolation_level = None
    c.execute("SELECT count(*) FROM crsql_changes").fetchone()

    def run(start, end):
        t = time.perf_counter()
        for i in range(start, start + 300):
            c.execute("BEGIN")
            c.execute("INSERT INTO p0 VALUES (?, 1, 2)", (i,))
            c.execute(end)
        return time.perf_counter() - t

    run(0, "COMMIT")  # warm up
    before = run(1000, "COMMIT") + run(2000, "ROLLBACK")
    c.execute("BEGIN")
    add_column(c, "p1", "c")
    c.execute("COMMIT")
    after = run(3000, "COMMIT") + run(4000, "ROLLBACK")

    assert after < 5 * before, f"{after:.3f}s after the alter, {before:.3f}s before"
    close(c)



def test_downgrading_crrs_in_a_rolled_back_transaction_cannot_hide_a_later_change(tmp_path):
    # Found by the fourth review against an earlier version of this fix (which did not mark for
    # crsql_as_table); stock cr-sqlite fails it too. Twice, A downgrades two CRRs, writes and rolls
    # back; B then adds a column and pads the counter with plain tables to A's value.
    a, b = open_pair(tmp_path)
    add_crr(a, "u")
    add_crr(a, "w")
    inside = None
    for i in (1, 2):
        a.execute("BEGIN")
        a.execute("SELECT crsql_as_table('u')")
        a.execute("SELECT crsql_as_table('w')")
        inside = a.execute(COUNTER).fetchone()[0]
        a.execute(f"INSERT INTO t VALUES ({10 + i}, 'x')")
        a.execute("ROLLBACK")
    add_column(b, "t", "y")
    pad = 0
    while b.execute(COUNTER).fetchone()[0] < inside:
        b.execute(f"CREATE TABLE pad{pad} (x)")
        pad += 1
    assert b.execute(COUNTER).fetchone()[0] == inside, "the test needs the counters to collide"

    a.execute("INSERT INTO t (id, a, y) VALUES (3, 'three', 'new')")
    a.execute("INSERT INTO u VALUES (5, 'still a crr')")

    assert cids(a, "t", 3) == {"a", "y"}
    assert cids(a, "u", 5) == {"v"}
    close_all(a, b)


@pytest.mark.parametrize("start", [-100, 2147483640])
def test_a_negative_or_maximal_schema_counter_still_detects_a_rolled_back_change(tmp_path, start):
    # SQLite's schema counter is a 32-bit value and reads as negative from 2^31 on. An earlier
    # version of this fix encoded "suspect" in the sign of the stored value, which broke for a
    # negative counter and overflowed at the maximum. Same collision as
    # test_a_rolled_back_transaction_cannot_hide_a_later_change_by_counter_collision.
    a, b = open_pair(tmp_path)
    a.execute(f"PRAGMA schema_version = {start}")
    a.execute("BEGIN")
    add_column(a, "t", "x")
    a.execute("INSERT INTO t (id, a, x) VALUES (5, 'five', 'x5')")
    inside = a.execute(COUNTER).fetchone()[0]
    a.execute("ROLLBACK")
    add_column(b, "t", "y")
    assert b.execute(COUNTER).fetchone()[0] == inside, "the test needs the counters to collide"

    a.execute("INSERT INTO t (id, a, y) VALUES (2, 'two', 'new')")

    assert cids(a, "t", 2) == {"a", "y"}
    close_all(a, b)


def test_a_commit_alter_that_cannot_commit_leaves_no_transaction_open(tmp_path):
    # Found by the fifth review against an earlier version of this fix; passes on stock. In
    # rollback-journal mode, crsql_begin_alter in autocommit makes its savepoint the outermost, so
    # crsql_commit_alter's RELEASE is a commit and fails with SQLITE_BUSY while a reader holds a
    # shared lock. The failure must not leave the connection inside a transaction it never opened.
    import sqlite3

    path = str(tmp_path / "busy.db")
    a = connect(path)
    a.isolation_level = None
    a.execute("PRAGMA journal_mode = DELETE")
    a.execute("PRAGMA busy_timeout = 0")  # fail at once on the reader's lock, not after 5 s
    a.execute("CREATE TABLE t (id PRIMARY KEY NOT NULL, a)")
    a.execute("SELECT crsql_as_crr('t')")
    a.execute("INSERT INTO t VALUES (1, 'one')")
    reader = sqlite3.connect(path, isolation_level=None, timeout=0)

    a.execute("SELECT crsql_begin_alter('t')")
    a.execute("ALTER TABLE t ADD COLUMN c")
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM t").fetchall()
    with pytest.raises(sqlite3.Error) as e:
        a.execute("SELECT crsql_commit_alter('t')").fetchall()

    assert not a.in_transaction, "the failed crsql_commit_alter left a transaction open"
    # The RELEASE's own code, so a caller that retries on SQLITE_BUSY can (it was SQLITE_ERROR).
    assert e.value.sqlite_errorcode == 5, e.value.sqlite_errorcode
    reader.execute("COMMIT")
    reader.close()
    other = connect(path)
    other.execute("INSERT INTO t (id, a) VALUES (5, 'not blocked')")
    other.commit()
    close(other)
    assert [r[1] for r in a.execute("PRAGMA table_info(t)")] == ["id", "a"]
    close(a)


def test_a_failed_schema_function_keeps_the_callers_earlier_writes(tmp_path):
    # Found by the sixth review; stock fails it too. crsql_as_table fails while a crsql_changes read
    # holds its clock table, and its error path ran a bare ROLLBACK: the caller's earlier insert was
    # gone and its COMMIT reported "no transaction is active".
    a, b = open_pair(tmp_path)
    add_crr(a, "u")
    a.execute("BEGIN")
    a.execute("INSERT INTO t VALUES (2, 'keep me')")
    a.execute("INSERT INTO u VALUES (1, 'x')")
    cur = a.execute("SELECT * FROM crsql_changes")
    cur.fetchone()
    with pytest.raises(Exception):
        a.execute("SELECT crsql_as_table('u')").fetchall()
    assert a.in_transaction, "the caller's transaction was rolled back"
    cur.fetchall()
    cur.close()
    a.execute("COMMIT")
    assert a.execute("SELECT a FROM t WHERE id = 2").fetchone() == ("keep me",)
    close_all(a, b)


@pytest.mark.parametrize("fn", ["as_crr", "as_table"])
def test_a_schema_function_that_cannot_commit_leaves_no_transaction_open(tmp_path, fn):
    # Found by the sixth review; stock fails it too. Called in autocommit in rollback-journal mode,
    # the function's own savepoint is the outermost, so its RELEASE is a commit and fails with
    # SQLITE_BUSY while another connection reads. That must not leave the connection inside a
    # transaction it never opened, holding the lock (crsql_as_table even reported success).
    import sqlite3

    path = str(tmp_path / "strand.db")
    a = connect(path)
    a.isolation_level = None
    a.execute("PRAGMA journal_mode = DELETE")
    a.execute("PRAGMA busy_timeout = 0")  # fail at once on the reader's lock, not after 5 s
    a.execute("CREATE TABLE t (id PRIMARY KEY NOT NULL, a)")
    a.execute("SELECT crsql_as_crr('t')")
    a.execute("CREATE TABLE u (id PRIMARY KEY NOT NULL, v)")
    a.execute("CREATE TABLE plain (x)")
    a.execute("INSERT INTO plain VALUES (1), (2)")
    reader = sqlite3.connect(path, isolation_level=None, timeout=0)
    cur = reader.execute("SELECT x FROM plain")
    cur.fetchone()

    sql = {"as_crr": "SELECT crsql_as_crr('u')", "as_table": "SELECT crsql_as_table('t')"}[fn]
    with pytest.raises(Exception):
        a.execute(sql).fetchall()
    assert not a.in_transaction, "the failed call left a transaction open"

    cur.fetchall()
    reader.close()
    other = sqlite3.connect(path, isolation_level=None, timeout=0)
    other.execute("INSERT INTO plain VALUES (9)")
    other.close()
    close(a)


CLOSE_SCRIPT = r"""
import gc, sys
sys.path.insert(0, sys.argv[3])
from crsql_correctness import connect
a = connect(sys.argv[1])
a.isolation_level = None
a.execute("PRAGMA journal_mode = WAL")
a.execute("CREATE TABLE t0 (id PRIMARY KEY NOT NULL, c0)")
a.execute("SELECT crsql_as_crr('t0')")
for i in range(5):
    a.execute("INSERT INTO t0 VALUES (?, ?)", (i, "x"))
a.execute("BEGIN")
cur = a.execute("SELECT * FROM crsql_changes")
cur.fetchone()
variant = sys.argv[2]
if variant == "close":
    a.close(); del cur; gc.collect()
elif variant == "finalize_close":
    a.execute("SELECT crsql_finalize()"); a.close(); del cur; gc.collect()
elif variant == "finalize_then_cursor":
    a.execute("SELECT crsql_finalize()")
    try:
        cur.fetchall()
    except Exception:
        pass
    del cur; gc.collect(); a.close()
elif variant == "del_conn_first":
    del a; gc.collect(); del cur; gc.collect()
print("survived")
"""


@pytest.mark.parametrize("variant", ["close", "finalize_close", "finalize_then_cursor", "del_conn_first"])
def test_closing_or_finalizing_with_a_changes_read_open_does_not_crash(tmp_path, variant):
    # Found by the sixth review; stock crashes too. crsql_finalize (which the close hook runs)
    # finalizes the cached statements, and the open read then reset one of them. In a child
    # process, so a crash fails the test.
    import os, subprocess, sys
    import crsql_correctness

    src = os.path.dirname(os.path.dirname(crsql_correctness.__file__))
    script = tmp_path / "close.py"
    script.write_text(CLOSE_SCRIPT)
    proc = subprocess.run(
        [sys.executable, str(script), str(tmp_path / "c.db"), variant, src],
        capture_output=True, text=True, timeout=60, cwd=os.getcwd(),
    )
    assert proc.returncode == 0 and "survived" in proc.stdout, (
        f"child exited {proc.returncode}: {proc.stdout}{proc.stderr}"
    )


def test_a_refused_write_reports_why(tmp_path):
    # The refusal's message must reach the caller through the write path, not only a result code.
    a, b = open_pair(tmp_path)
    for i in range(10, 20):  # enough rows that the read below stays open (sqlite3 reads one ahead)
        a.execute("INSERT INTO t VALUES (?, 'r')", (i,))
    a.execute("BEGIN")
    cur = a.execute("SELECT * FROM crsql_changes")
    cur.fetchone()
    add_crr(a, "u")
    with pytest.raises(Exception) as e:
        a.execute("INSERT INTO t VALUES (2, 'two')")
    assert "schema changed while a crsql_changes read is open" in str(e.value), str(e.value)
    cur.close()
    a.execute("ROLLBACK")
    close_all(a, b)


def _pks_table_that_raises(c):
    # A t__crsql_pks table whose inserts fail, so the backfill inside crsql_as_crr or
    # crsql_commit_alter fails part way (as a constraint error or a full disk would).
    c.execute("CREATE TRIGGER boom BEFORE INSERT ON t__crsql_pks BEGIN SELECT RAISE(ABORT, 'boom'); END")


def test_a_failed_backfill_in_as_crr_keeps_the_callers_earlier_writes(tmp_path):
    # Found by the seventh review; stock fails it too. The backfill's error path ran a bare
    # ROLLBACK, so crsql_as_crr took the caller's whole transaction with it.
    c = connect(str(tmp_path / "bf.db"))
    c.isolation_level = None
    c.execute("CREATE TABLE other (x)")
    c.execute("CREATE TABLE t (id PRIMARY KEY NOT NULL, a)")
    c.execute("INSERT INTO t VALUES (1, 2)")
    c.execute('CREATE TABLE "t__crsql_pks" (__crsql_key INTEGER PRIMARY KEY, "id")')
    _pks_table_that_raises(c)
    c.execute("BEGIN")
    c.execute("INSERT INTO other VALUES (42)")
    with pytest.raises(Exception):
        c.execute("SELECT crsql_as_crr('t')").fetchall()
    assert c.in_transaction, "the caller's transaction was rolled back"
    assert c.execute("SELECT x FROM other").fetchall() == [(42,)]
    c.execute("COMMIT")
    close(c)


def test_a_failed_backfill_in_commit_alter_keeps_the_callers_writes_and_savepoint(tmp_path):
    # Found by the seventh review; stock fails it too.
    c = connect(str(tmp_path / "bf.db"))
    c.isolation_level = None
    c.execute("CREATE TABLE other (x)")
    c.execute("CREATE TABLE t (id PRIMARY KEY NOT NULL, a)")
    c.execute("SELECT crsql_as_crr('t')")
    c.execute("INSERT INTO t VALUES (1, 2)")
    _pks_table_that_raises(c)
    c.execute("BEGIN")
    c.execute("INSERT INTO other VALUES (42)")
    c.execute("SAVEPOINT mine")
    c.execute("INSERT INTO other VALUES (43)")
    c.execute("SELECT crsql_begin_alter('t')")
    c.execute("ALTER TABLE t ADD COLUMN b DEFAULT 5")
    c.execute("INSERT INTO t VALUES (7, 7, 7)")
    with pytest.raises(Exception):
        c.execute("SELECT crsql_commit_alter('t')").fetchall()
    assert c.in_transaction, "the caller's transaction was rolled back"
    c.execute("RELEASE mine")  # the caller's savepoint is still there
    assert c.execute("SELECT x FROM other ORDER BY x").fetchall() == [(42,), (43,)]
    c.execute("COMMIT")
    close(c)


def test_a_failed_automigrate_undoes_only_its_own_work(tmp_path):
    # Found while fixing the seventh review's backfill finding. The desired schema applies, then
    # fails part way; automigrate returned early and left its savepoint (and the half-applied
    # schema) open inside the caller's transaction.
    c = connect(str(tmp_path / "am.db"))
    c.isolation_level = None
    c.execute("CREATE TABLE other (x)")
    c.execute("BEGIN")
    c.execute("INSERT INTO other VALUES (42)")
    # `IF NOT EXISTS`, so the local run of the desired schema gets as far as creating zz before
    # crsql_as_crr('nosuch') fails, and the undo has real work to take back.
    schema = (
        "CREATE TABLE IF NOT EXISTS other (x); CREATE TABLE IF NOT EXISTS zz (id PRIMARY KEY NOT NULL, a); "
        "SELECT crsql_as_crr('zz'); SELECT crsql_as_crr('nosuch');"
    )
    with pytest.raises(Exception):
        c.execute("SELECT crsql_automigrate(?)", (schema,)).fetchall()
    assert c.in_transaction
    assert c.execute("SELECT x FROM other").fetchall() == [(42,)]
    assert c.execute("SELECT count(*) FROM sqlite_master WHERE name = 'zz'").fetchone()[0] == 0
    with pytest.raises(Exception):
        c.execute("RELEASE automigrate_tables")  # no savepoint left behind
    c.execute("COMMIT")
    close(c)



def test_a_failed_automigrate_cleanup_leaves_no_savepoint_open(tmp_path):
    # Found by the focused review of the seventh round's changes; stock fails it too. The optional
    # second argument (cleanup SQL, run on the in-memory database) failed after the savepoint was
    # opened, and the function returned with it still open.
    c = connect(str(tmp_path / "amc.db"))
    c.isolation_level = None
    with pytest.raises(Exception):
        c.execute(
            "SELECT crsql_automigrate(?, ?)",
            ("CREATE TABLE IF NOT EXISTS foo (id PRIMARY KEY NOT NULL, a);", "SELECT * FROM nosuch_cleanup"),
        ).fetchall()
    assert not c.in_transaction, "the failed automigrate left its savepoint (a transaction) open"
    # Undone, not kept: a RELEASE would also close the transaction, but keep the migration.
    assert c.execute("SELECT count(*) FROM sqlite_master WHERE name = 'foo'").fetchone()[0] == 0
    close(c)



# The savepoint audit (ninth review): every place the fork opens a savepoint was traced to its
# exits; these are the last paths of that class it found, each verified on stock too.


def _keep_table_in_a_transaction(c):
    c.execute("CREATE TABLE IF NOT EXISTS keep (x)")
    c.execute("BEGIN")
    c.execute("INSERT INTO keep VALUES (1)")


def _assert_caller_transaction_intact(c):
    assert c.in_transaction, "the caller's transaction was rolled back"
    assert c.execute("SELECT count(*) FROM keep").fetchone()[0] == 1
    c.execute("COMMIT")


def test_a_failed_fract_as_ordered_keeps_the_callers_earlier_writes(tmp_path):
    c = connect(str(tmp_path / "fr.db"))
    c.isolation_level = None
    c.execute("CREATE TABLE t (id PRIMARY KEY, ord)")
    c.execute("CREATE TABLE t_fractindex (z)")  # makes the view creation fail
    _keep_table_in_a_transaction(c)
    with pytest.raises(Exception):
        c.execute("SELECT crsql_fract_as_ordered('t', 'ord')").fetchall()
    _assert_caller_transaction_intact(c)
    close(c)


def test_a_fract_as_ordered_that_cannot_commit_leaves_no_transaction_open(tmp_path):
    import sqlite3

    path = str(tmp_path / "frb.db")
    c = connect(path)
    c.isolation_level = None
    c.execute("PRAGMA journal_mode = DELETE")
    c.execute("PRAGMA busy_timeout = 0")
    c.execute("CREATE TABLE t (id PRIMARY KEY, ord)")
    c.execute("CREATE TABLE plain (x)")
    c.execute("INSERT INTO plain VALUES (1), (2)")
    reader = sqlite3.connect(path, isolation_level=None, timeout=0)
    cur = reader.execute("SELECT x FROM plain")
    cur.fetchone()
    with pytest.raises(Exception):
        c.execute("SELECT crsql_fract_as_ordered('t', 'ord')").fetchall()
    assert not c.in_transaction, "the failed call left a transaction open (stock reported success)"
    cur.fetchall()
    reader.close()
    close(c)


@pytest.mark.parametrize("how", ["no_begin_alter", "caller_rolled_back_past_begin_alter"])
def test_a_commit_alter_without_its_alteration_savepoint_keeps_the_callers_transaction(tmp_path, how):
    # Stock, and earlier versions of this fix, fell back to a full ROLLBACK when the `alter_crr`
    # savepoint was missing, discarding the caller's transaction. A retry after a failed
    # crsql_commit_alter is one way to get there.
    c = connect(str(tmp_path / "ca.db"))
    c.isolation_level = None
    c.execute("CREATE TABLE t (id PRIMARY KEY NOT NULL, v)")
    c.execute("SELECT crsql_as_crr('t')")
    _keep_table_in_a_transaction(c)
    if how == "caller_rolled_back_past_begin_alter":
        c.execute("SAVEPOINT s")
        c.execute("SELECT crsql_begin_alter('t')")
        c.execute("ROLLBACK TO s")
        c.execute("RELEASE s")
    with pytest.raises(Exception):
        c.execute("SELECT crsql_commit_alter('t')").fetchall()
    _assert_caller_transaction_intact(c)
    # The table is still a working CRR.
    c.execute("INSERT INTO t VALUES (1, 'v')")
    assert cids(c, "t", 1) == {"v"}
    close(c)


def test_an_automigrate_that_fails_on_the_local_database_reports_an_error(tmp_path):
    # It read the error from its in-memory database, which reported "not an error", so the
    # caller saw success while the migration had been undone.
    c = connect(str(tmp_path / "aml.db"))
    c.isolation_level = None
    c.execute("CREATE TABLE q (a PRIMARY KEY NOT NULL, b)")
    c.execute("CREATE INDEX qb ON q (b)")
    _keep_table_in_a_transaction(c)
    with pytest.raises(sqlite3_error()) as e:
        c.execute(
            "SELECT crsql_automigrate('CREATE TABLE IF NOT EXISTS keep (x); "
            "CREATE TABLE IF NOT EXISTS q (a PRIMARY KEY NOT NULL);')"
        ).fetchall()
    assert "not an error" not in str(e.value), str(e.value)
    _assert_caller_transaction_intact(c)
    close(c)


def sqlite3_error():
    import sqlite3

    return sqlite3.Error
