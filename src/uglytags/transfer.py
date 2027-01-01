import asyncio
import base64
import binascii
import io
import json
import logging
import time
import zipfile
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime

import aiohttp
import discord

from uglytags.db import new_id
from uglytags.media import (
    ATTACH_REFERENCE,
    BYTES_PER_MB,
    MAX_FILES,
    MediaError,
    download,
    filename_from_url,
    is_discord_url,
    refresh_urls,
    safe_filename,
    unique_filename,
)

log = logging.getLogger(__name__)

MAX_CONTENT = 4000
MAX_NAME = 100
MAX_VARIABLE_NAME = 128
MAX_VARIABLE_VALUE = 16384
DOWNLOAD_CONCURRENCY = 4
FILES_KEY = "uglytags_files"
GROUP_KEY = "uglytags_group_members"
ZIP_TAGS_FILE = "tags.json"
ZIP_VARIABLES_FILE = "variables.json"
ZIP_FILES_DIR = "files"
ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
VALID_SCOPES = frozenset({"channel", "server", "user"})


@dataclass(frozen=True)
class ImportLimits:
    file_bytes: int = 50 * BYTES_PER_MB
    downloads: int = 500
    download_bytes: int = 200 * BYTES_PER_MB


class TransferError(Exception):
    pass


@dataclass
class ImportReport:
    imported: int = 0
    skipped: int = 0
    invalid: int = 0
    failed_files: int = 0
    not_owned: int = 0


@dataclass
class ExportArchive:
    parts: list[tuple[str, bytes]]
    tag_count: int
    file_count: int
    variable_count: int
    oversized_files: list[tuple[str, str, int]]


def clean_name(value: str) -> str:
    return value.replace("\r", "").replace("\n", "").strip()


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _serialized_tag(
    guild_id: int, tag: dict, file_entries: list[dict], groups: dict[int, list[int]]
) -> dict:
    reference = None
    if tag["reference_id"]:
        reference = {
            "id": str(tag["reference_id"]),
            "name": tag["reference_name"],
            "content": "",
            "server_id": str(guild_id),
            "user": {"id": str(tag["reference_owner_id"])},
        }
    item = {
        "content": tag["content"],
        "created": _iso(tag["created_at"]),
        "edited": _iso(tag["edited_at"]),
        "global": False,
        "guild_id": str(guild_id),
        "id": str(tag["id"]),
        "is_command": False,
        "is_on_directory": False,
        "last_used": _iso(tag["last_used_at"]),
        "locked": False,
        "name": tag["name"],
        "nsfw": False,
        "reference_tag": reference,
        "server_id": str(guild_id),
        "user": {"id": str(tag["owner_id"])},
        "uses": tag["uses"],
        FILES_KEY: file_entries,
    }
    if tag.get("is_group"):
        item[GROUP_KEY] = [str(member) for member in groups.get(tag["id"], [])]
    return item


def export_payload(
    guild_id: int,
    tags: list[dict],
    files: dict[int, dict[str, bytes]],
    options: dict,
    groups: dict[int, list[int]] | None = None,
) -> tuple[str, bytes]:
    groups = groups or {}
    exported = [
        _serialized_tag(
            guild_id,
            tag,
            [
                {"filename": name, "data": base64.b64encode(data).decode()}
                for name, data in files.get(tag["id"], {}).items()
            ],
            groups,
        )
        for tag in tags
    ]
    options = {key: value for key, value in options.items() if value}
    timestamp = int(time.time() * 1000)
    if options:
        filename = f"tags-exported-{guild_id}-{len(tags)}-filtered-{timestamp}.json"
    else:
        filename = f"tags-exported-{guild_id}-{len(tags)}.json"
    payload = {
        "options": options or None,
        "serverId": str(guild_id),
        "tags": exported,
        "timestamp": timestamp,
    }
    return filename, json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()


