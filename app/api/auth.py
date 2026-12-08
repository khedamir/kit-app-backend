from flask import Blueprint, request, current_app
from flask_jwt_extended import (
    create_access_token, create_refresh_token,
    jwt_required, get_jwt_identity
)

from ..extensions import db
from ..models.user import User
from ..models.student import StudentProfile
from ..models.admin import AdminProfile
from ..services.auth_service import authenticate
from ..services import journal_students
from ..services.profile_sync import sync_student_profiles
from ..services.email_verification import (
    issue_code, consume_code, normalize_email, record_failed_confirmation,
    EMAIL_CODE_TTL_MINUTES, EMAIL_SEND_COOLDOWN_SECONDS,
)

from ..utils.security import hash_password
from sqlalchemy.exc import IntegrityError
from ..services.account_lifecycle import AccountConflict, register_or_restore_student, utc_now

auth_bp = Blueprint("auth", __name__)


def valid_email(email):
    try:
        normalize_email(email)
        return True
    except ValueError:
        return False


@auth_bp.post("/auth/email/send-code")
def send_email_code():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("email"), str):
        return {"message": "Укажите электронную почту"}, 400
    email = data["email"].strip().lower()
    workflow_id = data.get("student_workflow_id")
    if not valid_email(email) or type(workflow_id) is not int or workflow_id <= 0:
        return {"message": "Укажите корректную почту и выберите студента"}, 400
    email = normalize_email(email)
    try:
        issue_code(email, workflow_id, request.remote_addr or "unknown")
    except AccountConflict as error:
        db.session.rollback()
        if error.status == 429:
            seconds = error.retry_after
            return {"message": str(error), "code": error.code, "retry_after": seconds}, 429, {"Retry-After": str(seconds)}
        return {"message": str(error), "code": error.code}, error.status
    except Exception:
        db.session.rollback()
        # SMTP exceptions can contain addresses or server details; do not log their contents.
        current_app.logger.error("Email verification delivery failed")
        return {"message": "Не удалось отправить письмо. Попробуйте позже.", "code": "EMAIL_DELIVERY_FAILED"}, 503
    return {"message": "Код отправлен на почту", "retry_after": EMAIL_SEND_COOLDOWN_SECONDS, "expires_in": EMAIL_CODE_TTL_MINUTES * 60}, 200, {"Cache-Control": "no-store"}


@auth_bp.get("/auth/students/search")
def search_journal_students():
    query = " ".join(request.args.get("q", "").split())
    if len(query) < 3:
        return {"students": []}
    if len(query) > 100:
        return {"message": "Поисковый запрос слишком длинный"}, 400
    try:
        students = journal_students.search_students(query)
    except Exception:
        current_app.logger.exception("Journal student search failed")
        return {"message": "Учебный журнал временно недоступен. Попробуйте позже."}, 503
    response = {"students": [student.search_result() for student in students]}
    return response, 200, {"Cache-Control": "no-store"}


@auth_bp.get("/auth/students/<int:workflow_id>/registration-status")
def registration_status(workflow_id):
    if workflow_id <= 0:
        return {"message": "Выберите студента"}, 400
    user = db.session.execute(db.select(User).join(StudentProfile).where(
        StudentProfile.student_workflow_id == workflow_id,
    )).scalar_one_or_none()
    mode = "create"
    if user:
        if user.is_active:
            mode = "active"
        elif user.deleted_at and user.deletion_expires_at and user.deletion_expires_at > utc_now():
            mode = "restore"
    return {"mode": mode}, 200, {"Cache-Control": "no-store"}


