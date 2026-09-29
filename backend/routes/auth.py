import os
from fastapi import APIRouter, Depends, HTTPException, Request, status
from firebase_admin import auth as firebase_auth
from models.user import (
    PhoneVerifyRequest, UserUpdate, UserResponse, AdminPhoneVerify,
    OtpSendRequest, OtpVerifyRequest,
)
from services import firestore as db
from services import otp
from services import postgres as pg
from dependencies import require_user

router = APIRouter(prefix="/auth", tags=["Auth"])


# ─── Backend-issued OTP ───────────────────────────────────────
# The app no longer uses Firebase Phone Auth to send the SMS (see
# services/otp.py). It calls /otp/send, then /otp/verify, signs in with
# the returned custom token, and continues to /phone-verify as before.
@router.post("/otp/send")
def otp_send(data: OtpSendRequest, request: Request):
    phone = otp.normalize_saudi_mobile(data.phone)
    if not phone:
        raise HTTPException(status_code=400, detail="INVALID_PHONE")
    lang = data.lang if data.lang in ("en", "ar") else "en"
    try:
        otp.send_code(phone, _client_ip(request), lang,
                      fixed_code=_review_numbers().get(phone))
    except otp.OtpError as e:
        raise _otp_http_error(e)
    return {"sent": True}


@router.post("/otp/verify")
def otp_verify(data: OtpVerifyRequest):
    """
    Verify the SMS code and return a Firebase custom token for the phone's
    Firebase user — the SAME uid it had under Firebase Phone Auth, so the
    profile, orders, saved cards and staff record all carry over.
    """
    phone = otp.normalize_saudi_mobile(data.phone)
    if not phone:
        raise HTTPException(status_code=400, detail="INVALID_PHONE")
    try:
        otp.verify_code(phone, data.code.strip())
    except otp.OtpError as e:
        raise _otp_http_error(e)

    uid = _firebase_uid_for_phone(phone)
    token = firebase_auth.create_custom_token(uid)
    return {"custom_token": token.decode()}


def _firebase_uid_for_phone(phone: str) -> str:
    try:
        user = firebase_auth.get_user_by_phone_number(phone)
    except firebase_auth.UserNotFoundError:
        try:
            user = firebase_auth.create_user(phone_number=phone)
        except firebase_auth.PhoneNumberAlreadyExistsError:
            # A parallel request created it first.
            user = firebase_auth.get_user_by_phone_number(phone)
    if user.disabled:
        raise HTTPException(status_code=403, detail="ACCOUNT_DISABLED")
    return user.uid


