"""Use local Qt replies so update tests never contact GitHub."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtCore import QEventLoop, QSettings, Qt, QTimer, QUrl

from main import MainWindow
from tests.qt_support import app, release_window
from update_dialog import LATEST_API, RELEASES, UpdateDialog, parse_release


class UpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.api = self.root / 'latest.json'
        self.target = self.root / '新版.exe'
        self.payload = b'portable application' * 8192
        self.asset = self.root / 'download/v1.10.0/watermark-studio-v1.10.0-windows-x64.exe'
        self.asset.parent.mkdir(parents=True)
        self.asset.write_bytes(self.payload)
        self.data = {'tag_name': 'v1.10.0', 'assets': [{
            'name': self.asset.name, 'size': len(self.payload),
            'digest': 'sha256:' + hashlib.sha256(self.payload).hexdigest(),
            'browser_download_url': 'https://other.invalid/app.exe',
        }]}
        self.enterContext(patch('update_dialog.APP_VERSION', '1.9.9'))
        self.enterContext(patch('update_dialog.LATEST_API', self.api.as_uri()))
        self.enterContext(patch('update_dialog.RELEASES', self.root.as_uri()))
        self.enterContext(patch('update_dialog.QFileDialog.getSaveFileName', return_value=(str(self.target), '')))
        self.dialog = UpdateDialog(None)
        self.dialog.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.addCleanup(release_window, self.dialog)

    def wait_for_reply(self):
        loop = QEventLoop()
        timer = QTimer(loop)
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        self.dialog.reply.finished.connect(loop.quit)
        timer.start(3000)
        loop.exec()
        self.assertIsNone(self.dialog.reply)

    def check(self):
        self.api.write_text(json.dumps(self.data), encoding='utf-8')
        self.dialog.start()
        self.wait_for_reply()

    def test_header_button_checks_only_on_demand(self):
        self.assertEqual(LATEST_API, 'https://api.github.com/repos/lyjxhxn/watermark-studio/releases/latest')
        self.assertEqual(RELEASES, 'https://github.com/lyjxhxn/watermark-studio/releases')
        settings = QSettings(str(self.root / 'settings.ini'), QSettings.Format.IniFormat)
        window = MainWindow(settings, interactive=False, cache_dir=self.root / 'cache')
        self.addCleanup(release_window, window)
        self.assertIsNone(window.update_dialog)
        with patch('main.UpdateDialog', return_value=self.dialog):
            window.update_button.click()
            request = self.dialog.reply
            window.update_button.click()
            self.assertIs(self.dialog.reply, request)
            window.close()
        self.assertIsNone(self.dialog.reply)
        self.assertFalse(self.dialog.isVisible())

    def test_rejects_nonstable_or_invalid_releases(self):
        for data in [{'tag_name': 'v1.10.0', 'prerelease': True}, {'tag_name': 'v1.10.0', 'draft': True},
                     {'tag_name': 'v1.10.0-build.12'}, {'tag_name': '../bad'}, {}, []]:
            with self.subTest(data=data), self.assertRaises(ValueError):
                parse_release(json.dumps(data))

    def test_current_or_older_version_has_no_download(self):
        for tag, heading in [('v1.9.9', '已是最新版本'), ('v1.9.8', '当前版本高于最新正式版')]:
            self.data['tag_name'] = tag
            self.check()
            self.assertEqual(self.dialog.heading.text(), heading)
            self.assertTrue(self.dialog.action_button.isHidden())
            self.dialog.close()

    def test_unverified_asset_falls_back_to_release_page(self):
        self.data['assets'][0]['digest'] = None
        self.check()
        self.assertTrue(self.dialog.action_button.isHidden())
        with patch('update_dialog.QDesktopServices.openUrl') as opened:
            self.dialog.page_button.click()
            opened.assert_called_once_with(QUrl(self.root.as_uri() + '/tag/v1.10.0'))

    def test_network_and_parse_errors_allow_retry(self):
        self.dialog.start()
        self.wait_for_reply()
        for raw in ['not JSON', json.dumps(self.data)]:
            self.assertEqual(self.dialog.action_button.text(), '重试')
            self.api.write_text(raw, encoding='utf-8')
            self.dialog.action_button.click()
            self.wait_for_reply()
        self.assertEqual(self.dialog.action_button.text(), '下载新版')

    def test_newer_version_downloads_and_verifies(self):
        self.check()
        self.assertEqual(self.dialog.heading.text(), '发现新版本 v1.10.0')
        self.assertFalse(self.target.exists())
        self.dialog.action_button.click()
        self.wait_for_reply()
        self.assertEqual(self.dialog.action_button.text(), '打开文件夹')
        self.assertIn(self.target.name, self.dialog.detail.text())
        self.assertEqual(self.dialog.detail.toolTip(), str(self.target))
        self.assertEqual(self.target.read_bytes(), self.payload)

    def test_failed_or_cancelled_download_preserves_existing_file(self):
        self.target.write_bytes(b'original')
        self.check()
        for content in [b'truncated', b'x' * len(self.payload), self.payload + b'extra']:
            self.asset.write_bytes(content)
            self.dialog.action_button.click()
            self.wait_for_reply()
            self.assertEqual(self.dialog.heading.text(), '下载失败')
            self.assertEqual(self.target.read_bytes(), b'original')
        with patch('sys.excepthook') as callback_error:
            self.dialog.action_button.click()
            self.dialog.close_button.click()
            self.dialog.start()
            self.wait_for_reply()
            app.processEvents()
            callback_error.assert_not_called()
        self.assertEqual(self.dialog.action_button.text(), '下载新版')
        self.assertIsNone(self.dialog.reply)
        self.assertIsNone(self.dialog.output)
        self.assertEqual(self.target.read_bytes(), b'original')
