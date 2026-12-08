"""One-time email verification codes and database-backed rate limits."""

import hashlib
import hmac
import math
import re
import secrets

from datetime import timedelta

from flask import current_app
from sqlalchemy.exc import IntegrityError

from ..extensions import db
from ..models.email_verification import EmailVerification, EmailRateLimit
from .account_lifecycle import AccountConflict, utc_now
from .mail_delivery import send_code_email


EMAIL_CODE_TTL_MINUTES = 10
EMAIL_CODE_MAX_ATTEMPTS = 5

EMAIL_SEND_LIMIT = 5
EMAIL_SEND_WINDOW_SECONDS = 3600
EMAIL_SEND_COOLDOWN_SECONDS = 60

IP_SEND_LIMIT = 30
SMTP_FAILURE_LIMIT = 5


class EmailRateLimited(AccountConflict):
    def __init__(self, message, retry_after):
        super().__init__(message, "EMAIL_RATE_LIMIT", 429)
        self.retry_after = retry_after


def digest(value):
    secret = current_app.config["JWT_SECRET_KEY"].encode("utf-8")
    return hmac.new(
        secret,
        value.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()


def normalize_email(email):
    if not isinstance(email, str):
        raise ValueError("Invalid email")

    email = email.strip().lower()
    if not email or len(email) > 255 or email.count("@") != 1:
        raise ValueError("Invalid email")
    local, domain = email.rsplit("@", 1)
    # Support ordinary mailbox addresses; do not accept display names or header syntax.
    if (not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}", local)
            or local.startswith(".") or local.endswith(".") or ".." in local):
        raise ValueError("Invalid email")
    try:
        domain = domain.encode("idna").decode("ascii")
    except UnicodeError as error:
        raise ValueError("Invalid email") from error
    if "." not in domain or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in domain.split(".")):
        raise ValueError("Invalid email")
    return local + "@" + domain


def email_key(email):
    return digest("email:" + normalize_email(email))


