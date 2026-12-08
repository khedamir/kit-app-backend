from ..extensions import db


class EmailVerification(db.Model):
    __tablename__ = "email_verifications"
    email_key = db.Column(db.String(64), primary_key=True)
    student_workflow_id = db.Column(db.Integer, nullable=False)
    nonce = db.Column(db.String(32), nullable=False)
    code_digest = db.Column(db.String(64), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)


class EmailRateLimit(db.Model):
    __tablename__ = "email_rate_limits"
    key = db.Column(db.String(64), primary_key=True)
    window_start = db.Column(db.DateTime, nullable=False, index=True)
    last_sent_at = db.Column(db.DateTime, nullable=False)
    count = db.Column(db.Integer, nullable=False)
