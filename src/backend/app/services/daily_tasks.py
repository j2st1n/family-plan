from datetime import UTC, date, datetime, time
from decimal import Decimal
from uuid import UUID

from sqlalchemy import CursorResult, Date, cast, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.errors import api_error
from app.models.child import Child
from app.models.child_reward_settings import ChildRewardSettings
from app.models.daily_task import DailyTask
from app.models.plan import Plan
from app.models.reward_ledger import RewardLedger
from app.models.streak import Streak
from app.models.task_template import TaskTemplate
from app.schemas.daily_task import ChildScheduleRequest, ChildTaskCreate, ManualTaskItem
from app.services.reward_settings import get_or_create_reward_settings
from app.services.streak_freeze import get_or_create_streak_freeze, is_date_frozen, record_freeze_use
from app.services.vacations import is_child_on_vacation


def _get_or_create_streak(db: Session, child_id: UUID, *, for_update: bool = False) -> Streak:
    stmt = select(Streak).where(Streak.child_id == child_id)
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    streak = db.scalar(stmt)
    if streak is None:
        db.execute(insert(Streak).values(child_id=child_id).on_conflict_do_nothing(index_elements=[Streak.child_id]))
        streak = db.scalars(stmt).one()
        if not for_update:
            db.commit()
    return streak


def _get_stars_total(db: Session, child_id: UUID) -> Decimal:
    result = db.scalar(
        select(func.coalesce(func.sum(RewardLedger.stars_delta), Decimal("0.00"))).where(
            RewardLedger.child_id == child_id
        )
    )
    return Decimal(result or "0.00")


def _is_missed_day(completed: int, total: int, threshold: int) -> bool:
    return total > 0 and (completed == 0 if threshold <= 0 else completed * 100 < total * threshold)


def can_protect_task_day(tasks: list[DailyTask], task_date: date, threshold: int) -> bool:
    eligible = [task for task in tasks if task.created_at.astimezone(UTC).date() <= task_date]
    return _is_missed_day(sum(task.status == "completed" for task in eligible), len(eligible), threshold)


def _get_streak_threshold(db: Session, child_id: UUID) -> int:
    threshold = db.scalar(select(ChildRewardSettings.streak_threshold).where(
        ChildRewardSettings.child_id == child_id,
    ))
    if threshold is not None:
        return threshold
    return db.scalar(select(Child.streak_threshold).where(Child.id == child_id)) or 80


def _has_missed_task_day(
    db: Session,
    child_id: UUID,
    after_date: date,
    before_date: date,
    threshold: int,
) -> bool:
    tasks = db.execute(
        select(DailyTask.task_date, DailyTask.status).where(
            DailyTask.child_id == child_id,
            DailyTask.task_date > after_date,
            DailyTask.task_date < before_date,
            DailyTask.approved.is_(True),
            DailyTask.status != "deleted",
            cast(func.timezone("UTC", DailyTask.created_at), Date) <= DailyTask.task_date,
        )
    ).all()

    tasks_by_date: dict[date, list[str]] = {}
    for task_date, status in tasks:
        tasks_by_date.setdefault(task_date, []).append(status)

    for task_date in sorted(tasks_by_date.keys()):
        statuses = tasks_by_date[task_date]
        completed = sum(1 for status in statuses if status == "completed")
        if not _is_missed_day(completed, len(statuses), threshold):
            continue

        # 1. Vacation exemption: dates within any vacation interval are automatically exempt
        if is_child_on_vacation(db, child_id, task_date):
            continue

        # 2. Already protected by freeze card
        if is_date_frozen(db, child_id, task_date):
            continue

        # An unprotected missed day breaks the streak until a card is applied.
        return True

    return False

def _has_new_historical_deletion(db: Session, streak: Streak) -> bool:
    return db.scalar(select(DailyTask.id).where(
        DailyTask.child_id == streak.child_id,
        DailyTask.task_date < date.today(),
        DailyTask.status == "deleted",
        DailyTask.approved.is_(True),
        cast(func.timezone("UTC", DailyTask.created_at), Date) <= DailyTask.task_date,
        DailyTask.updated_at > streak.updated_at,
    ).limit(1)) is not None


def generate_todays_tasks(db: Session, child_id: UUID) -> list[DailyTask]:
    return _generate_tasks_for_date(db, child_id, date.today())


