from datetime import datetime

from ..extensions import db


class ServiceCategory(db.Model):
    __tablename__ = "service_categories"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), unique=True, nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)


class CollegeService(db.Model):
    __tablename__ = "college_services"
    __table_args__ = (db.CheckConstraint("price_som > 0", name="ck_service_price_positive"),)

    id = db.Column(db.Integer, primary_key=True)
    category_id = db.Column(db.Integer, db.ForeignKey("service_categories.id", ondelete="RESTRICT"), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    price_som = db.Column(db.Integer, nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    category = db.relationship("ServiceCategory")


class ServiceRequest(db.Model):
    """Price, name and category are snapshots populated when a request is submitted."""

    __tablename__ = "service_requests"
    __table_args__ = (
        db.CheckConstraint("price_som > 0", name="ck_service_request_price_positive"),
        db.CheckConstraint("status IN ('pending', 'approved', 'rejected')", name="ck_service_request_status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey("student_profiles.id", ondelete="CASCADE"), nullable=False, index=True)
    service_id = db.Column(db.Integer, db.ForeignKey("college_services.id", ondelete="RESTRICT"), nullable=False)
    category_id = db.Column(db.Integer, db.ForeignKey("service_categories.id", ondelete="RESTRICT"), nullable=False, index=True)
    service_name = db.Column(db.String(200), nullable=False)
    price_som = db.Column(db.Integer, nullable=False)
    student_comment = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    admin_comment = db.Column(db.String(1000), nullable=True)
    reviewed_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    student = db.relationship("StudentProfile")
    category = db.relationship("ServiceCategory")
    reviewer = db.relationship("User")
