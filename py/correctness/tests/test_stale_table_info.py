"""Table info recheck (`e6-table-info-recheck`, the Write-Path-Only Flag; README change 6).

Each connection caches the CRR list and its columns. Before the fix, a READ that loaded the cache set
the per-transaction "already checked" flag, and because SQLite runs no commit or rollback hook for a
transaction that only read, the flag outlived it: the connection's next write trusted the old list.
After another connection added a column, that write recorded no clock entry for the new column
(silent); after another connection added a CRR, an insert into it failed with `table ... not found`.

Every test uses two connections to one database file, in autocommit mode (`isolation_level=None`),
so each transaction is exactly the one written here.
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
a.execute("CREATE TABLE z (x)")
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
def test_a_schema_change_while_a_changes_read_is_open_is_an_error_not_a_crash(tmp_path, mode):
    # Reloading the cached list frees statements an open crsql_changes cursor still uses. A read
    # that would reload while another read is open on the connection must fail cleanly instead;
    # once the open read is closed, reads see the new schema. Run in a child process: before the
    # fix this crashed the process.
    import os, subprocess, sys
    import crsql_correctness

    src = os.path.dirname(os.path.dirname(crsql_correctness.__file__))
    script = tmp_path / "open_cursor.py"
    script.write_text(OPEN_CURSOR_SCRIPT)
    proc = subprocess.run(
        [sys.executable, str(script), str(tmp_path / "c.db"), mode, src],
        capture_output=True, text=True, timeout=60, cwd=os.getcwd(),
    )

    assert proc.returncode == 0, f"child crashed ({proc.returncode}): {proc.stdout}{proc.stderr}"
    assert "second read: " in proc.stdout and "schema changed while a crsql_changes read is open" in proc.stdout, proc.stdout
    assert "after close: 49" in proc.stdout, proc.stdout
