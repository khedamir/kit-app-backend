from datetime import datetime
from functools import wraps

from flask import Blueprint, request
from flask_jwt_extended import get_jwt_identity, jwt_required
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from ..extensions import db
from ..models.college_service import CollegeService, ServiceCategory, ServiceRequest
from ..models.student import StudentProfile
from ..models.user import User
from ..services.notification_service import create_notification, create_notifications_for_users, get_active_admin_user_ids

services_bp = Blueprint("college_services", __name__)


def student_only(fn):
    @wraps(fn)
    @jwt_required()
    def wrapped(*args, **kwargs):
        user = db.session.get(User, int(get_jwt_identity()))
        if not user or not user.is_active or user.role != "student" or not user.student_profile:
            return {"message": "Доступ разрешён только активным студентам"}, 403
        return fn(user.student_profile, *args, **kwargs)
    return wrapped


def student_request_json(item):
    return {
        "id": item.id, "service_id": item.service_id, "service_name": item.service_name,
        "category_id": item.category_id, "category_name": item.category.name,
        "price_som": item.price_som, "status": item.status,
        "student_comment": item.student_comment, "admin_comment": item.admin_comment,
        "created_at": item.created_at.isoformat(),
        "reviewed_at": item.reviewed_at.isoformat() if item.reviewed_at else None,
    }


@services_bp.get("/students/services")
@student_only
def student_services(profile):
    rows = db.session.execute(
        db.select(CollegeService).join(ServiceCategory)
        .where(CollegeService.is_active.is_(True), ServiceCategory.is_active.is_(True))
        .order_by(ServiceCategory.name, CollegeService.name, CollegeService.id)
    ).scalars().all()
    return {"services": [service_json(row) for row in rows], "balance_som": profile.total_som}


@services_bp.get("/students/services/requests")
@student_only
def student_requests(profile):
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        raise ValueError("Некорректный номер страницы") from None
    result = db.paginate(
        db.select(ServiceRequest).where(ServiceRequest.student_id == profile.id)
        .order_by(ServiceRequest.created_at.desc(), ServiceRequest.id.desc()),
        page=page, per_page=20, error_out=False,
    )
    return {"requests": [student_request_json(row) for row in result.items],
            "total": result.total, "page": page, "pages": result.pages}


@services_bp.post("/students/services/requests")
@student_only
def submit_service_request(profile):
    data = payload()
    service_id = data.get("service_id")
    if type(service_id) is not int:
        raise ValueError("Выберите услугу")
    comment = text(data, "student_comment", 2000)
    service = db.session.get(CollegeService, service_id)
    if not service or not service.is_active or not service.category.is_active:
        return {"message": "Услуга больше недоступна"}, 404
    expected_price = data.get("expected_price_som")
    if type(expected_price) is not int or expected_price != service.price_som:
        return {"message": "Цена услуги изменилась. Закройте форму и выберите услугу заново"}, 409
    # Serialize submissions for one student, including duplicate-pending checks.
    profile = db.session.execute(
        db.select(StudentProfile).where(StudentProfile.id == profile.id)
        .with_for_update().execution_options(populate_existing=True)
    ).scalar_one()
    pending = db.session.execute(db.select(ServiceRequest.id).where(
        ServiceRequest.student_id == profile.id, ServiceRequest.service_id == service.id,
        ServiceRequest.status == "pending",
    )).first()
    if pending:
        return {"message": "У вас уже есть ожидающая заявка на эту услугу"}, 409
    if profile.total_som < service.price_som:
        return {"message": "Недостаточно SOM для этой услуги"}, 400
    item = ServiceRequest(
        student_id=profile.id, service_id=service.id, category_id=service.category_id,
        service_name=service.name, price_som=service.price_som,
        student_comment=comment or None, status="pending",
    )
    db.session.add(item)
    db.session.flush()
    create_notifications_for_users(
        user_ids=get_active_admin_user_ids(), notification_type="service_request_created",
        title="Новая заявка на услугу колледжа",
        body=f"{profile.last_name or ''} {profile.first_name or ''}: {item.service_name}".strip(),
        payload={"service_request_id": item.id, "category_id": item.category_id},
    )
    db.session.commit()
    return student_request_json(item), 201


def admin_only(fn):
    @wraps(fn)
    @jwt_required()
    def wrapped(*args, **kwargs):
        user = db.session.get(User, int(get_jwt_identity()))
        if not user or not user.is_active or user.role != "admin":
            return {"message": "Доступ разрешён только активным администраторам"}, 403
        return fn(*args, **kwargs)
    return wrapped


def category_json(category):
    return {"id": category.id, "name": category.name, "is_active": category.is_active}


def service_json(service):
    return {
        "id": service.id, "name": service.name, "description": service.description,
        "category_id": service.category_id, "category_name": service.category.name,
        "price_som": service.price_som, "is_active": service.is_active,
    }


def request_json(item):
    student = item.student
    return {
        "id": item.id, "service_id": item.service_id, "service_name": item.service_name,
        "category_id": item.category_id, "category_name": item.category.name,
        "price_som": item.price_som, "status": item.status,
        "student_comment": item.student_comment, "admin_comment": item.admin_comment,
        "created_at": item.created_at.isoformat(),
        "reviewed_at": item.reviewed_at.isoformat() if item.reviewed_at else None,
        "reviewed_by": item.reviewed_by,
        "reviewer_email": item.reviewer.email if item.reviewer else None,
        "student": {
            "id": student.id, "name": " ".join(filter(None, [student.last_name, student.first_name, student.middle_name])),
            "email": student.user.email, "group_name": student.group_name,
            "total_som": student.total_som,
        },
    }


