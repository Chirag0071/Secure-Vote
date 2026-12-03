"""
One-time passwords for SecureVote (email OTP; mobile is disabled unless SECUREVOTE_ALLOW_MOBILE=true).

  purpose="register" -- proves the voter owns the email they typed.
  purpose="vote"     -- after the face check passes, proves the person holding
                        the mailbox on file is the one voting.

Only a keyed hash of the code is stored. Codes expire, are single-use, have
limited guesses and a resend cooldown.
"""
import base64
import contextlib
import datetime
import hashlib
import hmac
import os
import re
import secrets
import smtplib
import ssl
import urllib.parse
import urllib.request
from email.message import EmailMessage

import database as db

OTP_LENGTH = 6
OTP_TTL_SECONDS = 300
OTP_RESEND_COOLDOWN_SECONDS = 30
OTP_MAX_VERIFY_ATTEMPTS = 5
OTP_MAX_SENDS_PER_HOUR = 5

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def _dev_mode():
    return os.environ.get("SECUREVOTE_OTP_DEV_MODE", "false").lower() == "true"


def _secret():
    return (
        os.environ.get("SECUREVOTE_OTP_SECRET")
        or os.environ.get("SECUREVOTE_SESSION_SECRET")
        or "dev-otp-secret-change-me"
    ).encode()


# ---------------- Contact helpers ----------------

def normalize_contact(raw):
    """Returns (kind, value, error). Email only unless SECUREVOTE_ALLOW_MOBILE=true."""
    raw = (raw or "").strip()
    if not raw:
        return None, None, "Enter your email address."

    if "@" in raw:
        email = raw.lower()
        if not _EMAIL_RE.match(email) or len(email) > 255:
            return None, None, "That email address doesn't look valid."
        return "email", email, None

    if os.environ.get("SECUREVOTE_ALLOW_MOBILE", "false").lower() != "true":
        return None, None, "Enter a valid email address. Mobile OTP is not available yet."

    digits = re.sub(r"[\s\-()]", "", raw)
    if digits.startswith("+"):
        digits = digits[1:]
    if not digits.isdigit():
        return None, None, "Enter a valid email address or 10-digit mobile number."
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) != 10 or digits[0] not in "6789":
        return None, None, "Enter a valid 10-digit Indian mobile number."
    return "mobile", "+91" + digits, None


def mask_contact(kind, value):
    if kind == "email":
        local, _, domain = value.partition("@")
        return (local[:2] + "***@" + domain) if len(local) > 2 else ("***@" + domain)
    return value[:3] + "*" * (len(value) - 6) + value[-3:]


# ---------------- Storage ----------------

def init_table():
    with contextlib.closing(db.get_conn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS otp_codes (
                    id         INT AUTO_INCREMENT PRIMARY KEY,
                    subject    VARCHAR(255) NOT NULL,
                    purpose    VARCHAR(16)  NOT NULL,
                    contact    VARCHAR(255) NOT NULL,
                    code_hash  CHAR(64)     NOT NULL,
                    attempts   INT          NOT NULL DEFAULT 0,
                    used       TINYINT(1)   NOT NULL DEFAULT 0,
                    created_at DATETIME     NOT NULL,
                    expires_at DATETIME     NOT NULL,
                    INDEX idx_subject_purpose (subject, purpose)
                ) ENGINE=InnoDB
                """
            )
        conn.commit()


def _hash(subject, purpose, code):
    return hmac.new(_secret(), f"{subject}|{purpose}|{code}".encode(), hashlib.sha256).hexdigest()


def _store_new(subject, purpose, contact, code_hash, now, expires):
    with contextlib.closing(db.get_conn()) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE otp_codes SET used = 1 WHERE subject = %s AND purpose = %s AND used = 0", (subject, purpose))
            cur.execute(
                "INSERT INTO otp_codes (subject, purpose, contact, code_hash, created_at, expires_at) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (subject, purpose, contact, code_hash, now, expires),
            )
        conn.commit()


def _last_created_and_hour_count(subject, purpose, now):
    with contextlib.closing(db.get_conn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT MAX(created_at) AS last_at, COUNT(*) AS n FROM otp_codes "
                "WHERE subject = %s AND purpose = %s AND created_at > %s",
                (subject, purpose, now - datetime.timedelta(hours=1)),
            )
            row = cur.fetchone()
            return row["last_at"], row["n"] or 0


def _mark_used(subject, purpose):
    with contextlib.closing(db.get_conn()) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE otp_codes SET used = 1 WHERE subject = %s AND purpose = %s AND used = 0", (subject, purpose))
        conn.commit()


def _fetch_active(subject, purpose):
    with contextlib.closing(db.get_conn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, code_hash, attempts, expires_at FROM otp_codes "
                "WHERE subject = %s AND purpose = %s AND used = 0 ORDER BY id DESC LIMIT 1",
                (subject, purpose),
            )
            return cur.fetchone()


def _bump_attempts(otp_id):
    with contextlib.closing(db.get_conn()) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE otp_codes SET attempts = attempts + 1 WHERE id = %s", (otp_id,))
        conn.commit()


def _mark_id_used(otp_id):
    with contextlib.closing(db.get_conn()) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE otp_codes SET used = 1 WHERE id = %s", (otp_id,))
        conn.commit()


# ---------------- Delivery ----------------

def _send_email_brevo(to_addr, code):
    """Email over HTTPS (port 443) via Brevo's API -- works on hosts that block SMTP ports (e.g. Render free)."""
    import json
    api_key = os.environ["SECUREVOTE_BREVO_API_KEY"]
    sender = os.environ.get("SECUREVOTE_EMAIL_FROM")
    if not sender:
        raise RuntimeError("SECUREVOTE_EMAIL_FROM is not set (must be a sender verified in Brevo).")
    payload = json.dumps(
        {
            "sender": {"name": "SecureVote", "email": sender},
            "to": [{"email": to_addr}],
            "subject": "Your SecureVote verification code",
            "textContent": (
                f"Your SecureVote verification code is {code}.\n"
                f"It expires in {OTP_TTL_SECONDS // 60} minutes. Do not share it with anyone."
            ),
        }
    ).encode()
    req = urllib.request.Request("https://api.brevo.com/v3/smtp/email", data=payload, method="POST")
    req.add_header("api-key", api_key)
    req.add_header("Content-Type", "application/json")
    req.add_header("accept", "application/json")
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"Brevo returned HTTP {resp.status}")