def build_export_zip(
    guild_id: int,
    tags: list[dict],
    files: dict[int, dict[str, bytes]],
    groups: dict[int, list[int]] | None = None,
    variables: dict[int, list[dict]] | None = None,
    *,
    part: int | None = None,
    total_parts: int | None = None,
) -> tuple[str, bytes]:
    groups = groups or {}
    variables = variables or {}
    exported = []
    var_rows = []
    for tag in tags:
        tag_files = files.get(tag["id"], {})
        file_entries = [
            {"filename": name, "path": f"{ZIP_FILES_DIR}/{tag['id']}/{name}"}
            for name in sorted(tag_files)
        ]
        exported.append(_serialized_tag(guild_id, tag, file_entries, groups))
        for var in variables.get(tag["id"], ()):
            var_rows.append(
                {
                    "tag_id": str(var["tag_id"]),
                    "scope": var["scope"],
                    "storage_id": str(var["storage_id"]),
                    "name": var["name"],
                    "value": var["value"],
                }
            )
    payload = {
        "options": None,
        "serverId": str(guild_id),
        "tags": exported,
        "timestamp": int(time.time() * 1000),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            ZIP_TAGS_FILE,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        )
        archive.writestr(
            ZIP_VARIABLES_FILE,
            json.dumps(var_rows, ensure_ascii=False, separators=(",", ":")),
        )
        for tag in tags:
            for name, blob in sorted(files.get(tag["id"], {}).items()):
                archive.writestr(f"{ZIP_FILES_DIR}/{tag['id']}/{name}", blob)
    if part is not None and total_parts is not None:
        filename = f"server-{guild_id}-export-part{part}-of-{total_parts}.zip"
    else:
        filename = f"server-{guild_id}-export-{len(tags)}-tags.zip"
    return filename, buffer.getvalue()


def _tag_units(tags: list[dict]) -> list[list[dict]]:
    """Group each tag with its aliases so multi-part ZIP exports keep aliases with targets."""
    by_id = {tag["id"]: tag for tag in tags}
    aliases: dict[int, list[dict]] = {}
    for tag in tags:
        ref = tag.get("reference_id")
        if ref in by_id:
            aliases.setdefault(ref, []).append(tag)
    units, seen = [], set()
    for predicate in (
        lambda t: not t.get("reference_id") and not t.get("is_group"),
        lambda t: bool(t.get("is_group")),
        lambda _t: True,
    ):
        for tag in tags:
            if tag["id"] in seen or not predicate(tag):
                continue
            unit = [tag]
            seen.add(tag["id"])
            for alias in aliases.get(tag["id"], ()):
                if alias["id"] not in seen:
                    unit.append(alias)
                    seen.add(alias["id"])
            units.append(unit)
    return units


def export_guild_zips(
    guild_id: int,
    tags: list[dict],
    files: dict[int, dict[str, bytes]],
    groups: dict[int, list[int]],
    variables: dict[int, list[dict]],
    max_bytes: int,
) -> ExportArchive:
    total_tags = len(tags)
    total_vars = sum(len(variables.get(tag["id"], ())) for tag in tags)
    filename, single = build_export_zip(guild_id, tags, files, groups, variables)
    if len(single) <= max_bytes:
        file_count = sum(len(files.get(tag["id"], {})) for tag in tags)
        return ExportArchive([(filename, single)], total_tags, file_count, total_vars, [])

    units = _tag_units(tags)
    trimmed_files = {tag_id: dict(tag_files) for tag_id, tag_files in files.items()}
    oversized: list[tuple[str, str, int]] = []
    for unit in units:
        while len(build_export_zip(guild_id, unit, trimmed_files, groups, variables)[1]) > (
            max_bytes
        ):
            candidates = [
                (len(blob), tag, name)
                for tag in unit
                for name, blob in trimmed_files.get(tag["id"], {}).items()
            ]
            if not candidates:
                raise TransferError("error.export_size")
            size, tag, name = max(candidates, key=lambda item: item[0])
            del trimmed_files[tag["id"]][name]
            oversized.append((tag["name"], name, size))

    def unit_estimate(unit: list[dict]) -> int:
        file_bytes = sum(
            len(blob) for tag in unit for blob in trimmed_files.get(tag["id"], {}).values()
        )
        text_bytes = sum(
            len(tag["content"].encode()) + len(tag["name"].encode()) + 300 for tag in unit
        )
        return file_bytes + text_bytes

    def pack_size(unit_list: list[list[dict]]) -> int:
        flat = [tag for unit in unit_list for tag in unit]
        return len(
            build_export_zip(
                guild_id, flat, trimmed_files, groups, variables, part=1, total_parts=1
            )[1]
        )

    target_budget = int(max_bytes * 0.90)
    pending = deque(units)
    chunks: list[list[dict]] = []
    while pending:
        batch: list[list[dict]] = []
        estimate = 0
        while pending:
            unit = pending[0]
            est = unit_estimate(unit)
            if batch and estimate + est > target_budget:
                break
            batch.append(pending.popleft())
            estimate += est
        while len(batch) > 1 and pack_size(batch) > max_bytes:
            pending.appendleft(batch.pop())
        chunks.append([tag for unit in batch for tag in unit])

    exported_files = sum(len(trimmed_files.get(tag["id"], {})) for tag in tags)
    if len(chunks) == 1:
        parts = [build_export_zip(guild_id, chunks[0], trimmed_files, groups, variables)]
    else:
        total = len(chunks)
        parts = [
            build_export_zip(
                guild_id,
                chunk,
                trimmed_files,
                groups,
                variables,
                part=index,
                total_parts=total,
            )
            for index, chunk in enumerate(chunks, 1)
        ]
    return ExportArchive(parts, total_tags, exported_files, total_vars, oversized)