def get_todays_tasks(db: Session, child_id: UUID) -> list[DailyTask]:
    return generate_todays_tasks(db, child_id)


def _is_historical_streak_task(task: DailyTask, today: date) -> bool:
    return task.approved and task.created_at.astimezone(UTC).date() <= task.task_date < today


def _award_task_and_update_streak(db: Session, task: DailyTask) -> None:
    stars = task.reward_stars
    if stars > 0:
        db.add(
            RewardLedger(
                child_id=task.child_id,
                source_type="daily_task",
                source_id=task.id,
                stars_delta=Decimal(str(stars)),
                reason=task.title,
            )
        )
    today = date.today()
    if _is_historical_streak_task(task, today):
        db.flush()
        streak = _recalculate_streak_from_tasks(db, task.child_id)
        streak.last_completed_date = today
        db.commit()
        return

    try:
        db.commit()
    except Exception:
        db.rollback()
        raise api_error("conflict", "Task already completed", 409)

    threshold = get_or_create_reward_settings(db, task.child_id).streak_threshold
    streak = _get_or_create_streak(db, task.child_id, for_update=True)
    if _has_new_historical_deletion(db, streak):
        streak = _recalculate_streak_from_tasks(db, task.child_id)

    # Always track that a task was completed today (for get_reward_summary)
    previous_date = streak.streak_updated_date or streak.last_completed_date
    streak.last_completed_date = today

    # Only parent-approved tasks count toward the daily completion rate.
    if streak.streak_updated_date != today:
        tasks = list(
            db.scalars(
                select(DailyTask).where(
                    DailyTask.child_id == task.child_id,
                    DailyTask.task_date == today,
                    DailyTask.approved.is_(True),
                    DailyTask.status != "deleted",
                )
            )
        )
        if tasks:
            completed = sum(1 for t in tasks if t.status == "completed")
            rate = int((completed / len(tasks)) * 100)
            qualifies = completed > 0 if threshold <= 0 else rate >= threshold
            if qualifies:
                if previous_date and not _has_missed_task_day(
                    db, task.child_id, previous_date, today, threshold
                ):
                    streak.current_days += 1
                else:
                    streak.current_days = 1
                streak.streak_updated_date = today

    if streak.current_days > streak.longest_days:
        streak.longest_days = streak.current_days

    db.commit()


def complete_task(db: Session, task_id: UUID, child_id: UUID, feedback: str | None, actual_seconds: int | None = None, operation_id: UUID | None = None, expected_version: int | None = None) -> DailyTask:
    task = db.scalar(
        select(DailyTask).where(
            DailyTask.id == task_id, DailyTask.child_id == child_id, DailyTask.status != "deleted"
        ).with_for_update()
    )
    if task is None:
        raise api_error("not_found", "Task not found", 404)
    if expected_version is not None and expected_version != task.completion_version:
        raise api_error("conflict", "Task changed; refresh before completing", 409)
    if operation_id is not None and task.completion_operation_id == operation_id and task.status in ("completed", "submitted"):
        return task
    if task.status != "pending":
        raise api_error("conflict", f"Task already {task.status}", 409)
    if task.created_by == "child" and not task.approved:
        raise api_error("conflict", "Task not yet approved by parent", 409)

    if task.reward_stars < 1:
        raise api_error("validation_error", "Parent must assign positive reward stars first", 422)
    completion_values = dict(actual_seconds=actual_seconds, completion_operation_id=operation_id)
    if task.require_approval:
        result = db.execute(
            update(DailyTask)
            .where(DailyTask.id == task_id, DailyTask.status == "pending")
            .values(status="submitted", submitted_at=datetime.now(UTC), child_feedback=feedback, **completion_values)
        )
        cursor_result: CursorResult = result  # type: ignore[assignment]
        if cursor_result.rowcount != 1:
            db.rollback()
            raise api_error("conflict", "Task already completed", 409)
        db.commit()
        db.refresh(task)
        return task

    result = db.execute(
        update(DailyTask)
        .where(DailyTask.id == task_id, DailyTask.status == "pending")
        .values(status="completed", completed_at=datetime.now(UTC), child_feedback=feedback, **completion_values)
    )
    cursor_result: CursorResult = result  # type: ignore[assignment]
    if cursor_result.rowcount != 1:
        db.rollback()
        raise api_error("conflict", "Task already completed", 409)
    db.refresh(task)

    _award_task_and_update_streak(db, task)
    db.refresh(task)
    return task


