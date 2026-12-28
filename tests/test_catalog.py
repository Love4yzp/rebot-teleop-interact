"""Contract v1.6 action invocation + catalog acceptance tests (A70-A76).

All tests run offline with temporary recording directories and mock hardware.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.app import build_app
from backend.storage import ActionLibrary
from tests.test_showroom import (
    ADMIN_TOKEN,
    TRIGGER_TOKEN,
    _make_cfg,
    _make_keyed_action,
    _pose,
)


def _frames(duration: float = 0.12) -> list[dict]:
    return [
        {"t": 0.0, "joint_states": _pose()},
        {"t": duration / 2, "joint_states": _pose(0.05)},
        {"t": duration, "joint_states": _pose()},
    ]


def _write_raw_action(
    actions_dir: Path,
    action_id: str,
    name: str,
    *,
    key: object = None,
    invocation: object = "__missing__",
    duration: float = 0.12,
    created_at: str = "2026-01-01T00:00:00Z",
    frames: list[dict] | None = None,
) -> Path:
    data: dict = {
        "id": action_id,
        "name": name,
        "created_at": created_at,
        "updated_at": created_at,
        "default_play_mode": "once",
        "duration_s": duration,
        "frames": _frames(duration) if frames is None else frames,
    }
    if key is not None:
        data["key"] = key
    if invocation != "__missing__":
        data["invocation"] = invocation
    path = actions_dir / f"{action_id}.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


VALID_INV = {"phrases": ["跳个舞"], "objects": ["机器人"], "start": "好，看我跳。"}


def _library_error(fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        return e
    raise AssertionError("expected library error")


# ---------------------------------------------------------------------------
# A70: catalog auth, shape, sorting, ETag/304
# ---------------------------------------------------------------------------

def test_a70_catalog_auth_shape_and_etag_304(tmp_path: Path):
    """A70: GET /api/catalog trigger/admin access, 401/403, shape, sorted, ETag/304."""
    cfg = _make_cfg(
        tmp_path,
        admin_token=ADMIN_TOKEN,
        trigger_token=TRIGGER_TOKEN,
        require_auth=True,
    )
    app = build_app(cfg)
    lib = ActionLibrary(tmp_path)
    lift = _make_keyed_action(lib, "举", key="lift", duration=0.12)
    dance = _make_keyed_action(lib, "跳舞", key="dance", duration=0.3)
    lib.update(dance.id, invocation=VALID_INV)
    lib.create(frames=_frames(), name="无 key 动作")

    with TestClient(app) as client:
        r = client.get("/api/catalog")
        assert r.status_code == 401 and r.json()["code"] == "UNAUTHORIZED"

        r_trigger = client.get(
            "/api/catalog", headers={"Authorization": f"Bearer {TRIGGER_TOKEN}"}
        )
        assert r_trigger.status_code == 200
        body = r_trigger.json()
        assert set(body.keys()) == {"revision", "actions"}
        assert [a["key"] for a in body["actions"]] == ["dance", "lift"]
        by_key = {a["key"]: a for a in body["actions"]}
        assert set(by_key["dance"].keys()) == {"key", "name", "duration_s", "invocation"}
        assert "id" not in by_key["dance"] and "frames" not in by_key["dance"]
        assert by_key["dance"]["name"] == "跳舞"
        assert by_key["dance"]["duration_s"] == pytest.approx(0.3)
        assert by_key["dance"]["invocation"] == VALID_INV
        assert by_key["lift"]["invocation"] is None

        # Admin token can also read the catalog
        r_admin = client.get(
            "/api/catalog", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}
        )
        assert r_admin.status_code == 200 and r_admin.json() == body

        # Trigger token still cannot use admin routes; POST /api/catalog is not allowed
        r_actions = client.get(
            "/api/actions", headers={"Authorization": f"Bearer {TRIGGER_TOKEN}"}
        )
        assert r_actions.status_code == 403 and r_actions.json()["code"] == "FORBIDDEN"
        r_post = client.post(
            "/api/catalog", headers={"Authorization": f"Bearer {TRIGGER_TOKEN}"}
        )
        assert r_post.status_code == 403 and r_post.json()["code"] == "FORBIDDEN"

        etag = r_trigger.headers["etag"]
        assert etag == f'"{body["revision"]}"'

        r304 = client.get(
            "/api/catalog",
            headers={
                "Authorization": f"Bearer {TRIGGER_TOKEN}",
                "If-None-Match": etag,
            },
        )
        assert r304.status_code == 304 and r304.content == b""

        r304_weak = client.get(
            "/api/catalog",
            headers={
                "Authorization": f"Bearer {TRIGGER_TOKEN}",
                "If-None-Match": f"W/{etag}",
            },
        )
        assert r304_weak.status_code == 304

        r_miss = client.get(
            "/api/catalog",
            headers={
                "Authorization": f"Bearer {TRIGGER_TOKEN}",
                "If-None-Match": '"not-the-revision"',
            },
        )
        assert r_miss.status_code == 200
        assert r_miss.json() == body

    # unused local alias keeps the fixture action existence explicit
    assert lift.id and dance.id


# ---------------------------------------------------------------------------
# A71: invocation PATCH validation, trimming, explicit null vs omitted
# ---------------------------------------------------------------------------

def test_a71_invocation_patch_validation_and_null_semantics(tmp_path: Path):
    """A71: PATCH validation/trimming, explicit null clears, omitted keeps, pre-key allowed."""
    cfg = _make_cfg(tmp_path)
    app = build_app(cfg)
    lib = ActionLibrary(tmp_path)
    a1 = _make_keyed_action(lib, "动作一", key=None)
    a2 = _make_keyed_action(lib, "动作二", key=None)

    with TestClient(app) as client:
        # Invocation may be set before a key; values are trimmed and echoed.
        r = client.patch(
            f"/api/actions/{a1.id}",
            json={
                "invocation": {
                    "phrases": ["  跳个舞  ", "跳舞"],
                    "objects": [" 机器人 "],
                    "start": "  好，看我跳。 ",
                }
            },
        )
        assert r.status_code == 200
        assert r.json()["invocation"] == {
            "phrases": ["跳个舞", "跳舞"],
            "objects": ["机器人"],
            "start": "好，看我跳。",
        }
        assert r.json()["key"] is None
        stored = lib.get(a1.id)
        assert stored.invocation == r.json()["invocation"]

        # Empty, whitespace-only, zero-width-only, or omitted start is allowed (silent trigger)
        for silent_inv in (
            {"phrases": ["静默一"], "objects": [], "start": ""},
            {"phrases": ["静默二"], "objects": [], "start": "   "},
            {"phrases": ["静默三"], "objects": [], "start": "\u200b\ufeff "},
            {"phrases": ["静默四"], "objects": []},
        ):
            r_silent = client.patch(
                f"/api/actions/{a1.id}",
                json={"invocation": silent_inv},
            )
            assert r_silent.status_code == 200, f"{silent_inv!r} -> {r_silent.text}"
            assert r_silent.json()["invocation"] == {
                "phrases": silent_inv["phrases"],
                "objects": [],
                "start": "",
            }
            assert lib.get(a1.id).invocation["start"] == ""

        # Restore a1 invocation before subsequent checks
        r_restore = client.patch(
            f"/api/actions/{a1.id}",
            json={"invocation": {"phrases": ["跳个舞", "跳舞"], "objects": ["机器人"], "start": "好，看我跳。"}},
        )
        assert r_restore.status_code == 200

        invalid_payloads = [
            {"bogus": 1},
            {"invocation": "not-an-object"},
            {"invocation": {"phrases": ["a"], "objects": [], "start": "x", "extra": 1}},
            {"invocation": {"phrases": [], "objects": [], "start": "x"}},
            {"invocation": {"objects": [], "start": "只有开场白"}},  # missing phrases
            {"invocation": {"phrases": [], "objects": [], "start": "只有开场白"}},
            {"invocation": {"phrases": ["p" + str(i) for i in range(11)], "start": "x"}},
            {"invocation": {"phrases": [""], "start": "x"}},
            {"invocation": {"phrases": ["   "], "start": "x"}},
            {"invocation": {"phrases": ["！！"], "objects": [], "start": "x"}},
            {"invocation": {"phrases": ["...，。"], "objects": [], "start": "x"}},
            {"invocation": {"phrases": ["ok"], "objects": ["！！"], "start": "x"}},
            {"invocation": {"phrases": ["ok"], "objects": ["  ...  "], "start": "x"}},
            {"invocation": {"phrases": ["a" * 33], "start": "x"}},
            {"invocation": {"phrases": [123], "start": "x"}},
            {"invocation": {"phrases": ["a\tb"], "start": "x"}},
            {"invocation": {"phrases": ["a\x00b"], "start": "x"}},
            {"invocation": {"phrases": ["ok"], "objects": [f"o{i}" for i in range(21)], "start": "x"}},
            {"invocation": {"phrases": ["ok"], "objects": ["o" * 33], "start": "x"}},
            {"invocation": {"phrases": ["ok"], "objects": "nope", "start": "x"}},
            {"invocation": {"phrases": ["ok"], "objects": [], "start": "s" * 61}},
            {"invocation": {"phrases": ["ok"], "objects": [], "start": 5}},
            {"invocation": {"phrases": ["ok"], "objects": [], "start": None}},
            {"invocation": {"phrases": ["ok"], "objects": [], "start": "a\nb"}},
            {"take_over": "not-a-bool"},
        ]
        for payload in invalid_payloads:
            rb = client.patch(f"/api/actions/{a2.id}", json=payload)
            assert rb.status_code == 422, f"payload={payload!r} got {rb.status_code}"
            body = rb.json()
            assert "code" in body and "message" in body and "detail" not in body
        assert lib.get(a2.id).invocation is None

        # Boundary values are accepted
        boundary_inv = {
            "phrases": [f"phrase-{i:02d}-" + "x" * 22 for i in range(10)],
            "objects": [f"obj-{i:02d}-" + "y" * 25 for i in range(20)],
            "start": "s" * 60,
        }
        assert all(len(p) == 32 for p in boundary_inv["phrases"])
        assert all(len(o) == 32 for o in boundary_inv["objects"])
        r_bound = client.patch(f"/api/actions/{a2.id}", json={"invocation": boundary_inv})
        assert r_bound.status_code == 200
        assert r_bound.json()["invocation"] == boundary_inv

        # Renaming without invocation keeps it
        r_rename = client.patch(f"/api/actions/{a1.id}", json={"name": "新名字"})
        assert r_rename.status_code == 200
        assert r_rename.json()["invocation"]["phrases"] == ["跳个舞", "跳舞"]

        # Explicit null clears; omitted invocation on another field keeps cleared state
        r_clear = client.patch(f"/api/actions/{a1.id}", json={"invocation": None})
        assert r_clear.status_code == 200 and r_clear.json()["invocation"] is None
        assert lib.get(a1.id).invocation is None


# ---------------------------------------------------------------------------
# A72: phrase normalization conflict + concurrency
# ---------------------------------------------------------------------------

def test_a72_phrase_conflict_normalized_and_concurrent(tmp_path: Path):
    """A72: Phrase uniqueness ignores case/space/punctuation; concurrent set only one wins."""
    cfg = _make_cfg(tmp_path)
    app = build_app(cfg)
    lib = ActionLibrary(tmp_path)
    a = lib.create(frames=_frames(), name="原有动作")
    b = lib.create(frames=_frames(), name="另一动作")
    lib.update(a.id, key="dance", invocation={"phrases": ["跳个舞！"], "objects": [], "start": "好"})

    with TestClient(app) as client:
        for dup in (" 跳 个 舞 ", "跳个舞", "跳个舞？"):
            r = client.patch(
                f"/api/actions/{b.id}",
                json={
                    "key": "lift",
                    "invocation": {"phrases": [dup], "objects": [], "start": "看我的"},
                },
            )
            assert r.status_code == 409, dup
            body = r.json()
            assert body["code"] == "PHRASE_CONFLICT"
            assert "原有动作" in body["message"]
            assert "detail" not in body
        assert lib.get(b.id).key is None and lib.get(b.id).invocation is None

        # Same action may update its own invocation
        r_self = client.patch(
            f"/api/actions/{a.id}",
            json={"invocation": {"phrases": ["跳个舞！"], "objects": [], "start": "新开场"}},
        )
        assert r_self.status_code == 200

    # Case-insensitive & punctuation ignored
    c = lib.create(frames=_frames(), name="Hello 动作")
    d = lib.create(frames=_frames(), name="Hello 2")
    lib.update(c.id, invocation={"phrases": ["Hello!"], "objects": [], "start": "hi"})
    exc = _library_error(
        lambda: lib.update(d.id, invocation={"phrases": ["  hELLo "], "objects": [], "start": "hi"})
    )
    assert getattr(exc, "status_code", None) == 409
    assert getattr(exc, "code", None) == "PHRASE_CONFLICT"

    # Concurrent identical phrase assignment: exactly one succeeds
    actors = [lib.create(frames=_frames(), name=f"并发{i}") for i in range(6)]
    barrier = threading.Barrier(len(actors))
    outcomes: list[str] = []
    out_lock = threading.Lock()

    def worker(action_id: str):
        barrier.wait()
        try:
            lib.update(
                action_id,
                invocation={"phrases": ["并发口令"], "objects": [], "start": "开始"},
            )
            res = "ok"
        except Exception as e:  # noqa: BLE001
            res = getattr(e, "code", type(e).__name__)
        with out_lock:
            outcomes.append(res)

    threads = [threading.Thread(target=worker, args=(x.id,)) for x in actors]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert outcomes.count("ok") == 1
    assert outcomes.count("PHRASE_CONFLICT") == len(actors) - 1


# ---------------------------------------------------------------------------
# A73: take_over semantics and failure injection
# ---------------------------------------------------------------------------

def test_a73_take_over_moves_key_invocation_and_never_duplicates(tmp_path: Path, caplog):
    """A73: take_over moves key/phrases, always clears old phrases, restores on failure."""
    lib = ActionLibrary(tmp_path)
    old = lib.create(frames=_frames(), name="旧动作")
    new = lib.create(frames=_frames(), name="新动作")
    lib.update(
        old.id,
        key="dance",
        invocation={"phrases": ["跳个舞"], "objects": ["机器人"], "start": "好，看我跳。"},
    )

    # Without take_over -> 409, nothing moved
    exc = _library_error(lambda: lib.update(new.id, key="dance"))
    assert getattr(exc, "status_code", None) == 409
    assert getattr(exc, "code", None) == "KEY_CONFLICT"

    # take_over without invocation moves invocation and clears the old action
    moved = lib.update(new.id, key="dance", take_over=True)
    assert moved.key == "dance"
    assert moved.invocation == {
        "phrases": ["跳个舞"],
        "objects": ["机器人"],
        "start": "好，看我跳。",
    }
    reloaded = ActionLibrary(tmp_path)
    old_after = reloaded.get(old.id)
    new_after = reloaded.get(new.id)
    assert old_after.key is None and old_after.invocation is None
    assert new_after.key == "dance" and new_after.invocation == moved.invocation
    assert [a.id for a in reloaded.list() if a.key == "dance"] == [new.id]

    # Explicit invocation on take_over is used and the old action is cleared too
    keep_old = reloaded.create(frames=_frames(), name="旧口令动作")
    take_new = reloaded.create(frames=_frames(), name="带新口令接管")
    reloaded.update(
        keep_old.id,
        key="lift",
        invocation={"phrases": ["举起来"], "objects": [], "start": "看我的。"},
    )
    explicit = {"phrases": ["新口令"], "objects": ["机器人"], "start": "新开场"}
    result = reloaded.update(take_new.id, key="lift", invocation=explicit, take_over=True)
    assert result.key == "lift" and result.invocation == explicit
    holder_after = reloaded.get(keep_old.id)
    assert holder_after.key is None and holder_after.invocation is None
    assert [a.id for a in reloaded.list() if a.key == "lift"] == [take_new.id]

    # take_over without invocation keeps the new action's own invocation when old has none
    bare_old = reloaded.create(frames=_frames(), name="无口令旧动作")
    own_new = reloaded.create(frames=_frames(), name="自有口令新动作")
    reloaded.update(bare_old.id, key="bow")
    reloaded.update(
        own_new.id,
        invocation={"phrases": ["鞠个躬"], "objects": [], "start": "好"},
    )
    taken_bare = reloaded.update(own_new.id, key="bow", take_over=True)
    assert taken_bare.key == "bow"
    assert taken_bare.invocation == {"phrases": ["鞠个躬"], "objects": [], "start": "好"}
    assert reloaded.get(bare_old.id).key is None
    assert reloaded.get(bare_old.id).invocation is None

    # Failure injection: target write fails after old holder was cleared -> restore old
    fail_old = reloaded.create(frames=_frames(), name="失败旧")
    fail_new = reloaded.create(frames=_frames(), name="失败新")
    fail_old_inv = {"phrases": ["挥挥手"], "objects": [], "start": "你好"}
    reloaded.update(fail_old.id, key="wave", invocation=fail_old_inv)
    target_path = reloaded._path(fail_new.id)
    orig_write = reloaded._atomic_write

    def failing_write(path: Path, payload: dict) -> None:
        if path == target_path:
            raise OSError("injected target write failure")
        orig_write(path, payload)

    reloaded._atomic_write = failing_write  # type: ignore[method-assign]
    with pytest.raises(OSError):
        reloaded.update(
            fail_new.id,
            key="wave",
            invocation={"phrases": ["新挥挥手"], "objects": [], "start": "嗨"},
            take_over=True,
        )
    reloaded._atomic_write = orig_write  # type: ignore[method-assign]

    disk = ActionLibrary(tmp_path)
    holders = [a.id for a in disk.list() if a.key == "wave"]
    assert holders == [fail_old.id]  # restored: exactly the original holder
    disk_old = disk.get(fail_old.id)
    disk_new = disk.get(fail_new.id)
    assert disk_old.key == "wave" and disk_old.invocation == fail_old_inv
    assert disk_new.key is None and disk_new.invocation is None
    assert [a["key"] for a in reloaded.catalog()["actions"] if a["key"] == "wave"] == ["wave"]

    # Failure on the first holder write leaves the old holder intact
    ok_old = disk.create(frames=_frames(), name="首写旧")
    ok_new = disk.create(frames=_frames(), name="首写新")
    disk.update(ok_old.id, key="hop")
    old_path = disk._path(ok_old.id)
    orig_write2 = disk._atomic_write

    def failing_first(path: Path, payload: dict) -> None:
        if path == old_path:
            raise OSError("injected holder write failure")
        orig_write2(path, payload)

    disk._atomic_write = failing_first  # type: ignore[method-assign]
    with pytest.raises(OSError):
        disk.update(ok_new.id, key="hop", take_over=True)
    disk._atomic_write = orig_write2  # type: ignore[method-assign]
    disk2 = ActionLibrary(tmp_path)
    holders2 = [a.id for a in disk2.list() if a.key == "hop"]
    assert holders2 == [ok_old.id]

    # Restore also failing: key may be left unheld, never duplicated, error logged
    log_old = disk.create(frames=_frames(), name="恢复失败旧")
    log_new = disk.create(frames=_frames(), name="恢复失败新")
    disk.update(
        log_old.id,
        key="jump",
        invocation={"phrases": ["跳一下"], "objects": [], "start": "跳"},
    )
    orig_write3 = disk._atomic_write
    calls = {"n": 0}

    def fail_after_first(path: Path, payload: dict) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            orig_write3(path, payload)
            return
        raise OSError("injected write failure including restore")

    disk._atomic_write = fail_after_first  # type: ignore[method-assign]
    with caplog.at_level("ERROR"):
        with pytest.raises(OSError):
            disk.update(log_new.id, key="jump", take_over=True)
    disk._atomic_write = orig_write3  # type: ignore[method-assign]
    disk3 = ActionLibrary(tmp_path)
    holders3 = [a.id for a in disk3.list() if a.key == "jump"]
    assert len(holders3) <= 1
    assert holders3 == []
    assert any("Failed to restore action" in rec.getMessage() for rec in caplog.records)


def test_a76_take_over_with_same_key_and_same_phrases_via_patch(tmp_path: Path):
    """A76: Re-record PATCH take_over reuses same key/phrases; third-party conflict untouched."""
    cfg = _make_cfg(tmp_path)
    app = build_app(cfg)
    lib = ActionLibrary(tmp_path)
    old = _make_keyed_action(lib, "旧舞蹈", key="dance")
    new = _make_keyed_action(lib, "新舞蹈", key=None)
    lib.update(
        old.id,
        invocation={"phrases": ["跳个舞"], "objects": [], "start": "好，看我跳。"},
    )

    with TestClient(app) as client:
        r = client.patch(
            f"/api/actions/{new.id}",
            json={
                "key": "dance",
                "invocation": {
                    "phrases": ["跳个舞", "跳舞"],
                    "objects": ["机器人"],
                    "start": "看我的",
                },
                "take_over": True,
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["key"] == "dance"
        assert r.json()["invocation"] == {
            "phrases": ["跳个舞", "跳舞"],
            "objects": ["机器人"],
            "start": "看我的",
        }
        old_after = lib.get(old.id)
        assert old_after.key is None and old_after.invocation is None
        catalog = client.get("/api/catalog").json()
        assert [a["key"] for a in catalog["actions"]] == ["dance"]
        assert catalog["actions"][0]["invocation"]["phrases"] == ["跳个舞", "跳舞"]

        # Conflict with a third action still 409 and neither file is modified
        holder = _make_keyed_action(lib, "旧动作", key="lift")
        target = _make_keyed_action(lib, "新动作", key=None)
        third = _make_keyed_action(lib, "第三动作", key="other")
        lib.update(
            holder.id,
            invocation={"phrases": ["抬起来"], "objects": [], "start": "旧开场"},
        )
        lib.update(
            third.id,
            invocation={"phrases": ["举起来"], "objects": [], "start": "第三开场"},
        )
        holder_path = lib._path(holder.id)
        target_path = lib._path(target.id)
        holder_bytes = holder_path.read_bytes()
        target_bytes = target_path.read_bytes()

        r_conflict = client.patch(
            f"/api/actions/{target.id}",
            json={
                "key": "lift",
                "invocation": {
                    "phrases": ["抬起来", "举起来"],
                    "objects": [],
                    "start": "新开场",
                },
                "take_over": True,
            },
        )
        assert r_conflict.status_code == 409
        body = r_conflict.json()
        assert body["code"] == "PHRASE_CONFLICT"
        assert "第三动作" in body["message"]
        assert "旧动作" not in body["message"]
        assert holder_path.read_bytes() == holder_bytes
        assert target_path.read_bytes() == target_bytes
        assert lib.get(holder.id).key == "lift"
        assert lib.get(holder.id).invocation["phrases"] == ["抬起来"]
        assert lib.get(target.id).key is None and lib.get(target.id).invocation is None


# ---------------------------------------------------------------------------
# A74: catalog cache avoids reparsing; external add/delete/update; revision rules
# ---------------------------------------------------------------------------

def test_a74_catalog_cache_reparse_and_revision_rules(tmp_path: Path):
    """A74: Unchanged files are not reparsed; external changes refresh; revision rules."""
    cfg = _make_cfg(tmp_path)
    app = build_app(cfg)
    lib = ActionLibrary(tmp_path)
    actions_dir = tmp_path / "actions"

    p1 = _write_raw_action(actions_dir, "a1", "A", key="dance")
    p2 = _write_raw_action(actions_dir, "a2", "B", key="lift", invocation=VALID_INV)

    reads: list[str] = []
    orig_read = lib._read

    def counting_read(path: Path):
        reads.append(path.name)
        return orig_read(path)

    lib._read = counting_read  # type: ignore[method-assign]

    c1 = lib.catalog()
    assert sorted(reads) == ["a1.json", "a2.json"]
    c2 = lib.catalog()
    c3 = lib.catalog()
    assert len(reads) == 2  # unchanged requests reparse nothing
    assert c1 == c2 == c3
    rev1 = c1["revision"]

    # External modification (like an importer writing a file) refreshes only that file
    _write_raw_action(actions_dir, "a1", "A-renamed", key="dance", duration=0.2)
    st = p1.stat()
    os.utime(p1, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    c4 = lib.catalog()
    assert reads.count("a1.json") == 2
    assert reads.count("a2.json") == 1
    assert c4["revision"] != rev1
    by_key = {a["key"]: a for a in c4["actions"]}
    assert by_key["dance"]["name"] == "A-renamed"
    rev2 = c4["revision"]

    # External add
    p3 = _write_raw_action(actions_dir, "a3", "C", key="wave", invocation=VALID_INV)
    c5 = lib.catalog()
    assert reads.count("a3.json") == 1
    assert [a["key"] for a in c5["actions"]] == ["dance", "lift", "wave"]
    rev3 = c5["revision"]
    assert rev3 != rev2

    # External delete
    p2.unlink()
    p3.unlink()
    c6 = lib.catalog()
    assert [a["key"] for a in c6["actions"]] == ["dance"]
    rev4 = c6["revision"]
    assert rev4 != rev3

    # Restart keeps the same revision; pure reads keep it stable
    restarted = ActionLibrary(tmp_path)
    assert restarted.catalog()["revision"] == rev4
    assert restarted.catalog()["revision"] == rev4

    with TestClient(app) as client:
        r0 = client.get("/api/catalog")
        assert r0.status_code == 200
        rev = r0.json()["revision"]
        assert rev == rev4

        def assert_rev_changes() -> str:
            nonlocal rev
            r = client.get("/api/catalog")
            assert r.status_code == 200
            new_rev = r.json()["revision"]
            assert new_rev != rev
            rev = new_rev
            return new_rev

        # Rename keyed action
        assert client.patch(f"/api/actions/a1", json={"name": "D"}).status_code == 200
        assert_rev_changes()
        # Change key
        assert client.patch(f"/api/actions/a1", json={"key": "dance2"}).status_code == 200
        assert_rev_changes()
        # Change invocation
        assert client.patch(f"/api/actions/a1", json={"invocation": VALID_INV}).status_code == 200
        assert_rev_changes()
        # Delete action
        assert client.delete("/api/actions/a1").status_code == 200
        assert_rev_changes()
        assert client.get("/api/catalog").json()["actions"] == []

    # Suppress unused warnings
    assert p3 is not None and c1 is not None


# ---------------------------------------------------------------------------
# A75: legacy files and corrupted invocation read as null
# ---------------------------------------------------------------------------

def test_a75_legacy_and_corrupted_invocation_read_as_null(tmp_path: Path, caplog):
    """A75: Old files without invocation and damaged invocation load as null and remain usable."""
    cfg = _make_cfg(tmp_path)
    app = build_app(cfg)
    lib = ActionLibrary(tmp_path)
    actions_dir = tmp_path / "actions"
    _write_raw_action(actions_dir, "legacy1", "老动作", key="legacy")
    _write_raw_action(actions_dir, "bad1", "坏字段1", key="bad1", invocation="oops")
    _write_raw_action(actions_dir, "bad2", "坏字段2", key="bad2", invocation={"phrases": []})
    _write_raw_action(
        actions_dir,
        "bad3",
        "坏字段3",
        key="bad3",
        invocation={"phrases": ["x"], "objects": [], "start": "y", "extra": 1},
    )

    with caplog.at_level("WARNING"):
        loaded = lib.get("legacy1")
        assert loaded.invocation is None
        assert loaded.key == "legacy"
        assert len(loaded.frames) == 3
        for bad_id in ("bad1", "bad2", "bad3"):
            act = lib.get(bad_id)
            assert act.invocation is None
            assert act.key == bad_id
            assert len(act.frames) == 3
    assert sum("Invalid invocation" in rec.getMessage() for rec in caplog.records) >= 3

    with TestClient(app) as client:
        r_actions = client.get("/api/actions")
        assert r_actions.status_code == 200
        metas = {m["id"]: m for m in r_actions.json()}
        assert set(metas) == {"legacy1", "bad1", "bad2", "bad3"}
        assert all(m["invocation"] is None for m in metas.values())

        r_catalog = client.get("/api/catalog")
        assert r_catalog.status_code == 200
        catalog = {a["key"]: a for a in r_catalog.json()["actions"]}
        assert set(catalog) == {"legacy", "bad1", "bad2", "bad3"}
        assert catalog["legacy"]["invocation"] is None
        assert catalog["bad1"]["invocation"] is None

    # find_by_key still resolves the legacy action for trigger playback
    found = lib.find_by_key("legacy")
    assert found is not None and found.id == "legacy1" and found.invocation is None


# ---------------------------------------------------------------------------
# A77: Unicode validation, zero-width stripping, and tmp cleanup
# ---------------------------------------------------------------------------

def test_a77_unicode_validation_and_tmp_cleanup(tmp_path: Path):
    """A77: Strip ZW chars, reject other C categories/2028/2029/lone surrogates, clean tmp."""
    app = build_app(_make_cfg(tmp_path))
    lib = ActionLibrary(tmp_path)
    action = _make_keyed_action(lib, "Unicode 动作", key="uni")
    actions_dir = tmp_path / "actions"

    with TestClient(app, raise_server_exceptions=False) as client:
        r_ok = client.patch(
            f"/api/actions/{action.id}",
            json={
                "invocation": {
                    "phrases": ["跳\u200b舞"],
                    "objects": ["机器\u200c人", "小\u200d车"],
                    "start": "好\ufeff的",
                }
            },
        )
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.json()["invocation"] == {
            "phrases": ["跳舞"],
            "objects": ["机器人", "小车"],
            "start": "好的",
        }

        bad_cases = [
            ({"phrases": ["a\u2028b"], "objects": [], "start": "x"}, "phrases"),
            ({"phrases": ["a\u2029b"], "objects": [], "start": "x"}, "phrases"),
            ({"phrases": ["a\u200eb"], "objects": [], "start": "x"}, "phrases"),
            ({"phrases": ["a\ue000b"], "objects": [], "start": "x"}, "phrases"),
            ({"phrases": ["a\u0085b"], "objects": [], "start": "x"}, "phrases"),
            ({"phrases": ["a\ud800b"], "objects": [], "start": "x"}, "phrases"),
            ({"phrases": ["ok"], "objects": ["a\ud800b"], "start": "x"}, "objects"),
            ({"phrases": ["ok"], "objects": [], "start": "a\u2028b"}, "start"),
            ({"phrases": ["\u200b"], "objects": [], "start": "x"}, "phrases"),
        ]
        for inv, expected_field in bad_cases:
            raw = json.dumps({"invocation": inv}, ensure_ascii=True)
            r = client.patch(
                f"/api/actions/{action.id}",
                content=raw,
                headers={"Content-Type": "application/json"},
            )
            assert r.status_code == 422, f"{inv!r} got {r.status_code}: {r.text}"
            body = r.json()
            assert body["code"] == "INVALID_INVOCATION"
            assert expected_field in body["message"]
            assert "detail" not in body
            assert not list(actions_dir.glob("*.tmp"))
        assert lib.get(action.id).invocation["start"] == "好的"
        assert not list(actions_dir.glob("*.tmp"))

    # Direct write failures must clean up the temp file they created.
    target = actions_dir / "atomic-test.json"
    tmp = target.with_suffix(".json.tmp")
    with pytest.raises(TypeError):
        lib._atomic_write(target, {"bad": object()})
    assert not tmp.exists() and not target.exists()

    lib._atomic_write(target, {"ok": 1})
    original = target.read_bytes()
    with patch.object(Path, "replace", side_effect=OSError("injected replace failure")):
        with pytest.raises(OSError):
            lib._atomic_write(target, {"ok": 2})
    assert not tmp.exists()
    assert target.read_bytes() == original


# ---------------------------------------------------------------------------
# A78: manual files: invalid key, empty frames, duplicate key winner + warnings
# ---------------------------------------------------------------------------

def test_a78_manual_files_catalog_rules_and_warning_dedup(tmp_path: Path, caplog):
    """A78: Bad keys become None, empty frames excluded, duplicate key picks find_by_key winner."""
    lib = ActionLibrary(tmp_path)
    actions_dir = tmp_path / "actions"
    bad_key_path = _write_raw_action(
        actions_dir, "badkey", "坏 key", key="Bad Key", invocation=VALID_INV
    )
    empty_path = _write_raw_action(actions_dir, "empty", "空帧", key="empty", frames=[])
    early_path = _write_raw_action(
        actions_dir,
        "dupB",
        "较早重复",
        key="dup",
        created_at="2026-01-01T00:00:00Z",
    )
    late_path = _write_raw_action(
        actions_dir,
        "dupA",
        "较晚重复",
        key="dup",
        created_at="2026-01-02T00:00:00Z",
    )
    original_bytes = {p: p.read_bytes() for p in (bad_key_path, empty_path, early_path, late_path)}

    winner = lib.find_by_key("dup")
    assert winner is not None and winner.id == "dupB" and winner.name == "较早重复"
    assert lib.get("badkey").key is None
    assert lib.get("badkey").invocation == VALID_INV

    caplog.clear()
    with caplog.at_level("WARNING"):
        c1 = lib.catalog()
        c2 = lib.catalog()
        c3 = lib.catalog()

    assert c1 == c2 == c3
    assert [a["key"] for a in c1["actions"]] == ["dup"]
    assert c1["actions"][0]["name"] == winner.name
    invalid_warnings = [
        rec for rec in caplog.records if "Invalid action key" in rec.getMessage()
    ]
    dup_warnings = [
        rec for rec in caplog.records if "Duplicate action key 'dup'" in rec.getMessage()
    ]
    assert len(invalid_warnings) == 1
    assert len(dup_warnings) == 1
    assert "dupB.json" in dup_warnings[0].getMessage()
    assert "dupA.json" in dup_warnings[0].getMessage()
    for path, data in original_bytes.items():
        assert path.read_bytes() == data


# ---------------------------------------------------------------------------
# A79: duplicate phrases/objects within one action are deduplicated
# ---------------------------------------------------------------------------

def test_a79_duplicate_phrases_and_objects_deduped(tmp_path: Path):
    """A79: Normalized duplicate phrases/objects keep the first occurrence."""
    app = build_app(_make_cfg(tmp_path))
    lib = ActionLibrary(tmp_path)
    action = _make_keyed_action(lib, "去重动作")

    with TestClient(app) as client:
        r = client.patch(
            f"/api/actions/{action.id}",
            json={
                "invocation": {
                    "phrases": ["跳个舞", "跳 个 舞！", "跳舞", "跳舞！", "Hello", "hELLo"],
                    "objects": ["机器人", "机器 人", "小车", "小 车"],
                    "start": "开场",
                }
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["invocation"] == {
            "phrases": ["跳个舞", "跳舞", "Hello"],
            "objects": ["机器人", "小车"],
            "start": "开场",
        }
        assert lib.get(action.id).invocation["phrases"] == ["跳个舞", "跳舞", "Hello"]


# ---------------------------------------------------------------------------
# A80: 422 messages carry concrete field reasons without secrets/stacks
# ---------------------------------------------------------------------------

def test_a80_validation_errors_include_field_reasons(tmp_path: Path):
    """A80: 422 keeps code/shape while message names the field and rule."""
    cfg = _make_cfg(
        tmp_path,
        admin_token=ADMIN_TOKEN,
        trigger_token=TRIGGER_TOKEN,
        require_auth=True,
    )
    app = build_app(cfg)
    lib = ActionLibrary(tmp_path)
    action = _make_keyed_action(lib, "校验动作")
    headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

    with TestClient(app) as client:
        cases = [
            (
                {"invocation": {"phrases": ["ok"], "objects": [], "start": "s" * 61}},
                "INVALID_INVOCATION",
                ["开场白（start）", "60"],
            ),
            (
                {"invocation": {"objects": [], "start": "只有开场白"}},
                "INVALID_INVOCATION",
                ["口令（phrases）", "至少填 1 条"],
            ),
            (
                {"invocation": {"phrases": [], "objects": [], "start": "只有开场白"}},
                "INVALID_INVOCATION",
                ["口令（phrases）", "至少填 1 条"],
            ),
            (
                {
                    "invocation": {
                        "phrases": [f"p{i}" for i in range(11)],
                        "objects": [],
                        "start": "x",
                    }
                },
                "INVALID_INVOCATION",
                ["口令（phrases）", "1-10"],
            ),
            (
                {
                    "invocation": {
                        "phrases": ["ok"],
                        "objects": [f"o{i}" for i in range(21)],
                        "start": "x",
                    }
                },
                "INVALID_INVOCATION",
                ["对象词（objects）", "0-20"],
            ),
            (
                {"invocation": {"phrases": ["！！"], "objects": [], "start": "x"}},
                "INVALID_INVOCATION",
                ["口令（phrases[0]）"],
            ),
            (
                {"invocation": {"phrases": ["ok"], "objects": [], "start": 123}},
                "INVALID_INVOCATION",
                ["开场白（start）"],
            ),
            ({"bogus": 1}, "INVALID_REQUEST", ["bogus"]),
        ]
        for payload, expected_code, fragments in cases:
            r = client.patch(f"/api/actions/{action.id}", json=payload, headers=headers)
            assert r.status_code == 422, f"{payload!r} -> {r.status_code} {r.text}"
            body = r.json()
            assert set(body.keys()) == {"code", "message"}
            assert body["code"] == expected_code
            assert not body["message"].startswith("invocation."), body["message"]
            for fragment in fragments:
                assert fragment in body["message"], body["message"]
            assert ADMIN_TOKEN not in body["message"]
            assert "Traceback" not in body["message"]
            assert "File " not in body["message"]

    exc = _library_error(
        lambda: lib.update(
            action.id,
            invocation={"phrases": ["ok"], "objects": [], "start": "s" * 61},
        )
    )
    assert getattr(exc, "code", None) == "INVALID_INVOCATION"
    assert "开场白（start）" in str(exc) and "60" in str(exc)


# ---------------------------------------------------------------------------
# A81: take_over clears invocation on every duplicate holder
# ---------------------------------------------------------------------------

def test_a81_take_over_clears_all_holder_invocations(tmp_path: Path):
    """A81: Duplicate external key holders all lose key/invocation on take_over."""
    lib = ActionLibrary(tmp_path)
    actions_dir = tmp_path / "actions"
    _write_raw_action(
        actions_dir,
        "h1",
        "持有者一",
        key="dup",
        created_at="2026-01-01T00:00:00Z",
        invocation={"phrases": ["口令一"], "objects": [], "start": "一"},
    )
    _write_raw_action(
        actions_dir,
        "h2",
        "持有者二",
        key="dup",
        created_at="2026-01-02T00:00:00Z",
        invocation={"phrases": ["口令二"], "objects": [], "start": "二"},
    )
    target = lib.create(frames=_frames(), name="接管目标")

    updated = lib.update(
        target.id,
        key="dup",
        invocation={"phrases": ["新口令"], "objects": [], "start": "新开场"},
        take_over=True,
    )
    assert updated.key == "dup"
    disk = ActionLibrary(tmp_path)
    assert disk.get("h1").key is None and disk.get("h1").invocation is None
    assert disk.get("h2").key is None and disk.get("h2").invocation is None
    assert [a.id for a in disk.list() if a.key == "dup"] == [target.id]
