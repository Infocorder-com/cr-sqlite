// The sha of the commit that this version of crsqlite was built from.
pub const SHA: &'static str = core::env!("CRSQLITE_COMMIT_SHA");

// A build-provenance marker for the Infocorder fork, exposed as `crsql_build_id()`.
// Its mere presence proves the loaded NIF is this fork's build: upstream cr-sqlite
// has no `crsql_build_id()` function, so the host can tell the statically-linked
// fork build (which carries the E1 file-descriptor-release-on-close fix) apart from
// an upstream fallback that answers `crsql_db_version()` / `crsql_sha()` identically.
// The tag identifies the feature set; the sha identifies the commit.
//
// The tag is a `+`-joined, cumulative capability list, so BUILD_ID always stays two
// space-separated fields (tag, sha) and a host gates on its own token with a substring
// match -- adding a capability never breaks an existing gate.
//   e1-fd-close      file descriptors released on connection close
//                    (docs/OPTION_B_CRSQLITE_CLOSE_FD_FIX.md)
//   e2-tbl-pushdown  `crsql_changes WHERE "table" = ?` is pushed into the clock union,
//                    bounding a table-scoped read by that table's own clock
//                    (docs/CRSQL_CHANGES_TABLE_FILTER_PUSHDOWN.md, Release A)
//   e3-tbl-collate-gate
//                    that pushdown is declined when SQLite would compare the
//                    `table` constraint under a non-BINARY collation, so
//                    `WHERE "table" = 'X' COLLATE NOCASE` is answered correctly
//                    instead of being pruned under BINARY (Release B)
//   e4-init-atomic   extension init is one atomic transaction, a Half-Initialized
//                    Database (empty `crsql_master`, no cr-sqlite state) is healed,
//                    and opens through `sqlite3_crsqlite_autoext_init` wait up to
//                    2 s in total for a competing connection
//                    (docs/CRSQLITE_INIT_RACE_FIX.md). The token does NOT show
//                    which entry point a host registered.
//   e5-merge-validation
//                    a peer's change merged through `crsql_changes` is refused
//                    with SQLITE_ERROR, before anything is written, when its
//                    packed primary key has the wrong column count (Packed PK
//                    Arity Check) or a col_version, db_version, cl or seq is
//                    outside 0..=2^53 (Merge Counter Bound); a NUL in a peer's
//                    table name no longer turns the error into SQLITE_NOMEM
//                    (Error Message NUL Escape). docs/CRSQLITE_INIT_RACE_FIX.md,
//                    "Merge Input Validation".
//   e6-table-info-recheck
//                    a connection's cached CRR list is checked against the schema
//                    counter on every read, and the per-transaction "already
//                    checked" flag is set and honoured only by writes inside a
//                    write transaction (Write-Path-Only Flag), so a read can no
//                    longer leave a stale list for the connection's next write
//                    after another connection changed the schema; a transaction
//                    that changed a schema or saw a new counter value rechecks on
//                    every write (covering `ROLLBACK TO`), and its stored counter
//                    becomes suspect when it ends (the counter can return to an old
//                    value over a different schema); a reload that would change the list while
//                    another `crsql_changes` read is open is refused instead of
//                    freeing its statements.
//                    README.md, change 6.
//   e7-readonly-reopen
//                    init creates each site-id trigger only when it is missing,
//                    so a complete file opens read-only under SQLite 3.55.0 and
//                    later, which reject `CREATE TRIGGER IF NOT EXISTS` for an
//                    existing trigger on a read-only connection (Site-Id Trigger
//                    Existence Check). README.md, change 7.
pub const BUILD_ID: &'static str = concat!(
    "e1-fd-close+e2-tbl-pushdown+e3-tbl-collate-gate+e4-init-atomic+e5-merge-validation+e6-table-info-recheck+e7-readonly-reopen ",
    core::env!("CRSQLITE_COMMIT_SHA")
);
