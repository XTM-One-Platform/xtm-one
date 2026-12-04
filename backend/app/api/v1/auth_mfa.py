# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Two-factor authentication (TOTP): enrolment, the second step of a sign-in, recovery codes.

Enterprise Edition: enrolling requires a licence. An account already enrolled keeps
being asked for its code, and can still turn it off, whatever the licence says: a
lapsed licence never removes a second factor someone relies on.
"""

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_agentic_ai_licensed
from app.api.v1.auth import MfaStatusResponse, TokenResponse, _build_mfa_state, _build_token
from app.core.database import get_db
from app.core.rate_limit import enforce_rate_limit
from app.core.security import verify_password_async
from app.models.user import User
from app.services.audit import log_audit

if TYPE_CHECKING:
    from app.services.mfa import MfaChallenge

logger = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# TOTP two-factor authentication
#
# Enrollment is deliberately two-phase: ``setup`` mints a secret and hands back
# the QR, ``enable`` only flips ``mfa_enabled`` once a code generated from that
# very secret verifies. Anything less would let a mis-scanned QR — or a user who
# closes the tab halfway — lock an account out of a factor nobody can produce.
#
# Every verification path in this section (``enable``, ``verify``, ``disable``,
# ``recovery-codes``) funnels through ``_verify_second_factor`` so the replay
# guard, the recovery-code branch and the failure audit trail can never drift
# apart between endpoints.
# ---------------------------------------------------------------------------


class MfaSetupResponse(BaseModel):
    """Payload of ``POST /auth/mfa/setup`` — everything needed to enroll.

    ``secret`` is returned in the clear exactly once, here, and only to the
    already-authenticated owner: authenticator apps that cannot use a camera
    (KeePassXC on a desktop, a VM, a locked-down phone) need the manual entry
    key, and there is no second chance to read it later.
    """

    secret: str
    otpauth_uri: str
    qr_code: str
    # Echoed so the enrollment screen can label the manual-entry fields
    # correctly for apps that ask for them (KeePassXC, Aegis, FreeOTP).
    digits: int
    period: int
    algorithm: str


class MfaCodeRequest(BaseModel):
    """A 6-digit TOTP code, or a recovery code, depending on the endpoint."""

    code: str


class MfaVerifyRequest(BaseModel):
    mfa_token: str
    code: str


class MfaDisableRequest(BaseModel):
    """Turning MFA off requires every factor the account actually has.

    For a local account that means both: a password alone would let anyone who
    walks up to an unlocked, already signed-in browser strip the second factor
    and keep long-term access; a code alone would let someone holding only the
    device do it.

    ``password`` is optional because an SSO-only account has none to give. Those
    users confirm with a code alone — the strongest proof they can produce here,
    since re-proving the SSO factor would mean bouncing them through the IdP and
    back, and the session they are already holding is that same proof.
    """

    password: str | None = None
    code: str


class MfaRecoveryCodesResponse(BaseModel):
    recovery_codes: list[str]


async def _load_user_secret(user: User) -> str | None:
    """Decrypt the stored TOTP secret for *user* (``None`` if absent/unreadable)."""
    from app.services.mfa import decrypt_secret

    return decrypt_secret(getattr(user, "mfa_secret", None))


# The 401 detail of a wrong second factor, whichever factor was tried.
MFA_INVALID_CODE_DETAIL = "Invalid verification code. Please try again."


class MfaInvalidCodeError(HTTPException):
    """The 401 of a wrong second factor.

    Still an ``HTTPException`` for the JSON routes; its own type lets a caller
    that answers a wrong code differently from an expired challenge (the MCP
    OAuth consent page keeps the challenge for a retry) tell them apart
    without reading the detail.
    """

    def __init__(self) -> None:
        super().__init__(status_code=401, detail=MFA_INVALID_CODE_DETAIL)


class MfaCompletion(NamedTuple):
    """What ``complete_mfa_challenge`` signed in, and how."""

    user: User
    challenge: "MfaChallenge"
    # The factor that verified (``"totp"`` / ``"recovery"``), or ``None`` when
    # two-factor was turned off while the challenge was in flight and no code
    # was checked. What an audit entry may claim about the second factor.
    factor: str | None

# Audit ``action`` per calling flow. ``action`` is an indexed, filterable field
# in the audit UI; ``details`` is not. Writing a literal "login" here for every
# flow would file a mistyped code during *disable* — or a recovery code spent
# while regenerating — as a login event, which is exactly the noise that would
# drown the signal this feature exists to raise: repeated failed second factors
# during LOGIN, with no matching successful login, is someone holding a password
# but not the device. Mapped to the verb vocabulary ``log_audit`` documents
# rather than a synthetic ``mfa_*`` namespace, since ``entity_type="mfa"``
# already carries that half.
_AUDIT_ACTION_BY_CONTEXT = {
    "login": "login",
    # The MCP OAuth consent page's password sign-in: a login too, told
    # apart from the web app's in ``details``.
    "mcp-oauth": "login",
    "enable": "enable",
    "disable": "disable",
    "recovery-codes": "update",
}


async def _lock_mfa_state(db: AsyncSession, user: User) -> None:
    """Re-read *user* under a row lock held until the caller commits.

    Every route that reads the two-factor state and then writes it takes this
    first, so its preconditions (enabled or not, which secret, which step or
    recovery codes are spent) are checked against the latest committed row and
    no concurrent request can change them before the route commits. Pending
    changes are flushed first so the refresh cannot discard them; taking the
    lock again in the same transaction is a no-op.
    """
    await db.flush()
    await db.refresh(user, with_for_update=True)


async def _verify_second_factor(
    db: AsyncSession,
    user: User,
    code: str,
    *,
    request: Request,
    context: str,
    allow_recovery: bool = True,
) -> str:
    """Verify *code* as a TOTP code or (optionally) a recovery code.

    Returns the factor kind that succeeded (``"totp"`` / ``"recovery"``) and
    persists the associated state — the spent time-step, or the burned recovery
    code — as part of the caller's transaction, which the caller must commit
    before it answers (``get_db`` commits only after the response is sent).
    Raises HTTP 401 on failure, after writing a failure entry to the audit log.

    Both branches return the SAME 401 detail. Distinguishing "wrong code" from
    "that recovery code was already used" would tell an attacker which of the
    two guesses was closer, and telling a user their recovery code is spent is
    not worth handing that out.

    Audit entries are attributed to the calling flow via
    ``_AUDIT_ACTION_BY_CONTEXT`` — see the note there on why the flow belongs in
    ``action`` and not only in ``details``.
    """
    from app.services.mfa import consume_recovery_code, verify_totp

    audit_action = _AUDIT_ACTION_BY_CONTEXT.get(context, "login")

    # A concurrent attempt with the same code waits here and checks it against
    # the step or recovery code this one consumed, never against the state
    # both read before either wrote.
    await _lock_mfa_state(db, user)

    secret = await _load_user_secret(user)
    if secret is not None:
        step = verify_totp(
            secret, code, last_used_step=getattr(user, "mfa_last_used_step", None)
        )
        if step is not None:
            # Persisting the step is what makes the guard real — an observed
            # code stays valid for the rest of its window otherwise.
            user.mfa_last_used_step = step
            await db.flush()
            return "totp"

    if allow_recovery:
        updated = consume_recovery_code(
            getattr(user, "mfa_recovery_codes", None), code
        )
        if updated is not None:
            # Reassign rather than mutate: ``mfa_recovery_codes`` is a plain
            # JSON column with no mutation tracking, so an in-place edit would
            # never be flushed and the code would silently stay spendable.
            user.mfa_recovery_codes = updated
            await db.flush()
            from app.services.mfa import count_unused_recovery_codes

            remaining = count_unused_recovery_codes(updated)
            await log_audit(
                db,
                user=user,
                action=audit_action,
                entity_type="mfa",
                entity_id=user.id,
                entity_name=user.full_name,
                summary=(
                    f"Used a recovery code ({user.email}) — {remaining} remaining"
                ),
                details={"context": context, "recovery_codes_remaining": remaining},
                request=request,
            )
            return "recovery"

    await log_audit(
        db,
        user=user,
        action=audit_action,
        entity_type="mfa",
        entity_id=user.id,
        entity_name=user.full_name,
        summary=f"Failed second-factor verification ({user.email})",
        details={"context": context, "outcome": "invalid_code"},
        request=request,
    )
    # Commit the failure record explicitly: the 401 below aborts the request
    # before ``get_db()``'s closing commit runs, so without this the audit trail
    # would record successes only — precisely the half that needs no alerting.
    await db.commit()
    raise MfaInvalidCodeError()


async def begin_mfa_challenge(
    db: AsyncSession, user: User, *, request: Request, login_method: str
) -> str:
    """Record that *user*'s password was accepted and mint the code challenge.

    The first half of a password sign-in for an account with two-factor
    enabled, shared by ``POST /auth/login`` and the MCP OAuth consent page
    so both withhold the session the same way. ``login_method`` names
    the surface in the audit entry; the challenge itself says ``local``, since
    a password proved the first factor either way.
    """
    from app.services.mfa import create_challenge_token

    # Audited as its own event: an attacker who has the password but not
    # the device produces a trail of these with no matching "Logged in",
    # which is exactly the signal a defender wants to alert on.
    await log_audit(
        db,
        user=user,
        action="login",
        entity_type="mfa",
        entity_id=user.id,
        entity_name=user.full_name,
        summary=f"Password accepted, awaiting second factor ({user.email})",
        details={"login_method": login_method, "stage": "password"},
        request=request,
    )
    # Commit before answering: the get_db teardown only commits after the response is sent.
    await db.commit()
    return create_challenge_token(user.id, method="local")


async def complete_mfa_challenge(
    db: AsyncSession,
    mfa_token: str,
    code: str,
    *,
    request: Request,
    context: str = "login",
) -> MfaCompletion:
    """Check a challenge token plus a code; return the user it signs in.

    The one completion of a two-factor sign-in, behind ``POST /auth/mfa/verify``
    and the MCP OAuth consent page, so a second surface can never hand
    out a credential on a weaker check. Raises HTTP 401 on any failure (a wrong
    code as ``MfaInvalidCodeError``) and 429 past the rate limit. The consumed
    step or recovery code is flushed, not committed: the caller commits before
    it hands anything out.
    """
    await enforce_rate_limit(request, "mfa-verify", limit=10, window_seconds=60)

    from app.services.mfa import MfaChallengeError, decode_challenge_token

    try:
        challenge = decode_challenge_token(mfa_token)
    except MfaChallengeError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    user = await db.get(User, challenge.user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    await _lock_mfa_state(db, user)
    if not user.is_active:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    # A password change between the two halves of the login invalidates the
    # challenge, exactly as it invalidates outstanding session tokens in
    # ``get_current_user_ungated``. Without this a challenge minted with the old
    # password would still complete after a reset. Harmless on the SSO path,
    # where ``password_changed_at`` is NULL for accounts that never had one.
    if (
        user.password_changed_at is not None
        and challenge.issued_at < int(user.password_changed_at.timestamp())
    ):
        raise HTTPException(
            status_code=401, detail="Invalid or expired verification session"
        )
    factor: str | None = None
    if not getattr(user, "mfa_enabled", False):
        # MFA was turned off (or reset by an admin) while the challenge was in
        # flight. The first factor already succeeded, so completing the login is
        # correct — there is simply no second factor left to check.
        logger.info(
            "MFA challenge completed for user %s whose MFA is no longer enabled "
            "— issuing a session on the strength of the first factor alone.",
            user.id,
        )
    else:
        factor = await _verify_second_factor(
            db, user, code, request=request, context=context
        )
    return MfaCompletion(user=user, challenge=challenge, factor=factor)


@router.post("/mfa/setup", response_model=MfaSetupResponse, dependencies=[Depends(require_agentic_ai_licensed)])
async def mfa_setup(
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Begin TOTP enrollment: mint a secret and return the QR to scan.

    Re-callable while enrollment is unconfirmed — a user who lost the tab or
    scanned into the wrong app just starts over, and each call replaces the
    pending secret. Once MFA is active the endpoint refuses: rotating a live
    secret has to go through disable → setup so the user is never left holding a
    device whose codes no longer work.
    """
    from app.services.mfa import (
        TOTP_ALGORITHM,
        TOTP_DIGITS,
        TOTP_PERIOD_SECONDS,
        encrypt_secret,
        generate_secret,
        provisioning_uri,
        qr_data_uri,
    )

    await _lock_mfa_state(db, user)
    if getattr(user, "mfa_enabled", False):
        raise HTTPException(
            status_code=409,
            detail=(
                "Two-factor authentication is already enabled. Disable it first "
                "to enroll a new device."
            ),
        )

    await enforce_rate_limit(
        request, "mfa-setup", limit=10, window_seconds=60, bucket=str(user.id)
    )

    secret = generate_secret()
    user.mfa_secret = encrypt_secret(secret)
    # A fresh secret starts with a clean replay guard, otherwise a step spent
    # against a previous enrollment would reject the first code of this one.
    user.mfa_last_used_step = None
    await db.flush()
    # Committed before the secret leaves: ``enable`` checks the code against
    # the stored secret, so it must not be able to read the previous one.
    await db.commit()

    uri = provisioning_uri(secret, account_name=user.email)
    return MfaSetupResponse(
        secret=secret,
        otpauth_uri=uri,
        qr_code=qr_data_uri(uri),
        digits=TOTP_DIGITS,
        period=TOTP_PERIOD_SECONDS,
        algorithm=TOTP_ALGORITHM,
    )


