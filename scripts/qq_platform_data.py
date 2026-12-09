"""Versioned data snapshots for migration and offline restore."""

from datetime import date, timedelta
import json
from pathlib import Path, PureWindowsPath
import re
import shutil
import tempfile
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import qq_common as C
from qq_platform import write_json

SCHEMA_VERSION = 1
LEGACY_PATHS = tuple(dict.fromkeys([
    *C.BACKUP_FILES, "stickers", "sticker_uses.json",
    "group_admin.json", "style_store.json",
]))
CREDENTIAL_NAME = re.compile(
    r"(?:^|_)(?:key|token|secret|password|passwd|authorization|cookie|bili_jct|sessdata)(?:$|_)",
    re.IGNORECASE,
)
REFERENCE_FIELDS = {"key_id", "key_ref", "token_budget", "max_tokens"}
MODEL_CREDENTIAL_ID = re.compile(
    r"k[0-9]{1,39}|env_(?:anthropic|gemini|openai|deepseek|zhipu)|legacy_zhipu"
)
SECRET_FILES = {"api_keys.json", "zhipu_api_key", "token", "ui_token", "ws_token",
                "agent-tasks.sqlite3", "sessions.sqlite3"}
UNSAFE_HOST_SETTINGS = {
    "qqnt_dir", "task_workspace", "backup_dir", "logs_dir", "llonebot_dir",
    "device_ctrl_protected_dirs", "autostart_with_windows", "snowluma_host",
    "device_ctrl_enabled", "device_ctrl_actions", "device_ctrl_open_allow_exe",
    "snowluma_autostart_container",
}


def _credential_field(name):
    lower = re.sub(r"[-.]+", "_", name.lower())
    compact = lower.replace("_", "")
    return (bool(CREDENTIAL_NAME.search(lower)) or compact in {
        "keys", "credentials", "apikey", "accesstoken", "refreshtoken", "clientsecret",
    }) and lower not in REFERENCE_FIELDS


def _model_credential_ids(source):
    path = source / "api_keys.json"
    if path.is_symlink() or not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError):
        return set()
    entries = data.get("keys") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return set()
    # Store only identifiers. Even a misconfigured ID matching a raw key
    # is excluded from the custom references written to a snapshot.
    secrets = {entry["key"].strip() for entry in entries if isinstance(entry, dict)
               and isinstance(entry.get("key"), str)}
    return {entry["id"].strip() for entry in entries if isinstance(entry, dict)
            and isinstance(entry.get("id"), str) and entry["id"].strip()
            and entry["id"].strip() not in secrets}


def _public_values(value, path=(), model_ids=frozenset(), used_ids=None):
    if isinstance(value, dict):
        model_reference = path == ("model_chain.json", "models", None) or (
            len(path) == 3 and path[:2] == ("model_routes.json", "routes")
            and path[2] in {"reply", "gate", "judge", "memo"}
        )
        public = {}
        for name, item in value.items():
            if not _credential_field(name):
                public[name] = _public_values(item, (*path, name), model_ids, used_ids)
            elif model_reference and name == "key" and isinstance(item, str):
                identifier = item.strip()
                if MODEL_CREDENTIAL_ID.fullmatch(identifier):
                    public[name] = identifier
                elif identifier in model_ids:
                    public[name] = identifier
                    if used_ids is not None:
                        used_ids.add(identifier)
        return public
    if isinstance(value, list):
        return [_public_values(item, (*path, None), model_ids, used_ids) for item in value]
    if isinstance(value, str) and "://" in value:
        try:
            url = urlsplit(value)
            if url.scheme and url.netloc:
                credentials = "@" in url.netloc
                pairs = parse_qsl(url.query, keep_blank_values=True)
                public_pairs = [(name, item) for name, item in pairs if not _credential_field(name)]
                if credentials or pairs != public_pairs:
                    return urlunsplit(url._replace(
                        netloc=url.netloc.rsplit("@", 1)[-1],
                        query=urlencode(public_pairs) if pairs != public_pairs else url.query,
                    ))
        except ValueError:
            pass
    return value


def _copy_public(source, target, omitted, *, root_path=None, model_ids=frozenset(), used_ids=None):
    if source.is_symlink() or getattr(source, "is_junction", lambda: False)():
        omitted.append(source.name)
        return False
    if (source.name.lower() in SECRET_FILES or source.name.lower().startswith(".env")
            or source.suffix.lower() in {".pem", ".key"}):
        omitted.append(source.name)
        return False
    if source.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        for entry in source.iterdir():
            _copy_public(entry, target / entry.name, omitted)
        return True
    if not source.is_file():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.suffix.lower() == ".json":
        with source.open(encoding="utf-8-sig") as stream:
            value = _public_values(json.load(stream), (root_path,), model_ids, used_ids)
        if source.name == "app_config.json" and isinstance(value, dict):
            value = {name: item for name, item in value.items() if name not in UNSAFE_HOST_SETTINGS}
        write_json(target, value)
    else:
        shutil.copy2(source, target)
    return True