def _snowflake(value) -> int | None:
    text = str(value or "")
    if not (text.isascii() and text.isdigit() and 15 <= len(text) <= 21):
        return None
    number = int(text)
    return number if number < 2**63 else None


def _time(value) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, int | float) or str(value).isdigit():
        number = float(value)
        return datetime.fromtimestamp(number / 1000 if number > 1e11 else number, UTC)
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def is_zip_data(data: bytes) -> bool:
    return data[:4] in ZIP_MAGIC


def _valid_zip_path(path: str) -> bool:
    if not path or "\\" in path or path.startswith("/"):
        return False
    parts = path.split("/")
    return all(part and part not in {".", ".."} for part in parts)


def _read_zip_bytes(archive: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes | None:
    if info.is_dir() or info.file_size > limit:
        return None
    with archive.open(info) as stream:
        blob = stream.read(limit + 1)
    if len(blob) > limit:
        raise TransferError("error.import_zip_size")
    return blob


def _parse_variables(data: bytes) -> dict[int, list[dict]]:
    try:
        raw_vars = json.loads(data)
    except (UnicodeDecodeError, ValueError) as error:
        raise TransferError("error.import_json") from error
    if not isinstance(raw_vars, list):
        raise TransferError("error.import_json")
    grouped: dict[int, list[dict]] = {}
    for item in raw_vars:
        if not isinstance(item, dict):
            continue
        tag_id = _snowflake(item.get("tag_id"))
        scope = item.get("scope")
        storage_id = _snowflake(item.get("storage_id"))
        name = item.get("name")
        value = item.get("value")
        if (
            tag_id is None
            or scope not in VALID_SCOPES
            or storage_id is None
            or not isinstance(name, str)
            or not isinstance(value, str)
            or len(name) > MAX_VARIABLE_NAME
            or len(value) > MAX_VARIABLE_VALUE
        ):
            continue
        grouped.setdefault(tag_id, []).append(
            {"scope": scope, "storage_id": storage_id, "name": name, "value": value}
        )
    return grouped


def parse_zip_entries(
    data: bytes,
    report: ImportReport,
    max_file_bytes: int,
    max_json_bytes: int,
    max_total_bytes: int,
    owner_id: int | None = None,
) -> list[dict]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as error:
        raise TransferError("error.import_json") from error
    with archive:
        infos = {info.filename: info for info in archive.infolist() if not info.is_dir()}
        budget = max_total_bytes

        def consume(info: zipfile.ZipInfo, limit: int) -> bytes | None:
            nonlocal budget
            cap = min(limit, budget)
            blob = _read_zip_bytes(archive, info, cap)
            if blob is None:
                return None
            budget -= len(blob)
            return blob

        tags_info = infos.get(ZIP_TAGS_FILE)
        if tags_info is None:
            json_candidates = [
                info
                for name, info in infos.items()
                if name.lower().endswith(".json")
                and name != ZIP_VARIABLES_FILE
                and not name.startswith("__MACOSX/")
            ]
            if len(json_candidates) != 1:
                raise TransferError("error.import_json")
            tags_info = json_candidates[0]

        tags_bytes = consume(tags_info, max_json_bytes)
        if tags_bytes is None:
            raise TransferError("error.import_zip_size")

        variables_by_tag: dict[int, list[dict]] = {}
        vars_info = infos.get(ZIP_VARIABLES_FILE)
        if vars_info is not None:
            vars_bytes = consume(vars_info, max_json_bytes)
            if vars_bytes is None:
                raise TransferError("error.import_zip_size")
            variables_by_tag = _parse_variables(vars_bytes)

        try:
            payload = json.loads(tags_bytes)
        except (UnicodeDecodeError, ValueError) as error:
            raise TransferError("error.import_json") from error
        raw_tags = payload.get("tags") if isinstance(payload, dict) else payload
        if not isinstance(raw_tags, list):
            raise TransferError("error.import_json")

        def read_tag_file(path: str) -> bytes | None:
            nonlocal budget
            info = infos.get(path)
            if info is None or info.file_size > max_file_bytes:
                return None
            if info.file_size > budget:
                raise TransferError("error.import_zip_size")
            blob = _read_zip_bytes(archive, info, min(max_file_bytes, budget))
            if blob is None:
                if budget < max_file_bytes:
                    raise TransferError("error.import_zip_size")
                return None
            budget -= len(blob)
            return blob

        entries = []
        for raw in raw_tags:
            raw_owner = None
            if isinstance(raw, dict):
                user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
                raw_owner = _snowflake(user.get("id") or raw.get("user_id"))
            skip_files = owner_id is not None and raw_owner is not None and raw_owner != owner_id
            entry = _entry(raw, read_file=read_tag_file, skip_files=skip_files)
            if entry is None:
                report.invalid += 1
            else:
                raw_id = _snowflake(raw.get("id"))
                if raw_id is not None and not skip_files:
                    entry["variables"] = variables_by_tag.get(raw_id, [])
                entries.append(entry)
        return entries


def parse_entries(data: bytes, report: ImportReport) -> list[dict]:
    try:
        payload = json.loads(data)
    except (UnicodeDecodeError, ValueError) as error:
        raise TransferError("error.import_json") from error
    raw_tags = payload.get("tags") if isinstance(payload, dict) else payload
    if not isinstance(raw_tags, list):
        raise TransferError("error.import_json")
    entries = []
    for raw in raw_tags:
        entry = _entry(raw)
        if entry is None:
            report.invalid += 1
        else:
            entries.append(entry)
    return entries


def _entry(raw, *, read_file=None, skip_files: bool = False) -> dict | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
        return None
    name = clean_name(raw["name"])
    user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
    owner_id = _snowflake(user.get("id") or raw.get("user_id"))
    reference = raw.get("reference_tag") if isinstance(raw.get("reference_tag"), dict) else None
    reference_id = _snowflake(reference.get("id")) if reference else None
    content = raw.get("content") if isinstance(raw.get("content"), str) else ""
    members = raw.get(GROUP_KEY)
    if not 0 < len(name) <= MAX_NAME or owner_id is None:
        return None
    if members is not None:
        if not isinstance(members, list) or reference or content:
            return None
        members = [_snowflake(member) for member in members]
        if None in members:
            return None
    elif reference:
        if reference_id is None:
            return None
        content = ""
    elif not content.strip():
        return None
    files = {}
    if not skip_files:
        raw_files = raw.get(FILES_KEY) or []
        if not isinstance(raw_files, list) or len(raw_files) > MAX_FILES:
            return None
        for item in raw_files:
            if not isinstance(item, dict) or not isinstance(item.get("filename"), str):
                return None
            try:
                filename = unique_filename(safe_filename(item["filename"]), files)
                if "path" in item and read_file is not None:
                    path = item["path"]
                    if not isinstance(path, str) or not _valid_zip_path(path):
                        return None
                    blob = read_file(path)
                    if not blob:
                        return None
                    files[filename] = blob
                else:
                    files[filename] = base64.b64decode(item["data"], validate=True)
            except (KeyError, TypeError, ValueError, binascii.Error):
                return None
            if not files[filename]:
                return None
    uses = raw.get("uses")
    return {
        "id": _snowflake(raw.get("id")) or new_id(),
        "name": name,
        "content": content,
        "owner_id": owner_id,
        "reference_id": reference_id,
        "uses": uses if isinstance(uses, int) and not isinstance(uses, bool) and uses >= 0 else 0,
        "created_at": _time(raw.get("created")) or datetime.now(UTC),
        "edited_at": _time(raw.get("edited")),
        "last_used_at": _time(raw.get("last_used")),
        "files": files,
        "is_group": members is not None,
        "members": members or [],
        "variables": [],
    }


def _attachment_url(match) -> str:
    return match[2].strip().removeprefix("<").removesuffix(">")


def _discord_urls(content: str) -> list[str]:
    urls = map(_attachment_url, ATTACH_REFERENCE.finditer(content))
    return list(dict.fromkeys(url for url in urls if is_discord_url(url)))


async def store_attachments(
    entries: list[dict],
    http,
    session,
    max_bytes: int,
    report: ImportReport,
    limits: ImportLimits,
):
    wanted = []
    for entry in entries:
        for url in _discord_urls(entry["content"])[: MAX_FILES - len(entry["files"])]:
            if url not in wanted:
                wanted.append(url)
    wanted = wanted[: limits.downloads]
    refreshed = {}
    for index in range(0, len(wanted), 50):
        try:
            refreshed.update(await refresh_urls(http, wanted[index : index + 50]))
        except discord.HTTPException as error:
            log.warning("Attachment URL refresh failed: %s", error)
    cache, budget = {}, limits.download_bytes
    semaphore = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)

    async def fetch(url: str):
        nonlocal budget
        async with semaphore:
            if budget <= 0:
                return
            try:
                data = await download(session, refreshed.get(url, url), min(max_bytes, budget))
            except (MediaError, aiohttp.ClientError, TimeoutError) as error:
                log.info("Import attachment download failed: %s", error)
                return
            if len(data) <= budget:
                budget -= len(data)
                cache[url] = data

    await asyncio.gather(*(fetch(url) for url in wanted))
    for entry in entries:

        def replace(match, entry=entry):
            url = _attachment_url(match)
            if not is_discord_url(url):
                return match[0]
            if url not in cache or len(entry["files"]) >= MAX_FILES:
                report.failed_files += 1
                return match[0]
            filename = unique_filename(filename_from_url(url), entry["files"])
            entry["files"][filename] = cache[url]
            return match[1] + filename

        entry["content"] = ATTACH_REFERENCE.sub(replace, entry["content"])


