from __future__ import annotations

import base64
import hashlib
import os
import sqlite3
import struct
import sys
import zlib
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pyiosbackup import Backup as ReferenceBackup

from fixtures import (ALICE, BOB_LID, BOB_PN, GROUP, ME, PASSWORD, UDID, make_backup, make_chatstorage, make_media,
                      make_msgstore)
from wamove.android import crypt15, msgstore
from wamove.cli import main
from wamove.ios import chatstorage, thumbs
from wamove.ios.backup import CHATSTORAGE, DIRECTORY, WA_DOMAIN, Backup, BackupError, file_id, mbfile

KEY = "0123456789abcdef" * 4


def encrypt_crypt15(plain: bytes, trailer: bytes = b"") -> bytes:
    iv = os.urandom(16)
    header = bytes([0x08, 0x01, 0x1A, 18, 0x0A, 16]) + iv
    body = AESGCM(crypt15.derive_aes_key(crypt15.parse_key(KEY))).encrypt(iv, zlib.compress(plain), None)
    return bytes([len(header)]) + header + body + trailer


def test_crypt15_roundtrip(tmp_path: Path) -> None:
    make_msgstore(tmp_path / "msgstore.db")
    plain = (tmp_path / "msgstore.db").read_bytes()
    for trailer in (b"", os.urandom(16)):
        assert crypt15.decrypt(encrypt_crypt15(plain, trailer), crypt15.parse_key(KEY)) == plain
    with pytest.raises(crypt15.Crypt15Error):
        crypt15.decrypt(encrypt_crypt15(plain), crypt15.parse_key("f" * 64))
    with pytest.raises(crypt15.Crypt15Error):
        crypt15.parse_key("1234")


def test_parse_msgstore(tmp_path: Path) -> None:
    make_msgstore(tmp_path / "msgstore.db")
    archive = msgstore.parse(tmp_path / "msgstore.db", {"61400000002": "Alice Example"})
    chats = {c.jid: c for c in archive.chats}
    assert set(chats) == {ALICE, GROUP, BOB_PN}
    assert chats[BOB_PN].lid == BOB_LID
    assert archive.lids[BOB_PN] == BOB_LID
    assert chats[ALICE].name == "Alice Example"
    assert [m.key_id for m in chats[ALICE].messages] == ["K100", "K101", "K102", "K103", "K104", "K105", "K108",
                                                         "K109"]
    assert chats[ALICE].messages[3].kind.value == "voice"
    group = chats[GROUP]
    assert group.name == "Family"
    assert [m.sender_jid for m in group.messages] == [ALICE, BOB_PN, None]
    assert {p.jid for p in group.participants} == {ME, ALICE, BOB_PN}
    assert [(m.key_id, m.kind.value) for m in chats[BOB_PN].messages] == [("K114", "text"), ("K117", "unknown")]


def test_parse_msgstore_merges_hd_copies(tmp_path: Path) -> None:
    make_msgstore(tmp_path / "msgstore.db")
    conn = sqlite3.connect(tmp_path / "msgstore.db")
    conn.executescript("""
        CREATE TABLE message_association (_id INTEGER PRIMARY KEY AUTOINCREMENT, child_message_row_id INTEGER NOT NULL,
                                          parent_message_row_id INTEGER NOT NULL, association_type INTEGER NOT NULL);
        INSERT INTO message VALUES (130, 10, 0, 'K130', 2, 0, 1726000003500, 1, NULL, 0);
        INSERT INTO message VALUES (131, 10, 0, 'K131', 2, 0, 1726000020000, 3, NULL, 0);
        INSERT INTO message VALUES (132, 10, 0, 'K132', 2, 0, 1726000090000, 3, NULL, 0);
        INSERT INTO message_media VALUES (130, 10, 'Media/WhatsApp Images/IMG-001-HD.jpg', 40, 'image/jpeg',
                                          NULL, NULL, 2048, 1536);
        INSERT INTO message_media VALUES (131, 10, 'Media/WhatsApp Video/VID-002.mp4', 50, 'video/mp4',
                                          NULL, 5, 464, 832);
        INSERT INTO message_media VALUES (132, 10, NULL, 0, 'video/mp4', NULL, 5, 720, 1280);
        INSERT INTO message_association (child_message_row_id, parent_message_row_id, association_type)
            VALUES (130, 102, 12), (132, 131, 7);
    """)
    conn.close()
    messages = {m.key_id: m for m in next(c for c in msgstore.parse(tmp_path / "msgstore.db").chats
                                          if c.jid == ALICE).messages}
    assert "K130" not in messages and "K132" not in messages
    assert messages["K102"].media.android_path == "Media/WhatsApp Images/IMG-001-HD.jpg"
    assert messages["K102"].media.caption == "look at this"
    assert messages["K131"].media.android_path == "Media/WhatsApp Video/VID-002.mp4"


