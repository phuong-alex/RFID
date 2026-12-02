"""Python replacement for the visible Impinj EPC Check workflow.

Includes R420 LLRP inventory, one-at-a-time TID-targeted EPC encoding,
LabelVantage HTTP retrieval into an EPC-only workbook, and export of
successfully encoded TID/EPC pairs. User-memory functions remain outside this
first encoding workflow.
"""

from __future__ import annotations

import csv
from collections import Counter
from html.parser import HTMLParser
import json
import logging
from logging.handlers import RotatingFileHandler
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from threading import Lock, Thread
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QSettings, Qt, Signal, QTimer, QThread, QStandardPaths, QUrl
from PySide6.QtGui import QColor, QFont, QIntValidator
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QInputDialog,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

APP_NAME = "EPC Check Python"
ORG_NAME = "Local"
LOG = logging.getLogger("epc_check")


class WorkOrderStore:
    """SQLite persistence for EPC plans and encoding results."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS workorders (
                    workorder TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    retention_days INTEGER NOT NULL,
                    source_file TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS tags (
                    workorder TEXT NOT NULL REFERENCES workorders(workorder) ON DELETE CASCADE,
                    epc TEXT NOT NULL,
                    tid TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'READY',
                    ordinal INTEGER NOT NULL,
                    rssi TEXT NOT NULL DEFAULT '',
                    last_seen TEXT NOT NULL DEFAULT '',
                    article TEXT NOT NULL DEFAULT '',
                    cycle_time_ms INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(workorder, epc)
                );
            """)
            tag_columns = {row[1] for row in db.execute("PRAGMA table_info(tags)")}
            if "rssi" not in tag_columns:
                db.execute("ALTER TABLE tags ADD COLUMN rssi TEXT NOT NULL DEFAULT ''")
            if "last_seen" not in tag_columns:
                db.execute("ALTER TABLE tags ADD COLUMN last_seen TEXT NOT NULL DEFAULT ''")
            if "article" not in tag_columns:
                db.execute("ALTER TABLE tags ADD COLUMN article TEXT NOT NULL DEFAULT ''")
            if "cycle_time_ms" not in tag_columns:
                db.execute("ALTER TABLE tags ADD COLUMN cycle_time_ms INTEGER NOT NULL DEFAULT 0")
        self.cleanup_expired()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    def cleanup_expired(self) -> int:
        now = self._now().isoformat()
        with self._connect() as db:
            cur = db.execute("DELETE FROM workorders WHERE expires_at <= ?", (now,))
            return cur.rowcount

    def save_workorder(self, workorder: str, epcs: list[str], retention_days: int, source_file: str = "", articles: dict[str, str] | None = None) -> None:
        retention_days = min(30, max(1, int(retention_days)))
        now = self._now()
        with self._connect() as db:
            db.execute("""INSERT INTO workorders(workorder,created_at,expires_at,retention_days,source_file)
                VALUES(?,?,?,?,?) ON CONFLICT(workorder) DO UPDATE SET
                expires_at=excluded.expires_at, retention_days=excluded.retention_days,
                source_file=excluded.source_file""",
                (workorder, now.isoformat(), (now + timedelta(days=retention_days)).isoformat(), retention_days, source_file))
            next_index = db.execute("SELECT COALESCE(MAX(ordinal),-1)+1 FROM tags WHERE workorder=?", (workorder,)).fetchone()[0]
            for index, epc in enumerate(epcs):
                article = (articles or {}).get(epc, "")
                db.execute("""INSERT INTO tags(workorder,epc,ordinal,article) VALUES(?,?,?,?)
                    ON CONFLICT(workorder,epc) DO UPDATE SET article=CASE WHEN excluded.article!='' THEN excluded.article ELSE tags.article END""",
                    (workorder, epc, next_index + index, article))

    def list_workorders(self) -> list[dict[str, Any]]:
        self.cleanup_expired()
        with self._connect() as db:
            rows = db.execute("""SELECT w.workorder, w.expires_at, w.retention_days, COUNT(t.epc)
                FROM workorders w LEFT JOIN tags t ON t.workorder=w.workorder
                GROUP BY w.workorder ORDER BY w.created_at DESC""").fetchall()
        return [{"workorder": r[0], "expires_at": r[1], "retention_days": r[2], "count": r[3]} for r in rows]

    def load_workorder(self, workorder: str) -> list[dict[str, str]]:
        self.cleanup_expired()
        with self._connect() as db:
            rows = db.execute("SELECT epc,tid,status,rssi,last_seen,article,cycle_time_ms FROM tags WHERE workorder=? ORDER BY ordinal, epc", (workorder,)).fetchall()
        return [{"epc": r[0], "tid": r[1], "status": r[2], "rssi": r[3], "last_seen": r[4], "article": r[5], "cycle_time_ms": r[6]} for r in rows]

    def mark_encoded(self, workorder: str, epc: str, tid: str, rssi: str = "", last_seen: str = "", cycle_time_ms: int = 0) -> None:
        with self._connect() as db:
            db.execute("UPDATE tags SET tid=?, status='ENCODED', rssi=?, last_seen=?, cycle_time_ms=CASE WHEN ?>0 THEN ? ELSE cycle_time_ms END WHERE workorder=? AND epc=?", (tid, rssi, last_seen, cycle_time_ms, cycle_time_ms, workorder, epc))

    def mark_verified(self, workorder: str, epc: str, tid: str, rssi: str = "", last_seen: str = "", cycle_time_ms: int = 0) -> None:
        """Save a read-only verification result under the EPC actually read."""
        with self._connect() as db:
            db.execute("""INSERT INTO tags(workorder,epc,tid,status,ordinal,rssi,last_seen,cycle_time_ms)
                VALUES(?,?,?,'VERIFIED',COALESCE((SELECT MAX(ordinal)+1 FROM tags WHERE workorder=?),0),?,?,?)
                ON CONFLICT(workorder,epc) DO UPDATE SET tid=excluded.tid,status='VERIFIED',rssi=excluded.rssi,last_seen=excluded.last_seen,cycle_time_ms=excluded.cycle_time_ms""",
                (workorder, epc, tid, workorder, rssi, last_seen, cycle_time_ms))

    def update_cycle_time(self, workorder: str, epc: str, cycle_time_ms: int) -> None:
        with self._connect() as db:
            db.execute("UPDATE tags SET cycle_time_ms=? WHERE workorder=? AND epc=?", (cycle_time_ms, workorder, epc))

    def delete_workorder(self, workorder: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM workorders WHERE workorder=?", (workorder,))

    def replace_epc(self, workorder: str, old_epc: str, new_epc: str, tid: str, rssi: str = "", last_seen: str = "", cycle_time_ms: int = 0) -> None:
        with self._connect() as db:
            old = db.execute("SELECT ordinal FROM tags WHERE workorder=? AND epc=?", (workorder, old_epc)).fetchone()
            if old is None:
                return
            db.execute("DELETE FROM tags WHERE workorder=? AND epc=?", (workorder, old_epc))
            db.execute("""INSERT INTO tags(workorder,epc,tid,status,ordinal,rssi,last_seen,cycle_time_ms) VALUES(?,?,?,'ENCODED',?,?,?,?)
                ON CONFLICT(workorder,epc) DO UPDATE SET tid=excluded.tid,status='ENCODED',rssi=excluded.rssi,last_seen=excluded.last_seen,cycle_time_ms=excluded.cycle_time_ms""",
                (workorder, new_epc, tid, old[0], rssi, last_seen, cycle_time_ms))


@dataclass
class ReaderSettings:
    reader_type: str = "impinj"
    ip: str = "192.168.116.180"
    com_port: str = "COM12"
    com_baud_rate: int = 115200
    antennas: tuple[int, ...] = (1,)
    tx_power_dbm: float = 16.0
    sensitivity_dbm: int = -63
    trigger_duration: int = 60
    filter_duration: int = 10
    frequency: int = 1
    tid_start: int = 0
    tid_words: int = 6
    export_path: str = ""
    result_path: str = ""
    archive_path: str = ""
    roll_prefix: str = ""
    roll_id: str = "0000"
    timeout_ms: int = 1000
    gpi_port: int = 1
    gpi_active_state: str = "Either"
    gpo_ng_port: int = 1
    gpo_ok_port: int = 2
    stop_pulse_ms: int = 500
    resume_pulse_ms: int = 200
    sensor_tag_timeout_ms: int = 5000
    tid_read_attempts: int = 3
    epc_write_attempts: int = 3
    encode_timeout_ms: int = 25000
    sensor_rearm_delay_ms: int = 300
    skip_duplicate_tids: bool = False
    verify_after_write: bool = True
    lock_chip_profile: str = "auto"


class ReaderSignals(QObject):
    tag = Signal(dict)
    status = Signal(str, bool)
    write_result = Signal(dict)
    tid_read = Signal(dict)
    manual_read = Signal(dict)
    gpi_event = Signal(dict)


class ReaderWorker:
    """Small adapter around sllurp; its socket thread is managed by sllurp."""

    def __init__(self, settings: ReaderSettings, signals: ReaderSignals):
        self.settings = settings
        self.signals = signals
        self.client: Any = None
        self._access_started = False
        self._op_id = 40
        self._access_spec_id = secrets.randbelow(2**31 - 2) + 1
        self._encode_pending: dict[str, Any] | None = None
        self._gpi_last_state: dict[int, bool] = {}
        self._auto_trigger_armed = False
        self._known_tids: set[str] = set()
        self._known_tids_lock = Lock()
        self._inventory_state_enum: Any = None
        self._single_tag_capture = False
        self._single_tag_captured = False
        self._single_capture_required_epcs: set[str] = set()
        self._gpo_states: dict[int, bool] = {}

    def arm_single_tag_capture(self, required_epcs: list[str] | None = None) -> None:
        self._single_tag_capture = True
        self._single_tag_captured = False
        self._single_capture_required_epcs = {
            re.sub(r"[^0-9A-Fa-f]", "", epc).upper()
            for epc in (required_epcs or []) if epc
        }

    def disarm_single_tag_capture(self) -> None:
        self._single_tag_capture = False
        self._single_tag_captured = False
        self._single_capture_required_epcs = set()

    def set_known_tids(self, tids: list[str]) -> None:
        with self._known_tids_lock:
            self._known_tids = {re.sub(r"[^0-9A-Fa-f]", "", tid).upper() for tid in tids if tid}

    def remember_tid(self, tid: str) -> None:
        normalized = re.sub(r"[^0-9A-Fa-f]", "", tid).upper()
        if normalized:
            with self._known_tids_lock:
                self._known_tids.add(normalized)

    def has_known_tid(self, tid: str) -> bool:
        normalized = re.sub(r"[^0-9A-Fa-f]", "", tid).upper()
        with self._known_tids_lock:
            return normalized in self._known_tids

    @staticmethod
    def _first(tag: dict, *names: str, default: Any = "") -> Any:
        for name in names:
            if name in tag and tag[name] is not None:
                return tag[name]
        return default

    @classmethod
    def _epc_hex(cls, tag: dict) -> str:
        value = cls._first(tag, "EPC-96", "EPCData", "EPC")
        if isinstance(value, (bytes, bytearray, memoryview)):
            raw = bytes(value)
            # Some LLRP stacks provide ASCII EPC digits (e.g. b"e280...")
            # where binary EPC octets were expected. Preserve those digits;
            # otherwise display the binary octets as conventional EPC hex.
            try:
                ascii_value = raw.decode("ascii").strip()
                if len(ascii_value) % 2 == 0 and re.fullmatch(r"[0-9a-fA-F]+", ascii_value):
                    return ascii_value.upper()
            except UnicodeDecodeError:
                pass
            return raw.hex().upper()
        if hasattr(value, "hex") and not isinstance(value, str):
            try:
                raw = bytes(value)
                ascii_value = raw.decode("ascii").strip()
                if len(ascii_value) % 2 == 0 and re.fullmatch(r"[0-9a-fA-F]+", ascii_value):
                    return ascii_value.upper()
                return raw.hex().upper()
            except Exception:
                try:
                    return value.hex().upper()
                except Exception:
                    pass
        if isinstance(value, (list, tuple)):
            try:
                raw = bytes(value)
                ascii_value = raw.decode("ascii").strip()
                if len(ascii_value) % 2 == 0 and re.fullmatch(r"[0-9a-fA-F]+", ascii_value):
                    return ascii_value.upper()
                return raw.hex().upper()
            except Exception:
                return "".join(f"{int(part):02X}" for part in value)
        text = str(value).strip()
        if text.lower().startswith("0x"):
            text = text[2:]
        return text.replace(" ", "").upper()

    def _tag_report(self, reader: Any, tags: list[dict]) -> None:
        for tag in tags or []:
            epc = self._epc_hex(tag)
            if not epc:
                continue
            last_seen = self._first(tag, "LastSeenTimestampUTC", "LastSeenTimestamp")
            if isinstance(last_seen, datetime):
                seen_text = last_seen.astimezone().strftime("%Y-%m-%d %H:%M:%S")
            else:
                seen_text = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
            rssi = self._first(tag, "PeakRSSI", "RSSI", default="")
            antenna = self._first(tag, "AntennaID", "Antenna", default="")
            seen_count = self._first(tag, "TagSeenCount", "SeenCount", default=1)
            try:
                seen_count = max(1, int(seen_count))
            except (TypeError, ValueError):
                seen_count = 1
            report = {
                "epc": epc,
                "rssi": str(rssi),
                "antenna": str(antenna),
                "seen_count": seen_count,
                "last_seen": seen_text,
                "received_at": datetime.now(timezone.utc).timestamp(),
            }
            if self._single_tag_capture:
                if self._single_tag_captured:
                    continue
                if self._single_capture_required_epcs and epc not in self._single_capture_required_epcs:
                    LOG.warning("READER_EVENT retry_tag_rejected epc=%s required_epcs=%s rssi_dbm=%s", epc, ",".join(sorted(self._single_capture_required_epcs)), rssi)
                    continue
                self._single_tag_captured = True
                LOG.info("READER_EVENT single_tag_report epc=%s rssi_dbm=%s antenna=%s seen_count=%s", epc, rssi, antenna, seen_count)
            self.signals.tag.emit(report)

    @staticmethod
    def _enable_live_tag_reports(llrp_client: Any) -> None:
        """Ask the reader to report every observed tag without ending inventory.

        sllurp's default ROReportSpec uses N=0, which can buffer reports until
        the AISpec ends (for example, when Stop is pressed). Setting N=1 on
        the report trigger makes new EPCs reach the UI immediately. We leave
        the AISpec stop trigger untouched so inventory remains continuous.
        """
        original_get_rospec = llrp_client.getROSpec

        def live_get_rospec(*args: Any, **kwargs: Any) -> Any:
            rospec = original_get_rospec(*args, **kwargs)
            rospec["ROReportSpec"]["N"] = 1
            return rospec

        llrp_client.getROSpec = live_get_rospec

    def connect_and_inventory(self) -> None:
        try:
            try:
                from sllurp.llrp import LLRPReaderClient, LLRPReaderConfig, LLRPReaderState
                self._inventory_state_enum = LLRPReaderState
            except ImportError as exc:
                raise RuntimeError(
                    "The installed sllurp version is too old or has an incompatible API. Run "
                    'python -m pip install --upgrade "sllurp>=3.0,<4" and restart the application.'
                ) from exc

            config = LLRPReaderConfig(
                {
                    "antennas": list(self.settings.antennas),
                    "tx_power_dbm": self.settings.tx_power_dbm,
                    "tag_content_selector": {
                        "EnableROSpecID": False,
                        "EnableSpecIndex": False,
                        "EnableInventoryParameterSpecID": False,
                        "EnableAntennaID": True,
                        "EnableChannelIndex": True,
                        "EnablePeakRSSI": True,
                        "EnableFirstSeenTimestamp": False,
                        "EnableLastSeenTimestamp": True,
                        "EnableTagSeenCount": True,
                        "EnableAccessSpecID": False,
                    },
                    "event_selector": {"GPIEvent": True},
                    "gpi_ports_config": {self.settings.gpi_port: True},
                }
            )
            client = LLRPReaderClient(self.settings.ip, config=config)
            self._install_inventory_gpo_response_handler(client.llrp, LLRPReaderState)
            self._enable_live_tag_reports(client.llrp)
            client.add_tag_report_callback(self._tag_report)
            client.add_tag_report_callback(self._access_report)
            client.add_event_callback(self._reader_event)
            client.add_disconnected_callback(
                lambda _reader: self.signals.status.emit("Disconnected", False)
            )
            self.client = client
            client.connect()
            from threading import Event
            deadline = __import__("time").monotonic() + 10
            while client.llrp.state != LLRPReaderState.STATE_INVENTORYING and __import__("time").monotonic() < deadline:
                Event().wait(0.05)
            if client.llrp.state != LLRPReaderState.STATE_INVENTORYING:
                raise RuntimeError("Reader did not enter inventory mode within 10 seconds")
            # GPO states are latched by the reader and can outlive this app.
            # Clear the machine outputs immediately after every successful
            # connection, before Auto Encode can be enabled.
            output_ports = sorted({self.settings.gpo_ng_port, self.settings.gpo_ok_port})
            self._gpo_states.clear()
            for port in output_ports:
                self.set_gpo(port, False)
            self.signals.status.emit(
                f"Reading · {self.settings.ip} · GPO {', '.join(map(str, output_ports))} reset OFF", True
            )
        except Exception as exc:
            LOG.exception("Could not connect to reader")
            client = self.client
            self.client = None
            if client is not None:
                try:
                    client.disconnect(timeout=1)
                except Exception:
                    LOG.exception("Could not clean up failed reader connection")
            self.signals.status.emit(f"Connection error: {exc}", False)

    @staticmethod
    def _install_inventory_gpo_response_handler(llrp: Any, reader_state: Any) -> None:
        """sllurp drops GPO acknowledgements while inventorying or paused."""
        original = llrp.handleMessage
        def handle_with_gpo_ack(message: Any) -> None:
            if (message.getName() == "SET_READER_CONFIG_RESPONSE"
                    and llrp.state in (reader_state.STATE_INVENTORYING, reader_state.STATE_PAUSED)
                    and llrp._deferreds.get("SET_READER_CONFIG_RESPONSE")):
                llrp.processDeferreds("SET_READER_CONFIG_RESPONSE", message.isSuccess())
                return
            original(message)
        llrp.handleMessage = handle_with_gpo_ack

    def _reader_event(self, _reader: Any, event_data: dict) -> None:
        """Normalize sllurp event payloads and report every configured GPI change."""
        if not isinstance(event_data, dict):
            return
        raw_events = event_data.get("GPIEvent", [])
        if isinstance(raw_events, dict):
            raw_events = [raw_events]
        if not isinstance(raw_events, (list, tuple)):
            return
        for event in raw_events:
            if not isinstance(event, dict):
                continue
            try:
                port = int(event.get("GPIPortNum", event.get("GPIPortNumber", -1)))
            except (TypeError, ValueError):
                continue
            raw_state = event.get("GPIEvent", event.get("GPIData"))
            if raw_state is None:
                continue
            state = bool(raw_state)
            previous = self._gpi_last_state.get(port)
            self._gpi_last_state[port] = state
            if port != self.settings.gpi_port:
                continue
            configured_level = str(self.settings.gpi_active_state).lower()
            if configured_level == "either":
                active_edge = previous is None or previous != state
            else:
                active_state = configured_level == "high"
                active_edge = state == active_state and (previous is None or previous != state)
            self.signals.gpi_event.emit({
                "port": port, "state": state, "active_edge": active_edge,
            })

    def set_gpo(self, port: int, state: bool) -> None:
        self.set_gpos({int(port): bool(state)})

    def set_gpos(self, states: dict[int, bool]) -> None:
        """Set one or more GPOs in a single acknowledged reader command."""
        if self.client is None:
            raise RuntimeError("Reader is not connected")
        changed = {int(port): bool(state) for port, state in states.items()
                   if self._gpo_states.get(int(port)) != bool(state)}
        if not changed:
            LOG.info("READER_EVENT gpo_command_skipped states=%s reason=already_set",
                     ",".join(f"{p}:{'ON' if s else 'OFF'}" for p, s in states.items()))
            return
        started_at = time.monotonic()
        LOG.info("READER_EVENT gpo_command_batch states=%s",
                 ",".join(f"{p}:{'ON' if s else 'OFF'}" for p, s in changed.items()))
        # `state` is the application-level energized/de-energized state.
        # Speedway R420 GPOs are active pull-down switches: logic 0 sinks to
        # V-, while logic 1 is pulled up to V+ through 10 kOhm. Invert the
        # LLRP bit so UI/automation ON means the external relay is energized.
        # sllurp 3.x decodes GPOWriteData but does not provide an encoder for
        # this standard LLRP parameter. Register the standard 3-byte payload.
        from struct import pack
        from sllurp.llrp_proto import Param_struct
        gpo_param = Param_struct["GPOWriteData"]
        if "encode" not in gpo_param:
            gpo_param["encode"] = lambda par, _info: pack(
                ">HB", par["GPOPortNumber"], 0x80 if par["GPOData"] else 0
            )
        from threading import Event
        acknowledged = Event()
        result = {"success": False}
        def on_response(_reader_state: Any, success: bool, *_args: Any) -> None:
            result["success"] = bool(success)
            acknowledged.set()
        self.client.llrp._deferreds["SET_READER_CONFIG_RESPONSE"].append(on_response)
        self.client.llrp.sendMessage({"SET_READER_CONFIG": {
            "ResetToFactoryDefaults": False,
            "GPOWriteData": [
                {"GPOPortNumber": port, "GPOData": not state}
                for port, state in changed.items()
            ],
        }})
        if not acknowledged.wait(3):
            LOG.error("READER_EVENT gpo_ack_timeout states=%s elapsed_ms=%s", changed, int((time.monotonic()-started_at)*1000))
            raise TimeoutError("Reader did not acknowledge the GPO command within 3 seconds")
        if not result["success"]:
            LOG.error("READER_EVENT gpo_rejected states=%s", changed)
            raise RuntimeError("Reader rejected the GPO command")
        self._gpo_states.update(changed)
        LOG.info("READER_EVENT gpo_acknowledged states=%s elapsed_ms=%s", changed, int((time.monotonic()-started_at)*1000))

    def set_inventory_running(self, running: bool) -> None:
        """Pause/resume the configured ROSpec, waiting for sllurp's state change."""
        if self.client is None:
            raise RuntimeError("Reader is not connected")
        from threading import Event
        llrp = self.client.llrp
        states = self._inventory_state_enum
        if states is None:
            from sllurp.llrp import LLRPReaderState as states
        target = states.STATE_INVENTORYING if running else states.STATE_PAUSED
        if llrp.state == target:
            LOG.info("READER_EVENT inventory_already_%s state=%s", "running" if running else "paused", llrp.state)
            return
        started_at = time.monotonic()
        if running:
            if llrp.state == states.STATE_PAUSED:
                llrp.resume()
            elif llrp.state in (states.STATE_CONNECTED, states.STATE_DISCONNECTED):
                llrp.startInventory()
            else:
                raise RuntimeError(f"Cannot start inventory from reader state {llrp.state}")
        else:
            if llrp.state == states.STATE_INVENTORYING:
                llrp.pause()
            else:
                raise RuntimeError(f"Cannot pause inventory from reader state {llrp.state}")
        deadline = time.monotonic() + 3.0
        while llrp.state != target and time.monotonic() < deadline:
            Event().wait(0.02)
        if llrp.state != target:
            action = "start" if running else "pause"
            LOG.error("READER_EVENT inventory_%s_timeout elapsed_ms=%s state=%s", action, int((time.monotonic()-started_at)*1000), llrp.state)
            raise TimeoutError(f"Reader did not {action} inventory within 3 seconds")
        LOG.info("READER_EVENT inventory_%s_confirmed elapsed_ms=%s", "started" if running else "paused", int((time.monotonic()-started_at)*1000))

    def pause_inventory(self) -> None:
        self.set_inventory_running(False)

    def resume_inventory(self) -> None:
        self.set_inventory_running(True)

    def _access_report(self, _reader: Any, tags: list[dict]) -> None:
        for tag in tags or []:
            if not self._encode_pending:
                continue
            if self._encode_pending["phase"] == "read_tid":
                results = tag.get("C1G2ReadOpSpecResult") or []
                if isinstance(results, dict):
                    results = [results]
                for result in results:
                    if int(result.get("OpSpecID", -1)) != self._encode_pending["op_id"]:
                        continue
                    code = result.get("Result", "")
                    LOG.info("READER_EVENT tid_read_result epc=%s result=%s attempt=%s", self._encode_pending.get("old_epc", ""), code, self._encode_pending.get("tid_attempt", 1))
                    if str(code) not in {"0", "Success"}:
                        self._retry_or_finish_tid_read(str(code))
                        continue
                    raw_tid = result.get("ReadData", b"")
                    if isinstance(raw_tid, str):
                        tid = re.sub(r"[^0-9A-Fa-f]", "", raw_tid).upper()
                    else:
                        tid = bytes(raw_tid).hex().upper()
                    if not tid:
                        self._retry_or_finish_tid_read("Reader returned an empty TID")
                        continue
                    if self._encode_pending.get("mode") == "manual":
                        LOG.info("MANUAL_READ success epc=%s tid=%s", self._encode_pending.get("old_epc", ""), tid)
                        self.signals.manual_read.emit({"success": True, "tid": tid})
                        self._encode_pending = None
                        continue
                    if self._encode_pending.get("mode") == "verify":
                        pending = self._encode_pending
                        LOG.info("READER_EVENT verify_tag_success epc=%s tid=%s", pending.get("old_epc", ""), tid)
                        self.signals.tid_read.emit({"success": True, "mode": "verify", "epc": pending["old_epc"], "tid": tid, "row": pending["row"]})
                        self._encode_pending = None
                        continue
                    if self.has_known_tid(tid):
                        # A stationary/retriggered label must not consume the
                        # next Work Order EPC or create a second TID mapping.
                        self.signals.write_result.emit({
                            "success": False, "result": "DUPLICATE_TID", "tid": tid,
                            "epc": self._encode_pending["new_epc"],
                            "old_epc": self._encode_pending["old_epc"],
                            "row": self._encode_pending["row"],
                        })
                        self._encode_pending = None
                        continue
                    self._encode_pending["tid"] = tid
                    LOG.info("READER_EVENT tid_read_success epc=%s tid=%s", self._encode_pending.get("old_epc", ""), tid)
                    self.signals.tid_read.emit({"success": True, "tid": tid, "row": self._encode_pending["row"]})
                    if self._encode_pending["old_epc"] == self._encode_pending["new_epc"]:
                        # The tag already has the Work Order EPC. Reading its
                        # TID is sufficient; don't reject it or rewrite the EPC.
                        if self._encode_pending.get("lock_epc"):
                            try:
                                self._start_epc_lock(tid)
                            except Exception as exc:
                                self.signals.write_result.emit({
                                    "success": True,
                                    "lock_success": False,
                                    "lock_result": str(exc),
                                    "result": "EPC already matched; EPC lock command could not be started",
                                    "tid": tid,
                                    "epc": self._encode_pending["new_epc"],
                                    "old_epc": self._encode_pending["old_epc"],
                                    "row": self._encode_pending["row"],
                                    "num_words_written": 0,
                                })
                                self._encode_pending = None
                            continue
                        self.signals.write_result.emit({
                            "success": True, "result": "EPC already matches",
                            "lock_success": None,
                            "tid": tid, "epc": self._encode_pending["new_epc"],
                            "old_epc": self._encode_pending["old_epc"],
                            "row": self._encode_pending["row"],
                            "num_words_written": 0,
                        })
                        self._encode_pending = None
                    else:
                        try:
                            self._start_epc_write(tid)
                        except Exception as exc:
                            self.signals.write_result.emit({
                                "success": False, "result": str(exc),
                                "tid": tid, "epc": self._encode_pending["new_epc"],
                                "old_epc": self._encode_pending["old_epc"], "row": self._encode_pending["row"],
                            })
                            self._encode_pending = None
            elif self._encode_pending["phase"] == "write_epc":
                results = tag.get("C1G2WriteOpSpecResult") or tag.get("C1G2WriteOpSpecResultList") or []
                if isinstance(results, dict):
                    results = [results]
                for result in results:
                    if int(result.get("OpSpecID", -1)) != self._encode_pending["op_id"]:
                        continue
                    code = result.get("Result", "")
                    success = str(code) in {"0", "Success"}
                    LOG.info("READER_EVENT epc_write_result epc=%s result=%s attempt=%s words_written=%s", self._encode_pending.get("new_epc", ""), code, self._encode_pending.get("write_attempt", 1), result.get("NumWordsWritten", ""))
                    if not success and str(code) == "3":
                        attempt = int(self._encode_pending.get("write_attempt", 1))
                        max_attempts = max(1, int(self.settings.epc_write_attempts))
                        if attempt < max_attempts:
                            try:
                                self.signals.status.emit(
                                    f"EPC write power error · retry {attempt + 1}/{max_attempts}", True
                                )
                                self._start_epc_write(self._encode_pending.get("tid", ""))
                                continue
                            except Exception as exc:
                                self._encode_pending["retry_error"] = str(exc)
                    if success:
                        expected_words = len(self._encode_pending["new_epc"]) // 4
                        try:
                            words_written = int(result.get("NumWordsWritten", 0) or 0)
                        except (TypeError, ValueError):
                            words_written = 0
                        if words_written != expected_words:
                            self.signals.write_result.emit({
                                "success": False,
                                "result": "EPC_PARTIAL_WRITE",
                                "detail": f"Reader reported {words_written} of {expected_words} EPC words written",
                                "tid": self._encode_pending.get("tid", ""),
                                "epc": self._encode_pending["new_epc"],
                                "old_epc": self._encode_pending["old_epc"],
                                "row": self._encode_pending["row"],
                                "num_words_written": words_written,
                            })
                            self._encode_pending = None
                            continue
                        if (not self.settings.verify_after_write
                                and not self._encode_pending.get("lock_epc")):
                            LOG.warning("READER_EVENT epc_readback_skipped epc=%s reason=fast_mode", self._encode_pending.get("new_epc", ""))
                            self._emit_encode_complete(verified=False)
                            continue
                        try:
                            self._start_epc_verify(self._encode_pending["tid"])
                            continue
                        except Exception as exc:
                            outcome = {
                                "success": False,
                                "result": "EPC_VERIFY_START_FAILED",
                                "detail": str(exc),
                                "tid": self._encode_pending.get("tid", ""),
                                "epc": self._encode_pending["new_epc"],
                                "old_epc": self._encode_pending["old_epc"],
                                "row": self._encode_pending["row"],
                                "num_words_written": words_written,
                            }
                            self.signals.write_result.emit(outcome)
                            self._encode_pending = None
                            continue
                    outcome = {
                        "success": success,
                        "lock_success": None,
                        "result": str(code or "No result"),
                        "detail": self._encode_pending.get("retry_error", ""),
                        "write_attempts": int(self._encode_pending.get("write_attempt", 1)),
                        "tid": self._encode_pending.get("tid", ""),
                        "epc": self._encode_pending["new_epc"],
                        "old_epc": self._encode_pending["old_epc"],
                        "row": self._encode_pending["row"],
                        "num_words_written": result.get("NumWordsWritten", 0),
                    }
                    self.signals.write_result.emit(outcome)
                    self._encode_pending = None
            elif self._encode_pending["phase"] == "verify_epc":
                results = tag.get("C1G2ReadOpSpecResult") or []
                if isinstance(results, dict):
                    results = [results]
                for result in results:
                    if int(result.get("OpSpecID", -1)) != self._encode_pending["op_id"]:
                        continue
                    code = result.get("Result", "")
                    LOG.info("READER_EVENT epc_verify_result expected_epc=%s result=%s", self._encode_pending.get("new_epc", ""), code)
                    if str(code) not in {"0", "Success"}:
                        self.signals.write_result.emit({
                            "success": False,
                            "result": "EPC_VERIFY_READ_FAILED",
                            "detail": str(code or "No result"),
                            "tid": self._encode_pending.get("tid", ""),
                            "epc": self._encode_pending["new_epc"],
                            "old_epc": self._encode_pending["old_epc"],
                            "row": self._encode_pending["row"],
                        })
                        self._encode_pending = None
                        continue
                    raw_epc = result.get("ReadData", b"")
                    if isinstance(raw_epc, str):
                        actual_epc = re.sub(r"[^0-9A-Fa-f]", "", raw_epc).upper()
                    else:
                        actual_epc = bytes(raw_epc).hex().upper()
                    expected_epc = self._encode_pending["new_epc"]
                    LOG.info("READER_EVENT epc_verify_values expected_epc=%s actual_epc=%s tid=%s match=%s", expected_epc, actual_epc, self._encode_pending.get("tid", ""), actual_epc == expected_epc)
                    if actual_epc != expected_epc:
                        LOG.error("READER_EVENT epc_verify_mismatch expected_epc=%s actual_epc=%s tid=%s", expected_epc, actual_epc, self._encode_pending.get("tid", ""))
                        self.signals.write_result.emit({
                            "success": False,
                            "result": "EPC_VERIFY_MISMATCH",
                            "expected_epc": expected_epc,
                            "actual_epc": actual_epc,
                            "tid": self._encode_pending.get("tid", ""),
                            "epc": expected_epc,
                            "old_epc": self._encode_pending["old_epc"],
                            "row": self._encode_pending["row"],
                        })
                        self._encode_pending = None
                        continue
                    if self._encode_pending.get("lock_epc"):
                        try:
                            self._start_epc_lock(self._encode_pending["tid"])
                            continue
                        except Exception as exc:
                            self._emit_encode_complete(
                                lock_success=False, lock_result=str(exc), verified=True
                            )
                            continue
                    self._emit_encode_complete(verified=True)
            elif self._encode_pending["phase"] == "lock_epc":
                results = tag.get("C1G2LockOpSpecResult") or []
                if isinstance(results, dict):
                    results = [results]
                for result in results:
                    if int(result.get("OpSpecID", -1)) != self._encode_pending["op_id"]:
                        continue
                    code = result.get("Result", "")
                    lock_success = str(code) in {"0", "Success"}
                    LOG.info("READER_EVENT epc_lock_result tid=%s profile=%s result=%s success=%s",
                             self._encode_pending.get("tid", ""),
                             self._encode_pending.get("lock_profile", ""), code, lock_success)
                    self._emit_encode_complete(
                        lock_success=lock_success,
                        lock_result=str(code or "No result"),
                        verified=True,
                    )

    def _next_op_id(self) -> int:
        self._op_id = (self._op_id % 65534) + 1
        return self._op_id

    def _send_tid_read_attempt(self) -> None:
        if not self._encode_pending or self.client is None:
            return
        from sllurp.llrp import C1G2Read, C1G2TargetTag
        pending = self._encode_pending
        pending["op_id"] = self._next_op_id()
        LOG.info("READER_EVENT tid_read_command epc=%s attempt=%s op_id=%s", pending.get("old_epc", ""), pending.get("tid_attempt", 1), pending["op_id"])
        read_op = C1G2Read(
            OpSpecID=pending["op_id"], MB=2,
            WordPtr=self.settings.tid_start, WordCount=self.settings.tid_words,
        )
        epc_target = C1G2TargetTag(
            MB=1, Pointer=32, TagMask=pending["old_epc"], TagData=pending["old_epc"]
        )
        if self._access_started:
            self.client.llrp.nextAccess(
                opSpec=read_op, targetSpec=epc_target, stopAfterCount=1,
                accessSpecID=self._access_spec_id,
            )
        else:
            self.client.start_access_spec(
                op_spec=read_op, target_spec=epc_target,
                stop_after_count=1, access_spec_id=self._access_spec_id,
            )
            self._access_started = True

    def _retry_or_finish_tid_read(self, failure: str) -> None:
        pending = self._encode_pending
        if not pending:
            return
        attempt = int(pending.get("tid_attempt", 1))
        LOG.warning("READER_EVENT tid_read_failed epc=%s failure=%s attempt=%s max_attempts=%s", pending.get("old_epc", ""), failure, attempt, self.settings.tid_read_attempts)
        max_attempts = max(1, int(self.settings.tid_read_attempts))
        if attempt < max_attempts:
            pending["tid_attempt"] = attempt + 1
            try:
                self._send_tid_read_attempt()
                self.signals.status.emit(
                    f"TID read failed ({failure}) · retry {attempt + 1}/{max_attempts}", True
                )
                return
            except Exception as exc:
                failure = f"{failure}; retry could not start: {exc}"
        outcome = {
            "success": False, "result": failure, "row": pending["row"],
            "attempts": attempt, "mode": pending.get("mode", "encode"),
        }
        if pending.get("mode") == "manual":
            self.signals.manual_read.emit(outcome)
        else:
            self.signals.tid_read.emit(outcome)
        self._encode_pending = None

    def begin_manual_tid_read(self, current_epc: str) -> None:
        """Read TID from the tag currently selected by its inventoried EPC."""
        if self.client is None:
            raise RuntimeError("Reader is not connected")
        current_epc = re.sub(r"\s+", "", current_epc).upper()
        if not re.fullmatch(r"[0-9A-F]+", current_epc) or len(current_epc) % 4:
            raise ValueError("The selected tag EPC is invalid")
        if self._encode_pending:
            raise RuntimeError("Another tag access operation is already in progress")
        self._encode_pending = {
            "phase": "read_tid", "mode": "manual", "old_epc": current_epc,
            "new_epc": current_epc, "row": -1, "tid_attempt": 1,
        }
        try:
            self._send_tid_read_attempt()
        except Exception:
            self._encode_pending = None
            raise

    def begin_verify_tid(self, current_epc: str, row: int) -> None:
        """Read EPC/TID for a triggered tag without writing EPC memory."""
        if self.client is None:
            raise RuntimeError("Reader is not connected")
        current_epc = re.sub(r"\s+", "", current_epc).upper()
        if not re.fullmatch(r"[0-9A-F]+", current_epc) or len(current_epc) % 4:
            raise ValueError("The selected tag EPC is invalid")
        if self._encode_pending:
            raise RuntimeError("Another tag access operation is already in progress")
        self._encode_pending = {
            "phase": "read_tid", "mode": "verify", "old_epc": current_epc,
            "new_epc": current_epc, "row": row, "tid_attempt": 1,
        }
        try:
            self._send_tid_read_attempt()
        except Exception:
            self._encode_pending = None
            raise

    def begin_encode(self, current_epc: str, new_epc: str, row: int, lock_epc: bool = False) -> None:
        """Read the selected tag's immutable TID, then write the requested EPC."""
        if self.client is None:
            raise RuntimeError("Reader is not connected")
        current_epc = re.sub(r"\s+", "", current_epc).upper()
        new_epc = re.sub(r"\s+", "", new_epc).upper()
        if not re.fullmatch(r"[0-9A-F]+", current_epc) or not re.fullmatch(r"[0-9A-F]+", new_epc):
            raise ValueError("EPC must contain hexadecimal characters (0-9, A-F)")
        if len(current_epc) % 4 or len(new_epc) % 4:
            raise ValueError("EPC length must be a multiple of 4 hexadecimal characters (16-bit words)")
        if len(current_epc) != len(new_epc):
            raise ValueError("New EPC must have the same length as the tag current EPC")

        from sllurp.llrp import C1G2Read, C1G2TargetTag

        self._encode_pending = {
            "phase": "read_tid",
            "old_epc": current_epc,
            "new_epc": new_epc,
            "row": row,
            "lock_epc": bool(lock_epc),
            "op_id": self._next_op_id(),
            "tid_attempt": 1,
        }
        self._send_tid_read_attempt()

    def retry_encode_by_tid(
        self, current_epc: str, new_epc: str, tid: str, row: int, lock_epc: bool = False
    ) -> None:
        """Retry a failed EPC write against the exact TID from the failed attempt."""
        if self.client is None:
            raise RuntimeError("Reader is not connected")
        current_epc = re.sub(r"\s+", "", current_epc).upper()
        new_epc = re.sub(r"\s+", "", new_epc).upper()
        tid = re.sub(r"[^0-9A-Fa-f]", "", tid).upper()
        if not tid or not re.fullmatch(r"[0-9A-F]+", tid):
            raise ValueError("The failed attempt did not provide a valid TID")
        if not re.fullmatch(r"[0-9A-F]+", current_epc) or not re.fullmatch(r"[0-9A-F]+", new_epc):
            raise ValueError("The retry EPC is invalid")
        if len(current_epc) != len(new_epc) or len(new_epc) % 4:
            raise ValueError("The retry EPC length does not match the tag EPC length")
        self._encode_pending = {
            "phase": "write_epc", "old_epc": current_epc, "new_epc": new_epc,
            "row": row, "lock_epc": bool(lock_epc), "tid": tid,
            "write_attempt": 0, "retry_by_tid": True,
        }
        LOG.info("READER_EVENT exact_tid_retry_begin current_epc=%s target_epc=%s tid=%s", current_epc, new_epc, tid)
        self._start_epc_write(tid)

    def _start_epc_write(self, tid: str) -> None:
        if not self._encode_pending or self.client is None:
            return
        from sllurp.llrp import C1G2TargetTag, C1G2Write

        new_epc = self._encode_pending["new_epc"]
        self._encode_pending["phase"] = "write_epc"
        self._encode_pending["write_attempt"] = int(self._encode_pending.get("write_attempt", 0)) + 1
        self._encode_pending["op_id"] = self._next_op_id()
        LOG.info("READER_EVENT epc_write_command old_epc=%s new_epc=%s tid=%s attempt=%s op_id=%s", self._encode_pending.get("old_epc", ""), new_epc, tid, self._encode_pending["write_attempt"], self._encode_pending["op_id"])
        write_op = C1G2Write(
            OpSpecID=self._encode_pending["op_id"],
            MB=1,                 # EPC memory bank
            WordPtr=2,            # EPC data starts at word 2
            WriteDataWordCount=len(new_epc) // 4,
            WriteData=bytes.fromhex(new_epc),
        )
        tid_start = self.settings.tid_start
        target = C1G2TargetTag(MB=2, Pointer=tid_start * 16, TagMask=tid, TagData=tid)
        self.client.llrp.nextAccess(opSpec=write_op, targetSpec=target, stopAfterCount=1, accessSpecID=self._access_spec_id)

    def _start_epc_lock(self, tid: str) -> None:
        """Permalock EPC; use the required all-fields payload for NXP UCODE 9."""
        if not self._encode_pending or self.client is None:
            return
        from sllurp.llrp import C1G2Lock, C1G2LockPayload, C1G2TargetTag

        self._encode_pending["phase"] = "lock_epc"
        self._encode_pending["op_id"] = self._next_op_id()
        normalized_tid = re.sub(r"[^0-9A-Fa-f]", "", str(tid)).upper()
        detected_ucode9 = normalized_tid.startswith(("E2806915", "E2806995"))
        detected_ucode8 = normalized_tid.startswith(("E2806894", "E2806994"))
        configured_profile = str(getattr(self.settings, "lock_chip_profile", "auto") or "auto").lower()
        if configured_profile not in {"auto", "ucode9", "ucode8"}:
            configured_profile = "auto"

        # A manually selected profile must agree with the TID model. This is
        # particularly important for permanent locks, which cannot be undone.
        if configured_profile == "ucode9" and not detected_ucode9:
            raise RuntimeError(
                f"Lock profile is set to NXP UCODE 9, but TID {normalized_tid or '(unavailable)'} "
                "does not match the supported UCODE 9 prefixes E2806915/E2806995. "
                "No lock command was sent. Select Auto Detect or the correct chip type."
            )
        if configured_profile == "ucode8" and detected_ucode9:
            raise RuntimeError(
                f"Lock profile is set to NXP UCODE 8/8m, but TID {normalized_tid} "
                "matches NXP UCODE 9. No lock command was sent. Select Auto Detect or UCODE 9."
            )
        if configured_profile == "ucode8" and not detected_ucode8:
            raise RuntimeError(
                f"Lock profile is set to NXP UCODE 8/8m, but TID {normalized_tid or '(unavailable)'} "
                "does not match the supported UCODE 8/8m prefixes E2806894/E2806994. "
                "No lock command was sent. Select Auto Detect or the correct chip type."
            )

        use_ucode9_payload = detected_ucode9 if configured_profile == "auto" else configured_profile == "ucode9"
        # NXP UCODE 9 TIDs use model prefixes E2806915 / E2806995. Its data
        # sheet specifies that any Lock payload other than FFFFFh is rejected
        # with a tag error. Build that payload through the five standard
        # C1G2LockPayload fields (DataField 0..4, each Permalock).
        if use_ucode9_payload:
            payloads = [
                C1G2LockPayload(Privilege=1, DataField=field)
                for field in range(5)
            ]
            self._encode_pending["lock_profile"] = f"NXP UCODE 9 all-field Permalock (FFFFFh; setting={configured_profile})"
            LOG.info("READER_EVENT epc_lock_profile chip=NXP_UCODE9 setting=%s payload=FFFFF tid=%s", configured_profile, normalized_tid)
        else:
            payloads = [C1G2LockPayload(Privilege=1, DataField=2)]
            self._encode_pending["lock_profile"] = f"NXP UCODE 8/8m EPC-only Permalock (setting={configured_profile})"
            LOG.info("READER_EVENT epc_lock_profile chip=NXP_UCODE8 setting=%s payload=EPC_only tid=%s", configured_profile, normalized_tid)
        LOG.info("READER_EVENT epc_lock_command tid=%s op_id=%s payload_fields=%s", normalized_tid, self._encode_pending["op_id"], len(payloads))
        lock_op = C1G2Lock(
            OpSpecID=self._encode_pending["op_id"],
            AccessPassword=0,
            # Privilege 1 = Permalock. UCODE 9 requires all five fields;
            # UCODE 8/8m receives DataField 2 only (EPC memory), leaving any
            # User memory permissions unchanged.
            LockPayload=payloads,
        )
        target = C1G2TargetTag(MB=2, Pointer=self.settings.tid_start * 16, TagMask=tid, TagData=tid)
        self.client.llrp.nextAccess(
            opSpec=lock_op, targetSpec=target, stopAfterCount=1,
            accessSpecID=self._access_spec_id,
        )

    def _start_epc_verify(self, tid: str) -> None:
        """Read back the written EPC by TID before reporting a successful encode."""
        if not self._encode_pending or self.client is None:
            return
        from sllurp.llrp import C1G2Read, C1G2TargetTag

        expected_epc = self._encode_pending["new_epc"]
        self._encode_pending["phase"] = "verify_epc"
        self._encode_pending["op_id"] = self._next_op_id()
        LOG.info("READER_EVENT epc_verify_command expected_epc=%s tid=%s op_id=%s", expected_epc, tid, self._encode_pending["op_id"])
        verify_op = C1G2Read(
            OpSpecID=self._encode_pending["op_id"],
            MB=1,                 # EPC memory bank
            WordPtr=2,            # EPC data starts at word 2
            WordCount=len(expected_epc) // 4,
        )
        target = C1G2TargetTag(
            MB=2, Pointer=self.settings.tid_start * 16,
            TagMask=tid, TagData=tid,
        )
        self.client.llrp.nextAccess(
            opSpec=verify_op, targetSpec=target, stopAfterCount=1,
            accessSpecID=self._access_spec_id,
        )

    def _emit_encode_complete(
        self,
        lock_success: bool | None = None,
        lock_result: str = "",
        verified: bool = False,
    ) -> None:
        pending = self._encode_pending
        if not pending:
            return
        if lock_success is True:
            result_text = f"EPC write verified and {pending.get('lock_profile', 'EPC memory Permalock')} succeeded"
        elif lock_success is False:
            result_text = "EPC write verified, but EPC memory lock failed"
        else:
            result_text = "EPC write verified" if verified else "EPC write acknowledged; read-back verification skipped"
        self.signals.write_result.emit({
            "success": True,
            "verified": bool(verified),
            "lock_success": lock_success,
            "lock_result": lock_result,
            "lock_profile": pending.get("lock_profile", ""),
            "result": result_text,
            "tid": pending.get("tid", ""),
            "epc": pending["new_epc"],
            "old_epc": pending["old_epc"],
            "row": pending["row"],
            "num_words_written": len(pending["new_epc"]) // 4,
        })
        self._encode_pending = None

    def arm_next_trigger(self) -> None:
        self._auto_trigger_armed = True

    def stop(self) -> None:
        if self.client is not None:
            try:
                self.client.disconnect(timeout=2)
            except Exception:
                LOG.exception("Error while disconnecting reader")
            self.client = None


class IBAT2000ReaderWorker:
    """32-bit vendor SDK bridge for IBAT2000 COM readers. Verify/inventory only."""

    supports_gpio = False
    supports_encode = False

    def __init__(self, settings: ReaderSettings, signals: ReaderSignals):
        self.settings = settings
        self.signals = signals
        self.client: subprocess.Popen[str] | None = None
        self._process_lock = Lock()
        self._latest: dict[str, Any] | None = None
        self._stopping = False

    def connect_and_inventory(self) -> None:
        bridge = Path(__file__).resolve().with_name("ibat2000_bridge.exe")
        dll = Path(__file__).resolve().with_name("IBAT2000_CTRL.dll")
        if not bridge.exists():
            self.signals.status.emit(
                "Connection error: IBAT2000 bridge is missing. Run run_windows.bat to build it.", False
            )
            return
        if not dll.exists():
            self.signals.status.emit(
                "Connection error: IBAT2000_CTRL.dll is missing beside the application.", False
            )
            return
        try:
            self.client = subprocess.Popen(
                [str(bridge), self.settings.com_port, str(self.settings.com_baud_rate)],
                cwd=str(bridge.parent), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                bufsize=1, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert self.client.stdout is not None
            connected = False
            for line in self.client.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    LOG.info("IBAT2000 bridge: %s", line)
                    continue
                kind = message.get("type")
                if kind == "status":
                    ok = bool(message.get("connected"))
                    connected = connected or ok
                    self.signals.status.emit(str(message.get("message", "IBAT2000 status")), ok)
                    if not ok:
                        break
                elif kind == "tag":
                    report = {
                        "epc": str(message.get("epc", "")),
                        "tid": str(message.get("tid", "")),
                        "rssi": str(message.get("rssi", "")),
                        "seen_count": int(message.get("seen_count", 1)),
                        "received_at": float(message.get("received_at", time.time())),
                        "last_seen": str(message.get("last_seen", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))),
                        "antenna": int(message.get("antenna", 0)),
                    }
                    self._latest = report
                    self.signals.tag.emit(report)
            if self.client and self.client.poll() is None and not self._stopping:
                self.signals.status.emit("Disconnected", False)
            elif not connected and not self._stopping and self.client:
                code = self.client.poll()
                self.signals.status.emit(f"Connection error: IBAT2000 bridge exited ({code}).", False)
        except Exception as exc:
            LOG.exception("IBAT2000 connection failed")
            self.signals.status.emit(f"Connection error: {exc}", False)

    def _send(self, command: str) -> None:
        process = self.client
        if process is None or process.poll() is not None or process.stdin is None:
            raise RuntimeError("IBAT2000 reader is not connected.")
        with self._process_lock:
            process.stdin.write(command + "\n")
            process.stdin.flush()

    def pause_inventory(self) -> None:
        if self.client is not None and self.client.poll() is None:
            self._send("pause")

    def resume_inventory(self) -> None:
        if self.client is not None and self.client.poll() is None:
            self._send("resume")

    def disarm_single_tag_capture(self) -> None:
        return

    def arm_single_tag_capture(self, required_epcs: list[str] | None = None) -> None:
        return

    def set_known_tids(self, tids: list[str]) -> None:
        return

    def begin_manual_tid_read(self, current_epc: str) -> None:
        latest = self._latest
        if not latest or latest.get("epc") != current_epc or not latest.get("tid"):
            raise RuntimeError("No recent TID was returned by the IBAT2000 inventory. Present the tag and retry.")
        result = {"success": True, "tid": latest["tid"], "result": 0, "attempts": 1}
        Thread(target=lambda: self.signals.manual_read.emit(result), daemon=True).start()

    def begin_encode(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("IBAT2000 mode currently supports Verify/inventory only. EPC write and GPIO control are not enabled yet.")

    def set_gpo(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("GPIO control is not enabled for IBAT2000 mode yet.")

    def set_gpos(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("GPIO control is not enabled for IBAT2000 mode yet.")

    def stop(self) -> None:
        self._stopping = True
        process = self.client
        self.client = None
        if process is None:
            return
        try:
            if process.poll() is None and process.stdin is not None:
                with self._process_lock:
                    process.stdin.write("quit\n")
                    process.stdin.flush()
                process.wait(timeout=3)
        except Exception:
            try:
                process.terminate()
                process.wait(timeout=2)
            except Exception:
                process.kill()


class HttpBatchWorker(QThread):
    """Submit each article row to the label service and save its response."""

    completed = Signal(dict)
    URL = "http://www.labelvantage.itl-group.com/cgi-bin/wspd_cgi.sh/WService=lvprint/rfid-serial-curl-new-vs.html"
    SEARCH_URL = "https://labelvantage.itl-group.com/cgi-bin/wspd_cgi.sh/WService=lvlive/itl700p-rfid.html"

    def __init__(self, source_file: str, output_dir: str, parent: QObject | None = None):
        super().__init__(parent)
        self.source_file = source_file
        self.output_dir = output_dir

    @staticmethod
    def _normalise_header(value: Any) -> str:
        return re.sub(r"[^a-z0-9]", "", str(value or "").strip().lower())

    @staticmethod
    def _parse_html_rows(markup: str) -> list[list[str]]:
        class Rows(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.rows: list[list[str]] = []
                self.row: list[str] | None = None
                self.cell: list[str] | None = None

            def handle_starttag(self, tag, attrs):
                if tag == "tr":
                    self.row = []
                elif tag in {"td", "th"} and self.row is not None:
                    self.cell = []
                elif tag == "br" and self.cell is not None:
                    self.cell.append(" ")

            def handle_data(self, data):
                if self.cell is not None:
                    self.cell.append(data)

            def handle_endtag(self, tag):
                if tag in {"td", "th"} and self.cell is not None and self.row is not None:
                    self.row.append(re.sub(r"\s+", " ", "".join(self.cell)).strip())
                    self.cell = None
                elif tag == "tr" and self.row is not None:
                    if self.row:
                        self.rows.append(self.row)
                    self.row = None
                    self.cell = None

        parser = Rows()
        parser.feed(markup)
        return parser.rows

    @staticmethod
    def _sequence_number(value: str) -> int | None:
        digits = re.sub(r"\D", "", value)
        return int(digits) if digits else None

    def _find_generated_sequences(self, body: bytes, jobs: list[tuple[str, str, str, int]]) -> dict[tuple[str, int], int]:
        text = body.decode("utf-8-sig", errors="replace")
        found: dict[tuple[str, int], int] = {}
        for workorder, _qty, article, line_no in jobs:
            # The print endpoint returns lines like "27269727|354"; 354 is
            # the Start Seq used to locate this exact newly generated record.
            match = re.search(rf"(?m)^\s*{re.escape(article)}\|(\d+)\s*$", text)
            if not match:
                raise RuntimeError(f"Response for row {line_no} does not contain article|StartSeq for article {article}.")
            found[(article, line_no)] = int(match.group(1))
        return found

    def _lookup_epc_ranges(
        self,
        workorder: str,
        jobs: list[tuple[str, str, str, int]],
        generated_sequences: dict[tuple[str, int], int],
        cookie_jar: str,
    ) -> list[str]:
        command = [
            "curl.exe", "-sS", "-f", "-b", cookie_jar, "-c", cookie_jar,
            "-d", "recordcount=0", "-d", "customer=",
            "-d", "currentpage=1", "-d", "idxname=startseqdes", "-d", "search=worksorderno",
            "--data-urlencode", f"searchtext={workorder}", self.SEARCH_URL,
        ]
        response = subprocess.run(command, capture_output=True, timeout=180, check=False)
        if response.returncode != 0:
            detail = response.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"Could not query EPC for Work Order: {detail or 'curl returned an error'}")

        text = response.stdout.decode("utf-8-sig", errors="replace")
        stamp = datetime.now().strftime("%Y%m%d_%H%M_%S")
        safe_workorder = re.sub(r"[^A-Za-z0-9_-]", "_", workorder)
        debug_path = Path(self.output_dir) / f"lvsearch_{safe_workorder}_{stamp}.html"
        def save_debug_response() -> None:
            if not debug_path.exists():
                debug_path.write_text(text, encoding="utf-8")

        rows = self._parse_html_rows(text)
        if not rows:
            save_debug_response()
            raise RuntimeError(
                "Search response does not contain an RFID Print Enquiry table "
                f"(a LabelVantage login session may be required). Response saved to {debug_path}."
            )
        epcs: list[str] = []
        for workorder_row, qty, article, line_no in jobs:
            start_sequence = generated_sequences[(article, line_no)]
            match_row = None
            for cells in rows:
                # RFID Print Enquiry columns: Work Order, ..., SKU/Barcode,
                # Start EPC, End EPC, Start Seq, End Seq, Qty.
                if len(cells) < 11:
                    continue
                if cells[0] != workorder_row or cells[5] != article:
                    continue
                if self._sequence_number(cells[8]) == start_sequence:
                    match_row = cells
                    break
            if match_row is None:
                save_debug_response()
                raise RuntimeError(
                    f"New row not found in search results: Work Order {workorder_row}, "
                    f"article {article}, Start Seq {start_sequence}. Search response saved to {debug_path}."
                )
            start_epc, end_epc = match_row[6].upper(), match_row[7].upper()
            if not re.fullmatch(r"[0-9A-F]+", start_epc) or not re.fullmatch(r"[0-9A-F]+", end_epc) or len(start_epc) != len(end_epc):
                save_debug_response()
                raise RuntimeError(f"Invalid Start/End EPC for article {article}: {start_epc} – {end_epc}")
            first, last = int(start_epc, 16), int(end_epc, 16)
            expected_qty = int(qty)
            if last < first or last - first + 1 != expected_qty:
                save_debug_response()
                raise RuntimeError(
                    f"EPC range for article {article} does not match qty={qty}: "
                    f"{start_epc} – {end_epc}. Search response saved to {debug_path}."
                )
            epcs.extend(f"{value:0{len(start_epc)}X}" for value in range(first, last + 1))
        return epcs

    def run(self) -> None:
        cookie_jar: Path | None = None
        try:
            with open(self.source_file, "r", encoding="utf-8-sig", newline="") as f:
                sample = f.read(4096)
                f.seek(0)
                try:
                    dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
                except csv.Error:
                    dialect = csv.excel
                reader = csv.DictReader(f, dialect=dialect)
                headers = {self._normalise_header(name): name for name in (reader.fieldnames or [])}
                required = {"worksorderno", "qty", "article"}
                # The provided export calls the article field "articleno".
                if "article" not in headers and "articleno" in headers:
                    headers["article"] = headers["articleno"]
                missing = required - headers.keys()
                if missing:
                    raise ValueError("Missing columns in TXT file: " + ", ".join(sorted(missing)))
                jobs = []
                for line_no, row in enumerate(reader, start=2):
                    workorder = str(row.get(headers["worksorderno"]) or "").strip()
                    qty = str(row.get(headers["qty"]) or "").strip()
                    article = str(row.get(headers["article"]) or "").strip()
                    if not (workorder or qty or article):
                        continue
                    if not (workorder and qty and article):
                        raise ValueError(f"Row {line_no}: Worksorderno, qty, and articleno are required.")
                    if not qty.isdecimal() or int(qty) < 1:
                        raise ValueError(f"Row {line_no}: qty must be a positive integer.")
                    jobs.append((workorder, qty, article, line_no))
            if not jobs:
                raise ValueError("File contains no data rows to submit.")
            workorders = {job[0] for job in jobs}
            if len(workorders) != 1:
                raise ValueError("A TXT file must contain exactly one Worksorderno for accurate EPC lookup.")

            output = Path(self.output_dir)
            output.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M_%S")
            cookie_jar = Path(tempfile.gettempdir()) / f"lv_curl_{timestamp}_{id(self)}.cookies"
            cookie_jar.touch()
            results = []
            job_responses = []
            for index, (workorder, qty, article, line_no) in enumerate(jobs, start=1):
                safe_article = re.sub(r"[^A-Za-z0-9_-]", "_", article)
                filename = f"lvoutput_rfid_{timestamp}_{index:02d}_{safe_article}.txt"
                output_path = output / filename
                command = [
                    "curl.exe", "-sS", "-f", "-b", str(cookie_jar), "-c", str(cookie_jar), "-d", "usr=super",
                    "--data-urlencode", f"worksorderno={workorder}",
                    "--data-urlencode", f"qty={qty}",
                    "--data-urlencode", f"article={article}",
                    self.URL,
                ]
                completed = subprocess.run(command, capture_output=True, timeout=180, check=False)
                if completed.returncode != 0:
                    detail = completed.stderr.decode("utf-8", errors="replace").strip()
                    raise RuntimeError(f"Row {line_no} (article {article}) failed: {detail or 'curl returned an error'}")
                if not completed.stdout:
                    raise RuntimeError(f"Row {line_no} (article {article}): server returned an empty response.")
                output_path.write_bytes(completed.stdout)
                results.append(str(output_path))
                job_responses.append((completed.stdout, (workorder, qty, article, line_no)))

            # Resolve sequence IDs returned by the print endpoint, then query
            # RFID Print Enquiry once and extract EPC ranges for this batch.
            all_jobs = [job for _body, job in job_responses]
            sequence_map: dict[tuple[str, int], int] = {}
            for response_body, job in job_responses:
                sequence_map.update(self._find_generated_sequences(response_body, [job]))
            epc_values = self._lookup_epc_ranges(next(iter(workorders)), all_jobs, sequence_map, str(cookie_jar))
            epc_articles: dict[str, str] = {}
            epc_offset = 0
            for _workorder, qty, article, _line_no in all_jobs:
                article_count = int(qty)
                for planned_epc in epc_values[epc_offset:epc_offset + article_count]:
                    epc_articles[planned_epc] = article
                epc_offset += article_count
            from openpyxl import Workbook
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "EPC"
            sheet.append(["EPC"])
            for epc in epc_values:
                sheet.append([epc])
            safe_workorder = re.sub(r"[^A-Za-z0-9_-]", "_", next(iter(workorders)))
            xlsx_path = output / f"{safe_workorder}_EPC_{timestamp}.xlsx"
            workbook.save(xlsx_path)
            self.completed.emit({"success": True, "files": results, "xlsx": str(xlsx_path), "epc_count": len(epc_values), "workorder": next(iter(workorders)), "epcs": epc_values, "articles": epc_articles})
        except Exception as exc:
            self.completed.emit({"success": False, "error": str(exc)})
        finally:
            if cookie_jar is not None:
                try:
                    cookie_jar.unlink(missing_ok=True)
                except OSError:
                    pass


class SettingsDialog(QDialog):
    def __init__(self, settings: ReaderSettings, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.resize(760, 560)
        self.settings = settings

        tabs = QTabWidget()
        reader_tab = QWidget()
        outer = QVBoxLayout(reader_tab)
        grid = QGridLayout()

        reader_group = QGroupBox("Reader #1")
        reader_form = QFormLayout(reader_group)
        self.model = QComboBox()
        self.model.addItems(["R420", "R220"])
        self.ip = QLineEdit(settings.ip)
        self.com_port = QLineEdit(settings.com_port)
        self.com_port.setPlaceholderText("COM12")
        self.com_baud_rate = QComboBox()
        self.com_baud_rate.addItems(["9600", "19200", "38400", "57600", "115200", "230400", "460800", "921600"])
        self.com_baud_rate.setCurrentText(str(settings.com_baud_rate))
        self.power = QComboBox()
        self.power.addItems([str(n) for n in range(10, 31)])
        self.power.setCurrentText(str(int(settings.tx_power_dbm)))
        self.sensitivity = QComboBox()
        self.sensitivity.addItems([str(n) for n in range(-80, -29)])
        self.sensitivity.setCurrentText(str(settings.sensitivity_dbm))
        self.trigger_duration = QComboBox()
        self.trigger_duration.addItems(["10", "20", "30", "60", "90", "120"])
        self.trigger_duration.setCurrentText(str(settings.trigger_duration))
        self.filter_duration = QComboBox()
        self.filter_duration.addItems(["0", "5", "10", "20", "50", "100"])
        self.filter_duration.setCurrentText(str(settings.filter_duration))
        self.frequency = QLineEdit(str(settings.frequency))
        self.antenna_checks: list[QCheckBox] = []
        antenna_row = QWidget()
        antenna_layout = QHBoxLayout(antenna_row)
        antenna_layout.setContentsMargins(0, 0, 0, 0)
        for n in range(1, 5):
            check = QCheckBox(str(n))
            check.setChecked(n in settings.antennas)
            self.antenna_checks.append(check)
            antenna_layout.addWidget(check)
        reader_form.addRow("ReaderMode", self.model)
        reader_form.addRow("ReaderIP", self.ip)
        reader_form.addRow("IBAT2000 COM port", self.com_port)
        reader_form.addRow("IBAT2000 baud rate", self.com_baud_rate)
        ibat_note = QLabel("IBAT2000 test uses the vendor 32-bit SDK bridge. This build supports inventory/Verify and manual EPC/TID/RSSI inspection. Auto Encode, writing, and GPIO controls are disabled for IBAT2000.")
        ibat_note.setWordWrap(True)
        reader_form.addRow(ibat_note)
        reader_form.addRow("AntennaNum", antenna_row)
        reader_form.addRow("AntennaPower (dBm)", self.power)
        reader_form.addRow("Sensitivity (dBm)", self.sensitivity)
        reader_form.addRow("TriggerDuration", self.trigger_duration)
        reader_form.addRow("FilteringDuration", self.filter_duration)
        reader_form.addRow("Frequency index", self.frequency)
        gpio_row = QWidget()
        gpio_layout = QHBoxLayout(gpio_row)
        gpio_layout.setContentsMargins(0, 0, 0, 0)
        self.gpi_port = QComboBox()
        self.gpi_port.addItems(["1", "2", "3", "4"])
        self.gpi_port.setCurrentText(str(settings.gpi_port))
        self.gpi_active_state = QComboBox()
        self.gpi_active_state.addItems(["Either", "High", "Low"])
        self.gpi_active_state.setCurrentText(settings.gpi_active_state)
        self.gpo_ng_port = QComboBox()
        self.gpo_ng_port.addItems(["1", "2", "3", "4"])
        self.gpo_ng_port.setCurrentText(str(settings.gpo_ng_port))
        self.gpo_ok_port = QComboBox()
        self.gpo_ok_port.addItems(["1", "2", "3", "4"])
        self.gpo_ok_port.setCurrentText(str(settings.gpo_ok_port))
        gpio_layout.addWidget(QLabel("Sensor GPI"))
        gpio_layout.addWidget(self.gpi_port)
        gpio_layout.addWidget(QLabel("Active level"))
        gpio_layout.addWidget(self.gpi_active_state)
        gpio_layout.addWidget(QLabel("NG / Stop"))
        gpio_layout.addWidget(self.gpo_ng_port)
        gpio_layout.addWidget(QLabel("OK / Continue"))
        gpio_layout.addWidget(self.gpo_ok_port)
        reader_form.addRow("GPIO ports", gpio_row)

        tid_group = QGroupBox("TID")
        tid_form = QFormLayout(tid_group)
        self.tid_start = QSpinBox()
        self.tid_start.setRange(0, 1024)
        self.tid_start.setValue(settings.tid_start)
        self.tid_words = QSpinBox()
        self.tid_words.setRange(1, 64)
        self.tid_words.setValue(settings.tid_words)
        tid_form.addRow("TID Start (word)", self.tid_start)
        tid_form.addRow("TID Length (word)", self.tid_words)
        tid_note = QLabel("When you click Write, the app reads the selected number of TID words and uses the TID to target the tag for EPC writing.")
        tid_note.setWordWrap(True)
        tid_form.addRow(tid_note)
        grid.addWidget(reader_group, 0, 0)
        grid.addWidget(tid_group, 0, 1)
        outer.addLayout(grid)

        paths_group = QGroupBox("Information and Paths")
        paths_form = QFormLayout(paths_group)
        self.roll_prefix = QLineEdit(settings.roll_prefix)
        self.roll_id = QLineEdit(settings.roll_id)
        self.timeout = QSpinBox()
        self.timeout.setRange(100, 60000)
        self.timeout.setValue(settings.timeout_ms)
        paths_form.addRow("Roll ID prefix", self.roll_prefix)
        paths_form.addRow("Roll ID", self.roll_id)
        paths_form.addRow("Timeout (ms)", self.timeout)
        self.path_edits: dict[str, QLineEdit] = {}
        for title, key in [("Export path", "export_path"), ("Result path", "result_path"), ("Archive path", "archive_path")]:
            line = QLineEdit(getattr(settings, key))
            button = QPushButton("Browse...")
            button.clicked.connect(lambda _=False, edit=line: self._choose_dir(edit))
            row = QWidget()
            h = QHBoxLayout(row)
            h.setContentsMargins(0, 0, 0, 0)
            h.addWidget(line, 1)
            h.addWidget(button)
            paths_form.addRow(title, row)
            self.path_edits[key] = line
        outer.addWidget(paths_group)
        outer.addStretch(1)
        tabs.addTab(reader_tab, "Reader")

        auto_tab = QWidget()
        auto_layout = QVBoxLayout(auto_tab)
        timing_group = QGroupBox("Auto Encode Timing")
        timing_form = QFormLayout(timing_group)
        self.lock_chip_profile = QComboBox()
        self.lock_chip_profile.addItem("Auto Detect from TID (recommended)", "auto")
        self.lock_chip_profile.addItem("NXP UCODE 9", "ucode9")
        self.lock_chip_profile.addItem("NXP UCODE 8 / 8m", "ucode8")
        profile_index = self.lock_chip_profile.findData(settings.lock_chip_profile)
        self.lock_chip_profile.setCurrentIndex(profile_index if profile_index >= 0 else 0)
        self.lock_chip_profile.setToolTip(
            "Auto Detect uses the TID to select the UCODE 9 all-fields payload for E2806915/E2806995; other tags use EPC-only Permalock. "
            "Select UCODE 8/8m for EPC-only Permalock and leave any User memory permissions unchanged."
        )
        self.stop_pulse = QLineEdit(str(settings.stop_pulse_ms))
        self.stop_pulse.setValidator(QIntValidator(50, 5000, self))
        self.stop_pulse.setMaximumWidth(150)
        self.stop_pulse.setToolTip("How long NG OUT 1 stays on to stop the conveyor at the sensor.")
        self.resume_pulse = QLineEdit(str(settings.resume_pulse_ms))
        self.resume_pulse.setValidator(QIntValidator(50, 5000, self))
        self.resume_pulse.setMaximumWidth(150)
        self.resume_pulse.setToolTip("How long OK OUT 2 stays on after a verified successful encode.")
        self.tid_read_attempts = QLineEdit(str(settings.tid_read_attempts))
        self.tid_read_attempts.setValidator(QIntValidator(1, 10, self))
        self.tid_read_attempts.setMaximumWidth(150)
        self.tid_read_attempts.setToolTip("Number of read attempts for TID after a sensor trigger. No time-based tag wait is used.")
        self.epc_write_attempts = QLineEdit(str(settings.epc_write_attempts))
        self.epc_write_attempts.setValidator(QIntValidator(1, 5, self))
        self.epc_write_attempts.setMaximumWidth(150)
        self.epc_write_attempts.setToolTip("Total EPC write attempts when the tag reports insufficient power. The EPC is verified after a successful write.")
        self.encode_timeout = QLineEdit(str(settings.encode_timeout_ms))
        self.encode_timeout.setValidator(QIntValidator(5000, 120000, self))
        self.encode_timeout.setMaximumWidth(150)
        self.encode_timeout.setToolTip("Maximum time allowed for reading TID, writing EPC, and verifying the result.")
        self.sensor_rearm_delay = QLineEdit(str(settings.sensor_rearm_delay_ms))
        self.sensor_rearm_delay.setValidator(QIntValidator(0, 60000, self))
        self.sensor_rearm_delay.setMaximumWidth(150)
        self.sensor_rearm_delay.setToolTip("Require the sensor to remain in its clear state for this long before the next label can trigger. Increase this to filter brief sensor dropouts while a long label remains in the read zone.")
        self.skip_duplicate_tids = QCheckBox("Skip TIDs already encoded in this Work Order")
        self.skip_duplicate_tids.setChecked(bool(settings.skip_duplicate_tids))
        self.skip_duplicate_tids.setToolTip("When enabled, a tag whose TID is already assigned will not consume the next EPC; the conveyor continues to the next label. When disabled, duplicate TID is treated as an NG fault.")
        self.verify_after_write = QCheckBox("Read EPC back after writing (recommended)")
        self.verify_after_write.setChecked(bool(settings.verify_after_write))
        self.verify_after_write.setToolTip("When disabled, the app saves time by trusting the reader's write-success response. The app cannot confirm that EPC data was actually written correctly. Permanent locking always requires read-back verification.")
        timing_form.addRow("Lock chip type", self.lock_chip_profile)
        timing_form.addRow("NG / Stop pulse (ms)", self.stop_pulse)
        timing_form.addRow("OK / Continue pulse (ms)", self.resume_pulse)
        timing_form.addRow("TID read attempts per trigger", self.tid_read_attempts)
        timing_form.addRow("EPC write attempts on power error", self.epc_write_attempts)
        timing_form.addRow("Encode and verify timeout (ms)", self.encode_timeout)
        timing_form.addRow("Sensor clear time before re-arm (ms)", self.sensor_rearm_delay)
        timing_form.addRow(self.skip_duplicate_tids)
        timing_form.addRow(self.verify_after_write)
        timing_note = QLabel("Inventory stays paused between label cycles. After a sensor trigger it stays active until TID reading, EPC writing, and verification finish. The next trigger is blocked until the sensor is continuously clear for the configured time. TID read attempts retry TID errors; EPC write attempts retry only reader code 3 (insufficient power). The encode timeout remains a safety limit for the complete write cycle. Turning off EPC read-back verification is faster, but can allow a failed or incorrect write to be treated as successful.")
        timing_note.setWordWrap(True)
        timing_form.addRow(timing_note)
        auto_layout.addWidget(timing_group)
        auto_layout.addStretch(1)
        tabs.addTab(auto_tab, "Auto Encode")

        optional = QWidget()
        optional_layout = QVBoxLayout(optional)
        optional_layout.addWidget(QLabel("The original settings screen includes optional features. They will be added to this Python version as their workflows are confirmed."))
        optional_layout.addStretch(1)
        tabs.addTab(optional, "Optional Features")

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(tabs)
        layout.addWidget(buttons)

    def _validate_and_accept(self) -> None:
        fields = [
            (self.stop_pulse, 50, 5000, "NG / Stop pulse"),
            (self.resume_pulse, 50, 5000, "OK / Continue pulse"),
            (self.tid_read_attempts, 1, 10, "TID read attempts per trigger"),
            (self.epc_write_attempts, 1, 5, "EPC write attempts on power error"),
            (self.encode_timeout, 5000, 120000, "Encode and verify timeout"),
            (self.sensor_rearm_delay, 0, 60000, "Sensor re-arm delay"),
        ]
        for field, minimum, maximum, name in fields:
            text = field.text().strip()
            if not text.isdigit() or not minimum <= int(text) <= maximum:
                QMessageBox.warning(
                    self, "Invalid Timing Value",
                f"Enter a whole number from {minimum} to {maximum}{' attempts' if 'attempts' in name.lower() else ' ms'} for {name}.",
                )
                field.setFocus()
                field.selectAll()
                return
        self.accept()

    def _choose_dir(self, edit: QLineEdit) -> None:
        path = QFileDialog.getExistingDirectory(self, "Choose Folder", edit.text() or str(Path.home()))
        if path:
            edit.setText(path)

    def value(self) -> ReaderSettings:
        antennas = tuple(i + 1 for i, check in enumerate(self.antenna_checks) if check.isChecked())
        try:
            frequency = max(1, int(self.frequency.text().strip() or "1"))
        except ValueError:
            frequency = 1
        return ReaderSettings(
            ip=self.ip.text().strip(),
            reader_type=self.settings.reader_type,
            com_port=self.com_port.text().strip(),
            com_baud_rate=int(self.com_baud_rate.currentText()),
            antennas=antennas or (1,),
            tx_power_dbm=float(self.power.currentText()),
            sensitivity_dbm=int(self.sensitivity.currentText()),
            trigger_duration=int(self.trigger_duration.currentText()),
            filter_duration=int(self.filter_duration.currentText()),
            frequency=frequency,
            tid_start=self.tid_start.value(),
            tid_words=self.tid_words.value(),
            export_path=self.path_edits["export_path"].text().strip(),
            result_path=self.path_edits["result_path"].text().strip(),
            archive_path=self.path_edits["archive_path"].text().strip(),
            roll_prefix=self.roll_prefix.text().strip(),
            roll_id=self.roll_id.text().strip(),
            timeout_ms=self.timeout.value(),
            gpi_port=int(self.gpi_port.currentText()),
            gpi_active_state=self.gpi_active_state.currentText(),
            gpo_ng_port=int(self.gpo_ng_port.currentText()),
            gpo_ok_port=int(self.gpo_ok_port.currentText()),
            stop_pulse_ms=int(self.stop_pulse.text()),
            resume_pulse_ms=int(self.resume_pulse.text()),
            tid_read_attempts=int(self.tid_read_attempts.text()),
            epc_write_attempts=int(self.epc_write_attempts.text()),
            encode_timeout_ms=int(self.encode_timeout.text()),
            sensor_rearm_delay_ms=int(self.sensor_rearm_delay.text()),
            skip_duplicate_tids=self.skip_duplicate_tids.isChecked(),
            verify_after_write=self.verify_after_write.isChecked(),
            lock_chip_profile=str(self.lock_chip_profile.currentData() or "auto"),
        )


class MainWindow(QMainWindow):
    COLUMNS = ["ID", "EPC", "EPC Status", "TID", "Repetitions", "UPC", "RSSI", "LastSeenTime", "Roll ID", "JobNo", "Status", "Article", "Cycle Time"]

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Multi label inventory · Python")
        self.resize(1600, 880)
        self.settings = self._load_settings()
        self.signals = ReaderSignals()
        self.signals.tag.connect(self.on_tag)
        self.signals.status.connect(self.on_reader_status)
        self.signals.write_result.connect(self.on_write_result)
        self.signals.tid_read.connect(self.on_tid_read)
        self.signals.manual_read.connect(self.on_manual_read_result)
        self.signals.gpi_event.connect(self.on_gpi_event)
        self.worker: ReaderWorker | None = None
        self.rows: dict[str, int] = {}
        self.excel_epcs: list[str] = []
        self.excel_index = 0
        self._excel_plan_epcs: set[str] = set()
        self._pending_excel_index: int | None = None
        self._encoded_records: list[tuple[str, str]] = []
        self._workorder_records: list[dict[str, str]] = []
        self._auto_verify_only = False
        self._cycle_table_row: int | None = None
        self.http_source_file = ""
        self.retention_days = 7
        q = QSettings(ORG_NAME, APP_NAME)
        try:
            self.retention_days = min(30, max(1, int(q.value("workorder_retention_days", 7))))
        except (TypeError, ValueError):
            pass
        data_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
        if not data_dir:
            data_dir = str(Path.home() / ".epc_check_python")
        self.log_path = Path(data_dir) / "auto_encode.log"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        if not any(getattr(handler, "baseFilename", "") == str(self.log_path) for handler in LOG.handlers):
            file_handler = RotatingFileHandler(self.log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
            file_handler.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
            LOG.addHandler(file_handler)
        LOG.setLevel(logging.INFO)
        LOG.propagate = False
        self.store = WorkOrderStore(Path(data_dir) / "workorders.sqlite3")
        self.active_workorder = ""
        self._workorder_inventory_filter = bool(self.active_workorder)
        self.http_worker: HttpBatchWorker | None = None
        self._auto_trigger_pending = False
        self._auto_stop_settled = False
        self._auto_fault_latched = False
        self._auto_encoding_in_progress = False
        self._sensor_last_state: bool | None = None
        self._auto_sensor_armed = True
        self._auto_trigger_sensor_state: bool | None = None
        self._sensor_rearm_timer = QTimer(self)
        self._sensor_rearm_timer.setSingleShot(True)
        self._sensor_rearm_timer.timeout.connect(self._finish_sensor_rearm)
        self._out2_test_state = False
        self._out1_test_state = False
        self._gpo_pulse_timers: dict[int, QTimer] = {}
        self._auto_resume_pending = False
        self._auto_cycle_stop_pulsed = False
        self._cycle_counter = 0
        self._active_cycle_id = "-"
        self._cycle_started_monotonic = 0.0
        self._cycle_retry_count = 0
        self._cycle_time_recorded = False
        self._retry_context: dict[str, Any] | None = None
        self._latest_tag_report: tuple[str, int, float, str, str] | None = None
        self._active_encode_report: tuple[str, int, float, str, str] | None = None
        self._manual_read_report: tuple[str, str, str] | None = None
        self._manual_read_timer = QTimer(self)
        self._manual_read_timer.setSingleShot(True)
        self._manual_read_timer.timeout.connect(self._manual_read_timed_out)
        self._active_encode_row: int | None = None
        self._auto_inventory_enabled = False
        self.read_total = 0
        self.tid_total = 0
        self.user_total = 0
        self.wrong_total = 0
        self.repeat_total = 0
        self.mix_total = 0
        self.qualified_total = 0
        self._build_ui()
        self._reader_select_changed(self.reader_select.currentIndex())
        self.refresh_workorders()
        self._log_auto_event("APP_START", log_path=str(self.log_path))

    def _log_auto_event(self, event: str, **fields: Any) -> None:
        elapsed_ms = -1
        if self._cycle_started_monotonic:
            elapsed_ms = int((time.monotonic() - self._cycle_started_monotonic) * 1000)
        details = " ".join(f"{key}={str(value).replace(chr(10), ' ')}" for key, value in fields.items())
        LOG.info("AUTO cycle=%s elapsed_ms=%s event=%s%s", self._active_cycle_id, elapsed_ms, event,
                 f" {details}" if details else "")

    def _record_cycle_duration(self, row: int | None = None, outcome: str = "") -> int:
        if self._cycle_time_recorded or not self._cycle_started_monotonic:
            return 0
        elapsed_ms = max(0, int((time.monotonic() - self._cycle_started_monotonic) * 1000))
        self._cycle_time_recorded = True
        if row is None:
            row = self._cycle_table_row
        if isinstance(row, int) and 0 <= row < self.table.rowCount():
            self.table.setItem(row, 12, QTableWidgetItem(f"{elapsed_ms / 1000:.3f} s"))
            epc_item = self.table.item(row, 1)
            if epc_item and self.active_workorder:
                try:
                    self.store.update_cycle_time(self.active_workorder, epc_item.text(), elapsed_ms)
                except Exception as exc:
                    LOG.warning("AUTO cycle=%s event=CYCLE_TIME_SAVE_FAILED error=%s", self._active_cycle_id, exc)
        self._log_auto_event("CYCLE_COMPLETE", duration_ms=elapsed_ms, outcome=outcome)
        return elapsed_ms

    @staticmethod
    def _load_settings() -> ReaderSettings:
        q = QSettings(ORG_NAME, APP_NAME)
        defaults = ReaderSettings()
        try:
            antennas = tuple(int(x) for x in str(q.value("antennas", "1")).split(",") if x)
            if not antennas:
                antennas = (1,)
            gpio_trigger_version = int(q.value("gpio_trigger_mode_version", 0))
            if gpio_trigger_version < 1:
                # Earlier builds defaulted to HIGH. Migrate those installs to
                # the edge-based mode so either sensor polarity can trigger.
                gpi_active_state = "Either"
                q.setValue("gpio_trigger_mode_version", 1)
            else:
                gpi_active_state = str(q.value("gpi_active_state", defaults.gpi_active_state))
            rearm_logic_version = int(q.value("sensor_rearm_logic_version", 0))
            sensor_rearm_delay_ms = int(q.value("sensor_rearm_delay_ms", defaults.sensor_rearm_delay_ms))
            if rearm_logic_version < 1:
                # Older versions used this as a simple post-trigger lockout.
                # Give existing installs a small clear-state debounce so
                # transient sensor dropouts cannot retrigger a long label.
                if sensor_rearm_delay_ms == 0:
                    sensor_rearm_delay_ms = defaults.sensor_rearm_delay_ms
                q.setValue("sensor_rearm_logic_version", 1)
                q.setValue("sensor_rearm_delay_ms", sensor_rearm_delay_ms)
            return ReaderSettings(
                reader_type=str(q.value("reader_type", defaults.reader_type)),
                ip=str(q.value("ip", defaults.ip)), antennas=antennas,
                com_port=str(q.value("com_port", defaults.com_port)),
                com_baud_rate=int(q.value("com_baud_rate", defaults.com_baud_rate)),
                tx_power_dbm=float(q.value("tx_power_dbm", defaults.tx_power_dbm)),
                sensitivity_dbm=int(q.value("sensitivity_dbm", defaults.sensitivity_dbm)),
                trigger_duration=int(q.value("trigger_duration", defaults.trigger_duration)),
                filter_duration=int(q.value("filter_duration", defaults.filter_duration)),
                frequency=int(q.value("frequency", defaults.frequency)),
                tid_start=int(q.value("tid_start", defaults.tid_start)),
                tid_words=int(q.value("tid_words", defaults.tid_words)),
                export_path=str(q.value("export_path", defaults.export_path)),
                result_path=str(q.value("result_path", defaults.result_path)),
                archive_path=str(q.value("archive_path", defaults.archive_path)),
                roll_prefix=str(q.value("roll_prefix", defaults.roll_prefix)),
                roll_id=str(q.value("roll_id", defaults.roll_id)),
                timeout_ms=int(q.value("timeout_ms", defaults.timeout_ms)),
                gpi_port=int(q.value("gpi_port", defaults.gpi_port)),
                gpi_active_state=gpi_active_state,
                gpo_ng_port=int(q.value("gpo_ng_port", q.value("gpo_port", defaults.gpo_ng_port))),
                gpo_ok_port=int(q.value("gpo_ok_port", defaults.gpo_ok_port)),
                stop_pulse_ms=int(q.value("stop_pulse_ms", defaults.stop_pulse_ms)),
                resume_pulse_ms=int(q.value("resume_pulse_ms", defaults.resume_pulse_ms)),
                sensor_tag_timeout_ms=int(q.value("sensor_tag_timeout_ms", defaults.sensor_tag_timeout_ms)),
                tid_read_attempts=int(q.value("tid_read_attempts", defaults.tid_read_attempts)),
                epc_write_attempts=int(q.value("epc_write_attempts", defaults.epc_write_attempts)),
                encode_timeout_ms=int(q.value("encode_timeout_ms", defaults.encode_timeout_ms)),
                sensor_rearm_delay_ms=sensor_rearm_delay_ms,
                skip_duplicate_tids=str(q.value("skip_duplicate_tids", defaults.skip_duplicate_tids)).lower() in {"true", "1", "yes"},
                verify_after_write=str(q.value("verify_after_write", defaults.verify_after_write)).lower() in {"true", "1", "yes"},
                lock_chip_profile=str(q.value("lock_chip_profile", defaults.lock_chip_profile)),
            )
        except (TypeError, ValueError):
            return defaults

    def _save_settings(self) -> None:
        q = QSettings(ORG_NAME, APP_NAME)
        for name, value in vars(self.settings).items():
            q.setValue(name, ",".join(map(str, value)) if name == "antennas" else value)

    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        base = QVBoxLayout(root)
        body = QSplitter(Qt.Orientation.Horizontal)

        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(True)
        header.moveSection(header.visualIndex(11), 2)  # Article next to EPC
        header.moveSection(header.visualIndex(12), 8)  # Cycle time next to read metadata
        body.addWidget(self.table)

        panel = QWidget()
        panel.setMinimumWidth(280)
        panel.setMaximumWidth(340)
        panel.setStyleSheet("QWidget#rightPanel { background: #a8e783; }")
        panel.setObjectName("rightPanel")
        right = QVBoxLayout(panel)
        top_row = QHBoxLayout()
        self.connection_led = QLabel("●")
        self.connection_led.setStyleSheet("color:#999;font-size:22px")
        self.reader_select = QComboBox()
        self.reader_select.addItem("Impinj Speedway (LLRP)", "impinj")
        self.reader_select.addItem("IBAT2000 (COM)", "ibat2000")
        reader_index = self.reader_select.findData(self.settings.reader_type)
        self.reader_select.setCurrentIndex(reader_index if reader_index >= 0 else 0)
        self.reader_select.currentIndexChanged.connect(self._reader_select_changed)
        top_row.addWidget(self.connection_led)
        top_row.addWidget(QLabel("Reader Select"))
        top_row.addWidget(self.reader_select, 1)
        right.addLayout(top_row)
        self.reader_status = QLabel("Not connected")
        right.addWidget(self.reader_status)
        self.serial_label = QLabel("Reader: Speedway R420 / LLRP")
        right.addWidget(self.serial_label)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Run Mode:"))
        self.mode_combo = QComboBox()
        self.mode_combo.addItem("Database Encode and Verify", "database_encode_verify")
        self.mode_combo.addItem("Verify", "verify")
        self.mode_combo.addItem("Verify Excel (Coming Soon)", "verify_excel")
        self.mode_combo.model().item(2).setEnabled(False)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_selection_changed)
        mode_row.addWidget(self.mode_combo, 1)
        right.addLayout(mode_row)

        verify = QGroupBox("Verification")
        vf = QFormLayout(verify)
        self.barcode = QLineEdit()
        self.po = QLineEdit()
        vf.addRow("Barcode:", self.barcode)
        vf.addRow("PO:", self.po)
        self.gtin_table = QTableWidget(0, 2)
        self.gtin_table.setHorizontalHeaderLabels(["GTIN", "Qty"])
        self.gtin_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.gtin_table.setMaximumHeight(140)
        vf.addRow(self.gtin_table)
        right.addWidget(verify)

        right.addStretch(1)
        control_row = QHBoxLayout()
        self.setup_button = QPushButton("⚙\nSettings")
        self.start_button = QPushButton("Connect\nReader")
        self.start_button.setToolTip("Connect to the R420 and start continuous tag inventory")
        self.manual_read_button = QPushButton("Read Tag")
        self.manual_read_button.setToolTip("Read TID of the latest inventoried tag and show its EPC and RSSI. Does not write the tag.")
        self.manual_read_button.setEnabled(False)
        self.manual_read_button.clicked.connect(self.read_tag_manually)
        self.auto_encode_check = QPushButton("START")
        self.auto_encode_check.setCheckable(True)
        self.auto_encode_check.setEnabled(False)
        self.auto_encode_check.setToolTip("Start the sensor-triggered Auto Encode cycle")
        self.lock_epc_check = QCheckBox("Lock EPC")
        self.lock_epc_check.setToolTip(
            "Permanently protects EPC after encoding. Lock chip type is selected in Settings; verify the chip profile before production because permanent locking cannot be undone."
        )
        self.stop_button = QPushButton("Disconnect\nReader")
        self.stop_button.setToolTip("Stop Auto Encode safely, then disconnect from the reader")
        self.out1_test_button = QPushButton("OUT 1: OFF")
        self.out1_test_button.setCheckable(True)
        self.out1_test_button.setToolTip("Toggle the configured NG/stop output manually. Available only while Auto Encode is off.")
        self.out1_test_button.setEnabled(False)
        self.out1_test_button.clicked.connect(self.toggle_test_out1)
        self.out2_test_button = QPushButton("OUT 2: OFF")
        self.out2_test_button.setCheckable(True)
        self.out2_test_button.setToolTip("Toggle the configured OK output manually. Available only while Auto Encode is off.")
        self.out2_test_button.setEnabled(False)
        self.out2_test_button.clicked.connect(self.toggle_test_out2)
        self.stop_button.setEnabled(False)
        self.setup_button.clicked.connect(self.open_settings)
        self.start_button.clicked.connect(self.start_reading)
        self.stop_button.clicked.connect(self.stop_reading)
        for button in (self.setup_button, self.start_button, self.auto_encode_check, self.stop_button):
            button.setMinimumHeight(76)
            control_row.addWidget(button)
        right.addLayout(control_row)
        output_test_row = QHBoxLayout()
        for button in (self.out1_test_button, self.out2_test_button, self.manual_read_button):
            button.setMinimumHeight(42)
            output_test_row.addWidget(button)
        right.addLayout(output_test_row)
        right.addWidget(self.lock_epc_check)
        self.control_check = QCheckBox("Control")
        self.autosave_check = QCheckBox("AutoSave")
        self.margin_check = QCheckBox("MarginRead")
        opts = QHBoxLayout()
        opts.addWidget(self.control_check)
        opts.addWidget(self.autosave_check)
        opts.addWidget(self.margin_check)
        right.addLayout(opts)
        body.addWidget(panel)
        body.setStretchFactor(0, 1)
        body.setStretchFactor(1, 0)
        base.addWidget(body, 1)

        workorder_row = QHBoxLayout()
        workorder_row.addWidget(QLabel("Work Order:"))
        self.workorder_combo = QComboBox()
        self.workorder_combo.setMinimumWidth(260)
        self.workorder_combo.currentIndexChanged.connect(self._workorder_selection_changed)
        workorder_row.addWidget(self.workorder_combo, 1)
        workorder_row.addWidget(QLabel("Article:"))
        self.article_combo = QComboBox()
        self.article_combo.setMinimumWidth(150)
        self.article_combo.addItem("Select Article", "")
        self.article_combo.currentIndexChanged.connect(self._article_selection_changed)
        workorder_row.addWidget(self.article_combo)
        self.load_workorder_button = QPushButton("Load Work Order")
        self.load_workorder_button.clicked.connect(self.load_selected_workorder)
        self.delete_workorder_button = QPushButton("Delete Work Order")
        self.delete_workorder_button.clicked.connect(self.delete_selected_workorder)
        workorder_row.addWidget(self.load_workorder_button)
        workorder_row.addWidget(self.delete_workorder_button)
        self.open_database_button = QPushButton("Open Data Folder")
        self.open_database_button.setToolTip("Open the folder containing the SQLite Work Order database")
        self.open_database_button.clicked.connect(self.open_database_folder)
        workorder_row.addWidget(self.open_database_button)
        workorder_row.addWidget(QLabel("Retention (days):"))
        self.retention_spin = QSpinBox()
        self.retention_spin.setRange(1, 30)
        self.retention_spin.setValue(self.retention_days)
        self.retention_spin.setToolTip("Applies to new imports and refreshed Work Orders.")
        self.retention_spin.valueChanged.connect(self._retention_changed)
        workorder_row.addWidget(self.retention_spin)
        base.addLayout(workorder_row)

        http_row = QHBoxLayout()
        self.txt_file_label = QLabel("No TXT file selected")
        self.txt_file_label.setMinimumWidth(260)
        self.txt_file_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.choose_txt_button = QPushButton("Choose TXT File")
        self.choose_txt_button.clicked.connect(self.choose_http_txt)
        self.http_button = QPushButton("HTTP")
        self.http_button.setEnabled(False)
        self.http_button.setToolTip("Submit each row, look up Start/End EPC by Work Order, and create an EPC Excel file")
        self.http_button.clicked.connect(self.run_http_batch)
        self.http_status_label = QLabel("")
        http_row.addWidget(self.txt_file_label, 1)
        http_row.addWidget(self.choose_txt_button)
        http_row.addWidget(self.http_button)
        http_row.addWidget(self.http_status_label, 1)
        base.addLayout(http_row)

        bottom = QHBoxLayout()
        self.epc_input = QLineEdit()
        self.epc_input.setPlaceholderText("EPC")
        self.load_excel_button = QPushButton("Load Excel")
        self.load_excel_button.setToolTip("Choose an .xlsx or .xlsm file to load an EPC list")
        self.load_excel_button.clicked.connect(self.load_excel)
        self.user_input = QLineEdit()
        self.user_input.setPlaceholderText("USER")
        self.serial_input = QLineEdit()
        self.serial_input.setPlaceholderText("SerialNum")
        self.check_lock = QCheckBox("CheckEpcLock")
        self.write_button = QPushButton("Write")
        self.write_button.setToolTip("Write the EPC in the EPC field to the selected tag")
        self.write_button.clicked.connect(self.write_selected_tag)
        self._write_timeout = QTimer(self)
        self._write_timeout.setSingleShot(True)
        self._write_timeout.timeout.connect(self._write_timed_out)
        self.auto_encode_check.toggled.connect(self.set_auto_encode)
        self.reset_stop_button = QPushButton("Reset Outputs")
        self.reset_stop_button.setToolTip("Clear the latched NG output after the fault is corrected.")
        self.reset_stop_button.clicked.connect(self.reset_stop_output)
        self.reset_stop_button.setMinimumHeight(76)
        control_row.addWidget(self.reset_stop_button)
        bottom.addWidget(self.epc_input)
        bottom.addWidget(self.user_input)
        bottom.addWidget(self.serial_input)
        bottom.addWidget(self.check_lock)
        bottom.addWidget(self.load_excel_button)
        bottom.addWidget(self.write_button)
        self.clear_button = QPushButton("Clear Data")
        self.clear_button.setToolTip("Clear the current list and counters; the reader will continue inventorying")
        self.clear_button.clicked.connect(self.clear_data)
        bottom.addWidget(self.clear_button)
        self.open_log_button = QPushButton("Open Log")
        self.open_log_button.setToolTip(f"Open the diagnostic log folder: {self.log_path}")
        self.open_log_button.clicked.connect(self.open_log_folder)
        bottom.addWidget(self.open_log_button)
        self.export_button = QPushButton("Export")
        self.finish_button = QPushButton("Finish")
        self.export_button.clicked.connect(self.export_csv)
        self.finish_button.clicked.connect(self.finish_session)
        bottom.addWidget(self.export_button)
        bottom.addWidget(self.finish_button)
        base.addLayout(bottom)

        self.counter_labels: dict[str, QLabel] = {}
        counters = QHBoxLayout()
        for key, title, color in [
            ("epcs", "EPCs", "#29933a"), ("tids", "TIDs", "#403fdd"),
            ("users", "Users", "#33bd55"), ("wrongs", "Wrongs", "#e34c4c"),
            ("repeats", "Repeats", "#e34c4c"), ("mixes", "Mixs", "#e34c4c"),
            ("qualified", "Qualifieds", "#29933a"),
        ]:
            label = QLabel("0")
            label.setStyleSheet(f"color:{color};font-size:32px;font-weight:bold")
            self.counter_labels[key] = label
            counters.addWidget(QLabel(f"{title}:"))
            counters.addWidget(label)
        counters.addStretch(1)
        base.addLayout(counters)
        self.statusBar().showMessage("Ready · set the R420 IP in Settings")

    def open_log_folder(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.log_path.parent)))
        self.statusBar().showMessage(f"Auto Encode diagnostic log: {self.log_path}", 10000)

    def _retention_changed(self, days: int) -> None:
        self.retention_days = days
        QSettings(ORG_NAME, APP_NAME).setValue("workorder_retention_days", days)

    def open_database_folder(self) -> None:
        folder = self.store.path.parent
        folder.mkdir(parents=True, exist_ok=True)
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            QMessageBox.warning(self, "Could Not Open Folder", f"Open this folder manually:\n{folder}")

    def refresh_workorders(self, select: str | None = None) -> None:
        current = select or self.active_workorder
        orders = self.store.list_workorders()
        self.workorder_combo.blockSignals(True)
        self.workorder_combo.clear()
        for order in orders:
            expiry = datetime.fromisoformat(order["expires_at"]).astimezone().strftime("%Y-%m-%d")
            label = f"{order['workorder']} ({order['count']} EPC, expires {expiry})"
            self.workorder_combo.addItem(label, order["workorder"])
        index = next((i for i in range(self.workorder_combo.count()) if self.workorder_combo.itemData(i) == current), -1)
        self.workorder_combo.setCurrentIndex(index)
        self.workorder_combo.blockSignals(False)
        self.load_workorder_button.setEnabled(index >= 0)
        self.delete_workorder_button.setEnabled(index >= 0)

    def _workorder_selection_changed(self, index: int) -> None:
        available = index >= 0 and self.mode_combo.currentData() != "verify"
        self.load_workorder_button.setEnabled(available)
        self.delete_workorder_button.setEnabled(available)

    def load_selected_workorder(self) -> None:
        if self.mode_combo.currentData() == "verify":
            return
        workorder = self.workorder_combo.currentData()
        if not workorder:
            return
        records = self.store.load_workorder(workorder)
        if not records:
            QMessageBox.information(self, "Work Order", "This Work Order has no saved EPC records.")
            return
        if self.active_workorder != str(workorder):
            self.article_combo.setCurrentIndex(0)
        self.active_workorder = str(workorder)
        self._workorder_inventory_filter = True
        self._render_workorder(records)
        self.statusBar().showMessage(f"Loaded {len(records)} EPC records for Work Order {workorder}.", 8000)

    def _render_workorder(self, records: list[dict[str, str]]) -> None:
        self.table.setRowCount(0)
        self.rows.clear()
        self._workorder_records = list(records)
        self._active_encode_row = None
        self._active_encode_report = None
        previous_article = self.article_combo.currentData() if hasattr(self, "article_combo") else ""
        self.article_combo.blockSignals(True)
        self.article_combo.clear()
        self.article_combo.addItem("Select Article", "")
        articles = sorted({str(r.get("article", "")).strip() for r in records if str(r.get("article", "")).strip()})
        for article in articles:
            self.article_combo.addItem(article, article)
        if not articles and records:
            self.article_combo.addItem("Unassigned Article (Legacy Work Order)", "__ALL__")
        selected_article_index = self.article_combo.findData(previous_article) if previous_article else -1
        self.article_combo.setCurrentIndex(max(0, selected_article_index))
        self.article_combo.setEnabled(bool(articles))
        self.article_combo.blockSignals(False)
        tid_counts = Counter(r["tid"] for r in records if r.get("tid"))
        self._encoded_records = [(r["tid"], r["epc"]) for r in records if r["status"] == "ENCODED" and r["tid"]]
        self.tid_total = sum(1 for r in records if r.get("tid"))
        self.excel_epcs = [r["epc"] for r in records if r["status"] != "ENCODED" and (not articles or r.get("article"))]
        self.excel_index = 0
        self._excel_plan_epcs = set(self.excel_epcs)
        for index, record in enumerate(records):
            epc = record["epc"]
            row = self.table.rowCount()
            self.table.insertRow(row)
            status = ("DUPLICATE TID" if record["tid"] and tid_counts[record["tid"]] > 1
                      else record["status"] if record["status"] in {"ENCODED", "VERIFIED"} else "READY")
            cycle_ms = int(record.get("cycle_time_ms", 0) or 0)
            cycle_text = f"{cycle_ms / 1000:.3f} s" if cycle_ms else ""
            values = [str(index + 1).zfill(5), epc, status if status in {"ENCODED", "VERIFIED"} else "UNVERIFIED", record["tid"], "0", "", record.get("rssi", ""), record.get("last_seen", ""), self.settings.roll_id, "0", status, record.get("article", ""), cycle_text]
            for col, value in enumerate(values):
                self.table.setItem(row, col, QTableWidgetItem(value))
            self.rows[epc] = row
        self.epc_input.setText(self.excel_epcs[0] if self.excel_epcs else "")
        self.read_total = len(records)
        self._refresh_counters()
        self._update_article_queue()
        self._run_mode_changed(self.mode_combo.currentIndex())

    def _article_selection_changed(self, _index: int) -> None:
        self._update_article_queue()

    def _run_mode_changed(self, _index: int) -> None:
        controls_locked = self.auto_encode_check.isChecked() or self._auto_fault_latched
        self.mode_combo.setEnabled(not controls_locked)
        verify_mode = self.mode_combo.currentData() == "verify"
        if hasattr(self, "article_combo"):
            self.article_combo.setEnabled(bool(not controls_locked and self.article_combo.count() > 1 and not verify_mode and self.mode_combo.currentData() == "database_encode_verify"))
        if hasattr(self, "lock_epc_check"):
            self.lock_epc_check.setEnabled(not controls_locked and self.mode_combo.currentData() == "database_encode_verify")
        if hasattr(self, "load_workorder_button"):
            self.load_workorder_button.setEnabled(not controls_locked and not verify_mode and self.workorder_combo.currentIndex() >= 0)
        if hasattr(self, "workorder_combo"):
            self.workorder_combo.setEnabled(not controls_locked and not verify_mode)
        if hasattr(self, "load_excel_button"):
            self.load_excel_button.setEnabled(not controls_locked and not verify_mode)
        if hasattr(self, "choose_txt_button"):
            self.choose_txt_button.setEnabled(not controls_locked and not verify_mode)
        if hasattr(self, "http_button"):
            self.http_button.setEnabled(not controls_locked and not verify_mode and bool(self.http_source_file))

    def _on_mode_selection_changed(self, index: int) -> None:
        if self.mode_combo.currentData() == "verify":
            self.table.setRowCount(0)
            self.rows.clear()
            self.active_workorder = ""
            self._workorder_records = []
            self._workorder_inventory_filter = False
            self.excel_epcs = []
            self._excel_plan_epcs.clear()
            self._encoded_records = []
            self._active_encode_row = None
            self._active_encode_report = None
            self._cycle_table_row = None
            self.read_total = self.tid_total = 0
            self._latest_tag_report = None
            self._refresh_counters()
            self.statusBar().showMessage("Verify mode ready · table cleared; rows appear after sensor reads a tag", 6000)
        self._run_mode_changed(index)

    def _update_article_queue(self) -> None:
        selected_article = str(self.article_combo.currentData() or "") if hasattr(self, "article_combo") else ""
        self._apply_article_table_filter(selected_article)
        if not selected_article:
            self.excel_epcs = []
            if hasattr(self, "epc_input"):
                self.epc_input.clear()
            return
        self.excel_epcs = [str(record["epc"]) for record in self._workorder_records
            if (selected_article == "__ALL__" or str(record.get("article", "")) == selected_article)
            and record.get("status") != "ENCODED"]
        self.excel_index = 0
        self._excel_plan_epcs = set(self.excel_epcs)
        if hasattr(self, "epc_input"):
            self.epc_input.setText(self.excel_epcs[0] if self.excel_epcs else "")
        if hasattr(self, "statusBar"):
            self.statusBar().showMessage(f"Article {selected_article} selected · {len(self.excel_epcs)} EPCs ready", 5000)

    def _apply_article_table_filter(self, selected_article: str) -> None:
        if self.mode_combo.currentData() == "verify":
            return
        show_all_legacy = selected_article == "__ALL__"
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 11)
            article = item.text().strip() if item else ""
            visible = bool(selected_article) and (show_all_legacy or article == selected_article)
            self.table.setRowHidden(row, not visible)

    def delete_selected_workorder(self) -> None:
        workorder = self.workorder_combo.currentData()
        if not workorder:
            return
        answer = QMessageBox.question(self, "Delete Work Order", f"Permanently delete all saved EPC and TID data for Work Order {workorder}?", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.store.delete_workorder(str(workorder))
        if self.active_workorder == workorder:
            self.active_workorder = ""
            self._workorder_inventory_filter = False
            self._render_workorder([])
        self.refresh_workorders()
        self.statusBar().showMessage(f"Deleted Work Order {workorder}.", 5000)

    def choose_http_txt(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Choose TXT Data File", "", "Text files (*.txt);;All files (*.*)")
        if path:
            self.http_source_file = path
            self.txt_file_label.setText(Path(path).name)
            self.txt_file_label.setToolTip(path)
            self.http_button.setEnabled(True)
            self.http_status_label.setText("Ready to submit")

    def run_http_batch(self) -> None:
        if not self.http_source_file:
            QMessageBox.warning(self, "No File Selected", "Choose a TXT file first.")
            return
        if self.http_worker is not None and self.http_worker.isRunning():
            return
        output_dir = r"C:\Data Files For Printing\RFID"
        self.http_button.setEnabled(False)
        self.choose_txt_button.setEnabled(False)
        self.http_status_label.setText("Sending HTTP request...")
        self.statusBar().showMessage("Retrieving RFID data from LabelVantage...")
        self.http_worker = HttpBatchWorker(self.http_source_file, output_dir, self)
        self.http_worker.completed.connect(self.on_http_batch_completed)
        self.http_worker.start()

    def on_http_batch_completed(self, result: dict) -> None:
        verify_mode = self.mode_combo.currentData() == "verify"
        self.choose_txt_button.setEnabled(not verify_mode)
        self.http_button.setEnabled(not verify_mode and bool(self.http_source_file))
        if result.get("success"):
            files = result.get("files", [])
            xlsx_path = result.get("xlsx", "")
            epc_count = result.get("epc_count", 0)
            workorder = str(result.get("workorder", "")).strip()
            epcs = result.get("epcs", [])
            try:
                if not verify_mode and self.active_workorder != workorder:
                    self.article_combo.setCurrentIndex(0)
                self.store.save_workorder(workorder, epcs, self.retention_days, self.http_source_file, result.get("articles", {}))
                if not verify_mode:
                    self.active_workorder = workorder
                    self._workorder_inventory_filter = True
                    self.refresh_workorders(select=workorder)
                    self._render_workorder(self.store.load_workorder(workorder))
                else:
                    self.refresh_workorders()
            except Exception as exc:
                QMessageBox.critical(self, "Work Order Storage Error", f"EPCs were retrieved, but they could not be saved to the local database:\n{exc}")
                return
            self.http_status_label.setText(f"Complete: {epc_count} EPC → Excel")
            self.statusBar().showMessage(
                f"HTTP complete · created {epc_count} EPCs in Excel" if not verify_mode
                else f"HTTP complete · saved {epc_count} EPCs; Verify table remains independent", 10000
            )
            QMessageBox.information(
                self, "HTTP Complete",
                f"Submitted {len(files)} rows.\nRetrieved {epc_count} EPCs from the search response.\n\n"
                + ("EPCs were loaded into the table.\n" if not verify_mode else "The Verify table was left unchanged. Switch to Database Encode and Verify to load this Work Order.\n")
                + f"Excel file for the RFID application:\n{xlsx_path}\n\n"
                + "curl response files are saved in:\nC:\\Data Files For Printing\\RFID",
            )
        else:
            error = result.get("error", "Unknown error")
            self.http_status_label.setText("Submission error")
            self.statusBar().showMessage(f"HTTP error: {error}", 10000)
            QMessageBox.critical(self, "HTTP Failed", error)

    def open_settings(self) -> None:
        if self.worker is not None and self.worker.client is not None:
            QMessageBox.information(
                self, "Disconnect Reader First",
                "Reader settings such as TX Power and antenna selection are applied only when the R420 connects. "
                "Click Disconnect Reader, change the settings, then reconnect so the new values take effect.",
            )
            return
        dialog = SettingsDialog(self.settings, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.settings = dialog.value()
            self._save_settings()
            self.statusBar().showMessage(f"Saved reader settings for {self.settings.ip}", 5000)

    def _reader_select_changed(self, _index: int) -> None:
        if self.worker is not None:
            return
        self.settings.reader_type = str(self.reader_select.currentData() or "impinj")
        self._save_settings()
        is_ibat = self.settings.reader_type == "ibat2000"
        if hasattr(self, "mode_combo"):
            self.mode_combo.model().item(0).setEnabled(not is_ibat)
            if is_ibat and self.mode_combo.currentData() != "verify":
                self.mode_combo.setCurrentIndex(self.mode_combo.findData("verify"))
        if is_ibat:
            self.serial_label.setText(f"Reader: IBAT2000 SDK / {self.settings.com_port} @ {self.settings.com_baud_rate}")
        else:
            self.serial_label.setText("Reader: Speedway R420 / LLRP")

    def start_reading(self) -> None:
        if self.worker is not None:
            return
        if self.settings.reader_type == "ibat2000":
            if not self.settings.com_port.strip():
                QMessageBox.warning(self, "Missing COM Port", "Enter the IBAT2000 COM port in Settings, for example COM12.")
                return
            if self.mode_combo.currentData() != "verify":
                QMessageBox.information(
                    self, "IBAT2000 Verify Mode",
                    "This IBAT2000 test build supports inventory and Verify only. The app will switch to Verify mode; EPC writing, Auto Encode, and GPIO outputs are not enabled for this reader yet.",
                )
                self.mode_combo.setCurrentIndex(self.mode_combo.findData("verify"))
            self.worker = IBAT2000ReaderWorker(self.settings, self.signals)
            self.serial_label.setText(f"Reader: IBAT2000 SDK / {self.settings.com_port} @ {self.settings.com_baud_rate}")
            connect_message = f"Connecting to IBAT2000 · {self.settings.com_port} @ {self.settings.com_baud_rate}"
        else:
            if not self.settings.ip:
                QMessageBox.warning(self, "Missing IP", "Enter the R420 IP address in Settings.")
                return
            self.worker = ReaderWorker(self.settings, self.signals)
            self.serial_label.setText("Reader: Speedway R420 / LLRP")
            connect_message = f"Connecting · {self.settings.ip}"
        self.start_button.setEnabled(False)
        self.auto_encode_check.setEnabled(False)
        self.reader_select.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.signals.status.emit(connect_message, False)
        Thread(target=self.worker.connect_and_inventory, daemon=True, name="reader-connect").start()

    def stop_reading(self) -> None:
        worker = self.worker
        if worker is not None and worker.client is not None and getattr(worker, "supports_gpio", True):
            try:
                for timer in self._gpo_pulse_timers.values():
                    timer.stop()
                if self.auto_encode_check.isChecked():
                    worker.set_gpo(self.settings.gpo_ok_port, False)
                    worker.set_gpo(self.settings.gpo_ng_port, True)
                    from threading import Event
                    Event().wait(0.5)
                    worker.set_gpo(self.settings.gpo_ng_port, False)
                    self._auto_fault_latched = True
                    self.statusBar().showMessage(f"Auto Encode stopped · NG OUT {self.settings.gpo_ng_port} stop pulse sent for {self.settings.stop_pulse_ms} ms")
                else:
                    worker.set_gpo(self.settings.gpo_ng_port, False)
                    worker.set_gpo(self.settings.gpo_ok_port, False)
                self._set_out1_test_state(False)
                self._set_out2_test_state(False)
            except Exception as exc:
                QMessageBox.critical(self, "Could Not Reset Outputs", f"Could not set the reader outputs to a safe state: {exc}\n\nStop the machine using its normal control before disconnecting.")
            if self.auto_encode_check.isChecked():
                self._reset_auto_start_button()
        if worker is not None:
            Thread = __import__("threading").Thread
            Thread(target=worker.stop, daemon=True, name="reader-stop").start()
        self.worker = None
        self.start_button.setEnabled(True)
        self.auto_encode_check.setEnabled(False)
        self.stop_button.setEnabled(False)
        self.reader_select.setEnabled(True)
        self.on_reader_status("Stopped", False)

    def on_reader_status(self, text: str, connected: bool) -> None:
        if text == "Disconnected" and self.auto_encode_check.isChecked():
            self._latch_auto_fault("Reader connection was lost while Auto Encode was active.")
        self.reader_status.setText(text)
        self.connection_led.setStyleSheet(f"color:{'#16a34a' if connected else '#999'};font-size:22px")
        if "GPO " in text and "reset OFF" in text:
            self._set_out1_test_state(False)
            self._set_out2_test_state(False)
        can_test = (
            connected and self.worker is not None and self.worker.client is not None
            and getattr(self.worker, "supports_gpio", True)
            and not self.auto_encode_check.isChecked() and not self._auto_encoding_in_progress
        )
        self.out1_test_button.setEnabled(can_test)
        self.out2_test_button.setEnabled(can_test)
        manual_read_available = (
            connected and self.worker is not None and self.worker.client is not None
            and not self.auto_encode_check.isChecked() and not self._auto_encoding_in_progress
        )
        self.manual_read_button.setEnabled(manual_read_available and not self._manual_read_timer.isActive())
        self.start_button.setEnabled(not connected and self.worker is None)
        self.auto_encode_check.setEnabled(connected and self.worker is not None and self.worker.client is not None and getattr(self.worker, "supports_encode", True))
        if text.startswith("Connection error:"):
            self.start_button.setEnabled(True)
            self.auto_encode_check.setEnabled(False)
            self.stop_button.setEnabled(False)
            self.reader_select.setEnabled(True)
            self.worker = None
        self.statusBar().showMessage(text, 8000 if not connected else 0)

    def on_tag(self, report: dict) -> None:
        epc = report["epc"]
        received_at = float(report.get("received_at", 0))
        snapshot = (epc, -1, received_at, str(report.get("rssi", "")), str(report.get("last_seen", "")))
        if self.auto_encode_check.isChecked() and self._auto_trigger_pending:
            # Auto mode only accepts a report from the inventory window opened
            # by this sensor trigger. Keep its RF metadata with that exact tag.
            self._latest_tag_report = snapshot
            if received_at >= self._auto_trigger_time:
                self._try_begin_auto_from_latest()
            return
        if self.auto_encode_check.isChecked():
            return
        if self.mode_combo.currentData() == "verify" and self.settings.reader_type != "ibat2000":
            self._latest_tag_report = snapshot
            return
        # With a Work Order active, keep the table as its ledger. The EPC
        # currently returned by inventory is
        # only a temporary selector for the tag at the sensor; it must not be
        # added as a new Work Order EPC row (many unencoded tags report an
        # E280-prefixed current EPC).
        if (epc not in self.rows and self._workorder_inventory_filter
                and self.active_workorder):
            self._latest_tag_report = snapshot
            return
        if epc in self.rows:
            row = self.rows[epc]
            existing = self.table.item(row, 4)
            previous = int(existing.text()) if existing and existing.text().isdigit() else 0
            self.table.setItem(row, 4, QTableWidgetItem(str(previous + report["seen_count"])))
        else:
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.rows[epc] = row
            values = [str(row + 1).zfill(5), epc, "UNVERIFIED", "", str(report["seen_count"]), "", report["rssi"], report["last_seen"], self.settings.roll_id, "0", "", "", ""]
            for col, value in enumerate(values):
                self.table.setItem(row, col, QTableWidgetItem(value))
            self.read_total += 1
        status_item = self.table.item(row, 10)
        if (status_item is None or status_item.text() == "") and not self._workorder_inventory_filter:
            self.table.setItem(row, 10, QTableWidgetItem("INVENTORY"))
        status_text = self.table.item(row, 10).text().upper() if self.table.item(row, 10) else ""
        if not status_text.startswith("ENCODED"):
            self.table.setItem(row, 6, QTableWidgetItem(report["rssi"]))
            self.table.setItem(row, 7, QTableWidgetItem(report["last_seen"]))
            if self.settings.reader_type == "ibat2000" and report.get("tid"):
                self.table.setItem(row, 3, QTableWidgetItem(str(report["tid"])))
        self.table.scrollToBottom()
        self._refresh_counters()
        self._latest_tag_report = (epc, self.rows.get(epc, row), received_at,
                                   str(report.get("rssi", "")), str(report.get("last_seen", "")))

    def read_tag_manually(self) -> None:
        if self.worker is None or self.worker.client is None:
            QMessageBox.warning(self, "Reader Not Connected", "Connect to the R420 and inventory a tag before using Read Tag.")
            return
        if self.auto_encode_check.isChecked() or self._auto_encoding_in_progress:
            QMessageBox.warning(self, "Auto Encode Active", "Stop Auto Encode before using manual tag read.")
            return
        latest = self._latest_tag_report
        if latest is None or time.time() - latest[2] > 5:
            QMessageBox.information(self, "No Recent Tag", "No tag was reported in the last 5 seconds. Present one tag to the antenna, then click Read Tag.")
            return
        epc, _row, _received, rssi, last_seen = latest
        LOG.info("MANUAL_READ begin epc=%s rssi_dbm=%s last_seen=%s", epc, rssi, last_seen)
        self._manual_read_report = (epc, rssi, last_seen)
        self.manual_read_button.setEnabled(False)
        try:
            self.worker.begin_manual_tid_read(epc)
            self._manual_read_timer.start(max(5000, int(self.settings.timeout_ms) * max(1, self.settings.tid_read_attempts) + 3000))
            self.statusBar().showMessage(f"Manual read started · reading TID for EPC {epc}")
        except Exception as exc:
            self._manual_read_report = None
            self.manual_read_button.setEnabled(True)
            QMessageBox.warning(self, "Could Not Start Manual Read", str(exc))

    def on_manual_read_result(self, result: dict) -> None:
        self._manual_read_timer.stop()
        report = self._manual_read_report
        self._manual_read_report = None
        self.manual_read_button.setEnabled(
            self.worker is not None and self.worker.client is not None
            and not self.auto_encode_check.isChecked() and not self._auto_encoding_in_progress
        )
        if not result.get("success"):
            LOG.warning("MANUAL_READ failed result=%s attempts=%s", result.get("result", "unknown"), result.get("attempts", 1))
            QMessageBox.warning(
                self, "Manual Read Failed",
                f"Could not read TID: {self._describe_tid_error(result.get('result'))}\n"
                f"Reader code: {result.get('result', 'unknown')}\n"
                f"Attempts: {result.get('attempts', 1)}",
            )
            return
        epc, rssi, last_seen = report or ("", "", "")
        tid = str(result.get("tid", ""))
        LOG.info("MANUAL_READ complete epc=%s tid=%s rssi_dbm=%s last_seen=%s", epc, tid, rssi, last_seen)
        QMessageBox.information(
            self, "Manual Tag Read",
            f"EPC: {epc}\nTID: {tid}\nRSSI: {rssi} dBm\nLast seen: {last_seen}\n\nNo tag data was written.",
        )
        self.statusBar().showMessage(f"Manual read successful · TID {tid} · RSSI {rssi} dBm", 7000)

    def _manual_read_timed_out(self) -> None:
        report = self._manual_read_report
        self._manual_read_report = None
        if self.worker is not None and self.worker._encode_pending and self.worker._encode_pending.get("mode") == "manual":
            self.worker._encode_pending = None
        self.manual_read_button.setEnabled(
            self.worker is not None and self.worker.client is not None
            and not self.auto_encode_check.isChecked() and not self._auto_encoding_in_progress
        )
        epc = report[0] if report else ""
        QMessageBox.warning(self, "Manual Read Timeout", f"No TID response was received for EPC {epc}. Check tag position and antenna, then try again.")

    def set_auto_encode(self, enabled: bool) -> None:
        self.auto_encode_check.setText("STOP AUTO" if enabled else "START")
        self._run_mode_changed(self.mode_combo.currentIndex())
        can_test = (
            not enabled and self.worker is not None and self.worker.client is not None
            and not self._auto_encoding_in_progress
        )
        self.out1_test_button.setEnabled(can_test)
        self.out2_test_button.setEnabled(can_test)
        self.manual_read_button.setEnabled(can_test and not self._manual_read_timer.isActive())
        if not enabled:
            self._log_auto_event("AUTO_STOP_REQUESTED")
            self._retry_context = None
            self._sensor_rearm_timer.stop()
            self._auto_sensor_armed = True
            self._auto_trigger_sensor_state = None
            self._auto_trigger_pending = False
            self._auto_stop_settled = False
            self._auto_resume_pending = False
            if self.worker is not None:
                self.worker.set_known_tids([])
                self.worker.disarm_single_tag_capture()
            if not self._auto_fault_latched and self.worker is not None and self.worker.client is not None:
                try:
                    self.worker.set_gpo(self.settings.gpo_ok_port, False)
                    self._pulse_gpo(self.settings.gpo_ng_port, self.settings.stop_pulse_ms)
                    self._set_out2_test_state(False)
                    self._auto_fault_latched = True
                    self._run_mode_changed(self.mode_combo.currentIndex())
                    self.statusBar().showMessage(f"Auto Encode stopped · NG OUT {self.settings.gpo_ng_port} stop pulse sent")
                except Exception as exc:
                    QMessageBox.critical(self, "Could Not Stop Machine", f"NG OUT {self.settings.gpo_ng_port} could not be activated: {exc}\n\nUse the machine's normal stop control.")
            if self.worker is not None and self.worker.client is not None:
                try:
                    self.worker.resume_inventory()
                    self._auto_inventory_enabled = False
                except Exception as exc:
                    self.statusBar().showMessage(f"Auto stopped, but inventory could not resume: {exc}", 10000)
            return
        # Work Orders are persisted, but intentionally are not loaded into the
        # active table automatically at startup. If the operator selected one
        # in the combo and clicks Auto Encode, load that order first.
        run_mode = str(self.mode_combo.currentData() or "database_encode_verify")
        selected_workorder = self.workorder_combo.currentData()
        if run_mode != "verify" and selected_workorder and str(selected_workorder) != self.active_workorder:
            self.load_selected_workorder()
        if run_mode != "verify" and self.active_workorder:
            # Auto Encode uses the Work Order as its table ledger. Drop
            # unplanned inventory rows even if the queue is already complete.
            self._workorder_inventory_filter = True
            self._render_workorder(self.store.load_workorder(self.active_workorder))
            self._latest_tag_report = None
        if run_mode == "verify_excel":
            self._reset_auto_start_button()
            QMessageBox.information(self, "Mode Not Available", "Verify Excel mode will be added in a later update.")
            return
        self._auto_verify_only = run_mode == "verify"
        if not self._auto_verify_only and not self.active_workorder:
            self._reset_auto_start_button()
            QMessageBox.warning(self, "No Work Order", "Select and load a Work Order before starting.")
            return
        if not self._auto_verify_only:
            if not self.article_combo.currentData():
                self._reset_auto_start_button()
                QMessageBox.warning(self, "Article Required", "Select an Article before starting Database Encode and Verify mode.")
                return
            self._update_article_queue()
        ready = [epc for epc in self.excel_epcs if epc]
        if self.worker is None or self.worker.client is None:
            self._reset_auto_start_button()
            QMessageBox.warning(self, "Reader Not Ready", "Connect to the R420 first, then enable Auto Encode.")
            return
        if not self._auto_verify_only and not ready:
            self._reset_auto_start_button()
            QMessageBox.warning(
                self, "No EPC Queue",
                "The selected Article has no READY EPCs in this Work Order."
            )
            return
        self._retry_context = None
        if self._auto_fault_latched:
            self._reset_auto_start_button()
            QMessageBox.warning(self, "NG Output Active", "Resolve the fault and press Reset Outputs before restarting Auto Encode.")
            return
        if self.settings.gpo_ng_port == self.settings.gpo_ok_port:
            self._reset_auto_start_button()
            QMessageBox.warning(self, "Invalid GPIO Ports", "NG OUT and OK OUT must use different GPO ports.")
            return
        if self.lock_epc_check.isChecked() and not self._auto_verify_only:
            answer = QMessageBox.warning(
                self,
                "Confirm Permanent EPC Lock",
                "The selected option will permanently lock EPC data after each successful write. "
                f"Lock chip profile: {self.settings.lock_chip_profile}. Auto Detect selects the NXP UCODE 9 all-fields payload for TID prefixes E2806915/E2806995; UCODE 8/8m uses EPC-only Permalock. "
                "Permanent locking cannot be undone.\n\nContinue with Auto Encode and permanent locking?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self._reset_auto_start_button()
                return
        try:
            self._cycle_counter += 1
            self._active_cycle_id = f"C{self._cycle_counter:06d}"
            self._cycle_started_monotonic = time.monotonic()
            self._cycle_time_recorded = False
            self._cycle_table_row = None
            self._cycle_retry_count = 0
            self._log_auto_event("AUTO_STARTED", mode=run_mode, workorder=self.active_workorder, article=self.article_combo.currentData() or "", queued_epcs=len(ready), tx_power_dbm=self.settings.tx_power_dbm, antennas=self.settings.antennas, gpi_port=self.settings.gpi_port, gpi_active=self.settings.gpi_active_state, lock_chip_profile=self.settings.lock_chip_profile)
            self.worker.pause_inventory()
            self.worker.disarm_single_tag_capture()
            self._auto_inventory_enabled = False
            self._auto_sensor_armed = True
            self._auto_trigger_sensor_state = None
            self._auto_cycle_stop_pulsed = False
            self._auto_resume_pending = False
            workorder_records = self.store.load_workorder(self.active_workorder)
            self.worker.set_known_tids([
                record["tid"] for record in workorder_records
                if record.get("tid")
            ])
            self.worker.set_gpo(self.settings.gpo_ng_port, False)
            self._pulse_gpo(self.settings.gpo_ok_port, self.settings.resume_pulse_ms)
        except Exception as exc:
            self._log_auto_event("AUTO_START_FAILED", error=exc)
            self._auto_inventory_enabled = False
            self._reset_auto_start_button()
            QMessageBox.critical(self, "GPIO Setup Failed", f"Could not set the initial machine-run outputs:\n{exc}")
            return
        mode_label = "Verify" if self._auto_verify_only else "Database Encode and Verify"
        self.statusBar().showMessage(f"{mode_label} active · start pulse sent · waiting for sensor on GPI {self.settings.gpi_port}")

    def _reset_auto_start_button(self) -> None:
        self.auto_encode_check.blockSignals(True)
        self.auto_encode_check.setChecked(False)
        self.auto_encode_check.setText("START")
        self.auto_encode_check.blockSignals(False)
        self._run_mode_changed(self.mode_combo.currentIndex())

    def on_gpi_event(self, event: dict) -> None:
        port = int(event.get("port", -1))
        state = bool(event.get("state", False))
        level = "HIGH" if state else "LOW"
        self._log_auto_event("GPI_CHANGE", port=port, level=level, active_edge=event.get("active_edge", False), configured_active=self.settings.gpi_active_state)
        self._sensor_last_state = state
        self.reader_status.setText(f"Sensor GPI {port}: {level}")
        self.connection_led.setStyleSheet("color:#16a34a;font-size:22px")
        self.statusBar().showMessage(f"Sensor GPI {port} changed to {level}", 5000)
        if self.auto_encode_check.isChecked() and not self._auto_sensor_armed:
            trigger_state = self._auto_trigger_sensor_state
            if trigger_state is not None and state == trigger_state:
                # The sensor returned to the label's trigger state before the
                # clear interval elapsed; treat it as a dropout, not a new tag.
                self._sensor_rearm_timer.stop()
            elif trigger_state is not None and not self._sensor_rearm_timer.isActive():
                self._sensor_rearm_timer.start(max(1, self.settings.sensor_rearm_delay_ms))
            return
        if not event.get("active_edge"):
            if self.auto_encode_check.isChecked() and not self._auto_fault_latched:
                expected = self.settings.gpi_active_state.upper()
                self.statusBar().showMessage(
                    f"Sensor changed to {level}; waiting for configured {expected} trigger level", 5000
                )
            return
        if not self.auto_encode_check.isChecked() or self._auto_fault_latched:
            return
        if self._auto_encoding_in_progress or self._auto_trigger_pending:
            self.statusBar().showMessage("Sensor trigger ignored · previous encode is still in progress", 4000)
            return
        self._cycle_counter += 1
        self._active_cycle_id = f"C{self._cycle_counter:06d}"
        self._cycle_started_monotonic = time.monotonic()
        self._cycle_retry_count = 0
        self._log_auto_event("SENSOR_TRIGGER_ACCEPTED", port=port, level=level, gpi_active_state=self.settings.gpi_active_state, workorder=self.active_workorder, queued_epcs=len(self.excel_epcs))
        self._cycle_time_recorded = False
        self._cycle_table_row = None
        if not self._auto_verify_only and not self.excel_epcs:
            self._latch_auto_fault("No READY EPCs remain in the active Work Order.")
            return
        self._auto_trigger_time = datetime.now(timezone.utc).timestamp()
        self._latest_tag_report = None
        self._sensor_rearm_timer.stop()
        self._auto_sensor_armed = False
        self._auto_trigger_sensor_state = state
        self._auto_trigger_pending = True
        self._auto_stop_settled = False
        try:
            # Assert both machine outputs in one reader command before waiting
            # for any inventory state transition, then start triggered inventory.
            # The output pulse timer must not delay tag capture or a successful
            # cycle; the encode timeout is only a fault limit.
            ok_timer = self._gpo_pulse_timers.get(self.settings.gpo_ok_port)
            if ok_timer is not None:
                ok_timer.stop()
            self.worker.set_gpos({
                self.settings.gpo_ok_port: False,
                self.settings.gpo_ng_port: True,
            })
            self._log_auto_event("GPO_BATCH_COMMAND", ok_port=self.settings.gpo_ok_port,
                                 ok_state="OFF", stop_port=self.settings.gpo_ng_port,
                                 stop_state="ON", purpose="stop conveyor before encode")
            self._set_out2_test_state(False)
            # Hold NG/stop asserted for the whole encode cycle. It must not
            # time out and release the conveyor before the EPC is verified.
            self._set_out1_test_state(True)
            self._auto_cycle_stop_pulsed = True
            self.worker.pause_inventory()
            self._auto_inventory_enabled = False
            self._log_auto_event("INVENTORY_PAUSED_FOR_TRIGGER")
            self.worker.arm_single_tag_capture()
            self._auto_stop_settled = True
            self.worker.resume_inventory()
            self._auto_inventory_enabled = True
            self._log_auto_event("TRIGGERED_INVENTORY_STARTED")
        except Exception as exc:
            self._log_auto_event("TRIGGER_SETUP_FAILED", error=exc)
            self._latch_auto_fault(f"Could not send the conveyor stop pulse: {exc}")
            return
        self.statusBar().showMessage(
            "Sensor trigger accepted · stop output sent; inventory started immediately"
        )

    def _finish_sensor_rearm(self) -> None:
        if (not self.auto_encode_check.isChecked() or self._auto_fault_latched
                or self._auto_encoding_in_progress or self._auto_trigger_pending
                or self._auto_trigger_sensor_state is None):
            return
        if self._sensor_last_state == self._auto_trigger_sensor_state:
            return
        self._auto_sensor_armed = True
        self._log_auto_event("SENSOR_REARMED", clear_ms=self.settings.sensor_rearm_delay_ms)
        self.statusBar().showMessage(
            f"Sensor clear for {self.settings.sensor_rearm_delay_ms} ms · armed for next label", 4000
        )

    def _schedule_sensor_rearm_if_clear(self) -> None:
        if (self.auto_encode_check.isChecked() and not self._auto_sensor_armed
                and self._auto_trigger_sensor_state is not None
                and self._sensor_last_state != self._auto_trigger_sensor_state
                and not self._sensor_rearm_timer.isActive()):
            self._sensor_rearm_timer.start(max(1, self.settings.sensor_rearm_delay_ms))

    def _pulse_gpo(self, port: int, duration_ms: int) -> None:
        """Energize one relay output briefly, then de-energize it."""
        if self.worker is None or self.worker.client is None:
            raise RuntimeError("Reader is not connected")
        self.worker.set_gpo(port, True)
        if port == self.settings.gpo_ng_port:
            self._set_out1_test_state(True)
        if port == self.settings.gpo_ok_port:
            self._set_out2_test_state(True)
        self._arm_gpo_pulse_timer(port, duration_ms)

    def _arm_gpo_pulse_timer(self, port: int, duration_ms: int) -> None:
        timer = self._gpo_pulse_timers.get(port)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda p=port: self._finish_gpo_pulse(p))
            self._gpo_pulse_timers[port] = timer
        if port == self.settings.gpo_ng_port and self.auto_encode_check.isChecked():
            # Auto Encode owns the stop output until a verified success.
            timer.stop()
        else:
            timer.start(max(1, int(duration_ms)))

    def _finish_gpo_pulse(self, port: int) -> None:
        if self.worker is None or self.worker.client is None:
            return
        try:
            self.worker.set_gpo(port, False)
            if port == self.settings.gpo_ng_port:
                self._set_out1_test_state(False)
            if port == self.settings.gpo_ok_port:
                self._set_out2_test_state(False)
                if self.auto_encode_check.isChecked():
                    self._auto_cycle_stop_pulsed = False
        except Exception as exc:
            message = f"Could not turn OFF GPO {port} after its pulse: {exc}"
            self.statusBar().showMessage(message, 10000)
            QMessageBox.critical(self, "GPIO Pulse Error", message)
            if self.auto_encode_check.isChecked():
                self._latch_auto_fault(message, ensure_stop=False)

    def _try_begin_auto_from_latest(self) -> None:
        if (not self._auto_trigger_pending or not self._auto_stop_settled
                or self._auto_fault_latched or not self.auto_encode_check.isChecked()):
            return
        latest = self._latest_tag_report
        if latest is None:
            return
        if latest[2] < self._auto_trigger_time:
            return
        self._log_auto_event("TAG_SELECTED", epc=latest[0], rssi_dbm=latest[3], trigger_to_tag_ms=int((latest[2]-self._auto_trigger_time)*1000), antenna_report_time=latest[4])
        # Keep the ROSpec active while the reader executes AccessSpecs for TID,
        # EPC write, and read-back verification. It is paused on completion.
        self._active_encode_report = latest
        self._auto_trigger_pending = False
        self._auto_stop_settled = False
        if self._auto_verify_only:
            try:
                current_epc = latest[0]
                self._cycle_table_row = None
                self._auto_encoding_in_progress = True
                self._log_auto_event("VERIFY_BEGIN", epc=current_epc, rssi_dbm=latest[3])
                self.worker.begin_verify_tid(current_epc, -1)
                self._write_timeout.start(self.settings.encode_timeout_ms)
                self.statusBar().showMessage(f"Verify · reading TID for {current_epc}; EPC memory will not be changed")
            except Exception as exc:
                self._latch_auto_fault(f"Could not start tag verification: {exc}", retry=False)
            return
        retry_context = self._retry_context
        if retry_context and retry_context.get("tid"):
            target_epc = self.excel_epcs[0] if self.excel_epcs else str(retry_context.get("target_epc", ""))
            target_row = self.rows.get(target_epc)
            if not target_epc or target_row is None:
                self._latch_auto_fault("Retry target EPC is no longer available in the active Work Order.")
                return
            try:
                self._auto_encoding_in_progress = True
                self.table.setItem(target_row, 10, QTableWidgetItem("RETRYING SAME TID"))
                self._highlight_encode_row(target_row, QColor("#fff2a8"))
                self.worker.retry_encode_by_tid(
                    str(retry_context.get("current_epc", latest[0])), target_epc,
                    str(retry_context["tid"]), target_row, self.lock_epc_check.isChecked(),
                )
                self.write_button.setEnabled(False)
                self._write_timeout.start(self.settings.encode_timeout_ms)
                self._log_auto_event("EXACT_TID_RETRY_ACCESS_STARTED", observed_epc=latest[0], observed_rssi_dbm=latest[3], target_epc=target_epc, tid=retry_context["tid"])
                return
            except Exception as exc:
                self._latch_auto_fault(f"Could not retry against the original TID: {exc}", retry=True)
                return
        self.statusBar().showMessage(
            f"Tag detected · reading {latest[0]} and starting encode"
        )
        self._begin_auto_encode(latest[0], latest[1])

    def _resume_after_success(self) -> None:
        """Pause inventory and pulse OK as soon as the encode is verified."""
        if not self._auto_resume_pending:
            return
        if not self.auto_encode_check.isChecked() or self._auto_fault_latched:
            self._auto_resume_pending = False
            return
        self._auto_resume_pending = False
        try:
            if self.worker is None or self.worker.client is None:
                raise RuntimeError("Reader disconnected before inventory could stop")
            if self._auto_inventory_enabled:
                self.worker.pause_inventory()
                self._auto_inventory_enabled = False
                self._log_auto_event("INVENTORY_PAUSED_AFTER_ACCESS_SUCCESS")
            # Release NG first, then send the short OK/run pulse.
            self.worker.set_gpos({
                self.settings.gpo_ng_port: False,
                self.settings.gpo_ok_port: True,
            })
            self._log_auto_event("GPO_BATCH_COMMAND", stop_port=self.settings.gpo_ng_port,
                                 stop_state="OFF", ok_port=self.settings.gpo_ok_port,
                                 ok_state="ON", purpose="verified success")
            self._set_out1_test_state(False)
            self._set_out2_test_state(True)
            self._auto_cycle_stop_pulsed = False
            self._arm_gpo_pulse_timer(self.settings.gpo_ok_port, self.settings.resume_pulse_ms)
            self._log_auto_event("GPO_PULSE_SENT", port=self.settings.gpo_ok_port, duration_ms=self.settings.resume_pulse_ms, purpose="resume conveyor")
            state = "Work Order complete" if not self.excel_epcs and not self._auto_verify_only else "waiting for sensor clear, then next trigger"
            if self._auto_verify_only:
                success_label = "Verify successful"
            elif self.settings.verify_after_write or self.lock_epc_check.isChecked():
                success_label = "Encode and read-back verification successful"
            else:
                success_label = "EPC write acknowledged · read-back was skipped"
            self.statusBar().showMessage(
                f"{success_label} · OUT 2 resume pulse sent for {self.settings.resume_pulse_ms} ms · {state}", 7000
            )
        except Exception as exc:
            self._latch_auto_fault(f"EPC was written, but the OK resume pulse could not be sent: {exc}")

    def _begin_auto_encode(self, current_epc: str, row: int) -> None:
        if self.worker is None or self.worker.client is None:
            self._latch_auto_fault("Reader disconnected before the triggered tag could be encoded.")
            return
        if not self.excel_epcs:
            self._latch_auto_fault("No READY EPCs remain in the active Work Order.")
            return
        new_epc = self.excel_epcs[0]
        # The TID belongs on the Work Order EPC row. Pass that row to the
        # access operation rather than the temporary inventory row for the
        # tag's previous EPC.
        target_row = self.rows.get(new_epc)
        if target_row is None:
            self._latch_auto_fault(f"The next Work Order EPC {new_epc} has no table row to receive its TID.")
            return
        try:
            self._log_auto_event("ENCODE_BEGIN", current_epc=current_epc, target_epc=new_epc, target_row=target_row, lock_epc=self.lock_epc_check.isChecked())
            self._cycle_table_row = target_row
            self._auto_encoding_in_progress = True
            self._pending_excel_index = 0
            self.table.setItem(target_row, 10, QTableWidgetItem("READING TID"))
            self._highlight_encode_row(target_row, QColor("#fff2a8"))
            self.worker.begin_encode(current_epc, new_epc, target_row, self.lock_epc_check.isChecked())
            self.write_button.setEnabled(False)
            self._write_timeout.start(self.settings.encode_timeout_ms)
            self.statusBar().showMessage(f"Auto Encode · reading TID and writing EPC {new_epc}")
        except Exception as exc:
            self._auto_encoding_in_progress = False
            self._highlight_encode_row(target_row, QColor("#f4cccc"))
            self._latch_auto_fault(f"Could not start the triggered encode: {exc}")

    def _highlight_encode_row(self, row: int, color: QColor | None) -> None:
        if self._active_encode_row is not None and self._active_encode_row != row:
            old_row = self._active_encode_row
            if 0 <= old_row < self.table.rowCount():
                for column in range(self.table.columnCount()):
                    item = self.table.item(old_row, column)
                    if item is not None:
                        item.setBackground(QColor())
        self._active_encode_row = row if color is not None and color.name().lower() == "#fff2a8" else None
        if 0 <= row < self.table.rowCount():
            for column in range(self.table.columnCount()):
                item = self.table.item(row, column)
                if item is not None:
                    item.setBackground(color if color is not None else QColor())
            epc_item = self.table.item(row, 1) or self.table.item(row, 0)
            if epc_item is not None and color is not None:
                self.table.selectRow(row)
                self.table.scrollToItem(epc_item, QTableWidget.ScrollHint.PositionAtCenter)

    def _apply_encode_metadata(self, row: int, tid: str) -> None:
        if not 0 <= row < self.table.rowCount():
            return
        self.table.setItem(row, 3, QTableWidgetItem(tid))
        snapshot = self._active_encode_report
        if snapshot is not None:
            _epc, _source_row, _received, rssi, last_seen = snapshot
            if rssi:
                self.table.setItem(row, 6, QTableWidgetItem(rssi))
            if last_seen:
                self.table.setItem(row, 7, QTableWidgetItem(last_seen))

    def _remember_retry_context(
        self, current_epc: str = "", target_epc: str = "", tid: str = "", row: int | None = None
    ) -> None:
        snapshot = self._active_encode_report
        current_epc = current_epc or (snapshot[0] if snapshot else "")
        target_epc = target_epc or (self.excel_epcs[0] if self.excel_epcs else "")
        if row is None and target_epc:
            row = self.rows.get(target_epc)
        if not current_epc or not target_epc:
            self._retry_context = None
            self._log_auto_event("RETRY_CONTEXT_UNAVAILABLE", current_epc=current_epc, target_epc=target_epc, tid=tid)
            return
        self._retry_context = {
            "current_epc": str(current_epc).upper(), "target_epc": str(target_epc).upper(),
            "tid": re.sub(r"[^0-9A-Fa-f]", "", str(tid)).upper(), "row": row,
            "rssi": snapshot[3] if snapshot else "", "last_seen": snapshot[4] if snapshot else "",
        }
        self._log_auto_event("RETRY_CONTEXT_SAVED", current_epc=current_epc, target_epc=target_epc, tid=self._retry_context["tid"], row=row)

    def _latch_auto_fault(self, reason: str, ensure_stop: bool = True, retry: bool = False) -> None:
        self._record_cycle_duration(self._cycle_table_row, outcome="FAULT")
        self._log_auto_event("FAULT_LATCHED", reason=reason, retry_available=retry, stop_output_confirm_required=ensure_stop)
        self._write_timeout.stop()
        self._sensor_rearm_timer.stop()
        if self.worker is not None:
            self.worker.disarm_single_tag_capture()
        if (self._auto_inventory_enabled and self.worker is not None
                and self.worker.client is not None):
            try:
                self.worker.pause_inventory()
                self._auto_inventory_enabled = False
                self.worker.disarm_single_tag_capture()
            except Exception as exc:
                reason += f"\n\nTriggered inventory could not be paused: {exc}"
        self._auto_trigger_pending = False
        self._auto_stop_settled = False
        self._auto_trigger_time = 0.0
        self._auto_resume_pending = False
        self._auto_encoding_in_progress = False
        self.write_button.setEnabled(True)
        self._reset_auto_start_button()
        if self.worker is not None and self.worker.client is not None:
            try:
                self.worker.set_gpo(self.settings.gpo_ok_port, False)
                self._set_out2_test_state(False)
                stop_timer = self._gpo_pulse_timers.get(self.settings.gpo_ng_port)
                stop_already_sent = self._auto_cycle_stop_pulsed or (stop_timer is not None and stop_timer.isActive())
                if ensure_stop and not stop_already_sent:
                    self.worker.set_gpo(self.settings.gpo_ng_port, True)
                    self._set_out1_test_state(True)
                    self._auto_cycle_stop_pulsed = True
                if not stop_already_sent:
                    stop_message = f"NG OUT {self.settings.gpo_ng_port} is ON and holding the machine stopped"
                else:
                    stop_message = f"NG OUT {self.settings.gpo_ng_port} remains ON"
                self._auto_fault_latched = True
                self._run_mode_changed(self.mode_combo.currentIndex())
                self.statusBar().showMessage(f"FAULT · {stop_message} · OK OUT {self.settings.gpo_ok_port} OFF · {reason}")
                message = QMessageBox(self)
                message.setWindowTitle("Encoding Fault · Machine Stopped")
                message.setIcon(QMessageBox.Icon.Critical)
                message.setText(
                    f"{reason}\n\n{stop_message}. OK OUT {self.settings.gpo_ok_port} is OFF."
                )
                retry_button = None
                if retry and ensure_stop:
                    retry_button = message.addButton("Retry", QMessageBox.ButtonRole.ActionRole)
                ignore_button = message.addButton("Ignore · Continue", QMessageBox.ButtonRole.AcceptRole)
                stop_button = message.addButton("Stop", QMessageBox.ButtonRole.DestructiveRole)
                if not ensure_stop:
                    ignore_button.setEnabled(False)
                message.setDefaultButton(stop_button)
                message.exec()
                if retry_button is not None and message.clickedButton() is retry_button:
                    self._log_auto_event("OPERATOR_CHOICE", choice="RETRY")
                    self._retry_auto_fault()
                elif message.clickedButton() is ignore_button:
                    self._log_auto_event("OPERATOR_CHOICE", choice="IGNORE_CONTINUE")
                    self._ignore_auto_fault()
                else:
                    self._log_auto_event("OPERATOR_CHOICE", choice="STOP_OR_DIALOG_CLOSED")
                    self._retry_context = None
                return
            except Exception as exc:
                reason += f"\n\nCould not activate NG OUT {self.settings.gpo_ng_port}: {exc}"
        self._auto_fault_latched = True
        QMessageBox.critical(self, "Encoding Fault · Stop Output Failed", f"{reason}\n\nThe app could not confirm that NG OUT {self.settings.gpo_ng_port} was activated. Stop the machine using its normal control immediately.")

    def _retry_auto_fault(self) -> None:
        """Reacquire the failed label by EPC, then retry its TID-targeted access."""
        if self.worker is None or self.worker.client is None:
            QMessageBox.critical(self, "Cannot Retry", "Reader is disconnected. The machine must remain stopped.")
            return
        if not self._auto_verify_only and not self.excel_epcs:
            QMessageBox.warning(self, "Cannot Retry", "There is no READY EPC remaining in the active Work Order.")
            return
        context = self._retry_context
        if not context or not context.get("current_epc"):
            QMessageBox.warning(self, "Cannot Retry", "The app has no saved tag identity for this failure. The machine will remain stopped.")
            return
        try:
            self._cycle_retry_count += 1
            self._cycle_time_recorded = False
            self._log_auto_event("RETRY_BEGIN", retry_count=self._cycle_retry_count, queued_epc=self.excel_epcs[0] if self.excel_epcs else context.get("current_epc", ""), original_epc=context.get("current_epc"), original_tid=context.get("tid", ""))
            self._auto_fault_latched = False
            self._auto_sensor_armed = False
            self._auto_trigger_sensor_state = self._sensor_last_state
            self._auto_trigger_time = time.time()
            self._latest_tag_report = None
            self._active_encode_report = None
            required_epcs = [str(context["current_epc"])]
            if context.get("tid") and context.get("target_epc"):
                required_epcs.append(str(context["target_epc"]))
            self._auto_trigger_pending = True
            self._auto_stop_settled = True
            self._auto_resume_pending = False
            self._auto_encoding_in_progress = True
            self.worker.arm_single_tag_capture(required_epcs=required_epcs)
            self.auto_encode_check.blockSignals(True)
            self.auto_encode_check.setChecked(True)
            self.auto_encode_check.setText("STOP AUTO")
            self.auto_encode_check.blockSignals(False)
            self.worker.set_gpo(self.settings.gpo_ok_port, False)
            self._set_out2_test_state(False)
            self.worker.set_gpo(self.settings.gpo_ng_port, True)
            self._set_out1_test_state(True)
            self._auto_cycle_stop_pulsed = True
            self.worker.resume_inventory()
            self._auto_inventory_enabled = True
            self._log_auto_event("RETRY_INVENTORY_STARTED")
            self._write_timeout.start(self.settings.encode_timeout_ms)
            self.statusBar().showMessage("Retry started · waiting for the original tag EPC; other tags will be rejected", 7000)
        except Exception as exc:
            self._auto_fault_latched = True
            self._auto_encoding_in_progress = False
            QMessageBox.critical(self, "Retry Failed", f"Could not restart inventory for the current label:\n{exc}\n\nMachine remains stopped.")

    def _ignore_auto_fault(self) -> None:
        """Release a recoverable fault and resume with the next sensor cycle."""
        if self.worker is None or self.worker.client is None:
            QMessageBox.critical(self, "Cannot Continue", "Reader is disconnected. The machine must remain stopped.")
            return
        try:
            self._retry_context = None
            self._auto_fault_latched = False
            self._auto_trigger_pending = False
            self._auto_encoding_in_progress = False
            self._auto_resume_pending = False
            self._auto_sensor_armed = False
            self._auto_stop_settled = False
            self.auto_encode_check.blockSignals(True)
            self.auto_encode_check.setChecked(True)
            self.auto_encode_check.setText("STOP AUTO")
            self.auto_encode_check.blockSignals(False)
            self.worker.set_gpo(self.settings.gpo_ng_port, False)
            self._set_out1_test_state(False)
            self._auto_cycle_stop_pulsed = False
            self._pulse_gpo(self.settings.gpo_ok_port, self.settings.resume_pulse_ms)
            self._schedule_sensor_rearm_if_clear()
            self.statusBar().showMessage(
                "Operator chose Ignore · current tag was not counted as encoded; conveyor resumed", 7000
            )
        except Exception as exc:
            self._auto_fault_latched = True
            QMessageBox.critical(
                self, "Cannot Continue", f"Could not safely resume after Ignore:\n{exc}\n\nMachine remains in fault state."
            )

    def reset_stop_output(self) -> None:
        if self.worker is None or self.worker.client is None:
            QMessageBox.warning(self, "Reader Not Connected", "Connect to the R420 before resetting the outputs.")
            return
        try:
            for timer in self._gpo_pulse_timers.values():
                timer.stop()
            self.worker.set_gpo(self.settings.gpo_ng_port, False)
            self.worker.set_gpo(self.settings.gpo_ok_port, False)
            self._set_out1_test_state(False)
            self._set_out2_test_state(False)
            self._auto_fault_latched = False
            self._auto_cycle_stop_pulsed = False
            self._run_mode_changed(self.mode_combo.currentIndex())
            self.statusBar().showMessage(f"NG OUT {self.settings.gpo_ng_port} and OK OUT {self.settings.gpo_ok_port} reset to OFF", 5000)
        except Exception as exc:
            QMessageBox.critical(self, "Could Not Reset Outputs", str(exc))

    def _set_out2_test_state(self, state: bool) -> None:
        self._out2_test_state = bool(state)
        if hasattr(self, "out2_test_button"):
            self.out2_test_button.blockSignals(True)
            self.out2_test_button.setChecked(self._out2_test_state)
            self.out2_test_button.setText(f"OUT 2: {'ON' if self._out2_test_state else 'OFF'}")
            self.out2_test_button.blockSignals(False)

    def _set_out1_test_state(self, state: bool) -> None:
        self._out1_test_state = bool(state)
        if hasattr(self, "out1_test_button"):
            self.out1_test_button.blockSignals(True)
            self.out1_test_button.setChecked(self._out1_test_state)
            self.out1_test_button.setText(f"OUT 1: {'ON' if self._out1_test_state else 'OFF'}")
            self.out1_test_button.blockSignals(False)

    def toggle_test_out1(self, checked: bool) -> None:
        worker = self.worker
        if worker is None or worker.client is None:
            self._set_out1_test_state(False)
            QMessageBox.warning(self, "Reader Not Connected", "Connect to the reader before testing OUT 1.")
            return
        if self.auto_encode_check.isChecked() or self._auto_encoding_in_progress:
            self._set_out1_test_state(self._out1_test_state)
            QMessageBox.warning(self, "Auto Encode Active", "Turn off Auto Encode before manually testing OUT 1.")
            return
        old_state = self._out1_test_state
        try:
            worker.set_gpo(self.settings.gpo_ng_port, bool(checked))
            self._set_out1_test_state(bool(checked))
            self.statusBar().showMessage(
                f"Manual test · NG OUT {self.settings.gpo_ng_port} relay {'ON' if checked else 'OFF'} acknowledged by reader", 6000
            )
        except Exception as exc:
            self._set_out1_test_state(old_state)
            QMessageBox.critical(self, "OUT 1 Test Failed", f"Reader did not confirm OUT 1 {'ON' if checked else 'OFF'}:\n{exc}")

    def toggle_test_out2(self, checked: bool) -> None:
        worker = self.worker
        if worker is None or worker.client is None:
            self._set_out2_test_state(False)
            QMessageBox.warning(self, "Reader Not Connected", "Connect to the reader before testing OUT 2.")
            return
        if self.auto_encode_check.isChecked() or self._auto_encoding_in_progress:
            self._set_out2_test_state(self._out2_test_state)
            QMessageBox.warning(self, "Auto Encode Active", "Turn off Auto Encode before manually testing OUT 2.")
            return
        old_state = self._out2_test_state
        try:
            worker.set_gpo(self.settings.gpo_ok_port, bool(checked))
            self._set_out2_test_state(bool(checked))
            self.statusBar().showMessage(
                f"Manual test · OK OUT {self.settings.gpo_ok_port} relay {'ON' if checked else 'OFF'} acknowledged by reader", 6000
            )
        except Exception as exc:
            self._set_out2_test_state(old_state)
            QMessageBox.critical(self, "OUT 2 Test Failed", f"Reader did not confirm OUT 2 {'ON' if checked else 'OFF'}:\n{exc}")

    def _refresh_counters(self) -> None:
        values = {"epcs": self.read_total, "tids": self.tid_total, "users": self.user_total,
                  "wrongs": self.wrong_total, "repeats": self.repeat_total,
                  "mixes": self.mix_total, "qualified": self.qualified_total}
        for key, value in values.items():
            self.counter_labels[key].setText(str(value))

    def export_csv(self) -> None:
        if self._encoded_records:
            suggested = "encoded_TID_EPC.xlsx"
            path, selected_filter = QFileDialog.getSaveFileName(
                self, "Export Encoding Results", suggested, "Excel (*.xlsx);;CSV (*.csv)"
            )
            if not path:
                return
            try:
                if selected_filter.startswith("Excel") or path.lower().endswith(".xlsx"):
                    if not path.lower().endswith(".xlsx"):
                        path += ".xlsx"
                    from openpyxl import Workbook
                    workbook = Workbook()
                    sheet = workbook.active
                    sheet.title = "Encoded"
                    sheet.append(["TID", "EPC"])
                    for tid, epc in self._encoded_records:
                        sheet.append([tid, epc])
                    workbook.save(path)
                else:
                    if not path.lower().endswith(".csv"):
                        path += ".csv"
                    with open(path, "w", newline="", encoding="utf-8-sig") as f:
                        writer = csv.writer(f)
                        writer.writerow(["TID", "EPC"])
                        writer.writerows(self._encoded_records)
                QMessageBox.information(self, "Export Complete", f"Saved {len(self._encoded_records)} encoded tags to:\n{path}")
            except Exception as exc:
                QMessageBox.critical(self, "Export Error", str(exc))
            return

        path = self.settings.export_path
        if not path or Path(path).is_dir():
            suggested = str(Path(path) / "epc_inventory.csv") if path else "epc_inventory.csv"
            path, _ = QFileDialog.getSaveFileName(self, "Export Data", suggested, "CSV (*.csv)")
        if not path:
            return
        if not path.lower().endswith(".csv"):
            path += ".csv"
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f)
                writer.writerow(self.COLUMNS)
                for row in range(self.table.rowCount()):
                    writer.writerow([self.table.item(row, col).text() if self.table.item(row, col) else "" for col in range(self.table.columnCount())])
            QMessageBox.information(self, "Export Complete", f"Saved {self.table.rowCount()} EPCs to:\n{path}")
        except OSError as exc:
            QMessageBox.critical(self, "CSV Export Error", str(exc))

    def load_excel(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Choose Excel Containing EPCs", "", "Excel (*.xlsx *.xlsm)")
        if not path:
            return
        self._load_excel_file(path, show_errors=True)

    def _load_excel_file(self, path: str, *, show_errors: bool) -> bool:
        try:
            from openpyxl import load_workbook
            workbook = load_workbook(path, read_only=True, data_only=True)
            sheet = workbook.active
            headers = [str(cell.value or "").strip().lower() for cell in next(sheet.iter_rows(min_row=1, max_row=1), [])]
            epc_col = next((i for i, name in enumerate(headers) if name in {"epc", "epc hex", "epc_hex"}), 0)
            values: list[str] = []
            for row in sheet.iter_rows(min_row=2, values_only=True):
                if epc_col < len(row) and row[epc_col] is not None:
                    value = re.sub(r"\s+", "", str(row[epc_col])).upper()
                    if value:
                        if not re.fullmatch(r"[0-9A-F]+", value) or len(value) % 4:
                            raise ValueError(f"Invalid EPC in Excel: {row[epc_col]}")
                        values.append(value)
            workbook.close()
            if not values:
                raise ValueError("No EPCs found in the EPC column or first column (data starts on row 2).")
            workorder = self.active_workorder
            if not workorder:
                default_name = Path(path).stem
                workorder, accepted = QInputDialog.getText(self, "Work Order", "Enter a Work Order name for this EPC list:", text=default_name)
                workorder = workorder.strip()
                if not accepted or not workorder:
                    return False
            self.store.save_workorder(workorder, values, self.retention_days, path)
            self.active_workorder = workorder
            self._workorder_inventory_filter = True
            self.refresh_workorders(select=workorder)
            self._render_workorder(self.store.load_workorder(workorder))
            self.statusBar().showMessage(f"Loaded {len(values)} EPCs into the table · select an inventoried tag and click Write", 8000)
            return True
        except Exception as exc:
            if show_errors:
                QMessageBox.critical(self, "Excel Read Error", str(exc))
            return False

    def _apply_excel_epcs(self, values: list[str]) -> None:
        # Remove old queue-only rows before replacing the loaded list.
        old_queue_rows = []
        for epc in self._excel_plan_epcs:
            row = self.rows.get(epc)
            if row is None or row >= self.table.rowCount():
                continue
            status = self.table.item(row, 10)
            seen = self.table.item(row, 7)
            if status and status.text() == "READY" and (seen is None or not seen.text()):
                old_queue_rows.append(row)
        for row in sorted(old_queue_rows, reverse=True):
            self.table.removeRow(row)

        self.rows.clear()
        for row in range(self.table.rowCount()):
            epc_item = self.table.item(row, 1)
            if epc_item:
                self.rows[epc_item.text()] = row

        self.excel_epcs = list(values)
        self.excel_index = 0
        self._excel_plan_epcs = set(values)
        self.epc_input.setText(values[0])
        for epc in values:
            existing_row = self.rows.get(epc)
            if existing_row is not None:
                status = self.table.item(existing_row, 10)
                seen = self.table.item(existing_row, 7)
                if (seen is None or not seen.text()) and (status is None or status.text() != "ENCODED"):
                    self.table.setItem(existing_row, 10, QTableWidgetItem("READY"))
                continue
            row = self.table.rowCount()
            self.table.insertRow(row)
            values_row = [str(row + 1).zfill(5), epc, "UNVERIFIED", "", "0", "", "", "", self.settings.roll_id, "0", "READY", "", ""]
            for col, value in enumerate(values_row):
                self.table.setItem(row, col, QTableWidgetItem(value))
            self.rows[epc] = row
        self.read_total = self.table.rowCount()
        self._refresh_counters()
        if self.table.rowCount():
            self.table.scrollToBottom()

    def write_selected_tag(self) -> None:
        selected = self.table.selectionModel().selectedRows()
        if not selected:
            QMessageBox.warning(self, "No Tag Selected", "Select a tag shown in the inventory table.")
            return
        if self.worker is None or self.worker.client is None:
            QMessageBox.warning(self, "Reader is not connected", "Click Start and wait for the reader to connect before writing.")
            return
        row = selected[0].row()
        old_epc_item = self.table.item(row, 1)
        if old_epc_item is None:
            QMessageBox.warning(self, "Missing EPC", "Select a valid Work Order EPC row or inventoried tag.")
            return
        current_epc = old_epc_item.text().strip().upper()
        target_row = row
        if self._workorder_inventory_filter and self.active_workorder:
            latest = self._latest_tag_report
            if latest is None or datetime.now(timezone.utc).timestamp() - latest[2] > 3.0:
                QMessageBox.warning(
                    self, "Tag Not Inventoried",
                    "No recent tag is being reported. Place one tag in the antenna field and wait for a fresh inventory report.",
                )
                return
            # Inventory-only EPCs are intentionally kept out of the Work Order
            # table. Use the latest live tag as the source and the selected
            # Work Order row as the destination.
            current_epc = latest[0]
        new_epc = self.epc_input.text().strip().upper()
        if not new_epc and self.excel_index < len(self.excel_epcs):
            new_epc = self.excel_epcs[self.excel_index]
            self.epc_input.setText(new_epc)
        if not new_epc:
            QMessageBox.warning(self, "Missing EPC", "Load an Excel file or enter the EPC to write, then select a tag in the table.")
            return
        if self._workorder_inventory_filter and self.active_workorder:
            if new_epc not in self.rows:
                QMessageBox.warning(
                    self, "EPC Not in Work Order",
                    "Choose a destination EPC from the loaded Work Order before writing.",
                )
                return
            target_row = self.rows[new_epc]
        else:
            last_seen_item = self.table.item(row, 7)
            if last_seen_item is None or not last_seen_item.text():
                QMessageBox.warning(
                    self, "Tag Not Inventoried",
                    "This row was loaded from Excel only. Place the tag in the antenna field and wait for it to appear in the table before clicking Write.",
                )
                return
        answer = QMessageBox.question(
            self, "Confirm EPC Write",
            f"Read the selected tag TID and then write the new EPC?\n\nCurrent EPC: {current_epc}\nNew EPC: {new_epc}\n\nThe reader first uses the current EPC to read the TID, then uses the TID to target the tag for writing. Ensure only one tag is in the antenna field."
            + ("\n\nWARNING: EPC data will be permanently locked after writing. NXP UCODE 9 requires an all-fields Permalock payload and has no User memory bank; this cannot be undone." if self.lock_epc_check.isChecked() else ""),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._pending_excel_index = self.excel_index if self.excel_index < len(self.excel_epcs) and new_epc == self.excel_epcs[self.excel_index] else None
        try:
            latest = self._latest_tag_report
            if latest is not None and latest[0].upper() == current_epc.upper():
                self._active_encode_report = latest
            else:
                self._active_encode_report = (
                    current_epc, row, time.time(),
                    self.table.item(row, 6).text() if self.table.item(row, 6) else "",
                    self.table.item(row, 7).text() if self.table.item(row, 7) else "",
                )
            self._highlight_encode_row(target_row, QColor("#fff2a8"))
            self.worker.begin_encode(current_epc, new_epc, target_row, self.lock_epc_check.isChecked())
            self.write_button.setEnabled(False)
            self._write_timeout.start(self.settings.encode_timeout_ms)
            self.statusBar().showMessage("Reading TID, writing EPC, and verifying the value on the tag...")
        except Exception as exc:
            self._pending_excel_index = None
            QMessageBox.critical(self, "Unable to Write EPC", str(exc))

    def on_write_result(self, result: dict) -> None:
        self._write_timeout.stop()
        self.write_button.setEnabled(True)
        was_auto = self._auto_encoding_in_progress
        cycle_duration_ms = 0
        if was_auto:
            self._log_auto_event("ENCODE_RESULT", success=result.get("success"), result=result.get("result", ""), target_epc=result.get("epc", ""), tid=result.get("tid", ""), write_attempts=result.get("write_attempts", ""), current_rssi_dbm=self._active_encode_report[3] if self._active_encode_report else "")
            cycle_duration_ms = self._record_cycle_duration(result.get("row"), outcome="SUCCESS" if result.get("success") else "FAILED")
        inventory_pause_error = ""
        if was_auto and result.get("success") and self.worker is not None and self.worker.client is not None:
            try:
                self.worker.pause_inventory()
                self._auto_inventory_enabled = False
            except Exception as exc:
                inventory_pause_error = str(exc)
        elif was_auto and result.get("result") == "DUPLICATE_TID":
            # Do not let an already-assigned tag consume an EPC or resume the
            # conveyor; this is an NG condition requiring operator attention.
            if self.worker is not None and self.worker.client is not None:
                try:
                    self.worker.pause_inventory()
                    self._auto_inventory_enabled = False
                except Exception as exc:
                    inventory_pause_error = str(exc)
        elif was_auto and self.worker is not None and self.worker.client is not None:
            try:
                self.worker.pause_inventory()
                self._auto_inventory_enabled = False
            except Exception as exc:
                inventory_pause_error = str(exc)
        self._auto_encoding_in_progress = False
        if was_auto:
            self._schedule_sensor_rearm_if_clear()
        row = result.get("row")
        if (result.get("success") and result.get("tid") and result.get("result") != "DUPLICATE_TID"
                and not (was_auto and result.get("success"))
                and isinstance(row, int) and 0 <= row < self.table.rowCount()):
            self.table.setItem(row, 3, QTableWidgetItem(result["tid"]))
        if was_auto and result.get("result") == "DUPLICATE_TID":
            self._pending_excel_index = None
            if isinstance(row, int) and 0 <= row < self.table.rowCount():
                self.table.setItem(row, 10, QTableWidgetItem("DUPLICATE TID · IGNORED"))
            if self.settings.skip_duplicate_tids and not inventory_pause_error:
                self.statusBar().showMessage(
                    "Previously encoded TID skipped · Work Order EPC unchanged; continuing to next label", 7000
                )
                self._auto_resume_pending = True
                self._resume_after_success()
            else:
                reason = "This tag's TID is already assigned in the Work Order; the tag was not encoded."
                if inventory_pause_error:
                    reason += f" Inventory could not pause cleanly: {inventory_pause_error}"
                self._latch_auto_fault(reason, ensure_stop=not self._auto_cycle_stop_pulsed)
            return
        if result.get("success"):
            tid, epc = result["tid"], result["epc"]
            old_epc = str(result.get("old_epc", ""))
            encode_snapshot = self._active_encode_report
            read_rssi = encode_snapshot[3] if encode_snapshot else ""
            read_time = encode_snapshot[4] if encode_snapshot else ""
            if was_auto:
                # Auto Encode must update the Work Order row identified by the
                # destination EPC. Never replace its EPC using a stale inventory
                # row index; only fill the TID and status cells on that row.
                target_row = next((i for i in range(self.table.rowCount())
                    if self.table.item(i, 1) and self.table.item(i, 1).text().strip().upper() == epc.upper()), None)
                if target_row is not None:
                    self.table.setItem(target_row, 3, QTableWidgetItem(tid))
                    table_status = "ENCODED"
                    if result.get("verified") is False:
                        table_status = "WRITTEN · NOT VERIFIED"
                    if result.get("lock_success") is True:
                        table_status = "ENCODED · EPC LOCKED"
                    elif result.get("lock_success") is False:
                        table_status = "ENCODED · LOCK FAILED"
                    self.table.setItem(target_row, 2, QTableWidgetItem(table_status))
                    self.table.setItem(target_row, 10, QTableWidgetItem(table_status))
                    self._apply_encode_metadata(target_row, tid)
                    self._highlight_encode_row(target_row, QColor("#d9ead3"))
                    self._excel_plan_epcs.discard(epc)
                    row = target_row
            elif isinstance(row, int) and 0 <= row < self.table.rowCount():
                self._update_encoded_row(row, result["old_epc"], epc, tid)
                row = self.rows.get(epc, row)
                self._apply_encode_metadata(row, tid)
                if result.get("lock_success") is True:
                    self.table.setItem(row, 2, QTableWidgetItem("ENCODED · EPC LOCKED"))
                    self.table.setItem(row, 10, QTableWidgetItem("ENCODED · EPC LOCKED"))
                elif result.get("lock_success") is False:
                    self.table.setItem(row, 2, QTableWidgetItem("ENCODED · LOCK FAILED"))
                    self.table.setItem(row, 10, QTableWidgetItem("ENCODED · LOCK FAILED"))
                self._highlight_encode_row(row, QColor("#d9ead3"))
            if self.active_workorder:
                try:
                    planned = self.store.load_workorder(self.active_workorder)
                    if any(record["epc"] == epc for record in planned):
                        self.store.mark_encoded(self.active_workorder, epc, tid, read_rssi, read_time, cycle_duration_ms)
                    elif old_epc and old_epc != epc:
                        self.store.replace_epc(self.active_workorder, old_epc, epc, tid, read_rssi, read_time, cycle_duration_ms)
                    else:
                        self.store.mark_encoded(self.active_workorder, epc, tid, read_rssi, read_time, cycle_duration_ms)
                    records = self.store.load_workorder(self.active_workorder)
                    self._workorder_records = records
                    self._update_article_queue()
                    self.refresh_workorders(select=self.active_workorder)
                except Exception as exc:
                    if was_auto:
                        if isinstance(row, int) and 0 <= row < self.table.rowCount():
                            self.table.setItem(row, 10, QTableWidgetItem("DATABASE ERROR"))
                        self._encoded_records.append((tid, epc))
                        self.tid_total = len(self._encoded_records)
                        self._refresh_counters()
                        self._pending_excel_index = None
                        self._latch_auto_fault(f"The tag was written, but TID/EPC could not be saved to the Work Order database: {exc}")
                        return
                    QMessageBox.critical(self, "Work Order Storage Error", f"The tag was encoded, but its result could not be saved to the local database:\n{exc}")
            if was_auto and self.worker is not None:
                self.worker.remember_tid(tid)
            self._encoded_records.append((tid, epc))
            self.tid_total = len(self._encoded_records)
            self._refresh_counters()
            if not was_auto and self._pending_excel_index is not None and self._pending_excel_index == self.excel_index:
                self.excel_index += 1
                if self.excel_index < len(self.excel_epcs):
                    self.epc_input.setText(self.excel_epcs[self.excel_index])
            self._pending_excel_index = None
            if was_auto:
                self._retry_context = None
            if was_auto:
                if inventory_pause_error:
                    self._latch_auto_fault(f"Encode succeeded, but triggered inventory could not pause: {inventory_pause_error}")
                    return
                if result.get("lock_success") is False:
                    self._latch_auto_fault(
                        f"EPC {epc} was written, but the reader did not confirm permanent EPC locking "
                        f"(reader code {result.get('lock_result', 'unknown')})."
                    )
                    return
                if self._auto_fault_latched:
                    self.statusBar().showMessage(f"Encode finished · fault remains latched · OK OUT {self.settings.gpo_ok_port} stays OFF; reset required")
                    return
                if self.worker is None or self.worker.client is None:
                    self._latch_auto_fault("EPC was written, but the reader disconnected before the resume pulse.", ensure_stop=False)
                else:
                    self._auto_resume_pending = True
                    self._resume_after_success()
            else:
                if result.get("lock_success") is True:
                    QMessageBox.information(
                        self, "Write and Lock Successful",
                        f"EPC written and the permanent lock command was confirmed.\nProfile: {result.get('lock_profile', 'EPC memory Permalock')}\nTID: {tid}\nEPC: {epc}\n\nClick Export to save the TID/EPC results.",
                    )
                elif result.get("lock_success") is False:
                    QMessageBox.warning(
                        self, "EPC Written; Lock Failed",
                        f"EPC was written and saved, but the reader did not confirm the permanent EPC lock.\n"
                        f"Reader result: {result.get('lock_result', 'unknown')}\nProfile: {result.get('lock_profile', 'EPC memory Permalock')}\nTID: {tid}\nEPC: {epc}",
                    )
                else:
                    if result.get("verified") is False:
                        QMessageBox.information(self, "EPC Write Acknowledged", f"The reader acknowledged the EPC write, but read-back verification was skipped. Confirm the EPC manually before production use.\nTID: {tid}\nEPC: {epc}\n\nClick Export to save the TID/EPC results.")
                    else:
                        QMessageBox.information(self, "Write and Verification Successful", f"EPC written and read back successfully.\nTID: {tid}\nEPC: {epc}\n\nClick Export to save the TID/EPC results.")
        else:
            self._pending_excel_index = None
            result_code = str(result.get("result", "unknown"))
            detail = str(result.get("detail", ""))
            if result_code == "EPC_VERIFY_MISMATCH":
                failure_message = (
                    f"EPC read-back did not match. Expected {result.get('expected_epc', '')}; "
                    f"read from tag {result.get('actual_epc', '')}."
                )
            elif result_code == "EPC_PARTIAL_WRITE":
                failure_message = detail or "The reader reported that fewer EPC words were written than requested."
            elif result_code in {"EPC_VERIFY_READ_FAILED", "EPC_VERIFY_START_FAILED"}:
                failure_message = f"EPC write could not be verified: {detail or result.get('detail', result_code)}"
            else:
                failure_message = self._describe_access_error(result_code)
                if result_code == "3":
                    attempts = int(result.get("write_attempts", 1))
                    failure_message += f" after {attempts} write attempt{'s' if attempts != 1 else ''}"
                    snapshot = self._active_encode_report
                    if snapshot and snapshot[3]:
                        failure_message += f" (reported tag RSSI {snapshot[3]} dBm)"
                    if detail:
                        failure_message += f"; retry error: {detail}"
            if was_auto:
                if inventory_pause_error:
                    self._latch_auto_fault(f"Encode failed and inventory could not pause: {inventory_pause_error}")
                    return
                if isinstance(row, int) and 0 <= row < self.table.rowCount():
                    if result_code.startswith("EPC_VERIFY"):
                        failed_status = "EPC VERIFY FAILED"
                    elif result_code == "EPC_PARTIAL_WRITE":
                        failed_status = "PARTIAL WRITE"
                    else:
                        failed_status = "WRITE FAILED"
                    self.table.setItem(row, 10, QTableWidgetItem(failed_status))
                    self._highlight_encode_row(row, QColor("#f4cccc"))
                self._remember_retry_context(
                    current_epc=str(result.get("old_epc", "")),
                    target_epc=str(result.get("epc", "")),
                    tid=str(result.get("tid", "")),
                    row=row if isinstance(row, int) else None,
                )
                self._latch_auto_fault(
                    f"EPC operation failed: {failure_message} (reader code {result_code}).",
                    retry=True,
                )
            else:
                if isinstance(row, int) and 0 <= row < self.table.rowCount():
                    failed_status = "EPC VERIFY FAILED" if result_code.startswith("EPC_VERIFY") else "WRITE FAILED"
                    self.table.setItem(row, 10, QTableWidgetItem(failed_status))
                QMessageBox.warning(self, "Write / Verification Failed", f"{failure_message}\n\nReader code: {result_code}")

    def on_tid_read(self, result: dict) -> None:
        row = result.get("row")
        if self._auto_encoding_in_progress:
            self._log_auto_event("TID_READ_CALLBACK", success=result.get("success"), result=result.get("result", ""), attempts=result.get("attempts", ""))
        if result.get("success"):
            if result.get("mode") == "verify" and self._auto_verify_only:
                self._write_timeout.stop()
                epc = str(result.get("epc", ""))
                tid = str(result.get("tid", ""))
                snapshot = self._active_encode_report
                rssi = snapshot[3] if snapshot else ""
                last_seen = snapshot[4] if snapshot else ""
                row = row if isinstance(row, int) and 0 <= row < self.table.rowCount() else self.rows.get(epc)
                if row is None:
                    row = self.table.rowCount()
                    self.table.insertRow(row)
                    values = [str(row + 1).zfill(5), epc, "VERIFIED", tid, "0", "", rssi, last_seen, self.settings.roll_id, "0", "VERIFIED", "", ""]
                    for col, value in enumerate(values):
                        self.table.setItem(row, col, QTableWidgetItem(value))
                    self.rows[epc] = row
                    self.read_total += 1
                else:
                    repetitions = self.table.item(row, 4)
                    repeat_count = int(repetitions.text()) + 1 if repetitions and repetitions.text().isdigit() else 1
                    self.table.setItem(row, 1, QTableWidgetItem(epc))
                    self.table.setItem(row, 2, QTableWidgetItem("VERIFIED"))
                    self.table.setItem(row, 3, QTableWidgetItem(tid))
                    self.table.setItem(row, 4, QTableWidgetItem(str(repeat_count)))
                    self.table.setItem(row, 6, QTableWidgetItem(rssi))
                    self.table.setItem(row, 7, QTableWidgetItem(last_seen))
                    self.table.setItem(row, 10, QTableWidgetItem("VERIFIED"))
                duration_ms = self._record_cycle_duration(row, outcome="VERIFIED")
                self.table.setItem(row, 12, QTableWidgetItem(f"{duration_ms / 1000:.3f} s"))
                self.tid_total = len({self.table.item(i, 3).text() for i in range(self.table.rowCount()) if self.table.item(i, 3) and self.table.item(i, 3).text()})
                self._refresh_counters()
                if self.worker is not None:
                    self.worker.remember_tid(tid)
                self._auto_encoding_in_progress = False
                self._retry_context = None
                self._highlight_encode_row(row, QColor("#d9ead3"))
                self._schedule_sensor_rearm_if_clear()
                self._auto_resume_pending = True
                self._resume_after_success()
                self.statusBar().showMessage(f"Verify successful · EPC {epc} · TID {tid} · {duration_ms / 1000:.3f} s", 7000)
                return
            if isinstance(row, int) and 0 <= row < self.table.rowCount():
                if self._auto_encoding_in_progress:
                    self.table.setItem(row, 10, QTableWidgetItem("TID READ · WRITING EPC"))
                    self._highlight_encode_row(row, QColor("#fff2a8"))
            if self._auto_encoding_in_progress:
                self.statusBar().showMessage("TID read successfully · writing EPC...")
            return
        self._write_timeout.stop()
        self.write_button.setEnabled(True)
        self._pending_excel_index = None
        if self._auto_encoding_in_progress:
            self._auto_encoding_in_progress = False
            if self.worker is not None and self.worker.client is not None:
                try:
                    self.worker.pause_inventory()
                    self._auto_inventory_enabled = False
                except Exception as exc:
                    self.statusBar().showMessage(f"Could not pause inventory after TID read failure: {exc}", 10000)
            if isinstance(row, int) and 0 <= row < self.table.rowCount():
                self.table.setItem(row, 10, QTableWidgetItem("TID READ FAILED"))
                self._highlight_encode_row(row, QColor("#f4cccc"))
            attempts = result.get("attempts")
            attempts_text = f" after {attempts} attempts" if attempts else ""
            snapshot = self._active_encode_report
            self._remember_retry_context(
                current_epc=snapshot[0] if snapshot else "",
                target_epc=(snapshot[0] if self._auto_verify_only and snapshot else (self.excel_epcs[0] if self.excel_epcs else "")),
                row=row if isinstance(row, int) else None,
            )
            self._latch_auto_fault(
                f"Could not read tag TID{attempts_text}: {self._describe_tid_error(result.get('result'))} (reader code {result.get('result', 'unknown')}).",
                retry=True,
            )
        else:
            QMessageBox.warning(self, "Could Not Read TID", f"{self._describe_tid_error(result.get('result'))}\n\nReader code: {result.get('result', 'unknown')}")

    def _update_encoded_row(self, row: int, old_epc: str, new_epc: str, tid: str) -> None:
        duplicate_row = self.rows.get(new_epc)
        if duplicate_row is not None and duplicate_row != row:
            self.table.removeRow(duplicate_row)
            if duplicate_row < row:
                row -= 1
            self.read_total = max(1, self.read_total - 1)
        self.table.setItem(row, 1, QTableWidgetItem(new_epc))
        self.table.setItem(row, 2, QTableWidgetItem("ENCODED"))
        self.table.setItem(row, 3, QTableWidgetItem(tid))
        self._excel_plan_epcs.discard(new_epc)
        self.rows.clear()
        for index in range(self.table.rowCount()):
            item = self.table.item(index, 1)
            if item:
                self.rows[item.text()] = index

    @staticmethod
    def _describe_access_error(code: Any) -> str:
        descriptions = {
            "1": "Tag memory overrun.",
            "2": "Tag memory is locked.",
            "3": "RF power is insufficient for writing.",
            "4": "Tag reported an error while executing the command.",
            "5": "Reader did not receive a response from the tag.",
            "6": "Reader reported an internal write error.",
            "7": "Access password is incorrect.",
        }
        return descriptions.get(str(code), "The write operation failed.")

    @staticmethod
    def _describe_tid_error(code: Any) -> str:
        descriptions = {
            "1": "Tag reported an error while reading TID.",
            "2": "Reader did not receive a response from the tag while reading TID.",
            "3": "Reader reported an internal error while reading TID.",
            "4": "Read exceeded the tag TID memory.",
            "5": "TID memory is locked.",
            "6": "Access password is incorrect while reading TID.",
        }
        return descriptions.get(str(code), "Could not read TID from the tag.")

    def _write_timed_out(self) -> None:
        self.write_button.setEnabled(True)
        self._pending_excel_index = None
        if self._auto_encoding_in_progress:
            self._log_auto_event("ENCODE_TIMEOUT", timeout_ms=self.settings.encode_timeout_ms, inventory_running=self._auto_inventory_enabled)
            pending = self.worker._encode_pending if self.worker is not None else None
            if pending and pending.get("old_epc"):
                self._remember_retry_context(
                    current_epc=str(pending.get("old_epc", "")),
                    target_epc=str(pending.get("new_epc", "")),
                    tid=str(pending.get("tid", "")),
                    row=pending.get("row") if isinstance(pending.get("row"), int) else None,
                )
            elif self._retry_context is None and self._active_encode_report and self.excel_epcs:
                self._remember_retry_context(
                    current_epc=self._active_encode_report[0], target_epc=self.excel_epcs[0],
                    row=self.rows.get(self.excel_epcs[0]),
                )
            self._latch_auto_fault(
                f"No tag read/write/verification response was received within {self.settings.encode_timeout_ms} ms.",
                retry=True,
            )
        else:
            QMessageBox.warning(self, "No Response", "The reader has not reported a write/verification result. Check that the tag is near the antenna and inventory it again before retrying.")

    def clear_data(self) -> None:
        answer = QMessageBox.question(
            self,
            "Clear Data",
            "Clear all current EPC rows and counters? The reader will continue inventorying.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.table.setRowCount(0)
        self.rows.clear()
        self._workorder_inventory_filter = bool(self.active_workorder)
        self._excel_plan_epcs.clear()
        self.read_total = 0
        self.tid_total = 0
        self.user_total = 0
        self.wrong_total = 0
        self.repeat_total = 0
        self.mix_total = 0
        self.qualified_total = 0
        self._refresh_counters()
        self.statusBar().showMessage("Data cleared · reader continues inventorying", 5000)

    def finish_session(self) -> None:
        self.stop_reading()
        self.export_csv()

    def closeEvent(self, event: Any) -> None:
        if self.worker is not None:
            self.stop_reading()
        event.accept()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = QApplication(sys.argv)
    app.setOrganizationName(ORG_NAME)
    app.setApplicationName(APP_NAME)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