@auth_bp.post("/auth/register")
def register():
    """Register/restore the selected canonical journal identity."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {"message": "Ожидается JSON-объект"}, 400
    for field in ("email", "password"):
        if not isinstance(data.get(field), str):
            return {"message": "Укажите почту и пароль"}, 400
    mode = data.get("mode")
    if mode not in (None, "create", "restore"):
        return {"message": "Некорректный режим регистрации"}, 400
    email = data["email"].strip().lower()
    password = data["password"]
    student_workflow_id = data.get("student_workflow_id")
    if type(student_workflow_id) is not int or student_workflow_id <= 0:
        return {"message": "Выберите себя в списке студентов"}, 400
    if not valid_email(email):
        return {"message": "Укажите корректную электронную почту"}, 400
    email = normalize_email(email)
    if not 6 <= len(password) <= 1024:
        return {"message": "Пароль должен содержать от 6 до 1024 символов"}, 400
    try:
        student = journal_students.get_student(student_workflow_id)
    except Exception:
        current_app.logger.exception("Journal identity lookup failed")
        return {"message": "Учебный журнал временно недоступен. Попробуйте позже."}, 503
    if not student:
        return {"message": "Студент не найден в журнале. Выберите запись заново.", "code": "STUDENT_CONFIRMATION_FAILED"}, 400
    if not student.first_name or not student.last_name or not student.group_name:
        return {"message": "В журнале не заполнены ФИО или группа. Обратитесь в учебную часть."}, 409
    verified_nonce = None
    try:
        verified_nonce = consume_code(email, student_workflow_id, data.get("email_code"))
        user, restored = register_or_restore_student(
            email, password, student_workflow_id,
            student.profile_values(),
            expected_mode=mode,
        )
        user.email_verified_at = utc_now()
        db.session.commit()
    except AccountConflict as error:
        db.session.rollback()
        if verified_nonce:
            record_failed_confirmation(email, verified_nonce)
        return {"message": str(error), "code": error.code}, error.status
    except IntegrityError:
        db.session.rollback()
        return {"message": "Эта почта или студент уже зарегистрированы", "code": "REGISTRATION_CONFLICT"}, 409

    # Сразу возвращаем токены
    access = create_access_token(identity=str(user.id))
    refresh = create_refresh_token(identity=str(user.id))

    return {
        "message": "Аккаунт восстановлен" if restored else "Аккаунт создан",
        "restored": restored,
        "access_token": access,
        "refresh_token": refresh,
        "user": {"id": user.id, "email": user.email, "role": user.role},
    }, 200 if restored else 201


@auth_bp.post("/auth/login")
def login():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("email"), str) or not isinstance(data.get("password"), str):
        return {"message": "Укажите почту и пароль"}, 400
    email = (data.get("email") or "").strip().lower()
    if valid_email(email):
        email = normalize_email(email)
    password = data.get("password") or ""

    if not email or not password:
        return {"message": "email and password are required"}, 400

    user = authenticate(email, password)
    if not user:
        return {"message": "invalid credentials"}, 401

    if user.role == "student":
        try:
            sync_student_profiles(user.id)
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Journal profile sync on login failed")

    access = create_access_token(identity=str(user.id))
    refresh = create_refresh_token(identity=str(user.id))

    return {
        "access_token": access,
        "refresh_token": refresh,
        "user": {"id": user.id, "email": user.email, "role": user.role}
    }, 200


@auth_bp.post("/auth/refresh")
@jwt_required(refresh=True)
def refresh():
    user_id = get_jwt_identity()
    access = create_access_token(identity=user_id)
    return {"access_token": access}, 200


@auth_bp.post("/auth/register-admin")
def register_admin():
    """
    Регистрация нового администратора.
    Первый админ создаётся без авторизации.
    Последующие админы могут создаваться только существующими админами.
    Body: { "email": "...", "password": "...", "full_name": "...", "position": "..." }
    """
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    full_name = data.get("full_name") or ""
    position = data.get("position") or ""

    if not email or not password:
        return {"message": "email and password are required"}, 400

    if len(password) < 6:
        return {"message": "password must be at least 6 characters"}, 400

    # Проверяем, есть ли уже админы в базе
    admin_count = db.session.query(User).filter_by(role="admin").count()
    
    # Если админы уже есть - требуем авторизацию
    if admin_count > 0:
        # Проверяем токен
        from flask_jwt_extended import verify_jwt_in_request, get_jwt_identity
        
        try:
            verify_jwt_in_request()
            current_user_id = int(get_jwt_identity())
            current_user = db.session.get(User, current_user_id)
            
            if not current_user or current_user.role != "admin":
                return {"message": "only existing admins can create new admins"}, 403
        except Exception:
            return {"message": "authentication required to create admin"}, 401

    # Проверяем, не занят ли email
    existing = User.query.filter_by(email=email).first()
    if existing:
        return {"message": "email already registered"}, 409

    # Создаём пользователя-админа
    user = User(
        email=email,
        password_hash=hash_password(password),
        role="admin"
    )
    db.session.add(user)
    db.session.flush()  # Получаем user.id

    # Создаём профиль администратора
    profile = AdminProfile(
        user_id=user.id,
        full_name=full_name if full_name else None,
        position=position if position else None
    )
    db.session.add(profile)
    db.session.commit()

    # Сразу возвращаем токены
    access = create_access_token(identity=str(user.id))
    refresh = create_refresh_token(identity=str(user.id))

    return {
        "message": "admin registered successfully",
        "access_token": access,
        "refresh_token": refresh,
        "user": {"id": user.id, "email": user.email, "role": user.role}
    }, 201


@auth_bp.get("/auth/me")
@jwt_required()
def me():
    user_id = get_jwt_identity()

    user = db.session.get(User, int(user_id))
    if not user:
        return {"message": "user not found"}, 404

    return {"id": user.id, "email": user.email, "role": user.role}, 200