def approve_daily_task(db: Session, task_id: UUID, parent_id: UUID) -> DailyTask:
    task = db.scalar(
        select(DailyTask)
        .join(Child, DailyTask.child_id == Child.id)
        .where(
            DailyTask.id == task_id,
            Child.parent_id == parent_id,
            DailyTask.status != "deleted",
        )
        .with_for_update()
    )
    if task is None:
        raise api_error("not_found", "Task not found", 404)
    if task.status != "submitted":
        raise api_error("conflict", f"Task is not submitted for approval (current status: {task.status})", 409)

    task.status = "completed"
    task.completed_at = datetime.now(UTC)

    _award_task_and_update_streak(db, task)
    db.refresh(task)
    return task


def parent_check_daily_task(db: Session, task_id: UUID, parent_id: UUID) -> DailyTask:
    """家长直接代打卡（标记任务完成并给星发奖、更新连胜）"""
    task = db.scalar(
        select(DailyTask)
        .join(Child, DailyTask.child_id == Child.id)
        .where(
            DailyTask.id == task_id,
            Child.parent_id == parent_id,
            DailyTask.status != "deleted",
        )
        .with_for_update()
    )
    if task is None:
        raise api_error("not_found", "Task not found", 404)
    if task.status == "completed":
        return task

    task.status = "completed"
    task.completed_at = datetime.now(UTC)
    task.approved = True

    _award_task_and_update_streak(db, task)
    db.refresh(task)
    return task


def reject_daily_task(db: Session, task_id: UUID, parent_id: UUID) -> DailyTask:
    task = db.scalar(
        select(DailyTask)
        .join(Child, DailyTask.child_id == Child.id)
        .where(
            DailyTask.id == task_id,
            Child.parent_id == parent_id,
            DailyTask.status != "deleted",
        )
        .with_for_update()
    )
    if task is None:
        raise api_error("not_found", "Task not found", 404)
    if task.status != "submitted":
        raise api_error("conflict", f"Task is not submitted for approval (current status: {task.status})", 409)

    task.status = "pending"
    task.actual_seconds = None
    task.completion_operation_id = None
    task.completion_version += 1
    task.submitted_at = None
    db.commit()
    db.refresh(task)
    return task


def revoke_daily_task(db: Session, task_id: UUID, parent_id: UUID) -> DailyTask:
    task = db.scalar(
        select(DailyTask)
        .join(Child, DailyTask.child_id == Child.id)
        .where(
            DailyTask.id == task_id,
            Child.parent_id == parent_id,
            DailyTask.status != "deleted",
        )
        .with_for_update()
    )
    if task is None:
        raise api_error("not_found", "Task not found", 404)
    if task.status != "completed":
        raise api_error("conflict", f"Only completed tasks can be revoked (current status: {task.status})", 409)

    task.status = "pending"
    task.actual_seconds = None
    task.completion_operation_id = None
    task.completion_version += 1
    task.completed_at = None
    task.submitted_at = None

    db.execute(
        delete(RewardLedger).where(
            RewardLedger.source_type == "daily_task",
            RewardLedger.source_id == task.id,
        )
    )

    today = date.today()
    if _is_historical_streak_task(task, today):
        db.flush()
        streak = _recalculate_streak_from_tasks(db, task.child_id)
    else:
        streak = db.scalar(select(Streak).where(Streak.child_id == task.child_id))
    if streak:
        if task.task_date == today == streak.streak_updated_date:
            threshold = get_or_create_reward_settings(db, task.child_id).streak_threshold
            tasks = list(
                db.scalars(
                    select(DailyTask).where(
                        DailyTask.child_id == task.child_id,
                        DailyTask.task_date == task.task_date,
                        DailyTask.approved.is_(True),
                        DailyTask.status != "deleted",
                    )
                )
            )
            completed = sum(1 for t in tasks if t.status == "completed" and t.id != task.id)
            rate = int((completed / len(tasks)) * 100) if tasks else 0
            qualifies = completed > 0 if threshold <= 0 else rate >= threshold
            if not qualifies:
                if streak.current_days > 0:
                    streak.current_days -= 1
                streak.streak_updated_date = None

        latest_completed_date = db.scalar(
            select(func.max(DailyTask.task_date)).where(
                DailyTask.child_id == task.child_id,
                DailyTask.status == "completed",
                DailyTask.id != task.id,
            )
        )
        streak.last_completed_date = latest_completed_date

    db.commit()
    db.refresh(task)
    return task


