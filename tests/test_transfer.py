import asyncio
import base64
import io
import json
import random
import zipfile
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from uglytags import transfer

URL = "https://cdn.discordapp.com/attachments/1/2/cat.png?ex=ffffffff&is=1&hm=ab"


def tag_row(**overrides):
    row = {
        "id": 111111111111111111,
        "name": "hello",
        "content": "hi",
        "owner_id": 222222222222222222,
        "reference_id": None,
        "reference_name": None,
        "reference_owner_id": None,
        "uses": 3,
        "created_at": datetime(2024, 1, 1, tzinfo=UTC),
        "edited_at": None,
        "last_used_at": None,
    }
    row.update(overrides)
    return row


def test_export_is_notsobot_compatible():
    alias = tag_row(
        id=333333333333333333,
        name="hey",
        content="",
        reference_id=111111111111111111,
        reference_name="hello",
        reference_owner_id=222222222222222222,
    )
    filename, data = transfer.export_payload(
        9, [tag_row(), alias], {111111111111111111: {"a.txt": b"x"}}, {"name": "h"}
    )
    payload = json.loads(data)
    assert filename.startswith("tags-exported-9-2-filtered-")
    assert payload["serverId"] == "9"
    assert payload["options"] == {"name": "h"}
    first, second = payload["tags"]
    assert first["user"]["id"] == "222222222222222222"
    assert first["created"] == "2024-01-01T00:00:00+00:00"
    assert first[transfer.FILES_KEY] == [{"filename": "a.txt", "data": "eA=="}]
    assert second["reference_tag"]["id"] == "111111111111111111"


def test_parse_entries_validates_notsobot_tags():
    report = transfer.ImportReport()
    data = json.dumps(
        {
            "tags": [
                {
                    "id": "111111111111111111",
                    "name": "a\nb",
                    "content": "x",
                    "user": {"id": "222222222222222222"},
                    "created": "2020-01-01T00:00:00Z",
                    "uses": 5,
                },
                {
                    "id": "333333333333333333",
                    "name": "alias",
                    "content": "",
                    "user": {"id": "222222222222222222"},
                    "reference_tag": {"id": "111111111111111111", "content": ""},
                },
                {"name": "no owner", "content": "x"},
                {"name": "empty", "content": " ", "user": {"id": "222222222222222222"}},
                {
                    "name": "files",
                    "content": "{attach:a.txt}",
                    "user": {"id": "222222222222222222"},
                    transfer.FILES_KEY: [
                        {"filename": "../a.txt", "data": base64.b64encode(b"hi").decode()}
                    ],
                },
            ]
        }
    ).encode()
    entries = transfer.parse_entries(data, report)
    assert [entry["name"] for entry in entries] == ["ab", "alias", "files"]
    assert entries[0]["uses"] == 5
    assert entries[0]["created_at"].year == 2020
    assert entries[1]["reference_id"] == 111111111111111111
    assert entries[2]["files"] == {"a.txt": b"hi"}
    assert report.invalid == 2
    with pytest.raises(transfer.TransferError):
        transfer.parse_entries(b"not json", report)


async def test_attachment_links_become_stored_files(monkeypatch):
    entries = [
        {"content": f"{{attach:{URL}}} {{attach:{URL}|x.png}}", "files": {}},
        {"content": "{attach:https://cdn.discordapp.com/attachments/1/2/gone.png}", "files": {}},
    ]

    async def fake_download(session, url, max_bytes):
        if "gone" in url:
            raise transfer.MediaError("missing")
        return b"png"

    monkeypatch.setattr(transfer, "download", fake_download)
    monkeypatch.setattr(transfer, "refresh_urls", AsyncMock(return_value={}))
    report = transfer.ImportReport()
    await transfer.store_attachments(entries, None, None, 10, report, transfer.ImportLimits())
    assert entries[0]["content"] == "{attach:cat.png} {attach:cat-2.png|x.png}"
    assert entries[0]["files"] == {"cat.png": b"png", "cat-2.png": b"png"}
    assert entries[1]["content"].startswith("{attach:https://")
    assert report.failed_files == 1


