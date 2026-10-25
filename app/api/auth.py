from flask import Blueprint, request
from flask_jwt_extended import (
    create_access_token, create_refresh_token,
    jwt_required, get_jwt_identity
)

from ..extensions import db
from ..models.user import User
from ..models.student import StudentProfile
from ..models.admin import AdminProfile
from ..services.auth_service import authenticate
from ..services.journal_service import (
    confirm_student_in_journal,
    StudentNotFound,
    MultipleStudentsFound,
)
from ..utils.security import hash_password
from sqlalchemy.exc import IntegrityError
from ..services.account_lifecycle import AccountConflict, register_or_restore_student

auth_bp = Blueprint("auth", __name__)


@auth_bp.post("/auth/register")
def register():
    """
    Регистрация студента с обязательным подтверждением в сетевом журнале.

    Ожидает тело:
    {
        "email": "...",
        "password": "...",
        "last_name": "...",
        "first_name": "...",
        "middle_name": "...",      # опционально
        "group_code": "...",
        "birthday": "YYYY-MM-DD"   # опционально
    }
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {"message": "Ожидается JSON-объект"}, 400
    fields = ("email", "password", "last_name", "first_name", "middle_name", "group_code", "birthday")
    if any(data.get(field) is not None and not isinstance(data[field], str) for field in fields):
        return {"message": "Поля регистрации должны быть строками"}, 400
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    last_name = (data.get("last_name") or "").strip()
    first_name = (data.get("first_name") or "").strip()
    middle_name = (data.get("middle_name") or "").strip() or None
    group_code = (data.get("group_code") or "").strip()
    birthday = (data.get("birthday") or "").strip() or None
    if not email or len(email) > 255 or email.count("@") != 1 or any(c.isspace() for c in email):
        return {"message": "Укажите корректную электронную почту"}, 400
    if not 6 <= len(password) <= 1024:
        return {"message": "Пароль должен содержать от 6 до 1024 символов"}, 400
    if not all((last_name, first_name, group_code)) or any(len(value or "") > 120 for value in (last_name, first_name, middle_name, group_code)):
        return {"message": "Укажите ФИО и группу (не более 120 символов в каждом поле)"}, 400
    from datetime import date
    try:
        birthday_date = date.fromisoformat(birthday) if birthday else None
    except ValueError:
        return {"message": "Некорректная дата рождения"}, 400

    # Подтверждение студента в локальной БД сетевого журнала
    try:
        student_workflow_id = confirm_student_in_journal(
            last_name=last_name,
            first_name=first_name,
            middle_name=middle_name,
            group_code=group_code,
            birthday=birthday,
        )
    except ValueError as e:
        return {
            "message": str(e),
            "code": "STUDENT_CONFIRMATION_INVALID_DATA",
        }, 400
    except StudentNotFound:
        return {
            "message": "Студент не найден в сетевом журнале",
            "code": "STUDENT_NOT_FOUND",
        }, 404
    except MultipleStudentsFound:
        return {
            "message": "Найдено несколько студентов, укажите дату рождения",
            "code": "MULTIPLE_STUDENTS",
        }, 409
    except Exception:
        # В production можно логировать подробности
        return {
            "message": "Ошибка при обращении к базе сетевого журнала",
            "code": "JOURNAL_DB_ERROR",
        }, 500

    try:
        user, restored = register_or_restore_student(
            email, password, student_workflow_id,
            {"first_name": first_name, "last_name": last_name,
             "middle_name": middle_name, "group_name": group_code,
             "birthday": birthday_date},
        )
        db.session.commit()
    except AccountConflict as error:
        db.session.rollback()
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
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if not email or not password:
        return {"message": "email and password are required"}, 400

    user = authenticate(email, password)
    if not user:
        return {"message": "invalid credentials"}, 401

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
