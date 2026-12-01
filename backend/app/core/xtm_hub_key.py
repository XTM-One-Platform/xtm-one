# SPDX-License-Identifier: Apache-2.0

"""The Ed25519 key XTM One signs its XTM Hub assertions with.

Derived from ``SECRET_KEY`` (HKDF on ``xtmone:xtm-hub:platform-assertion::v<version>``),
never stored; a new ``SECRET_KEY`` or ``PlatformSettings.xtm_hub_key_version``
gives a new key, which the Hub learns only through a new registration. No key
while ``SECRET_KEY`` is guessable. Telling the admin when the key no longer
matches the registered one comes with the code that signs the Hub calls.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import secret_key_is_guessable
from app.core.xtm_auth import _hkdf_derive
from app.models.platform_settings import XTM_HUB_DEFAULT_KEY_VERSION, PlatformSettings

#: The identifier XTM One registers under on the Hub (``platformIdentifier``),
#: carried by every assertion as ``identifier``.
PLATFORM_IDENTIFIER = "xtmone"

#: The HTTP header an assertion travels in.
ASSERTION_HEADER = "XTM-Hub-Platform-Assertion"
#: The ``typ`` of every assertion's header: it names what the JWT is for, so a
#: JWT made for another use is never taken for an assertion.
ASSERTION_TYPE = "xtm-hub-platform+jwt"
#: The ``aud`` of every assertion: a constant, not a URL, because the URL a
#: platform reaches the Hub on differs between deployments.
ASSERTION_AUDIENCE = "xtm-hub"
#: How long an assertion lives: one call, its ``jti`` single-use on the Hub.
ASSERTION_TTL = timedelta(seconds=60)

#: The key version an instance starts at (``PlatformSettings.xtm_hub_key_version``).
DEFAULT_KEY_VERSION = XTM_HUB_DEFAULT_KEY_VERSION

_LABEL = "xtmone:xtm-hub:platform-assertion"

#: The characters of a request path (RFC 3986 ``path-abempty``); no ``?``, ``#`` or ``\``.
_REQUEST_PATH_RE = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*")
#: Percent-encodings the Hub could read as another path than the one signed: ``/``, ``\`` and ``.``.
_AMBIGUOUS_ESCAPE_RE = re.compile(r"%(?:2f|5c|2e)", re.IGNORECASE)


def _is_request_path(htu: str) -> bool:
    r"""Whether *htu* is a plain request path: the exact string the Hub compares, with nothing to normalise.

    A leading ``//`` names a host, and a ``.`` or ``..`` segment or an
    encoded ``/``, ``\`` or ``.`` is a path two readers can resolve differently.
    """
    if not _REQUEST_PATH_RE.fullmatch(htu) or htu.startswith("//") or _AMBIGUOUS_ESCAPE_RE.search(htu):
        return False
    return not any(segment in (".", "..") for segment in htu.split("/"))


class XtmHubKeyUnavailableError(RuntimeError):
    """No key can be derived: ``SECRET_KEY`` is guessable. ``str()`` is safe to show an admin."""


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class XtmHubKey:
    """One version of the instance's Hub key pair."""

    version: int
    kid: str
    public_key_raw: bytes
    _private_key: Ed25519PrivateKey = field(repr=False)

    def public_jwk(self) -> dict[str, str]:
        """The public JWK sent to the Hub: never the private part."""
        return {
            "kty": "OKP",
            "crv": "Ed25519",
            "x": _b64url(self.public_key_raw),
            "kid": self.kid,
            "alg": "EdDSA",
            "use": "sig",
        }

    def sign_assertion(self, platform_id: uuid.UUID | str, *, htu: str | None = None) -> str:
        """A fresh assertion for one Hub call, as *platform_id*.

        Header ``{alg: EdDSA, kid, typ: xtm-hub-platform+jwt}``; claims ``iss``
        (the platform id), ``aud`` (``xtm-hub``), ``iat``, ``exp`` (``iat`` +
        60 seconds), a unique ``jti`` the Hub refuses to see twice, and
        ``identifier``. *htu*, for a download only, is the request path the
        assertion is good for: a path, never a host or a query string.
        """
        if htu is not None and not _is_request_path(htu):
            raise ValueError(
                "An assertion's htu is a request path: /..., without a host, a query, a fragment, "
                "a backslash, a dot segment or an encoded slash"
            )
        now = datetime.now(UTC).replace(microsecond=0)
        payload: dict[str, Any] = {
            "iss": str(platform_id),
            "aud": ASSERTION_AUDIENCE,
            "iat": now,
            "exp": now + ASSERTION_TTL,
            "jti": str(uuid.uuid4()),
            "identifier": PLATFORM_IDENTIFIER,
        }
        if htu is not None:
            payload["htu"] = htu
        return jwt.encode(
            payload,
            self._private_key,
            algorithm="EdDSA",
            headers={"kid": self.kid, "typ": ASSERTION_TYPE},
        )


def _jwk_thumbprint(public_key_raw: bytes) -> str:
    """The RFC 7638 thumbprint of an Ed25519 public key (RFC 8037), base64url."""
    members = {"crv": "Ed25519", "kty": "OKP", "x": _b64url(public_key_raw)}
    canonical = json.dumps(members, separators=(",", ":"), sort_keys=True).encode("ascii")
    return _b64url(hashlib.sha256(canonical).digest())


def derive_key(version: int) -> XtmHubKey:
    """The instance's Hub key at *version*, derived from ``SECRET_KEY``.

    The same version always gives the same key, on every replica; another
    version gives another key and ``kid`` (the key's RFC 7638 thumbprint).
    """
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError(f"The XTM Hub key version must be a positive integer, got {version!r}")
    secret = settings.secret_key
    if secret_key_is_guessable(secret):
        raise XtmHubKeyUnavailableError(
            "XTM One has no XTM Hub signing key while SECRET_KEY is guessable: "
            "set SECRET_KEY to a random string of at least 32 characters."
        )
    seed = _hkdf_derive(secret.encode("utf-8"), info=f"{_LABEL}::v{version}".encode("ascii"))
    private_key = Ed25519PrivateKey.from_private_bytes(seed)
    public_key_raw = private_key.public_key().public_bytes(encoding=Encoding.Raw, format=PublicFormat.Raw)
    return XtmHubKey(
        version=version,
        kid=_jwk_thumbprint(public_key_raw),
        public_key_raw=public_key_raw,
        _private_key=private_key,
    )


async def key_version(db: AsyncSession) -> int:
    """The instance setting ``xtm_hub_key_version`` (1 before the settings row exists)."""
    stored = await db.scalar(select(PlatformSettings.xtm_hub_key_version).limit(1))
    return DEFAULT_KEY_VERSION if stored is None else int(stored)


async def instance_key(db: AsyncSession) -> XtmHubKey:
    """The instance's Hub key at its configured version."""
    return derive_key(await key_version(db))
