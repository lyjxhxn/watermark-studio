"""On-demand checks and verified portable EXE downloads from GitHub Releases."""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

from PySide6.QtCore import QIODevice, QSaveFile, QStandardPaths, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QLabel, QMessageBox, QProgressBar, QPushButton, QVBoxLayout,
)

from version import APP_VERSION

REPOSITORY = 'lyjxhxn/watermark-studio'
LATEST_API = f'https://api.github.com/repos/{REPOSITORY}/releases/latest'
RELEASES = f'https://github.com/{REPOSITORY}/releases'


@dataclass(frozen=True)
class Release:
    tag: str
    size: int = 0
    digest: str = ''

    @property
    def filename(self):
        return f'watermark-studio-{self.tag}-windows-x64.exe'

    @property
    def version(self):
        return tuple(map(int, self.tag.removeprefix('v').split('.')))


def parse_release(raw):
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get('draft') or data.get('prerelease'):
        raise ValueError('Expected a published stable release')
    tag = data.get('tag_name')
    if not isinstance(tag, str) or not re.fullmatch(r'v?[0-9]{1,9}(?:\.[0-9]{1,9}){2}', tag):
        raise ValueError('Invalid release tag')
    release = Release(tag)
    # A release can be visible before the Windows build has finished uploading.
    for asset in data.get('assets') or []:
        if not isinstance(asset, dict) or asset.get('name') != release.filename:
            continue
        size, digest = asset.get('size'), asset.get('digest')
        if (type(size) is int and size > 0 and isinstance(digest, str)
                and re.fullmatch(r'sha256:[a-f0-9]{64}', digest)):
            return Release(tag, size, digest.removeprefix('sha256:'))
    return release


class UpdateDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle('检查更新')
        self.setFixedWidth(430)
        self.network = QNetworkAccessManager(self)
        self.network.setAutoDeleteReplies(True)
        self.reply = self.output = None
        self.finished.connect(self.cancel_request)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(14)
        self.heading = QLabel()
        self.heading.setObjectName('section')
        self.detail = QLabel()
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setWordWrap(True)
        self.detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        layout.addWidget(self.heading)
        layout.addWidget(self.detail)
        layout.addWidget(self.progress)
        buttons = QHBoxLayout()
        self.page_button = QPushButton('查看发布页')
        self.page_button.clicked.connect(self.open_release)
        buttons.addWidget(self.page_button)
        buttons.addStretch()
        self.close_button = QPushButton('关闭')
        self.close_button.clicked.connect(self.reject)
        buttons.addWidget(self.close_button)
        self.action_button = QPushButton()
        self.action_button.setObjectName('primary')
        self.action_button.clicked.connect(lambda: self.action())
        buttons.addWidget(self.action_button)
        layout.addLayout(buttons)

    def start(self):
        if not self.isVisible():
            self.check()
            self.show()
        self.raise_()
        self.activateWindow()

    def display(self, heading, detail, button='', action=None):
        self.heading.setText(heading)
        self.detail.setText(detail)
        self.detail.setToolTip('')
        self.progress.setVisible(self.reply is not None)
        self.close_button.setText('取消' if self.reply is not None else '关闭')
        self.action = action
        self.action_button.setText(button)
        self.action_button.setVisible(action is not None)
        self.adjustSize()

    def open_release(self):
        path = f'tag/{self.release.tag}' if self.release else 'latest'
        url = f'{RELEASES}/{path}'
        if not QDesktopServices.openUrl(QUrl(url)):
            QMessageBox.warning(self, '无法打开浏览器', f'请在浏览器中打开：\n{url}')

    def cancel_request(self):
        # A cancelled reply can still deliver queued readyRead/finished signals.
        reply, self.reply = self.reply, None
        if reply is not None:
            reply.abort()
        if self.output is not None:
            if self.output.isOpen():
                self.output.cancelWriting()
            self.output = None

    def request(self, url, accept):
        request = QNetworkRequest(QUrl(url))
        request.setRawHeader(b'User-Agent', f'WatermarkStudio/{APP_VERSION}'.encode())
        request.setRawHeader(b'Accept', accept)
        request.setTransferTimeout(15000)
        self.reply = self.network.get(request)

    def check(self):
        self.release = None
        self.request(LATEST_API, b'application/vnd.github+json')
        self.reply.finished.connect(self.checked)
        self.progress.setRange(0, 0)
        self.display('正在检查更新…', f'当前版本 v{APP_VERSION}，正在查询 GitHub 最新正式版。')

    def checked(self):
        if self.reply is None or self.sender() is not self.reply:
            return
        reply, self.reply = self.reply, None
        if reply.error() != QNetworkReply.NetworkError.NoError:
            self.display('检查更新失败', '无法从 GitHub 获取版本信息，请检查网络或稍后重试。', '重试', self.check)
            return
        try:
            self.release = parse_release(bytes(reply.readAll()))
        except (ValueError, TypeError):
            self.display('检查更新失败', '无法识别 GitHub 返回的正式版信息，请查看发布页。', '重试', self.check)
            return
        release = self.release
        current = tuple(map(int, APP_VERSION.split('.')))
        versions = f'当前版本 v{APP_VERSION}    ·    GitHub 最新正式版 {release.tag}'
        if release.version <= current:
            self.display('已是最新版本' if release.version == current else '当前版本高于最新正式版', versions)
        elif release.digest:
            self.display(f'发现新版本 {release.tag}',
                         f'当前版本 v{APP_VERSION}    ·    Windows x64    ·    {release.size / 1024**2:.1f} MB\n'
                         '下载后将自动校验文件。关闭旧版后，双击新文件即可使用。',
                         '下载新版', self.download)
        else:
            self.display(f'发现新版本 {release.tag}', f'当前版本 v{APP_VERSION}。暂时没有可校验的 EXE，请查看发布页。')

    def download(self):
        folder = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
        filename, _ = QFileDialog.getSaveFileName(
            self, '保存新版水印工坊', str(Path(folder) / self.release.filename), 'Windows 应用程序 (*.exe)')
        if not filename:
            return
        self.output = QSaveFile(filename)
        if not self.output.open(QIODevice.OpenModeFlag.WriteOnly):
            self.download_error('无法写入所选位置，请换一个文件夹。')
            return
        self.hash = hashlib.sha256()
        self.request(f'{RELEASES}/download/{self.release.tag}/{self.release.filename}', b'application/octet-stream')
        self.reply.readyRead.connect(self.write_chunk)
        self.reply.finished.connect(self.downloaded)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.display(f'正在下载 {self.release.tag}…', '下载完成后将自动校验 SHA-256。')

    def write_chunk(self):
        if self.reply is None or self.sender() is not self.reply:
            return
        chunk = bytes(self.reply.readAll())
        if self.output.pos() + len(chunk) > self.release.size:
            self.download_error('下载文件大小异常，已丢弃。')
        elif self.output.write(chunk) != len(chunk):
            self.download_error('无法保存文件，请检查磁盘空间或换一个文件夹。')
        else:
            self.hash.update(chunk)
            percent = self.output.pos() * 100 // self.release.size
            if percent != self.progress.value():
                self.progress.setValue(percent)
                self.heading.setText(f'正在下载 {self.release.tag}    ·    {percent}%')

    def download_error(self, message):
        self.cancel_request()
        self.display('下载失败', message, '重新下载', self.download)

    def downloaded(self):
        if self.reply is None or self.sender() is not self.reply:
            return
        reply, self.reply = self.reply, None
        if reply.error() != QNetworkReply.NetworkError.NoError:
            self.download_error('下载中断，请检查网络或前往 GitHub 发布页下载。')
        elif self.output.pos() != self.release.size or self.hash.hexdigest() != self.release.digest:
            self.download_error('文件未通过校验，已丢弃。请重新下载。')
        elif not self.output.commit():
            self.download_error('无法保存新版，请换一个文件夹。')
        else:
            path = Path(self.output.fileName())
            self.output = None
            name = self.detail.fontMetrics().elidedText(path.name, Qt.TextElideMode.ElideMiddle, self.detail.width())
            self.display('下载完成，文件已通过校验', f'{name}\n\n请先关闭旧版，再双击下载的 EXE 运行新版。',
                         '打开文件夹', lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent))))
            self.detail.setToolTip(str(path))