async def test_import_download_limits(monkeypatch):
    async def fake_download(session, url, max_bytes):
        if max_bytes < 3:
            raise transfer.MediaError("too large")
        return b"abc"

    monkeypatch.setattr(transfer, "download", fake_download)
    monkeypatch.setattr(transfer, "refresh_urls", AsyncMock(return_value={}))
    base = "https://cdn.discordapp.com/attachments/1/2/"
    content = "".join(f"{{attach:{base}{name}.png}}" for name in "abcd")

    entries = [{"content": content, "files": {}}]
    report = transfer.ImportReport()
    limits = transfer.ImportLimits(download_bytes=7)
    await transfer.store_attachments(entries, None, None, 10, report, limits)
    assert len(entries[0]["files"]) == 2
    assert report.failed_files == 2

    entries = [{"content": content, "files": {}}]
    report = transfer.ImportReport()
    limits = transfer.ImportLimits(downloads=3)
    await transfer.store_attachments(entries, None, None, 10, report, limits)
    assert len(entries[0]["files"]) == 3
    assert report.failed_files == 1


async def test_downloads_run_concurrently(monkeypatch):
    running, peak = 0, 0

    async def fake_download(session, url, max_bytes):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return b"x"

    monkeypatch.setattr(transfer, "download", fake_download)
    monkeypatch.setattr(transfer, "refresh_urls", AsyncMock(return_value={}))
    base = "https://cdn.discordapp.com/attachments/1/2/"
    entries = [{"content": f"{{attach:{base}{index}.png}}", "files": {}} for index in range(10)]
    await transfer.store_attachments(
        entries, None, None, 10, transfer.ImportReport(), transfer.ImportLimits()
    )
    assert peak == transfer.DOWNLOAD_CONCURRENCY
    assert all(len(entry["files"]) == 1 for entry in entries)


def test_parse_entries_rejects_schema_violations():
    report = transfer.ImportReport()
    owner = {"id": "222222222222222222"}
    data = json.dumps(
        [
            {"name": "big", "content": "x", "user": {"id": "999999999999999999999"}},
            {
                "name": "empty file",
                "content": "x",
                "user": owner,
                transfer.FILES_KEY: [{"filename": "a", "data": ""}],
            },
            {"name": "bool", "content": "x", "user": owner, "uses": True},
        ]
    ).encode()
    entries = transfer.parse_entries(data, report)
    assert [entry["name"] for entry in entries] == ["bool"]
    assert entries[0]["uses"] == 0
    assert report.invalid == 2


async def test_import_remaps_taken_ids(monkeypatch):
    data = json.dumps(
        [
            {
                "id": "111111111111111111",
                "name": "a",
                "content": "x",
                "user": {"id": "222222222222222222"},
            },
            {
                "id": "333333333333333333",
                "name": "b",
                "user": {"id": "222222222222222222"},
                "reference_tag": {"id": "111111111111111111"},
            },
        ]
    ).encode()
    db = SimpleNamespace(
        existing_ids=AsyncMock(return_value={111111111111111111}),
        import_tags=AsyncMock(return_value=["a", "b"]),
    )
    bot = SimpleNamespace(
        db=db, http=None, session=None, max_media_bytes=10, import_limits=transfer.ImportLimits()
    )
    report = await transfer.import_tags(bot, 9, data)
    entries = db.import_tags.await_args.args[1]
    assert entries[0]["id"] != 111111111111111111
    assert entries[1]["reference_id"] == entries[0]["id"]
    assert (report.imported, report.skipped, report.invalid) == (2, 0, 0)


def test_groups_round_trip():
    group = tag_row(id=444444444444444444, name="cats", content="", is_group=True)
    member = tag_row()
    _, data = transfer.export_payload(
        9, [group, member], {}, {}, {444444444444444444: [111111111111111111]}
    )
    report = transfer.ImportReport()
    entries = transfer.parse_entries(data, report)
    assert entries[0]["is_group"] and entries[0]["members"] == [111111111111111111]
    assert not entries[1]["is_group"] and entries[1]["members"] == []
    owner = {"id": "222222222222222222"}
    bad = json.dumps(
        [
            {"name": "x", "content": "text", "user": owner, transfer.GROUP_KEY: []},
            {"name": "y", "user": owner, transfer.GROUP_KEY: ["nope"]},
        ]
    ).encode()
    assert transfer.parse_entries(bad, report) == []


