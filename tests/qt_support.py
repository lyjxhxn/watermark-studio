"""One Qt application per test process. Release windows before their temp directories."""
import atexit

from PySide6.QtCore import QEvent, QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
from shiboken6 import delete, isValid

from main import configure_appearance, configure_language


app = QApplication.instance()
if app is None:
    app = QApplication([])
    atexit.register(app.shutdown)
configure_appearance(app)
configure_language(app)


def wait_for_export(window):
    if window.worker is None:
        raise AssertionError('Export did not start')
    loop = QEventLoop()
    timeout = QTimer(loop)
    timeout.setSingleShot(True)
    timeout.timeout.connect(loop.quit)
    window.worker.finished.connect(loop.quit)
    timeout.start(30000)
    loop.exec()
    timeout.stop()
    app.processEvents()
    if window.worker is not None:
        raise AssertionError('Export timed out')


def release_window(window):
    if not isValid(window):
        return
    if getattr(window, 'worker', None) is not None:
        window.cancel_export()
        wait_for_export(window)
    window.close()
    delete(window)
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
