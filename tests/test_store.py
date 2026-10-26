from pathlib import Path

from fusion_drawing_parser.tasks import states
from fusion_drawing_parser.tasks.store import TaskStore


def make_store(tmp_path: Path) -> TaskStore:
    return TaskStore(tmp_path / "tasks.db")


def create(store: TaskStore, task_id: str, tenant_id: str = "t1") -> None:
    store.create_task(
        task_id=task_id,
        tenant_id=tenant_id,
        file_path="/data/x.pdf",
        file_name="x.pdf",
        file_type="pdf",
        params={"dpi": 200},
        callback_url=None,
    )


def test_create_and_get(tmp_path):
    store = make_store(tmp_path)
    create(store, "tsk_1")
    task = store.get_task("tsk_1")
    assert task is not None
    assert task.status == states.QUEUED
    assert task.params == {"dpi": 200}
    store.close()


def test_tenant_isolation(tmp_path):
    store = make_store(tmp_path)
    create(store, "tsk_1", tenant_id="t1")
    assert store.get_task("tsk_1", tenant_id="t1") is not None
    assert store.get_task("tsk_1", tenant_id="t2") is None
    store.close()


def test_transition_flow(tmp_path):
    store = make_store(tmp_path)
    create(store, "tsk_1")
    store.transition("tsk_1", states.RENDERING)
    store.transition("tsk_1", states.SLICING)
    task = store.transition("tsk_1", states.FAILED, error=[{"page": 3, "reason": "render oom"}])
    assert task.status == states.FAILED
    assert task.finished_at is not None
    assert task.error == [{"page": 3, "reason": "render oom"}]
    store.close()


def test_checkpoints_roundtrip_and_persistence(tmp_path):
    db = tmp_path / "tasks.db"
    store = TaskStore(db)
    create(store, "tsk_1")
    store.set_checkpoint("tsk_1", "slice", 12, "slc_a", {"slice_path": "slices/tsk_1/p12_s0.png"})
    store.close()

    store2 = TaskStore(db)
    cps = store2.get_checkpoints("tsk_1", "slice")
    assert cps[(12, "slc_a")] == {"slice_path": "slices/tsk_1/p12_s0.png"}
    store2.close()


def test_active_task_ids_and_recovery(tmp_path):
    db = tmp_path / "tasks.db"
    store = TaskStore(db)
    create(store, "tsk_1")
    create(store, "tsk_2")
    for target in (states.RENDERING, states.SLICING, states.OCR, states.ASSEMBLING, states.DONE):
        store.transition("tsk_1", target)
    assert store.active_task_ids() == ["tsk_2"]
    store.close()


def test_delete_task_artifacts(tmp_path):
    store = make_store(tmp_path)
    create(store, "tsk_1")
    store.set_checkpoint("tsk_1", "slice", 1, "k", {})
    store.delete_task_artifacts("tsk_1")
    assert store.get_task("tsk_1") is None
    assert store.get_checkpoints("tsk_1", "slice") == {}
    store.close()