def _restore_voice_paths(index, staged_root, target, paths):
    """Translate file references that belong to the exported voice library."""
    value = json.loads(index.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("voices"), list):
        raise ValueError("Invalid voice index in snapshot.")
    voices = (staged_root if "gsv_voices" in paths else target) / "gsv_voices"
    for voice in value["voices"]:
        if not isinstance(voice, dict):
            continue
        stored = voice.get("file")
        if not isinstance(stored, str):
            continue
        name = PureWindowsPath(stored).name
        audio = voices / name
        if (name not in {"", ".", ".."} and audio.resolve().is_relative_to(voices.resolve())
                and audio.is_file() and not audio.is_symlink()):
            voice["file"] = str(target / "gsv_voices" / name)
        else:
            # Keep the entry visible as missing instead of reading from an old host path.
            voice["file"] = ""
    write_json(index, value)


def snapshot(source, target, paths=LEGACY_PATHS):
    source, target = Path(source).resolve(strict=True), Path(target).resolve()
    if not source.is_dir():
        raise ValueError("Data source must be a directory.")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise FileExistsError(target)
    # Write the entire snapshot in a sibling directory, then publish it atomically.
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        staged = Path(temporary) / "snapshot"
        staged.mkdir()
        copied, omitted = [], []
        model_ids = _model_credential_ids(source)
        used_ids = set()
        for rel in paths:
            original = source / rel
            if not original.resolve().is_relative_to(source):
                omitted.append(rel)
                continue
            if _copy_public(original, staged / rel, omitted, root_path=rel,
                            model_ids=model_ids, used_ids=used_ids):
                copied.append(rel)
        write_json(staged / "snapshot.json", {
            "schema_version": SCHEMA_VERSION, "paths": copied, "omitted": omitted,
            "model_credential_ids": sorted(used_ids),
        })
        staged.rename(target)
    return copied


def restore(source, target, *, replace=False):
    source, target = Path(source).resolve(strict=True), Path(target).resolve()
    if source == target:
        raise ValueError("Snapshot and target must be different directories.")
    with (source / "snapshot.json").open(encoding="utf-8") as stream:
        manifest = json.load(stream)
    if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Unsupported snapshot schema.")
    paths = manifest.get("paths", [])
    if not isinstance(paths, list) or any(not isinstance(p, str) or p not in LEGACY_PATHS for p in paths):
        raise ValueError("Invalid data paths in snapshot.")
    model_ids = manifest.get("model_credential_ids", [])
    if not isinstance(model_ids, list) or any(not isinstance(item, str) or not item for item in model_ids):
        raise ValueError("Invalid model credential IDs in snapshot.")
    model_ids = set(model_ids)
    paths = list(dict.fromkeys(paths))
    target.mkdir(parents=True, exist_ok=True)
    for rel in paths:
        destination = target / rel
        if not destination.resolve().is_relative_to(target) or destination.is_symlink():
            raise ValueError(f"Invalid target path: {rel}")
        if not replace and destination.exists():
            raise FileExistsError(f"Target already contains {rel}")

    with tempfile.TemporaryDirectory(dir=target) as tmp:
        tmp_root = Path(tmp)
        staged, existing = tmp_root / "staged", tmp_root / "existing"
        for rel in paths:
            path = source / rel
            if not path.resolve().is_relative_to(source) or not _copy_public(
                path, staged / rel, [], root_path=rel, model_ids=model_ids
            ):
                raise ValueError(f"Missing or invalid snapshot path: {rel}")
            if rel == "app_config.json" and (target / rel).exists():
                current = json.loads((target / rel).read_text(encoding="utf-8-sig"))
                updated = json.loads((staged / rel).read_text(encoding="utf-8"))
                if not isinstance(current, dict) or not isinstance(updated, dict):
                    raise ValueError("Invalid application settings.")
                updated.update({name: value for name, value in current.items()
                                if _credential_field(name) or name in UNSAFE_HOST_SETTINGS})
                write_json(staged / rel, updated)
        if "gsv_voices.json" in paths:
            _restore_voice_paths(staged / "gsv_voices.json", staged, target, paths)

        moved, placed = [], []
        try:
            for rel in paths:
                dst, saved = target / rel, existing / rel
                if dst.exists():
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    dst.rename(saved)
                    moved.append(rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                (staged / rel).rename(dst)
                placed.append(rel)
        except OSError:
            for rel in reversed(placed):
                (target / rel).rename(staged / rel)
            for rel in reversed(moved):
                (existing / rel).rename(target / rel)
            raise
    return paths


def scheduled_backup():
    cfg = C.load_app_config()
    root = Path(cfg.get("backup_dir") or C.DATA_ROOT / "backups")
    today = date.today()
    destination = root / today.strftime("%Y%m%d")
    if not destination.exists():
        try:
            snapshot(C.DATA_ROOT, destination, C.backup_files_for(cfg))
        except FileExistsError:
            return destination
    dated = sorted((p for p in root.iterdir() if p.is_dir() and not p.is_symlink()
                    and re.fullmatch(r"[0-9]{8}", p.name) and (p / "snapshot.json").is_file()),
                   key=lambda path: path.name)
    cutoff = (today - timedelta(days=int(cfg.get("backup_keep_days", 30)))).strftime("%Y%m%d")
    keep = max(1, int(cfg.get("backup_keep_copies", 30)))
    for path in dated:
        if path.name < cutoff or path not in dated[-keep:]:
            shutil.rmtree(path)
    return destination