@router.post("/mfa/enable", response_model=MfaRecoveryCodesResponse, dependencies=[Depends(require_agentic_ai_licensed)])
async def mfa_enable(
    body: MfaCodeRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Confirm enrollment with a live code, then activate MFA.

    Returns the recovery codes — the only time they are ever readable.
    """
    from app.services.mfa import generate_recovery_codes

    await _lock_mfa_state(db, user)
    if getattr(user, "mfa_enabled", False):
        raise HTTPException(
            status_code=409, detail="Two-factor authentication is already enabled."
        )
    if not getattr(user, "mfa_secret", None):
        raise HTTPException(
            status_code=409,
            detail="Start enrollment first (POST /auth/mfa/setup).",
        )

    await enforce_rate_limit(
        request, "mfa-enable", limit=10, window_seconds=60, bucket=str(user.id)
    )

    # ``allow_recovery=False``: no recovery codes exist yet, and the whole point
    # of this call is to prove the *authenticator* was enrolled correctly.
    await _verify_second_factor(
        db, user, body.code, request=request, context="enable", allow_recovery=False
    )

    plaintext, stored = generate_recovery_codes()
    user.mfa_enabled = True
    user.mfa_confirmed_at = datetime.now(UTC)
    user.mfa_recovery_codes = stored
    await db.flush()

    await log_audit(
        db,
        user=user,
        action="enable",
        entity_type="mfa",
        entity_id=user.id,
        entity_name=user.full_name,
        summary=f"Enabled two-factor authentication ({user.email})",
        details={"method": "totp", "recovery_codes_issued": len(plaintext)},
        request=request,
    )
    # Commit before answering (``get_db`` commits after the response): the
    # spent step and the recovery codes handed out must be on record, and it
    # releases the row lock ``_lock_mfa_state`` took.
    await db.commit()
    return MfaRecoveryCodesResponse(recovery_codes=plaintext)


@router.post("/mfa/verify", response_model=TokenResponse)
async def mfa_verify(
    body: MfaVerifyRequest, request: Request, db: AsyncSession = Depends(get_db)
):
    """Exchange a login challenge token plus a code for a real session token.

    The completion step for BOTH login paths: a local password login
    and an OIDC/SAML callback both mint the same challenge, so both finish here.
    The token carries which one it was, purely so the audit entry names it.

    Unauthenticated by design — the caller holds no session yet; that is the
    entire point. The challenge token is what carries "the first factor was
    already proven", and it is scoped so it can do nothing else.
    """
    user, challenge, factor = await complete_mfa_challenge(
        db, body.mfa_token, body.code, request=request
    )

    await log_audit(
        db,
        user=user,
        action="login",
        entity_type="user",
        entity_id=user.id,
        entity_name=user.full_name,
        summary=f"Logged in ({user.email})",
        # False only when two-factor was turned off mid-flight: no code was checked.
        details={"login_method": challenge.method, "mfa": factor is not None},
        request=request,
    )
    # Commit before the session is issued (``get_db`` commits after the
    # response): the consumed step or recovery code must be on record first,
    # or a failed teardown commit would leave the code usable again.
    await db.commit()
    return TokenResponse(access_token=_build_token(user))


@router.post("/mfa/disable", response_model=MfaStatusResponse)
async def mfa_disable(
    body: MfaDisableRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Turn MFA off. Requires the account password AND a valid code."""
    await _lock_mfa_state(db, user)
    if not getattr(user, "mfa_enabled", False):
        raise HTTPException(
            status_code=409, detail="Two-factor authentication is not enabled."
        )

    await enforce_rate_limit(
        request, "mfa-disable", limit=10, window_seconds=60, bucket=str(user.id)
    )

    # Only demand a password from accounts that have one. Checking it first
    # keeps a wrong password from burning a recovery code in the branch below.
    if user.hashed_password and not (
        body.password
        and await verify_password_async(body.password, user.hashed_password)
    ):
        raise HTTPException(status_code=401, detail="Current password is incorrect")

    await _verify_second_factor(db, user, body.code, request=request, context="disable")

    user.mfa_enabled = False
    user.mfa_secret = None
    user.mfa_confirmed_at = None
    user.mfa_last_used_step = None
    user.mfa_recovery_codes = None
    await db.flush()

    await log_audit(
        db,
        user=user,
        action="disable",
        entity_type="mfa",
        entity_id=user.id,
        entity_name=user.full_name,
        summary=f"Disabled two-factor authentication ({user.email})",
        details={"method": "totp"},
        request=request,
    )
    # Commit before answering (``get_db`` commits after the response), which
    # also releases the row lock ``_lock_mfa_state`` took.
    await db.commit()
    return _build_mfa_state(user)


@router.post("/mfa/recovery-codes", response_model=MfaRecoveryCodesResponse)
async def mfa_regenerate_recovery_codes(
    body: MfaCodeRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Issue a fresh set of recovery codes, invalidating the previous one.

    Requires a live TOTP code specifically (``allow_recovery=False``): letting a
    recovery code mint ten more would turn a single leaked code into permanent
    access that survives every rotation.
    """
    from app.services.mfa import generate_recovery_codes

    await _lock_mfa_state(db, user)
    if not getattr(user, "mfa_enabled", False):
        raise HTTPException(
            status_code=409, detail="Two-factor authentication is not enabled."
        )

    await enforce_rate_limit(
        request, "mfa-recovery-codes", limit=5, window_seconds=60, bucket=str(user.id)
    )

    await _verify_second_factor(
        db,
        user,
        body.code,
        request=request,
        context="recovery-codes",
        allow_recovery=False,
    )

    plaintext, stored = generate_recovery_codes()
    user.mfa_recovery_codes = stored
    await db.flush()

    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="mfa",
        entity_id=user.id,
        entity_name=user.full_name,
        summary=f"Regenerated two-factor recovery codes ({user.email})",
        details={"recovery_codes_issued": len(plaintext)},
        request=request,
    )
    # Commit before answering (``get_db`` commits after the response): the
    # previous set must stop working before the new one is shown, and this
    # releases the row lock ``_lock_mfa_state`` took.
    await db.commit()
    return MfaRecoveryCodesResponse(recovery_codes=plaintext)