def _send_email(to_addr, code):
    if os.environ.get("SECUREVOTE_BREVO_API_KEY"):
        return _send_email_brevo(to_addr, code)
    host = os.environ.get("SECUREVOTE_SMTP_HOST")
    if not host:
        raise RuntimeError("Email OTP is not configured on this server.")
    port = int(os.environ.get("SECUREVOTE_SMTP_PORT", "587"))
    user = os.environ.get("SECUREVOTE_SMTP_USER", "")
    password = os.environ.get("SECUREVOTE_SMTP_PASSWORD", "")
    sender = os.environ.get("SECUREVOTE_SMTP_FROM", user)

    msg = EmailMessage()
    msg["Subject"] = "Your SecureVote verification code"
    msg["From"] = sender
    msg["To"] = to_addr
    msg.set_content(
        f"Your SecureVote verification code is {code}.\n"
        f"It expires in {OTP_TTL_SECONDS // 60} minutes. Do not share it with anyone."
    )
    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=context, timeout=15) as smtp:
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=15) as smtp:
            smtp.starttls(context=context)
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)


def _send_sms(to_number, code):
    sid = os.environ.get("SECUREVOTE_TWILIO_SID")
    token = os.environ.get("SECUREVOTE_TWILIO_TOKEN")
    sender = os.environ.get("SECUREVOTE_TWILIO_FROM")
    if not (sid and token and sender):
        raise RuntimeError("SMS OTP is not configured on this server.")

    body = urllib.parse.urlencode(
        {
            "To": to_number,
            "From": sender,
            "Body": f"Your SecureVote code is {code}. It expires in {OTP_TTL_SECONDS // 60} minutes. Do not share it.",
        }
    ).encode()
    req = urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json", data=body, method="POST"
    )
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{sid}:{token}".encode()).decode())
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"SMS provider returned HTTP {resp.status}")


def _deliver(kind, contact, code):
    if _dev_mode():
        print(f"[SecureVote][DEV OTP] {kind} {contact}: {code}")
        return
    if kind == "email":
        _send_email(contact, code)
    else:
        _send_sms(contact, code)


# ---------------- Public API ----------------

def issue_otp(subject, purpose, kind, contact):
    """Generates and sends a fresh OTP. Returns (ok, error, dev_code); dev_code is None unless DEV_MODE."""
    now = db.now()
    last_at, sends_last_hour = _last_created_and_hour_count(subject, purpose, now)
    if last_at is not None:
        wait = OTP_RESEND_COOLDOWN_SECONDS - int((now - last_at).total_seconds())
        if wait > 0:
            return False, f"Please wait {wait} seconds before requesting another code.", None
    if sends_last_hour >= OTP_MAX_SENDS_PER_HOUR:
        return False, "Too many codes requested. Try again in an hour or see an election officer.", None

    code = "".join(str(secrets.randbelow(10)) for _ in range(OTP_LENGTH))
    _store_new(
        subject, purpose, contact, _hash(subject, purpose, code), now,
        now + datetime.timedelta(seconds=OTP_TTL_SECONDS),
    )
    try:
        _deliver(kind, contact, code)
    except Exception as exc:
        _mark_used(subject, purpose)
        detail = ""
        if hasattr(exc, "read"):
            try:
                detail = " | " + exc.read().decode()[:300]
            except Exception:
                pass
        print(f"[SecureVote] OTP delivery failed ({kind}): {exc}{detail}")
        return False, "Could not send the code right now. Please try again shortly.", None
    return True, None, (code if _dev_mode() else None)


def verify_otp(subject, purpose, code):
    """Returns (ok, error). A correct code is consumed so it can't be replayed."""
    code = (code or "").strip()
    if not (code.isdigit() and len(code) == OTP_LENGTH):
        return False, f"Enter the {OTP_LENGTH}-digit code."

    row = _fetch_active(subject, purpose)
    if not row:
        return False, "No active code. Request a new one."
    if db.now() > row["expires_at"]:
        _mark_id_used(row["id"])
        return False, "That code has expired. Request a new one."
    if row["attempts"] >= OTP_MAX_VERIFY_ATTEMPTS:
        _mark_id_used(row["id"])
        return False, "Too many wrong attempts. Request a new code."

    _bump_attempts(row["id"])
    if not hmac.compare_digest(row["code_hash"], _hash(subject, purpose, code)):
        return False, "Incorrect code."

    _mark_id_used(row["id"])
    return True, None