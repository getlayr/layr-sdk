"""SQLite chain tip, evidence outbox, and deferred review queue.

The store is optional. When ``Agent(chain_store=...)`` or ``LAYR_CHAIN_STORE``
is set, evidence records, undelivered events, and queued reviews survive
process restarts. The database file is created mode ``0600``.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from threading import Lock
from typing import List, Optional, Sequence

from layr.evidence import (
    GENESIS_HASH,
    EvidenceRecord,
    verify_evidence_chain,
)
from layr.exceptions import EvidenceError
from layr.schema import LayrEvent, event_from_dict
from layr.utils import utc_now_iso


@dataclass(frozen=True)
class ChainGap:
    """A hole the store detected while opening a chain."""

    reason: str
    expected_tip: str
    found_tip: str
    broken_index: int
    dropped_count: int
    quarantine_from: Optional[int]


@dataclass(frozen=True)
class ChainResume:
    """Where a new process should continue ``chain_id``."""

    tip: str
    next_index: int
    gap: Optional[ChainGap]


class MemoryOutbox:
    """In-process hold for evidence that has not been exported yet."""

    def __init__(self) -> None:
        self._events: dict[str, LayrEvent] = {}
        self._order: List[str] = []
        self._lock = Lock()

    def put(self, event: LayrEvent) -> None:
        digest = event.evidence_hash
        if not digest:
            raise EvidenceError("outbox events require evidence_hash")
        with self._lock:
            if digest in self._events:
                return
            self._events[digest] = event
            self._order.append(digest)

    def pending(self, limit: int) -> List[LayrEvent]:
        with self._lock:
            chosen = self._order[: max(0, limit)]
            return [self._events[digest] for digest in chosen if digest in self._events]

    def mark_sent(self, evidence_hashes: Sequence[str]) -> None:
        self.discard(evidence_hashes)

    def discard(self, evidence_hashes: Sequence[str]) -> None:
        with self._lock:
            for digest in evidence_hashes:
                self._events.pop(digest, None)
            if evidence_hashes:
                dropping = set(evidence_hashes)
                self._order = [digest for digest in self._order if digest not in dropping]

    def __len__(self) -> int:
        with self._lock:
            return len(self._order)


class ChainStore:
    """One SQLite file holding chain records, the export outbox, and reviews."""

    def __init__(self, path: str, chain_id: str) -> None:
        if not isinstance(path, str) or not path.strip():
            raise EvidenceError("chain_store path is required")
        if not isinstance(chain_id, str) or not chain_id.strip():
            raise EvidenceError("chain_id is required")
        self.path = path
        self.chain_id = chain_id
        self._lock = Lock()
        if path != ":memory:":
            directory = os.path.dirname(os.path.abspath(path))
            if directory and not os.path.isdir(directory):
                os.makedirs(directory, mode=0o700)
                os.chmod(directory, 0o700)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()
        if path != ":memory:" and os.path.exists(path):
            os.chmod(path, 0o600)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _migrate(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS chain_heads (
                chain_id TEXT PRIMARY KEY,
                tip TEXT NOT NULL,
                next_index INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chain_records (
                chain_id TEXT NOT NULL,
                idx INTEGER NOT NULL,
                timestamp TEXT NOT NULL,
                prev_hash TEXT NOT NULL,
                evidence_hash TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (chain_id, idx)
            );
            CREATE TABLE IF NOT EXISTS chain_quarantine (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chain_id TEXT NOT NULL,
                idx INTEGER NOT NULL,
                timestamp TEXT NOT NULL,
                prev_hash TEXT NOT NULL,
                evidence_hash TEXT NOT NULL,
                payload TEXT NOT NULL,
                reason TEXT NOT NULL,
                quarantined_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbox (
                evidence_hash TEXT PRIMARY KEY,
                chain_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                event_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS review_queue (
                review_id TEXT PRIMARY KEY,
                chain_id TEXT NOT NULL,
                queued_at TEXT NOT NULL,
                item_json TEXT NOT NULL
            );
            """
        )

    def inspect(self) -> ChainResume:
        """Read the saved head and report a gap when the file does not verify."""
        records = self.read_records()
        head = self._head()
        if not records:
            if head is None or (head[1] == 0 and head[0] == GENESIS_HASH):
                return ChainResume(GENESIS_HASH, 0, None)
            return ChainResume(
                GENESIS_HASH,
                0,
                ChainGap(
                    reason="store_truncated",
                    expected_tip=head[0],
                    found_tip=GENESIS_HASH,
                    broken_index=0,
                    dropped_count=head[1],
                    quarantine_from=None,
                ),
            )
        checked = verify_evidence_chain(records)
        if checked.ok:
            next_index = records[-1].index + 1
            if head is None or head[0] != checked.tip or head[1] != next_index:
                expected_tip = head[0] if head is not None else ""
                dropped = 0 if head is None else max(0, head[1] - next_index)
                return ChainResume(
                    checked.tip,
                    next_index,
                    ChainGap(
                        reason="tip_mismatch",
                        expected_tip=expected_tip,
                        found_tip=checked.tip,
                        broken_index=next_index,
                        dropped_count=dropped,
                        quarantine_from=None,
                    ),
                )
            return ChainResume(checked.tip, next_index, None)

        broken = checked.broken_index if checked.broken_index is not None else 0
        prefix = [record for record in records if record.index < broken]
        if prefix and not verify_evidence_chain(prefix).ok:
            prefix = []
        if prefix:
            found_tip = prefix[-1].evidence_hash
            next_index = prefix[-1].index + 1
            quarantine_from: Optional[int] = broken
        else:
            found_tip = GENESIS_HASH
            next_index = 0
            quarantine_from = 0
        return ChainResume(
            found_tip,
            next_index,
            ChainGap(
                reason="store_integrity",
                expected_tip=head[0] if head is not None else "",
                found_tip=found_tip,
                broken_index=broken,
                dropped_count=len(records) - len(prefix),
                quarantine_from=quarantine_from,
            ),
        )

    def read_records(self) -> List[EvidenceRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT idx, timestamp, prev_hash, evidence_hash, payload
                FROM chain_records
                WHERE chain_id = ?
                ORDER BY idx ASC
                """,
                (self.chain_id,),
            ).fetchall()
        records: List[EvidenceRecord] = []
        for row in rows:
            payload = json.loads(str(row["payload"]))
            if not isinstance(payload, dict):
                raise EvidenceError("stored evidence payload is not an object")
            records.append(
                EvidenceRecord(
                    index=int(row["idx"]),
                    timestamp=str(row["timestamp"]),
                    prev_hash=str(row["prev_hash"]),
                    evidence_hash=str(row["evidence_hash"]),
                    payload=payload,
                )
            )
        return records

    def append_evidence(self, record: EvidenceRecord, event: LayrEvent) -> None:
        """Commit one chain record and its outbox copy in a single transaction."""
        self._write_record(record, event, quarantine_from=None, quarantine_reason="")

    def commit_gap(
        self,
        record: EvidenceRecord,
        event: LayrEvent,
        *,
        quarantine_from: Optional[int],
        quarantine_reason: str,
    ) -> None:
        """Quarantine a broken tail, then commit the gap record that names it."""
        self._write_record(
            record,
            event,
            quarantine_from=quarantine_from,
            quarantine_reason=quarantine_reason,
        )

    def put(self, event: LayrEvent) -> None:
        digest = event.evidence_hash
        if not digest:
            raise EvidenceError("outbox events require evidence_hash")
        payload = _event_json(event)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO outbox (evidence_hash, chain_id, created_at, event_json)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(evidence_hash) DO NOTHING
                    """,
                    (digest, self.chain_id, event.timestamp or utc_now_iso(), payload),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def pending(self, limit: int) -> List[LayrEvent]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT event_json FROM outbox
                WHERE chain_id = ?
                ORDER BY created_at ASC, evidence_hash ASC
                LIMIT ?
                """,
                (self.chain_id, max(0, limit)),
            ).fetchall()
        events: List[LayrEvent] = []
        for row in rows:
            parsed = json.loads(str(row["event_json"]))
            if isinstance(parsed, dict):
                events.append(event_from_dict(parsed))
        return events

    def mark_sent(self, evidence_hashes: Sequence[str]) -> None:
        self.discard(evidence_hashes)

    def discard(self, evidence_hashes: Sequence[str]) -> None:
        if not evidence_hashes:
            return
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.executemany(
                    "DELETE FROM outbox WHERE evidence_hash = ? AND chain_id = ?",
                    [(digest, self.chain_id) for digest in evidence_hashes],
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def __len__(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM outbox WHERE chain_id = ?",
                (self.chain_id,),
            ).fetchone()
        if row is None:
            return 0
        return int(row["n"])

    def save_queued(self, review_id: str, queued_at: str, item_json: str) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO review_queue (review_id, chain_id, queued_at, item_json)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(review_id) DO UPDATE SET
                        queued_at = excluded.queued_at,
                        item_json = excluded.item_json
                    """,
                    (review_id, self.chain_id, queued_at, item_json),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def delete_queued(self, review_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM review_queue WHERE review_id = ? AND chain_id = ?",
                (review_id, self.chain_id),
            )

    def load_queued(self) -> List[str]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT item_json FROM review_queue
                WHERE chain_id = ?
                ORDER BY queued_at ASC, review_id ASC
                """,
                (self.chain_id,),
            ).fetchall()
        return [str(row["item_json"]) for row in rows]

    def _head(self) -> Optional[tuple[str, int]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT tip, next_index FROM chain_heads WHERE chain_id = ?",
                (self.chain_id,),
            ).fetchone()
        if row is None:
            return None
        return str(row["tip"]), int(row["next_index"])

    def _write_record(
        self,
        record: EvidenceRecord,
        event: LayrEvent,
        *,
        quarantine_from: Optional[int],
        quarantine_reason: str,
    ) -> None:
        payload = json.dumps(
            record.payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        event_json = _event_json(event)
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if quarantine_from is not None:
                    rows = self._conn.execute(
                        """
                        SELECT idx, timestamp, prev_hash, evidence_hash, payload
                        FROM chain_records
                        WHERE chain_id = ? AND idx >= ?
                        ORDER BY idx ASC
                        """,
                        (self.chain_id, quarantine_from),
                    ).fetchall()
                    for row in rows:
                        self._conn.execute(
                            """
                            INSERT INTO chain_quarantine (
                                chain_id, idx, timestamp, prev_hash, evidence_hash,
                                payload, reason, quarantined_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                self.chain_id,
                                int(row["idx"]),
                                str(row["timestamp"]),
                                str(row["prev_hash"]),
                                str(row["evidence_hash"]),
                                str(row["payload"]),
                                quarantine_reason,
                                now,
                            ),
                        )
                    self._conn.execute(
                        "DELETE FROM chain_records WHERE chain_id = ? AND idx >= ?",
                        (self.chain_id, quarantine_from),
                    )
                self._conn.execute(
                    """
                    INSERT INTO chain_records (
                        chain_id, idx, timestamp, prev_hash, evidence_hash, payload
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self.chain_id,
                        record.index,
                        record.timestamp,
                        record.prev_hash,
                        record.evidence_hash,
                        payload,
                    ),
                )
                self._conn.execute(
                    """
                    INSERT INTO chain_heads (chain_id, tip, next_index, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(chain_id) DO UPDATE SET
                        tip = excluded.tip,
                        next_index = excluded.next_index,
                        updated_at = excluded.updated_at
                    """,
                    (self.chain_id, record.evidence_hash, record.index + 1, record.timestamp),
                )
                self._conn.execute(
                    """
                    INSERT INTO outbox (evidence_hash, chain_id, created_at, event_json)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(evidence_hash) DO NOTHING
                    """,
                    (record.evidence_hash, self.chain_id, record.timestamp, event_json),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise


def _event_json(event: LayrEvent) -> str:
    return json.dumps(event.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
