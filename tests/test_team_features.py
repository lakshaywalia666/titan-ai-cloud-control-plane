from __future__ import annotations

import json
import tempfile
import time
import unittest
from base64 import urlsafe_b64encode
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from titan_control.auth import AuthenticationError
from titan_control.domain import Identity
from titan_control.oidc import OIDCLogin, OIDCSettings
from titan_control.policy import PolicyEngine
from titan_control.service import ControlPlane
from titan_control.store import SQLiteStore
from titan_control.teams import TeamDirectory


class TeamTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        store = SQLiteStore(Path(temporary.name) / "control.db")
        self.teams = TeamDirectory(store)
        control = ControlPlane(store)
        admin = Identity("admin", ("admin",))
        self.projects = [control.create_project(identity=admin, name=name, idempotency_key=f"team-project-{name}").id for name in ("alpha", "beta")]

    def test_project_roles_are_independent_and_revocable(self) -> None:
        first, second = self.projects
        self.teams.invite(first, "dev@example.test", "developer", actor="admin")
        self.teams.invite(second, "dev@example.test", "viewer", actor="admin")
        session = self.teams.issue_session(issuer="https://login.example.test", subject="user-1", email="dev@example.test")
        bearer = "Bearer " + session["token"]
        policy = PolicyEngine()
        identity = self.teams.authenticate(bearer)
        self.assertTrue(policy.decide(identity, "resource:create", first).allowed)
        self.assertFalse(policy.decide(identity, "resource:create", second).allowed)
        self.assertTrue(policy.decide(identity, "resource:list", second).allowed)
        with self.assertRaises(AuthenticationError):
            self.teams.issue_session(issuer="https://login.example.test", subject="other-user", email="dev@example.test")
        self.teams.remove(first, "dev@example.test", actor="admin")
        self.assertEqual((second,), self.teams.authenticate(bearer).project_ids)
        self.teams.logout(bearer)
        with self.assertRaises(AuthenticationError):
            self.teams.authenticate(bearer)

    def test_automation_tokens_are_project_scoped_and_revocable(self) -> None:
        first, second = self.projects
        credential = self.teams.issue_automation(first, "pipeline", "developer", 1, actor="admin")
        token = "Bearer " + credential["token"]
        self.assertEqual((first,), self.teams.authenticate(token).project_ids)
        self.assertNotIn("token", self.teams.automation_tokens(first)[0])
        self.teams.revoke_automation(second, credential["id"], actor="admin")
        self.assertEqual((first,), self.teams.authenticate(token).project_ids)
        self.teams.revoke_automation(first, credential["id"], actor="admin")
        with self.assertRaises(AuthenticationError):
            self.teams.authenticate(token)

    def test_oidc_exchanges_one_code_with_pkce_nonce_and_verified_email(self) -> None:
        issuer = "https://login.example.test"
        settings = OIDCSettings(issuer, "titan", "test-client-secret", "http://127.0.0.1:3000/")
        self.teams.invite(self.projects[0], "dev@example.test", "developer", actor="admin")
        metadata = {"issuer": issuer, **{f"{name}_endpoint": f"{issuer}/{name}" for name in ("authorization", "token", "userinfo")}}
        login = OIDCLogin(settings, self.teams)
        with patch("titan_control.oidc._json_request", return_value=metadata):
            start = login.begin()
        parameters = parse_qs(urlsplit(start["url"]).query)
        self.assertEqual(["S256"], parameters["code_challenge_method"])
        now = int(time.time())
        claims = {"iss": issuer, "aud": "titan", "sub": "user", "nonce": parameters["nonce"][0], "iat": now, "exp": now + 300}
        segments = [json.dumps({"alg": "RS256"}).encode(), json.dumps(claims).encode(), b"trusted-TLS-test-fixture"]
        token = ".".join(urlsafe_b64encode(segment).rstrip(b"=").decode() for segment in segments)
        with patch("titan_control.oidc._json_request", side_effect=[metadata, {"id_token": token, "token_type": "Bearer", "access_token": "provider-token"}, {"sub": "user", "email": "dev@example.test", "email_verified": True}]) as request:
            result = login.complete(code="test-code", state=start["state"])
        self.assertIn("code_verifier", request.call_args_list[1].kwargs["payload"])
        self.assertEqual((self.projects[0],), self.teams.authenticate("Bearer " + result["token"]).project_ids)
        with self.assertRaises(AuthenticationError):
            login.complete(code="test-code", state=start["state"])