def get_reward_summary(db: Session, child_id: UUID) -> dict:
    stars_total = _get_stars_total(db, child_id)
    threshold = get_or_create_reward_settings(db, child_id).streak_threshold
    streak = _get_or_create_streak(db, child_id, for_update=True)

    # Use streak_updated_date as the authoritative date that counted toward the
    # streak. Fall back to last_completed_date for legacy rows. Dates without
    # approved tasks are rest days and do not break the streak.
    effective_date = streak.streak_updated_date or streak.last_completed_date
    today = date.today()
    if _has_new_historical_deletion(db, streak):
        streak = _recalculate_streak_from_tasks(db, child_id)
    elif effective_date and _has_missed_task_day(db, child_id, effective_date, today, threshold):
        streak.current_days = 0
    db.commit()

    freeze = get_or_create_streak_freeze(db, child_id)
    on_vacation = is_child_on_vacation(db, child_id, today)

    return {
        "stars_total": stars_total,
        "current_streak_days": streak.current_days,
        "streak_freeze_count": freeze.available_count,
        "is_on_vacation": on_vacation,
    }


def apply_streak_freeze(db: Session, child_id: UUID, task_date: date) -> None:
    if task_date >= date.today():
        raise api_error("unprocessable", "只能保护过去的任务日", 422)

    child = db.scalar(select(Child.id).where(Child.id == child_id).with_for_update(key_share=True))
    if child is None:
        raise api_error("not_found", "Child not found", 404)
    threshold = _get_streak_threshold(db, child_id)
    _get_or_create_streak(db, child_id, for_update=True)
    if is_date_frozen(db, child_id, task_date):
        db.commit()
        return

    tasks = list(db.scalars(select(DailyTask).where(
        DailyTask.child_id == child_id,
        DailyTask.task_date == task_date,
        DailyTask.approved.is_(True),
        DailyTask.status != "deleted",
    )))
    if (
        not _is_missed_day(sum(task.status == "completed" for task in tasks), len(tasks), threshold)
        or not can_protect_task_day(tasks, task_date, threshold)
        or is_child_on_vacation(db, child_id, task_date)
    ):
        raise api_error("conflict", "该日期无需使用保护卡", 409)

    freeze = get_or_create_streak_freeze(db, child_id, for_update=True)
    if freeze.available_count <= 0:
        raise api_error("conflict", "没有可用的保护卡", 409)

    record_freeze_use(db, freeze, task_date)
    db.flush()
    _recalculate_streak_from_tasks(db, child_id)
    db.commit()


def _recalculate_streak_from_tasks(db: Session, child_id: UUID) -> Streak:
    """Rebuild corrected history atomically with its edit, without changing rewards."""
    streak = _get_or_create_streak(db, child_id, for_update=True)
    threshold = _get_streak_threshold(db, child_id)
    today = date.today()
    rows = db.execute(select(DailyTask.task_date, DailyTask.status).where(
        DailyTask.child_id == child_id,
        DailyTask.task_date <= today,
        DailyTask.approved.is_(True),
        DailyTask.status != "deleted",
        cast(func.timezone("UTC", DailyTask.created_at), Date) <= DailyTask.task_date,
    )).all()
    days: dict[date, list[str]] = {}
    for task_date, status in rows:
        days.setdefault(task_date, []).append(status)
    current = longest = 0
    last_qualified = None
    for task_date, statuses in sorted(days.items()):
        completed = sum(status == "completed" for status in statuses)
        qualifies = completed > 0 if threshold <= 0 else completed * 100 >= len(statuses) * threshold
        if qualifies:
            current += 1
            longest = max(longest, current)
            last_qualified = task_date
        elif task_date < today and not is_child_on_vacation(db, child_id, task_date) and not is_date_frozen(db, child_id, task_date):
            current = 0
    streak.current_days = current
    streak.longest_days = max(streak.longest_days, longest)
    streak.streak_updated_date = last_qualified
    # Acknowledge corrections even when their resulting count is unchanged.
    streak.updated_at = datetime.now(UTC)
    return streak

