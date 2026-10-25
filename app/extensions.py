from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_jwt_extended import JWTManager
from flask_cors import CORS

db = SQLAlchemy()
migrate = Migrate()
jwt = JWTManager()
cors = CORS()


@jwt.additional_claims_loader
def account_token_claims(identity):
    from .models.user import User
    user = db.session.get(User, int(identity))
    return {"account_version": user.token_version if user else None}


@jwt.token_in_blocklist_loader
def account_token_revoked(_header, payload):
    from .models.user import User
    try:
        user_id = int(payload["sub"])
    except (KeyError, ValueError, TypeError):
        return True
    user = db.session.get(User, user_id)
    return (
        user is None or not user.is_active or user.deleted_at is not None
        or not payload.get("account_version")
        or payload["account_version"] != user.token_version
    )


@jwt.revoked_token_loader
def revoked_account_response(_header, _payload):
    return {"message": "Сессия завершена. Войдите в аккаунт заново.", "code": "SESSION_REVOKED"}, 401
