"""
Backend-issued phone OTP — replaces the SMS step of Firebase Phone Auth.

Firebase's own SMS sending began rejecting this project's requests
("Error code: 39", an anti-abuse block Firebase support can't lift), so
the backend now generates the code, sends it through Unifonic, verifies
it, and the auth route mints a Firebase custom token. The app signs in
with signInWithCustomToken, so UIDs, ID tokens and Firestore rules are
all unchanged.

Codes are stored salted + hashed in Firestore (otp_codes/{phone}), expire
after 5 minutes and allow 5 wrong guesses. Sends are rate-limited per
phone, per IP, and by a global daily cap — the cost safety net.

If UNIFONIC_APP_SID isn't set, sending fails with SMS_NOT_CONFIGURED —
unless OTP_DEV_LOG_CODES=1, which prints codes to the log instead (local
development only; never set it on Cloud Run).
"""

import hashlib
import hmac
import os
import re
import secrets
from datetime import timedelta

import httpx
from google.cloud import firestore as gcf

from firebase.config import get_firestore
from services.firestore import now

OTP_CODES  = "otp_codes"
OTP_LIMITS = "otp_limits"

UNIFONIC_URL = "https://el.cloud.unifonic.com/rest/SMS/messages"

CODE_TTL             = timedelta(minutes=5)
RESEND_COOLDOWN      = timedelta(seconds=60)
MAX_ATTEMPTS         = 5
PHONE_SENDS_PER_HOUR = 5
IP_SENDS_PER_HOUR    = 20
# Documents carry a purge_at field for a Firestore TTL policy, so stale
# codes and counters clean themselves up.
PURGE_AFTER          = timedelta(days=1)

_SAUDI_MOBILE = re.compile(r"^\+9665\d{8}$")


