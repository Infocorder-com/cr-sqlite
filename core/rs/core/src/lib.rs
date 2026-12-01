#![cfg_attr(not(test), no_std)]

// TODO: these pub mods are exposed for the integration testing
// we should re-export in a `test` mod such that they do not become public apis
mod alter;
mod automigrate;
mod backfill;
#[cfg(feature = "test")]
pub mod bootstrap;
#[cfg(not(feature = "test"))]
mod bootstrap;
#[cfg(feature = "test")]
pub mod c;
#[cfg(not(feature = "test"))]
mod c;
mod changes_vtab;
mod changes_vtab_read;
mod changes_vtab_write;
mod commit;
mod compare_values;
mod config;
mod consts;
mod create_cl_set_vtab;
mod create_crr;
#[cfg(feature = "test")]
pub mod db_version;
#[cfg(not(feature = "test"))]
mod db_version;
mod debug;
mod ext_data;
#[cfg(feature = "test")]
pub mod init_fault;
#[cfg(not(feature = "test"))]
mod init_fault;
mod is_crr;
mod local_writes;
#[cfg(feature = "test")]
pub mod pack_columns;
#[cfg(not(feature = "test"))]
mod pack_columns;
mod sha;
mod stmt_cache;
#[cfg(feature = "test")]
pub mod tableinfo;
#[cfg(not(feature = "test"))]
mod tableinfo;
mod teardown;
#[cfg(feature = "test")]
pub mod test_exports;
mod triggers;
mod unpack_columns_vtab;
mod util;

use alloc::format;
use alloc::string::ToString;
use alloc::{borrow::Cow, boxed::Box, collections::BTreeMap, vec::Vec};
use core::ffi::c_char;
use core::mem;
use core::ptr::null_mut;
extern crate alloc;
use alter::crsql_compact_post_alter;
use automigrate::*;
use backfill::*;
use c::{crsql_freeExtData, crsql_initSiteIdExt, crsql_newExtData};
use config::{crsql_config_get, crsql_config_set};
use core::ffi::{c_int, c_void, CStr};
use create_crr::create_crr;
use db_version::{
    crsql_fill_db_version_if_needed, crsql_next_db_version, crsql_peek_next_db_version,
    insert_db_version,
};
use init_fault::{fail_at, InitStep};
use is_crr::*;
use local_writes::after_delete::x_crsql_after_delete;
use local_writes::after_insert::x_crsql_after_insert;
use local_writes::after_update::x_crsql_after_update;
use sqlite::{Destructor, ResultCode};
use sqlite_nostd as sqlite;
use sqlite_nostd::{Connection, Context, Value};
#[cfg(feature = "test")]
use tableinfo::TableInfo;
use tableinfo::{crsql_ensure_table_infos_are_up_to_date, is_table_compatible, pull_table_info};
use teardown::*;
use triggers::create_triggers;

pub use debug::debug_log;

// `crsql_as_table` removes a table from the CRRs, which changes the cached list like
// `crsql_as_crr` does, so it marks the transaction the same way (**Write-Path-Only Flag**,
// `tableinfo.rs`).
#[allow(clippy::not_unsafe_ptr_arg_deref)]
pub extern "C" fn crsql_as_table(
    ctx: *mut sqlite::context,
    argc: i32,
    argv: *mut *mut sqlite::value,
) {
    as_table_impl(ctx, argc, argv);
    tableinfo::mark_schema_changed_in_tx(ctx.db_handle(), ctx.user_data() as *mut c::crsql_ExtData);
}

#[allow(clippy::not_unsafe_ptr_arg_deref)]
fn as_table_impl(ctx: *mut sqlite::context, argc: i32, argv: *mut *mut sqlite::value) {
    let args = sqlite::args!(argc, argv);
    let db = ctx.db_handle();
    let table = args[0].text();

    if let Err(_) = db.exec_safe("SAVEPOINT as_table;") {
        ctx.result_error("failed to start as_table savepoint");
        return;
    }

    if let Err(_) = crsql_as_table_impl(db, table) {
        ctx.result_error("failed to downgrade the crr");
        undo_own_savepoint(db, "as_table");
        return;
    }

    if let Err(rc) = release_own_savepoint(db, "as_table") {
        ctx.result_error("failed to release as_table savepoint");
        ctx.result_error_code(rc);
    }
}

// A schema function's own savepoint (`as_crr`, `as_table`, `alter_crr`) must never take the caller's
// transaction with it, nor leave one open that the caller never began (**Write-Path-Only Flag**
// change; stock ran a bare ROLLBACK, and ignored a failed RELEASE in `crsql_as_table`).
//
// Undo: roll back to the savepoint and release it, keeping the caller's earlier writes. A full
// ROLLBACK only when ROLLBACK TO worked but RELEASE failed, which happens only for the outermost
// savepoint, the function's own transaction. When ROLLBACK TO fails, the savepoint is normally gone
// (never opened, or SQLite already rolled the transaction back, as RAISE(ROLLBACK) does), so any open
// transaction is the caller's and is left alone (stock rolled it back, discarding the caller's
// writes). ⚠️ Exception, as in stock: while the statement is being interrupted
// (`sqlite3_interrupt`, or a progress handler that keeps aborting), ROLLBACK TO itself fails although
// the savepoint exists, so the function's savepoint and partial work stay open; in autocommit that
// is a transaction the caller never began. Functions that work without a savepoint of their own
// must not rely on this to undo that work.
pub(crate) fn undo_own_savepoint(db: *mut sqlite::sqlite3, name: &str) {
    if db.exec_safe(&format!("ROLLBACK TO {}", name)).is_err() {
        return;
    }
    if db.exec_safe(&format!("RELEASE {}", name)).is_err() {
        let _ = db.exec_safe("ROLLBACK");
    }
}

// Release: when the savepoint is the outermost one (the function was called in autocommit), the
// RELEASE is a commit and can fail (SQLITE_BUSY, or a deferred foreign key violation); then undo
// it, so no transaction stays open, and return the RELEASE's own error code.
pub(crate) fn release_own_savepoint(
    db: *mut sqlite::sqlite3,
    name: &str,
) -> Result<(), ResultCode> {
    match db.exec_safe(&format!("RELEASE {}", name)) {
        Ok(_) => Ok(()),
        Err(rc) => {
            undo_own_savepoint(db, name);
            Err(rc)
        }
    }
}