def _client_ip(request: Request) -> str:
    """
    The caller's IP. On Cloud Run, Google's front end APPENDS the real
    client IP to X-Forwarded-For, so the last entry is the trustworthy one
    (earlier entries can be forged by the client).
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


def _otp_http_error(e: "otp.OtpError") -> HTTPException:
    headers = {"Retry-After": str(e.retry_after)} if e.retry_after else None
    return HTTPException(status_code=e.status, detail=e.code, headers=headers)


def _review_numbers() -> dict:
    """
    Store-review logins: OTP_REVIEW_NUMBERS="+966500000001:123456,…".
    These never get an SMS; the fixed code works (still subject to expiry
    and attempt limits). Staff numbers are refused here, so a guessable
    code can never open the staff screens.
    """
    staff = _allowed_staff_phones()
    numbers = {}
    for entry in os.getenv("OTP_REVIEW_NUMBERS", "").split(","):
        phone, _, code = entry.strip().partition(":")
        phone = otp.normalize_saudi_mobile(phone)
        if not phone or len(code) != 6 or not code.isdigit():
            continue
        if phone in staff:
            print(f"[AUTH] Ignoring review number {otp.mask(phone)}: it is a staff number.")
            continue
        numbers[phone] = code
    return numbers


# ─── Pre-OTP account check ────────────────────────────────────
@router.get("/exists")
def phone_exists(phone: str):
    """
    Lets the login screen check whether a phone number has a customer
    account BEFORE sending an OTP, so no SMS is wasted (and no rate-limit
    burned) on unregistered numbers.

    Unauthenticated by necessity — the caller has no token yet. Response
    is a bare boolean to keep the information exposure minimal.
    """
    normalized = _normalize_phone(phone)
    return {"exists": db.user_exists_by_phone(normalized)}


# ─── Phone OTP Verify (Sign In + Register) ───────────────────
@router.post("/phone-verify")
def phone_verify(data: PhoneVerifyRequest):
    """
    Called after Firebase phone OTP is verified on the client.
    - Verifies the Firebase ID token server-side.
    - If the user exists in Firestore → signs them in (returns user + token).
    - If not and full_name is provided → creates new account.
    - If not and full_name is missing → returns 404 so the app redirects to register.
    """
    # Verify the Firebase ID token
    try:
        decoded = firebase_auth.verify_id_token(data.id_token, clock_skew_seconds=60)
    except Exception as e:
        print(f"[AUTH ERROR] Token verification failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid token: {str(e)}",
        )

    uid = decoded["uid"]
    phone = _phone_of(decoded)

    # Check Firestore
    user_data = db.get_user(uid)

    lang = data.lang if data.lang in ("en", "ar") else "en"

    if not user_data:
        # New user — full_name required
        if not data.full_name or not data.full_name.strip():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="NO_ACCOUNT",
            )
        user_data = db.create_user(uid, {
            "phone": phone,
            "full_name": data.full_name.strip(),
            "fcm_token": None,
            "lang": lang,
        })
    elif data.lang and user_data.get("lang") != lang:
        # Existing user — keep their language preference current
        user_data = db.update_user(uid, {"lang": lang})

    # Sync to PostgreSQL (upsert — safe to call on every login too)
    pg.upsert_customer(uid, user_data.get("phone", ""), user_data.get("full_name", ""))

    return {"user": user_data, "token": data.id_token}


# ─── Get User Profile ─────────────────────────────────────────
@router.get("/users/{user_id}")
def get_user(user_id: str, decoded: dict = Depends(require_user)):
    if decoded["uid"] != user_id and not db.is_staff(decoded["uid"]):
        raise HTTPException(status_code=403, detail="Not allowed.")
    user = db.get_user(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    return {
        "id": user["id"],
        "phone": user.get("phone", ""),
        "full_name": user.get("full_name", ""),
        "fcm_token": user.get("fcm_token"),
        "lang": user.get("lang", "en"),
        "created_at": str(user["created_at"]) if user.get("created_at") else None,
    }


# ─── Update User (FCM token / full name) ─────────────────────
@router.patch("/users/{user_id}")
def update_user(user_id: str, update: UserUpdate, decoded: dict = Depends(require_user)):
    if decoded["uid"] != user_id:
        raise HTTPException(status_code=403, detail="You can only update your own profile.")
    user = db.get_user(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    updated = db.update_user(user_id, update.model_dump(exclude_none=True))
    return {
        "id": updated["id"],
        "phone": updated.get("phone", ""),
        "full_name": updated.get("full_name", ""),
        "fcm_token": updated.get("fcm_token"),
        "lang": updated.get("lang", "en"),
    }


# ─── Delete Account ───────────────────────────────────────────
@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user(user_id: str, decoded: dict = Depends(require_user)):
    """
    Permanently delete a customer account.
    - Requires a valid Firebase ID token whose UID matches user_id, so a
      user can only delete their own account.
    - Removes the Firestore profile document.
    - Removes/anonymizes the PostgreSQL analytics record.
    - Deletes the Firebase Auth user so they can no longer sign in.
    """
    if decoded["uid"] != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only delete your own account.",
        )

    user = db.get_user(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    # Remove the profile + analytics record
    db.delete_user(user_id)
    pg.delete_customer(user_id)

    # Remove saved cards and invalidate their Moyasar tokens (best-effort)
    try:
        from services.moyasar import delete_token
        for card in db.delete_customer_cards(user_id):
            if card.get("token"):
                delete_token(card["token"])
    except Exception as e:
        print(f"[AUTH] Saved-card cleanup failed for {user_id}: {e}")

    # Delete the Firebase Auth account (best-effort — may already be gone)
    try:
        firebase_auth.delete_user(user_id)
    except Exception as e:
        print(f"[AUTH] Firebase delete_user failed for {user_id}: {e}")

    return None


def _phone_of(decoded: dict) -> str:
    """
    The verified phone number behind an ID token. Firebase includes the
    phone_number claim when the user record has one; fall back to the
    record itself so custom-token sign-ins never depend on that.
    """
    phone = decoded.get("phone_number")
    if not phone:
        try:
            phone = firebase_auth.get_user(decoded["uid"]).phone_number
        except Exception as e:
            print(f"[AUTH] Could not load user record for phone: {e}")
    return phone or ""


# ─── Admin Login via Phone OTP ────────────────────────────────
def _normalize_phone(p: str) -> str:
    """Strip spaces/dashes so '+966 5..' and '+9665..' compare equal."""
    return "".join(p.split()).replace("-", "")


def _allowed_staff_phones() -> set:
    """
    Whitelisted staff numbers (normalized).
    Reads STAFF_PHONES (comma-separated list) and falls back to the
    legacy single STAFF_PHONE, so both env var names work.
    """
    raw = os.getenv("STAFF_PHONES") or os.getenv("STAFF_PHONE", "")
    return {_normalize_phone(p) for p in raw.split(",") if p.strip()}


@router.post("/admin/phone-verify")
def verify_admin_phone(data: AdminPhoneVerify):
    """
    Staff login via Firebase phone OTP.
    Verifies the Firebase ID token server-side, then checks the phone
    number against the whitelisted staff numbers (STAFF_PHONES).
    """
    allowed = _allowed_staff_phones()
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Staff phones not configured.",
        )

    try:
        decoded = firebase_auth.verify_id_token(data.id_token, clock_skew_seconds=60)
    except Exception as e:
        print(f"[AUTH ERROR] Admin token verification failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid token: {str(e)}",
        )

    phone = _normalize_phone(_phone_of(decoded))
    if phone not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This number is not authorized for staff access.",
        )

    # Record this user as staff (a /staff/{uid} document). Firestore rules
    # check for that document to grant order-queue access — this takes effect
    # immediately, with no client ID-token refresh required.
    try:
        db.mark_staff(decoded["uid"], phone)
    except Exception as e:
        print(f"[AUTH] Failed to mark staff {decoded['uid']}: {e}")

    return {"success": True}
