"""Offline integrity checks for the frontend zh/en i18n dictionaries."""
from __future__ import annotations

import json
import re
from pathlib import Path

from backend.models import ControllerMode

REPO_ROOT = Path(__file__).resolve().parent.parent
ZH_FILE = REPO_ROOT / "frontend" / "src" / "locales" / "zh.ts"
EN_FILE = REPO_ROOT / "frontend" / "src" / "locales" / "en.ts"

_ENTRY_RE = re.compile(r'^\s*"([^"]+)"\s*:\s*("(?:\\.|[^"\\])*")\s*,?\s*$')
_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")


def _parse_ts_dict(path: Path) -> dict[str, str]:
    entries: dict[str, str] = {}
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        match = _ENTRY_RE.match(line)
        if not match:
            continue
        key = match.group(1)
        value = json.loads(match.group(2))
        assert key not in entries, f"Duplicate i18n key {key!r} at {path}:{lineno}"
        entries[key] = value
    return entries


def test_i18n_dictionaries_key_parity_and_non_empty() -> None:
    zh = _parse_ts_dict(ZH_FILE)
    en = _parse_ts_dict(EN_FILE)

    assert len(zh) > 100, f"Unexpectedly small zh dictionary: {len(zh)}"
    assert set(zh.keys()) == set(en.keys()), (
        f"Key mismatch: missing_in_en={sorted(set(zh) - set(en))}, "
        f"extra_in_en={sorted(set(en) - set(zh))}"
    )

    for key in sorted(zh):
        assert zh[key].strip() != "", f"Empty zh translation for {key!r}"
        assert en[key].strip() != "", f"Empty en translation for {key!r}"
        zh_vars = set(_PLACEHOLDER_RE.findall(zh[key]))
        en_vars = set(_PLACEHOLDER_RE.findall(en[key]))
        assert zh_vars == en_vars, (
            f"Placeholder mismatch for {key!r}: zh={sorted(zh_vars)} vs en={sorted(en_vars)}"
        )


def test_i18n_covers_all_controller_modes() -> None:
    zh = _parse_ts_dict(ZH_FILE)
    en = _parse_ts_dict(EN_FILE)

    for mode in ControllerMode.__args__:
        for suffix in ("label", "desc"):
            key = f"mode.{mode}.{suffix}"
            assert key in zh and zh[key].strip(), f"Missing zh key {key}"
            assert key in en and en[key].strip(), f"Missing en key {key}"
