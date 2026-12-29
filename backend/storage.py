"""Action library and persisted settings: file-backed with atomic writes.

Layout:
    recordings/
        actions/
            <id>.json    # one file per action, name lives inside JSON
        settings.json    # persisted exhibition settings (e.g. boot auto-play)
        slot_*.json      # legacy 5-slot files (preserved, optionally imported)
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from pydantic import ValidationError

from .models import (
    ACTION_KEY_RE,
    Action,
    ActionMeta,
    Invocation,
    PlayMode,
    SettingsState,
    format_validation_error,
    normalize_phrase_text,
)

log = logging.getLogger(__name__)

DEFAULT_SEED_DIR = Path(__file__).resolve().parent / "seed_actions"
SEEDED_SENTINEL_NAME = ".seeded_defaults"
_UNSET = object()


@dataclass(frozen=True)
class _CatalogRecord:
    key: str | None
    entry: dict | None
    created_at: str


class ActionLibraryError(Exception):
    """Base for validation/conflict errors surfaced to the HTTP layer."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class ActionKeyError(ActionLibraryError):
    """Raised when an action key has an invalid format or conflicts with another action."""


normalize_phrase = normalize_phrase_text


def validate_invocation(raw: object) -> dict | None:
    if raw is None:
        return None
    try:
        return Invocation.model_validate(raw).model_dump()
    except ValidationError as e:
        raise ActionLibraryError(
            422, "INVALID_INVOCATION", format_validation_error(e.errors())
        ) from e


