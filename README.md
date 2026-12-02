# EPC Check Python — v8.24

Python desktop application for Impinj Speedway R420 tag inventory and sensor-triggered encoding.

## v8.24 changes

- Adds a Settings option for lock chip type: Auto Detect from TID (default), NXP UCODE 9, or NXP UCODE 8/8m. Auto Detect preserves the v8.23 behavior. UCODE 9 TID prefixes `E2806915` / `E2806995` use the all-fields `FFFFFh` Permalock payload; UCODE 8/8m prefixes `E2806894` / `E2806994` use EPC-only Permalock. A manually selected chip profile is checked against the TID before sending an irreversible lock command. For UCODE 8m, User memory permissions are not modified.

## v8.23 changes

- Fixes permanent locking for NXP UCODE 9 tags. TID prefixes `E2806915` / `E2806995` use the chip-required all-fields `FFFFFh` Permalock payload; other tag families keep EPC-only Permalock. UCODE 9 has no User memory bank, so no User area exists to leave unlocked. Lock profile and reader result are recorded in `auto_encode.log`.

- **Verify** starts with a blank table and does not load or require a Work Order. Rows appear only after a sensor-triggered tag has been read successfully; EPC, TID, RSSI, last-seen time, and cycle time are shown for that session.
- **Database Encode and Verify** loads the selected Work Order and displays only rows belonging to the selected Article. The operator must select an Article before starting; only its READY EPCs are queued.
- **Cycle Time** is measured from accepted sensor trigger to the final encode/verify result, including operator retry time. It is shown in seconds and saved with Database Encode and Verify Work Order rows.
- **Verify Excel (Coming Soon)** remains visible as a disabled future option.
- Existing SQLite Work Orders are migrated automatically with Article and cycle-time fields. Older or Excel-only orders can use **Unassigned Article (Legacy Work Order)**.
- GPO stop/run changes are combined into one reader command when possible, and redundant output commands are skipped.
- Under **Settings → Auto Encode**, uncheck **Read EPC back after writing** for faster operation. It is enabled by default. When disabled, success relies on the reader's write response and the row is marked `WRITTEN · NOT VERIFIED`; validate labels independently before production. EPC read-back remains required when EPC locking is selected.

## Run on Windows

1. Extract the ZIP archive to a local folder.
2. Run `run_windows.bat` (requires 64-bit Python 3.11).
3. Connect to the R420 and choose the Run Mode.
4. In **Database Encode and Verify**, load/select a Work Order, select an Article, and press **START**.
5. In **Verify**, connect the reader and press **START**. The table stays blank until a sensor-triggered tag has been read successfully. This mode does not write EPC memory and does not associate rows with a Work Order.

## Notes

- Validate the R420, sensor GPI, and NG/OK outputs with the conveyor stopped or at low speed before production use.
- Verify rows are session-only in this version. Database Encode and Verify results persist in the Work Order database.
- Cycle time is sensor-trigger to completed result. If Retry is used, the duration includes the wait before Retry.
- After disabling read-back verification, test a batch and inspect EPCs with an independent reader before production use.
- `sllurp` is GPL-3.0 licensed; review its license before distributing a packaged application.
