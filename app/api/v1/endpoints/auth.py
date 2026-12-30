from __future__ import annotations

from fastapi import BackgroundTasks, APIRouter, Depends, HTTPException, Request, status

import hashlib
import secrets
from pydantic import BaseModel, Field
from app.core.security import hash_password
from app.services.email import EmailMessage
from app.api.dependencies import get_auth_service, get_current_user
from app.schemas.auth import (
    AnonymousAuthRequest,
    AnonymousConvertRequest,
    AnonymousRestoreRequest,
    AuthResponse,
    ChangePasswordRequest,
    GoogleAuthRequest,
    LoginRequest,
    PublicUser,
    RefreshRequest,
    RegisterRequest,
    UpdateProfileRequest,
)
from app.services.auth import (
    AuthError,
    AuthService,
    DuplicateEmailError,
    InvalidCredentialsError,
    InvalidProfileUpdateError,
    InvalidRoleError,
    InvalidTokenError,
    StoredUser,
    UserNotFoundError,
)

router = APIRouter(prefix="/auth", tags=["auth"])


def _session_to_response(session) -> AuthResponse:
    return AuthResponse(
        user=session.user.to_public_user(),
        access_token=session.access_token,
        refresh_token=session.refresh_token,
        token_type=session.token_type,
        expires_in_seconds=session.expires_in_seconds,
        refresh_expires_in_seconds=session.refresh_expires_in_seconds,
    )


class RecoveryEmail(BaseModel):
    email: str = Field(min_length=5, max_length=254)


class PasswordReset(BaseModel):
    token: str = Field(min_length=40, max_length=128)
    password: str = Field(min_length=8, max_length=128)


def _send_reset(state, email: str):
    value = secrets.token_urlsafe(32)
    digest = hashlib.sha256(value.encode()).hexdigest()
    with state.db_pool.connection() as conn:
        recipient = conn.execute("""
            INSERT INTO password_resets (user_id, digest, expires_at)
            SELECT id, %s, now() + interval '20 minutes' FROM users
            WHERE email=%s AND is_deleted=0 AND is_anonymous=0
            ON CONFLICT (user_id) DO UPDATE SET digest=EXCLUDED.digest, expires_at=EXCLUDED.expires_at
            WHERE password_resets.expires_at < now() + interval '19 minutes'
            RETURNING user_id
        """, (digest, email)).fetchone()
    if recipient:
        link = state.settings.frontend_url.rstrip("/") + "/forgot-password#token=" + value
        state.email_service.send_private(EmailMessage(
            to=email, subject="Reset your Sakhi AI password",
            body_text=f"Use this link within 20 minutes to reset your password. {link}",
        ))


@router.post("/forgot-password")
def forgot_password(payload: RecoveryEmail, request: Request, background: BackgroundTasks):
    state = request.app.state
    if not state.email_service.can_send_private:
        raise HTTPException(503, "Password recovery email is currently unavailable.")
    background.add_task(_send_reset, state, payload.email.strip().lower())
    return {"message": "If the account exists, a reset link will be sent."}


@router.post("/reset-password", status_code=204)
def reset_password(payload: PasswordReset, request: Request) -> None:
    if len(payload.password.strip()) < 8:
        raise HTTPException(422, "Use at least eight characters.")
    digest = hashlib.sha256(payload.token.encode()).hexdigest()
    with request.app.state.db_pool.connection() as conn, conn.transaction():
        row = conn.execute("DELETE FROM password_resets WHERE digest=%s AND expires_at > now() "
                           "RETURNING user_id", (digest,)).fetchone()
        if not row:
            raise HTTPException(400, "Invalid or expired reset link.")
        conn.execute("UPDATE users SET password_hash=%s, session_version=session_version+1 WHERE id=%s",
                     (hash_password(payload.password.strip()), row[0]))