def validate_action_key(key: str | None) -> str | None:
    if key is None:
        return None
    if not isinstance(key, str) or not ACTION_KEY_RE.fullmatch(key):
        raise ActionKeyError(
            422,
            "INVALID_KEY",
            "动作 key 格式必须匹配 ^[a-z][a-z0-9_-]{0,31}$",
        )
    return key


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class ActionLibrary:
    """Thread-safe action library + settings store, file-backed, atomic writes."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.actions_dir = self.root / "actions"
        self.actions_dir.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.root / "settings.json"
        self._lock = threading.RLock()
        # path -> ((mtime_ns, size), catalog record)
        self._catalog_cache: dict[Path, tuple[tuple[int, int], _CatalogRecord]] = {}
        self._catalog_warned: set[str] = set()

    # ------------------------------------------------------------------
    # Disk I/O
    # ------------------------------------------------------------------
    def _path(self, action_id: str) -> Path:
        return self.actions_dir / f"{action_id}.json"

    def _atomic_write_file(self, path: Path, tmp: Path, payload: dict) -> None:
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            tmp.replace(path)
        except BaseException:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
            except OSError as unlink_err:
                log.warning("Failed to remove temp file %s: %s", tmp, unlink_err)
            raise

    def _atomic_write(self, path: Path, payload: dict) -> None:
        self._atomic_write_file(path, path.with_suffix(".json.tmp"), payload)

    def _write_seeded_sentinel(self, reason: str, action_ids: list[str]) -> None:
        sentinel = self.root / SEEDED_SENTINEL_NAME
        tmp = sentinel.with_name(f"{sentinel.name}.tmp")
        self._atomic_write_file(
            sentinel,
            tmp,
            {"reason": reason, "seeded_at": _now_iso(), "action_ids": action_ids},
        )

    def _read(self, path: Path) -> Action:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        raw_key = data.get("key")
        key: str | None = None
        if raw_key is None:
            key = None
        elif isinstance(raw_key, str) and ACTION_KEY_RE.fullmatch(raw_key):
            key = raw_key
        else:
            log.warning(
                "Invalid action key %r in %s, treating as no key", raw_key, path
            )
        invocation: dict | None = None
        raw_invocation = data.get("invocation")
        if raw_invocation is not None:
            try:
                invocation = Invocation.model_validate(raw_invocation).model_dump()
            except Exception as e:  # noqa: BLE001
                reason = (
                    format_validation_error(e.errors())
                    if isinstance(e, ValidationError)
                    else type(e).__name__
                )
                log.warning(
                    "Invalid invocation in %s, treating as null: %s", path, reason
                )
                invocation = None
        return Action(
            id=data["id"],
            name=data.get("name", data["id"]),
            created_at=data.get("created_at", _now_iso()),
            updated_at=data.get("updated_at", data.get("created_at", _now_iso())),
            default_play_mode=data.get("default_play_mode", "once"),
            duration_s=float(data.get("duration_s", 0.0)),
            frames=data.get("frames", []),
            key=key,
            invocation=invocation,
        )

    def _catalog_entry(self, action: Action) -> dict | None:
        if (
            not action.key
            or not ACTION_KEY_RE.fullmatch(action.key)
            or not action.frames
        ):
            return None
        inv = action.invocation
        invocation = None
        if isinstance(inv, dict):
            invocation = {
                "phrases": list(inv.get("phrases", [])),
                "objects": list(inv.get("objects", [])),
                "start": inv.get("start", ""),
            }
        return {
            "key": action.key,
            "name": action.name,
            "duration_s": action.duration_s,
            "invocation": invocation,
        }

    def _catalog_record(self, action: Action) -> _CatalogRecord:
        key = (
            action.key
            if isinstance(action.key, str) and ACTION_KEY_RE.fullmatch(action.key)
            else None
        )
        entry = self._catalog_entry(action) if key else None
        return _CatalogRecord(key=key, entry=entry, created_at=action.created_at)

    def _refresh_catalog_cache(self, path: Path, action: Action) -> None:
        try:
            st = path.stat()
        except OSError:
            self._catalog_cache.pop(path, None)
            return
        self._catalog_cache[path] = (
            (st.st_mtime_ns, st.st_size),
            self._catalog_record(action),
        )

    def catalog(self) -> dict:
        """Return catalog payload for contract §10.2, parsing only changed files."""
        with self._lock:
            candidates: dict[str, list[tuple[str, str, _CatalogRecord]]] = {}
            seen: set[Path] = set()
            for path in sorted(self.actions_dir.glob("*.json")):
                if path.name.endswith(".json.tmp"):
                    continue
                seen.add(path)
                try:
                    st = path.stat()
                except FileNotFoundError:
                    self._catalog_cache.pop(path, None)
                    continue
                sig = (st.st_mtime_ns, st.st_size)
                cached = self._catalog_cache.get(path)
                if cached is not None and cached[0] == sig:
                    record = cached[1]
                else:
                    try:
                        record = self._catalog_record(self._read(path))
                    except Exception as e:  # noqa: BLE001
                        log.warning("Failed to load %s: %s", path, e)
                        record = _CatalogRecord(key=None, entry=None, created_at="")
                    self._catalog_cache[path] = (sig, record)
                if record.key is not None:
                    candidates.setdefault(record.key, []).append(
                        (record.created_at, path.name, record)
                    )
            for path in list(self._catalog_cache):
                if path not in seen:
                    self._catalog_cache.pop(path, None)

            warnings_now: set[str] = set()
            actions: list[dict] = []
            for key in sorted(candidates):
                group = sorted(candidates[key], key=lambda item: (item[0], item[1]))
                _winner_created, winner_name, winner_record = group[0]
                if len(group) > 1:
                    losers = ", ".join(item[1] for item in group[1:])
                    message = (
                        f"Duplicate action key '{key}': using {winner_name} "
                        f"(find_by_key order), ignoring {losers}"
                    )
                    warnings_now.add(message)
                    if message not in self._catalog_warned:
                        log.warning(message)
                if winner_record.entry is not None:
                    actions.append(winner_record.entry)
            self._catalog_warned = warnings_now
            digest = hashlib.sha256(
                json.dumps(
                    actions,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            return {"revision": digest, "actions": actions}

    def _validate_no_phrase_conflict(
        self,
        action_id: str,
        invocation: dict | None,
        ignore_ids: set[str] | None = None,
    ) -> None:
        if not invocation:
            return
        ignore = set(ignore_ids or ())
        own: dict[str, str] = {}
        for phrase in invocation.get("phrases", []):
            own.setdefault(normalize_phrase(phrase), phrase)
        if not own:
            return
        for other in self.list():
            if other.id == action_id or other.id in ignore:
                continue
            other_inv = other.invocation or {}
            for phrase in other_inv.get("phrases", []):
                norm = normalize_phrase(phrase)
                if norm in own:
                    raise ActionLibraryError(
                        409,
                        "PHRASE_CONFLICT",
                        f"口令「{own[norm]}」已被「{other.name}」使用",
                    )

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------
    def list(self) -> list[Action]:
        with self._lock:
            actions: list[Action] = []
            for path in sorted(self.actions_dir.glob("*.json")):
                if path.name.endswith(".json.tmp"):
                    continue
                try:
                    actions.append(self._read(path))
                except Exception as e:  # noqa: BLE001
                    log.warning("Failed to load %s: %s", path, e)
            actions.sort(key=lambda a: a.created_at)
            return actions

    def get(self, action_id: str) -> Action:
        with self._lock:
            return self._read(self._path(action_id))

    def exists(self, action_id: str) -> bool:
        return self._path(action_id).exists()

    def find_by_id_or_name(self, ref: str) -> Action | None:
        with self._lock:
            if self.exists(ref):
                return self.get(ref)
            for action in self.list():
                if action.name == ref:
                    return action
            return None

    def find_by_key(self, key: str) -> Action | None:
        """Look up an action strictly by its unique key (never name or uuid)."""
        if not key:
            return None
        with self._lock:
            for action in self.list():
                if action.key == key:
                    return action
            return None

    def create(
        self,
        frames: list[dict],
        name: str | None = None,
        default_play_mode: PlayMode = "once",
    ) -> Action:
        with self._lock:
            action_id = uuid.uuid4().hex
            now = _now_iso()
            duration = float(frames[-1]["t"]) if frames else 0.0
            action = Action(
                id=action_id,
                name=name or f"Action {len(self.list()) + 1}",
                created_at=now,
                updated_at=now,
                default_play_mode=default_play_mode,
                duration_s=duration,
                frames=frames,
            )
            path = self._path(action_id)
            self._atomic_write(path, action.full_dict())
            self._refresh_catalog_cache(path, action)
            log.info(
                "Created action %s (%s, %d frames, %.2fs)",
                action.id, action.name, len(frames), duration,
            )
            return action

    def update(
        self,
        action_id: str,
        name: str | None = None,
        default_play_mode: PlayMode | None = None,
        key: str | None | object = _UNSET,
        invocation: dict | None | object = _UNSET,
        take_over: bool = False,
    ) -> Action:
        with self._lock:
            path = self._path(action_id)
            action = self._read(path)
            if key is not _UNSET:
                validated_key = validate_action_key(key)  # type: ignore[arg-type]
            else:
                validated_key = _UNSET
            if invocation is not _UNSET:
                validated_invocation = validate_invocation(invocation)
            else:
                validated_invocation = _UNSET

            holders: list[Action] = []
            if validated_key is not _UNSET and validated_key is not None:
                for other in self.list():
                    if other.id != action_id and other.key == validated_key:
                        holders.append(other)
                if holders and not take_over:
                    other = holders[0]
                    raise ActionKeyError(
                        409,
                        "KEY_CONFLICT",
                        f"动作 key '{validated_key}' 已被「{other.name}」使用",
                    )

            holder = holders[0] if (holders and take_over) else None
            move_invocation = (
                holder is not None
                and validated_invocation is _UNSET
                and holder.invocation is not None
            )
            target_invocation = action.invocation
            if validated_invocation is not _UNSET:
                target_invocation = validated_invocation  # type: ignore[assignment]
            elif move_invocation and holder is not None:
                target_invocation = holder.invocation

            if validated_invocation is not _UNSET or move_invocation:
                # On take_over the old holder's phrases are released, so it does
                # not block reusing the same phrases on the new recording.
                ignore_ids = {h.id for h in holders} if holder is not None else set()
                self._validate_no_phrase_conflict(
                    action_id, target_invocation, ignore_ids=ignore_ids
                )

            if validated_key is not _UNSET:
                action.key = validated_key  # type: ignore[assignment]
            action.invocation = target_invocation
            if name is not None:
                action.name = name
            if default_play_mode is not None:
                action.default_play_mode = default_play_mode
            now = _now_iso()
            action.updated_at = now

            holder_updates = [
                replace(h, key=None, invocation=None, updated_at=now) for h in holders
            ]

            # Validation is complete. Clear the old holder(s) first so the key is
            # never held by two actions at once; on failure restore best-effort.
            written_holders: list[Action] = []
            try:
                for h_new in holder_updates:
                    h_path = self._path(h_new.id)
                    self._atomic_write(h_path, h_new.full_dict())
                    written_holders.append(h_new)
                    self._refresh_catalog_cache(h_path, h_new)
                self._atomic_write(path, action.full_dict())
            except Exception:
                self._restore_holders(holders, written_holders)
                raise
            self._refresh_catalog_cache(path, action)
            return action

    def _restore_holders(self, originals: list[Action], written: list[Action]) -> None:
        """Best-effort restore of cleared holders after an interrupted take_over."""
        if not written:
            return
        written_ids = {h.id for h in written}
        for orig in originals:
            if orig.id not in written_ids:
                continue
            orig_path = self._path(orig.id)
            try:
                self._atomic_write(orig_path, orig.full_dict())
                self._refresh_catalog_cache(orig_path, orig)
            except Exception as restore_err:  # noqa: BLE001
                log.error(
                    "Failed to restore action %s after take_over failure: %s",
                    orig.id,
                    restore_err,
                )

    def delete(self, action_id: str) -> None:
        with self._lock:
            path = self._path(action_id)
            if path.exists():
                path.unlink()
                self._catalog_cache.pop(path, None)
                log.info("Deleted action %s", action_id)
            settings = self.get_settings()
            if action_id in settings.auto_play_action_ids:
                next_ids = [aid for aid in settings.auto_play_action_ids if aid != action_id]
                self.update_settings(
                    auto_play_action_ids=next_ids,
                    auto_play_enabled=settings.auto_play_enabled and bool(next_ids),
                )

    # ------------------------------------------------------------------
    # Persisted settings (auto-play on boot & experimental features)
    # ------------------------------------------------------------------
    def _read_raw_settings_locked(self, default_delay_s: float = 3.0) -> tuple[bool, list[str], float, bool]:
        if not self.settings_path.exists():
            return False, [], default_delay_s, False
        try:
            with open(self.settings_path, encoding="utf-8") as f:
                data = json.load(f)
            ids = [aid for aid in data.get("auto_play_action_ids", []) if self.exists(aid)]
            delay = max(1.0, min(30.0, float(data.get("auto_play_delay_s", default_delay_s))))
            enabled = bool(data.get("auto_play_enabled", False)) and bool(ids)
            kf_enabled = bool(data.get("keyframe_editor_enabled", False))
            return enabled, ids, delay, kf_enabled
        except Exception as e:  # noqa: BLE001
            log.warning("Failed to load settings.json: %s", e)
            return False, [], default_delay_s, False

    def get_settings(
        self,
        default_delay_s: float = 3.0,
        keyframe_editor_locked: bool = False,
        keyframe_max_vel_rad_s: float = 0.45,
    ) -> SettingsState:
        with self._lock:
            enabled, ids, delay, kf_enabled = self._read_raw_settings_locked(default_delay_s)
            locked = bool(keyframe_editor_locked)
            return SettingsState(
                auto_play_enabled=enabled,
                auto_play_action_ids=ids,
                auto_play_delay_s=delay,
                keyframe_editor_enabled=False if locked else kf_enabled,
                keyframe_editor_locked=locked,
                keyframe_max_vel_rad_s=float(keyframe_max_vel_rad_s),
            )

    def update_settings(
        self,
        auto_play_enabled: bool | None = None,
        auto_play_action_ids: list[str] | None = None,
        auto_play_delay_s: float | None = None,
        keyframe_editor_enabled: bool | None = None,
        keyframe_editor_locked: bool = False,
        keyframe_max_vel_rad_s: float = 0.45,
    ) -> SettingsState:
        with self._lock:
            cur_enabled, cur_ids, cur_delay, cur_kf_enabled = self._read_raw_settings_locked()
            next_ids = cur_ids
            if auto_play_action_ids is not None:
                seen: set[str] = set()
                cleaned: list[str] = []
                for aid in auto_play_action_ids:
                    if aid not in seen and self.exists(aid):
                        seen.add(aid)
                        cleaned.append(aid)
                next_ids = cleaned
            next_delay = cur_delay
            if auto_play_delay_s is not None:
                next_delay = max(1.0, min(30.0, float(auto_play_delay_s)))
            next_enabled = cur_enabled if auto_play_enabled is None else bool(auto_play_enabled)
            if not next_ids:
                next_enabled = False
            locked = bool(keyframe_editor_locked)
            next_kf_enabled = (
                cur_kf_enabled
                if keyframe_editor_enabled is None
                else bool(keyframe_editor_enabled)
            )
            if locked:
                persisted_kf = cur_kf_enabled if keyframe_editor_enabled is None else False
            else:
                persisted_kf = next_kf_enabled
            payload = {
                "auto_play_enabled": next_enabled,
                "auto_play_action_ids": next_ids,
                "auto_play_delay_s": next_delay,
                "keyframe_editor_enabled": persisted_kf,
            }
            self._atomic_write(self.settings_path, payload)
            return SettingsState(
                auto_play_enabled=next_enabled,
                auto_play_action_ids=next_ids,
                auto_play_delay_s=next_delay,
                keyframe_editor_enabled=False if locked else persisted_kf,
                keyframe_editor_locked=locked,
                keyframe_max_vel_rad_s=float(keyframe_max_vel_rad_s),
            )

    # ------------------------------------------------------------------
    # Legacy migration
    # ------------------------------------------------------------------
    def migrate_legacy_slots(self) -> int:
        """If actions/ is empty and slot_<N>.json files exist, import them.

        Old slot files are NOT deleted — operator can clean up manually.
        Returns number of imported actions. Idempotent.
        """
        with self._lock:
            if any(self.actions_dir.glob("*.json")):
                return 0
            legacy = sorted(self.root.glob("slot_*.json"))
            if not legacy:
                return 0
            imported = 0
            for path in legacy:
                try:
                    with open(path, encoding="utf-8") as f:
                        data = json.load(f)
                    frames = data.get("frames", [])
                    if not frames:
                        continue
                    slot_n = path.stem.replace("slot_", "")
                    self.create(
                        frames=frames,
                        name=f"slot_{slot_n} (imported)",
                        default_play_mode="loop",
                    )
                    imported += 1
                except Exception as e:  # noqa: BLE001
                    log.warning("Failed to import %s: %s", path, e)
            log.info("Imported %d legacy slot file(s) to action library", imported)
            return imported

    # ------------------------------------------------------------------
    # Built-in default action seeding (one-time)
    # ------------------------------------------------------------------
    def seed_default_actions(self, seed_dir: Path | None = None) -> int:
        """Seed built-in actions once when actions/ is empty and no sentinel exists.

        Writes ``<root>/.seeded_defaults`` after seeding (or on detecting existing
        user actions) so deleting built-in actions never causes them to reappear
        on restart. Returns the number of seeded actions.
        """
        with self._lock:
            sentinel = self.root / SEEDED_SENTINEL_NAME
            if sentinel.exists():
                return 0
            if any(
                not p.name.endswith(".json.tmp")
                for p in self.actions_dir.glob("*.json")
            ):
                self._write_seeded_sentinel("existing_actions", [])
                return 0

            src_dir = Path(seed_dir) if seed_dir is not None else DEFAULT_SEED_DIR
            if not src_dir.is_dir():
                log.warning("Default seed directory not found: %s", src_dir)
                return 0
            candidates = sorted(
                p for p in src_dir.glob("*.json")
                if not p.name.endswith(".json.tmp")
            )
            if not candidates:
                return 0

            seeded_ids: list[str] = []
            for fp in candidates:
                try:
                    raw = json.loads(fp.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        raise ValueError("seed JSON root must be an object")
                    action = self._read(fp)
                    if (
                        not action.id
                        or Path(action.id).name != action.id
                        or "/" in action.id
                        or "\\" in action.id
                    ):
                        raise ValueError(f"invalid seed action id: {action.id!r}")
                    if not isinstance(action.frames, list) or not action.frames:
                        raise ValueError("seed action frames must be a non-empty list")
                    if raw.get("key") is not None and action.key != raw.get("key"):
                        raise ValueError(f"invalid seed action key: {raw.get('key')!r}")
                    if raw.get("invocation") is not None and action.invocation is None:
                        raise ValueError("invalid seed action invocation")
                    ActionMeta(**action.meta_dict())
                    dest = self._path(action.id)
                    self._atomic_write(dest, action.full_dict())
                    self._refresh_catalog_cache(dest, action)
                    seeded_ids.append(action.id)
                    log.info(
                        "Seeded default action %s (%s, key=%s, %d frames, %.2fs)",
                        action.id, action.name, action.key, len(action.frames), action.duration_s,
                    )
                except Exception as e:  # noqa: BLE001
                    log.warning("Failed to seed default action from %s: %s", fp, e)

            if seeded_ids:
                self._write_seeded_sentinel("seeded", seeded_ids)
            return len(seeded_ids)
