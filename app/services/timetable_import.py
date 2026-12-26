"""Write validated class slots and audit records in one SQLAlchemy transaction."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import BinaryIO, Literal

from sqlalchemy import Table, delete, insert, select, text, update
from sqlalchemy.engine import Connection, Engine

from app.models.tables import Group
from app.services.timetable_xlsx import Issue, References, Slot, Validation, validate_xlsx


@dataclass(frozen=True)
class ImportTables:
    base_slot: Table
    slot_group: Table
    slot_teacher: Table
    change_log: Table
    group_parent: Table


@dataclass(frozen=True)
class ImportResult:
    slot_ids: tuple[int, ...]
    validation: Validation


def conflicting_slot(
    connection: Connection, tables: ImportTables, slot: Slot
) -> tuple[str, int] | None:
    base = tables.base_slot
    active_slots = select(base.c.id).where(
        base.c.term_id == slot.term_id,
        base.c.weekday == slot.weekday,
        base.c.period_number == slot.period_number,
        (base.c.effective_to.is_(None) | (base.c.effective_to >= slot.effective_from)),
    )
    group = tables.slot_group
    group_conflict = connection.scalar(
        select(group.c.slot_id)
        .where(
            group.c.slot_id.in_(active_slots),
            group.c.group_id.in_(
                select(tables.group_parent.c.group_id)
                .where(tables.group_parent.c.parent_group_id == slot.group_id)
                .union(select(group.c.group_id).where(group.c.group_id == slot.group_id))
            ),
        )
        .limit(1)
    )
    if group_conflict is not None:
        return "E", group_conflict

    if slot.teacher_ids:
        teacher = tables.slot_teacher
        teacher_conflict = connection.scalar(
            select(teacher.c.slot_id)
            .where(teacher.c.slot_id.in_(active_slots), teacher.c.teacher_id.in_(slot.teacher_ids))
            .limit(1)
        )
        if teacher_conflict is not None:
            return "G", teacher_conflict

    if slot.room_id is not None:
        room_conflict = connection.scalar(
            active_slots.where(
                (base.c.room_id == slot.room_id)
                | (
                    base.c.room_id.is_(None)
                    & base.c.id.in_(
                        select(group.c.slot_id)
                        .join(Group, Group.id == group.c.group_id)
                        .where(Group.home_room_id == slot.room_id)
                    )
                )
            ).limit(1)
        )
        if room_conflict is not None:
            return "H", room_conflict

    return None


def insert_slot(
    connection: Connection,
    tables: ImportTables,
    slot: Slot,
    *,
    user_id: int,
    source: Literal["web", "mcp"],
    batch_id: int,
) -> int:
    values = {
        "term_id": slot.term_id,
        "weekday": slot.weekday,
        "period_number": slot.period_number,
        "subject_id": slot.subject_id,
        "room_id": None if slot.use_home_room else slot.room_id,
        "effective_from": slot.effective_from,
        "effective_to": slot.effective_to,
    }
    statement = insert(tables.base_slot).values(**values).returning(tables.base_slot.c.id)
    slot_id = connection.execute(statement).scalar_one()
    connection.execute(insert(tables.slot_group).values(slot_id=slot_id, group_id=slot.group_id))
    if slot.teacher_ids:
        connection.execute(
            insert(tables.slot_teacher),
            [{"slot_id": slot_id, "teacher_id": teacher_id} for teacher_id in slot.teacher_ids],
        )

    snapshot = {
        **values,
        "effective_from": slot.effective_from.isoformat(),
        "effective_to": slot.effective_to.isoformat() if slot.effective_to else None,
        "group_ids": [slot.group_id],
        "teacher_ids": list(slot.teacher_ids),
    }
    connection.execute(
        insert(tables.change_log).values(
            batch_id=batch_id,
            entity="base_slot",
            entity_id=slot_id,
            action="create",
            before=None,
            after=snapshot,
            user_id=user_id,
            source=source,
        )
    )
    return slot_id


class ImportConflicts(Exception):
    def __init__(self, issues: tuple[Issue, ...]):
        super().__init__("기존 시간표와 겹치는 행이 있습니다.")
        self.issues = issues


def replace_class_schedule(connection, tables, slot, *, batch_id, user_id, source):
    base, group, teacher = tables.base_slot, tables.slot_group, tables.slot_teacher
    existing = (
        connection.execute(
            select(base)
            .join(group, group.c.slot_id == base.c.id)
            .where(
                group.c.group_id == slot.group_id,
                base.c.term_id == slot.term_id,
                base.c.effective_to.is_(None) | (base.c.effective_to >= slot.effective_from),
                # 끝이 정해진 강좌는 그 기간과 겹치는 것만 바꾼다
                *([base.c.effective_from <= slot.effective_to] if slot.effective_to else []),
            )
        )
        .mappings()
        .all()
    )
    for old in existing:
        slot_id = old["id"]
        groups = list(
            connection.scalars(select(group.c.group_id).where(group.c.slot_id == slot_id))
        )
        if set(groups) != {slot.group_id}:
            raise ImportConflicts(
                (
                    Issue(
                        slot.row,
                        f"E{slot.row}",
                        "shared_slot",
                        "여러 그룹이 공유하는 기존 수업을 먼저 정리하세요.",
                    ),
                )
            )
        teachers = list(
            connection.scalars(select(teacher.c.teacher_id).where(teacher.c.slot_id == slot_id))
        )
        before = {
            **{
                key: value.isoformat() if hasattr(value, "isoformat") else value
                for key, value in old.items()
            },
            "group_ids": groups,
            "teacher_ids": teachers,
        }
        if old["effective_from"] < slot.effective_from:
            end = slot.effective_from - timedelta(days=1)
            updated = connection.execute(
                update(base)
                .where(base.c.id == slot_id)
                .values(effective_to=end, version=base.c.version + 1)
                .returning(base.c.version, base.c.updated_at)
            ).one()
            action, after = (
                "update",
                {
                    **before,
                    "effective_to": end.isoformat(),
                    "version": updated.version,
                    "updated_at": updated.updated_at.isoformat(),
                },
            )
        else:
            connection.execute(delete(teacher).where(teacher.c.slot_id == slot_id))
            connection.execute(delete(group).where(group.c.slot_id == slot_id))
            connection.execute(delete(base).where(base.c.id == slot_id))
            action, after = "delete", None
        connection.execute(
            insert(tables.change_log).values(
                batch_id=batch_id,
                entity="base_slot",
                entity_id=slot_id,
                action=action,
                before=before,
                after=after,
                user_id=user_id,
                source=source,
            )
        )


def import_xlsx(
    upload: BinaryIO,
    references: References,
    *,
    engine: Engine,
    tables: ImportTables,
    user_id: int,
    source: Literal["web", "mcp"] = "web",
    batch_id: int,
    max_period: int = 7,
) -> ImportResult:
    if type(batch_id) is not int or batch_id <= 0:
        raise ValueError("유효한 업로드 배치 ID가 필요합니다.")
    validation = validate_xlsx(upload, references, max_period=max_period)
    if validation.errors:
        return ImportResult((), validation)

    slot_ids = []
    conflicts = []
    try:
        with engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                # Serialize imports, including the first insert into an empty timetable.
                connection.execute(text("SELECT pg_advisory_xact_lock(74286, 3)"))

            affected = {(slot.term_id, slot.group_id): slot for slot in validation.slots}
            for slot in affected.values():
                replace_class_schedule(
                    connection, tables, slot, batch_id=batch_id, user_id=user_id, source=source
                )

            for slot in validation.slots:
                conflict = conflicting_slot(connection, tables, slot)
                if conflict is not None:
                    column, existing_id = conflict
                    conflicts.append(
                        Issue(
                            slot.row,
                            f"{column}{slot.row}",
                            "existing_overlap",
                            f"시간표 #{existing_id}와 겹칩니다.",
                        )
                    )

            if conflicts:
                raise ImportConflicts(tuple(conflicts))

            for slot in validation.slots:
                slot_ids.append(
                    insert_slot(
                        connection,
                        tables,
                        slot,
                        user_id=user_id,
                        source=source,
                        batch_id=batch_id,
                    )
                )
    except ImportConflicts as exc:
        return ImportResult((), Validation(errors=exc.issues, warnings=validation.warnings))

    return ImportResult(tuple(slot_ids), validation)
