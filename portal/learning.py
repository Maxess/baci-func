"""Quiz + homework engine (feature-flagged in admin settings).

Both features are OFF by default (settings ``feature_quiz_enabled`` /
``feature_homework_enabled``). When a feature is disabled the portal
hides its menu entries and answers 403, so a school can enable it only
where it actually uses it. The DB schema is always created (harmless
empty tables) so toggling never needs a migration.

Grading is pure/deterministic: ``grade_answers`` is unit-tested without
HTTP. Quiz options are stored as JSON; answers arrive as
question-id -> chosen option index.
"""
from __future__ import annotations

import json

from portal.db import now_iso
from portal.tenancy import is_platform_admin, tenant_of

QUIZ_SETTING = "feature_quiz_enabled"
HOMEWORK_SETTING = "feature_homework_enabled"


def feature_enabled(settings: dict, key: str) -> bool:
    return (settings or {}).get(key) == "1"


# ------------------------------------------------------------------ quizzes

def create_quiz(db, *, title, class_id=None, description="", created_by=None,
                tenant_id=1) -> int:
    cur = db.execute(
        "INSERT INTO quizzes(title,description,class_id,created_by,tenant_id,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (title.strip(), description or "", class_id, created_by, tenant_id, now_iso()))
    return cur.lastrowid


def add_question(db, quiz_id, *, text, options, correct_index, points=1) -> int:
    opts = [str(o) for o in (options or [])][:6]
    while len(opts) < 2:
        opts.append("")
    try:
        correct_index = int(correct_index)
    except (TypeError, ValueError):
        correct_index = 0
    correct_index = max(0, min(correct_index, len(opts) - 1))
    try:
        points = max(1, int(float(points)))
    except (TypeError, ValueError):
        points = 1
    order = db.conn.execute(
        "SELECT COALESCE(MAX(sort_order),0)+1 FROM quiz_questions WHERE quiz_id=?",
        (quiz_id,)).fetchone()[0]
    cur = db.execute(
        "INSERT INTO quiz_questions(quiz_id,text,options_json,correct_index,points,sort_order) "
        "VALUES(?,?,?,?,?,?)",
        (quiz_id, text.strip(), json.dumps(opts, ensure_ascii=False),
         correct_index, points, order))
    return cur.lastrowid


def quiz_questions(db, quiz_id):
    return db.conn.execute(
        "SELECT * FROM quiz_questions WHERE quiz_id=? ORDER BY sort_order, id",
        (quiz_id,)).fetchall()


def grade_answers(questions, answers: dict) -> tuple:
    """(score, max_score) for qid->chosen-index answers. Pure function."""
    score = 0
    maximum = 0
    for q in questions:
        pts = q["points"] if not isinstance(q, dict) else q.get("points", 1)
        correct = q["correct_index"] if not isinstance(q, dict) else q.get("correct_index", 0)
        qid = q["id"] if not isinstance(q, dict) else q.get("id")
        maximum += int(pts or 0)
        try:
            chosen = int((answers or {}).get(qid, (answers or {}).get(str(qid), -1)))
        except (TypeError, ValueError):
            chosen = -1
        if chosen == int(correct or 0):
            score += int(pts or 0)
    return score, maximum


def submit_attempt(db, quiz_id, user_id, answers: dict) -> dict:
    questions = quiz_questions(db, quiz_id)
    score, maximum = grade_answers(questions, answers or {})
    percent = round(100.0 * score / maximum, 1) if maximum else 0.0
    norm = {str(k): v for k, v in (answers or {}).items()}
    cur = db.execute(
        "INSERT INTO quiz_attempts(quiz_id,user_id,answers_json,score,max_score,percent,submitted_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (quiz_id, user_id, json.dumps(norm, ensure_ascii=False), score, maximum,
         percent, now_iso()))
    return {"attempt_id": cur.lastrowid, "score": score,
            "max_score": maximum, "percent": percent}


def _visible_class_ids(db, user):
    """None = sees everything (admin); else the class ids the user may act in."""
    if user["role"] == "admin":
        return None
    if user["role"] == "teacher":
        rows = db.conn.execute(
            "SELECT id FROM classes WHERE teacher_id=?", (user["id"],)).fetchall()
        return {r[0] for r in rows}
    rows = db.conn.execute(
        "SELECT class_id FROM class_members WHERE user_id=?", (user["id"],)).fetchall()
    return {r[0] for r in rows}


