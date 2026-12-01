use alloc::{boxed::Box, collections::BTreeMap, vec::Vec};
use core::{
    ffi::{c_int, c_void},
    mem,
};

use sqlite_nostd::ResultCode;

use crate::c::crsql_ExtData;
use crate::tableinfo::{make_schema_version_suspect, TableInfo, TABLE_INFO_SCHEMA_CHANGED_IN_TX};

#[no_mangle]
pub unsafe extern "C" fn crsql_commit_hook(user_data: *mut c_void) -> c_int {
    let ext_data = user_data as *mut crsql_ExtData;

    if (*ext_data).pendingDbVersion > -1 {
        (*ext_data).dbVersion = (*ext_data).pendingDbVersion;
    }

    commit_or_rollback_reset(ext_data);

    ResultCode::OK as c_int
}

// SQLite's rollback-hook callback is `void(*)(void*)` (see sqlite3.h and the C decl in
// crsqlite.c). Returning a value gave this function the wasm type `(i32)->i32`, which
// mismatches the `(i32)->void` `call_indirect` in sqlite3RollbackAll and traps under the
// staticlib WASM build. Return void to match.
#[no_mangle]
pub unsafe extern "C" fn crsql_rollback_hook(user_data: *mut c_void) {
    commit_or_rollback_reset(user_data as *mut crsql_ExtData);
}

pub unsafe fn commit_or_rollback_reset(ext_data: *mut crsql_ExtData) {
    // A marked transaction adopted a schema counter value while it held the write lock, so that
    // value may belong to a schema that a rollback (or an earlier `ROLLBACK TO`) has undone, and a
    // later change elsewhere can bring the counter back to it over a different schema. Make it
    // suspect, so the next check reloads (**Write-Path-Only Flag**, `tableinfo.rs`).
    if (*ext_data).updatedTableInfosThisTx == TABLE_INFO_SCHEMA_CHANGED_IN_TX {
        make_schema_version_suspect(ext_data);
    }
    (*ext_data).pendingDbVersion = -1;
    (*ext_data).seq = 0;
    (*ext_data).timestamp = 0;
    (*ext_data).updatedTableInfosThisTx = 0;

    let mut ordinals: mem::ManuallyDrop<Box<BTreeMap<Vec<u8>, i64>>> = mem::ManuallyDrop::new(
        Box::from_raw((*ext_data).ordinalMap as *mut BTreeMap<Vec<u8>, i64>),
    );

    let mut table_infos = unsafe {
        mem::ManuallyDrop::new(Box::from_raw((*ext_data).tableInfos as *mut Vec<TableInfo>))
    };

    let mut last_db_versions: mem::ManuallyDrop<Box<BTreeMap<Vec<u8>, i64>>> =
        mem::ManuallyDrop::new(Box::from_raw(
            (*ext_data).lastDbVersions as *mut BTreeMap<Vec<u8>, i64>,
        ));

    last_db_versions.clear();
    ordinals.clear();
    for tbl_info in table_infos.iter_mut() {
        tbl_info.clear_cl_cache();
    }
}
