#!/usr/bin/env python3
"""
Дозагрузка баллов из сетевого журнала за прошлые месяцы.

Нужен после массовой регистрации студентов: планировщик начисляет баллы только
с момента появления student_workflow_id, поэтому рейтинг (total_points) пустой.

Алгоритм для каждого календарного месяца в диапазоне:
  1. GradePointsService.finalize_month — оценки журнала → current_month_points
  2. rollover_all_active_students на 1-е число следующего месяца — перенос в total_points и SOM

Запуск на сервере (из каталога backend, с теми же env, что и API):

    python backfill_journal_points.py

    python backfill_journal_points.py --from 2025-09 --to 2026-05

    python backfill_journal_points.py --include-current-month --dry-run

Требуется доступ к журналу: JOURNAL_DB_* (production) или JOURNAL_API_BASE_URL (localdb).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, timedelta

from dotenv import load_dotenv
from flask import Flask
from sqlalchemy import func, select

from app.extensions import db
from app.models.journal_points import JournalProcessedMark
from app.models.student import StudentProfile
from app.models.user import User
from app.services.grade_points_service import GradePointsService
from app.services.month_rollover_service import rollover_all_active_students

logger = logging.getLogger("backfill_journal_points")


def _parse_year_month(value: str) -> tuple[int, int]:
    parts = value.strip().split("-")
    if len(parts) != 2:
        raise argparse.ArgumentTypeError(f"ожидается YYYY-MM, получено: {value!r}")
    year, month = int(parts[0]), int(parts[1])
    if month < 1 or month > 12:
        raise argparse.ArgumentTypeError(f"месяц должен быть 1..12: {value!r}")
    return year, month


def _month_start(year: int, month: int) -> date:
    return date(year, month, 1)


def _next_month_start(year: int, month: int) -> date:
    if month == 12:
        return date(year + 1, 1, 1)
    return date(year, month + 1, 1)


def _iter_months(
    from_year: int,
    from_month: int,
    to_year: int,
    to_month: int,
) -> list[tuple[int, int]]:
    months: list[tuple[int, int]] = []
    y, m = from_year, from_month
    while (y, m) <= (to_year, to_month):
        months.append((y, m))
        if m == 12:
            y, m = y + 1, 1
        else:
            m += 1
    return months


def _default_academic_year_start(today: date) -> date:
    """Сентябрь текущего или прошлого учебного года."""
    if today.month >= 9:
        return date(today.year, 9, 1)
    return date(today.year - 1, 9, 1)


def _default_end_month(today: date) -> date:
    """Первое число предыдущего календарного месяца."""
    if today.month == 1:
        return date(today.year - 1, 12, 1)
    return date(today.year, today.month - 1, 1)


def _create_minimal_app() -> Flask:
    """Flask без планировщика — безопасно для разового CLI-скрипта."""
    load_dotenv()
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv("DATABASE_URL")
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)
    return app


def _journal_base_url() -> str:
    return os.getenv("JOURNAL_API_BASE_URL", "http://localhost:5000")


def _suppress_notifications() -> None:
    noop = lambda *args, **kwargs: None  # noqa: E731
    import app.services.grade_points_service as grade_points_service
    import app.services.month_rollover_service as month_rollover_service
    import app.services.notification_service as notification_service

    notification_service.create_notification = noop
    grade_points_service.create_notification = noop
    month_rollover_service.create_notification = noop


def _print_preflight(app: Flask, force: bool) -> bool:
    """Проверки перед стартом. Возвращает False, если нужно остановиться."""
    with app.app_context():
        linked = db.session.execute(
            select(func.count(StudentProfile.id)).where(
                StudentProfile.student_workflow_id.isnot(None)
            )
        ).scalar() or 0
        total_students = db.session.execute(select(func.count(StudentProfile.id))).scalar() or 0
        without_journal = total_students - linked

        processed_marks = (
            db.session.execute(select(func.count(JournalProcessedMark.id))).scalar() or 0
        )
        with_total_points = (
            db.session.execute(
                select(func.count(StudentProfile.id)).where(StudentProfile.total_points > 0)
            ).scalar()
            or 0
        )

        journal_mode = (
            "JOURNAL_DB_SERVER (SQL Server)"
            if os.getenv("JOURNAL_DB_SERVER")
            else f"JOURNAL_API_BASE_URL={_journal_base_url()}"
        )

        print("=== Предварительная проверка ===")
        print(f"  Студентов всего:           {total_students}")
        print(f"  С привязкой к журналу:     {linked}")
        print(f"  Без student_workflow_id:   {without_journal}")
        print(f"  Уже обработано оценок:     {processed_marks}")
        print(f"  С total_points > 0:        {with_total_points}")
        print(f"  Источник журнала:          {journal_mode}")
        print()

        if linked == 0:
            print("ОШИБКА: ни у одного студента нет student_workflow_id.")
            print("Убедитесь, что анкеты подтверждены в сетевом журнале.")
            return False

        if without_journal:
            print(
                f"ПРЕДУПРЕЖДЕНИЕ: {without_journal} студент(ов) без журнала — "
                "баллы им не начислятся."
            )

        if processed_marks > 0 or with_total_points > 0:
            print(
                "ПРЕДУПРЕЖДЕНИЕ: в базе уже есть начисления "
                f"(оценок: {processed_marks}, профилей с баллами: {with_total_points})."
            )
            if not force:
                print(
                    "Повторный прогон безопасен для оценок (дубликаты не создаются), "
                    "но rollover может сдвинуть текущий месяц."
                )
                print("Добавьте --force, чтобы продолжить.")
                return False

        if not os.getenv("JOURNAL_DB_SERVER") and not os.getenv("JOURNAL_API_BASE_URL"):
            print(
                "ПРЕДУПРЕЖДЕНИЕ: не задан JOURNAL_DB_SERVER и JOURNAL_API_BASE_URL — "
                "по умолчанию http://localhost:5000"
            )

        return True


def _run_backfill(
    app: Flask,
    months: list[tuple[int, int]],
    include_current_month: bool,
    dry_run: bool,
) -> int:
    today = date.today()
    if not months:
        print("Диапазон месяцев пуст.")
        return 1

    last_year, last_month = months[-1]
    rollover_after_last = not (
        include_current_month
        and last_year == today.year
        and last_month == today.month
    )

    print("=== План ===")
    for y, m in months:
        print(f"  • {y}-{m:02d}: finalize_month")
        rollover_on = _next_month_start(y, m)
        if (y, m) == (last_year, last_month) and not rollover_after_last:
            print(f"    (без rollover — текущий месяц, баллы останутся в current_month_points)")
        else:
            print(f"    → rollover на {rollover_on.isoformat()}")
    print()

    if dry_run:
        print("Режим --dry-run: изменения в БД не вносятся.")
        return 0

    total_processed = 0
    total_moved = 0

    with app.app_context():
        service = GradePointsService(journal_base_url=_journal_base_url(), session=db.session)

        for y, m in months:
            label = f"{y}-{m:02d}"
            print(f"--- Месяц {label} ---")

            try:
                processed = service.finalize_month(year=y, month=m)
                total_processed += processed
                print(f"  finalize_month: новых оценок = {processed}")
            except Exception:
                logger.exception("finalize_month failed for %s", label)
                print(f"  ОШИБКА finalize_month за {label}, см. лог выше")
                return 1

            is_last = (y, m) == (last_year, last_month)
            if is_last and not rollover_after_last:
                continue

            rollover_date = _next_month_start(y, m)
            try:
                changed, moved = rollover_all_active_students(as_of=rollover_date)
                total_moved += moved
                print(
                    f"  rollover ({rollover_date.isoformat()}): "
                    f"профилей={changed}, перенесено баллов={moved}"
                )
            except Exception:
                logger.exception("rollover failed after %s", label)
                print(f"  ОШИБКА rollover после {label}")
                return 1

        print()
        print("=== Готово ===")
        print(f"  Всего новых оценок обработано: {total_processed}")
        print(f"  Всего баллов перенесено в total_points: {total_moved}")

        top = db.session.execute(
            select(StudentProfile)
            .join(User, User.id == StudentProfile.user_id)
            .where(User.is_active.is_(True))
            .order_by(StudentProfile.total_points.desc())
            .limit(5)
        ).scalars().all()
        if top:
            print("  Топ-5 по total_points:")
            for p in top:
                name = " ".join(
                    x for x in (p.last_name, p.first_name) if x
                ) or f"id={p.id}"
                print(
                    f"    {name}: total={p.total_points}, "
                    f"month={p.current_month_points}, som={p.total_som}"
                )

    return 0


def main(argv: list[str] | None = None) -> int:
    today = date.today()
    default_from = _default_academic_year_start(today)
    default_to = _default_end_month(today)

    parser = argparse.ArgumentParser(
        description="Дозагрузка баллов из журнала за прошлые месяцы (рейтинг total_points).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--from",
        dest="from_month",
        type=_parse_year_month,
        default=(default_from.year, default_from.month),
        metavar="YYYY-MM",
        help=f"первый месяц (по умолчанию {default_from.year}-{default_from.month:02d})",
    )
    parser.add_argument(
        "--to",
        dest="to_month",
        type=_parse_year_month,
        default=(default_to.year, default_to.month),
        metavar="YYYY-MM",
        help=f"последний месяц (по умолчанию {default_to.year}-{default_to.month:02d})",
    )
    parser.add_argument(
        "--include-current-month",
        action="store_true",
        help="включить текущий календарный месяц (баллы останутся в current_month_points)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="только проверка и план, без записи в БД",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="продолжить, даже если в БД уже есть начисления",
    )
    parser.add_argument(
        "--with-notifications",
        action="store_true",
        help="отправлять уведомления студентам (по умолчанию отключено)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="подробный лог",
    )

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    from_y, from_m = args.from_month
    to_y, to_m = args.to_month
    if (from_y, from_m) > (to_y, to_m):
        print("ОШИБКА: --from не может быть позже --to")
        return 1

    months = _iter_months(from_y, from_m, to_y, to_m)

    if args.include_current_month:
        cur = (today.year, today.month)
        if cur not in months and (cur[0], cur[1]) > (to_y, to_m):
            months.append(cur)

    if not os.getenv("DATABASE_URL"):
        print("ОШИБКА: не задана переменная DATABASE_URL")
        return 1

    app = _create_minimal_app()

    if not args.with_notifications:
        _suppress_notifications()

    if not _print_preflight(app, force=args.force or args.dry_run):
        return 1

    return _run_backfill(
        app,
        months=months,
        include_current_month=args.include_current_month,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