def test_parse_msgstore_skips_group_notices_without_sender(tmp_path: Path) -> None:
    make_msgstore(tmp_path / "msgstore.db")
    conn = sqlite3.connect(tmp_path / "msgstore.db")
    conn.execute("INSERT INTO message VALUES (150, 11, 0, 'K150', NULL, 0, 1726000010500, 0, 'Family 2.0', 0)")
    conn.commit()
    conn.close()
    group = next(c for c in msgstore.parse(tmp_path / "msgstore.db").chats if c.jid == GROUP)
    assert "K150" not in [m.key_id for m in group.messages]
    assert [m.key_id for m in group.messages] == ["K110", "K111", "K112"]


def test_parse_msgstore_moves_video_notes(tmp_path: Path) -> None:
    make_msgstore(tmp_path / "msgstore.db")
    conn = sqlite3.connect(tmp_path / "msgstore.db")
    conn.execute("INSERT INTO message VALUES (170, 10, 0, 'K170', 2, 0, 1726000030000, 81, NULL, 0)")
    conn.execute("INSERT INTO message VALUES (171, 10, 1, 'K171', NULL, 0, 1726000031000, 28, NULL, 0)")
    conn.execute("INSERT INTO message_media VALUES (170, 10, 'Media/WhatsApp Video Notes/202452/PTV-001.mp4', "
                 "9, 'video/mp4', NULL, 4, 480, 480)")
    conn.execute("INSERT INTO message_media VALUES (171, 10, 'Media/WhatsApp Video/Private/null-WA0001.mp4', "
                 "9, 'video/mp4', NULL, 12, 1080, 1080)")
    conn.commit()
    conn.close()
    archive = msgstore.parse(tmp_path / "msgstore.db")
    messages = {m.key_id: m for m in next(c for c in archive.chats if c.jid == ALICE).messages}
    assert messages["K170"].kind.value == "video note" and messages["K171"].kind.value == "video note"
    assert messages["K170"].media.android_path.endswith("PTV-001.mp4")
    make_media(tmp_path / "Media")
    for name in ("WhatsApp Video Notes/202452/PTV-001.mp4", "WhatsApp Video/Private/null-WA0001.mp4"):
        (tmp_path / "Media" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "Media" / name).write_bytes(b"\x00\x00\x00\x18ftypmp42")
    make_chatstorage(tmp_path / CHATSTORAGE)
    writer = chatstorage.Writer(tmp_path / CHATSTORAGE, archive.lids)
    writer.import_archive(archive, tmp_path / "Media")
    writer.close()
    conn = sqlite3.connect(tmp_path / CHATSTORAGE)
    rows = conn.execute("SELECT m.ZMESSAGETYPE, m.ZMEDIASECTIONID, i.ZMEDIALOCALPATH FROM ZWAMESSAGE m JOIN ZWAMEDIAITEM i "
                        "ON i.Z_PK = m.ZMEDIAITEM WHERE m.ZSTANZAID IN ('K170', 'K171')").fetchall()
    conn.close()
    assert len(rows) == 2 and all(t == 54 and section and path.endswith(".mp4") for t, section, path in rows)


def import_fixture(tmp_path: Path) -> tuple[Path, chatstorage.Report]:
    make_msgstore(tmp_path / "msgstore.db")
    make_media(tmp_path / "Media")
    make_chatstorage(tmp_path / CHATSTORAGE)
    archive = msgstore.parse(tmp_path / "msgstore.db")
    writer = chatstorage.Writer(tmp_path / CHATSTORAGE, archive.lids)
    report = writer.import_archive(archive, tmp_path / "Media")
    writer.close()
    return tmp_path / CHATSTORAGE, report


