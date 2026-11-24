"""Confidential OpenID Connect authorization-code client for team sign-in."""

from __future__ import annotations

import hashlib
import json
import time
from base64 import b64encode, urlsafe_b64encode
from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import quote_plus, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from titan_control.auth import AuthenticationError, _decode_segment
from titan_control.teams import TeamDirectory


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _https_endpoint(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.fragment:
        raise ValueError("identity provider endpoints must use HTTPS")
    return url


def _json_request(url: str, *, payload: dict | None = None, authorization: str | None = None) -> dict:
    request = Request(_https_endpoint(url), headers={"Accept": "application/json"})
    if payload is not None:
        request.data = urlencode(payload).encode("ascii")
        request.add_header("Content-Type", "application/x-www-form-urlencoded")
    if authorization is not None:
        request.add_header("Authorization", authorization)
    try:
        with build_opener(_NoRedirect()).open(request, timeout=8) as response:
            data = response.read(65_537)
        if len(data) > 65_536:
            raise ValueError("identity provider response exceeded the size limit")
        result = json.loads(data)
        if not isinstance(result, dict):
            raise ValueError("identity provider response must be a JSON object")
        return result
    except (OSError, ValueError) as error:
        raise AuthenticationError("identity provider request failed") from error


@dataclass(frozen=True, slots=True)
class OIDCSettings:
    issuer: str
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str

    @classmethod
    def from_environ(cls, source: Mapping[str, str]) -> OIDCSettings | None:
        issuer = source.get("TITAN_OIDC_ISSUER", "")
        if not issuer:
            return None
        _https_endpoint(issuer)
        if urlsplit(issuer).query:
            raise ValueError("TITAN_OIDC_ISSUER must not contain a query string")
        client_id = source.get("TITAN_OIDC_CLIENT_ID", "")
        client_secret = source.get("TITAN_OIDC_CLIENT_SECRET", "")
        redirect_uri = source.get("TITAN_OIDC_REDIRECT_URI", "")
        callback = urlsplit(redirect_uri)
        secure = callback.scheme == "https" or (callback.scheme == "http" and callback.hostname in {"localhost", "127.0.0.1"})
        if not client_id or not client_secret or not secure or not callback.hostname or callback.username or callback.password or callback.query or callback.fragment:
            raise ValueError("OIDC requires a client ID, client secret and an HTTPS or loopback portal callback URL")
        return cls(issuer, client_id, client_secret, redirect_uri)

    @property
    def origin(self) -> str:
        callback = urlsplit(self.redirect_uri)
        return f"{callback.scheme}://{callback.netloc}"


class OIDCLogin:
    def __init__(self, settings: OIDCSettings, teams: TeamDirectory) -> None:
        self.settings = settings
        self.teams = teams

    def _metadata(self) -> dict:
        document = _json_request(self.settings.issuer.rstrip("/") + "/.well-known/openid-configuration")
        if document.get("issuer") != self.settings.issuer:
            raise AuthenticationError("identity provider issuer does not match configuration")
        for name in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint"):
            _https_endpoint(str(document.get(name, "")))
        return document

    def begin(self) -> dict:
        metadata = self._metadata()
        state, verifier, nonce = self.teams.begin_login()
        challenge = urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        endpoint = metadata["authorization_endpoint"]
        parameters = urlencode({
            "client_id": self.settings.client_id, "response_type": "code", "scope": "openid email",
            "redirect_uri": self.settings.redirect_uri, "state": state, "nonce": nonce,
            "code_challenge": challenge, "code_challenge_method": "S256",
        })
        return {"url": endpoint + ("&" if urlsplit(endpoint).query else "?") + parameters, "state": state}

    def complete(self, *, code: str, state: str) -> dict:
        if not 1 <= len(code) <= 4096 or not 1 <= len(state) <= 128:
            raise AuthenticationError("sign-in code or state is invalid")
        verifier, nonce = self.teams.consume_login(state)
        metadata = self._metadata()
        payload = {"grant_type": "authorization_code", "redirect_uri": self.settings.redirect_uri, "code": code, "code_verifier": verifier}
        auth_methods = metadata.get("token_endpoint_auth_methods_supported", ["client_secret_basic"])
        if "client_secret_basic" in auth_methods:
            credentials = f"{quote_plus(self.settings.client_id)}:{quote_plus(self.settings.client_secret)}"
            authorization = "Basic " + b64encode(credentials.encode("ascii")).decode("ascii")
        elif "client_secret_post" in auth_methods:
            payload.update(client_id=self.settings.client_id, client_secret=self.settings.client_secret)
            authorization = None
        else:
            raise AuthenticationError("identity provider requires an unsupported token exchange method")
        tokens = _json_request(metadata["token_endpoint"], payload=payload, authorization=authorization)
        subject = self._subject(tokens.get("id_token"), nonce)
        access_token = tokens.get("access_token")
        if str(tokens.get("token_type", "")).lower() != "bearer" or not isinstance(access_token, str) or not access_token or any(character.isspace() for character in access_token):
            raise AuthenticationError("identity provider did not issue a bearer access token")
        userinfo = _json_request(metadata["userinfo_endpoint"], authorization=f"Bearer {access_token}")
        if userinfo.get("sub") != subject or userinfo.get("email_verified") is not True or not isinstance(userinfo.get("email"), str):
            raise AuthenticationError("a matching identity with a verified email is required")
        return self.teams.issue_session(issuer=self.settings.issuer, subject=subject, email=userinfo["email"])

    def _subject(self, token: object, nonce: str) -> str:
        # Only accept the token returned directly by the configured HTTPS token endpoint.
        # OIDC Core 3.1.3.7 permits TLS server authentication for this exchange.
        try:
            header, payload, signature = str(token).split(".")
            algorithm = json.loads(_decode_segment(header))["alg"]
            if algorithm not in {"RS256", "ES256", "PS256", "EdDSA"} or not _decode_segment(signature):
                raise ValueError("unsupported ID token algorithm")
            claims = json.loads(_decode_segment(payload))
            now = int(time.time())
            audience = claims["aud"]
            if (
                claims["iss"] != self.settings.issuer
                or audience not in (self.settings.client_id, [self.settings.client_id])
                or claims.get("azp", self.settings.client_id) != self.settings.client_id
                or claims.get("nonce") != nonce
                or type(claims["exp"]) is not int or claims["exp"] <= now
                or type(claims["iat"]) is not int or not now - 600 <= claims["iat"] <= now + 60
                or not isinstance(claims["sub"], str) or not 1 <= len(claims["sub"]) <= 255
            ):
                raise ValueError("invalid ID token claims")
            return claims["sub"]
        except (KeyError, TypeError, ValueError) as error:
            raise AuthenticationError("identity provider ID token is invalid") from error
