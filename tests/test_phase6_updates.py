"""AppImage update discovery (roadmap Phase 6, item 6.4a).

Covers the ``.upd_info`` ELF section reader, the guarantee that
``check_available_updates`` never offers an AppImage as a selectable
update, and the round-trip of ``update_info`` through a backup manifest.
Nothing here needs a display or a network.
"""

import struct
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from appector import actions
from appector.backup import build_backup, load_backup, validate_backup
from appector.scanners import _upd_info_from_elf

_UPD_INFO = b"zsync2|https://example.com/app.AppImage.zsync\x00"


def _section(name, sh_type, offset, size):
    """One ELF64 section header (64 bytes)."""
    return struct.pack("<IIQQQQIIQQ", name, sh_type, 0, 0, offset, size,
                       0, 0, 0, 0)


def _section32(name, sh_type, offset, size):
    """One ELF32 section header (40 bytes)."""
    return struct.pack("<IIIIIIIIII", name, sh_type, 0, 0, offset, size,
                       0, 0, 0, 0)


def _elf(upd_info: bytes | None) -> bytes:
    """A minimal 64-bit little-endian ELF, optionally with ``.upd_info``.

    The layout matches what :func:`_upd_info_from_elf` parses: an ELF
    header, a ``.shstrtab`` string table, the section payload, then the
    section headers. ``upd_info=None`` builds an ELF without the section.
    """
    strtab = b"\x00.shstrtab\x00.upd_info\x00"
    shstrtab_name = 1
    upd_name = 11
    header_size = 64
    shstrtab_off = header_size
    info = upd_info if upd_info is not None else b""
    info_off = shstrtab_off + len(strtab)
    shoff = info_off + len(info)
    shnum = 3 if upd_info is not None else 2

    data = bytearray()
    data += b"\x7fELF"
    # e_ident[16]: class=2 (64-bit), data=1 (little-endian), version,
    # osabi, abiversion, then seven padding bytes.
    data += bytes([2, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0])
    data += struct.pack("<HHI", 1, 62, 1)   # e_type, e_machine, e_version
    data += struct.pack("<Q", 0)            # e_entry
    data += struct.pack("<Q", 0)            # e_phoff
    data += struct.pack("<Q", shoff)        # e_shoff
    data += struct.pack("<I", 0)            # e_flags
    data += struct.pack("<HHH", 64, 0, 0)   # e_ehsize, e_phentsize, e_phnum
    data += struct.pack("<HHH", 64, shnum, 1)  # e_shentsize, e_shnum, shstrndx
    assert len(data) == header_size
    data += strtab
    data += info
    data += _section(0, 0, 0, 0)
    data += _section(shstrtab_name, 3, shstrtab_off, len(strtab))
    if upd_info is not None:
        data += _section(upd_name, 1, info_off, len(info))
    return bytes(data)


def _elf32(upd_info: bytes | None) -> bytes:
    """A minimal 32-bit little-endian ELF, optionally with ``.upd_info``."""
    strtab = b"\x00.shstrtab\x00.upd_info\x00"
    shstrtab_name = 1
    upd_name = 11
    header_size = 52
    shstrtab_off = header_size
    info = upd_info if upd_info is not None else b""
    info_off = shstrtab_off + len(strtab)
    shoff = info_off + len(info)
    shnum = 3 if upd_info is not None else 2

    data = bytearray()
    data += b"\x7fELF"
    # e_ident[16]: class=1 (32-bit), data=1 (little-endian), version,
    # osabi, abiversion, then padding.
    data += bytes([1, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0])
    data += struct.pack("<HHI", 1, 3, 1)         # e_type, e_machine, e_version
    data += struct.pack("<III", 0, 0, shoff)     # e_entry, e_phoff, e_shoff
    data += struct.pack("<I", 0)                 # e_flags
    data += struct.pack("<HHHHHH", 52, 0, 0, 40, shnum, 1)
    assert len(data) == header_size
    data += strtab
    data += info
    data += _section32(0, 0, 0, 0)
    data += _section32(shstrtab_name, 3, shstrtab_off, len(strtab))
    if upd_info is not None:
        data += _section32(upd_name, 1, info_off, len(info))
    return bytes(data)


class UpdInfoElfTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def _write(self, name, payload):
        path = self.root / name
        path.write_bytes(payload)
        return path

    def test_the_upd_info_section_is_read(self):
        path = self._write("app.AppImage", _elf(_UPD_INFO))
        self.assertEqual(
            _upd_info_from_elf(path),
            "zsync2|https://example.com/app.AppImage.zsync",
        )

    def test_an_elf_without_the_section_returns_empty(self):
        path = self._write("plain.AppImage", _elf(None))
        self.assertEqual(_upd_info_from_elf(path), "")

    def test_a_32_bit_elf_is_read_too(self):
        path = self._write("old.AppImage", _elf32(_UPD_INFO))
        self.assertEqual(
            _upd_info_from_elf(path),
            "zsync2|https://example.com/app.AppImage.zsync",
        )

    def test_a_32_bit_elf_without_the_section_returns_empty(self):
        path = self._write("old-plain.AppImage", _elf32(None))
        self.assertEqual(_upd_info_from_elf(path), "")

    def test_a_non_elf_file_returns_empty(self):
        path = self._write("notes.txt", b"this is not an ELF file")
        self.assertEqual(_upd_info_from_elf(path), "")

    def test_a_truncated_header_returns_empty(self):
        path = self._write("short.AppImage", _elf(_UPD_INFO)[:40])
        self.assertEqual(_upd_info_from_elf(path), "")

    def test_a_missing_file_returns_empty(self):
        self.assertEqual(
            _upd_info_from_elf(self.root / "does-not-exist"), ""
        )

    def test_an_unknown_elf_class_returns_empty(self):
        payload = bytearray(_elf(_UPD_INFO))
        payload[4] = 3  # invalid ei_class
        path = self._write("weird.AppImage", bytes(payload))
        self.assertEqual(_upd_info_from_elf(path), "")

    def test_a_section_table_past_the_end_of_the_file_returns_empty(self):
        payload = bytearray(_elf(_UPD_INFO))
        struct.pack_into("<Q", payload, 0x28, 1 << 40)  # e_shoff: bogus
        path = self._write("liar.AppImage", bytes(payload))
        self.assertEqual(_upd_info_from_elf(path), "")

    def test_an_impossible_section_count_returns_empty(self):
        # 65535 sections would be a 4 MiB table from a ~150 byte file;
        # the reader must refuse it instead of trusting the header.
        payload = bytearray(_elf(_UPD_INFO))
        struct.pack_into("<H", payload, 0x3C, 0xFFFF)  # e_shnum: bogus
        path = self._write("huge.AppImage", bytes(payload))
        self.assertEqual(_upd_info_from_elf(path), "")

    def test_only_the_headers_are_read_not_the_whole_appimage(self):
        """An AppImage is hundreds of MB; this must not slurp it.

        The background update check calls this on every pass, so reading
        the whole file (the first implementation did) meant gigabytes of
        I/O. Count the bytes the reader actually pulls through ``read``:
        it must stay far below the file size.
        """
        path = self._write(
            "big.AppImage", _elf(_UPD_INFO) + b"\0" * (8 << 20)
        )
        self.assertGreater(path.stat().st_size, 8 << 20)

        real_open = Path.open
        bytes_read = []

        def counting_open(self, *args, **kwargs):
            handle = real_open(self, *args, **kwargs)

            class Counting:
                def __enter__(inner):
                    handle.__enter__()
                    return inner

                def __exit__(inner, *exc):
                    return handle.__exit__(*exc)

                def read(inner, amount=-1):
                    chunk = handle.read(amount)
                    bytes_read.append(len(chunk))
                    return chunk

                def seek(inner, *args):
                    return handle.seek(*args)

            return Counting()

        with patch.object(Path, "open", counting_open):
            value = _upd_info_from_elf(path)

        self.assertEqual(
            value, "zsync2|https://example.com/app.AppImage.zsync"
        )
        self.assertLess(sum(bytes_read), 64 * 1024)


