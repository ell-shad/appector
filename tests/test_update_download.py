"""The verified release download (roadmap 5.3).

Covers the roadmap's 5.3 test list that does not need a display:

- malformed/oversized responses, 404/429/5xx, timeout and offline;
- a redirect (or a first hop) off the host allowlist, tag/path mismatch;
- missing, duplicate and unexpected assets;
- a checksum tampered after download, and the ``gpgv``-missing fallback;
- an interrupted download and its partial-file cleanup, and disk-full;
- the wrong package name, architecture or version.

The GUI route — banner → consent → the ordinary package review — lives in
``test_auto_updates.py``. Nothing here imports ``gi``, so the whole file
runs on the headless coverage job.
"""

import errno
import hashlib
import io
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request
from unittest.mock import patch

from appector import paths
from appector.updater import (
    MAX_DOWNLOAD_BYTES,
    VERIFY_FAILED,
    VERIFY_OK,
    VERIFY_UNAVAILABLE,
    _AllowlistedRedirect,
    _asset_url_ok,
    _download_url_allowed,
    _fetch_asset,
    _open_download,
    _prepare_updates_dir,
    _select_release_assets,
    discard_download,
    download_release_update,
    installed_deb_version,
    verify_release_update,
)
from appector.updater import UpdateCancelled, UpdateDownloadError
from appector.updater import UpdateVerificationError

TAG = "v0.5.0"
VERSION = "0.5.0"
DEB_NAME = f"appector_{VERSION}_all.deb"
REPO_DOWNLOAD = "https://github.com/ell-shad/appector/releases/download"


def _url(name, tag=TAG):
    return f"{REPO_DOWNLOAD}/{tag}/{name}"


def _asset(name, *, tag=TAG, size=None, digest=None, url=None):
    return {
        "name": name,
        "url": url if url is not None else _url(name, tag),
        "size": size,
        "digest": digest,
    }


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