async def test_import_remaps_group_members():
    data = json.dumps(
        [
            {
                "id": "111111111111111111",
                "name": "a",
                "content": "x",
                "user": {"id": "222222222222222222"},
            },
            {
                "id": "333333333333333333",
                "name": "g",
                "content": "",
                "user": {"id": "222222222222222222"},
                transfer.GROUP_KEY: ["111111111111111111"],
            },
        ]
    ).encode()
    db = SimpleNamespace(
        existing_ids=AsyncMock(return_value={111111111111111111}),
        import_tags=AsyncMock(return_value=["a", "g"]),
    )
    bot = SimpleNamespace(
        db=db, http=None, session=None, max_media_bytes=10, import_limits=transfer.ImportLimits()
    )
    await transfer.import_tags(bot, 9, data)
    entries = db.import_tags.await_args.args[1]
    assert entries[1]["members"] == [entries[0]["id"]] != [111111111111111111]


async def test_import_for_one_owner_skips_other_tags_before_downloading(monkeypatch):
    download = AsyncMock(return_value=b"png")
    monkeypatch.setattr(transfer, "download", download)
    monkeypatch.setattr(transfer, "refresh_urls", AsyncMock(return_value={}))
    mine, theirs = "222222222222222222", "555555555555555555"
    data = json.dumps(
        [
            {"name": "mine", "content": "x", "user": {"id": mine}},
            {"name": "theirs", "content": f"{{attach:{URL}}}", "user": {"id": theirs}},
        ]
    ).encode()
    db = SimpleNamespace(
        existing_ids=AsyncMock(return_value=set()),
        import_tags=AsyncMock(return_value=["mine"]),
    )
    bot = SimpleNamespace(
        db=db, http=None, session=None, max_media_bytes=10, import_limits=transfer.ImportLimits()
    )
    report = await transfer.import_tags(bot, 9, data, int(mine))
    assert [entry["name"] for entry in db.import_tags.await_args.args[1]] == ["mine"]
    assert (report.imported, report.not_owned) == (1, 1)
    download.assert_not_awaited()


async def test_build_and_import_structured_zip_round_trip():
    tag_id = 111111111111111111
    alias_id = 333333333333333333
    group_id = 444444444444444444
    main_tag = tag_row(id=tag_id, name="hello", content="{attach:cat.png}", is_group=False)
    alias = tag_row(
        id=alias_id,
        name="hey",
        content="",
        reference_id=tag_id,
        reference_name="hello",
        reference_owner_id=222222222222222222,
        is_group=False,
    )
    group = tag_row(id=group_id, name="cats", content="", is_group=True)
    files = {tag_id: {"cat.png": b"\x89PNGrawbytes"}}
    groups = {group_id: [tag_id]}
    variables = {
        tag_id: [
            {
                "tag_id": tag_id,
                "scope": "server",
                "storage_id": 999999999999999999,
                "name": "counter",
                "value": "42",
            }
        ]
    }
    filename, archive_bytes = transfer.build_export_zip(
        999999999999999999, [main_tag, alias, group], files, groups, variables
    )
    assert filename == "server-999999999999999999-export-3-tags.zip"
    assert transfer.is_zip_data(archive_bytes)
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
        assert set(zf.namelist()) == {
            "tags.json",
            "variables.json",
            f"files/{tag_id}/cat.png",
        }
        assert zf.read(f"files/{tag_id}/cat.png") == b"\x89PNGrawbytes"

    db = SimpleNamespace(
        existing_ids=AsyncMock(return_value={tag_id}),
        import_tags=AsyncMock(return_value=["hello", "hey", "cats"]),
    )
    bot = SimpleNamespace(
        db=db,
        http=None,
        session=None,
        max_media_bytes=1024,
        import_limits=transfer.ImportLimits(),
    )
    report = await transfer.import_tags(bot, 888888888888888888, archive_bytes)
    assert (report.imported, report.skipped, report.invalid) == (3, 0, 0)
    entries = db.import_tags.await_args.args[1]
    assert entries[0]["id"] != tag_id
    assert entries[0]["files"] == {"cat.png": b"\x89PNGrawbytes"}
    assert entries[0]["variables"] == [
        {
            "scope": "server",
            "storage_id": 999999999999999999,
            "name": "counter",
            "value": "42",
        }
    ]
    assert entries[1]["reference_id"] == entries[0]["id"]
    assert entries[2]["members"] == [entries[0]["id"]]


