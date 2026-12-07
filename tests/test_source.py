import copy
import contextlib
import io
import os
from pathlib import Path
import plistlib
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

from scripts import source


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.app = {
            "name": "Example", "bundleIdentifier": "org.example.app",
            "developerName": "Example", "localizedDescription": "A synthetic fixture.",
            "iconURL": "https://example.org/icon.png",
            "versions": [{"version": "1.0", "date": "2026-01-01T00:00:00Z",
                          "downloadURL": "https://example.org/1.0.ipa", "size": 2048, "minOSVersion": "15.0"}],
            "update": {"type": "github-release", "url": "https://github.com/Example/App", "regex": r"Example.*[.]ipa"},
        }
        self.asset = {"name": "Example.ipa", "browser_download_url":
                      "https://github.com/Example/App/releases/download/v1.2/Example.ipa", "size": 2048}
        self.release = {"published_at": "2026-06-01T00:00:00Z", "assets": [self.asset]}
        self.meta = {"CFBundleIdentifier": "org.example.app", "CFBundleShortVersionString": "1.2",
                     "CFBundleVersion": "7", "MinimumOSVersion": "16.0"}

    def attempt(self):
        return source.check_update(self.app, fetch_release=lambda _: self.release,
                                   read_metadata=lambda *_: self.meta)

    def test_existing_feed_is_byte_identical(self):
        files = {p.stem: source.load_json(p) for p in (source.ROOT / "apps").glob("*.json")}
        self.assertEqual(source.json_text(source.build(files)).encode(), (source.ROOT / "apps.json").read_bytes())

    def test_build_derives_legacy_fields_only(self):
        app = source.build({"example": self.app})["apps"][0]
        self.assertNotIn("update", app)
        self.assertEqual(app["versionDate"], app["versions"][0]["date"])
        self.assertEqual(app["downloadURL"], app["versions"][0]["downloadURL"])

    def test_duplicate_bundle_id_rejected(self):
        with self.assertRaisesRegex(ValueError, "重复 Bundle ID"):
            source.build({"first": self.app, "second": copy.deepcopy(self.app)})

    def test_handwritten_compatibility_fields_rejected(self):
        self.app["version"] = "99.0"
        with self.assertRaisesRegex(ValueError, "兼容字段"):
            source.build({"example": self.app})

    def test_manual_manifest_works(self):
        del self.app["update"]
        self.assertEqual(len(source.build({"example": self.app})["apps"]), 1)

    def test_valid_package_adds_version_and_keeps_old(self):
        updated, note = self.attempt()
        self.assertEqual(note, "1.2")
        self.assertEqual(updated["versions"][0]["minOSVersion"], "16.0")
        self.assertEqual(updated["versions"][0]["buildVersion"], "7")
        self.assertEqual(updated["versions"][1], self.app["versions"][0])

    def test_tag_without_matching_ipa_does_not_update(self):
        self.release["assets"] = [{"name": "example.zip"}]
        self.assertIsNone(self.attempt()[0])

    def test_multiple_matches_rejected(self):
        self.release["assets"].append({"name": "Example-other.ipa"})
        with self.assertRaisesRegex(ValueError, "多个 IPA"):
            self.attempt()

    def use_regex(self, pattern):
        self.app["update"]["regex"] = pattern

    def test_regex_matches_full_filename_case_insensitively(self):
        self.use_regex(r"example-[0-9]+[.][0-9]+[.]ipa")
        self.asset["name"] = "Example-1.2.IPA"
        self.release["assets"].extend([
            {"name": "old-Example-1.2.ipa"}, {"name": "Example-1.2-beta.ipa"}, {"name": "Example-1.2.zip"},
        ])
        self.assertEqual(self.attempt()[1], "1.2")

    def test_regex_is_limited_to_ipa_assets(self):
        self.use_regex(".*")
        self.release["assets"] = [{"name": "Example.zip"}]
        self.assertIsNone(self.attempt()[0])

    def test_regex_multiple_results_rejected(self):
        self.use_regex(r"example.*[.]ipa")
        self.release["assets"].append({"name": "Example-extra.ipa"})
        with self.assertRaisesRegex(ValueError, "多个 IPA"):
            self.attempt()

    def test_github_url_accepts_repo_and_releases_page(self):
        for suffix in ("", "/", "/releases", "/releases/"):
            with self.subTest(suffix=suffix):
                url = "https://github.com/Example/App" + suffix
                self.assertEqual(source.github_release_repo(url), "Example/App")
                self.app["update"]["url"] = url
                self.assertEqual(self.attempt()[1], "1.2")

    def test_github_url_rejects_other_origins_and_extra_paths(self):
        for url in ("Example/App", "http://github.com/Example/App",
                    "https://github.com.invalid/Example/App", "https://github.com@invalid/Example/App",
                    "https://github.com/Example/App/releases/tag/v1", "https://github.com/Example/..",
                    "https://github.com/Example/App?branch=main"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "url"):
                self.app["update"]["url"] = url
                source.build({"example": self.app})

    def test_regex_configuration_validation(self):
        self.app["update"]["asset"] = "Example*.ipa"
        with self.assertRaisesRegex(ValueError, "type、url、regex"):
            source.build({"example": self.app})
        del self.app["update"]["asset"]
        for pattern in ("(", "", "x" * 161):
            with self.subTest(pattern=pattern), self.assertRaisesRegex(ValueError, "regex"):
                self.app["update"]["regex"] = pattern
                source.build({"example": self.app})

    def test_wrong_package_rejected(self):
        self.meta["CFBundleIdentifier"] = "org.example.other"
        with self.assertRaisesRegex(ValueError, "Bundle ID"):
            self.attempt()

    def test_force_rechecks_same_download_url_without_adding_duplicate(self):
        self.app["versions"][0]["downloadURL"] = self.asset["browser_download_url"]
        self.app["versions"][0]["buildVersion"] = "7"
        self.meta["CFBundleShortVersionString"] = "1.0"
        seen = []
        def metadata(asset, repo):
            seen.append((asset["name"], repo))
            return self.meta
        self.assertIsNone(source.check_update(self.app, fetch_release=lambda _: self.release, read_metadata=metadata)[0])
        self.assertEqual(seen, [])
        result = source.check_update(self.app, force=True, fetch_release=lambda _: self.release, read_metadata=metadata)
        updated, note = result
        self.assertEqual(note, "同版本已走完更新流程，不追加重复记录")
        self.assertEqual(len(updated["versions"]), 1)
        self.assertEqual(updated["versions"][0]["version"], "1.0")
        self.assertEqual(updated["versions"][0]["date"], self.release["published_at"])
        self.assertEqual(seen, [("Example.ipa", "Example/App")])

    def test_build_bump_counts(self):
        self.app["versions"][0]["buildVersion"] = "6"
        self.meta["CFBundleShortVersionString"] = "1.0"
        self.assertEqual(self.attempt()[0]["versions"][0]["buildVersion"], "7")

    def test_package_version_takes_priority_over_release_tag(self):
        self.release["tag_name"] = "99.9"
        self.meta["CFBundleShortVersionString"] = "0.9"
        self.assertIsNone(self.attempt()[0])

    def test_untrusted_metadata_requires_minimum_os(self):
        del self.meta["MinimumOSVersion"]
        with self.assertRaisesRegex(ValueError, "最低 iOS"):
            self.attempt()

    def test_plist_read_without_extracting_or_running_ipa(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fixture.ipa"
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("Payload/Test.app/Info.plist", plistlib.dumps(self.meta, fmt=plistlib.FMT_BINARY))
                z.writestr("Payload/Test.app/PlugIns/Sub.appex/Info.plist", plistlib.dumps({}))
            self.assertEqual(source.read_ipa(path), self.meta)

    def test_cli_isolates_failure_and_writes_summary(self):
        good = self.app
        bad = copy.deepcopy(good)
        bad["bundleIdentifier"] = "org.example.second"
        updated, _ = self.attempt()

        def fake_check(app, *, force=False, report=None):
            if app["bundleIdentifier"] == bad["bundleIdentifier"]:
                raise ValueError("fixture download failed")
            return updated, "1.2"

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "apps").mkdir()
            for name, app in {"good": good, "bad": bad}.items():
                source.atomic_text(root / "apps" / f"{name}.json", source.json_text(app))
            summary = root / "summary"
            output = root / "github-output"
            common = {"GITHUB_STEP_SUMMARY": str(summary), "GITHUB_OUTPUT": str(output)}
            with patch.object(source, "ROOT", root), patch.object(source, "check_update", side_effect=fake_check), \
                    patch.dict(os.environ, common), contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                with patch("sys.argv", ["source", "update", "good", "--dry-run"]):
                    self.assertEqual(source.main(), 0)
                self.assertFalse((root / "apps.json").exists())
                preview = root / "preview"
                preview.mkdir()
                with patch("sys.argv", ["source", "update", "good", "--force"]), \
                        patch.object(source.tempfile, "mkdtemp", return_value=str(preview)):
                    self.assertEqual(source.main(), 0)
                self.assertEqual(source.load_json(preview / "apps/good.json"), updated)
                self.assertEqual(source.load_json(preview / "apps.json")["apps"][1]["version"], "1.2")
                self.assertIn(f"force_output={preview}", output.read_text())
                self.assertFalse((root / "apps.json").exists())
                self.assertEqual(source.load_json(root / "apps/good.json"), good)
                with patch("sys.argv", ["source", "update"]):
                    self.assertEqual(source.main(), 1)
                self.assertEqual(source.load_json(root / "apps/good.json"), updated)
                self.assertEqual(source.load_json(root / "apps/bad.json"), bad)
                feed = source.load_json(root / "apps.json")
                self.assertEqual([app["version"] for app in feed["apps"]], ["1.0", "1.2"])
                self.assertIn("| bad | 失败 |", summary.read_text())
                self.assertIn("failures=1", output.read_text())

    def test_download_progress_and_size_validation(self):
        data = b"synthetic package"
        notes, dest = [], io.BytesIO()
        source.download_chunks(io.BytesIO(data), dest, len(data), notes.append)
        self.assertEqual(dest.getvalue(), data)
        self.assertIn("100%", str(notes[-1]))
        with self.assertRaisesRegex(ValueError, "下载大小"):
            source.download_chunks(io.BytesIO(data), io.BytesIO(), len(data) + 1, notes.append)

    def test_terminal_redraws_one_progress_line(self):
        class TtyBuffer(io.StringIO):
            def isatty(self):
                return True

        stream = TtyBuffer()
        with patch.dict(os.environ, {"TERM": "xterm", "CI": ""}):
            report = source.TerminalReporter("example", stream)
            report(source.DownloadProgress(0, 100))
            report(source.DownloadProgress(50, 100))
            report(source.DownloadProgress(100, 100))
            report("校验安装包")
        text = stream.getvalue()
        self.assertEqual(text.count("\r"), 3)
        self.assertEqual(text.count("\n"), 2)
        self.assertIn("[###############---------------]", text)
        self.assertIn("[##############################] 100%", text)
        self.assertTrue(text.endswith("example：校验安装包\n"))

    def test_noninteractive_progress_has_no_terminal_escape(self):
        stream = io.StringIO()
        report = source.TerminalReporter("example", stream)
        report(source.DownloadProgress(100, 100))
        self.assertIn("100%", stream.getvalue())
        self.assertNotIn("\x1b", stream.getvalue())

    def test_check_reports_phase_before_fetch(self):
        events = []
        def releases(repo):
            self.assertEqual(events, ["查询 GitHub Releases"])
            return None
        self.assertIsNone(source.check_update(self.app, fetch_release=releases, report=events.append)[0])

    def test_app_deadline_interrupts_stale_operation(self):
        with self.assertRaises(TimeoutError), source.app_deadline(0.02):
            time.sleep(0.5)
        with source.app_deadline(1):
            pass

    def test_duplicate_json_keys_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bad.json"
            path.write_text('{"key": 1, "key": 2}')
            with self.assertRaisesRegex(ValueError, "重复 JSON 字段"):
                source.load_json(path)


if __name__ == "__main__":
    unittest.main()