def _get_limit_row(key, now):
    """
    Get or initialize a rate-limit row.

    Uses a savepoint to handle an existing key.
    """
    try:
        with db.session.begin_nested():
            db.session.execute(
                db.insert(EmailRateLimit).values(
                    key=key,
                    window_start=now,
                    last_sent_at=now,
                    count=0
                )
            )
    except IntegrityError:
        pass

    return db.session.execute(
        db.select(EmailRateLimit)
        .where(EmailRateLimit.key == key)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()


def _check_limit(row, maximum, cooldown, now):
    if now >= row.window_start + timedelta(
        seconds=EMAIL_SEND_WINDOW_SECONDS
    ):
        row.window_start = now
        row.count = 0

    if row.count >= maximum:
        remaining = (
            row.window_start
            + timedelta(seconds=EMAIL_SEND_WINDOW_SECONDS)
            - now
        ).total_seconds()

        seconds = max(1, math.ceil(remaining))
        minutes = math.ceil(seconds / 60)

        raise EmailRateLimited(
            f"Достигнут лимит отправок. "
            f"Повторите через {minutes} мин.",
            seconds
        )

    if cooldown > 0 and row.count > 0:
        next_allowed = row.last_sent_at + timedelta(
            seconds=cooldown
        )

        if now < next_allowed:
            seconds = max(
                1,
                math.ceil((next_allowed - now).total_seconds())
            )

            raise EmailRateLimited(
                f"Повторная отправка доступна "
                f"через {seconds} сек.",
                seconds
            )


def _increment_limit(row, now):
    row.count += 1
    row.last_sent_at = now


def issue_code(email, workflow_id, remote_address):
    email = normalize_email(email)
    now = utc_now()

    key = email_key(email)

    ip_key = digest("ip:" + str(remote_address))
    failure_key = digest("smtp-failure:" + str(remote_address))

    # Prevent excessive SMTP retries from the same IP.
    failure_row = _get_limit_row(failure_key, now)

    _check_limit(
        failure_row,
        SMTP_FAILURE_LIMIT,
        0,
        now
    )

    ip_row = _get_limit_row(ip_key, now)
    email_row = _get_limit_row(key, now)

    _check_limit(
        ip_row,
        IP_SEND_LIMIT,
        0,
        now
    )

    _check_limit(
        email_row,
        EMAIL_SEND_LIMIT,
        EMAIL_SEND_COOLDOWN_SECONDS,
        now
    )

    code = f"{secrets.randbelow(1000000):06d}"
    nonce = secrets.token_hex(16)

    code_hash = digest(
        f"{key}:{workflow_id}:{nonce}:{code}"
    )

    # SMTP may accept the message but delivery can still fail later.
    # This call only confirms SMTP acceptance.
    try:
        send_code_email(email, code, ttl_minutes=EMAIL_CODE_TTL_MINUTES)

    except Exception as error:
        db.session.rollback()

        # Record failed delivery attempts separately.
        try:
            failure_now = utc_now()
            failure_row = _get_limit_row(
                failure_key,
                failure_now
            )

            if failure_now >= failure_row.window_start + timedelta(hours=1):
                failure_row.window_start = failure_now
                failure_row.count = 0

            _increment_limit(failure_row, failure_now)
            db.session.commit()

        except Exception:
            db.session.rollback()
            current_app.logger.error(
                "Could not record SMTP failure limit"
            )

        current_app.logger.error(
            "Email verification SMTP delivery failed: stage=%s type=%s smtp_status=%s",
            getattr(error, "stage", "configuration"),
            getattr(error, "kind", type(error).__name__),
            getattr(error, "smtp_status", None),
        )
        raise

    # SMTP accepted the message. Save the verification state.
    try:
        row = db.session.execute(
            db.select(EmailVerification)
            .where(EmailVerification.email_key == key)
            .with_for_update()
        ).scalar_one_or_none()

        if row is None:
            row = EmailVerification(email_key=key)
            db.session.add(row)

        row.student_workflow_id = workflow_id
        row.nonce = nonce
        row.code_digest = code_hash
        row.expires_at = utc_now() + timedelta(
            minutes=EMAIL_CODE_TTL_MINUTES
        )
        row.attempts = 0

        _increment_limit(ip_row, now)
        _increment_limit(email_row, now)

        db.session.commit()

    except Exception:
        db.session.rollback()
        current_app.logger.error(
            "Could not persist email verification code"
        )
        raise


def consume_code(email, workflow_id, code):
    email = normalize_email(email)
    key = email_key(email)

    row = db.session.execute(
        db.select(EmailVerification)
        .where(EmailVerification.email_key == key)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()

    if (
        row is None
        or row.expires_at <= utc_now()
        or row.attempts >= EMAIL_CODE_MAX_ATTEMPTS
    ):
        raise AccountConflict(
            "Запросите новый код подтверждения почты.",
            "EMAIL_CODE_REQUIRED",
            400
        )

    valid_format = (
        isinstance(code, str)
        and len(code) == 6
        and code.isascii()
        and code.isdigit()
    )

    expected_digest = digest(
        f"{key}:{workflow_id}:{row.nonce}:{code}"
    ) if valid_format else ""

    valid_code = (
        valid_format
        and row.student_workflow_id == workflow_id
        and hmac.compare_digest(
            row.code_digest,
            expected_digest
        )
    )

    if not valid_code:
        row.attempts += 1
        db.session.commit()

        raise AccountConflict(
            "Неверный код подтверждения почты.",
            "EMAIL_CODE_INVALID",
            400
        )

    # Caller must commit this together with account creation.
    db.session.delete(row)
    return row.nonce


def record_failed_confirmation(email, nonce):
    """A valid email code must not allow unlimited restoration password guesses."""
    db.session.execute(db.update(EmailVerification).where(
        EmailVerification.email_key == email_key(email),
        EmailVerification.nonce == nonce,
        EmailVerification.attempts < EMAIL_CODE_MAX_ATTEMPTS,
    ).values(attempts=EmailVerification.attempts + 1))
    db.session.commit()


def cleanup_email_verifications():
    now = utc_now()

    db.session.execute(
        db.delete(EmailVerification)
        .where(EmailVerification.expires_at < now)
    )

    db.session.execute(
        db.delete(EmailRateLimit)
        .where(
            EmailRateLimit.window_start
            < now - timedelta(days=1)
        )
    )

    db.session.commit()
