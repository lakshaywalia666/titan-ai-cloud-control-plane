"""Project invitations and hashed, expiring bearer credentials."""

from __future__ import annotations

import re
import secrets
import time
from contextlib import closing
from pathlib import Path

from titan_control.auth import AuthenticationError, _bearer_token, _hash_token
from titan_control.domain import Identity, new_id
from titan_control.store import SQLiteStore

ROLES = frozenset({"developer", "viewer"})
SCHEMA = """
CREATE TABLE IF NOT EXISTS team_members (
    project_id TEXT NOT NULL REFERENCES projects(id),
    email TEXT NOT NULL,
    role TEXT NOT NULL,
    subject TEXT,
    PRIMARY KEY (project_id, email)
);
CREATE TABLE IF NOT EXISTS team_credentials (
    id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    subject TEXT NOT NULL,
    project_id TEXT REFERENCES projects(id),
    role TEXT,
    label TEXT,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS team_login_states (
    state_hash TEXT PRIMARY KEY,
    verifier TEXT NOT NULL,
    nonce TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
"""


def normalize_email(email: str) -> str:
    email = email.strip().lower()
    if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ValueError("enter a valid email address")
    return email


class TeamDirectory:
    def __init__(self, store: SQLiteStore | Path) -> None:
        self.store = store if isinstance(store, SQLiteStore) else SQLiteStore(store)
        with closing(self.store._connect()) as connection:
            connection.executescript(SCHEMA)

    def members(self, project_id: str) -> list[dict]:
        with closing(self.store._connect()) as connection:
            rows = connection.execute(
                "SELECT email, role, subject IS NOT NULL AS accepted FROM team_members WHERE project_id = ? ORDER BY email",
                (project_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def invite(self, project_id: str, email: str, role: str, *, actor: str) -> dict:
        email = normalize_email(email)
        if role not in ROLES:
            raise ValueError("role must be viewer or developer")
        with self.store.transaction() as connection:
            row = connection.execute(
                """INSERT INTO team_members (project_id, email, role) VALUES (?, ?, ?)
                   ON CONFLICT(project_id, email) DO UPDATE SET role = excluded.role
                   RETURNING email, role, subject IS NOT NULL AS accepted""",
                (project_id, email, role),
            ).fetchone()
            self.store._audit(connection, actor=actor, action="team:invite", target_type="project", target_id=project_id, outcome="allowed", details={"email": email, "role": role})
        return dict(row)

    def remove(self, project_id: str, email: str, *, actor: str) -> None:
        email = normalize_email(email)
        with self.store.transaction() as connection:
            connection.execute("DELETE FROM team_members WHERE project_id = ? AND email = ?", (project_id, email))
            self.store._audit(connection, actor=actor, action="team:remove", target_type="project", target_id=project_id, outcome="allowed", details={"email": email})

    def begin_login(self) -> tuple[str, str, str]:
        state, verifier, nonce = (secrets.token_urlsafe(48) for _ in range(3))
        now = int(time.time())
        with self.store.transaction() as connection:
            connection.execute("DELETE FROM team_login_states WHERE expires_at <= ?", (now,))
            if connection.execute("SELECT COUNT(*) FROM team_login_states").fetchone()[0] >= 1000:
                raise AuthenticationError("too many active sign-ins; retry in a few minutes")
            connection.execute("INSERT INTO team_login_states VALUES (?, ?, ?, ?)", (_hash_token(state), verifier, nonce, now + 300))
        return state, verifier, nonce

    def consume_login(self, state: str) -> tuple[str, str]:
        with self.store.transaction() as connection:
            row = connection.execute(
                "DELETE FROM team_login_states WHERE state_hash = ? AND expires_at > ? RETURNING verifier, nonce",
                (_hash_token(state), int(time.time())),
            ).fetchone()
        if row is None:
            raise AuthenticationError("sign-in request expired or was already used")
        return row["verifier"], row["nonce"]

    def issue_session(self, *, issuer: str, subject: str, email: str) -> dict:
        email = normalize_email(email)
        subject_id = "oidc:" + _hash_token(f"{issuer}\n{subject}")
        with self.store.transaction() as connection:
            connection.execute(
                "UPDATE team_members SET subject = ? WHERE email = ? AND subject IS NULL",
                (subject_id, email),
            )
            if not self._grants(connection, subject_id):
                raise AuthenticationError("this identity has no project invitation")
            return self._issue(connection, subject=subject_id, expires_at=int(time.time()) + 3600)

    def issue_automation(self, project_id: str, label: str, role: str, hours: int, *, actor: str) -> dict:
        if role not in ROLES or not 1 <= hours <= 720 or not label.strip() or len(label) > 80:
            raise ValueError("token needs a label, viewer/developer role and 1–720 hours of validity")
        with self.store.transaction() as connection:
            credential = self._issue(connection, subject=new_id("automation"), project_id=project_id, role=role, label=label.strip(), expires_at=int(time.time()) + hours * 3600)
            self.store._audit(connection, actor=actor, action="team:issue-token", target_type="project", target_id=project_id, outcome="allowed", details={"token_id": credential["id"], "role": role})
            return credential

    def automation_tokens(self, project_id: str) -> list[dict]:
        with closing(self.store._connect()) as connection:
            rows = connection.execute(
                "SELECT id, label, role, expires_at FROM team_credentials WHERE project_id = ? AND expires_at > ? ORDER BY expires_at DESC",
                (project_id, int(time.time())),
            ).fetchall()
        return [dict(row) for row in rows]

    def revoke_automation(self, project_id: str, token_id: str, *, actor: str) -> None:
        with self.store.transaction() as connection:
            connection.execute("DELETE FROM team_credentials WHERE project_id = ? AND id = ?", (project_id, token_id))
            self.store._audit(connection, actor=actor, action="team:revoke-token", target_type="project", target_id=project_id, outcome="allowed", details={"token_id": token_id})

    def logout(self, authorization: str | None) -> None:
        token = _bearer_token(authorization)
        with self.store.transaction() as connection:
            connection.execute("DELETE FROM team_credentials WHERE token_hash = ? AND project_id IS NULL", (_hash_token(token),))

    def authenticate(self, authorization_header: str | None) -> Identity:
        token = _bearer_token(authorization_header)
        if not token.startswith("titan_") or len(token) > 128:
            raise AuthenticationError("not a team credential")
        with closing(self.store._connect()) as connection:
            row = connection.execute(
                "SELECT subject, project_id, role FROM team_credentials WHERE token_hash = ? AND expires_at > ?",
                (_hash_token(token), int(time.time())),
            ).fetchone()
            if row is None:
                raise AuthenticationError("team credential is invalid or expired")
            grants = ((row["project_id"], row["role"]),) if row["project_id"] else self._grants(connection, row["subject"])
        if not grants:
            raise AuthenticationError("project access was removed")
        return Identity(row["subject"], (), tuple(dict.fromkeys(project for project, _ in grants)), grants)

    @staticmethod
    def _grants(connection, subject: str) -> tuple[tuple[str, str], ...]:
        rows = connection.execute("SELECT project_id, role FROM team_members WHERE subject = ? ORDER BY project_id", (subject,))
        return tuple((row["project_id"], row["role"]) for row in rows)

    @staticmethod
    def _issue(connection, *, subject: str, expires_at: int, project_id: str | None = None, role: str | None = None, label: str | None = None) -> dict:
        token_id = new_id("key")
        token = "titan_" + secrets.token_urlsafe(32)
        connection.execute("DELETE FROM team_credentials WHERE expires_at <= ?", (int(time.time()),))
        connection.execute("INSERT INTO team_credentials VALUES (?, ?, ?, ?, ?, ?, ?)", (token_id, _hash_token(token), subject, project_id, role, label, expires_at))
        return {"id": token_id, "token": token, "expires_at": expires_at}