def acceptable(entry: dict, max_bytes: int) -> bool:
    return (
        len(entry["content"]) <= MAX_CONTENT
        and len(entry["files"]) <= MAX_FILES
        and all(len(data) <= max_bytes for data in entry["files"].values())
    )


async def import_tags(bot, guild_id: int, data: bytes, owner_id: int | None = None) -> ImportReport:
    report = ImportReport()
    if is_zip_data(data):
        max_total = max(bot.import_limits.file_bytes, bot.import_limits.download_bytes)
        entries = parse_zip_entries(
            data,
            report,
            bot.max_media_bytes,
            bot.import_limits.file_bytes,
            max_total,
            owner_id=owner_id,
        )
    else:
        entries = parse_entries(data, report)
    if owner_id is not None:
        owned = [entry for entry in entries if entry["owner_id"] == owner_id]
        report.not_owned = len(entries) - len(owned)
        entries = owned
    candidates = [entry for entry in entries if acceptable(entry, bot.max_media_bytes)]
    report.invalid += len(entries) - len(candidates)
    await store_attachments(
        candidates, bot.http, bot.session, bot.max_media_bytes, report, bot.import_limits
    )
    valid = [entry for entry in candidates if acceptable(entry, bot.max_media_bytes)]
    report.invalid += len(candidates) - len(valid)
    taken = await bot.db.existing_ids([entry["id"] for entry in valid])
    used, remapped = set(taken), {}
    for entry in valid:
        old = entry["id"]
        if old in used:
            entry["id"] = new_id()
            if old in taken:
                remapped[old] = entry["id"]
        used.add(entry["id"])
    for entry in valid:
        if entry["reference_id"] in remapped:
            entry["reference_id"] = remapped[entry["reference_id"]]
        entry["members"] = [remapped.get(member, member) for member in entry["members"]]
    imported = await bot.db.import_tags(guild_id, valid)
    report.imported = len(imported)
    report.skipped = len(valid) - len(imported)
    return report
