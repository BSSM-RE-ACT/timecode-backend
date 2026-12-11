from dataclasses import replace

from app.models.tables import BaseSlot, ChangeLog, GroupParent, ImportBatch, SlotGroup, SlotTeacher
from app.services.timetable_import import ImportTables, conflicting_slot, insert_slot
from app.services.timetable_xlsx import Slot


def test_inherited_room_is_dynamic_and_checked(db, seed):
    tables = ImportTables(
        *(m.__table__ for m in (BaseSlot, SlotGroup, SlotTeacher, ChangeLog, GroupParent))
    )
    seed.g1.home_room_id = seed.room.id
    batch = ImportBatch(user_id=seed.admin.id, source="web")
    db.add(batch)
    db.flush()
    slot = Slot(
        2,
        seed.term.id,
        seed.term.start_date,
        1,
        1,
        seed.g1.id,
        seed.math.id,
        (),
        seed.room.id,
        use_home_room=True,
    )
    slot_id = insert_slot(
        db.connection(), tables, slot, user_id=seed.admin.id, source="web", batch_id=batch.id
    )
    assert db.get(BaseSlot, slot_id).room_id is None
    other = replace(slot, group_id=seed.g2.id, use_home_room=False)
    assert conflicting_slot(db.connection(), tables, other) == ("H", slot_id)
    seed.g1.home_room_id = None
    db.flush()
    assert conflicting_slot(db.connection(), tables, other) is None