class _FakeResponse(io.BytesIO):
    """A minimal urllib response: bytes, headers, optional mid-read failure."""

    def __init__(self, body, headers=None, fail_after=None):
        super().__init__(bytes(body))
        self.headers = dict(headers or {})
        self.headers.setdefault("Content-Length", str(len(body)))
        self._reads = 0
        self._fail_after = fail_after

    def read(self, size=-1):
        if self._fail_after is not None and self._reads >= self._fail_after:
            raise OSError(errno.ECONNRESET, "connection reset by peer")
        self._reads += 1
        return super().read(size)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class CacheDirTestCase(unittest.TestCase):
    """Isolates ``XDG_CACHE_HOME`` so no test touches the real cache."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.cache_home = scratch.name
        patcher = patch.dict(os.environ, {"XDG_CACHE_HOME": self.cache_home})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _updates_dir(self):
        return paths.updates_dir()

    def _leftovers(self):
        directory = self._updates_dir()
        if not directory.is_dir():
            return []
        return sorted(entry.name for entry in directory.iterdir())


# ---------------------------------------------------------------------------
# Asset selection and URL policy (roadmap 5.3 step 2)
# ---------------------------------------------------------------------------


class AssetSelectionTests(unittest.TestCase):
    def _select(self, assets, version=VERSION):
        return _select_release_assets(assets, version)

    def test_the_three_release_assets_are_picked_by_name(self):
        picked = self._select(
            [
                _asset("SHA256SUMS", size=10),
                _asset("SHA256SUMS.asc", size=20),
                _asset(DEB_NAME, size=30),
            ]
        )

        self.assertEqual(
            sorted(picked), sorted([DEB_NAME, "SHA256SUMS", "SHA256SUMS.asc"])
        )

    def test_a_missing_package_asset_is_refused(self):
        with self.assertRaisesRegex(UpdateDownloadError, "missing"):
            self._select([_asset("SHA256SUMS")])

    def test_a_missing_manifest_is_refused(self):
        with self.assertRaisesRegex(UpdateDownloadError, "missing"):
            self._select([_asset(DEB_NAME)])

    def test_a_duplicated_asset_is_refused(self):
        with self.assertRaisesRegex(UpdateDownloadError, "twice"):
            self._select(
                [_asset("SHA256SUMS"), _asset("SHA256SUMS"), _asset(DEB_NAME)]
            )

    def test_a_second_package_for_another_version_is_refused(self):
        with self.assertRaisesRegex(UpdateDownloadError, "unexpected package"):
            self._select(
                [
                    _asset(DEB_NAME),
                    _asset("SHA256SUMS"),
                    _asset("appector_9.9.9_all.deb"),
                ]
            )

    def test_an_asset_without_a_url_is_refused(self):
        with self.assertRaisesRegex(UpdateDownloadError, "name or URL"):
            self._select([_asset("SHA256SUMS"), {"name": DEB_NAME}])

    def test_an_asset_that_is_not_a_mapping_is_refused(self):
        with self.assertRaisesRegex(UpdateDownloadError, "unreadable asset"):
            self._select([_asset("SHA256SUMS"), "appector_0.5.0_all.deb"])

    def test_a_non_list_asset_field_is_refused(self):
        with self.assertRaisesRegex(UpdateDownloadError, "asset list"):
            self._select({"name": DEB_NAME})


class UrlPolicyTests(unittest.TestCase):
    def test_the_exact_release_url_is_accepted(self):
        self.assertTrue(_asset_url_ok(_url(DEB_NAME), DEB_NAME, TAG))

    def test_a_tag_mismatch_is_rejected(self):
        # The path names a different tag than the metadata claimed.
        self.assertFalse(
            _asset_url_ok(_url(DEB_NAME, "v0.4.2"), DEB_NAME, TAG)
        )

    def test_a_path_prefix_mismatch_is_rejected(self):
        url = f"https://github.com/ell-shad/appector/releases/other/{DEB_NAME}"
        self.assertFalse(_asset_url_ok(url, DEB_NAME, TAG))

    def test_off_host_and_non_https_urls_are_rejected(self):
        for url in (
            f"http://github.com/ell-shad/appector/releases/download/{TAG}/{DEB_NAME}",
            f"https://evil.example/ell-shad/appector/releases/download/{TAG}/{DEB_NAME}",
            f"https://github.com/other/repo/releases/download/{TAG}/{DEB_NAME}",
            f"https://user:pass@github.com/ell-shad/appector/releases/download/{TAG}/{DEB_NAME}",
            f"https://github.com/ell-shad/appector/releases/download/{TAG}/{DEB_NAME}?x=1",
        ):
            with self.subTest(url=url):
                self.assertFalse(_asset_url_ok(url, DEB_NAME, TAG))

    def test_the_redirect_allowlist_covers_the_asset_cdn_only(self):
        self.assertTrue(_download_url_allowed(_url(DEB_NAME)))
        self.assertTrue(
            _download_url_allowed(
                "https://objects.githubusercontent.com/x?X-Amz-Signature=abc"
            )
        )
        self.assertTrue(
            _download_url_allowed("https://release-assets.githubusercontent.com/y")
        )
        for url in (
            "http://github.com/x",
            "https://evil.example/x",
            "file:///etc/passwd",
            "https://github.com@evil.example/x",
            "https://objects.githubusercontent.com/x#fragment",
        ):
            with self.subTest(url=url):
                self.assertFalse(_download_url_allowed(url))

    def test_a_redirect_off_the_allowlist_never_happens(self):
        handler = _AllowlistedRedirect()
        request = Request(_url(DEB_NAME))  # noqa: S310 - https allowlisted

        with self.assertRaises(URLError):
            handler.redirect_request(
                request, None, 302, "Found", {}, "https://evil.example/payload"
            )

    def test_a_redirect_to_the_asset_cdn_is_followed(self):
        handler = _AllowlistedRedirect()
        request = Request(_url(DEB_NAME))  # noqa: S310 - https allowlisted

        followed = handler.redirect_request(
            request,
            None,
            302,
            "Found",
            {},
            "https://objects.githubusercontent.com/blob?sig=1",
        )

        self.assertIsNotNone(followed)

    def test_the_first_hop_is_checked_before_any_socket_is_opened(self):
        with patch("appector.updater.build_opener") as build:
            with self.assertRaises(UpdateDownloadError):
                _open_download("https://evil.example/package.deb", timeout=5)
        build.assert_not_called()


# ---------------------------------------------------------------------------
# Downloading (roadmap 5.3 step 2)
# ---------------------------------------------------------------------------


class DownloadTests(CacheDirTestCase):
    def _fetch(self, asset, **kwargs):
        directory = _prepare_updates_dir()
        kwargs.setdefault("tag", TAG)
        kwargs.setdefault("max_bytes", MAX_DOWNLOAD_BYTES)
        kwargs.setdefault("deadline", time.monotonic() + 30)
        return _fetch_asset(asset, directory, **kwargs)

    def test_a_downloaded_file_lands_private_and_complete(self):
        body = b"pretend-this-is-a-package" * 1000
        asset = _asset(DEB_NAME, size=len(body))

        with patch(
            "appector.updater._open_download", return_value=_FakeResponse(body)
        ):
            path, size = self._fetch(asset)

        self.assertEqual(path.name, DEB_NAME)
        self.assertEqual(path.read_bytes(), body)
        self.assertEqual(size, len(body))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        directory = self._updates_dir()
        self.assertEqual(directory.stat().st_mode & 0o077, 0)

    def test_an_oversized_declared_length_is_refused_before_reading(self):
        asset = _asset(DEB_NAME, size=None)
        response = _FakeResponse(b"", headers={"Content-Length": "999999999"})

        with patch("appector.updater._open_download", return_value=response):
            with self.assertRaisesRegex(UpdateDownloadError, "limit"):
                self._fetch(asset, max_bytes=1024)

        self.assertEqual(self._leftovers(), [])

    def test_more_bytes_than_the_cap_are_refused_mid_stream(self):
        # The server declares a small length, then sends far more than
        # the cap: the running total, not the header, is the authority.
        body = b"x" * 5000
        asset = _asset(DEB_NAME, size=None)
        response = _FakeResponse(body, headers={"Content-Length": "100"})

        with patch("appector.updater._open_download", return_value=response):
            with self.assertRaisesRegex(UpdateDownloadError, "limit"):
                self._fetch(asset, max_bytes=1000)

        self.assertEqual(self._leftovers(), [])

    def test_a_size_that_disagrees_with_the_release_metadata_is_refused(self):
        body = b"short"
        asset = _asset(DEB_NAME, size=4096)

        with patch(
            "appector.updater._open_download", return_value=_FakeResponse(body)
        ):
            with self.assertRaisesRegex(UpdateDownloadError, "release lists"):
                self._fetch(asset)

        self.assertEqual(self._leftovers(), [])

    def test_http_errors_report_the_status_and_leave_nothing(self):
        for code in (404, 429, 500):
            with self.subTest(code=code):
                error = HTTPError(
                    _url(DEB_NAME), code, "reason", hdrs=None, fp=None
                )
                with patch(
                    "appector.updater._open_download", side_effect=error
                ):
                    with self.assertRaisesRegex(
                        UpdateDownloadError, f"HTTP {code}"
                    ):
                        self._fetch(_asset(DEB_NAME))
                self.assertEqual(self._leftovers(), [])

    def test_an_offline_host_is_reported_without_a_traceback(self):
        error = URLError("Name or service not known")

        with patch("appector.updater._open_download", side_effect=error):
            with self.assertRaisesRegex(UpdateDownloadError, "Could not download"):
                self._fetch(_asset(DEB_NAME))

        self.assertEqual(self._leftovers(), [])

    def test_a_socket_timeout_is_reported_without_a_traceback(self):
        with patch(
            "appector.updater._open_download", side_effect=TimeoutError("timed out")
        ):
            with self.assertRaisesRegex(UpdateDownloadError, "Could not download"):
                self._fetch(_asset(DEB_NAME))

        self.assertEqual(self._leftovers(), [])

    def test_cancel_removes_the_partial_file(self):
        body = b"y" * 200000
        asset = _asset(DEB_NAME, size=len(body))
        calls = {"n": 0}

        def cancel():
            calls["n"] += 1
            return calls["n"] > 1

        with patch(
            "appector.updater._open_download", return_value=_FakeResponse(body)
        ):
            with self.assertRaises(UpdateCancelled):
                self._fetch(asset, cancel=cancel)

        self.assertEqual(self._leftovers(), [])

    def test_an_interrupted_transfer_leaves_no_partial_file(self):
        body = b"z" * 200000
        asset = _asset(DEB_NAME, size=len(body))
        response = _FakeResponse(body, fail_after=1)

        with patch("appector.updater._open_download", return_value=response):
            with self.assertRaisesRegex(UpdateDownloadError, "Could not download"):
                self._fetch(asset)

        self.assertEqual(self._leftovers(), [])

    def test_a_full_disk_is_reported_and_cleaned_up(self):
        body = b"d" * 200000
        asset = _asset(DEB_NAME, size=len(body))
        real_write = os.write

        def _enospc(descriptor, data):
            if len(data) >= 1024:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(descriptor, data)

        with (
            patch("appector.updater._open_download", return_value=_FakeResponse(body)),
            patch("appector.updater.os.write", side_effect=_enospc),
        ):
            with self.assertRaisesRegex(UpdateDownloadError, "Could not download"):
                self._fetch(asset)

        self.assertEqual(self._leftovers(), [])

    def test_a_deadline_is_enforced_between_chunks(self):
        body = b"w" * 200000
        asset = _asset(DEB_NAME, size=len(body))

        with patch(
            "appector.updater._open_download", return_value=_FakeResponse(body)
        ):
            with self.assertRaisesRegex(UpdateDownloadError, "took too long"):
                self._fetch(asset, deadline=time.monotonic() - 1)

        self.assertEqual(self._leftovers(), [])

    def test_a_declared_size_over_the_cap_is_refused_before_connecting(self):
        # The release metadata already says the file is too big: no
        # socket is opened, no byte is requested.
        asset = _asset(DEB_NAME, size=MAX_DOWNLOAD_BYTES + 1)

        with patch("appector.updater._open_download") as opener:
            with self.assertRaisesRegex(UpdateDownloadError, "limit"):
                self._fetch(asset)

        opener.assert_not_called()
        self.assertEqual(self._leftovers(), [])

    def test_a_nonsensical_content_length_is_not_a_size_claim(self):
        # The running total is the authority; a broken header must not
        # stop a download that stays inside the cap.
        body = b"q" * 2048
        asset = _asset(DEB_NAME, size=len(body))
        response = _FakeResponse(body, headers={"Content-Length": "many"})

        with patch("appector.updater._open_download", return_value=response):
            path, size = self._fetch(asset)

        self.assertEqual(size, len(body))
        self.assertEqual(path.read_bytes(), body)

    def test_a_response_without_headers_still_downloads(self):
        body = b"n" * 128

        class _Bare(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        asset = _asset(DEB_NAME, size=len(body))

        with patch(
            "appector.updater._open_download", return_value=_Bare(body)
        ):
            path, size = self._fetch(asset)

        self.assertEqual(size, len(body))
        self.assertEqual(path.read_bytes(), body)


class DownloadOrchestrationTests(CacheDirTestCase):
    def _assets(self, deb_body=b"package-bytes"):
        manifest = f"{_sha256(deb_body)}  {DEB_NAME}\n".encode()
        return [
            _asset("SHA256SUMS", size=len(manifest)),
            _asset(DEB_NAME, size=len(deb_body)),
        ], manifest, deb_body

    def test_the_package_is_fetched_after_the_manifest(self):
        assets, manifest, deb_body = self._assets()
        order = []

        def _open(url, timeout):
            order.append(url.rsplit("/", 1)[-1])
            body = manifest if url.endswith("SHA256SUMS") else deb_body
            return _FakeResponse(body)

        with patch("appector.updater._open_download", side_effect=_open):
            download = download_release_update(assets, VERSION)

        self.assertEqual(order, ["SHA256SUMS", DEB_NAME])
        self.assertEqual(download["deb"].name, DEB_NAME)
        self.assertEqual(download["manifest"].read_bytes(), manifest)
        self.assertIsNone(download["signature"])
        self.assertEqual(download["size"], len(deb_body))

    def test_a_tag_mismatch_is_refused_before_any_request(self):
        assets, _manifest, _body = self._assets()

        with patch("appector.updater._open_download") as opener:
            with self.assertRaisesRegex(UpdateDownloadError, "unexpected location"):
                download_release_update(assets, VERSION, tag="v0.4.2")

        opener.assert_not_called()
        self.assertEqual(self._leftovers(), [])

    def test_a_failed_package_download_removes_the_manifest_too(self):
        manifest = b"0" * 64 + f"  {DEB_NAME}\n".encode()
        assets = [
            _asset("SHA256SUMS", size=len(manifest)),
            _asset(DEB_NAME, size=999),
        ]

        with patch(
            "appector.updater._open_download",
            side_effect=[_FakeResponse(manifest), URLError("offline")],
        ):
            with self.assertRaises(UpdateDownloadError):
                download_release_update(assets, VERSION)

        self.assertEqual(self._leftovers(), [])

    def test_stale_downloads_and_partials_are_pruned(self):
        directory = self._updates_dir()
        (directory / DEB_NAME).write_bytes(b"old")
        (directory / ".download-abc123.part").write_bytes(b"partial")
        (directory / "unrelated.txt").write_bytes(b"keep me")

        _prepare_updates_dir()

        self.assertEqual(self._leftovers(), ["unrelated.txt"])

    def test_a_symlinked_cache_directory_is_refused(self):
        target = Path(self.cache_home) / "elsewhere"
        target.mkdir()
        (Path(self.cache_home) / "appector").mkdir(exist_ok=True)
        (Path(self.cache_home) / "appector" / "updates").symlink_to(
            target, target_is_directory=True
        )

        # paths.updates_dir() logs its own refusal before we re-check it.
        with self.assertLogs("appector.paths", level="WARNING"):
            with self.assertRaisesRegex(UpdateDownloadError, "not a private directory"):
                _prepare_updates_dir()

    def test_a_world_readable_cache_directory_is_refused(self):
        directory = Path(self.cache_home) / "appector" / "updates"
        directory.mkdir(parents=True)
        directory.chmod(0o755)

        with patch("appector.paths.updates_dir", return_value=directory):
            with self.assertRaisesRegex(UpdateDownloadError, "readable by other users"):
                _prepare_updates_dir()


# ---------------------------------------------------------------------------
# Verification (roadmap 5.3 step 3)
# ---------------------------------------------------------------------------


class VerificationTestCase(CacheDirTestCase):
    """A real ``.deb`` plus a manifest, ready for ``verify_release_update``."""

    def setUp(self):
        super().setUp()  # isolates XDG_CACHE_HOME from the real cache
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def build_deb(self, *, package="appector", version=VERSION,
                  architecture="all", name=None):
        if shutil.which("dpkg-deb") is None:
            self.skipTest("dpkg-deb is not available")
        source = self.root / "pkg"
        (source / "DEBIAN").mkdir(parents=True, exist_ok=True)
        (source / "DEBIAN" / "control").write_text(
            f"Package: {package}\n"
            f"Version: {version}\n"
            f"Architecture: {architecture}\n"
            "Maintainer: Appector Test <test@example.com>\n"
            "Description: test package for the update download tests\n",
            encoding="utf-8",
        )
        deb = self.root / (name or f"{package}_{version}_{architecture}.deb")
        result = subprocess.run(
            ["dpkg-deb", "--build", str(source), str(deb)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            self.skipTest(f"dpkg-deb --build failed: {result.stderr}")
        return deb

    def make_download(self, deb, *, signature=None, github_digest=True):
        """Lay out SHA256SUMS (+ optional .asc) beside *deb*."""
        package = deb.read_bytes()
        digest = _sha256(package)
        manifest = f"{digest}  {deb.name}\n".encode()
        manifest_path = self.root / "SHA256SUMS"
        manifest_path.write_bytes(manifest)

        signature_path = None
        if signature is not None:
            signature_path = self.root / "SHA256SUMS.asc"
            signature_path.write_text(signature, encoding="utf-8")

        assets = {
            "SHA256SUMS": _asset(
                "SHA256SUMS",
                size=len(manifest),
                digest=f"sha256:{_sha256(manifest)}" if github_digest else None,
            ),
            deb.name: _asset(
                deb.name,
                size=len(package),
                digest=f"sha256:{digest}" if github_digest else None,
            ),
        }
        if signature_path is not None:
            assets["SHA256SUMS.asc"] = _asset(
                "SHA256SUMS.asc",
                size=signature_path.stat().st_size,
                digest=f"sha256:{_sha256(signature_path.read_bytes())}",
            )
        return {
            "deb": deb,
            "manifest": manifest_path,
            "signature": signature_path,
            "size": len(package),
            "assets": assets,
        }

    def verify(self, download, version=VERSION, **kwargs):
        kwargs.setdefault("installed_version", "0.4.2")
        with patch(
            "appector.updater.verify_checksum_signature",
            return_value=(VERIFY_OK, "signature verified"),
        ):
            return verify_release_update(download, version, **kwargs)


class VerificationTests(VerificationTestCase):
    def test_a_well_formed_download_verifies(self):
        deb = self.build_deb()
        download = self.make_download(
            deb, signature="-----BEGIN PGP SIGNATURE-----\n(fake)\n"
        )

        result = self.verify(download)

        self.assertEqual(result["version"], VERSION)
        self.assertEqual(result["sha256"], _sha256(deb.read_bytes()))
        self.assertEqual(result["signature"], VERIFY_OK)
        self.assertTrue(any("SHA256SUMS" in note for note in result["notes"]))
        # Verified, not deleted.
        self.assertTrue(deb.exists())

    def test_a_tampered_package_is_discarded(self):
        deb = self.build_deb()
        download = self.make_download(deb)
        deb.write_bytes(deb.read_bytes() + b"tampered")

        with self.assertRaisesRegex(UpdateVerificationError, "SHA256SUMS"):
            self.verify(download)

        self.assertFalse(deb.exists())
        self.assertFalse(download["manifest"].exists())

    def test_a_missing_manifest_entry_is_refused(self):
        deb = self.build_deb()
        download = self.make_download(deb)
        # Rewrite the manifest so it lists something else — and record
        # the new manifest's own digest, so the failure under test is the
        # missing entry rather than the manifest's attestation.
        manifest = f"{_sha256(b'other')}  something-else.deb\n".encode()
        download["manifest"].write_bytes(manifest)
        download["assets"]["SHA256SUMS"]["digest"] = f"sha256:{_sha256(manifest)}"

        with self.assertRaisesRegex(UpdateVerificationError, "does not list"):
            self.verify(download)

        self.assertFalse(deb.exists())

    def test_a_github_digest_that_disagrees_is_refused(self):
        deb = self.build_deb()
        download = self.make_download(deb)
        download["assets"][deb.name]["digest"] = "sha256:" + "0" * 64

        with self.assertRaisesRegex(UpdateVerificationError, "digest"):
            self.verify(download)

        self.assertFalse(deb.exists())

    def test_the_wrong_package_name_is_refused(self):
        deb = self.build_deb(package="not-appector")
        download = self.make_download(deb)

        with self.assertRaisesRegex(UpdateVerificationError, "not 'appector'"):
            self.verify(download)

        self.assertFalse(deb.exists())

    def test_the_wrong_architecture_is_refused(self):
        deb = self.build_deb(architecture="amd64")
        download = self.make_download(deb)

        with self.assertRaisesRegex(UpdateVerificationError, "not 'all'"):
            self.verify(download)

    def test_a_version_that_is_not_the_release_version_is_refused(self):
        deb = self.build_deb(version="0.4.9")
        download = self.make_download(deb)

        with self.assertRaisesRegex(UpdateVerificationError, "but the release"):
            self.verify(download)

    def test_a_package_that_is_not_newer_than_the_installed_one_is_refused(self):
        deb = self.build_deb()
        download = self.make_download(deb)

        with self.assertRaisesRegex(UpdateVerificationError, "not newer"):
            self.verify(download, installed_version="0.9.0")

    def test_a_failed_signature_fails_closed_and_discards(self):
        deb = self.build_deb()
        download = self.make_download(deb, signature="garbage")

        with patch(
            "appector.updater.verify_checksum_signature",
            return_value=(VERIFY_FAILED, "signature did not verify"),
        ):
            with self.assertRaisesRegex(UpdateVerificationError, "did not verify"):
                verify_release_update(download, VERSION, installed_version="0.4.2")

        self.assertFalse(deb.exists())

    def test_a_missing_gpgv_keyring_downgrades_to_a_note(self):
        deb = self.build_deb()
        download = self.make_download(deb, signature="garbage")

        # The real verify_checksum_signature: no keyring on this host →
        # VERIFY_UNAVAILABLE, which must not block the download that the
        # two independent digest checks already cover.
        result = verify_release_update(
            download,
            VERSION,
            installed_version="0.4.2",
            keyring="/nonexistent/appector-archive-keyring.gpg",
        )

        self.assertEqual(result["signature"], VERIFY_UNAVAILABLE)
        self.assertTrue(any("keyring" in note for note in result["notes"]))
        self.assertTrue(deb.exists())

    def test_a_release_without_a_signature_says_so(self):
        deb = self.build_deb()
        download = self.make_download(deb)

        result = self.verify(download)

        self.assertEqual(result["signature"], VERIFY_UNAVAILABLE)
        self.assertTrue(
            any("no signed checksum manifest" in note for note in result["notes"])
        )

    def test_an_unreadable_package_is_refused(self):
        deb = self.build_deb()
        # Not a .deb at all — hashed into the manifest first, so the
        # failure under test is the metadata inspection.
        deb.write_bytes(b"this is not a debian package at all")
        download = self.make_download(deb)

        with self.assertRaisesRegex(UpdateVerificationError, "Debian package"):
            self.verify(download)

        self.assertFalse(deb.exists())

    def test_a_missing_manifest_file_is_reported(self):
        deb = self.build_deb()
        download = self.make_download(deb)
        download["manifest"].unlink()

        with self.assertRaises(UpdateVerificationError):
            self.verify(download)

        self.assertFalse(deb.exists())


class InstalledVersionTests(unittest.TestCase):
    def test_a_missing_dpkg_query_means_not_installed(self):
        with patch(
            "appector.updater.subprocess.run", side_effect=FileNotFoundError
        ):
            self.assertIsNone(installed_deb_version())

    def test_a_dpkg_query_error_means_not_installed(self):
        with patch(
            "appector.updater.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["dpkg-query"], 10),
        ):
            self.assertIsNone(installed_deb_version())

    def test_an_installed_version_is_returned(self):
        completed = subprocess.CompletedProcess([], 0, "0.4.2\n", "")
        with patch("appector.updater.subprocess.run", return_value=completed):
            self.assertEqual(installed_deb_version(), "0.4.2")

    def test_a_package_that_is_not_appector_means_not_installed(self):
        completed = subprocess.CompletedProcess([], 1, "", "no packages found")
        with patch("appector.updater.subprocess.run", return_value=completed):
            self.assertIsNone(installed_deb_version())


class SignatureAssetTests(VerificationTestCase):
    """The optional SHA256SUMS.asc leg of the download (roadmap 5.3)."""

    def _package_assets(self, deb, with_signature=True):
        package = deb.read_bytes()
        manifest = f"{_sha256(package)}  {deb.name}\n".encode()
        assets = [
            _asset("SHA256SUMS", size=len(manifest)),
            _asset(deb.name, size=len(package)),
        ]
        if with_signature:
            assets.insert(1, _asset("SHA256SUMS.asc", size=300))
        return assets, manifest, package

    def _open_for(self, manifest, package):
        def _open(url, timeout):
            if url.endswith(".asc"):
                raise URLError("offline")
            body = manifest if url.endswith("SHA256SUMS") else package
            return _FakeResponse(body)

        return _open

    def test_a_signature_asset_that_cannot_be_fetched_fails_closed(self):
        # The release lists a signature, but the host cannot deliver it:
        # nothing may be kept — a half-downloaded update is never offered.
        deb = self.build_deb()
        assets, manifest, package = self._package_assets(deb)

        with patch(
            "appector.updater._open_download",
            side_effect=self._open_for(manifest, package),
        ):
            with self.assertRaises(UpdateDownloadError):
                download_release_update(assets, VERSION)

        self.assertEqual(self._leftovers(), [])

    def test_a_release_without_a_signature_asset_downloads(self):
        # The pre-5.1a layout: no SHA256SUMS.asc in the asset list at
        # all. The two digest checks still cover the package; the
        # verification reports the missing signature as a note.
        deb = self.build_deb()
        assets, manifest, package = self._package_assets(
            deb, with_signature=False
        )

        with patch(
            "appector.updater._open_download",
            side_effect=self._open_for(manifest, package),
        ):
            download = download_release_update(assets, VERSION)

        self.assertIsNone(download["signature"])
        self.assertTrue(download["manifest"].exists())
        self.assertTrue(download["deb"].exists())
        discard_download(download)
        self.assertEqual(self._leftovers(), [])


class DiscardTests(VerificationTestCase):
    def test_discard_removes_every_downloaded_file(self):
        deb = self.build_deb()
        download = self.make_download(deb, signature="sig")

        discard_download(download)

        self.assertFalse(deb.exists())
        self.assertFalse(download["manifest"].exists())
        self.assertFalse(download["signature"].exists())

    def test_discard_tolerates_a_failed_download(self):
        discard_download(None)
        discard_download({})
        discard_download({"deb": "/nonexistent/thing"})


if __name__ == "__main__":
    unittest.main()