def payload():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError("Ожидается JSON-объект")
    return data


def text(data, key, limit, required=False):
    value = data.get(key, "")
    if not isinstance(value, str):
        raise ValueError("Текстовые поля должны быть строками")
    value = value.strip()
    if (required and not value) or len(value) > limit:
        raise ValueError(f"Поле {key}: {'обязательно, ' if required else ''}не более {limit} символов")
    return value


def active_value(data, default):
    value = data.get("is_active", default)
    if not isinstance(value, bool):
        raise ValueError("is_active должно быть логическим значением")
    return value


@services_bp.errorhandler(ValueError)
def validation_error(error):
    db.session.rollback()
    return {"message": str(error)}, 400


@services_bp.get("/admins/services/categories")
@admin_only
def categories():
    rows = db.session.execute(db.select(ServiceCategory).order_by(ServiceCategory.name)).scalars().all()
    return {"categories": [category_json(row) for row in rows]}


@services_bp.post("/admins/services/categories")
@services_bp.patch("/admins/services/categories/<int:category_id>")
@admin_only
def save_category(category_id=None):
    data = payload()
    category = db.session.get(ServiceCategory, category_id) if category_id else ServiceCategory()
    if not category:
        return {"message": "Категория не найдена"}, 404
    category.name = text(data, "name", 200, required=True)
    category.is_active = active_value(data, category.is_active if category_id else True)
    db.session.add(category)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return {"message": "Категория с таким названием уже существует"}, 409
    return category_json(category), 200 if category_id else 201


@services_bp.get("/admins/services")
@admin_only
def services():
    rows = db.session.execute(db.select(CollegeService).order_by(CollegeService.id.desc())).scalars().all()
    return {"services": [service_json(row) for row in rows]}


@services_bp.post("/admins/services")
@services_bp.patch("/admins/services/<int:service_id>")
@admin_only
def save_service(service_id=None):
    data = payload()
    service = db.session.get(CollegeService, service_id) if service_id else CollegeService()
    if not service:
        return {"message": "Услуга не найдена"}, 404
    category_id = data.get("category_id")
    price = data.get("price_som")
    if type(category_id) is not int or type(price) is not int or not 0 < price <= 2147483647:
        raise ValueError("Выберите категорию и укажите целую положительную цену в SOM")
    category = db.session.get(ServiceCategory, category_id)
    if not category:
        raise ValueError("Категория не найдена")
    is_active = active_value(data, service.is_active if service_id else True)
    if is_active and not category.is_active:
        raise ValueError("Для активной услуги выберите активную категорию")
    service.name = text(data, "name", 200, required=True)
    service.description = text(data, "description", 5000) or None
    service.price_som = price
    service.category_id = category_id
    service.is_active = is_active
    db.session.add(service)
    db.session.commit()
    # Expire an already-loaded relationship when its foreign key was changed.
    db.session.refresh(service)
    return service_json(service), 200 if service_id else 201


@services_bp.get("/admins/services/requests")
@admin_only
def requests_list():
    query = (db.select(ServiceRequest).join(StudentProfile, StudentProfile.id == ServiceRequest.student_id)
             .join(User, User.id == StudentProfile.user_id).where(User.is_active.is_(True)))
    status = request.args.get("status", "")
    if status:
        if status not in ("pending", "approved", "rejected"):
            raise ValueError("Неизвестный статус")
        query = query.where(ServiceRequest.status == status)
    category_id = request.args.get("category_id", "")
    if category_id:
        try:
            query = query.where(ServiceRequest.category_id == int(category_id))
        except ValueError:
            raise ValueError("Некорректная категория") from None
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        raise ValueError("Некорректный номер страницы") from None
    result = db.paginate(query.order_by(ServiceRequest.created_at.desc(), ServiceRequest.id.desc()), page=page, per_page=20, error_out=False)
    return {"requests": [request_json(row) for row in result.items], "total": result.total, "page": page, "pages": result.pages}


@services_bp.patch("/admins/services/requests/<int:request_id>/<decision>")
@admin_only
def review_request(request_id, decision):
    if decision not in ("approve", "reject"):
        return {"message": "Неизвестное действие"}, 404
    data = payload()
    comment = text(data, "admin_comment", 1000)
    item = db.session.execute(db.select(ServiceRequest).where(ServiceRequest.id == request_id).with_for_update()).scalar_one_or_none()
    if not item:
        return {"message": "Заявка не найдена"}, 404
    if item.status != "pending":
        return {"message": "Заявка уже обработана"}, 409
    if not item.student.user.is_active:
        return {"message": "Аккаунт студента удалён; рассмотрение заявки приостановлено"}, 409
    if decision == "approve":
        # Conditional arithmetic UPDATE prevents overdrafts across parallel requests.
        result = db.session.execute(
            update(StudentProfile).where(StudentProfile.id == item.student_id, StudentProfile.total_som >= item.price_som)
            .values(total_som=StudentProfile.total_som - item.price_som)
        )
        if result.rowcount != 1:
            db.session.rollback()
            return {"message": "У студента недостаточно SOM"}, 400
    item.status = "approved" if decision == "approve" else "rejected"
    item.admin_comment = comment or None
    item.reviewed_by = int(get_jwt_identity())
    item.reviewed_at = datetime.utcnow()
    create_notification(
        user_id=item.student.user_id, notification_type="service_request_reviewed",
        title="Заявка на услугу одобрена" if decision == "approve" else "Заявка на услугу отклонена",
        body=f"{item.service_name}. {comment}".strip(),
        payload={"service_request_id": item.id, "status": item.status, "price_som": item.price_som},
    )
    db.session.commit()
    return request_json(item)