def create_manual_daily_tasks(
    db: Session, plan: Plan, task_date: date, task_payloads: list[ManualTaskItem]
) -> list[DailyTask]:
    dailies = []
    for i, item in enumerate(task_payloads):
        dt = DailyTask(
            child_id=plan.child_id,
            plan_id=plan.id,
            task_date=task_date,
            title=item.title,
            description=item.description,
            expected_minutes=item.expected_minutes,
            reward_stars=item.reward_stars,
            sort_order=i,
            require_approval=item.require_approval,
            scheduled_start=_parse_time(item.scheduled_start),
            scheduled_end=_parse_time(item.scheduled_end),
        )
        db.add(dt)
        dailies.append(dt)
    db.commit()
    return dailies


def list_tasks_for_date(db: Session, child_id: UUID, task_date: date) -> list[DailyTask]:
    return _generate_tasks_for_date(db, child_id, task_date)


def update_daily_task(db: Session, task_id: UUID, plan: Plan, data: ManualTaskItem) -> DailyTask:
    task = db.scalar(
        select(DailyTask).where(
            DailyTask.id == task_id, DailyTask.plan_id == plan.id, DailyTask.status != "deleted"
        ).with_for_update()
    )
    if task is None:
        raise api_error("not_found", "Task not found", 404)
    if task.status in ("completed", "submitted"):
        raise api_error("conflict", f"Cannot edit {task.status} task", 409)
    if ((task.created_by == "child" and not task.approved) or task.reward_stars < 1) and "reward_stars" not in data.model_fields_set:
        raise api_error("validation_error", "Choose reward stars before approving this task", 422)
    was_approved = task.approved
    if data.approved is not None:
        task.approved = data.approved
    if task.created_by == "child" and not task.approved:
        task.approved = True
    task.title = data.title
    if "description" in data.model_fields_set:
        task.description = data.description
    if "expected_minutes" in data.model_fields_set:
        task.expected_minutes = data.expected_minutes
    if "reward_stars" in data.model_fields_set:
        task.reward_stars = data.reward_stars
    if "require_approval" in data.model_fields_set:
        task.require_approval = data.require_approval
    if "scheduled_start" in data.model_fields_set:
        task.scheduled_start = _parse_time(data.scheduled_start)
    if "scheduled_end" in data.model_fields_set:
        task.scheduled_end = _parse_time(data.scheduled_end)
    if task.approved != was_approved and task.task_date <= date.today() and task.created_at.astimezone(UTC).date() <= task.task_date:
        db.flush()
        _recalculate_streak_from_tasks(db, task.child_id)
    db.commit()
    db.refresh(task)
    return task


def delete_daily_task(db: Session, task_id: UUID, plan: Plan) -> None:
    task = db.scalar(
        select(DailyTask).where(
            DailyTask.id == task_id, DailyTask.plan_id == plan.id, DailyTask.status != "deleted"
        ).with_for_update()
    )
    if task is None:
        raise api_error("not_found", "Task not found", 404)
    if task.status in ("completed", "submitted"):
        raise api_error("conflict", f"Cannot delete {task.status} task", 409)
    task.status = "deleted"
    if task.approved and task.task_date <= date.today() and task.created_at.astimezone(UTC).date() <= task.task_date:
        db.flush()
        _recalculate_streak_from_tasks(db, task.child_id)
    db.commit()