class AppImageUpdateCheckTests(unittest.TestCase):
    """AppImages are never offered as selectable updates.

    ``.upd_info`` describes an external update source, but Appector has no
    AppImage updater: reporting one as "update available" led to a selection
    that could only fail with "No valid updates were selected."
    """

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        (self.home / "Applications").mkdir()

    def _write_appimage(self, name, payload):
        path = self.home / "Applications" / name
        path.write_bytes(payload)
        return path

    def _run_check(self):
        with (
            patch("appector.actions.shutil.which", return_value=None),
            patch.object(Path, "home", return_value=self.home),
        ):
            return actions.check_available_updates(interactive=False)

    def test_an_appimage_with_update_info_is_not_reported_as_an_update(self):
        good = self._write_appimage("Good.AppImage", _elf(_UPD_INFO))
        self._write_appimage("Bad.AppImage", b"not an elf")

        _success, result = self._run_check()

        self.assertEqual(
            [u for u in result["updates"] if u["manager"] == "AppImage"], []
        )
        self.assertNotIn(
            "AppImage", {source["source"] for source in result["sources"]}
        )
        self.assertNotIn("Update info:", str(result))
        # The global honesty note must not contradict a source note.
        self.assertFalse(
            any("have update info available" in note for note in result["notes"])
        )
        self.assertTrue(
            any(
                "AppImage and manually installed apps are not covered"
                in note
                for note in result["notes"]
            ),
            result["notes"],
        )
        self.assertTrue(good.is_file())  # fixture sanity

    def test_appimages_without_update_info_are_not_reported(self):
        self._write_appimage("Plain.AppImage", _elf(None))

        _success, result = self._run_check()

        self.assertEqual(result["updates"], [])
        self.assertNotIn(
            "AppImage", {source["source"] for source in result["sources"]}
        )
        self.assertNotIn("1 AppImage(s)", " ".join(result["notes"]))

    def test_no_appimages_at_all_is_not_mentioned_as_a_source(self):
        _success, result = self._run_check()
        self.assertFalse(
            any("No AppImage files" in note for note in result["notes"]),
            result["notes"],
        )
        self.assertTrue(
            any(
                "AppImage and manually installed apps are not covered"
                in note
                for note in result["notes"]
            )
        )

    def test_other_file_types_are_ignored(self):
        self._write_appimage("readme.txt", b"hello")
        self._write_appimage("archive.AppImage.tar", _elf(_UPD_INFO))

        _success, result = self._run_check()

        self.assertEqual(
            [u for u in result["updates"] if u["manager"] == "AppImage"], []
        )

    def test_appimage_entries_cannot_enter_the_update_plans_or_execution(self):
        updates = [
            {
                "manager": "AppImage",
                "scope": None,
                "id": str(self.home / "Applications" / "Good.AppImage"),
                "detail": "Update info: zsync2|https://example.com/app.zsync",
            }
        ]
        self.assertEqual(actions.group_and_validate_updates(updates), {})
        self.assertEqual(actions.prepare_available_updates(updates), ([], []))
        success, summary = actions.execute_available_updates(updates)
        self.assertFalse(success)
        self.assertEqual(summary, "No valid updates were selected.")


class UpdateInfoBackupTests(unittest.TestCase):
    """``update_info`` survives a backup round-trip (APP_FIELDS)."""

    def test_update_info_is_preserved(self):
        app = SimpleNamespace(
            manager="AppImage",
            package_id="/home/user/Apps/Good.AppImage",
            name="Good",
            version="1.0",
            source="file",
            installation="",
            exec_name="Good.AppImage",
            is_gui_app=True,
            category="Other",
            installed_at="2026-12-01",
            removal_paths=[],
            update_info="zsync2|https://example.com/app.zsync",
        )
        payload = build_backup(
            [app],
            settings_values={},
            marks=[],
            now=datetime(2026, 12, 20, tzinfo=timezone.utc),
        )
        validated = validate_backup(payload)
        self.assertEqual(
            validated["apps"][0]["update_info"],
            "zsync2|https://example.com/app.zsync",
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.json"
            from appector.backup import write_backup

            write_backup(path, payload)
            loaded = load_backup(path)
        self.assertEqual(
            loaded["apps"][0]["update_info"],
            "zsync2|https://example.com/app.zsync",
        )

    def test_an_empty_update_info_is_accepted(self):
        app = SimpleNamespace(
            manager="AppImage",
            package_id="/home/user/Apps/Plain.AppImage",
            name="Plain",
            version="1.0",
            source="file",
            installation="",
            exec_name="Plain.AppImage",
            is_gui_app=True,
            category="Other",
            installed_at="2026-12-01",
            removal_paths=[],
            update_info="",
        )
        payload = build_backup([app], settings_values={}, marks=[])
        validated = validate_backup(payload)
        self.assertEqual(validated["apps"][0]["update_info"], "")


if __name__ == "__main__":
    unittest.main()