class OtpError(Exception):
    """A client-facing OTP failure. `code` is the machine-readable detail
    the app maps to a bilingual message."""

    def __init__(self, code: str, status: int = 400, retry_after: int | None = None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry_after = retry_after


def normalize_saudi_mobile(raw: str) -> str | None:
    """
    Return the number as +9665XXXXXXXX, or None if it isn't a Saudi mobile.
    Accepts the usual ways people type it: 05…, 5…, 9665…, 009665…, +9665….
    Only Saudi mobiles are allowed — that alone rules out SMS-pumping fraud
    to premium-rate numbers abroad.
    """
    p = re.sub(r"[\s\-()]", "", raw or "")
    if p.startswith("00"):
        p = "+" + p[2:]
    elif p.startswith("966"):
        p = "+" + p
    elif p.startswith("05"):
        p = "+966" + p[1:]
    elif p.startswith("5") and len(p) == 9:
        p = "+966" + p
    return p if _SAUDI_MOBILE.match(p) else None


def mask(phone: str) -> str:
    """+966505***63 — for logs, which must not collect customer numbers."""
    return phone[:7] + "***" + phone[-2:] if phone else "-"


def _hash(salt: str, code: str) -> str:
    return hashlib.sha256(f"{salt}:{code}".encode()).hexdigest()


def _seconds_until(moment) -> int:
    return max(1, int((moment - now()).total_seconds()) + 1)


# ─── Send ─────────────────────────────────────────────────────
def send_code(phone: str, ip: str, lang: str, fixed_code: str | None = None) -> None:
    """
    Generate, store and SMS a new code for `phone` (already normalized).
    `fixed_code` is for store-review numbers: the code is stored like any
    other (so expiry and attempt limits still apply) but no SMS is sent.
    Raises OtpError on rate limits or SMS failure.
    """
    db = get_firestore()
    t = now()
    _check_ip_limit(db, ip, t)

    code = fixed_code or f"{secrets.randbelow(1_000_000):06d}"
    salt = secrets.token_hex(16)
    ref = db.collection(OTP_CODES).document(phone)

    @gcf.transactional
    def reserve(tx):
        snap = ref.get(transaction=tx)
        d = snap.to_dict() if snap.exists else {}

        last = d.get("sent_at")
        if last and t - last < RESEND_COOLDOWN:
            raise OtpError("TOO_MANY_REQUESTS", 429, _seconds_until(last + RESEND_COOLDOWN))

        window_start = d.get("window_start")
        count = d.get("window_count", 0)
        if not window_start or t - window_start >= timedelta(hours=1):
            window_start, count = t, 0
        if count >= PHONE_SENDS_PER_HOUR:
            raise OtpError("TOO_MANY_REQUESTS", 429, _seconds_until(window_start + timedelta(hours=1)))

        tx.set(ref, {
            "code_hash":    _hash(salt, code),
            "salt":         salt,
            "expires_at":   t + CODE_TTL,
            "attempts":     0,
            "sent_at":      t,
            "window_start": window_start,
            "window_count": count + 1,
            "purge_at":     t + PURGE_AFTER,
        })

    reserve(db.transaction())

    if fixed_code:
        return
    try:
        _check_daily_cap(db, t)
        _send_sms(phone, _message(code, lang))
    except OtpError:
        # No SMS went out — drop the code and the resend cooldown so the
        # user can retry straight away. The hourly count stays, so a broken
        # provider can't be hammered.
        ref.update({
            "code_hash": gcf.DELETE_FIELD,
            "salt":      gcf.DELETE_FIELD,
            "sent_at":   gcf.DELETE_FIELD,
        })
        raise


# Both limits below are soft counters (increment-then-read): a rare race
# only lets a request or two past the limit, which is fine for these caps.
def _bump(db, doc_id: str, t) -> int:
    ref = db.collection(OTP_LIMITS).document(doc_id)
    ref.set({"count": gcf.Increment(1), "purge_at": t + PURGE_AFTER}, merge=True)
    return (ref.get().to_dict() or {}).get("count", 0)


def _check_ip_limit(db, ip: str, t) -> None:
    """Stops one client from spraying codes at many different numbers."""
    ip_key = hashlib.sha256(ip.encode()).hexdigest()[:16]  # don't store raw IPs
    if _bump(db, f"ip_{ip_key}_{t:%Y%m%d%H}", t) > IP_SENDS_PER_HOUR:
        next_hour = t.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        raise OtpError("TOO_MANY_REQUESTS", 429, _seconds_until(next_hour))


def _check_daily_cap(db, t) -> None:
    """Global ceiling on SMS per UTC day — caps the bill if everything else fails."""
    daily_cap = int(os.getenv("OTP_DAILY_CAP", "500"))
    if _bump(db, f"day_{t:%Y%m%d}", t) > daily_cap:
        print(f"[OTP] Daily cap of {daily_cap} SMS reached — refusing sends until tomorrow (UTC).")
        raise OtpError("SMS_FAILED", 503)


def _message(code: str, lang: str) -> str:
    if lang == "ar":
        return f"رمز التحقق لتطبيق حمصة: {code}\nلا تشاركه مع أحد."
    return f"Your Hamsa verification code is {code}. Don't share it with anyone."


def _send_sms(phone: str, body: str) -> None:
    app_sid = os.getenv("UNIFONIC_APP_SID")
    if not app_sid:
        if os.getenv("OTP_DEV_LOG_CODES") == "1":
            print(f"[OTP] DEV — no UNIFONIC_APP_SID; SMS to {phone}: {body}")
            return
        print("[OTP] UNIFONIC_APP_SID is not set — cannot send SMS.")
        raise OtpError("SMS_NOT_CONFIGURED", 503)

    form = {
        "AppSid":       app_sid,
        "Recipient":    phone.lstrip("+"),  # Unifonic wants 9665…, no + or 00
        "Body":         body,
        "responseType": "JSON",
        "async":        "false",
    }
    sender_id = os.getenv("UNIFONIC_SENDER_ID")
    if sender_id:
        form["SenderID"] = sender_id

    try:
        resp = httpx.post(UNIFONIC_URL, data=form, timeout=15.0)
        result = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        print(f"[OTP] Unifonic unreachable for {mask(phone)}: {e}")
        raise OtpError("SMS_FAILED", 502)

    # Unifonic has returned `success` both as a bool and as the string "true".
    if str(result.get("success")).lower() != "true":
        print(f"[OTP] Unifonic rejected SMS to {mask(phone)}: "
              f"HTTP {resp.status_code} {result.get('errorCode')} {result.get('message')}")
        raise OtpError("SMS_FAILED", 502)


# ─── Verify ───────────────────────────────────────────────────
def verify_code(phone: str, code: str) -> None:
    """
    Check `code` for `phone`. Succeeds at most once per code. Raises
    OtpError: CODE_EXPIRED (none pending / expired / already used),
    TOO_MANY_ATTEMPTS (5 wrong guesses), or INVALID_CODE.
    """
    if not re.fullmatch(r"\d{6}", code or ""):
        raise OtpError("INVALID_CODE")

    db = get_firestore()
    t = now()
    ref = db.collection(OTP_CODES).document(phone)

    # Returns the outcome instead of raising, so a wrong guess still commits
    # its attempt increment (raising inside a transaction rolls it back).
    @gcf.transactional
    def check(tx) -> str:
        snap = ref.get(transaction=tx)
        d = snap.to_dict() if snap.exists else None
        if not d or not d.get("code_hash") or d["expires_at"] <= t:
            return "expired"
        attempts = d.get("attempts", 0)
        if attempts >= MAX_ATTEMPTS:
            return "locked"
        if hmac.compare_digest(d["code_hash"], _hash(d["salt"], code)):
            # One-time use. Keep the doc itself so the hourly send window
            # still applies after a successful sign-in.
            tx.update(ref, {"code_hash": gcf.DELETE_FIELD, "salt": gcf.DELETE_FIELD})
            return "ok"
        tx.update(ref, {"attempts": attempts + 1})
        return "locked" if attempts + 1 >= MAX_ATTEMPTS else "wrong"

    outcome = check(db.transaction())
    if outcome == "expired":
        raise OtpError("CODE_EXPIRED")
    if outcome == "locked":
        raise OtpError("TOO_MANY_ATTEMPTS", 429)
    if outcome == "wrong":
        raise OtpError("INVALID_CODE")
