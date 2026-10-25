"""Student account lifecycle. All changes participate in the caller's transaction.

Active: is_active=True, deletion timestamps NULL.
Recoverable: is_active=False, both timestamps set; profile and history retained.
Purged: user/profile rows absent; forum content has author_id=NULL.
Timestamps in the database are naive UTC; semester boundaries use Moscow time.
"""
from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import delete, or_, update

from ..extensions import db
from ..models import (
    User, StudentProfile, StudentSkill, StudentInterest, StudentRole,
    PointTransaction, JournalProcessedMark, ShopPurchaseRequest, ServiceRequest,
    ForumTopic, ForumMessage, Notification,
)
from ..utils.security import verify_password
from ..utils.security import hash_password

MOSCOW = ZoneInfo("Europe/Moscow")


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def semester_expiry(now=None):
    now = now or utc_now()
    local = now.replace(tzinfo=timezone.utc).astimezone(MOSCOW)
    boundary = (datetime(local.year, 7, 1, tzinfo=MOSCOW) if local.month <= 6
                else datetime(local.year + 1, 1, 1, tzinfo=MOSCOW))
    return boundary.astimezone(timezone.utc).replace(tzinfo=None)


class AccountConflict(Exception):
    def __init__(self, message, code, status=409):
        super().__init__(message)
        self.code = code
        self.status = status


def deactivate_student(user, now=None):
    now = now or utc_now()
    if user.role != "student" or not user.is_active:
        raise AccountConflict("Аккаунт студента неактивен", "ACCOUNT_INACTIVE")
    user.is_active = False
    user.deleted_at = now
    user.deletion_expires_at = semester_expiry(now)
    user.token_version = str(uuid4())


def restore_student(user, workflow_id, password, now=None):
    now = now or utc_now()
    profile = user.student_profile
    if (user.role != "student" or user.is_active or not user.deleted_at
            or not user.deletion_expires_at or now >= user.deletion_expires_at):
        raise AccountConflict("Аккаунт нельзя восстановить", "ACCOUNT_NOT_RECOVERABLE")
    if not profile or profile.student_workflow_id != workflow_id:
        raise AccountConflict("Почта и данные студента не соответствуют удалённому аккаунту", "RESTORE_IDENTITY_MISMATCH")
    if not verify_password(password, user.password_hash):
        raise AccountConflict("Для восстановления укажите прежний пароль аккаунта", "RESTORE_PASSWORD_INVALID", 400)
    user.is_active = True
    user.deleted_at = None
    user.deletion_expires_at = None
    user.token_version = str(uuid4())
    return user


def register_or_restore_student(email, password, workflow_id, profile_data, now=None):
    """The confirmed journal identity is reserved throughout the retention window."""
    now = now or utc_now()
    owner_ids = db.select(StudentProfile.user_id).where(StudentProfile.student_workflow_id == workflow_id)
    matches = db.session.execute(db.select(User).where(
        or_(User.email == email, User.id.in_(owner_ids))
    ).order_by(User.id).with_for_update().execution_options(populate_existing=True)).scalars().all()
    remaining = []
    for user in matches:
        if (user.role == "student" and not user.is_active
                and (user.deletion_expires_at is None or user.deletion_expires_at <= now)):
            purge_student(user)
        else:
            remaining.append(user)
    existing = next((user for user in remaining if user.email == email), None)
    if existing:
        if existing.is_active:
            raise AccountConflict("Пользователь с такой почтой уже зарегистрирован", "EMAIL_EXISTS")
        restore_student(existing, workflow_id, password, now)
        return existing, True
    if remaining:
        raise AccountConflict("У этого студента уже есть аккаунт. Для восстановления используйте прежнюю почту и пароль.", "STUDENT_EXISTS")
    user = User(email=email, password_hash=hash_password(password), role="student")
    db.session.add(user)
    db.session.flush()
    db.session.add(StudentProfile(user_id=user.id, student_workflow_id=workflow_id, **profile_data))
    return user, False


def ensure_student_identity(profile, workflow_id):
    if profile.student_workflow_id is not None and profile.student_workflow_id != workflow_id:
        raise AccountConflict("Нельзя привязать профиль к другому студенту", "STUDENT_IDENTITY_IMMUTABLE")
    other = db.session.execute(db.select(StudentProfile.id).where(
        StudentProfile.student_workflow_id == workflow_id, StudentProfile.id != profile.id,
    )).first()
    if other:
        raise AccountConflict("Этот студент уже связан с другим аккаунтом", "STUDENT_EXISTS")


def purge_student(user):
    """Erase account data, retaining only anonymous forum contributions.

    Explicit SQL deletes avoid ORM backrefs attempting to NULL required columns.
    The caller must lock the User row; no commit occurs here.
    """
    if user.role != "student":
        raise AccountConflict("Ожидается аккаунт студента", "NOT_A_STUDENT", 400)
    user_id = user.id
    profile_id = db.session.execute(db.select(StudentProfile.id).where(StudentProfile.user_id == user_id)).scalar_one_or_none()
    if profile_id is not None:
        service_ids = db.select(ServiceRequest.id).where(ServiceRequest.student_id == profile_id)
        purchase_ids = db.select(ShopPurchaseRequest.id).where(ShopPurchaseRequest.student_id == profile_id)
        # Remove copies of student names/comments in notifications to other users.
        db.session.execute(delete(Notification).where(or_(
            Notification.payload["student_id"].as_integer() == profile_id,
            Notification.payload["service_request_id"].as_integer().in_(service_ids),
            Notification.payload["purchase_request_id"].as_integer().in_(purchase_ids),
        )).execution_options(synchronize_session=False))
        for model in (JournalProcessedMark, ServiceRequest, ShopPurchaseRequest,
                      StudentSkill, StudentInterest, StudentRole, PointTransaction):
            db.session.execute(delete(model).where(model.student_id == profile_id))
        db.session.execute(delete(StudentProfile).where(StudentProfile.id == profile_id))
    db.session.execute(delete(Notification).where(Notification.user_id == user_id))
    db.session.execute(update(ForumTopic).where(ForumTopic.author_id == user_id).values(author_id=None))
    db.session.execute(update(ForumMessage).where(ForumMessage.author_id == user_id).values(author_id=None))
    # Defensive cleanup for legacy cross-role references.
    db.session.execute(update(PointTransaction).where(PointTransaction.created_by == user_id).values(created_by=None))
    db.session.execute(update(ShopPurchaseRequest).where(ShopPurchaseRequest.approved_by_admin_id == user_id).values(approved_by_admin_id=None))
    db.session.execute(update(ServiceRequest).where(ServiceRequest.reviewed_by == user_id).values(reviewed_by=None))
    db.session.execute(delete(User).where(User.id == user_id))


def purge_expired_students(now=None):
    """Scheduled/CLI cleanup; also includes legacy deletions without a deadline."""
    now = now or utc_now()
    ids = db.session.execute(db.select(User.id).where(
        User.role == "student", User.is_active.is_(False),
        or_(User.deletion_expires_at <= now, User.deletion_expires_at.is_(None)),
    )).scalars().all()
    count = 0
    for user_id in ids:
        user = db.session.execute(db.select(User).where(User.id == user_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
        if user and not user.is_active and (user.deletion_expires_at is None or user.deletion_expires_at <= now):
            purge_student(user)
            count += 1
    db.session.commit()
    return count
