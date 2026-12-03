"""Image history ledger (#107): store, index, sanitize, guard, GC, delete."""

from __future__ import annotations

import io
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

import config
from services import image_ledger

ADMIN = 1
OUTSIDER = 2
CHANNEL = 1000
OTHER_CHANNEL = 2000


def _jpeg(color=(200, 30, 30), size=(32, 24), exif: bytes | None = None) -> bytes:
    buffer = io.BytesIO()
    image = Image.new("RGB", size, color)
    if exif is not None:
        image.save(buffer, format="JPEG", exif=exif)
    else:
        image.save(buffer, format="JPEG")
    return buffer.getvalue()


def _png(color=(10, 200, 10, 255)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGBA", (16, 16), color).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "ATTACHMENT_DIR", str(tmp_path / "att"))
    monkeypatch.setattr(config, "ADMIN_USER_IDS", {ADMIN})
    monkeypatch.setattr(config, "IMAGE_LEDGER_ENABLED", True)
    monkeypatch.setattr(config, "IMAGE_LEDGER_INGEST_SCOPE", "admin")
    monkeypatch.setattr(config, "IMAGE_LEDGER_MIN_FREE_BYTES", 0)
    monkeypatch.setattr(config, "IMAGE_LEDGER_RETENTION_DAYS", 0)
    monkeypatch.setattr(image_ledger, "_last_disk_warning", 0.0)
    os.makedirs(config.ATTACHMENT_DIR)
    return image_ledger


def _ingest(ledger, data, *, message_id, attachment_id=None, author_id=ADMIN,
            channel_id=CHANNEL, created_at=None):
    return ledger.ingest_bytes(
        data,
        channel_id=channel_id,
        message_id=message_id,
        attachment_id=attachment_id or message_id * 10,
        author_id=author_id,
        author_name="haroin",
        filename="IMG_0551.jpg",
        created_at=created_at,
    )


def _files(ledger, channel_id=CHANNEL) -> list[Path]:
    root = ledger.channel_dir(channel_id)
    return sorted(p for p in root.iterdir() if not p.name.startswith(".")) if root.exists() else []


def test_same_bytes_are_deduplicated_to_one_file(ledger):
    data = _jpeg()
    first = _ingest(ledger, data, message_id=11)
    second = _ingest(ledger, data, message_id=12)

    assert first is not None and second is not None
    assert first.sha256 == second.sha256
    assert first.path == second.path
    assert len(_files(ledger)) == 1
    assert ledger.store_stats() == {"files": 1, "bytes": first.bytes, "rows": 2}
    assert Path(first.path).parent == ledger.channel_dir(CHANNEL)
    assert Path(first.path).name == f"{first.sha256}.jpg"


def test_reingesting_the_same_attachment_is_a_hit(ledger):
    first = _ingest(ledger, _jpeg(), message_id=11, attachment_id=5)
    again = _ingest(ledger, _jpeg((1, 2, 3)), message_id=11, attachment_id=5)
    assert again == first
    assert ledger.store_stats()["rows"] == 1


def test_channels_are_partitioned(ledger):
    data = _jpeg()
    a = _ingest(ledger, data, message_id=11, channel_id=CHANNEL)
    b = _ingest(ledger, data, message_id=11, channel_id=OTHER_CHANNEL)
    assert a.path != b.path
    assert ledger.recent_images(CHANNEL, limit=8, include_admin=True)[0].path == a.path
    assert ledger.lookup_attachment(OTHER_CHANNEL, 11, a.attachment_id).path == b.path
    assert ledger.path_in_channel(a.path, CHANNEL)
    assert not ledger.path_in_channel(a.path, OTHER_CHANNEL)


def test_delete_keeps_rows_and_files_consistent(ledger):
    data = _jpeg()
    first = _ingest(ledger, data, message_id=11)
    _ingest(ledger, data, message_id=12)

    # One of two references removed: file stays for the remaining row.
    assert ledger.delete_images(CHANNEL, message_id=11) == 1
    assert os.path.isfile(first.path)
    assert ledger.lookup_attachment(CHANNEL, 11, first.attachment_id) is None

    # Last reference removed by short id: file goes too.
    assert ledger.delete_images(CHANNEL, sha=f"img#{first.short_id}") == 1
    assert not os.path.exists(first.path)
    assert ledger.store_stats()["rows"] == 0


def test_delete_is_scoped_to_channel_and_validates_input(ledger):
    image = _ingest(ledger, _jpeg(), message_id=11)
    assert ledger.delete_images(OTHER_CHANNEL, sha=image.sha256) == 0
    assert os.path.isfile(image.path)
    with pytest.raises(ValueError):
        ledger.delete_images(CHANNEL, sha="../etc")
    with pytest.raises(ValueError):
        ledger.delete_images(CHANNEL)


def test_ambiguous_sha_prefix_is_refused(ledger):
    first = _ingest(ledger, _jpeg((1, 1, 1)), message_id=11)
    second = _ingest(ledger, _jpeg((250, 250, 250)), message_id=12)
    with image_ledger._db() as conn:
        conn.execute("UPDATE image_ledger SET sha256=? WHERE message_id=11", ("abcdef01" * 8,))
        conn.execute("UPDATE image_ledger SET sha256=? WHERE message_id=12", ("abcdef02" * 8,))
    with pytest.raises(ValueError, match="ambiguous"):
        ledger.delete_images(CHANNEL, sha="abcdef")
    assert os.path.isfile(first.path) and os.path.isfile(second.path)
    assert ledger.store_stats()["rows"] == 2


def test_missing_file_rows_are_pruned_on_read(ledger, caplog):
    image = _ingest(ledger, _jpeg(), message_id=11)
    os.remove(image.path)
    with caplog.at_level(logging.WARNING, logger="services.image_ledger"):
        assert ledger.recent_images(CHANNEL, limit=8, include_admin=True) == []
    assert "file is missing" in caplog.text
    assert ledger.store_stats()["rows"] == 0


def test_retention_zero_never_deletes(ledger):
    old = (datetime.now(timezone.utc) - timedelta(days=3650)).isoformat()
    image = _ingest(ledger, _jpeg(), message_id=11, created_at=old)
    assert ledger.gc() == 0
    assert ledger.gc(retention_days=0) == 0
    assert os.path.isfile(image.path)
    assert ledger.store_stats()["rows"] == 1


def test_retention_window_deletes_old_rows_and_files(ledger):
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    stale = _ingest(ledger, _jpeg((5, 5, 5)), message_id=11, created_at=old)
    fresh = _ingest(ledger, _jpeg((99, 99, 99)), message_id=12)
    assert ledger.gc(retention_days=14) == 1
    assert not os.path.exists(stale.path)
    assert os.path.isfile(fresh.path)


def test_disk_guard_skips_storing_and_warns_once(ledger, monkeypatch, caplog):
    monkeypatch.setattr(config, "IMAGE_LEDGER_MIN_FREE_BYTES", 5 * 1024**3)
    monkeypatch.setattr(image_ledger, "_free_bytes", lambda: 1024)
    with caplog.at_level(logging.WARNING, logger="services.image_ledger"):
        assert _ingest(ledger, _jpeg(), message_id=11) is None
        assert _ingest(ledger, _jpeg((3, 3, 3)), message_id=12) is None
    assert caplog.text.count("skipped-for-disk") == 1
    assert _files(ledger) == []
    assert ledger.store_stats()["rows"] == 0


def test_disk_guard_allows_when_space_is_free(ledger, monkeypatch):
    monkeypatch.setattr(config, "IMAGE_LEDGER_MIN_FREE_BYTES", 5 * 1024**3)
    monkeypatch.setattr(image_ledger, "_free_bytes", lambda: 6 * 1024**3)
    assert _ingest(ledger, _jpeg(), message_id=11) is not None


def test_exif_and_gps_are_stripped(ledger):
    exif = Image.Exif()
    exif[0x010F] = "SecretCam"  # Make
    exif[0x0112] = 6  # Orientation: rotate 90 CW
    gps = exif.get_ifd(0x8825)
    gps[1] = "N"
    gps[2] = (35.0, 39.0, 29.0)
    source = _jpeg(size=(40, 20), exif=exif.tobytes())
    with Image.open(io.BytesIO(source)) as probe:
        assert probe.getexif().get_ifd(0x8825)  # fixture really carries GPS

    image = _ingest(ledger, source, message_id=11)
    stored = Path(image.path).read_bytes()

    assert b"Exif" not in stored
    assert b"SecretCam" not in stored
    with Image.open(image.path) as clean:
        assert dict(clean.getexif()) == {}
        assert not clean.info.get("exif")
        # Orientation was applied to the pixels before EXIF was dropped.
        assert clean.size == (20, 40)
    assert (image.width, image.height) == (20, 40)


def test_png_text_chunks_are_stripped(ledger):
    from PIL import PngImagePlugin

    info = PngImagePlugin.PngInfo()
    info.add_text("Location", "35.68,139.76")
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (1, 2, 3)).save(buffer, format="PNG", pnginfo=info)

    image = _ingest(ledger, buffer.getvalue(), message_id=11)
    assert b"35.68" not in Path(image.path).read_bytes()
    assert image.path.endswith(".png")