def _generate_tasks_for_date(db: Session, child_id: UUID, task_date: date) -> list[DailyTask]:
    if task_date < date.today():
        return _list_existing_tasks_for_date(db, child_id, task_date)

    weekday = task_date.isoweekday()
    existing_ids = set(
        db.scalars(
            select(DailyTask.task_template_id).where(
                DailyTask.child_id == child_id,
                DailyTask.task_date == task_date,
                DailyTask.task_template_id.isnot(None),
            )
        )
    )
    active_templates = db.scalars(
        select(TaskTemplate)
        .join(Plan, TaskTemplate.plan_id == Plan.id)
        .where(
            Plan.child_id == child_id,
            Plan.status == "active",
            Plan.start_date <= task_date,
            (Plan.end_date.is_(None)) | (Plan.end_date >= task_date),
            TaskTemplate.status == "active",
        )
    ).all()

    new_dailies: list[DailyTask] = []
    for tpl in active_templates:
        if tpl.id in existing_ids:
            continue
        if tpl.weekdays and weekday not in tpl.weekdays:
            continue
        daily = DailyTask(
            child_id=child_id,
            plan_id=tpl.plan_id,
            task_template_id=tpl.id,
            task_date=task_date,
            title=tpl.title,
            description=tpl.description,
            expected_minutes=tpl.expected_minutes,
            reward_stars=tpl.reward_stars,
            sort_order=tpl.sort_order,
            require_approval=tpl.require_approval,
        )
        db.add(daily)
        new_dailies.append(daily)

    if new_dailies:
        db.commit()

    return _list_existing_tasks_for_date(db, child_id, task_date)

def _list_existing_tasks_for_date(db: Session, child_id: UUID, task_date: date) -> list[DailyTask]:
    return list(
        db.scalars(
            select(DailyTask)
            .where(
                DailyTask.child_id == child_id,
                DailyTask.task_date == task_date,
                DailyTask.status != "deleted",
            )
            .order_by(DailyTask.status.asc(), DailyTask.scheduled_start.isnot(None).desc(), DailyTask.scheduled_start.asc(), DailyTask.sort_order, DailyTask.created_at)
        )
    )


def create_child_task(db: Session, child_id: UUID, plan_id: UUID, data) -> DailyTask:
    task = DailyTask(
        child_id=child_id,
        plan_id=plan_id,
        task_date=date.today(),
        title=data.title,
        expected_minutes=data.expected_minutes,
        reward_stars=1,  # Internal placeholder; hidden until the parent explicitly assigns it.
        status="pending",
        created_by="child",
        approved=False,
        schedule_by="child" if data.scheduled_start else None,
        scheduled_start=_parse_time(data.scheduled_start),
        scheduled_end=_parse_time(data.scheduled_end),
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def schedule_child_task(db: Session, task_id: UUID, child_id: UUID, data) -> DailyTask:
    task = db.scalar(
        select(DailyTask).where(
            DailyTask.id == task_id, DailyTask.child_id == child_id, DailyTask.status != "deleted"
        ).with_for_update()
    )
    if task is None:
        raise api_error("not_found", "Task not found", 404)
    if task.status == "completed":
        raise api_error("conflict", "Task already completed", 409)
    task.scheduled_start = _parse_time(data.scheduled_start)
    task.scheduled_end = _parse_time(data.scheduled_end)
    task.schedule_by = "child"
    db.commit()
    db.refresh(task)
    return task


def update_child_task(db: Session, task_id: UUID, child_id: UUID, data) -> DailyTask:
    task = db.scalar(
        select(DailyTask).where(
            DailyTask.id == task_id, DailyTask.child_id == child_id, DailyTask.status != "deleted"
        ).with_for_update()
    )
    if task is None:
        raise api_error("not_found", "Task not found", 404)
    if task.status == "completed":
        raise api_error("conflict", "Task already completed", 409)
    if task.created_by != "child" or task.approved:
        raise api_error("conflict", "Cannot edit this task", 409)
    task.title = data.title
    task.expected_minutes = data.expected_minutes
    task.scheduled_start = _parse_time(data.scheduled_start)
    task.scheduled_end = _parse_time(data.scheduled_end)
    task.schedule_by = "child" if data.scheduled_start else None
    db.commit()
    db.refresh(task)
    return task


def delete_child_task(db: Session, task_id: UUID, child_id: UUID) -> None:
    task = db.scalar(
        select(DailyTask).where(
            DailyTask.id == task_id, DailyTask.child_id == child_id, DailyTask.status != "deleted"
        ).with_for_update()
    )
    if task is None:
        raise api_error("not_found", "Task not found", 404)
    if task.created_by != "child" or task.approved:
        raise api_error("conflict", "Cannot delete this task", 409)
    task.status = "deleted"
    db.commit()


def _parse_time(value: str | None) -> time | None:
    if not value:
        return None
    return time.fromisoformat(value)
