#!/usr/bin/env python3
"""Low-frequency, resumable Blackcat public-page collector.

Collection is deliberately separate from analysis: every discovered public
complaint is stored first, without business filtering.  The browser performs
the site's normal signed "load more" action; this module never calls or
reconstructs Blackcat's internal signed API directly.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import logging
import re
import shutil
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote, urlparse

from playwright.async_api import Browser, BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, async_playwright

ROOT = Path(__file__).resolve().parents[1]
USER_MESSAGE_URL = "https://tousu.sina.com.cn/user/message"
PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)")
ORDER_RE = re.compile(r"(?<![A-Za-z0-9])(?:订单(?:号|编号)?|order\s*(?:id|no)?)\s*[:：#]?\s*[A-Za-z0-9-]{8,}(?![A-Za-z0-9])", re.I)
SERIAL_RE = re.compile(r"(?<![A-Za-z0-9])(?:序列号|serial(?:\s*number)?|sn|imei)\s*[:：#]?\s*[A-Za-z0-9-]{8,}(?![A-Za-z0-9])", re.I)
MODELS = (
    ("iPhone 16 Pro Max", ("iphone 16 pro max", "iphone16 pro max", "苹果16 pro max", "苹果16promax")),
    ("iPhone 16 Pro", ("iphone 16 pro", "iphone16 pro", "苹果16 pro", "苹果16pro")),
    ("iPhone 16 Plus", ("iphone 16 plus", "iphone16 plus", "苹果16 plus", "苹果16plus")),
    ("iPhone 16", ("iphone 16", "iphone16", "苹果16")),
)


def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def resolve_path(value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (ROOT / path).resolve()


def load_config(path: str) -> dict[str, Any]:
    with Path(path).resolve().open("r", encoding="utf-8") as fh:
        config = json.load(fh)
    required = ("keywords", "storage_state_path", "database_path", "output_dir")
    missing = [key for key in required if not config.get(key)]
    if missing:
        raise ValueError(f"配置缺少字段: {', '.join(missing)}")
    config["database_path"] = str(resolve_path(config["database_path"]))
    config["output_dir"] = str(resolve_path(config["output_dir"]))
    config["storage_state_path"] = str(Path(config["storage_state_path"]).expanduser())
    config.setdefault("base_url", "https://tousu.sina.com.cn")
    config.setdefault("min_interval_seconds", 8)
    config.setdefault("timeout_seconds", 30)
    config.setdefault("max_attempts", 3)
    config.setdefault("circuit_breaker_consecutive_failures", 5)
    config.setdefault("batch_detail_limit", 100)
    config.setdefault("stagnant_search_limit", 2)
    config.setdefault("headless", False)
    return config


def load_auth_profiles(manifest_path: str, requested_names: list[str], base_config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Load only named authentication snapshot paths from the profile manifest.

    The manifest intentionally contains paths and operational metadata only;
    cookies, tokens and account identifiers never enter the project database or
    log output.
    """
    path = Path(manifest_path).resolve()
    with path.open("r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    profiles = {item.get("name"): item for item in manifest.get("profiles", [])}
    selected: dict[str, dict[str, Any]] = {}
    for name in requested_names:
        profile = profiles.get(name)
        if not profile:
            raise ValueError(f"authentication profile not found: {name}")
        state_path = Path(str(profile.get("storage_state_path", ""))).expanduser()
        if not state_path.is_file():
            raise CollectionBlocked(f"storage_state_missing:{name}")
        worker_config = dict(base_config)
        worker_config["storage_state_path"] = str(state_path)
        worker_config["auth_profile_name"] = name
        selected[name] = worker_config
    return selected


def configure_logging(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(output_dir / "collector.log", encoding="utf-8"), logging.StreamHandler()],
        force=True,
    )


def redact(text: str) -> str:
    text = PHONE_RE.sub("[手机号已脱敏]", text)
    text = ORDER_RE.sub("[订单号已脱敏]", text)
    return SERIAL_RE.sub("[设备标识已脱敏]", text)


def complaint_id_from_url(url: str) -> str | None:
    match = re.search(r"/complaint/view/(\d+)", url)
    return match.group(1) if match else None


def candidate_links_from_hrefs(hrefs: Iterable[str]) -> list[tuple[str, str]]:
    seen: set[str] = set()
    result: list[tuple[str, str]] = []
    for href in hrefs:
        complaint_id = complaint_id_from_url(href)
        if complaint_id and complaint_id not in seen:
            seen.add(complaint_id)
            result.append((complaint_id, href))
    return result


def detect_model(text: str) -> str:
    lowered = text.lower()
    for model, variants in MODELS:
        if any(variant in lowered for variant in variants):
            return model
    return "未识别"


def extract_date(text: str) -> str:
    match = re.search(r"(20\d{2})[年./-](\d{1,2})[月./-](\d{1,2})", text)
    if not match:
        return ""
    try:
        return dt.date(*(int(part) for part in match.groups())).isoformat()
    except ValueError:
        return ""


def parse_detail_text(complaint_id: str, url: str, title: str, text: str) -> dict[str, str]:
    """Return page facts with privacy redaction, without business classification."""
    body = text.strip()
    return {
        "complaint_id": complaint_id,
        "url": url,
        "complaint_date": extract_date(body),
        "model": detect_model(f"{title}\n{body}"),
        "title": redact(re.sub(r"\s+", " ", title).strip()),
        "body": redact(body),
        "target": "",
        "demand": "",
        "public_status": "",
        "enterprise_reply": "",
    }


class CollectionBlocked(RuntimeError):
    pass


class StateStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS runs (
              run_id INTEGER PRIMARY KEY, command TEXT NOT NULL, started_at TEXT NOT NULL,
              ended_at TEXT, status TEXT NOT NULL, config_json TEXT NOT NULL, note TEXT
            );
            CREATE TABLE IF NOT EXISTS complaints (
              complaint_id TEXT PRIMARY KEY, url TEXT NOT NULL, complaint_date TEXT, model TEXT,
              title TEXT, body TEXT, target TEXT, demand TEXT, public_status TEXT, enterprise_reply TEXT,
              classification TEXT, exclusion_reason TEXT, collected_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS query_hits (
              keyword TEXT NOT NULL, complaint_id TEXT NOT NULL, discovered_at TEXT NOT NULL,
              PRIMARY KEY(keyword, complaint_id)
            );
            CREATE TABLE IF NOT EXISTS tasks (
              complaint_id TEXT PRIMARY KEY, url TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
              last_error_type TEXT, last_error_detail TEXT, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
              event_id INTEGER PRIMARY KEY, run_id INTEGER, complaint_id TEXT, event_type TEXT NOT NULL,
              detail TEXT, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS query_progress (
              keyword TEXT PRIMARY KEY, confirmed_page INTEGER NOT NULL DEFAULT 0,
              discovered_count INTEGER NOT NULL DEFAULT 0, stagnant_pages INTEGER NOT NULL DEFAULT 0,
              status TEXT NOT NULL DEFAULT 'pending', last_error TEXT, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS search_tab_checkpoints (
              keyword TEXT PRIMARY KEY, confirmed_page INTEGER NOT NULL,
              tab_url TEXT NOT NULL, visible_detail_count INTEGER,
              last_visible_complaint_id TEXT, checkpoint_source TEXT NOT NULL,
              checkpointed_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS query_assignments (
              assignment_id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL,
              keyword TEXT NOT NULL, profile_name TEXT NOT NULL,
              status TEXT NOT NULL, assigned_at TEXT NOT NULL,
              started_at TEXT, ended_at TEXT, discovered_new_count INTEGER NOT NULL DEFAULT 0,
              last_error TEXT
            );
            CREATE TABLE IF NOT EXISTS raw_details (
              complaint_id TEXT PRIMARY KEY, run_id INTEGER NOT NULL,
              collected_at TEXT NOT NULL, payload_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS detail_batches (
              batch_id INTEGER PRIMARY KEY, batch_number INTEGER NOT NULL UNIQUE,
              profile_name TEXT NOT NULL, run_id INTEGER NOT NULL UNIQUE,
              status TEXT NOT NULL, request_interval_seconds REAL NOT NULL,
              assigned_at TEXT NOT NULL, started_at TEXT, ended_at TEXT,
              captured_count INTEGER NOT NULL DEFAULT 0,
              permanent_failed_count INTEGER NOT NULL DEFAULT 0,
              note TEXT
            );
            CREATE TABLE IF NOT EXISTS detail_batch_tasks (
              batch_id INTEGER NOT NULL, complaint_id TEXT NOT NULL,
              status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
              last_error_type TEXT, last_error_detail TEXT, updated_at TEXT NOT NULL,
              PRIMARY KEY(batch_id, complaint_id)
            );
            CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, updated_at);
            CREATE INDEX IF NOT EXISTS idx_raw_details_run ON raw_details(run_id, complaint_id);
            CREATE INDEX IF NOT EXISTS idx_detail_batches_profile ON detail_batches(profile_name,status,batch_number);
            CREATE INDEX IF NOT EXISTS idx_detail_batch_tasks_status ON detail_batch_tasks(batch_id,status,updated_at);
            CREATE INDEX IF NOT EXISTS idx_query_assignments_profile ON query_assignments(run_id,profile_name,status,assignment_id);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_query_assignments_active_keyword
              ON query_assignments(keyword) WHERE status IN ('assigned','running');
            """
        )
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(complaints)")}
        if "collected_at" not in columns:
            self.conn.execute("ALTER TABLE complaints ADD COLUMN collected_at TEXT")
        # Preserve prior analysis labels as history, but make old real records collection-complete.
        self.conn.execute("UPDATE tasks SET status='captured', updated_at=? WHERE status IN ('accepted','excluded')", (utcnow(),))
        self.conn.execute("UPDATE complaints SET collected_at=updated_at WHERE collected_at IS NULL AND classification IS NOT NULL")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def start_run(self, command: str, config: dict[str, Any]) -> int:
        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO runs(command,started_at,status,config_json) VALUES(?,?,?,?)",
                (command, utcnow(), "running", json.dumps(config, ensure_ascii=False)),
            )
        return int(cursor.lastrowid)

    def end_run(self, run_id: int, status: str, note: str = "") -> None:
        with self.conn:
            self.conn.execute("UPDATE runs SET ended_at=?,status=?,note=? WHERE run_id=?", (utcnow(), status, note[:1000], run_id))

    def event(self, run_id: int | None, event_type: str, detail: str = "", complaint_id: str | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO events(run_id,complaint_id,event_type,detail,created_at) VALUES(?,?,?,?,?)",
                (run_id, complaint_id, event_type, detail[:1000], utcnow()),
            )

    def recover_stale_fetching(self) -> int:
        with self.conn:
            cursor = self.conn.execute("UPDATE tasks SET status='retryable_failed',updated_at=? WHERE status='fetching'", (utcnow(),))
        return cursor.rowcount

    def recover_open_detail_batches(self) -> int:
        """Return unfinished dual-worker assignments to the general retry queue.

        A batch assignment is an audit record rather than a lock forever.  On a
        new dual run, unfinished work is marked requeued before a fresh atomic
        allocation.  Captured and permanent failures are deliberately left as
        they are.
        """
        now = utcnow()
        with self.conn:
            batch_rows = self.conn.execute(
                "SELECT batch_id,run_id FROM detail_batches WHERE status IN ('assigned','running','blocked','interrupted')"
            ).fetchall()
            if not batch_rows:
                return 0
            batch_ids = [int(row["batch_id"]) for row in batch_rows]
            placeholders = ",".join("?" for _ in batch_ids)
            complaint_rows = self.conn.execute(
                f"SELECT complaint_id FROM detail_batch_tasks WHERE batch_id IN ({placeholders}) AND status IN ('assigned','fetching','retryable_failed')",
                tuple(batch_ids),
            ).fetchall()
            complaint_ids = [row["complaint_id"] for row in complaint_rows]
            self.conn.execute(
                f"UPDATE detail_batch_tasks SET status='requeued',updated_at=? WHERE batch_id IN ({placeholders}) AND status IN ('assigned','fetching','retryable_failed')",
                (now, *batch_ids),
            )
            if complaint_ids:
                task_placeholders = ",".join("?" for _ in complaint_ids)
                self.conn.execute(
                    f"UPDATE tasks SET status='retryable_failed',updated_at=? WHERE complaint_id IN ({task_placeholders}) AND status IN ('assigned','fetching','retryable_failed','blocked')",
                    (now, *complaint_ids),
                )
            self.conn.execute(
                f"UPDATE detail_batches SET status='interrupted',ended_at=?,note='recovered_before_new_dual_run' WHERE batch_id IN ({placeholders})",
                (now, *batch_ids),
            )
            self.conn.execute(
                f"UPDATE runs SET ended_at=?,status='interrupted',note='recovered_before_new_dual_run' WHERE run_id IN ({','.join('?' for _ in batch_rows)}) AND status='running'",
                (now, *(int(row["run_id"]) for row in batch_rows)),
            )
        return len(complaint_ids)

    def allocate_detail_batches(
        self,
        profile_names: list[str],
        batch_size: int,
        request_interval_seconds: float,
        config: dict[str, Any],
    ) -> list[sqlite3.Row]:
        """Atomically preallocate all current runnable URLs in alternating batches."""
        if len(profile_names) != 2 or len(set(profile_names)) != 2:
            raise ValueError("dual collection requires exactly two distinct profiles")
        allocated: list[int] = []
        now = utcnow()
        safe_config = {key: value for key, value in config.items() if key != "storage_state_path"}
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            next_number = int(self.conn.execute("SELECT COALESCE(MAX(batch_number),0)+1 FROM detail_batches").fetchone()[0])
            while True:
                rows = self.conn.execute(
                    """
                    SELECT t.complaint_id,t.url FROM tasks t
                    WHERE t.status IN ('queued','retryable_failed')
                      AND NOT EXISTS (
                        SELECT 1 FROM detail_batch_tasks dbt
                        WHERE dbt.complaint_id=t.complaint_id
                          AND dbt.status IN ('assigned','fetching','retryable_failed')
                      )
                    ORDER BY t.updated_at,t.complaint_id LIMIT ?
                    """,
                    (batch_size,),
                ).fetchall()
                if not rows:
                    break
                profile_name = profile_names[(next_number - 1) % 2]
                run_cursor = self.conn.execute(
                    "INSERT INTO runs(command,started_at,status,config_json,note) VALUES(?,?,?,?,?)",
                    ("dual-existing", now, "running", json.dumps(safe_config, ensure_ascii=False), f"batch_number={next_number};profile={profile_name}"),
                )
                run_id = int(run_cursor.lastrowid)
                batch_cursor = self.conn.execute(
                    """INSERT INTO detail_batches(batch_number,profile_name,run_id,status,request_interval_seconds,assigned_at)
                       VALUES(?,?,?,?,?,?)""",
                    (next_number, profile_name, run_id, "assigned", request_interval_seconds, now),
                )
                batch_id = int(batch_cursor.lastrowid)
                for row in rows:
                    complaint_id = row["complaint_id"]
                    self.conn.execute(
                        "UPDATE tasks SET status='assigned',last_error_type=NULL,last_error_detail=NULL,updated_at=? WHERE complaint_id=?",
                        (now, complaint_id),
                    )
                    self.conn.execute(
                        "INSERT INTO detail_batch_tasks(batch_id,complaint_id,status,updated_at) VALUES(?,?,?,?)",
                        (batch_id, complaint_id, "assigned", now),
                    )
                allocated.append(batch_id)
                next_number += 1
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return self.detail_batches_by_ids(allocated)

    def detail_batches_by_ids(self, batch_ids: list[int]) -> list[sqlite3.Row]:
        if not batch_ids:
            return []
        placeholders = ",".join("?" for _ in batch_ids)
        return self.conn.execute(
            f"SELECT * FROM detail_batches WHERE batch_id IN ({placeholders}) ORDER BY batch_number",
            tuple(batch_ids),
        ).fetchall()

    def detail_batches_for_profile(self, profile_name: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM detail_batches WHERE profile_name=? AND status='assigned' ORDER BY batch_number",
            (profile_name,),
        ).fetchall()

    def begin_detail_batch(self, batch_id: int) -> sqlite3.Row:
        now = utcnow()
        with self.conn:
            self.conn.execute(
                "UPDATE detail_batches SET status='running',started_at=COALESCE(started_at,?) WHERE batch_id=? AND status='assigned'",
                (now, batch_id),
            )
        row = self.conn.execute("SELECT * FROM detail_batches WHERE batch_id=?", (batch_id,)).fetchone()
        if row is None or row["status"] != "running":
            raise RuntimeError("detail_batch_not_runnable")
        return row

    def claim_detail_batch_task(self, batch_id: int) -> sqlite3.Row | None:
        """Claim one task from a worker's own batch under an immediate transaction."""
        now = utcnow()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                """SELECT t.complaint_id,t.url,dbt.attempts FROM detail_batch_tasks dbt
                   JOIN tasks t ON t.complaint_id=dbt.complaint_id
                   WHERE dbt.batch_id=? AND dbt.status IN ('assigned','retryable_failed')
                   ORDER BY dbt.updated_at,dbt.complaint_id LIMIT 1""",
                (batch_id,),
            ).fetchone()
            if row is not None:
                self.conn.execute(
                    "UPDATE detail_batch_tasks SET status='fetching',attempts=attempts+1,updated_at=? WHERE batch_id=? AND complaint_id=?",
                    (now, batch_id, row["complaint_id"]),
                )
                self.conn.execute(
                    "UPDATE tasks SET status='fetching',attempts=attempts+1,updated_at=? WHERE complaint_id=?",
                    (now, row["complaint_id"]),
                )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return row

    def finish_detail_batch(self, batch_id: int, status: str, note: str = "") -> sqlite3.Row:
        now = utcnow()
        with self.conn:
            counts = self.conn.execute(
                "SELECT status,COUNT(*) AS n FROM detail_batch_tasks WHERE batch_id=? GROUP BY status", (batch_id,)
            ).fetchall()
            by_status = {row["status"]: int(row["n"]) for row in counts}
            row = self.conn.execute("SELECT run_id FROM detail_batches WHERE batch_id=?", (batch_id,)).fetchone()
            if row is None:
                raise RuntimeError("detail_batch_missing")
            self.conn.execute(
                """UPDATE detail_batches SET status=?,ended_at=?,captured_count=?,permanent_failed_count=?,note=? WHERE batch_id=?""",
                (status, now, by_status.get("captured", 0), by_status.get("permanent_failed", 0), note[:1000], batch_id),
            )
            self.conn.execute(
                "UPDATE runs SET ended_at=?,status=?,note=? WHERE run_id=?",
                (now, status, note[:1000], int(row["run_id"])),
            )
        return self.conn.execute("SELECT * FROM detail_batches WHERE batch_id=?", (batch_id,)).fetchone()

    def fail_detail_batch_task(
        self, batch_id: int, complaint_id: str, error_type: str, detail: str, max_attempts: int, blocked: bool = False
    ) -> str:
        row = self.conn.execute(
            "SELECT attempts FROM detail_batch_tasks WHERE batch_id=? AND complaint_id=?", (batch_id, complaint_id)
        ).fetchone()
        attempts = int(row["attempts"]) if row else max_attempts
        status = "blocked" if blocked else ("permanent_failed" if attempts >= max_attempts else "retryable_failed")
        now = utcnow()
        with self.conn:
            self.conn.execute(
                """UPDATE detail_batch_tasks SET status=?,last_error_type=?,last_error_detail=?,updated_at=?
                   WHERE batch_id=? AND complaint_id=?""",
                (status, error_type, detail[:1000], now, batch_id, complaint_id),
            )
            self.conn.execute(
                "UPDATE tasks SET status=?,last_error_type=?,last_error_detail=?,updated_at=? WHERE complaint_id=?",
                (status, error_type, detail[:1000], now, complaint_id),
            )
        return status

    def mark_detail_batch_blocked(self, batch_id: int, note: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE detail_batches SET status='blocked',note=? WHERE batch_id=?", (note[:1000], batch_id))

    def detail_batch_for_run(self, run_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM detail_batches WHERE run_id=?", (run_id,)).fetchone()

    def add_candidate(self, run_id: int, keyword: str, complaint_id: str, url: str) -> bool:
        now = utcnow()
        with self.conn:
            inserted = self.conn.execute(
                "INSERT OR IGNORE INTO complaints(complaint_id,url,created_at,updated_at) VALUES(?,?,?,?)",
                (complaint_id, url, now, now),
            )
            self.conn.execute("INSERT OR IGNORE INTO query_hits(keyword,complaint_id,discovered_at) VALUES(?,?,?)", (keyword, complaint_id, now))
            self.conn.execute("INSERT OR IGNORE INTO tasks(complaint_id,url,status,updated_at) VALUES(?,?,?,?)", (complaint_id, url, "queued", now))
            if inserted.rowcount:
                self.conn.execute("INSERT INTO events(run_id,complaint_id,event_type,detail,created_at) VALUES(?,?,?,?,?)", (run_id, complaint_id, "candidate_discovered", keyword, now))
        return bool(inserted.rowcount)

    def progress(self, keyword: str) -> sqlite3.Row:
        now = utcnow()
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO query_progress(keyword,updated_at) VALUES(?,?)", (keyword, now))
        return self.conn.execute("SELECT * FROM query_progress WHERE keyword=?", (keyword,)).fetchone()

    def update_progress(self, keyword: str, page: int, new_count: int, complete: bool = False, error: str = "") -> sqlite3.Row:
        current = self.progress(keyword)
        stagnant = current["stagnant_pages"] + 1 if new_count == 0 else 0
        status = "complete" if complete else "running"
        with self.conn:
            self.conn.execute(
                "UPDATE query_progress SET confirmed_page=?,discovered_count=discovered_count+?,stagnant_pages=?,status=?,last_error=?,updated_at=? WHERE keyword=?",
                (page, new_count, stagnant, status, error[:1000] or None, utcnow(), keyword),
            )
        return self.progress(keyword)

    def checkpoint_search_tab(
        self,
        run_id: int | None,
        keyword: str,
        confirmed_page: int,
        tab_url: str,
        visible_detail_count: int | None,
        last_visible_complaint_id: str | None,
        source: str = "live_page",
    ) -> None:
        """Persist the last confirmed normal search tab for the next batch.

        Blackcat's signed load-more flow cannot safely jump directly to a page.
        The checkpoint therefore records the UI position for validation while a
        restart replays the visible UI from search page one.  Complaint/task
        uniqueness remains the guard that prevents re-collection during replay.
        """
        now = utcnow()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO search_tab_checkpoints(
                  keyword,confirmed_page,tab_url,visible_detail_count,
                  last_visible_complaint_id,checkpoint_source,checkpointed_at
                ) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(keyword) DO UPDATE SET
                  confirmed_page=excluded.confirmed_page,
                  tab_url=excluded.tab_url,
                  visible_detail_count=excluded.visible_detail_count,
                  last_visible_complaint_id=excluded.last_visible_complaint_id,
                  checkpoint_source=excluded.checkpoint_source,
                  checkpointed_at=excluded.checkpointed_at
                """,
                (
                    keyword,
                    confirmed_page,
                    tab_url,
                    visible_detail_count,
                    last_visible_complaint_id,
                    source,
                    now,
                ),
            )
            self.conn.execute(
                "INSERT INTO events(run_id,event_type,detail,created_at) VALUES(?,?,?,?)",
                (run_id, "search_tab_checkpoint", f"{keyword}:page={confirmed_page};source={source}", now),
            )

    def search_checkpoint(self, keyword: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM search_tab_checkpoints WHERE keyword=?", (keyword,)
        ).fetchone()

    def seed_search_checkpoint(self, run_id: int | None, keyword: str, search_url: str) -> None:
        """Backfill a checkpoint from durable progress created before this schema."""
        if self.search_checkpoint(keyword) is not None:
            return
        progress = self.progress(keyword)
        if int(progress["confirmed_page"]) > 0:
            self.checkpoint_search_tab(
                run_id,
                keyword,
                int(progress["confirmed_page"]),
                search_url,
                None,
                None,
                source="progress_backfill",
            )

    def mark_progress_blocked(self, keyword: str, error: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE query_progress SET status='blocked',last_error=?,updated_at=? WHERE keyword=?", (error[:1000], utcnow(), keyword))

    def mark_progress_complete_without_regression(self, keyword: str, note: str) -> None:
        """Finish a query whose current UI ends before an older checkpoint.

        Search results may shrink while a run is paused.  Preserve the highest
        historical confirmed page instead of moving it backwards, while making
        the query terminal so a future batch does not replay it again.
        """
        with self.conn:
            self.conn.execute(
                "UPDATE query_progress SET status='complete',last_error=?,updated_at=? WHERE keyword=?",
                (note[:1000], utcnow(), keyword),
            )

    def reset_progress(self, keyword: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE query_progress SET confirmed_page=0,discovered_count=0,stagnant_pages=0,status='pending',last_error=NULL,updated_at=? WHERE keyword=?",
                (utcnow(), keyword),
            )

    def pending_keywords(self, configured: Iterable[str]) -> list[str]:
        result = []
        for keyword in configured:
            if self.progress(keyword)["status"] != "complete":
                result.append(keyword)
        return result

    def recover_open_query_assignments(self) -> int:
        """Release stale keyword ownership while preserving page checkpoints."""
        now = utcnow()
        with self.conn:
            rows = self.conn.execute(
                "SELECT assignment_id,keyword FROM query_assignments WHERE status IN ('assigned','running')"
            ).fetchall()
            self.conn.execute(
                "UPDATE query_assignments SET status='interrupted',ended_at=?,last_error='recovered_before_new_dual_discovery' WHERE status IN ('assigned','running')",
                (now,),
            )
            self.conn.execute(
                "UPDATE query_progress SET status='pending',updated_at=? WHERE status='running'",
                (now,),
            )
            self.conn.execute(
                """UPDATE runs SET status='interrupted',ended_at=?,note='recovered_before_new_dual_discovery'
                   WHERE status='running' AND command IN ('discover','resume','continuous','dual-discover')""",
                (now,),
            )
        return len(rows)

    def claim_query_assignment(
        self, run_id: int, profile_name: str, configured_keywords: list[str]
    ) -> sqlite3.Row | None:
        """Atomically give one unfinished keyword to exactly one worker."""
        now = utcnow()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for keyword in configured_keywords:
                self.conn.execute(
                    "INSERT OR IGNORE INTO query_progress(keyword,updated_at) VALUES(?,?)", (keyword, now)
                )
            active = {
                row[0]
                for row in self.conn.execute(
                    "SELECT keyword FROM query_assignments WHERE status IN ('assigned','running')"
                )
            }
            selected: str | None = None
            for keyword in configured_keywords:
                progress = self.conn.execute(
                    "SELECT status FROM query_progress WHERE keyword=?", (keyword,)
                ).fetchone()
                if progress and progress["status"] != "complete" and keyword not in active:
                    selected = keyword
                    break
            if selected is None:
                self.conn.commit()
                return None
            cursor = self.conn.execute(
                """INSERT INTO query_assignments(run_id,keyword,profile_name,status,assigned_at,started_at)
                   VALUES(?,?,?,?,?,?)""",
                (run_id, selected, profile_name, "running", now, now),
            )
            self.conn.execute(
                "UPDATE query_progress SET status='running',last_error=NULL,updated_at=? WHERE keyword=?",
                (now, selected),
            )
            assignment_id = int(cursor.lastrowid)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return self.conn.execute(
            "SELECT * FROM query_assignments WHERE assignment_id=?", (assignment_id,)
        ).fetchone()

    def finish_query_assignment(
        self, assignment_id: int, status: str, discovered_new_count: int, error: str = ""
    ) -> sqlite3.Row:
        now = utcnow()
        with self.conn:
            row = self.conn.execute(
                "SELECT keyword FROM query_assignments WHERE assignment_id=?", (assignment_id,)
            ).fetchone()
            if row is None:
                raise RuntimeError("query_assignment_missing")
            self.conn.execute(
                """UPDATE query_assignments SET status=?,ended_at=?,discovered_new_count=?,last_error=?
                   WHERE assignment_id=?""",
                (status, now, discovered_new_count, error[:1000] or None, assignment_id),
            )
            if status == "completed":
                self.conn.execute(
                    "UPDATE query_progress SET status='complete',last_error=NULL,updated_at=? WHERE keyword=?",
                    (now, row["keyword"]),
                )
            elif status == "blocked":
                self.conn.execute(
                    "UPDATE query_progress SET status='blocked',last_error=?,updated_at=? WHERE keyword=?",
                    (error[:1000], now, row["keyword"]),
                )
            else:
                self.conn.execute(
                    "UPDATE query_progress SET status='pending',last_error=?,updated_at=? WHERE keyword=? AND status!='complete'",
                    (error[:1000] or None, now, row["keyword"]),
                )
        return self.conn.execute(
            "SELECT * FROM query_assignments WHERE assignment_id=?", (assignment_id,)
        ).fetchone()

    def url_rows(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT c.complaint_id,c.url,c.created_at AS first_discovered_at,
                      GROUP_CONCAT(q.keyword, ' | ') AS matched_terms
               FROM complaints c LEFT JOIN query_hits q ON q.complaint_id=c.complaint_id
               GROUP BY c.complaint_id ORDER BY c.created_at,c.complaint_id"""
        ).fetchall()

    def new_url_count_for_run(self, run_id: int) -> int:
        return int(
            self.conn.execute(
                "SELECT COUNT(DISTINCT complaint_id) FROM events WHERE run_id=? AND event_type='candidate_discovered'",
                (run_id,),
            ).fetchone()[0]
        )

    def claim_tasks(self, limit: int) -> list[sqlite3.Row]:
        with self.conn:
            rows = self.conn.execute(
                "SELECT * FROM tasks WHERE status IN ('queued','retryable_failed') ORDER BY updated_at LIMIT ?", (limit,)
            ).fetchall()
            for row in rows:
                self.conn.execute("UPDATE tasks SET status='fetching',attempts=attempts+1,updated_at=? WHERE complaint_id=?", (utcnow(), row["complaint_id"]))
        return rows

    def store_record(self, run_id: int, record: dict[str, str]) -> None:
        now = utcnow()
        fields = ("complaint_date", "model", "title", "body", "target", "demand", "public_status", "enterprise_reply")
        with self.conn:
            self.conn.execute(
                f"UPDATE complaints SET {', '.join(f'{field}=?' for field in fields)},collected_at=?,updated_at=? WHERE complaint_id=?",
                tuple(record.get(field, "") for field in fields) + (now, now, record["complaint_id"]),
            )
            self.conn.execute("UPDATE tasks SET status='captured',last_error_type=NULL,last_error_detail=NULL,updated_at=? WHERE complaint_id=?", (now, record["complaint_id"]))
            self.conn.execute("INSERT INTO events(run_id,complaint_id,event_type,detail,created_at) VALUES(?,?,?,?,?)", (run_id, record["complaint_id"], "captured", "public_detail_saved", now))

    def store_raw_detail(
        self,
        run_id: int,
        complaint_id: str,
        url: str,
        title: str,
        page_text: str,
        public_status: str,
        enterprise_reply: str,
        batch_id: int | None = None,
    ) -> None:
        """Persist only redacted page facts; no analytical field extraction."""
        now = utcnow()
        matched_terms = [row[0] for row in self.conn.execute("SELECT keyword FROM query_hits WHERE complaint_id=? ORDER BY keyword", (complaint_id,))]
        payload = {
            "record_version": 1,
            "complaint_id": complaint_id,
            "source_url": url,
            "matched_terms": matched_terms,
            "collected_at": now,
            "title": redact(re.sub(r"\s+", " ", title).strip()),
            "page_text": redact(page_text.strip()),
            "public_status_text": redact(public_status.strip()),
            "enterprise_reply_text": redact(enterprise_reply.strip()),
        }
        payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self.conn:
            self.conn.execute(
                "INSERT INTO raw_details(complaint_id,run_id,collected_at,payload_json) VALUES(?,?,?,?) ON CONFLICT(complaint_id) DO UPDATE SET run_id=excluded.run_id,collected_at=excluded.collected_at,payload_json=excluded.payload_json",
                (complaint_id, run_id, now, payload_json),
            )
            self.conn.execute(
                "UPDATE complaints SET complaint_date=NULL,model=NULL,title=?,body=?,target=NULL,demand=NULL,public_status=?,enterprise_reply=?,classification=NULL,exclusion_reason=NULL,collected_at=?,updated_at=? WHERE complaint_id=?",
                (payload["title"], payload["page_text"], payload["public_status_text"], payload["enterprise_reply_text"], now, now, complaint_id),
            )
            self.conn.execute("UPDATE tasks SET status='captured',last_error_type=NULL,last_error_detail=NULL,updated_at=? WHERE complaint_id=?", (now, complaint_id))
            if batch_id is not None:
                self.conn.execute(
                    """UPDATE detail_batch_tasks SET status='captured',last_error_type=NULL,last_error_detail=NULL,updated_at=?
                       WHERE batch_id=? AND complaint_id=?""",
                    (now, batch_id, complaint_id),
                )
            self.conn.execute("INSERT INTO events(run_id,complaint_id,event_type,detail,created_at) VALUES(?,?,?,?,?)", (run_id, complaint_id, "captured", "raw_detail_saved", now))

    def raw_details_for_run(self, run_id: int) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT complaint_id,payload_json FROM raw_details WHERE run_id=? ORDER BY complaint_id", (run_id,)).fetchall()

    def latest_raw_run(self) -> int | None:
        row = self.conn.execute("SELECT run_id FROM raw_details ORDER BY collected_at DESC LIMIT 1").fetchone()
        return int(row[0]) if row else None

    def reset_raw_state(self) -> int:
        """Keep discovered URLs/progress while discarding all captured detail content."""
        now = utcnow()
        with self.conn:
            count = int(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
            self.conn.execute("DELETE FROM raw_details")
            self.conn.execute("DELETE FROM detail_batch_tasks")
            self.conn.execute("DELETE FROM detail_batches")
            self.conn.execute("DELETE FROM query_assignments")
            self.conn.execute("DELETE FROM events")
            self.conn.execute("DELETE FROM runs")
            self.conn.execute("UPDATE complaints SET complaint_date=NULL,model=NULL,title=NULL,body=NULL,target=NULL,demand=NULL,public_status=NULL,enterprise_reply=NULL,classification=NULL,exclusion_reason=NULL,collected_at=NULL,updated_at=?", (now,))
            self.conn.execute("UPDATE tasks SET status='queued',attempts=0,last_error_type=NULL,last_error_detail=NULL,updated_at=?", (now,))
        return count

    def fail_task(self, run_id: int, complaint_id: str, error_type: str, detail: str, max_attempts: int, blocked: bool = False) -> str:
        row = self.conn.execute("SELECT attempts FROM tasks WHERE complaint_id=?", (complaint_id,)).fetchone()
        attempts = int(row["attempts"]) if row else max_attempts
        status = "blocked" if blocked else ("permanent_failed" if attempts >= max_attempts else "retryable_failed")
        with self.conn:
            self.conn.execute("UPDATE tasks SET status=?,last_error_type=?,last_error_detail=?,updated_at=? WHERE complaint_id=?", (status, error_type, detail[:1000], utcnow(), complaint_id))
            self.conn.execute("INSERT INTO events(run_id,complaint_id,event_type,detail,created_at) VALUES(?,?,?,?,?)", (run_id, complaint_id, status, error_type, utcnow()))
        return status

    def rows(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT c.*, GROUP_CONCAT(q.keyword, ' | ') AS matched_terms,
                   RTRIM(
                     CASE WHEN TRIM(COALESCE(c.target,''))='' THEN 'target_not_publicly_parsed|' ELSE '' END ||
                     CASE WHEN TRIM(COALESCE(c.demand,''))='' THEN 'demand_not_publicly_parsed|' ELSE '' END,
                     '|'
                   ) AS capture_notes
            FROM complaints c LEFT JOIN query_hits q ON q.complaint_id=c.complaint_id
            JOIN tasks t ON t.complaint_id=c.complaint_id
            WHERE t.status='captured'
            GROUP BY c.complaint_id ORDER BY c.collected_at,c.complaint_id
            """
        ).fetchall()

    def task_rows(self, statuses: Iterable[str]) -> list[sqlite3.Row]:
        placeholders = ",".join("?" for _ in statuses)
        return self.conn.execute(f"SELECT * FROM tasks WHERE status IN ({placeholders}) ORDER BY updated_at", tuple(statuses)).fetchall()

    def runnable_task_count(self) -> int:
        """Number of detail tasks that can be fetched without another search pass."""
        return int(
            self.conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE status IN ('queued','retryable_failed')"
            ).fetchone()[0]
        )

    def progress_rows(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM query_progress ORDER BY keyword").fetchall()

    def checkpoint_rows(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM search_tab_checkpoints ORDER BY keyword").fetchall()

    def stats(self) -> dict[str, int]:
        values = {name: 0 for name in ("queued", "assigned", "fetching", "captured", "retryable_failed", "permanent_failed", "blocked")}
        for row in self.conn.execute("SELECT status,COUNT(*) AS n FROM tasks GROUP BY status"):
            values[row["status"]] = int(row["n"])
        values["complaints"] = int(self.conn.execute("SELECT COUNT(*) FROM complaints").fetchone()[0])
        values["query_hits"] = int(self.conn.execute("SELECT COUNT(*) FROM query_hits").fetchone()[0])
        values["completed_keywords"] = int(self.conn.execute("SELECT COUNT(*) FROM query_progress WHERE status='complete'").fetchone()[0])
        return values


@dataclass
class LiveSearch:
    keywords: list[str]
    index: int = 0
    keyword: str | None = None
    loaded_page: int = 0
    seen_visible: set[str] = field(default_factory=set)
    page_pending: bool = True


class Collector:
    def __init__(self, config: dict[str, Any], store: StateStore, run_id: int):
        self.config, self.store, self.run_id = config, store, run_id
        self.failures = 0
        self.last_request = 0.0
        self.timeout = int(config["timeout_seconds"]) * 1000
        self.live_search: LiveSearch | None = None

    async def wait_turn(self) -> None:
        delay = float(self.config["min_interval_seconds"]) - (time.monotonic() - self.last_request)
        if delay > 0:
            await asyncio.sleep(delay)

    async def goto(self, page: Page, url: str) -> None:
        error: Exception | None = None
        for attempt in range(int(self.config["max_attempts"])):
            await self.wait_turn()
            self.last_request = time.monotonic()
            try:
                # Some search pages keep third-party resources pending after the
                # document is usable.  DOM locators below perform the real wait.
                await page.goto(url, wait_until="commit", timeout=self.timeout)
                await page.wait_for_timeout(800)
                error = None
                break
            except Exception as exc:
                error = exc
                if attempt + 1 < int(self.config["max_attempts"]):
                    await asyncio.sleep(min(30, 2 ** (attempt + 1)))
        if error is not None:
            self.failures += 1
            raise RuntimeError(f"navigation_failed:{type(error).__name__}") from error
        host = urlparse(page.url).netloc.lower()
        title = (await page.title()).lower()
        if "passport.weibo.com" in host or "login" in page.url.lower():
            raise CollectionBlocked("login_redirect")
        if any(marker in title for marker in ("验证码", "安全验证", "captcha")):
            raise CollectionBlocked("captcha_or_access_control")
        if host != "tousu.sina.com.cn":
            raise CollectionBlocked(f"unexpected_redirect:{host}")
        self.failures = 0

    async def open(self) -> tuple[Any, Browser, BrowserContext, Page]:
        state = Path(self.config["storage_state_path"])
        if not state.is_file():
            raise CollectionBlocked("storage_state_missing")
        playwright = await async_playwright().start()
        browser = await playwright.chromium.launch(channel="msedge", headless=bool(self.config["headless"]))
        context = await browser.new_context(storage_state=str(state), locale="zh-CN")
        return playwright, browser, context, await context.new_page()

    async def close(self, opened: tuple[Any, Browser, BrowserContext, Page]) -> None:
        playwright, browser, context, _ = opened
        await context.close()
        await browser.close()
        await playwright.stop()

    async def open_continuous(self) -> tuple[Any, Browser, BrowserContext, Page, Page]:
        """Open one browser context with independent search and detail tabs."""
        playwright, browser, context, search_page = await self.open()
        detail_page = await context.new_page()
        return playwright, browser, context, search_page, detail_page

    async def close_continuous(self, opened: tuple[Any, Browser, BrowserContext, Page, Page]) -> None:
        await self.close(opened[:4])

    async def login_check(self) -> None:
        opened = await self.open()
        try:
            await self.goto(opened[3], USER_MESSAGE_URL)
            self.store.event(self.run_id, "login_check_passed", "protected_page_url_verified")
        finally:
            await self.close(opened)

    async def _click_more(self, page: Page, count_before: int) -> bool:
        more = page.locator(".load-more")
        if not await more.count() or await page.locator(".no-more:not(.hide)").count():
            return False
        await self.wait_turn()
        self.last_request = time.monotonic()
        try:
            await more.first.click(timeout=self.timeout)
            await page.wait_for_function(
                "(before) => document.querySelectorAll(\"a[href*='/complaint/view/']\").length > before",
                arg=count_before,
                timeout=self.timeout,
            )
            return True
        except PlaywrightTimeoutError:
            return False

    async def _wait_search_ready(self, page: Page) -> None:
        await page.wait_for_function(
            "() => document.querySelectorAll(\"a[href*='/complaint/view/']\").length > 0 || Boolean(document.querySelector('.no-more:not(.hide)'))",
            timeout=self.timeout,
        )

    async def discover(self, keywords: Iterable[str], page_budget: int | None = None) -> int:
        """Discover every search page via the site's visible load-more control.

        A restart replays already confirmed pages from the top; global ID
        uniqueness makes replay idempotent and avoids signed API reconstruction.
        """
        opened = await self.open()
        total_new = 0
        pages_used = 0
        try:
            page = opened[3]
            for keyword in keywords:
                progress = self.store.progress(keyword)
                if progress["status"] == "complete":
                    continue
                try:
                    search_url = f"{self.config['base_url']}/index/search/?keywords={quote(keyword)}&t=1"
                    self.store.seed_search_checkpoint(self.run_id, keyword, search_url)
                    checkpoint = self.store.search_checkpoint(keyword)
                    if checkpoint and int(checkpoint["confirmed_page"]) != int(progress["confirmed_page"]):
                        self.store.event(
                            self.run_id,
                            "search_checkpoint_mismatch",
                            f"{keyword}:progress={progress['confirmed_page']};checkpoint={checkpoint['confirmed_page']}",
                        )
                    await self.goto(page, search_url)
                    await self._wait_search_ready(page)
                    loaded_page = 1
                    target_page = int(progress["confirmed_page"])
                    replay_ended = False
                    while loaded_page < target_page:
                        before = await page.locator("a[href*='/complaint/view/']").count()
                        if not await self._click_more(page, before):
                            if await page.locator(".no-more:not(.hide)").count() > 0:
                                hrefs = await page.locator("a[href*='/complaint/view/']").evaluate_all("els => els.map(e => e.href)")
                                candidates = candidate_links_from_hrefs(hrefs)
                                self.store.checkpoint_search_tab(
                                    self.run_id,
                                    keyword,
                                    loaded_page,
                                    page.url,
                                    len(candidates),
                                    candidates[-1][0] if candidates else None,
                                    source="replay_results_ended",
                                )
                                self.store.mark_progress_complete_without_regression(
                                    keyword, "search_results_ended_during_replay"
                                )
                                replay_ended = True
                                break
                            raise CollectionBlocked("search_replay_structure_mismatch")
                        loaded_page += 1
                    if replay_ended:
                        continue
                    seen_visible = {
                        complaint_id
                        for complaint_id, _ in candidate_links_from_hrefs(
                            await page.locator("a[href*='/complaint/view/']").evaluate_all("els => els.map(e => e.href)")
                        )
                    } if target_page else set()
                    if target_page:
                        if await page.locator(".no-more:not(.hide)").count() > 0:
                            self.store.update_progress(keyword, loaded_page, 0, complete=True)
                            continue
                        before = await page.locator("a[href*='/complaint/view/']").count()
                        if not await self._click_more(page, before):
                            self.store.update_progress(keyword, loaded_page, 0, complete=True)
                            continue
                        loaded_page += 1
                    while True:
                        if page_budget is not None and pages_used >= page_budget:
                            self.store.event(self.run_id, "discovery_paused", f"page_budget={page_budget}; keyword={keyword}")
                            return total_new
                        hrefs = await page.locator("a[href*='/complaint/view/']").evaluate_all("els => els.map(e => e.href)")
                        new_on_page = 0
                        new_global = 0
                        for complaint_id, href in candidate_links_from_hrefs(hrefs):
                            if complaint_id not in seen_visible:
                                seen_visible.add(complaint_id)
                                new_on_page += 1
                            if self.store.add_candidate(self.run_id, keyword, complaint_id, href):
                                new_global += 1
                        pages_used += 1
                        reached_end = await page.locator(".no-more:not(.hide)").count() > 0
                        current = self.store.update_progress(keyword, loaded_page, new_on_page, complete=reached_end)
                        last_visible_id = None
                        candidates = candidate_links_from_hrefs(hrefs)
                        if candidates:
                            last_visible_id = candidates[-1][0]
                        self.store.checkpoint_search_tab(
                            self.run_id,
                            keyword,
                            loaded_page,
                            page.url,
                            len(candidates),
                            last_visible_id,
                        )
                        self.store.event(self.run_id, "search_page_confirmed", f"{keyword}:page={loaded_page};new={new_on_page}")
                        total_new += new_global
                        if reached_end or current["stagnant_pages"] >= int(self.config["stagnant_search_limit"]):
                            if not reached_end:
                                self.store.update_progress(keyword, loaded_page, 0, complete=True)
                            break
                        if page_budget is not None and pages_used >= page_budget:
                            self.store.event(self.run_id, "discovery_paused", f"page_budget={page_budget}; keyword={keyword}")
                            return total_new
                        before = len(hrefs)
                        if not await self._click_more(page, before):
                            # A non-growing visible list twice is the documented end condition.
                            current = self.store.update_progress(keyword, loaded_page, 0)
                            if current["stagnant_pages"] >= int(self.config["stagnant_search_limit"]):
                                self.store.update_progress(keyword, loaded_page, 0, complete=True)
                                break
                        else:
                            loaded_page += 1
                except CollectionBlocked as exc:
                    self.store.mark_progress_blocked(keyword, str(exc))
                    raise
                except Exception as exc:
                    self.store.mark_progress_blocked(keyword, type(exc).__name__)
                    raise
        finally:
            await self.close(opened)
        return total_new

    async def discover_on_live_page(
        self,
        page: Page,
        keywords: Iterable[str],
        page_budget: int | None,
        stop_event: asyncio.Event | None = None,
    ) -> int:
        """Continue discovery on the existing search tab, never replacing it between batches."""
        configured = list(keywords)
        if self.live_search is None:
            self.live_search = LiveSearch(configured)
        state = self.live_search
        if state.keywords != configured:
            raise ValueError("continuous_keywords_changed")
        total_new = pages_used = 0
        while state.index < len(state.keywords):
            if stop_event is not None and stop_event.is_set():
                return total_new
            if state.keyword is None:
                keyword = state.keywords[state.index]
                progress = self.store.progress(keyword)
                if progress["status"] == "complete":
                    state.index += 1
                    continue
                search_url = f"{self.config['base_url']}/index/search/?keywords={quote(keyword)}&t=1"
                self.store.seed_search_checkpoint(self.run_id, keyword, search_url)
                await self.goto(page, search_url)
                await self._wait_search_ready(page)
                loaded = 1
                target = int(progress["confirmed_page"])
                replay_ended = False
                while loaded < target:
                    if stop_event is not None and stop_event.is_set():
                        return total_new
                    before = await page.locator("a[href*='/complaint/view/']").count()
                    if not await self._click_more(page, before):
                        if await page.locator(".no-more:not(.hide)").count() > 0:
                            self.store.mark_progress_complete_without_regression(keyword, "search_results_ended_during_replay")
                            state.index += 1
                            replay_ended = True
                            break
                        raise CollectionBlocked("search_replay_structure_mismatch")
                    loaded += 1
                if replay_ended:
                    continue
                if target and await page.locator(".no-more:not(.hide)").count() > 0:
                    self.store.mark_progress_complete_without_regression(keyword, "search_results_ended_during_replay")
                    state.index += 1
                    continue
                seen = {
                    complaint_id for complaint_id, _ in candidate_links_from_hrefs(
                        await page.locator("a[href*='/complaint/view/']").evaluate_all("els => els.map(e => e.href)")
                    )
                } if target else set()
                if target:
                    before = await page.locator("a[href*='/complaint/view/']").count()
                    if not await self._click_more(page, before):
                        self.store.mark_progress_complete_without_regression(keyword, "search_results_ended_during_replay")
                        state.index += 1
                        continue
                    loaded += 1
                state.keyword, state.loaded_page, state.seen_visible, state.page_pending = keyword, loaded, seen, True

            keyword = state.keyword
            if page_budget is not None and pages_used >= page_budget:
                self.store.event(self.run_id, "discovery_paused", f"page_budget={page_budget}; keyword={keyword}")
                return total_new
            if not state.page_pending:
                if stop_event is not None and stop_event.is_set():
                    return total_new
                before = await page.locator("a[href*='/complaint/view/']").count()
                if not await self._click_more(page, before):
                    self.store.mark_progress_complete_without_regression(keyword, "search_results_ended_on_live_page")
                    state.keyword = None
                    state.index += 1
                    continue
                state.loaded_page += 1
                state.page_pending = True

            hrefs = await page.locator("a[href*='/complaint/view/']").evaluate_all("els => els.map(e => e.href)")
            candidates = candidate_links_from_hrefs(hrefs)
            new_on_page = new_global = 0
            for complaint_id, href in candidates:
                if complaint_id not in state.seen_visible:
                    state.seen_visible.add(complaint_id)
                    new_on_page += 1
                if self.store.add_candidate(self.run_id, keyword, complaint_id, href):
                    new_global += 1
            reached_end = await page.locator(".no-more:not(.hide)").count() > 0
            current = self.store.update_progress(keyword, state.loaded_page, new_on_page, complete=reached_end)
            self.store.checkpoint_search_tab(self.run_id, keyword, state.loaded_page, page.url, len(candidates), candidates[-1][0] if candidates else None)
            self.store.event(self.run_id, "search_page_confirmed", f"{keyword}:page={state.loaded_page};new={new_on_page};live=1")
            total_new += new_global
            pages_used += 1
            state.page_pending = False
            if reached_end or current["stagnant_pages"] >= int(self.config["stagnant_search_limit"]):
                if not reached_end:
                    self.store.mark_progress_complete_without_regression(keyword, "stagnant_live_search")
                state.keyword = None
                state.index += 1
        return total_new

    async def fetch(self, limit: int) -> int:
        tasks = self.store.claim_tasks(limit)
        if not tasks:
            return 0
        opened = await self.open()
        captured = 0
        try:
            page = opened[3]
            for task in tasks:
                complaint_id, url = task["complaint_id"], task["url"]
                try:
                    await self.goto(page, url)
                    title = await page.locator("h1, h2, .complaint-title").first.inner_text(timeout=self.timeout)
                    content = page.locator(".ts-d-cont")
                    text = "\n".join(await content.all_inner_texts()) if await content.count() else await page.locator("body").inner_text(timeout=self.timeout)
                    if not title.strip() or len(text.strip()) < 1:
                        raise CollectionBlocked("detail_parser_structure_mismatch")
                    statuses = [item.strip() for item in await page.locator(".ts-d-user .u-status").all_inner_texts() if item.strip()]
                    replies = [item.strip() for item in await page.locator(".ts-reply").all_inner_texts() if item.strip()]
                    self.store.store_raw_detail(self.run_id, complaint_id, url, title, text, "\n".join(statuses), "\n".join(replies))
                    captured += 1
                except CollectionBlocked as exc:
                    self.store.fail_task(self.run_id, complaint_id, "access_or_structure_block", str(exc), int(self.config["max_attempts"]), blocked=True)
                    raise
                except Exception as exc:
                    state = self.store.fail_task(self.run_id, complaint_id, type(exc).__name__, str(exc), int(self.config["max_attempts"]))
                    logging.warning("detail task %s -> %s", complaint_id, state)
                    self.failures += 1
                    if self.failures >= int(self.config["circuit_breaker_consecutive_failures"]):
                        raise CollectionBlocked("circuit_open")
                    await asyncio.sleep(min(30, 2 ** max(1, self.failures)))
        finally:
            await self.close(opened)
        return captured

    async def fetch_on_page(self, page: Page, limit: int) -> int:
        """Fetch one logical batch without closing the long-lived browser."""
        tasks = self.store.claim_tasks(limit)
        captured = 0
        for task in tasks:
            complaint_id, url = task["complaint_id"], task["url"]
            try:
                await self.goto(page, url)
                title = await page.locator("h1, h2, .complaint-title").first.inner_text(timeout=self.timeout)
                content = page.locator(".ts-d-cont")
                text = "\n".join(await content.all_inner_texts()) if await content.count() else await page.locator("body").inner_text(timeout=self.timeout)
                if not title.strip() or not text.strip():
                    raise CollectionBlocked("detail_parser_structure_mismatch")
                statuses = [item.strip() for item in await page.locator(".ts-d-user .u-status").all_inner_texts() if item.strip()]
                replies = [item.strip() for item in await page.locator(".ts-reply").all_inner_texts() if item.strip()]
                self.store.store_raw_detail(self.run_id, complaint_id, url, title, text, "\n".join(statuses), "\n".join(replies))
                captured += 1
            except CollectionBlocked as exc:
                self.store.fail_task(self.run_id, complaint_id, "access_or_structure_block", str(exc), int(self.config["max_attempts"]), blocked=True)
                raise
            except Exception as exc:
                state = self.store.fail_task(self.run_id, complaint_id, type(exc).__name__, str(exc), int(self.config["max_attempts"]))
                logging.warning("detail task %s -> %s", complaint_id, state)
                self.failures += 1
                if self.failures >= int(self.config["circuit_breaker_consecutive_failures"]):
                    raise CollectionBlocked("circuit_open")
                await asyncio.sleep(min(30, 2 ** max(1, self.failures)))
        return captured

    async def fetch_detail_batch(self, page: Page, batch_id: int, stop_event: asyncio.Event) -> int:
        """Fetch only tasks preassigned to one authenticated dual-worker batch."""
        captured = 0
        while not stop_event.is_set():
            task = self.store.claim_detail_batch_task(batch_id)
            if task is None:
                return captured
            complaint_id, url = task["complaint_id"], task["url"]
            try:
                await self.goto(page, url)
                title = await page.locator("h1, h2, .complaint-title").first.inner_text(timeout=self.timeout)
                content = page.locator(".ts-d-cont")
                text = "\n".join(await content.all_inner_texts()) if await content.count() else await page.locator("body").inner_text(timeout=self.timeout)
                if not title.strip() or not text.strip():
                    raise CollectionBlocked("detail_parser_structure_mismatch")
                statuses = [item.strip() for item in await page.locator(".ts-d-user .u-status").all_inner_texts() if item.strip()]
                replies = [item.strip() for item in await page.locator(".ts-reply").all_inner_texts() if item.strip()]
                self.store.store_raw_detail(
                    self.run_id, complaint_id, url, title, text, "\n".join(statuses), "\n".join(replies), batch_id=batch_id
                )
                captured += 1
            except CollectionBlocked as exc:
                self.store.fail_detail_batch_task(
                    batch_id, complaint_id, "access_or_structure_block", str(exc), int(self.config["max_attempts"]), blocked=True
                )
                self.store.mark_detail_batch_blocked(batch_id, str(exc))
                stop_event.set()
                raise
            except Exception as exc:
                state = self.store.fail_detail_batch_task(
                    batch_id, complaint_id, type(exc).__name__, str(exc), int(self.config["max_attempts"])
                )
                logging.warning("dual detail task %s -> %s", complaint_id, state)
                self.failures += 1
                if self.failures >= int(self.config["circuit_breaker_consecutive_failures"]):
                    self.store.mark_detail_batch_blocked(batch_id, "circuit_open")
                    stop_event.set()
                    raise CollectionBlocked("circuit_open")
                await asyncio.sleep(min(30, 2 ** max(1, self.failures)))
        return captured


def export_raw(store: StateStore, output_dir: Path, run_id: int, config: dict[str, Any]) -> None:
    raw_dir = output_dir / "raw_batches"
    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / f"iPhone16_raw_batch_{run_id}.jsonl"
    partial = target.with_suffix(".jsonl.partial")
    digest = hashlib.sha256()
    rows = store.raw_details_for_run(run_id)
    batch = store.detail_batch_for_run(run_id)
    batch_metadata: dict[str, Any] = {}
    if batch is not None:
        batch_metadata = {
            "run_id": run_id,
            "batch_number": int(batch["batch_number"]),
            "profile_name": batch["profile_name"],
            "request_interval_seconds": float(batch["request_interval_seconds"]),
        }
    with partial.open("wb") as fh:
        for row in rows:
            payload = json.loads(row["payload_json"])
            payload.update(batch_metadata)
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
            fh.write(line)
            digest.update(line)
        fh.flush()
        __import__("os").fsync(fh.fileno())
    partial.replace(target)
    manifest = {
        "record_version": 1,
        "run_id": run_id,
        "generated_at": utcnow(),
        "record_count": len(rows),
        "sha256": digest.hexdigest(),
        "task_statuses": store.stats(),
        "config": {key: value for key, value in config.items() if key != "storage_state_path"},
    }
    if batch is not None:
        manifest["batch_number"] = int(batch["batch_number"])
        manifest["profile_name"] = batch["profile_name"]
        manifest["request_interval_seconds"] = float(batch["request_interval_seconds"])
        manifest["batch_status"] = batch["status"]
    (raw_dir / f"iPhone16_raw_batch_{run_id}.manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def export_urls(store: StateStore, output_dir: Path, run_id: int, config: dict[str, Any]) -> tuple[Path, Path]:
    """Atomically export the current globally deduplicated URL inventory."""
    url_dir = output_dir / "url_batches"
    url_dir.mkdir(parents=True, exist_ok=True)
    target = url_dir / f"iPhone16_urls_run_{run_id}.jsonl"
    partial = target.with_suffix(".jsonl.partial")
    digest = hashlib.sha256()
    rows = store.url_rows()
    with partial.open("wb") as fh:
        for row in rows:
            payload = {
                "record_version": 1,
                "complaint_id": row["complaint_id"],
                "url": row["url"],
                "matched_terms": [term for term in (row["matched_terms"] or "").split(" | ") if term],
                "first_discovered_at": row["first_discovered_at"],
            }
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
            fh.write(line)
            digest.update(line)
        fh.flush()
        __import__("os").fsync(fh.fileno())
    partial.replace(target)
    progress = [dict(row) for row in store.progress_rows()]
    manifest = {
        "record_version": 1,
        "run_id": run_id,
        "generated_at": utcnow(),
        "record_count": len(rows),
        "new_url_count": store.new_url_count_for_run(run_id),
        "sha256": digest.hexdigest(),
        "query_progress": progress,
        "config": {key: value for key, value in config.items() if key != "storage_state_path"},
    }
    manifest_path = url_dir / f"iPhone16_urls_run_{run_id}.manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target, manifest_path


def purge_derived_outputs(output_dir: Path) -> None:
    if not output_dir.exists():
        return
    for path in output_dir.iterdir():
        if path.name in {"collection_state.sqlite3", "collection_state.sqlite3-wal", "collection_state.sqlite3-shm"}:
            continue
        if path.is_dir() and path.name == "raw_batches":
            shutil.rmtree(path)
        elif path.is_file() and path.suffix.lower() in {".csv", ".md", ".log", ".jsonl", ".json"}:
            path.unlink()


async def run_continuous(args: argparse.Namespace, config: dict[str, Any], store: StateStore, output_dir: Path) -> int:
    """Run several logical batches in one browser session with two tabs."""
    recovered = store.recover_stale_fetching()
    keywords = [args.keyword] if args.keyword else list(config["keywords"])
    limit = int(args.limit or config["batch_detail_limit"])
    if not 1 <= limit <= int(config["batch_detail_limit"]):
        raise ValueError("--limit 必须在 1 到 batch_detail_limit 之间")
    if int(args.detail_batches) < 1:
        raise ValueError("--detail-batches 必须至少为 1")
    if args.reset_progress:
        reset_run = store.start_run("continuous", config)
        for keyword in keywords:
            store.reset_progress(keyword)
            store.event(reset_run, "progress_reset", keyword)
        store.end_run(reset_run, "completed", "progress_reset")
    collector = Collector(config, store, 0)
    opened = await collector.open_continuous()
    active_run: int | None = None
    try:
        for batch_number in range(1, int(args.detail_batches) + 1):
            if args.existing_only and store.runnable_task_count() == 0:
                break
            active_run = store.start_run("continuous", config)
            collector.run_id = active_run
            if recovered:
                store.event(active_run, "stale_fetching_recovered", str(recovered))
                recovered = 0
            if args.existing_only:
                store.event(active_run, "discovery_skipped", "existing_only=1")
                logging.info("continuous discovery skipped: existing-only mode")
            elif store.runnable_task_count() < limit:
                discovered = await collector.discover_on_live_page(opened[3], keywords, args.page_budget)
                logging.info("continuous discovery: %s new global IDs", discovered)
            else:
                store.event(active_run, "discovery_deferred", f"runnable_tasks={store.runnable_task_count()};limit={limit};continuous=1")
                logging.info("continuous discovery deferred: queued detail batch available")
            captured = await collector.fetch_on_page(opened[4], limit)
            export_raw(store, output_dir, active_run, config)
            store.end_run(active_run, "completed", f"continuous_batch={batch_number};captured={captured}")
            logging.info("continuous batch %s complete: captured=%s", batch_number, captured)
            active_run = None
            if args.existing_only and store.runnable_task_count() == 0:
                break
            if store.runnable_task_count() == 0 and not store.pending_keywords(keywords):
                break
        return 0
    except CollectionBlocked as exc:
        if active_run is not None:
            export_raw(store, output_dir, active_run, config)
            store.event(active_run, "blocked", str(exc))
            store.end_run(active_run, "blocked", str(exc))
        logging.error("continuous collection stopped safely: %s", exc)
        return 2
    except (KeyboardInterrupt, asyncio.CancelledError):
        if active_run is not None:
            export_raw(store, output_dir, active_run, config)
            store.event(active_run, "interrupted", "manual_interrupt")
            store.end_run(active_run, "interrupted", "manual_interrupt")
        logging.warning("continuous collection interrupted; queued work remains resumable")
        return 130
    except Exception as exc:
        if active_run is not None:
            export_raw(store, output_dir, active_run, config)
            store.event(active_run, "failed", type(exc).__name__)
            store.end_run(active_run, "failed", type(exc).__name__)
        logging.exception("continuous collector failed: %s", type(exc).__name__)
        return 1
    finally:
        await collector.close_continuous(opened)


async def _verify_dual_profile(store: StateStore, config: dict[str, Any], profile_name: str) -> None:
    """Verify login state without reading protected account content."""
    run_id = store.start_run("dual-login-check", {"profile_name": profile_name})
    worker = Collector(config, store, run_id)
    try:
        await worker.login_check()
        store.end_run(run_id, "completed", "login_check_passed")
    except Exception:
        store.end_run(run_id, "blocked", "login_check_failed")
        raise


async def _run_dual_worker(
    store: StateStore,
    output_dir: Path,
    worker_config: dict[str, Any],
    profile_name: str,
    stop_event: asyncio.Event,
) -> tuple[int, int, str | None]:
    """Process the preallocated batches for exactly one authentication profile."""
    captured_total = 0
    completed_batches = 0
    blocker: str | None = None
    worker = Collector(worker_config, store, 0)
    opened: tuple[Any, Browser, BrowserContext, Page] | None = None
    active_batch: sqlite3.Row | None = None
    try:
        opened = await worker.open()
        page = opened[3]
        # One protected-page check per worker, then the worker keeps its own
        # browser/context alive for all of its assigned batches.
        await worker.goto(page, USER_MESSAGE_URL)
        for batch in store.detail_batches_for_profile(profile_name):
            if stop_event.is_set():
                break
            active_batch = store.begin_detail_batch(int(batch["batch_id"]))
            worker.run_id = int(active_batch["run_id"])
            try:
                captured = await worker.fetch_detail_batch(page, int(active_batch["batch_id"]), stop_event)
                captured_total += captured
                if stop_event.is_set():
                    store.finish_detail_batch(int(active_batch["batch_id"]), "interrupted", "peer_worker_blocked")
                    export_raw(store, output_dir, worker.run_id, worker_config)
                    break
                finished = store.finish_detail_batch(int(active_batch["batch_id"]), "completed", f"captured={captured}")
                export_raw(store, output_dir, worker.run_id, worker_config)
                completed_batches += 1
                logging.info(
                    "dual batch %s (%s) complete: captured=%s permanent_failed=%s",
                    finished["batch_number"], profile_name, finished["captured_count"], finished["permanent_failed_count"],
                )
            except CollectionBlocked as exc:
                blocker = str(exc)
                store.mark_detail_batch_blocked(int(active_batch["batch_id"]), blocker)
                store.finish_detail_batch(int(active_batch["batch_id"]), "blocked", blocker)
                export_raw(store, output_dir, worker.run_id, worker_config)
                stop_event.set()
                break
            finally:
                active_batch = None
    except CollectionBlocked as exc:
        blocker = str(exc)
        stop_event.set()
    except Exception as exc:
        blocker = type(exc).__name__
        stop_event.set()
        logging.exception("dual worker %s failed: %s", profile_name, blocker)
    finally:
        if opened is not None:
            await worker.close(opened)
    return captured_total, completed_batches, blocker


async def run_dual_existing(args: argparse.Namespace, config: dict[str, Any], store: StateStore, output_dir: Path) -> int:
    """Fetch all already-discovered URLs with two separately authenticated workers.

    Discovery/search pagination is intentionally absent from this command.  It
    first converts interrupted work into retryable tasks, allocates all current
    URLs under an SQLite immediate transaction, and then each browser reads
    only the batches assigned to its own profile.
    """
    profile_names = [name.strip() for name in args.profiles.split(",") if name.strip()]
    if len(profile_names) != 2 or len(set(profile_names)) != 2:
        raise ValueError("--profiles must name exactly two distinct profile names")
    if not args.existing_only:
        raise ValueError("dual-existing only supports --existing-only; it never discovers URLs")
    if not 1 <= int(args.batch_size) <= int(config["batch_detail_limit"]):
        raise ValueError("--batch-size must be between 1 and batch_detail_limit")
    if float(args.min_interval) < 1:
        raise ValueError("--min-interval must be at least one second")
    profiles = load_auth_profiles(args.profiles_config, profile_names, config)
    for name in profile_names:
        profiles[name]["min_interval_seconds"] = float(args.min_interval)
        await _verify_dual_profile(store, profiles[name], name)
    recovered_batches = store.recover_open_detail_batches()
    recovered_fetching = store.recover_stale_fetching()
    allocated = store.allocate_detail_batches(profile_names, int(args.batch_size), float(args.min_interval), config)
    if not allocated:
        logging.info("dual-existing: no queued or retryable URLs remain")
        return 0
    store.event(None, "dual_batches_allocated", f"batches={len(allocated)};recovered_batches={recovered_batches};recovered_fetching={recovered_fetching}")
    logging.info("dual-existing allocated %s batches for %s", len(allocated), ",".join(profile_names))
    stop_event = asyncio.Event()
    results = await asyncio.gather(
        *(
            _run_dual_worker(store, output_dir, profiles[name], name, stop_event)
            for name in profile_names
        )
    )
    blockers = [result[2] for result in results if result[2]]
    if blockers:
        # Keep unfinished assignments recoverable for a later explicit restart.
        store.recover_open_detail_batches()
        logging.error("dual-existing stopped safely: %s", "; ".join(blockers))
        return 2
    logging.info("dual-existing complete: captured=%s batches=%s", sum(item[0] for item in results), sum(item[1] for item in results))
    return 0


async def _run_dual_discovery_worker(
    store: StateStore,
    worker_config: dict[str, Any],
    profile_name: str,
    configured_keywords: list[str],
    run_id: int,
    stop_event: asyncio.Event,
) -> tuple[int, int, str | None]:
    """Keep one search tab alive while atomically claiming whole keywords."""
    collector = Collector(worker_config, store, run_id)
    opened: tuple[Any, Browser, BrowserContext, Page] | None = None
    assignment: sqlite3.Row | None = None
    total_new = completed_keywords = 0
    blocker: str | None = None
    try:
        opened = await collector.open()
        page = opened[3]
        await collector.goto(page, USER_MESSAGE_URL)
        while not stop_event.is_set():
            assignment = store.claim_query_assignment(run_id, profile_name, configured_keywords)
            if assignment is None:
                break
            keyword = assignment["keyword"]
            assignment_id = int(assignment["assignment_id"])
            collector.live_search = None
            try:
                discovered = await collector.discover_on_live_page(
                    page, [keyword], page_budget=None, stop_event=stop_event
                )
                total_new += discovered
                progress = store.progress(keyword)
                if progress["status"] == "complete":
                    store.finish_query_assignment(assignment_id, "completed", discovered)
                    completed_keywords += 1
                    logging.info("dual discovery keyword complete: %s (%s), new_urls=%s", keyword, profile_name, discovered)
                elif stop_event.is_set():
                    store.finish_query_assignment(assignment_id, "interrupted", discovered, "peer_worker_blocked")
                else:
                    raise CollectionBlocked("query_ended_without_complete_state")
            except CollectionBlocked as exc:
                blocker = str(exc)
                store.finish_query_assignment(assignment_id, "blocked", 0, blocker)
                stop_event.set()
                break
            except Exception as exc:
                blocker = f"{type(exc).__name__}:{exc}"
                store.finish_query_assignment(assignment_id, "blocked", 0, blocker)
                stop_event.set()
                logging.exception("dual discovery worker %s failed on %s", profile_name, keyword)
                break
            finally:
                assignment = None
    except CollectionBlocked as exc:
        blocker = str(exc)
        stop_event.set()
    except Exception as exc:
        blocker = f"{type(exc).__name__}:{exc}"
        stop_event.set()
        logging.exception("dual discovery worker %s failed", profile_name)
    finally:
        if assignment is not None:
            store.finish_query_assignment(
                int(assignment["assignment_id"]), "interrupted", 0, blocker or "worker_stopped"
            )
        if opened is not None:
            await collector.close(opened)
    return total_new, completed_keywords, blocker


async def run_dual_discover(args: argparse.Namespace, config: dict[str, Any], store: StateStore, output_dir: Path) -> int:
    """Discover URLs with two accounts; never fetch complaint detail pages."""
    profile_names = [name.strip() for name in args.profiles.split(",") if name.strip()]
    if len(profile_names) != 2 or len(set(profile_names)) != 2:
        raise ValueError("--profiles must name exactly two distinct profile names")
    if not args.until_complete:
        raise ValueError("dual-discover requires --until-complete")
    if float(args.min_interval) < 1:
        raise ValueError("--min-interval must be at least one second")
    profiles = load_auth_profiles(args.profiles_config, profile_names, config)
    for name in profile_names:
        profiles[name]["min_interval_seconds"] = float(args.min_interval)
        try:
            await _verify_dual_profile(store, profiles[name], name)
        except CollectionBlocked as exc:
            logging.error("dual-discover login check failed for %s: %s", name, exc)
            return 2

    recovered = store.recover_open_query_assignments()
    configured_keywords = list(config["keywords"])
    for keyword in configured_keywords:
        store.progress(keyword)
    safe_config = {key: value for key, value in config.items() if key != "storage_state_path"}
    safe_config.update(
        {
            "profiles": profile_names,
            "min_interval_seconds": float(args.min_interval),
            "until_complete": True,
            "details_enabled": False,
        }
    )
    run_id = store.start_run("dual-discover", safe_config)
    if recovered:
        store.event(run_id, "stale_query_assignments_recovered", str(recovered))
    raw_count_before = int(store.conn.execute("SELECT COUNT(*) FROM raw_details").fetchone()[0])
    captured_before = int(store.conn.execute("SELECT COUNT(*) FROM tasks WHERE status='captured'").fetchone()[0])
    stop_event = asyncio.Event()
    results = await asyncio.gather(
        *(
            _run_dual_discovery_worker(
                store, profiles[name], name, configured_keywords, run_id, stop_event
            )
            for name in profile_names
        )
    )
    export_urls(store, output_dir, run_id, safe_config)
    raw_count_after = int(store.conn.execute("SELECT COUNT(*) FROM raw_details").fetchone()[0])
    captured_after = int(store.conn.execute("SELECT COUNT(*) FROM tasks WHERE status='captured'").fetchone()[0])
    if (raw_count_before, captured_before) != (raw_count_after, captured_after):
        store.end_run(run_id, "failed", "url_only_invariant_changed")
        raise RuntimeError("dual-discover modified existing captured detail state")
    blockers = [item[2] for item in results if item[2]]
    if blockers:
        store.end_run(run_id, "blocked", "; ".join(blockers))
        logging.error("dual-discover stopped safely: %s", "; ".join(blockers))
        return 2
    remaining = store.pending_keywords(configured_keywords)
    if remaining:
        store.end_run(run_id, "interrupted", f"remaining_keywords={len(remaining)}")
        logging.warning("dual-discover stopped with %s keywords remaining", len(remaining))
        return 1
    total_new = sum(item[0] for item in results)
    store.end_run(run_id, "completed", f"new_urls={total_new};keywords={sum(item[1] for item in results)}")
    logging.info("dual-discover complete: new_urls=%s", total_new)
    return 0


async def run_command(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    if getattr(args, "headless", None) is not None:
        config["headless"] = args.headless
    output_dir = Path(config["output_dir"])
    configure_logging(output_dir)
    store = StateStore(Path(config["database_path"]))
    if args.command == "reset-raw":
        try:
            if not args.confirm:
                raise ValueError("reset-raw requires --confirm")
            logging.shutdown()
            purge_derived_outputs(output_dir)
            task_count = store.reset_raw_state()
            run_id = store.start_run("reset-raw", config)
            store.event(run_id, "raw_reset", f"preserved_urls={task_count}")
            store.end_run(run_id, "completed", f"preserved_urls={task_count}")
            return 0
        finally:
            store.close()
    if args.command == "continuous":
        try:
            return await run_continuous(args, config, store, output_dir)
        finally:
            store.close()
    if args.command == "dual-existing":
        try:
            return await run_dual_existing(args, config, store, output_dir)
        finally:
            store.close()
    if args.command == "dual-discover":
        try:
            return await run_dual_discover(args, config, store, output_dir)
        finally:
            store.close()
    run_id = store.start_run(args.command, config)
    try:
        if args.command == "export-raw":
            source_run = args.run_id or store.latest_raw_run()
            if source_run is None:
                raise ValueError("no raw batch available")
            export_raw(store, output_dir, source_run, config)
            store.end_run(run_id, "completed", f"exported_raw_run={source_run}")
            return 0
        recovered = store.recover_stale_fetching()
        if recovered:
            store.event(run_id, "stale_fetching_recovered", str(recovered))
        collector = Collector(config, store, run_id)
        if args.command == "login-check":
            await collector.login_check()
            store.end_run(run_id, "completed", "login_check_passed")
            return 0
        keywords = [args.keyword] if getattr(args, "keyword", None) else list(config["keywords"])
        if getattr(args, "reset_progress", False):
            for keyword in keywords:
                store.reset_progress(keyword)
                store.event(run_id, "progress_reset", keyword)
        limit = int(getattr(args, "limit", None) or config["batch_detail_limit"])
        if not 1 <= limit <= int(config["batch_detail_limit"]):
            raise ValueError("--limit 必须在 1 到 batch_detail_limit 之间")
        if args.command in ("discover", "resume"):
            if args.command == "resume":
                keywords = store.pending_keywords(keywords)
            # Do not replay the search UI while a full detail batch is already
            # waiting.  This keeps successive resume batches from needlessly
            # revisiting search pages, while the task primary key still protects
            # against duplicate collection when discovery is later resumed.
            if args.command == "resume" and store.runnable_task_count() >= limit:
                store.event(run_id, "discovery_deferred", f"runnable_tasks={store.runnable_task_count()};limit={limit}")
                logging.info("discovery deferred: queued detail batch already available")
            else:
                discovered = await collector.discover(keywords, getattr(args, "page_budget", None))
                logging.info("discovery complete: %s new global IDs", discovered)
        captured = 0
        if args.command in ("fetch", "resume"):
            captured = await collector.fetch(limit)
        export_raw(store, output_dir, run_id, config)
        store.end_run(run_id, "completed", f"captured={captured}")
        logging.info("run complete: captured=%s", captured)
        return 0
    except CollectionBlocked as exc:
        export_raw(store, output_dir, run_id, config)
        store.event(run_id, "blocked", str(exc))
        store.end_run(run_id, "blocked", str(exc))
        logging.error("collection stopped safely: %s", exc)
        return 2
    except Exception as exc:
        export_raw(store, output_dir, run_id, config)
        store.end_run(run_id, "failed", type(exc).__name__)
        logging.exception("collector failed: %s", type(exc).__name__)
        return 1
    finally:
        store.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Blackcat Scraper：iPhone 16 系列公开数据采集器")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("login-check", "discover", "fetch", "resume", "continuous", "dual-existing", "dual-discover", "export-raw", "reset-raw"):
        item = sub.add_parser(command)
        item.add_argument("--config", default="config/blackcat-scraper.local.json")
        if command in ("discover", "resume", "continuous"):
            item.add_argument("--keyword", help="只处理一个关键词")
            item.add_argument("--page-budget", type=int, help="本次最多确认的搜索页数；省略则直到该词完成")
            item.add_argument("--reset-progress", action="store_true", help="只重置所选关键词的分页进度；保留已发现候选")
        if command in ("discover", "fetch", "resume", "continuous"):
            item.add_argument("--headed", dest="headless", action="store_false", default=None)
            item.add_argument("--headless", dest="headless", action="store_true", default=None)
        if command in ("fetch", "resume", "continuous"):
            item.add_argument("--limit", type=int, help="本批最多详情数")
        if command == "continuous":
            item.add_argument("--detail-batches", type=int, default=5, help="同一浏览器会话最多处理的详情批次数，默认 5")
            item.add_argument("--existing-only", action="store_true", help="仅抓当前 SQLite 已知 URL；不发现新的搜索结果")
        if command == "dual-existing":
            item.add_argument("--profiles", required=True, help="two profile names, comma separated")
            item.add_argument("--profiles-config", default="config/browser_profiles.local.json", help="credential-free profile manifest")
            item.add_argument("--batch-size", type=int, default=100, help="details per SQLite batch (default: 100)")
            item.add_argument("--min-interval", type=float, default=6, help="minimum seconds between requests per account")
            item.add_argument("--existing-only", action="store_true", help="required: fetch current SQLite URLs only")
            item.add_argument("--headed", dest="headless", action="store_false", default=None)
            item.add_argument("--headless", dest="headless", action="store_true", default=None)
        if command == "dual-discover":
            item.add_argument("--profiles", required=True, help="two profile names, comma separated")
            item.add_argument("--profiles-config", default="config/browser_profiles.local.json", help="credential-free profile manifest")
            item.add_argument("--min-interval", type=float, default=8, help="minimum seconds between search requests per account")
            item.add_argument("--until-complete", action="store_true", help="required: continue until every configured keyword is complete")
            item.add_argument("--headed", dest="headless", action="store_false", default=None)
            item.add_argument("--headless", dest="headless", action="store_true", default=None)
        if command == "export-raw":
            item.add_argument("--run-id", type=int, help="重建指定原始 JSONL 批次；默认最近批次")
        if command == "reset-raw":
            item.add_argument("--confirm", action="store_true", help="确认清空详情原始层并重新排队所有保留 URL")
    return parser


def main() -> int:
    return asyncio.run(run_command(build_parser().parse_args()))


if __name__ == "__main__":
    sys.exit(main())