def test_undecodable_payload_is_rejected(ledger):
    assert _ingest(ledger, b"not an image at all", message_id=11) is None
    assert _files(ledger) == []


def test_ingest_scope_admin_skips_other_authors(ledger, monkeypatch):
    assert _ingest(ledger, _jpeg(), message_id=11, author_id=OUTSIDER) is None
    monkeypatch.setattr(config, "IMAGE_LEDGER_INGEST_SCOPE", "all")
    image = _ingest(ledger, _jpeg(), message_id=11, author_id=OUTSIDER)
    assert image is not None and image.trust == image_ledger.TRUST_UNTRUSTED


def test_disabled_ledger_stores_nothing(ledger, monkeypatch):
    monkeypatch.setattr(config, "IMAGE_LEDGER_ENABLED", False)
    assert _ingest(ledger, _jpeg(), message_id=11) is None
    assert ledger.lookup_attachment(CHANNEL, 11, 110) is None


def test_caption_is_shared_by_rows_with_same_bytes(ledger):
    data = _jpeg()
    first = _ingest(ledger, data, message_id=11)
    assert ledger.set_caption(CHANNEL, first.sha256, "マスカット", "haiku") == 1
    second = _ingest(ledger, data, message_id=12)
    assert second.caption == "マスカット"


def test_restricted_visibility(ledger, monkeypatch):
    monkeypatch.setattr(config, "IMAGE_LEDGER_INGEST_SCOPE", "all")
    admin_image = _ingest(ledger, _jpeg((1, 1, 1)), message_id=11)
    public_image = _ingest(ledger, _png(), message_id=12, author_id=OUTSIDER)

    assert ledger.restricted_path_allowed(public_image.path, CHANNEL)
    assert not ledger.restricted_path_allowed(admin_image.path, CHANNEL)
    assert not ledger.restricted_path_allowed(public_image.path, OTHER_CHANNEL)
    assert not ledger.restricted_path_allowed("/etc/passwd", CHANNEL)
    assert [i.path for i in ledger.recent_images(CHANNEL, limit=8, include_admin=False)] == [
        public_image.path
    ]


