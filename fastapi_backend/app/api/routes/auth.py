from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request

from app.api.dependencies import client_ip, extract_bearer_token, get_auth_payload, get_container
from app.domain.users import ActionTokenPurpose
from app.schemas.auth import (
    AuthMeResponse,
    AuthResponse,
    LoginRequest,
    LogoutResponse,
    StreamTicketResponse,
)
from app.schemas.users import (
    AcceptInvitationRequest,
    ActionTokenRequest,
    ChangePasswordRequest,
    PasswordResetConfirmRequest,
    PasswordResetRequest,
)
from app.services.container import AppContainer


router = APIRouter(prefix="/auth", tags=["auth"])


# --- sessions -------------------------------------------------------------------


@router.post("/login", response_model=AuthResponse)
async def login(
    request: Request,
    payload: LoginRequest,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    container.login_rate_limiter.check(
        client_ip(
            request,
            container.settings.trusted_proxy_count,
            container.settings.trusted_proxy_ips,
            container.settings.trusted_client_ip_header,
        )
    )
    result = await container.auth.authenticate(payload.username, payload.password)
    if not result:
        # One message for every refusal — unknown account, not yet activated,
        # disabled, wrong password — so the endpoint cannot enumerate accounts.
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    return result


@router.get("/me", response_model=AuthMeResponse)
async def me(request: Request, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    token = extract_bearer_token(request)
    payload = await container.auth.verify_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Authentication required.")
    return {
        "userId": payload["sub"],
        "username": payload["username"],
        "role": payload["role"],
        "displayName": payload.get("displayName") or "",
        "email": payload.get("email") or "",
        "expiresAt": payload["expiresAt"],
    }


@router.get("/stream-ticket", response_model=StreamTicketResponse)
async def stream_ticket(request: Request, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    """Mint a short-lived ticket for SSE/media URLs (requires a valid bearer token).

    Stamped with the caller's own bearer ``tokenId`` and expiry so the ticket
    dies with that bearer instead of outliving it — see
    ``AuthService.issue_stream_ticket``.
    """
    payload = get_auth_payload(request)
    if not payload:
        raise HTTPException(status_code=401, detail="Authentication required.")
    parent_token_id = str(payload.get("tokenId") or "") or None
    ticket = await container.auth.issue_stream_ticket(
        str(payload["sub"]),
        token_version=int(payload.get("tokenVersion") or 0),
        parent_token_id=parent_token_id,
        parent_expires_at=payload["expiresAt"],
    )
    if ticket is None:
        raise HTTPException(status_code=401, detail="Authentication required.")
    return ticket


@router.post("/logout", response_model=LogoutResponse)
async def logout(request: Request, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    """Server-side logout: revoke the presented token so it cannot be reused."""
    revoked = await container.auth.revoke_token(extract_bearer_token(request))
    return {"revoked": revoked}


@router.post("/password", response_model=AuthResponse)
async def change_password(
    request: Request,
    payload: ChangePasswordRequest,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    """Change the signed-in account's own password.

    Every other session the account holds ends (the token version moves); the
    response carries a fresh token so *this* one continues without a new
    sign-in.

    The current password is a guess like any at the sign-in form, so it is
    throttled at the same rate, counted per bearer token: a stolen token is no
    faster a way to learn the password than the login screen, and its guesses
    cannot spend the owner's own session's budget, so the owner can still
    change the password and end it. Minting another token takes the password.
    """
    actor = get_auth_payload(request)
    if not actor:
        raise HTTPException(status_code=401, detail="Authentication required.")
    account_id = str(actor["sub"])
    container.password_change_rate_limiter.check(f"{account_id}:{actor.get('tokenId') or ''}")
    return await container.user_admin.change_own_password(
        account_id,
        current_password=payload.currentPassword,
        new_password=payload.newPassword,
    )


# --- emailed links ----------------------------------------------------------------
#
# Reachable without a session (see OPEN_ACTION_TOKEN_PATHS): the person following an
# invitation has no account yet, and the one resetting a password has lost the
# way into theirs. The token is the credential, and a per-IP throttle stands in
# front of every one of these.
#
# The token travels in the JSON body, never in the path: a path is written
# verbatim to uvicorn's access log and to any reverse proxy's, and a live
# invitation there is an account anyone reading the log could claim. The
# emailed link keeps it in the URL fragment (#/accept-invite/<token>), which
# a browser never sends; the screen reads it from there and posts it.


def _throttle(request: Request, container: AppContainer) -> None:
    container.token_rate_limiter.check(
        client_ip(
            request,
            container.settings.trusted_proxy_count,
            container.settings.trusted_proxy_ips,
            container.settings.trusted_client_ip_header,
        )
    )


@router.post("/invitations/describe")
async def describe_invitation(
    payload: ActionTokenRequest, request: Request, container: AppContainer = Depends(get_container)
) -> dict[str, object]:
    """Whose invitation this is and whether it still works — what the screen
    shows before asking for a password. Always 200: an unusable link is an
    answer, not an error."""
    _throttle(request, container)
    description = await container.user_admin.describe_token(payload.token, ActionTokenPurpose.INVITE)
    return description.to_public()


@router.post("/invitations/accept")
async def accept_invitation(
    payload: AcceptInvitationRequest,
    request: Request,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    """Set the first password and activate the account. No session is issued:
    the person signs in normally next, which is also how the screen confirms
    the password they chose actually works."""
    _throttle(request, container)
    user = await container.user_admin.accept_invitation(
        payload.token, password=payload.password, display_name=payload.displayName
    )
    return {"ok": True, "username": user["username"], "email": user["email"]}


@router.post("/password-reset/request")
async def request_password_reset(
    payload: PasswordResetRequest,
    request: Request,
    background: BackgroundTasks,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    """Always the same answer, whatever the identifier names. If it names an
    account with an address, that mailbox gets a link.

    The identifier is looked up only after the answer is sent: any work that
    depends on it (the lookup, a token, the email) would otherwise show in the
    response time and tell a caller which addresses have accounts."""
    _throttle(request, container)
    background.add_task(container.user_admin.request_password_reset, payload.identifier)
    return {"ok": True, "message": "If that account exists, an email with a reset link is on its way."}


@router.post("/password-reset/describe")
async def describe_password_reset(
    payload: ActionTokenRequest, request: Request, container: AppContainer = Depends(get_container)
) -> dict[str, object]:
    _throttle(request, container)
    description = await container.user_admin.describe_token(payload.token, ActionTokenPurpose.PASSWORD_RESET)
    return description.to_public()


@router.post("/password-reset/confirm")
async def confirm_password_reset(
    payload: PasswordResetConfirmRequest,
    request: Request,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    _throttle(request, container)
    user = await container.user_admin.reset_password(payload.token, password=payload.password)
    return {"ok": True, "username": user["username"]}
