"""Canonical student identities read from the college journal (SQL Server)."""
from dataclasses import dataclass
from datetime import date, datetime

from .journal_service import get_conn


@dataclass(frozen=True)
class JournalStudent:
    workflow_id: int
    last_name: str
    first_name: str
    middle_name: str | None
    group_name: str | None
    birthday: date | None

    def profile_values(self):
        return {"last_name": self.last_name, "first_name": self.first_name,
                "middle_name": self.middle_name, "group_name": self.group_name,
                "birthday": self.birthday}

    def search_result(self):
        # Public suggestions never expose dates of birth or platform account state.
        return {"student_workflow_id": self.workflow_id,
                "full_name": " ".join(filter(None, [self.last_name, self.first_name, self.middle_name])),
                "group_name": self.group_name}


# Select one current membership deterministically if journal history has several rows.
_SOURCE = """
    FROM dbo.StudentWorkFlow swf
    JOIN dbo.UserProfile up ON up.Id = swf.UserProfileId
    OUTER APPLY (
        SELECT TOP (1) sg.Code AS GroupCode
        FROM dbo.StudentEntryWorkFlow sewf
        JOIN dbo.StudentGroupEntryWorkFlow sgewf ON sgewf.Id = sewf.StudentGroupEntryWorkFlowId
        JOIN dbo.StudentGroup sg ON sg.Id = sgewf.StudentGroupId
        WHERE sewf.StudentWorkFlowId = swf.Id AND sewf.EndId IS NULL
        ORDER BY sewf.Id DESC
    ) membership
"""
_COLUMNS = "swf.Id, up.LastName, up.FirstName, up.MiddleName, membership.GroupCode, up.Birthday"


def _student(row):
    birthday = row[5]
    if isinstance(birthday, datetime):
        birthday = birthday.date()
    elif birthday is not None and not isinstance(birthday, date):
        birthday = date.fromisoformat(str(birthday)[:10])
    return JournalStudent(int(row[0]), (row[1] or "").strip(), (row[2] or "").strip(),
                          (row[3] or "").strip() or None, (row[4] or "").strip() or None, birthday)


def _read(sql, params):
    connection = get_conn()
    try:
        connection.timeout = 10
        cursor = connection.cursor()
        cursor.execute(sql, *params)
        return [_student(row) for row in cursor.fetchall()]
    finally:
        connection.close()


def search_students(query):
    query = " ".join(query.split())
    if not 3 <= len(query) <= 100:
        return []
    words = query.lower().replace("ё", "е").split()[:6]
    # Escape SQL LIKE metacharacters; all values are passed as parameters.
    params = []
    for word in words:
        for char in ("\\", "%", "_", "["):
            word = word.replace(char, "\\" + char)
        params.append("%" + word + "%")
    expression = "REPLACE(LOWER(CONCAT(up.LastName, ' ', up.FirstName, ' ', up.MiddleName, ' ', membership.GroupCode)), N'ё', N'е')"
    conditions = " AND ".join(f"{expression} LIKE ? ESCAPE '\\'" for _ in words)
    return _read(f"SELECT TOP (12) {_COLUMNS} {_SOURCE} WHERE swf.EndId IS NULL AND ({conditions}) ORDER BY up.LastName, up.FirstName, up.MiddleName, swf.Id", params)


def fetch_students(workflow_ids):
    ids = list(dict.fromkeys(workflow_ids))
    if not ids:
        return {}
    if len(ids) > 100 or any(type(value) is not int or value <= 0 for value in ids):
        raise ValueError("Expected up to 100 positive journal IDs")
    placeholders = ",".join("?" for _ in ids)
    rows = _read(f"SELECT {_COLUMNS} {_SOURCE} WHERE swf.EndId IS NULL AND swf.Id IN ({placeholders})", ids)
    return {row.workflow_id: row for row in rows}


def get_student(workflow_id):
    return fetch_students([workflow_id]).get(workflow_id)
