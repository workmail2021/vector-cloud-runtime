"""Local recycle state. Callers hold the lock for the associated record file."""
import time
from uuid import uuid4

from json_store import JsonStoreError, atomic_write_json, read_json

RETENTION_SECONDS = 30 * 24 * 60 * 60


def state_path(path):
    return f"{path}.recycle"


def load_state(path, now=None):
    now = time.time() if now is None else now
    sidecar = state_path(path)
    state = read_json(sidecar, lambda: {"last_id": 0, "entries": []})
    if (
        not isinstance(state, dict)
        or type(state.get("last_id")) is not int
        or not isinstance(state.get("entries"), list)
    ):
        raise JsonStoreError("Некорректный формат корзины")
    entries = state["entries"]
    if any(
        not isinstance(entry, dict)
        or not isinstance(entry.get("key"), str)
        or type(entry.get("deleted_at")) is not int
        or type(entry.get("expires_at")) is not int
        or not isinstance(entry.get("record"), dict)
        or type(entry["record"].get("id")) is not int
        or not isinstance(entry["record"].get("record_uid"), str)
        for entry in entries
    ):
        raise JsonStoreError("Некорректная запись корзины")
    state["entries"] = [item for item in entries if item["expires_at"] > now]
    if len(entries) != len(state["entries"]):
        atomic_write_json(sidecar, state)
    return state


def reserve_ids(path, records):
    state = load_state(path)
    last_id = max([state["last_id"], *(r["id"] for r in records)])
    if last_id != state["last_id"]:
        state["last_id"] = last_id
        atomic_write_json(state_path(path), state)


def allocate_id(path, records):
    state = load_state(path)
    state["last_id"] = max([state["last_id"], *(r["id"] for r in records)]) + 1
    atomic_write_json(state_path(path), state)
    return state["last_id"]


def remember(path, records, selected, save):
    """Write snapshots before removing records. A partial write leaves the originals visible."""
    if not selected:
        return
    state = load_state(path)
    now = int(time.time())
    legacy = [record for record in selected if not record.get("record_uid")]
    if legacy:
        for record in legacy:
            record["record_uid"] = uuid4().hex
        save(records)
    selected_uids = {r["record_uid"] for r in selected}
    state["last_id"] = max([state["last_id"], *(r["id"] for r in records)])
    state["entries"] = [entry for entry in state["entries"] if entry["record"]["record_uid"] not in selected_uids]
    state["entries"].extend(
        {"key": uuid4().hex, "deleted_at": now, "expires_at": now + RETENTION_SECONDS, "record": record}
        for record in selected
    )
    atomic_write_json(state_path(path), state)


def list_entries(path, records):
    active = {r.get("record_uid") for r in records}
    return [entry for entry in load_state(path)["entries"] if entry["record"]["record_uid"] not in active]


def restore(path, key, records, save, prepare=None):
    entry = next((entry for entry in load_state(path)["entries"] if entry["key"] == key), None)
    if entry is None:
        return None
    restored = dict(entry["record"])
    existing = next((r for r in records if r.get("record_uid") == restored["record_uid"]), None)
    if existing is not None:
        return existing
    if any(r["id"] == restored["id"] for r in records):
        restored["id"] = allocate_id(path, records)
    if prepare:
        prepare(restored)
    save([*records, restored])
    return restored
