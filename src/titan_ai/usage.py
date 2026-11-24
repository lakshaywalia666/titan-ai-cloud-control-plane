"""Durable per-project inference accounting with expiring reservations."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Mapping
from uuid import uuid4

from titan_ai.gateway import BudgetLedger, GatewayError, TokenBudgetExceeded
from titan_ai.models import GenerateResponse


class SQLiteBudgetLedger(BudgetLedger):
    def __init__(self, path: Path, limits: Mapping[str, int]) -> None:
        super().__init__(limits)
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS reservations (
                    id TEXT PRIMARY KEY, project TEXT NOT NULL, tokens INTEGER NOT NULL, expires INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS reservations_project ON reservations(project, expires);
                CREATE TABLE IF NOT EXISTS totals (project TEXT PRIMARY KEY, tokens INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS inference (
                    id INTEGER PRIMARY KEY, project TEXT NOT NULL, request_id TEXT NOT NULL,
                    created_at TEXT NOT NULL, model TEXT NOT NULL, backend TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, estimated_cost REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS inference_project ON inference(project, id DESC);
            """)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def _write(self):
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    @staticmethod
    def _used_tokens(connection: sqlite3.Connection, project: str, now: int) -> int:
        return connection.execute("""
            SELECT COALESCE((SELECT tokens FROM totals WHERE project = ?), 0)
                 + COALESCE((SELECT SUM(tokens) FROM reservations WHERE project = ? AND expires > ?), 0)
        """, (project, project, now)).fetchone()[0]

    def reserve(self, project_id: str, tokens: int) -> str:
        if tokens < 0:
            raise ValueError("token reservation must be non-negative")
        identifier = uuid4().hex
        now = int(time.time())
        with self._write() as connection:
            connection.execute("DELETE FROM reservations WHERE expires <= ?", (now,))
            used = self._used_tokens(connection, project_id, now)
            limit = self.limit(project_id)
            if used + tokens > limit:
                raise TokenBudgetExceeded(f"token budget exceeded for project {project_id}: requested={tokens}, remaining={max(limit - used, 0)}")
            connection.execute("INSERT INTO reservations VALUES (?, ?, ?, ?)", (identifier, project_id, tokens, now + 900))
        return identifier

    def refund(self, project_id: str, tokens: int, *, reservation_id: str | None = None) -> None:
        with self._write() as connection:
            connection.execute("DELETE FROM reservations WHERE project = ? AND id = ?", (project_id, reservation_id))

    def settle(self, project_id: str, reserved: int, reservation_id: str | None, response: GenerateResponse) -> None:
        with self._write() as connection:
            removed = connection.execute("DELETE FROM reservations WHERE project = ? AND id = ?", (project_id, reservation_id))
            if removed.rowcount != 1:
                raise GatewayError("the inference reservation expired")
            connection.execute("""
                INSERT INTO totals VALUES (?, ?) ON CONFLICT(project) DO UPDATE SET tokens = tokens + excluded.tokens
            """, (project_id, response.usage.total_tokens))
            connection.execute("""
                INSERT INTO inference (project, request_id, created_at, model, backend, input_tokens, output_tokens, estimated_cost)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                project_id, response.correlation_id, datetime.now(UTC).isoformat(), response.model, response.backend,
                response.usage.input_tokens, response.usage.output_tokens, response.estimated_cost,
            ))

    def usage(self, project_id: str) -> dict[str, int]:
        with closing(self._connect()) as connection:
            used = self._used_tokens(connection, project_id, int(time.time()))
        limit = self.limit(project_id)
        return {"used": used, "limit": limit, "remaining": max(limit - used, 0)}

    def history(self, project_id: str, limit: int) -> list[dict]:
        with closing(self._connect()) as connection:
            rows = connection.execute("""
                SELECT id, request_id, created_at, model, backend, input_tokens, output_tokens, estimated_cost
                FROM inference WHERE project = ? ORDER BY id DESC LIMIT ?
            """, (project_id, limit)).fetchall()
        return [dict(row) for row in rows]