def test_documents_and_links_are_written_like_whatsapp(tmp_path: Path) -> None:
    make_msgstore(tmp_path / "msgstore.db")
    conn = sqlite3.connect(tmp_path / "msgstore.db")
    conn.execute("INSERT INTO message VALUES (140, 10, 0, 'K140', 2, 0, 1726000009700, 0, "
                 "'look: https://example.com/a?b=1, and www.example.org.', 0)")
    conn.commit()
    conn.close()
    make_media(tmp_path / "Media")
    make_chatstorage(tmp_path / CHATSTORAGE)
    conn = sqlite3.connect(tmp_path / CHATSTORAGE)
    conn.execute("CREATE TABLE ZWAMESSAGEDATAITEM (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, Z_OPT INTEGER, "
                 "ZINDEX INTEGER, ZOWNSTHUMBNAIL INTEGER, ZTYPE INTEGER, ZMESSAGE INTEGER, ZDATE TIMESTAMP, "
                 "ZCHATJID VARCHAR, ZCONTENT1 VARCHAR, ZCONTENT2 VARCHAR, ZMATCHEDTEXT VARCHAR, ZSECTIONID VARCHAR, "
                 "ZSENDERJID VARCHAR, ZSUMMARY VARCHAR, ZTHUMBNAILPATH VARCHAR, ZTITLE VARCHAR)")
    conn.execute("INSERT INTO Z_PRIMARYKEY VALUES (10, 'WAMessageDataItem', 0, 0)")
    conn.commit()
    conn.close()
    archive = msgstore.parse(tmp_path / "msgstore.db")
    writer = chatstorage.Writer(tmp_path / CHATSTORAGE, archive.lids)
    writer.import_archive(archive, tmp_path / "Media")
    writer.close()
    conn = sqlite3.connect(tmp_path / CHATSTORAGE)
    text, section, title, columns = conn.execute(
        "SELECT m.ZTEXT, m.ZMEDIASECTIONID, i.ZTITLE, i.* FROM ZWAMESSAGE m JOIN ZWAMEDIAITEM i "
        "ON i.Z_PK = m.ZMEDIAITEM WHERE m.ZSTANZAID='K109'").fetchone()[:4]
    assert text == "report.pdf" and section.startswith("doc-") and title is None
    photo_section = conn.execute("SELECT ZMEDIASECTIONID FROM ZWAMESSAGE WHERE ZSTANZAID='K102'").fetchone()[0]
    assert not photo_section.startswith("doc-")
    flags = dict(conn.execute("SELECT ZSTANZAID, ZFLAGS FROM ZWAMESSAGE WHERE ZSTANZAID IN ('K140', 'K100')"))
    assert flags["K140"] & chatstorage.LINK_FLAG and not flags["K100"] & chatstorage.LINK_FLAG
    links = conn.execute("SELECT d.ZINDEX, d.ZCONTENT1, d.ZMATCHEDTEXT, d.ZCHATJID, d.ZSECTIONID, m.ZCHATSESSION "
                         "FROM ZWAMESSAGEDATAITEM d JOIN ZWAMESSAGE m ON m.Z_PK = d.ZMESSAGE").fetchall()
    assert len(links) == 2
    assert [(i, c, t) for i, c, t, *_ in links] == [(0, "https://example.com/a?b=1", "https://example.com/a?b=1"),
                                                     (1, "http://www.example.org", "www.example.org")]
    assert all(chat == f"p{session}" and section for *_, chat, section, session in links)
    conn.close()