def test_turn_cleanup_keeps_ledger_files_but_removes_temp_files(ledger):
    from utils import attachments

    image = _ingest(ledger, _jpeg(), message_id=11)
    temp = Path(config.ATTACHMENT_DIR) / "123.png"
    temp.write_bytes(_png())

    attachments.cleanup_attachments([image.path, str(temp)])

    assert os.path.isfile(image.path)
    assert not temp.exists()


async def test_async_turn_cleanup_keeps_ledger_files(ledger):
    from utils import attachments

    image = _ingest(ledger, _jpeg(), message_id=11)
    temp = Path(config.ATTACHMENT_DIR) / "124.png"
    temp.write_bytes(_png())

    await attachments.cleanup_attachments_async([image.path, str(temp)])

    assert os.path.isfile(image.path)
    assert not temp.exists()


def test_store_size_is_logged(ledger, caplog):
    _ingest(ledger, _jpeg(), message_id=11)
    with caplog.at_level(logging.INFO, logger="services.image_ledger"):
        ledger.maybe_log_store_size(force=True)
    assert "store size files=1" in caplog.text


def test_admin_delete_command_target_parsing():
    from bot_commands.images import parse_target

    assert parse_target("1445566778899001122") == {"message_id": 1445566778899001122}
    assert parse_target("img#a1b2c3d4") == {"sha": "img#a1b2c3d4"}
    assert parse_target(" a1b2c3 ") == {"sha": "a1b2c3"}


async def test_admin_delete_command_requires_admin_and_deletes(ledger):
    from unittest.mock import AsyncMock, MagicMock

    from bot_commands import images as images_command

    class _Tree:
        def __init__(self):
            self.commands = {}

        def command(self, *, name, description):
            def decorator(func):
                self.commands[name] = func
                return func

            return decorator

    image = _ingest(ledger, _jpeg(), message_id=11)

    def interaction(user_id):
        response = MagicMock()
        response.defer = AsyncMock()
        response.send_message = AsyncMock()
        response.is_done = MagicMock(return_value=False)
        followup = MagicMock()
        followup.send = AsyncMock()
        return SimpleNamespace(
            user=SimpleNamespace(id=user_id),
            channel_id=CHANNEL,
            response=response,
            followup=followup,
        )

    tree = _Tree()
    images_command.register(tree, SimpleNamespace(is_admin=lambda user: user.id == ADMIN))

    denied = interaction(OUTSIDER)
    await tree.commands["imgdelete"](denied, target=image.short_id)
    denied.response.send_message.assert_awaited_once_with("admin only", ephemeral=True)
    assert os.path.isfile(image.path)

    allowed = interaction(ADMIN)
    await tree.commands["imgdelete"](allowed, target=f"img#{image.short_id}")
    assert "1 件削除" in allowed.followup.send.await_args.args[0]
    assert not os.path.exists(image.path)