@router.post("/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
def register(
    payload: RegisterRequest,
    auth_service: AuthService = Depends(get_auth_service),
) -> AuthResponse:
    try:
        session = auth_service.register_user(
            name=payload.name,
            email=payload.email,
            password=payload.password,
            role=payload.role,
            preferred_language=payload.preferred_language or "english",
        )
    except DuplicateEmailError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except InvalidRoleError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return _session_to_response(session)


@router.post("/login", response_model=AuthResponse)
def login(
    payload: LoginRequest,
    auth_service: AuthService = Depends(get_auth_service),
) -> AuthResponse:
    try:
        session = auth_service.login_user(email=payload.email, password=payload.password)
    except InvalidCredentialsError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc

    return _session_to_response(session)


@router.post("/google", response_model=AuthResponse)
def google_auth(
    payload: GoogleAuthRequest,
    auth_service: AuthService = Depends(get_auth_service),
) -> AuthResponse:
    try:
        session = auth_service.login_or_register_google(
            credential=payload.credential,
        )
    except AuthError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return _session_to_response(session)


@router.post("/refresh", response_model=AuthResponse)
def refresh(
    payload: RefreshRequest,
    auth_service: AuthService = Depends(get_auth_service),
) -> AuthResponse:
    try:
        session = auth_service.refresh_session(refresh_token=payload.refresh_token)
    except InvalidTokenError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc

    return _session_to_response(session)


@router.post("/anonymous", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
def create_anonymous_session(
    payload: AnonymousAuthRequest = AnonymousAuthRequest(),
    auth_service: AuthService = Depends(get_auth_service),
) -> AuthResponse:
    """
    Sakhi AI Anonymous Mode.
    Creates a private session decoupled from user identity with zero personal identifiers.
    Returns standard access & refresh JWT tokens and a private recovery key.
    """
    session = auth_service.create_anonymous_session(
        preferred_language=payload.preferred_language,
    )
    return _session_to_response(session)


@router.post("/anonymous/restore", response_model=AuthResponse)
def restore_anonymous_session(
    payload: AnonymousRestoreRequest,
    auth_service: AuthService = Depends(get_auth_service),
) -> AuthResponse:
    """
    Restore an existing anonymous health session on any device using the private recovery key.
    """
    try:
        session = auth_service.restore_anonymous_session(recovery_key=payload.recovery_key)
    except InvalidCredentialsError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc

    return _session_to_response(session)


@router.post("/anonymous/convert", response_model=AuthResponse)
def convert_anonymous_session(
    payload: AnonymousConvertRequest,
    current_user: StoredUser = Depends(get_current_user),
    auth_service: AuthService = Depends(get_auth_service),
) -> AuthResponse:
    """
    Convert an active anonymous tracking session into a permanent email account,
    retaining all logged menstrual cycles, symptoms, and health plans.
    """
    if not current_user.is_anonymous:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The active account is already registered and cannot be converted.",
        )

    try:
        session = auth_service.convert_anonymous_session(
            user_id=current_user.id,
            email=payload.email,
            password=payload.password,
            name=payload.name,
        )
    except DuplicateEmailError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (AuthError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return _session_to_response(session)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    request: Request,
    payload: RefreshRequest | None = None,
    auth_service: AuthService = Depends(get_auth_service),
) -> None:
    """Revoke a valid session pair, including refresh after access expiry."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    owner = None
    if scheme.lower() == "bearer" and token.strip():
        try:
            owner = auth_service.resolve_current_user(access_token=token.strip())
        except InvalidTokenError:
            pass
    refreshed = None
    if payload:
        try:
            refreshed = auth_service.resolve_current_user(refresh_token=payload.refresh_token, token_type="refresh")
        except InvalidTokenError:
            pass
    if not owner and not refreshed:
        raise HTTPException(401, "Valid authentication is required.")
    if owner:
        auth_service.logout(access_token=token.strip())
    if payload and refreshed and (not owner or owner.id == refreshed.id):
        auth_service.logout(access_token=payload.refresh_token)


@router.get("/me", response_model=PublicUser)
def me(current_user: StoredUser = Depends(get_current_user)) -> PublicUser:
    return current_user.to_public_user()


@router.patch("/me", response_model=PublicUser)
def update_me(
    payload: UpdateProfileRequest,
    current_user: StoredUser = Depends(get_current_user),
    auth_service: AuthService = Depends(get_auth_service),
) -> PublicUser:
    try:
        user = auth_service.update_profile(
            user_id=current_user.id,
            name=payload.name,
            preferred_language=payload.preferred_language,
        )
    except InvalidProfileUpdateError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except UserNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return user.to_public_user()


@router.post("/me/change-password", status_code=status.HTTP_204_NO_CONTENT)
def change_password(
    payload: ChangePasswordRequest,
    current_user: StoredUser = Depends(get_current_user),
    auth_service: AuthService = Depends(get_auth_service),
) -> None:
    """Change the authenticated user's password. Returns 204 on success."""
    try:
        auth_service.change_password(
            user_id=current_user.id,
            current_password=payload.current_password,
            new_password=payload.new_password,
        )
    except InvalidCredentialsError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except InvalidProfileUpdateError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except UserNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete("/me", status_code=status.HTTP_204_NO_CONTENT)
def delete_account(
    current_user: StoredUser = Depends(get_current_user),
    auth_service: AuthService = Depends(get_auth_service),
) -> None:
    """
    Permanently delete the authenticated user's account and all associated data.
    This action is irreversible. Returns 204 on success.
    """
    try:
        auth_service.delete_user(user_id=current_user.id)
    except UserNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