def test_parallel_media_preparation_matches_one_core(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    results = []
    for jobs in ("1", "8"):
        monkeypatch.setenv("WAMOVE_JOBS", jobs)
        root = tmp_path / jobs
        root.mkdir()
        make_msgstore(root / "msgstore.db")
        make_media(root / "Media")
        write_png(root / "Media" / "WhatsApp Images" / "IMG-001.jpg", 300, 200)
        make_chatstorage(root / CHATSTORAGE)
        (root / "thumbs").mkdir()
        archive = msgstore.parse(root / "msgstore.db")
        writer = chatstorage.Writer(root / CHATSTORAGE, archive.lids)
        report = writer.import_archive(archive, root / "Media", root / "thumbs")
        writer.close()
        conn = sqlite3.connect(root / CHATSTORAGE)
        rows = conn.execute("SELECT ZMEDIALOCALPATH, ZXMPPTHUMBPATH, ZVCARDNAME, ZLATITUDE, ZLONGITUDE "
                            "FROM ZWAMEDIAITEM ORDER BY Z_PK").fetchall()
        conn.close()
        made = {Path(f.source).name: Path(f.source).read_bytes() for f in report.media_files
                if f.relative_path.endswith(".thumb")}
        results.append((rows, made, report.thumbnails))
    assert results[0] == results[1] and results[0][2] == 1


def test_voice_notes_and_contact_cards_match_whatsapp(tmp_path: Path) -> None:
    make_msgstore(tmp_path / "msgstore.db")
    make_media(tmp_path / "Media")
    make_chatstorage(tmp_path / CHATSTORAGE)
    archive = msgstore.parse(tmp_path / "msgstore.db")
    writer = chatstorage.Writer(tmp_path / CHATSTORAGE, archive.lids)
    writer.import_archive(archive, tmp_path / "Media")
    writer.close()
    conn = sqlite3.connect(tmp_path / CHATSTORAGE)
    voice = conn.execute("SELECT m.ZMEDIASECTIONID, i.ZMEDIAORIGIN FROM ZWAMESSAGE m JOIN ZWAMEDIAITEM i "
                         "ON i.Z_PK = m.ZMEDIAITEM WHERE m.ZSTANZAID='K103'").fetchone()
    assert voice == (None, chatstorage.VOICE_ORIGIN)
    card = conn.execute("SELECT m.ZTEXT, i.ZTITLE, i.ZVCARDNAME, i.ZMOVIEDURATION FROM ZWAMESSAGE m "
                        "JOIN ZWAMEDIAITEM i ON i.Z_PK = m.ZMEDIAITEM WHERE m.ZSTANZAID='K105'").fetchone()
    assert card == (None, None, "Bob Example", 1)
    conn.close()


def _decode(data: bytes) -> list[tuple[int, object]]:
    fields, i = [], 0

    def varint() -> int:
        nonlocal i
        value = shift = 0
        while True:
            byte = data[i]
            i += 1
            value |= (byte & 0x7F) << shift
            shift += 7
            if byte < 0x80:
                return value
    while i < len(data):
        key = varint()
        if key & 7 == 0:
            fields.append((key >> 3, varint()))
        elif key & 7 == 1:
            fields.append((key >> 3, struct.unpack("<d", data[i:i + 8])[0]))
            i += 8
        else:
            size = varint()
            fields.append((key >> 3, data[i:i + size]))
            i += size
    return fields


def test_replies_store_the_quoted_message_like_whatsapp(tmp_path: Path) -> None:
    make_msgstore(tmp_path / "msgstore.db")
    conn = sqlite3.connect(tmp_path / "msgstore.db")
    conn.executescript("""
        CREATE TABLE message_quoted (message_row_id INTEGER PRIMARY KEY, chat_row_id INTEGER,
            parent_message_chat_row_id INTEGER, from_me INTEGER, sender_jid_row_id INTEGER, key_id TEXT,
            timestamp INTEGER, message_type INTEGER, text_data TEXT);
        CREATE TABLE message_quoted_media (message_row_id INTEGER PRIMARY KEY, file_path TEXT, file_size INTEGER,
            mime_type TEXT, file_length INTEGER, width INTEGER, height INTEGER, file_hash TEXT,
            media_duration INTEGER, thumbnail BLOB, media_caption TEXT, media_name TEXT);
        INSERT INTO message VALUES (160, 10, 1, 'K160', NULL, 0, 1726000020000, 0, 'replying to alice', 0);
        INSERT INTO message VALUES (161, 10, 0, 'K161', 2, 0, 1726000021000, 0, 'about your photo', 0);
        INSERT INTO message VALUES (162, 11, 1, 'K162', NULL, 0, 1726000022000, 0, 'nice sticker', 0);
        INSERT INTO message_quoted VALUES (160, 10, 10, 0, 0, 'K100', 1726000001000, 0, 'hi from alice');
        INSERT INTO message_quoted VALUES (161, 10, 10, 1, 0, 'K101', 1726000002000, 1, NULL);
        INSERT INTO message_quoted VALUES (162, 11, 11, 0, 3, 'K163', 1726000011500, 20, NULL);
        INSERT INTO message_quoted_media VALUES (161, NULL, 0, 'image/jpeg', 5000, 640, 480,
            'n4bQgYhMfWWaL+qgxVrQFaO/TxsrC4Is0V1sFbDwCgg=', 0, X'FFD8FFE0', 'sunset', NULL);
        INSERT INTO message_quoted_media VALUES (162, NULL, 0, 'image/webp', 900, 512, 512, NULL, 0, NULL, NULL, NULL);
    """)
    conn.commit()
    conn.close()
    make_media(tmp_path / "Media")
    make_chatstorage(tmp_path / CHATSTORAGE)
    conn = sqlite3.connect(tmp_path / CHATSTORAGE)
    conn.execute("ALTER TABLE ZWAMEDIAITEM ADD COLUMN ZMETADATA BLOB")
    conn.commit()
    conn.close()
    archive = msgstore.parse(tmp_path / "msgstore.db")
    writer = chatstorage.Writer(tmp_path / CHATSTORAGE, archive.lids)
    writer.own_jid = "999@lid"
    report = writer.import_archive(archive, tmp_path / "Media")
    writer.close()
    assert report.quotes == 3
    conn = sqlite3.connect(tmp_path / CHATSTORAGE)
    meta = dict(conn.execute("SELECT m.ZSTANZAID, i.ZMETADATA FROM ZWAMESSAGE m JOIN ZWAMEDIAITEM i "
                             "ON i.Z_PK = m.ZMEDIAITEM WHERE m.ZSTANZAID IN ('K160', 'K161', 'K162')"))
    peer = conn.execute("SELECT ZTOJID FROM ZWAMESSAGE WHERE ZSTANZAID='K160'").fetchone()[0]
    conn.close()
    text = dict(_decode(meta["K160"]))
    assert text[5] == b"K100" and text[6] == peer.encode() and _decode(text[19]) == [(1, b"hi from alice")]
    photo = dict(_decode(meta["K161"]))
    assert photo[5] == b"K101" and photo[6] == b"999@lid"
    (number, body), = _decode(photo[19])
    image = _decode(body)
    assert number == 3 and [f for f, _ in image] == [2, 3, 4, 5, 6, 7, 16, 31]
    assert dict(image)[3] == b"sunset" and dict(image)[16] == b"\xff\xd8\xff\xe0" and len(dict(image)[4]) == 32
    sticker = dict(_decode(meta["K162"]))
    assert sticker[5] == b"K163" and sticker[6] in (BOB_PN.encode(), BOB_LID.encode())
    (number, body), = _decode(sticker[19])
    assert number == 26 and dict(_decode(body))[5] == b"image/webp"


def test_media_file_names_are_stable_across_builds(tmp_path: Path) -> None:
    (tmp_path / "first").mkdir()
    (tmp_path / "second").mkdir()
    first = sorted(f.relative_path for f in import_fixture(tmp_path / "first")[1].media_files)
    second = sorted(f.relative_path for f in import_fixture(tmp_path / "second")[1].media_files)
    assert first and first == second
    assert len(set(first)) == len(first)


def test_writer(tmp_path: Path) -> None:
    database, report = import_fixture(tmp_path)
    assert chatstorage.verify(database) == []
    assert report.messages_skipped == 1
    assert report.messages_written == 12
    assert report.sessions_reused == 2
    assert report.sessions_created == 1
    assert report.media_linked == 4
    assert report.media_missing == 1
    conn = sqlite3.connect(database)
    paths = [r[0] for r in conn.execute("SELECT ZMEDIALOCALPATH FROM ZWAMEDIAITEM WHERE ZMEDIALOCALPATH IS NOT NULL")]
    assert paths and all(p.startswith(f"Media/{ALICE}/") for p in paths)
    assert all(f.relative_path.startswith("Message/Media/") for f in report.media_files)
    for (session,) in conn.execute("SELECT DISTINCT ZCHATSESSION FROM ZWAMESSAGE").fetchall():
        rows = conn.execute("SELECT ZSORT, ZMESSAGEDATE FROM ZWAMESSAGE WHERE ZCHATSESSION=? ORDER BY ZSORT",
                            (session,)).fetchall()
        assert [r[0] for r in rows] == list(range(1, len(rows) + 1))
        assert [r[1] for r in rows] == sorted(r[1] for r in rows)
    counters = dict(conn.execute("SELECT Z_PK, ZMESSAGECOUNTER FROM ZWACHATSESSION"))
    assert counters == {1: 8, 2: 3, 3: 2}
    hashed = conn.execute("SELECT i.ZVCARDNAME FROM ZWAMESSAGE m JOIN ZWAMEDIAITEM i ON i.Z_PK = m.ZMEDIAITEM "
                          "WHERE m.ZSTANZAID='K102'").fetchone()[0]
    assert hashed == base64.b64encode(hashlib.sha256(b"\xff\xd8jpegdata!!").digest()).decode()
    bob = conn.execute("SELECT ZGROUPMEMBER FROM ZWAMESSAGE WHERE ZSTANZAID='K111'").fetchone()[0]
    assert bob == 1
    assert conn.execute("SELECT COUNT(*) FROM ZWAGROUPMEMBER WHERE ZMEMBERJID LIKE '%61400000003%'").fetchone()[0] == 0
    bob_session = conn.execute("SELECT ZCONTACTJID, ZCONTACTIDENTIFIER FROM ZWACHATSESSION WHERE Z_PK=3").fetchone()
    assert bob_session == (BOB_LID, BOB_PN)
    caption = conn.execute("SELECT i.ZTITLE, i.ZVCARDSTRING, m.ZTEXT FROM ZWAMESSAGE m JOIN ZWAMEDIAITEM i "
                           "ON i.Z_PK = m.ZMEDIAITEM WHERE m.ZSTANZAID='K102'").fetchone()
    assert caption == ("look at this", "image/jpeg", None)
    gallery_sections = dict(conn.execute(
        "SELECT ZSTANZAID, ZMEDIASECTIONID FROM ZWAMESSAGE WHERE ZSTANZAID IN ('K102', 'K108')"))
    assert gallery_sections == {"K102": "2024-09", "K108": None}
    sticker_path = conn.execute(
        "SELECT i.ZMEDIALOCALPATH FROM ZWAMESSAGE m JOIN ZWAMEDIAITEM i ON i.Z_PK=m.ZMEDIAITEM "
        "WHERE m.ZSTANZAID='K108'").fetchone()[0]
    assert sticker_path.endswith(".webp")
    maxima = dict(conn.execute("SELECT Z_NAME, Z_MAX FROM Z_PRIMARYKEY"))
    assert maxima["WAMessage"] == conn.execute("SELECT MAX(Z_PK) FROM ZWAMESSAGE").fetchone()[0]
    conn.close()
    again = chatstorage.Writer(database, msgstore.parse(tmp_path / "msgstore.db").lids)
    report = again.import_archive(msgstore.parse(tmp_path / "msgstore.db"), tmp_path / "Media")
    again.close()
    assert report.messages_written == 0


def write_png(path: Path, width: int, height: int) -> None:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\x00" + b"\xcc\x33\x66" * width for _ in range(height))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


@pytest.mark.skipif(sys.platform != "darwin", reason="thumbnails use sips")
def test_image_thumbnail(tmp_path: Path) -> None:
    make_msgstore(tmp_path / "msgstore.db")
    make_media(tmp_path / "Media")
    write_png(tmp_path / "Media" / "WhatsApp Images" / "IMG-001.jpg", 300, 200)
    make_chatstorage(tmp_path / CHATSTORAGE)
    (tmp_path / "thumbs").mkdir()
    archive = msgstore.parse(tmp_path / "msgstore.db")
    writer = chatstorage.Writer(tmp_path / CHATSTORAGE, archive.lids)
    report = writer.import_archive(archive, tmp_path / "Media", tmp_path / "thumbs")
    writer.close()
    assert report.thumbnails == 1
    thumb = next(f for f in report.media_files if f.relative_path.endswith(".thumb"))
    assert Path(thumb.source).read_bytes()[:3] == b"\xff\xd8\xff"
    assert thumbs.dimensions(thumb.source) == (72, 72)
    conn = sqlite3.connect(tmp_path / CHATSTORAGE)
    item = conn.execute("SELECT i.ZMEDIALOCALPATH, i.ZXMPPTHUMBPATH, i.ZLATITUDE, i.ZLONGITUDE FROM ZWAMESSAGE m "
                        "JOIN ZWAMEDIAITEM i ON i.Z_PK = m.ZMEDIAITEM WHERE m.ZSTANZAID='K102'").fetchone()
    conn.close()
    assert item[1] == item[0].rsplit(".", 1)[0] + ".thumb"
    assert "Message/" + item[1] == thumb.relative_path
    assert (item[2], item[3]) == (480, 640)


@pytest.mark.parametrize("password", [None, PASSWORD])
def test_seal_databases_adds_empty_side_files(tmp_path: Path, password: str | None) -> None:
    make_chatstorage(tmp_path / CHATSTORAGE)
    folder = make_backup(tmp_path / "backup" / UDID, tmp_path / CHATSTORAGE, password)
    database = tmp_path / "db.sqlite"
    database.write_bytes(b"SQLite format 3\x00" + os.urandom(2000))
    live_wal = tmp_path / "live.wal"
    live_wal.write_bytes(os.urandom(500))
    with Backup(folder, password) as target:
        target.put("ContactsV2.sqlite", database)
        target.put("statusDB/Status.sqlite", database)
        target.put("statusDB/Status.sqlite-wal", live_wal)
        expected = sum(target.get(name + suffix) is None
                       for name in (CHATSTORAGE, "ContactsV2.sqlite", "statusDB/Status.sqlite")
                       for suffix in ("-wal", "-shm"))
        assert target.seal_databases() == expected
        assert target.seal_databases() == 0
        assert target.check() == []
    with Backup(folder, password) as reopened:
        out = tmp_path / "out"
        for name in (CHATSTORAGE, "ContactsV2.sqlite", "statusDB/Status.sqlite"):
            for suffix in ("-wal", "-shm"):
                assert reopened.read(name + suffix, out)
                if name + suffix != "statusDB/Status.sqlite-wal":
                    assert out.read_bytes() == b""
        assert reopened.read("statusDB/Status.sqlite-wal", out) and out.read_bytes() == live_wal.read_bytes()


@pytest.mark.parametrize("password", [None, PASSWORD])
def test_put_many_on_several_threads(tmp_path: Path, password: str | None) -> None:
    make_chatstorage(tmp_path / CHATSTORAGE)
    folder = make_backup(tmp_path / "backup" / UDID, tmp_path / CHATSTORAGE, password)
    sources = []
    for i in range(40):
        source = tmp_path / f"file{i}.jpg"
        source.write_bytes(os.urandom(1000 + i * 37))
        sources.append((f"Message/Media/{BOB_LID}/{i % 16:x}/{i % 7}/F{i}.jpg", source))
    seen = []
    with Backup(folder, password) as target:
        target.put_many(sources, workers=8, progress=lambda done, total: seen.append((done, total)))
        assert target.check() == []
    assert seen[-1] == (40, 40)
    reference = ReferenceBackup.from_path(folder, password or "")
    for relative, source in sources:
        assert reference.get_entry_by_domain_and_path(WA_DOMAIN, relative).read_bytes() == source.read_bytes()


@pytest.mark.parametrize("password", [None, PASSWORD])
def test_backup_put_and_read(tmp_path: Path, password: str | None) -> None:
    make_chatstorage(tmp_path / CHATSTORAGE)
    folder = make_backup(tmp_path / "backup" / UDID, tmp_path / CHATSTORAGE, password)
    media = tmp_path / "photo.jpg"
    media.write_bytes(os.urandom(5000))
    replacement = tmp_path / "replacement.sqlite"
    replacement.write_bytes(b"SQLite format 3\x00" + os.urandom(3000))
    relative = f"Message/Media/{BOB_LID}/A/B/PHOTO.jpg"
    with Backup(folder, password) as target:
        copy = tmp_path / "copy.sqlite"
        assert target.read(CHATSTORAGE, copy)
        assert copy.read_bytes() == (tmp_path / CHATSTORAGE).read_bytes()
        target.put(relative, media)
        target.put(CHATSTORAGE, replacement)
        assert target.check() == []
    with Backup(folder, password) as reopened:
        for depth in ("Message/Media", f"Message/Media/{BOB_LID}", f"Message/Media/{BOB_LID}/A/B"):
            entry = reopened.get(depth)
            assert entry.flags == DIRECTORY and mbfile(entry.blob)["RelativePath"] == depth
        entry = reopened.get(relative)
        info = mbfile(entry.blob)
        assert info["RelativePath"] == relative and info["Size"] == 5000
        payload = reopened.payload_path(entry.file_id).read_bytes()
        assert ("Digest" in info) == bool(password)
        if password:
            assert info["Digest"] == hashlib.sha1(payload).digest()
        out = tmp_path / "out.jpg"
        assert reopened.read(relative, out) and out.read_bytes() == media.read_bytes()
    reference = ReferenceBackup.from_path(folder, password or "")
    assert reference.get_entry_by_domain_and_path(WA_DOMAIN, relative).read_bytes() == media.read_bytes()
    assert reference.get_entry_by_domain_and_path(WA_DOMAIN, CHATSTORAGE).read_bytes() == replacement.read_bytes()


def test_wrong_password(tmp_path: Path) -> None:
    make_chatstorage(tmp_path / CHATSTORAGE)
    folder = make_backup(tmp_path / UDID, tmp_path / CHATSTORAGE, PASSWORD)
    with pytest.raises(BackupError):
        Backup(folder, "nope")
    with pytest.raises(BackupError):
        Backup(folder, None)


def test_prune(tmp_path: Path) -> None:
    make_chatstorage(tmp_path / CHATSTORAGE)
    folder = make_backup(tmp_path / UDID, tmp_path / CHATSTORAGE, PASSWORD)
    other = file_id("HomeDomain", "Library/Preferences/com.apple.example.plist")
    with Backup(folder, PASSWORD) as target:
        target.prune()
    assert not (folder / other[:2] / other).exists()
    with Backup(folder, PASSWORD) as reopened:
        domains = {r[0] for r in reopened.conn.execute("SELECT DISTINCT domain FROM Files")}
        assert domains == {WA_DOMAIN}
        assert reopened.get(CHATSTORAGE) and reopened.get("") and reopened.check() == []


def test_build_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work = tmp_path / "work"
    (work / "android").mkdir(parents=True)
    make_msgstore(work / "android" / "msgstore.db")
    make_media(work / "android" / "Media")
    make_chatstorage(tmp_path / CHATSTORAGE)
    make_backup(work / "ios" / "pristine" / UDID, tmp_path / CHATSTORAGE, PASSWORD)
    before = (work / "ios" / "pristine" / UDID / "Manifest.db").read_bytes()
    monkeypatch.setenv("WAMOVE_BACKUP_PASSWORD", PASSWORD)
    assert main(["--work", str(work), "build"]) == 0
    assert (work / "ios" / "pristine" / UDID / "Manifest.db").read_bytes() == before
    reference = ReferenceBackup.from_path(work / "ios" / "patched" / UDID, PASSWORD)
    database = tmp_path / "result.sqlite"
    database.write_bytes(reference.get_entry_by_domain_and_path(WA_DOMAIN, CHATSTORAGE).read_bytes())
    assert chatstorage.verify(database) == []
    conn = sqlite3.connect(database)
    assert conn.execute("SELECT COUNT(*) FROM ZWAMESSAGE").fetchone()[0] == 13
    path = conn.execute("SELECT ZMEDIALOCALPATH FROM ZWAMEDIAITEM WHERE ZMEDIALOCALPATH IS NOT NULL").fetchone()[0]
    conn.close()
    assert reference.get_entry_by_domain_and_path(WA_DOMAIN, "Message/" + path).read_bytes()
    assert reference.get_entry_by_domain_and_path(WA_DOMAIN, CHATSTORAGE + "-wal").read_bytes() == b""
    assert reference.get_entry_by_domain_and_path(WA_DOMAIN, CHATSTORAGE + "-shm").read_bytes() == b""