fn crsql_as_table_impl(db: *mut sqlite::sqlite3, table: &str) -> Result<ResultCode, ResultCode> {
    remove_crr_clock_table_if_exists(db, table)?;
    remove_crr_triggers_if_exist(db, table)
}

/// Returns the ext data, or null on failure. On failure `*rc_out` (when not
/// null) receives the real result code where init knows it -- in particular
/// `SQLITE_BUSY` when the **Atomic Init Transaction** could not get its lock
/// -- and is left untouched otherwise, so the caller's default stands.
/// `sqlite3_crsqlite_init` returns that code and supplies the message
/// (**Init Failure Code and Message**).
#[no_mangle]
#[allow(clippy::not_unsafe_ptr_arg_deref)]
pub extern "C" fn sqlite3_crsqlcore_init(
    db: *mut sqlite::sqlite3,
    err_msg: *mut *mut c_char,
    api: *mut sqlite::api_routines,
    rc_out: *mut c_int,
) -> *mut c_void {
    sqlite::EXTENSION_INIT2(api);

    let rc = db
        .create_function_v2(
            "crsql_set_debug",
            init_fault::n_arg(InitStep::EarlyRegistrations, 1),
            sqlite::UTF8 | sqlite::DIRECTONLY,
            None,
            Some(debug::x_crsql_set_debug),
            None,
            None,
            None,
        )
        .unwrap_or(sqlite::ResultCode::ERROR);
    if rc != ResultCode::OK {
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_automigrate",
            -1,
            sqlite::UTF8,
            None,
            Some(crsql_automigrate),
            None,
            None,
            None,
        )
        .unwrap_or(sqlite::ResultCode::ERROR);
    if rc != ResultCode::OK {
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_pack_columns",
            -1,
            sqlite::UTF8,
            None,
            Some(pack_columns::crsql_pack_columns),
            None,
            None,
            None,
        )
        .unwrap_or(sqlite::ResultCode::ERROR);
    if rc != ResultCode::OK {
        return null_mut();
    }

    let rc = unpack_columns_vtab::create_module(db).unwrap_or(sqlite::ResultCode::ERROR);
    if rc != ResultCode::OK {
        return null_mut();
    }

    let rc = create_cl_set_vtab::create_module(db).unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        return null_mut();
    }

    // The sync-bit registration sits BEFORE the init transaction, because
    // `crsql_newExtData` (inside it) prepares statements that call it, and
    // every registration that carries a destructor must be outside the
    // transaction. Its destructor is SQLite's own `sqlite3_free` (taken from
    // the API routines on the loadable path), never a function in this
    // library: after a failed `load_extension` SQLite unloads the library at
    // once, and would otherwise call into unmapped code when the connection
    // closes (**Failed Load Unmapped Callback**). From this registration on,
    // SQLite owns the int: it frees it at close, or at once if the
    // registration fails.
    let sync_bit_ptr = sqlite::malloc(mem::size_of::<c_int>()) as *mut c_int;
    if sync_bit_ptr.is_null() {
        return null_mut();
    }
    unsafe {
        *sync_bit_ptr = 0;
    }
    // Function to allow us to disable triggers when syncing remote changes
    // to base tables.
    let rc = db
        .create_function_v2(
            "crsql_internal_sync_bit",
            init_fault::n_arg(InitStep::SyncBitRegistration, -1),
            sqlite::UTF8 | sqlite::INNOCUOUS,
            Some(sync_bit_ptr as *mut c_void),
            Some(x_crsql_sync_bit),
            None,
            None,
            sqlite_free_destructor(api),
        )
        .unwrap_or(sqlite::ResultCode::ERROR);
    if rc != ResultCode::OK {
        return null_mut();
    }

    // **Atomic Init Transaction**: every persistent write of init happens in
    // one transaction, so a file is either untouched or fully initialized.
    // On success the ext data comes back owning the site-id buffer.
    let ext_data = match init_persistent_state(db, err_msg) {
        Ok(ext_data) => ext_data,
        Err(rc) => {
            if !rc_out.is_null() {
                unsafe { *rc_out = init_error_code(rc as c_int) };
            }
            return null_mut();
        }
    };

    // After the COMMIT: registrations WITHOUT a destructor. Any failure here
    // still owns the ext data and frees it (**Init Error-Path Frees**). The
    // `crsql_db_version` registration, which hands the ext data to SQLite, is
    // NOT here: it is init's last fallible step, `crsql_register_db_version`,
    // called by `sqlite3_crsqlite_init` after the `crsql_changes` module.
    // Registered here, after the ext data exists, so it can mark the transaction
    // (`mark_schema_changed_in_tx`); before the **Write-Path-Only Flag** it was registered with no
    // user data, earlier in init.
    let rc = db
        .create_function_v2(
            "crsql_as_table",
            1,
            sqlite::UTF8,
            Some(ext_data as *mut c_void),
            Some(crsql_as_table),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_site_id",
            init_fault::n_arg(InitStep::PostCommitRegistrations, 0),
            sqlite::UTF8 | sqlite::INNOCUOUS | sqlite::DETERMINISTIC,
            Some(ext_data as *mut c_void),
            Some(x_crsql_site_id),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_next_db_version",
            -1,
            sqlite::UTF8 | sqlite::INNOCUOUS,
            Some(ext_data as *mut c_void),
            Some(x_crsql_next_db_version),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_peek_next_db_version",
            0,
            sqlite::UTF8 | sqlite::INNOCUOUS,
            Some(ext_data as *mut c_void),
            Some(x_crsql_peek_next_db_version),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_sha",
            0,
            sqlite::UTF8 | sqlite::INNOCUOUS | sqlite::DETERMINISTIC,
            None,
            Some(x_crsql_sha),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_version",
            0,
            sqlite::UTF8 | sqlite::INNOCUOUS | sqlite::DETERMINISTIC,
            None,
            Some(x_crsql_version),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_build_id",
            0,
            sqlite::UTF8 | sqlite::INNOCUOUS | sqlite::DETERMINISTIC,
            None,
            Some(x_crsql_build_id),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_increment_and_get_seq",
            0,
            sqlite::UTF8 | sqlite::INNOCUOUS,
            Some(ext_data as *mut c_void),
            Some(x_crsql_increment_and_get_seq),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_get_seq",
            0,
            sqlite::UTF8 | sqlite::INNOCUOUS | sqlite::DETERMINISTIC,
            Some(ext_data as *mut c_void),
            Some(x_crsql_get_seq),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_as_crr",
            -1,
            sqlite::UTF8 | sqlite::DETERMINISTIC,
            // The extension data, so it can mark the transaction (`mark_schema_changed_in_tx`).
            Some(ext_data as *mut c_void),
            Some(x_crsql_as_crr),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_set_ts",
            1,
            sqlite::UTF8 | sqlite::DETERMINISTIC,
            Some(ext_data as *mut c_void),
            Some(x_crsql_set_ts),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    #[cfg(feature = "test")]
    if let Err(_) = db.create_function_v2(
        "crsql_cache_site_ordinal",
        1,
        sqlite::UTF8 | sqlite::DETERMINISTIC,
        Some(ext_data as *mut c_void),
        Some(x_crsql_cache_site_ordinal),
        None,
        None,
        None,
    ) {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    #[cfg(feature = "test")]
    if let Err(_) = db.create_function_v2(
        "crsql_cache_pk_cl",
        2,
        sqlite::UTF8 | sqlite::DETERMINISTIC,
        Some(ext_data as *mut c_void),
        Some(x_crsql_cache_pk_cl),
        None,
        None,
        None,
    ) {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    #[cfg(feature = "test")]
    if let Err(_) = db.create_function_v2(
        "crsql_cache_db_version",
        1,
        sqlite::UTF8 | sqlite::DETERMINISTIC,
        Some(ext_data as *mut c_void),
        Some(x_crsql_cache_db_version),
        None,
        None,
        None,
    ) {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_set_db_version",
            -1,
            sqlite::UTF8 | sqlite::DETERMINISTIC,
            Some(ext_data as *mut c_void),
            Some(x_crsql_set_db_version),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_get_ts",
            -1,
            sqlite::UTF8 | sqlite::DETERMINISTIC,
            Some(ext_data as *mut c_void),
            Some(x_crsql_get_ts),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_begin_alter",
            -1,
            sqlite::UTF8 | sqlite::DIRECTONLY,
            // The extension data, so it can mark the transaction (`mark_schema_changed_in_tx`).
            Some(ext_data as *mut c_void),
            Some(x_crsql_begin_alter),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_commit_alter",
            -1,
            sqlite::UTF8 | sqlite::DIRECTONLY,
            Some(ext_data as *mut c_void),
            Some(x_crsql_commit_alter),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_finalize",
            -1,
            sqlite::UTF8 | sqlite::DIRECTONLY,
            Some(ext_data as *mut c_void),
            Some(x_crsql_finalize),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_after_update",
            -1,
            sqlite::UTF8 | sqlite::INNOCUOUS,
            Some(ext_data as *mut c_void),
            Some(x_crsql_after_update),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_after_insert",
            -1,
            sqlite::UTF8 | sqlite::INNOCUOUS,
            Some(ext_data as *mut c_void),
            Some(x_crsql_after_insert),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_after_delete",
            -1,
            sqlite::UTF8 | sqlite::INNOCUOUS,
            Some(ext_data as *mut c_void),
            Some(x_crsql_after_delete),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_rows_impacted",
            0,
            sqlite::UTF8 | sqlite::INNOCUOUS,
            Some(ext_data as *mut c_void),
            Some(x_crsql_rows_impacted),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_config_set",
            2,
            sqlite::UTF8,
            Some(ext_data as *mut c_void),
            Some(crsql_config_set),
            None,
            None,
            None,
        )
        .unwrap_or(sqlite::ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    let rc = db
        .create_function_v2(
            "crsql_config_get",
            1,
            sqlite::UTF8 | sqlite::INNOCUOUS | sqlite::DETERMINISTIC,
            Some(ext_data as *mut c_void),
            Some(crsql_config_get),
            None,
            None,
            None,
        )
        .unwrap_or(sqlite::ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return null_mut();
    }

    return ext_data as *mut c_void;
}

/// SQLite's own `sqlite3_free`, as a destructor that outlives this library
/// (**Failed Load Unmapped Callback**). On the loadable path it comes from the
/// API routines SQLite passed in (`pApi->free`); statically linked, it is the
/// symbol itself.
fn sqlite_free_destructor(
    api: *mut sqlite::api_routines,
) -> Option<unsafe extern "C" fn(*mut c_void)> {
    #[cfg(feature = "loadable_extension")]
    {
        unsafe { (*api).free }
    }
    #[cfg(not(feature = "loadable_extension"))]
    {
        let _ = api;
        Some(sqlite::bindings::sqlite3_free)
    }
}

/// **Atomic Init Transaction** (docs/CRSQLITE_INIT_RACE_FIX.md).
///
/// - Host already in a transaction (only possible under `load_extension`):
///   one `SAVEPOINT crsql_init`, rolled back to on failure. Never waits.
/// - Otherwise the fast path: `BEGIN DEFERRED`, the **Init Completeness
///   Check**, and -- if complete -- the existing sequence inside that one read
///   transaction, which writes nothing on a complete file.
/// - If incomplete: end the read transaction, `BEGIN IMMEDIATE`, re-check
///   under the lock. A file another connection finished meanwhile is
///   committed at once and re-enters the fast path; otherwise the sequence
///   runs under the write lock and commits once.
///
/// On success the returned ext data owns the site-id buffer; on failure
/// nothing is left to free and the transaction is rolled back.
fn init_persistent_state(
    db: *mut sqlite::sqlite3,
    err_msg: *mut *mut c_char,
) -> Result<*mut c::crsql_ExtData, ResultCode> {
    use bootstrap::{is_init_complete, InitTxn};

    if !db.get_autocommit() {
        let txn = InitTxn::savepoint(db)?;
        let ext_data = init_sequence(db, err_msg)?;
        return commit_or_free(txn, ext_data);
    }

    // The re-check can send the slow path back to the fast path; a file that
    // keeps flipping between complete and incomplete is not expected, so the
    // loop is bounded.
    for _ in 0..3 {
        let txn = InitTxn::begin_read(db)?;
        if fail_at(InitStep::ReadTxn) {
            return Err(ResultCode::BUSY);
        }
        if is_init_complete(db)? {
            let ext_data = init_sequence(db, err_msg)?;
            return commit_or_free(txn, ext_data);
        }
        // Wrote nothing: this only releases SHARED, so the slow path cannot
        // wait on this connection's own read lock.
        txn.commit()?;

        if fail_at(InitStep::BeginImmediate) {
            return Err(ResultCode::BUSY);
        }
        let txn = InitTxn::begin_immediate(db)?;
        if is_init_complete(db)? {
            // Another connection finished while this one waited. End the
            // transaction now (it wrote nothing) instead of holding RESERVED
            // through the sequence, and take the fast path.
            txn.commit()?;
            continue;
        }
        let ext_data = init_sequence(db, err_msg)?;
        return commit_or_free(txn, ext_data);
    }
    Err(ResultCode::BUSY)
}

/// Commit init's transaction; on failure free the ext data (which owns the
/// site-id buffer) and let the guard roll back.
fn commit_or_free(
    txn: bootstrap::InitTxn,
    ext_data: *mut c::crsql_ExtData,
) -> Result<*mut c::crsql_ExtData, ResultCode> {
    let committed = if fail_at(InitStep::Commit) {
        Err(ResultCode::BUSY)
    } else {
        txn.commit()
    };
    if let Err(rc) = committed {
        unsafe { crsql_freeExtData(ext_data) };
        return Err(rc);
    }
    Ok(ext_data)
}

/// The existing init sequence, in its existing order, run inside init's
/// transaction. Ownership (**Init Error-Path Frees**):
/// - before `crsql_newExtData`: nothing of init's to free;
/// - until `crsql_initSiteIdExt`: free the site-id buffer and the ext data
///   separately;
/// - from `crsql_initSiteIdExt` on: the ext data owns the buffer, so only
///   `crsql_freeExtData` -- never a bare free of the buffer.
/// Every failure path therefore finalizes every statement the ext data
/// prepared, so a failed open can always be closed.
fn init_sequence(
    db: *mut sqlite::sqlite3,
    err_msg: *mut *mut c_char,
) -> Result<*mut c::crsql_ExtData, ResultCode> {
    if fail_at(InitStep::PeerTrackingTable) {
        return Err(ResultCode::BUSY);
    }
    // Every step below passes its real result code up, so a lock failure on
    // the `SAVEPOINT crsql_init` path reaches the host as SQLITE_BUSY
    // (**Init Failure Code and Message**).
    let rc = crate::bootstrap::crsql_init_peer_tracking_table(db);
    if rc != ResultCode::OK as c_int {
        return Err(init_rc(rc));
    }

    if fail_at(InitStep::DbVersionsTable) {
        return Err(ResultCode::BUSY);
    }
    let rc = crate::bootstrap::crsql_init_db_versions_table(db);
    if rc != ResultCode::OK as c_int {
        return Err(init_rc(rc));
    }

    let rc = crate::bootstrap::crsql_maybe_update_db(db, err_msg);
    if rc != ResultCode::OK as c_int {
        return Err(init_rc(rc));
    }

    // allocate ext data earlier in the init process because we need its
    // pointer to be available for the crsql_update_site_id function.
    let ext_data = unsafe { crsql_newExtData(db) };
    if ext_data.is_null() {
        return Err(ResultCode::ERROR);
    }

    // No destructor, so it may sit inside the transaction. It must be
    // registered before `crsql_init_site_id`: inserting into an existing
    // `crsql_site_id` prepares its triggers, which call it.
    let rc = db
        .create_function_v2(
            "crsql_update_site_id",
            init_fault::n_arg(InitStep::UpdateSiteIdRegistration, 2),
            sqlite::UTF8 | sqlite::INNOCUOUS | sqlite::DETERMINISTIC,
            Some(ext_data as *mut c_void),
            Some(x_crsql_update_site_id),
            None,
            None,
            None,
        )
        .unwrap_or(ResultCode::ERROR);
    if rc != ResultCode::OK {
        unsafe { crsql_freeExtData(ext_data) };
        return Err(rc);
    }

    let site_id_buffer =
        sqlite::malloc((consts::SITE_ID_LEN as usize) * mem::size_of::<*const c_char>());
    if site_id_buffer.is_null() {
        unsafe { crsql_freeExtData(ext_data) };
        return Err(ResultCode::NOMEM);
    }
    let rc = if fail_at(InitStep::InitSiteId) {
        ResultCode::BUSY as c_int
    } else {
        crate::bootstrap::crsql_init_site_id(db, site_id_buffer)
    };
    if rc != ResultCode::OK as c_int {
        sqlite::free(site_id_buffer as *mut c_void);
        unsafe { crsql_freeExtData(ext_data) };
        return Err(init_rc(rc));
    }

    // From here on the ext data owns `site_id_buffer`.
    let mut rc = unsafe { crsql_initSiteIdExt(db, ext_data, site_id_buffer as *mut c_char) };
    if fail_at(InitStep::InitSiteIdExt) {
        rc = ResultCode::BUSY as c_int;
    }
    if rc != ResultCode::OK as c_int {
        unsafe { crsql_freeExtData(ext_data) };
        return Err(init_rc(rc));
    }

    let triggers = if fail_at(InitStep::SiteIdTriggers) {
        Err(ResultCode::BUSY)
    } else {
        crate::bootstrap::create_site_id_triggers(db)
    };
    if let Err(rc) = triggers {
        unsafe { crsql_freeExtData(ext_data) };
        return Err(rc);
    }

    Ok(ext_data)
}

/// The code a failed init may report to SQLite (**Init Failure Code and
/// Message**): `rc` itself when it is a real SQLite error code -- a primary
/// code from SQLITE_ERROR to SQLITE_WARNING, or an extended code whose low
/// byte is one -- and SQLITE_ERROR otherwise. "Otherwise" covers OK, ROW and
/// DONE (a failure must never read as success), negative numbers, and
/// sqlite_nostd's sentinel `ResultCode::NULL` (5000), which a step returns
/// when, for example, the stored site id is an empty blob: passed through,
/// SQLite reported it as "unknown error", and an auto-extension open returned
/// 5000 & 0xff = 136. The C side, `crsql_init_failed`, applies the same rule.
pub fn init_error_code(rc: c_int) -> c_int {
    let primary = rc & 0xff;
    if rc <= 0
        || rc > 0xffff
        || primary < ResultCode::ERROR as c_int
        || primary > ResultCode::WARNING as c_int
    {
        return ResultCode::ERROR as c_int;
    }
    rc
}

/// A step's C result code as an init error, through `init_error_code`. A
/// valid extended code `ResultCode` has no variant for becomes its primary
/// code, never `convert_rc`'s ABORT.
fn init_rc(rc: c_int) -> ResultCode {
    use num_traits::FromPrimitive;
    let rc = init_error_code(rc);
    ResultCode::from_i32(rc)
        .or_else(|| ResultCode::from_i32(rc & 0xff))
        .unwrap_or(ResultCode::ERROR)
}

/// The **ownership handoff**: registers `crsql_db_version` with the
/// destructor `x_free_connection_ext_data`, which hands the ext data to
/// SQLite. Called by `sqlite3_crsqlite_init` as init's LAST fallible step,
/// after the `crsql_changes` module.
///
/// If the registration fails, SQLite has already run the destructor (it does
/// when a registration takes no reference), so the caller must NOT free the
/// ext data. Nothing fallible may follow this call: a later failure would
/// have to call `crsql_finalize(ext_data)` (statements only; the destructor
/// frees the struct), or the host's `sqlite3_close_v2` leaves a zombie
/// connection.
#[no_mangle]
pub extern "C" fn crsql_register_db_version(
    db: *mut sqlite::sqlite3,
    ext_data: *mut c_void,
) -> c_int {
    db.create_function_v2(
        "crsql_db_version",
        init_fault::n_arg(InitStep::OwnershipHandoff, 0),
        sqlite::INNOCUOUS | sqlite::UTF8,
        Some(ext_data),
        Some(x_crsql_db_version),
        None,
        None,
        Some(x_free_connection_ext_data),
    )
    .unwrap_or(ResultCode::ERROR) as c_int
}

/**
 * return the uuid which uniquely identifies this database.
 *
 * `select crsql_site_id()`
 */
unsafe extern "C" fn x_crsql_site_id(
    ctx: *mut sqlite::context,
    _argc: i32,
    _argv: *mut *mut sqlite::value,
) {
    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    let site_id = (*ext_data).siteId;
    sqlite::result_blob(ctx, site_id, consts::SITE_ID_LEN, Destructor::STATIC);
}

/**
 * update in-memory map of site ids to ordinals. Only valid within a transaction.
 *
 * `select crsql_update_site_id(site_id, ordinal)`
 */
unsafe extern "C" fn x_crsql_update_site_id(
    ctx: *mut sqlite::context,
    argc: i32,
    argv: *mut *mut sqlite::value,
) {
    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    let args = sqlite::args!(argc, argv);
    let site_id = args[0].blob();
    let ordinal = args[1].int64();
    let mut ordinals: mem::ManuallyDrop<Box<BTreeMap<Vec<u8>, i64>>> = mem::ManuallyDrop::new(
        Box::from_raw((*ext_data).ordinalMap as *mut BTreeMap<Vec<u8>, i64>),
    );

    if ordinal == -1 {
        ordinals.remove(&site_id.to_vec());
    } else {
        ordinals.insert(site_id.to_vec(), ordinal);
    }
    ctx.result_text_static("OK");
}

unsafe extern "C" fn x_crsql_finalize(
    ctx: *mut sqlite::context,
    _argc: i32,
    _argv: *mut *mut sqlite::value,
) {
    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    c::crsql_finalize(ext_data);
    ctx.result_text_static("finalized");
}

/**
 * Takes a table name and turns it into a CRR.
 *
 * This allows users to create and modify tables as normal.
 */
// `crsql_as_crr`, `crsql_begin_alter` and `crsql_commit_alter` (and `crsql_as_table`, above)
// change a CRR's schema on this connection, possibly inside a write transaction whose earlier writes set the table info flag; a
// later write in that transaction would trust the old list, and a later `ROLLBACK TO` can undo the
// change without any hook (**Write-Path-Only Flag**, `tableinfo.rs`). So each marks the transaction
// when it returns, whether it succeeded or not, and every later write in it compares the schema
// counter. `crsql_begin_alter` needs it too: between it and `crsql_commit_alter`, reads and writes
// to other CRRs still reload the list, and the alteration can be abandoned with `ROLLBACK TO`.
unsafe extern "C" fn x_crsql_as_crr(
    ctx: *mut sqlite::context,
    argc: i32,
    argv: *mut *mut sqlite::value,
) {
    as_crr_impl(ctx, argc, argv);
    tableinfo::mark_schema_changed_in_tx(ctx.db_handle(), ctx.user_data() as *mut c::crsql_ExtData);
}

unsafe extern "C" fn x_crsql_commit_alter(
    ctx: *mut sqlite::context,
    argc: i32,
    argv: *mut *mut sqlite::value,
) {
    commit_alter_impl(ctx, argc, argv);
    tableinfo::mark_schema_changed_in_tx(ctx.db_handle(), ctx.user_data() as *mut c::crsql_ExtData);
}

unsafe fn as_crr_impl(ctx: *mut sqlite::context, argc: i32, argv: *mut *mut sqlite::value) {
    if argc == 0 {
        ctx.result_error(
            "Wrong number of args provided to crsql_as_crr. Provide the schema
          name and table name or just the table name.",
        );
        return;
    }

    let args = sqlite::args!(argc, argv);
    let (schema_name, table_name) = if argc == 2 {
        (args[0].text(), args[1].text())
    } else {
        ("main\0", args[0].text())
    };

    let db = ctx.db_handle();
    let mut err_msg = null_mut();
    let rc = db.exec_safe("SAVEPOINT as_crr");
    if rc.is_err() {
        ctx.result_error("failed to start as_crr savepoint");
        return;
    }

    let rc = crsql_create_crr(
        db,
        schema_name.as_ptr() as *const c_char,
        table_name.as_ptr() as *const c_char,
        0,
        0,
        &mut err_msg as *mut _,
    );
    if rc != ResultCode::OK as c_int {
        sqlite::result_error(ctx, err_msg, -1);
        sqlite::result_error_code(ctx, rc);
        // `result_error` copied the message; free ours (it was allocated by `StrRef::set`).
        if !err_msg.is_null() {
            drop(alloc::ffi::CString::from_raw(err_msg));
        }
        undo_own_savepoint(db, "as_crr");
        return;
    }

    if let Err(rc) = release_own_savepoint(db, "as_crr") {
        ctx.result_error("failed to release as_crr savepoint");
        ctx.result_error_code(rc);
        return;
    }
    ctx.result_text_static("OK");
}

unsafe extern "C" fn x_crsql_rows_impacted(
    ctx: *mut sqlite::context,
    _argc: i32,
    _argv: *mut *mut sqlite::value,
) {
    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    let rows_impacted = (*ext_data).rowsImpacted;
    sqlite::result_int(ctx, rows_impacted);
}

unsafe extern "C" fn x_crsql_begin_alter(
    ctx: *mut sqlite::context,
    argc: i32,
    argv: *mut *mut sqlite::value,
) {
    begin_alter_impl(ctx, argc, argv);
    tableinfo::mark_schema_changed_in_tx(ctx.db_handle(), ctx.user_data() as *mut c::crsql_ExtData);
}

unsafe fn begin_alter_impl(ctx: *mut sqlite::context, argc: i32, argv: *mut *mut sqlite::value) {
    if argc == 0 {
        ctx.result_error(
            "Wrong number of args provided to crsql_begin_alter. Provide the
          schema name and table name or just the table name.",
        );
        return;
    }

    let args = sqlite::args!(argc, argv);
    // TODO: use schema name!
    let (_schema_name, table_name) = if argc == 2 {
        (args[0].text(), args[1].text())
    } else {
        ("main\0", args[0].text())
    };

    let db = ctx.db_handle();
    let rc = db.exec_safe("SAVEPOINT alter_crr");
    if rc.is_err() {
        ctx.result_error("failed to start alter_crr savepoint");
        return;
    }
    let rc = remove_crr_triggers_if_exist(db, table_name);
    if rc.is_err() {
        sqlite::result_error_code(ctx, rc.unwrap_err() as c_int);
        undo_own_savepoint(db, "alter_crr");
        return;
    }
    ctx.result_text_static("OK");
}

unsafe fn commit_alter_impl(ctx: *mut sqlite::context, argc: i32, argv: *mut *mut sqlite::value) {
    if argc == 0 {
        ctx.result_error(
            "Wrong number of args provided to crsql_commit_alter. Provide the
          schema name and table name or just the table name.",
        );
        return;
    }

    let args = sqlite::args!(argc, argv);
    let (schema_name, table_name) = if argc >= 2 {
        (args[0].text(), args[1].text())
    } else {
        ("main\0", args[0].text())
    };

    let non_destructive = if argc >= 3 { args[2].int() == 1 } else { false };

    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    let mut err_msg = null_mut();
    let db = ctx.db_handle();

    // Its own savepoint, so its work can always be undone on failure without touching the caller's
    // transaction, even when `alter_crr` is missing (no `crsql_begin_alter`, or a caller rolled
    // back past it, as a retry after a failed `crsql_commit_alter` would).
    if db.exec_safe("SAVEPOINT commit_alter").is_err() {
        ctx.result_error("failed to start commit_alter savepoint");
        return;
    }

    let rc = if non_destructive {
        match pull_table_info(db, table_name, &mut err_msg as *mut _) {
            Ok(table_info) => {
                match create_triggers(db, &table_info, &mut err_msg) {
                    Ok(ResultCode::OK) => {
                        // need to ensure the right table infos in ext data
                        crsql_ensure_table_infos_are_up_to_date(
                            db,
                            ext_data,
                            &mut err_msg as *mut _,
                        )
                    }
                    Ok(rc) | Err(rc) => rc as c_int,
                }
            }
            Err(rc) => rc as c_int,
        }
    } else {
        let rc = crsql_compact_post_alter(
            db,
            table_name.as_ptr() as *const c_char,
            ext_data,
            &mut err_msg as *mut _,
        );

        if rc == ResultCode::OK as c_int {
            crsql_create_crr(
                db,
                schema_name.as_ptr() as *const c_char,
                table_name.as_ptr() as *const c_char,
                1,
                0,
                &mut err_msg as *mut _,
            )
        } else {
            rc
        }
    };

    let rc = if rc == ResultCode::OK as c_int {
        // Keep the RELEASE's own code (SQLITE_BUSY, so a caller can retry), not a generic error.
        match db.exec_safe("RELEASE alter_crr") {
            Ok(rc) => rc as c_int,
            Err(rc) => rc as c_int,
        }
    } else {
        rc
    };
    if rc != ResultCode::OK as c_int {
        // Our own message if one was set (and free it). Otherwise only the result code is left:
        // by now SQLite's own message has been replaced (a failed backfill undoes its savepoint).
        let error_str: Cow<str> = if !err_msg.is_null() {
            let owned = alloc::ffi::CString::from_raw(err_msg);
            Cow::Owned(owned.to_string_lossy().into_owned())
        } else {
            Cow::Owned(format!("result code {}", rc))
        };
        ctx.result_error(&format!(
            "failed compacting tables post alteration: {}",
            error_str
        ));
        sqlite::result_error_code(ctx, rc);
        // Undo this function's own work (`commit_alter`), then the alteration
        // (`crsql_begin_alter`'s `alter_crr`), never the caller's transaction: its earlier writes
        // stay, and the caller decides. When `alter_crr` is missing (no `crsql_begin_alter`, or the
        // caller rolled back past it), only this function's work is undone. When `alter_crr` is the
        // outermost savepoint (begun in autocommit), its RELEASE is a commit that can fail with
        // SQLITE_BUSY; the undo then ends that transaction, which the caller never opened.
        undo_own_savepoint(db, "commit_alter");
        undo_own_savepoint(db, "alter_crr");
        return;
    }
}

unsafe extern "C" fn x_crsql_get_seq(
    ctx: *mut sqlite::context,
    _argc: i32,
    _argv: *mut *mut sqlite::value,
) {
    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    ctx.result_int((*ext_data).seq);
}

unsafe extern "C" fn x_crsql_increment_and_get_seq(
    ctx: *mut sqlite::context,
    _argc: i32,
    _argv: *mut *mut sqlite::value,
) {
    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    ctx.result_int((*ext_data).seq);
    (*ext_data).seq += 1;
}

/**
 * Set the timestamp for the current transaction.
 */
unsafe extern "C" fn x_crsql_set_ts(
    ctx: *mut sqlite::context,
    argc: i32,
    argv: *mut *mut sqlite::value,
) {
    if argc == 0 {
        ctx.result_error("Wrong number of args provided to x_crsql_set_ts. Provide the timestamp.");
        return;
    }

    let args = sqlite::args!(argc, argv);
    let ts = args[0].text();
    // we expect a string that we can parse as a u64
    let ts_u64 = match ts.parse::<u64>() {
        Ok(ts_u64) => ts_u64,
        Err(_) => {
            ctx.result_error("Timestamp cannot be parsed as a valid u64");
            return;
        }
    };
    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    (*ext_data).timestamp = ts_u64;
    ctx.result_text_static("OK");
}

/**
 * Get the site ordinal cached in the ext data for the current transaction.
 * only used for test to inspect the ordinal map.
 */
#[cfg(feature = "test")]
unsafe extern "C" fn x_crsql_cache_site_ordinal(
    ctx: *mut sqlite::context,
    argc: i32,
    argv: *mut *mut sqlite::value,
) {
    if argc == 0 {
        ctx.result_error(
            "Wrong number of args provided to crsql_cache_site_ordinal. Provide the site id.",
        );
        return;
    }

    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    let args = sqlite::args!(argc, argv);
    let site_id = args[0].blob();

    let ord_map = mem::ManuallyDrop::new(Box::from_raw(
        (*ext_data).ordinalMap as *mut BTreeMap<Vec<u8>, i64>,
    ));
    let res = ord_map.get(site_id).cloned().unwrap_or(-1);
    sqlite::result_int64(ctx, res);
}

/**
 * Get the pk cl cached in the ext data for the current transaction.
 * only used for test to inspect the cl cache.
 */
#[cfg(feature = "test")]
unsafe extern "C" fn x_crsql_cache_pk_cl(
    ctx: *mut sqlite::context,
    argc: i32,
    argv: *mut *mut sqlite::value,
) {
    if argc < 2 {
        ctx.result_error(
            "Wrong number of args provided to crsql_cache_pk_cl. Provide the table name and pk key.",
        );
        return;
    }

    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    let args = sqlite::args!(argc, argv);
    let table_name = args[0].text();
    let pk_key = args[1].int64();

    let table_infos =
        mem::ManuallyDrop::new(Box::from_raw((*ext_data).tableInfos as *mut Vec<TableInfo>));
    let table_info = table_infos.iter().find(|t| t.tbl_name == table_name);

    if let Some(table_info) = table_info {
        let cl = table_info.get_cl(pk_key).cloned().unwrap_or(-1);
        sqlite::result_int64(ctx, cl);
    } else {
        ctx.result_error("table not found");
    }
}

/**
 * Get the db_version cached in the ext data for the current transaction for a given site_id.
 * only used for test to inspect the lastDbVersions map.
 */
#[cfg(feature = "test")]
unsafe extern "C" fn x_crsql_cache_db_version(
    ctx: *mut sqlite::context,
    argc: i32,
    argv: *mut *mut sqlite::value,
) {
    if argc == 0 {
        ctx.result_error(
            "Wrong number of args provided to crsql_cache_db_version. Provide the site id.",
        );
        return;
    }

    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    let args = sqlite::args!(argc, argv);
    let site_id = args[0].blob();

    let db_versions_map = mem::ManuallyDrop::new(Box::from_raw(
        (*ext_data).lastDbVersions as *mut BTreeMap<Vec<u8>, i64>,
    ));
    let res = db_versions_map.get(site_id).cloned().unwrap_or(-1);
    sqlite::result_int64(ctx, res);
}

/**
 * Return the timestamp for the current transaction.
 */
unsafe extern "C" fn x_crsql_get_ts(
    ctx: *mut sqlite::context,
    _argc: i32,
    _argv: *mut *mut sqlite::value,
) {
    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    let ts = (*ext_data).timestamp.to_string();
    ctx.result_text_transient(&ts);
}

/**
 * Return the current version of the database.
 *
 * `select crsql_db_version()`
 */
unsafe extern "C" fn x_crsql_db_version(
    ctx: *mut sqlite::context,
    _argc: i32,
    _argv: *mut *mut sqlite::value,
) {
    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    let db = ctx.db_handle();
    let mut err_msg = null_mut();
    let rc = crsql_fill_db_version_if_needed(db, ext_data, &mut err_msg as *mut _);
    if rc != ResultCode::OK as c_int {
        // TODO: pass err_msg!
        ctx.result_error("failed to fill db version");
        return;
    }
    sqlite::result_int64(ctx, (*ext_data).dbVersion);
}

/**
 * Return the next version of the database for use in inserts/updates/deletes
 *
 * `select crsql_next_db_version()`
 *
 * Nit: this should be same as `crsql_db_version`
 * If you change this behavior you need to change trigger behaviors
 * as each invocation to `nextVersion` should return the same version
 * when in the same transaction.
 */
unsafe extern "C" fn x_crsql_next_db_version(
    ctx: *mut sqlite::context,
    _argc: i32,
    _argv: *mut *mut sqlite::value,
) {
    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    let db = ctx.db_handle();
    let mut err_msg = null_mut();

    let ret = crsql_next_db_version(db, ext_data, &mut err_msg as *mut _);
    if ret < 0 {
        // TODO: use err_msg!
        ctx.result_error("Unable to determine the next db version");
        return;
    }

    ctx.result_int64(ret);
}

/**
 * Return the next version of the database for use in inserts/updates/deletes
 *
 * `select crsql_set_db_version()`
 *
 * This is used to set the db version for a particular site_id.
 * This is useful for exposing a way for the application to set a db_version
 * that might not get passed to crsqlite.
 */
unsafe extern "C" fn x_crsql_set_db_version(
    ctx: *mut sqlite::context,
    argc: i32,
    argv: *mut *mut sqlite::value,
) {
    if argc < 2 {
        ctx.result_error(
            "Wrong number of args provided to crsql_set_db_version. Provide the
        site id and db version.",
        );
        return;
    }

    let args = sqlite::args!(argc, argv);
    let (site_id, db_version) = (args[0].blob(), args[1].int64());
    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;

    let ret = insert_db_version(ext_data, site_id, db_version);
    if ret.is_err() {
        ctx.result_error("Unable to set the db version");
        return;
    }
    ctx.result_text_static("OK");
}

/**
 * Return the next version of the database for use in inserts/updates/deletes
 * without updating the the database or value in ext_data.
 *
 * `select crsql_peek_next_db_version()`
 */
unsafe extern "C" fn x_crsql_peek_next_db_version(
    ctx: *mut sqlite::context,
    _argc: i32,
    _argv: *mut *mut sqlite::value,
) {
    let ext_data = ctx.user_data() as *mut c::crsql_ExtData;
    let db = ctx.db_handle();
    let mut err_msg = null_mut();

    let ret = crsql_peek_next_db_version(db, ext_data, &mut err_msg as *mut _);
    if ret < 0 {
        // TODO: use err_msg!
        ctx.result_error("Unable to determine the next db version");
        return;
    }

    ctx.result_int64(ret);
}

/**
 * The sha of the commit that this version of crsqlite was built from.
 */
unsafe extern "C" fn x_crsql_sha(
    ctx: *mut sqlite::context,
    _argc: i32,
    _argv: *mut *mut sqlite::value,
) {
    ctx.result_text_static(sha::SHA);
}

unsafe extern "C" fn x_crsql_version(
    ctx: *mut sqlite::context,
    _argc: i32,
    _argv: *mut *mut sqlite::value,
) {
    ctx.result_int64(consts::CRSQLITE_VERSION as i64);
}

unsafe extern "C" fn x_crsql_build_id(
    ctx: *mut sqlite::context,
    _argc: i32,
    _argv: *mut *mut sqlite::value,
) {
    ctx.result_text_static(sha::BUILD_ID);
}

unsafe extern "C" fn x_free_connection_ext_data(data: *mut c_void) {
    let ext_data = data as *mut c::crsql_ExtData;
    crsql_freeExtData(ext_data);
}

// NEVER register this as a destructor: it is code in this library, which SQLite
// unloads at once after a failed `load_extension` (**Failed Load Unmapped
// Callback**). Use `sqlite_free_destructor` instead.
pub unsafe extern "C" fn crsql_sqlite_free(ptr: *mut c_void) {
    sqlite::free(ptr);
}

unsafe extern "C" fn x_crsql_sync_bit(
    ctx: *mut sqlite::context,
    argc: i32,
    argv: *mut *mut sqlite::value,
) {
    let sync_bit_ptr = ctx.user_data() as *mut c_int;
    if argc != 1 {
        ctx.result_int(*sync_bit_ptr);
        return;
    }

    let args = sqlite::args!(argc, argv);
    let new_value = args[0].int();
    *sync_bit_ptr = new_value;

    ctx.result_int(*sync_bit_ptr);
}

#[no_mangle]
#[allow(clippy::not_unsafe_ptr_arg_deref)]
pub extern "C" fn crsql_is_crr(db: *mut sqlite::sqlite3, table: *const c_char) -> c_int {
    if let Ok(table) = unsafe { CStr::from_ptr(table).to_str() } {
        match is_crr(db, table) {
            Ok(b) => {
                if b {
                    1
                } else {
                    0
                }
            }
            Err(c) => (c as c_int) * -1,
        }
    } else {
        (ResultCode::NOMEM as c_int) * -1
    }
}

#[no_mangle]
#[allow(clippy::not_unsafe_ptr_arg_deref)]
pub extern "C" fn crsql_is_table_compatible(
    db: *mut sqlite::sqlite3,
    table: *const c_char,
    err: *mut *mut c_char,
) -> c_int {
    if let Ok(table) = unsafe { CStr::from_ptr(table).to_str() } {
        is_table_compatible(db, table, err)
            .map(|x| x as c_int)
            .unwrap_or_else(|err| (err as c_int) * -1)
    } else {
        (ResultCode::NOMEM as c_int) * -1
    }
}

#[no_mangle]
#[allow(clippy::not_unsafe_ptr_arg_deref)]
pub extern "C" fn crsql_create_crr(
    db: *mut sqlite::sqlite3,
    schema: *const c_char,
    table: *const c_char,
    is_commit_alter: c_int,
    no_tx: c_int,
    err: *mut *mut c_char,
) -> c_int {
    let schema = unsafe { CStr::from_ptr(schema).to_str() };
    let table = unsafe { CStr::from_ptr(table).to_str() };

    match (table, schema) {
        (Ok(table), Ok(schema)) => {
            create_crr(db, schema, table, is_commit_alter != 0, no_tx != 0, err)
                .unwrap_or_else(|err| err) as c_int
        }
        _ => ResultCode::NOMEM as c_int,
    }
}