def test_export_guild_zips_splits_and_omits_oversized_files():
    guild_id = 999999999999999999
    # Incompressible bytes so ZIP compression doesn't collapse file sizes.
    rng = random.Random(1)
    blob_a = rng.randbytes(4000)
    blob_b = rng.randbytes(4000)
    huge = rng.randbytes(9000)

    t1 = tag_row(id=111111111111111111, name="one", content="{attach:a.bin}", is_group=False)
    a1 = tag_row(
        id=222222222222222222,
        name="one_alias",
        content="",
        reference_id=t1["id"],
        reference_name="one",
        reference_owner_id=t1["owner_id"],
        is_group=False,
    )
    t2 = tag_row(id=333333333333333333, name="two", content="{attach:b.bin}", is_group=False)
    t3 = tag_row(id=444444444444444444, name="big", content="{attach:huge.bin}", is_group=False)

    archive = transfer.export_guild_zips(
        guild_id,
        [t1, a1, t2, t3],
        {t1["id"]: {"a.bin": blob_a}, t2["id"]: {"b.bin": blob_b}, t3["id"]: {"huge.bin": huge}},
        {},
        {},
        max_bytes=6000,
    )
    assert len(archive.parts) >= 2
    assert all(len(part_bytes) <= 6000 for _, part_bytes in archive.parts)
    assert archive.tag_count == 4
    assert archive.file_count == 2
    assert archive.oversized_files == [("big", "huge.bin", 9000)]

    # Verify alias stayed in the same ZIP part as its target.
    parts_names = []
    for _, part_bytes in archive.parts:
        with zipfile.ZipFile(io.BytesIO(part_bytes)) as zf:
            payload = json.loads(zf.read("tags.json"))
            parts_names.append({item["name"] for item in payload["tags"]})
    assert any({"one", "one_alias"} <= names for names in parts_names)


async def test_import_plain_zipped_json_and_security_guards():
    # Plain JSON export zipped up manually by a user imports cleanly.
    plain_json = json.dumps(
        {
            "tags": [
                {
                    "id": "111111111111111111",
                    "name": "zipped",
                    "content": "hello",
                    "user": {"id": "222222222222222222"},
                }
            ]
        }
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("tags-exported-1-1.json", plain_json)
    db = SimpleNamespace(
        existing_ids=AsyncMock(return_value=set()),
        import_tags=AsyncMock(return_value=["zipped"]),
    )
    bot = SimpleNamespace(
        db=db,
        http=None,
        session=None,
        max_media_bytes=100,
        import_limits=transfer.ImportLimits(file_bytes=1000, download_bytes=1000),
    )
    report = await transfer.import_tags(bot, 9, buf.getvalue())
    assert report.imported == 1

    # Corrupt ZIP is rejected cleanly.
    with pytest.raises(transfer.TransferError, match="error.import_json"):
        await transfer.import_tags(bot, 9, b"PK\x03\x04corrupt")

    # Path traversal in uglytags_files is marked invalid.
    traversal_buf = io.BytesIO()
    with zipfile.ZipFile(traversal_buf, "w") as zf:
        zf.writestr(
            "tags.json",
            json.dumps(
                {
                    "tags": [
                        {
                            "name": "evil",
                            "content": "x",
                            "user": {"id": "222222222222222222"},
                            transfer.FILES_KEY: [{"filename": "a.txt", "path": "../secret.txt"}],
                        }
                    ]
                }
            ),
        )
    db.import_tags = AsyncMock(return_value=[])
    report = await transfer.import_tags(bot, 9, traversal_buf.getvalue())
    assert (report.imported, report.invalid) == (0, 1)

    # Zip bomb exceeding uncompressed budget is rejected.
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("tags.json", " " * 2000)
    with pytest.raises(transfer.TransferError, match="error.import_zip_size"):
        await transfer.import_tags(bot, 9, bomb_buf.getvalue())

    # Non-owned tags in a structured ZIP do not read their files when owner_id is set.
    scoped_buf = io.BytesIO()
    with zipfile.ZipFile(scoped_buf, "w") as zf:
        zf.writestr(
            "tags.json",
            json.dumps(
                {
                    "tags": [
                        {
                            "id": "111111111111111111",
                            "name": "mine",
                            "content": "ok",
                            "user": {"id": "222222222222222222"},
                        },
                        {
                            "id": "333333333333333333",
                            "name": "theirs",
                            "content": "ok",
                            "user": {"id": "555555555555555555"},
                            transfer.FILES_KEY: [{"filename": "x.bin", "path": "files/3/x.bin"}],
                        },
                    ]
                }
            ),
        )
        zf.writestr("files/3/x.bin", b"0" * 5000)
    db.import_tags = AsyncMock(return_value=["mine"])
    report = await transfer.import_tags(bot, 9, scoped_buf.getvalue(), owner_id=222222222222222222)
    assert (report.imported, report.not_owned) == (1, 1)
