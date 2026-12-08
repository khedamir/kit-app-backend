"""Update only personal fields; account identity, balances and questionnaire are untouched."""
from sqlalchemy import or_, update

from ..extensions import db
from ..models import User, StudentProfile
from . import journal_students


def sync_student_profiles(user_id=None):
    query = db.select(StudentProfile.student_workflow_id).join(User).where(
        User.is_active.is_(True), User.role == "student",
        StudentProfile.student_workflow_id.isnot(None),
    )
    if user_id is not None:
        query = query.where(User.id == user_id)
    ids = list(db.session.execute(query).scalars())
    changed = 0
    for start in range(0, len(ids), 100):
        students = journal_students.fetch_students(ids[start:start + 100])
        for workflow_id, student in students.items():
            if not student.first_name or not student.last_name:
                continue  # Incomplete source data must not erase an existing name.
            values = student.profile_values()
            result = db.session.execute(update(StudentProfile).where(
                StudentProfile.student_workflow_id == workflow_id,
                StudentProfile.user_id.in_(db.select(User.id).where(User.is_active.is_(True), User.role == "student")),
                or_(*(getattr(StudentProfile, field).is_distinct_from(value) for field, value in values.items())),
            ).values(**values).execution_options(synchronize_session=False))
            changed += result.rowcount
    db.session.commit()
    return changed