def list_quizzes(db, user):
    if is_platform_admin(user):
        rows = db.conn.execute(
            "SELECT q.*, c.title AS class_title FROM quizzes q "
            "LEFT JOIN classes c ON c.id=q.class_id "
            "WHERE q.is_active=1 ORDER BY q.created_at DESC, q.id DESC").fetchall()
    else:
        rows = db.conn.execute(
            "SELECT q.*, c.title AS class_title FROM quizzes q "
            "LEFT JOIN classes c ON c.id=q.class_id "
            "WHERE q.is_active=1 AND q.tenant_id=? "
            "ORDER BY q.created_at DESC, q.id DESC", (tenant_of(user),)).fetchall()
    allowed = _visible_class_ids(db, user)
    if allowed is None:
        return rows
    return [r for r in rows
            if r["class_id"] is None or r["class_id"] in allowed
            or r["created_by"] == user["id"]]


def get_quiz(db, quiz_id):
    return db.conn.execute(
        "SELECT * FROM quizzes WHERE id=?", (quiz_id,)).fetchone()


def quiz_visible_to(db, quiz, user) -> bool:
    if quiz is None:
        return False
    if not is_platform_admin(user) and tenant_of(quiz) != tenant_of(user):
        return False
    if user["role"] == "admin" or quiz["created_by"] == user["id"]:
        return True
    return any(q["id"] == quiz["id"] for q in list_quizzes(db, user))


# ----------------------------------------------------------------- homework

def create_homework(db, *, title, class_id=None, description="", due_date="",
                    created_by=None, tenant_id=1) -> int:
    cur = db.execute(
        "INSERT INTO homeworks(title,description,class_id,due_date,created_by,tenant_id,created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (title.strip(), description or "", class_id, due_date or "",
         created_by, tenant_id, now_iso()))
    return cur.lastrowid


def list_homeworks(db, user):
    if is_platform_admin(user):
        rows = db.conn.execute(
            "SELECT h.*, c.title AS class_title FROM homeworks h "
            "LEFT JOIN classes c ON c.id=h.class_id "
            "ORDER BY h.created_at DESC, h.id DESC").fetchall()
    else:
        rows = db.conn.execute(
            "SELECT h.*, c.title AS class_title FROM homeworks h "
            "LEFT JOIN classes c ON c.id=h.class_id "
            "WHERE h.tenant_id=? ORDER BY h.created_at DESC, h.id DESC",
            (tenant_of(user),)).fetchall()
    allowed = _visible_class_ids(db, user)
    if allowed is None:
        return rows
    return [r for r in rows
            if r["class_id"] is None or r["class_id"] in allowed
            or r["created_by"] == user["id"]]


def get_homework(db, homework_id):
    return db.conn.execute(
        "SELECT * FROM homeworks WHERE id=?", (homework_id,)).fetchone()


def homework_visible_to(db, hw, user) -> bool:
    if hw is None:
        return False
    if not is_platform_admin(user) and tenant_of(hw) != tenant_of(user):
        return False
    if user["role"] == "admin" or hw["created_by"] == user["id"]:
        return True
    return any(h["id"] == hw["id"] for h in list_homeworks(db, user))


def submit_homework(db, homework_id, user_id, *, body_text="",
                    original_name="", stored_name="", file_size=0) -> int:
    """One submission per student; resubmitting replaces text/file."""
    db.execute(
        "INSERT INTO homework_submissions(homework_id,user_id,body_text,file_name,stored_name,"
        "file_size,submitted_at) VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(homework_id,user_id) DO UPDATE SET "
        "body_text=excluded.body_text, file_name=excluded.file_name, "
        "stored_name=excluded.stored_name, file_size=excluded.file_size, "
        "submitted_at=excluded.submitted_at, grade='', comment='', graded_by=NULL, graded_at=''",
        (homework_id, user_id, body_text or "", original_name or "",
         stored_name or "", int(file_size or 0), now_iso()))
    row = db.conn.execute(
        "SELECT id FROM homework_submissions WHERE homework_id=? AND user_id=?",
        (homework_id, user_id)).fetchone()
    return row["id"] if row else 0


def grade_homework(db, submission_id, *, grade="", comment="", graded_by=None):
    db.execute(
        "UPDATE homework_submissions SET grade=?, comment=?, graded_by=?, graded_at=? WHERE id=?",
        (grade or "", comment or "", graded_by, now_iso(), submission_id))


def list_submissions(db, homework_id):
    return db.conn.execute(
        "SELECT s.*, u.full_name, u.username FROM homework_submissions s "
        "JOIN users u ON u.id=s.user_id WHERE s.homework_id=? "
        "ORDER BY s.submitted_at DESC", (homework_id,)).fetchall()
