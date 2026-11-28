import gc
import os
import sys
from types import ModuleType
from pathlib import Path
from unittest.mock import ANY, MagicMock, Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

# Disable auto-loading third-party pytest plugins that may pull native Qt backends.
os.environ.setdefault("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")

# Ensure the project sources are importable as ``src`` to match legacy tests.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

if "iPhotos" not in sys.modules:
    pkg = ModuleType("iPhotos")
    pkg.__path__ = [str(ROOT)]  # type: ignore[attr-defined]
    sys.modules["iPhotos"] = pkg

HAS_PYSIDE6 = True
HAS_QTWIDGETS = False
try:
    import PySide6  # type: ignore  # noqa: F401
except ImportError:
    HAS_PYSIDE6 = False

# Helper to conditionally mock modules
def ensure_module(name: str, mock_obj: object = None) -> None:
    try:
        __import__(name)
    except ImportError:
        if name not in sys.modules:
            if mock_obj is None:
                mock_obj = MagicMock()
                mock_obj.__spec__ = MagicMock()
            sys.modules[name] = mock_obj
            # Attach as attribute to parent (e.g., PySide6.QtWidgets)
            parent_name, _, attr = name.rpartition(".")
            if parent_name and parent_name in sys.modules:
                setattr(sys.modules[parent_name], attr, mock_obj)

if HAS_PYSIDE6:
    # Attempt to import QtWidgets; if unavailable, allow tests guarded with importorskip to skip.
    try:
        from PySide6 import QtWidgets  # type: ignore
        QWidget = QtWidgets.QWidget
        QApplication = QtWidgets.QApplication
        HAS_QTWIDGETS = True
    except ImportError:
        QWidget = MagicMock()
        QApplication = None

    # Provide minimal QApplication/QCoreApplication shims when PySide6 QtWidgets is unavailable
    if not HAS_QTWIDGETS:
        class _MockQApplication:
            _instance = None

            def __init__(self, *args, **kwargs):
                type(self)._instance = self

            @classmethod
            def instance(cls):
                return cls._instance

            def processEvents(self):
                return None

        QApplication = _MockQApplication  # type: ignore

    # Force-mock QtOpenGLWidgets and QtOpenGL to avoid segmentation faults in headless environment.
    if HAS_QTWIDGETS:
        class MockQOpenGLWidget(QWidget):
            class UpdateBehavior:
                NoPartialUpdate = object()
                PartialUpdate = object()

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._format = None
                self._update_behavior = self.UpdateBehavior.PartialUpdate

            def setFormat(self, surface_format):
                self._format = surface_format

            def format(self):
                return self._format

            def setUpdateBehavior(self, behavior):
                self._update_behavior = behavior

            def updateBehavior(self):
                return self._update_behavior

            def makeCurrent(self): pass
            def doneCurrent(self): pass
            def context(self): return MagicMock()

        mock_gl_widgets = MagicMock()
        mock_gl_widgets.QOpenGLWidget = MockQOpenGLWidget
        sys.modules["PySide6.QtOpenGLWidgets"] = mock_gl_widgets

        sys.modules["PySide6.QtOpenGL"] = MagicMock()

    # PySide6.QtGui needs special handling for mocks if it is missing
    try:
        import PySide6.QtGui
    except ImportError:
        if "PySide6.QtGui" not in sys.modules:
            mock_gui = MagicMock()
            mock_gui.__spec__ = MagicMock()

            # Define dummy classes for types used in type hints or Slots
            class MockQtClass:
                def __init__(self, *args, **kwargs): pass
                def __getattr__(self, name): return MagicMock()

            class MockQImage(MockQtClass):
                def isNull(self) -> bool: return False
                def width(self) -> int: return 0
                def height(self) -> int: return 0
                def copy(self, *_args, **_kwargs) -> "MockQImage": return self
                def save(self, *_args, **_kwargs) -> bool: return True
            class MockQColor(MockQtClass): pass
            class MockQPixmap(MockQtClass): pass
            class MockQIcon(MockQtClass): pass
            class MockQPainter(MockQtClass): pass
            class MockQPen(MockQtClass): pass
            class MockQBrush(MockQtClass): pass
            class MockQMouseEvent(MockQtClass): pass
            class MockQResizeEvent(MockQtClass): pass
            class MockQPaintEvent(MockQtClass): pass
            class MockQPalette(MockQtClass):
                class ColorRole:
                    Window = 1
                    WindowText = 2
                    Base = 3
                    AlternateBase = 4
                    ToolTipBase = 5
                    ToolTipText = 6
                    Text = 7
                    Button = 8
                    ButtonText = 9
                    BrightText = 10
                    Link = 11
                    Highlight = 12
                    HighlightedText = 13
                    Mid = 14
                    Midlight = 15
                    Shadow = 16
                    Dark = 17

            mock_gui.QImage = MockQImage
            mock_gui.QColor = MockQColor
            mock_gui.QPixmap = MockQPixmap
            mock_gui.QIcon = MockQIcon
            mock_gui.QPainter = MockQPainter
            mock_gui.QPen = MockQPen
            mock_gui.QBrush = MockQBrush
            mock_gui.QMouseEvent = MockQMouseEvent
            mock_gui.QResizeEvent = MockQResizeEvent
            mock_gui.QPaintEvent = MockQPaintEvent
            mock_gui.QPalette = MockQPalette

            sys.modules["PySide6.QtGui"] = mock_gui
            if "PySide6" in sys.modules:
                setattr(sys.modules["PySide6"], "QtGui", mock_gui)

    ensure_module("PySide6.QtSvg")

    # Provide QtTest shim if unavailable
    try:
        import PySide6.QtTest  # type: ignore  # noqa: F401
    except ImportError:
        qt_test_module = ModuleType("PySide6.QtTest")

        class QSignalSpy(list):
            def __init__(self, signal):
                super().__init__()
                self._signal = signal
                if hasattr(signal, "connect"):
                    signal.connect(self._capture)

            def _capture(self, *args):
                self.append(args)

            def count(self):
                return len(self)

        class QTest:
            @staticmethod
            def qWait(_ms: int) -> None:
                return None

        qt_test_module.QSignalSpy = QSignalSpy
        qt_test_module.QTest = QTest
        sys.modules["PySide6.QtTest"] = qt_test_module
        if "PySide6" in sys.modules:
            setattr(sys.modules["PySide6"], "QtTest", qt_test_module)
    else:
        ensure_module("PySide6.QtTest")

    # Mock OpenGL to avoid display dependency
    ensure_module("OpenGL")
if "OpenGL" in sys.modules and isinstance(sys.modules["OpenGL"], MagicMock):
    sys.modules["OpenGL.GL"] = MagicMock()


def pytest_collection_modifyitems(config, items):
    """Skip Qt-heavy tests when QtWidgets backend is unavailable."""
    if HAS_QTWIDGETS:
        return
    import pytest

    skip_qt = pytest.mark.skip(reason="QtWidgets backend unavailable (missing libEGL)")
    for item in items:
        nodeid = item.nodeid.lower()
        if "ui/" in nodeid or "gui" in nodeid or "qwidget" in nodeid or "qtwidgets" in nodeid:
            item.add_marker(skip_qt)


def pytest_ignore_collect(collection_path, config):
    """Avoid importing Qt-dependent test modules when QtWidgets is missing."""
    if HAS_QTWIDGETS:
        return None  # defer to --ignore flags and other mechanisms
    path_str = str(collection_path)
    if "/ui/" in path_str or "/gui/" in path_str:
        return True
    return None


class _PatchProxy:
    def __init__(self, owner):
        self._owner = owner

    def __call__(self, target, *args, **kwargs):
        return self._owner._start_patch(patch(target, *args, **kwargs))

    def object(self, target, attribute, *args, **kwargs):
        return self._owner._start_patch(
            patch.object(target, attribute, *args, **kwargs)
        )

    def dict(self, in_dict, values=(), clear=False, **kwargs):
        return self._owner._start_patch(
            patch.dict(in_dict, values=values, clear=clear, **kwargs)
        )


class _SimpleMocker:
    Mock = Mock
    MagicMock = MagicMock
    ANY = ANY
    call = call

    def __init__(self):
        self._patchers = []
        self.patch = _PatchProxy(self)

    def _start_patch(self, patcher):
        started = patcher.start()
        self._patchers.append(patcher)
        return started

    def stopall(self):
        while self._patchers:
            self._patchers.pop().stop()


import pytest


@pytest.fixture(autouse=True)
def _cleanup_library_runtime_controllers(monkeypatch):
    """Ensure runtime-controller tests do not leak Qt worker threads."""

    if not HAS_PYSIDE6:
        yield
        return

    try:
        from iPhoto.library import runtime_controller
    except (ImportError, RuntimeError):
        yield
        return

    controllers = []
    original_init = runtime_controller.LibraryRuntimeController.__init__

    def tracked_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        controllers.append(self)

    monkeypatch.setattr(
        runtime_controller.LibraryRuntimeController,
        "__init__",
        tracked_init,
    )

    try:
        yield
    finally:
        for controller in reversed(controllers):
            shutdown = getattr(controller, "shutdown", None)
            if not callable(shutdown):
                continue
            try:
                shutdown()
            except RuntimeError:
                pass

        try:
            from PySide6.QtWidgets import QApplication

            app = QApplication.instance()
            if app is not None:
                app.processEvents()
        except RuntimeError:
            pass


@pytest.fixture()
def mocker():
    helper = _SimpleMocker()
    try:
        yield helper
    finally:
        helper.stopall()


class _SignalBlocker:
    def __init__(self, signal):
        self.args = None
        self._signal = signal

    def __enter__(self):
        if hasattr(self._signal, "connect"):
            self._signal.connect(self._capture)
        return self

    def __exit__(self, _exc_type, _exc, _tb):
        return False

    def _capture(self, *args):
        self.args = list(args)


class _SimpleQtBot:
    def __init__(self):
        self._widgets = []

    def addWidget(self, widget):
        self._widgets.append(widget)

    def waitSignal(self, signal, *args, **kwargs):
        return _SignalBlocker(signal)

    def mouseClick(self, widget, button, *args, **kwargs):
        from PySide6.QtTest import QTest

        QTest.mouseClick(widget, button, *args, **kwargs)

    def mouseMove(self, widget, pos=None, *args, **kwargs):
        from PySide6.QtTest import QTest

        if pos is None:
            QTest.mouseMove(widget, *args, **kwargs)
            return
        QTest.mouseMove(widget, pos, *args, **kwargs)

    def close_widgets(self):
        while self._widgets:
            widget = self._widgets.pop()
            close = getattr(widget, "close", None)
            if callable(close):
                close()
            delete_later = getattr(widget, "deleteLater", None)
            if callable(delete_later):
                delete_later()


_TEST_QAPPLICATION = None


def _test_qapplication():
    """Return one strongly-held QApplication for the entire pytest process.

    PySide may destroy the C++ application when the last Python wrapper is
    collected.  GUI modules retain QIcon/QPixmap objects across function-scoped
    fixtures, so recreating QApplication later in the same process can leave
    those native resources attached to a dead application and crash in QtSvg.
    """

    global _TEST_QAPPLICATION

    from PySide6.QtWidgets import QApplication

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _TEST_QAPPLICATION = app
    return app


@pytest.fixture(scope="session", autouse=True)
def _keep_test_qapplication_alive():
    """Keep one QApplication alive for the complete pytest process.

    A number of older GUI test modules still provide local ``qapp`` fixtures.
    Without an application created at session start, the first such fixture can
    create Qt's application and then release its final Python reference at
    module teardown.  Recreating QApplication later leaves cached QIcon and
    QPixmap instances tied to the destroyed native application and can crash
    QtSvg on Linux.  Starting the shared application here makes every local
    fixture reuse the same process-lifetime instance.
    """

    if not HAS_PYSIDE6 or not HAS_QTWIDGETS:
        yield
        return

    global _TEST_QAPPLICATION

    app = _test_qapplication()
    try:
        yield
    finally:
        # PySide otherwise destroys QApplication from its interpreter-shutdown
        # hook, after Python-owned Qt callbacks and module globals have already
        # begun disappearing.  Shut the binding down while pytest's fixture
        # graph is still intact so native QRhi resources are released in Qt's
        # normal application teardown order.
        gc.collect()
        app.shutdown()
        _TEST_QAPPLICATION = None
        gc.collect()


@pytest.fixture()
def qapp():
    app = _test_qapplication()
    yield app
    app.processEvents()


@pytest.fixture()
def qtbot():
    app = _test_qapplication()
    helper = _SimpleQtBot()
    try:
        yield helper
    finally:
        helper.close_widgets()
        app.processEvents()


@pytest.fixture()
def stub_face_model_root(tmp_path: Path, monkeypatch) -> Path:
    """Let mocked face inference run without depending on installed models."""
    from iPhoto.library.workers import face_scan_worker

    model_root = tmp_path / "models"
    monkeypatch.delenv("IPHOTO_FACE_MODEL_DIR", raising=False)
    monkeypatch.setattr(face_scan_worker, "resolve_face_model_dir", lambda _cache: model_root)
    return model_root


@pytest.fixture()
def map_platform(monkeypatch):
    """Simulate one maps platform without changing Python/Qt's host platform."""
    from types import SimpleNamespace

    from maps import map_sources

    def configure(platform):
        binary_root = Path("tiles") / "extension" / "bin"
        suffix = ".exe" if platform == "win32" else ""
        helper = binary_root / f"osmand_render_helper{suffix}"
        helpers = (helper,)
        if platform != "darwin":
            helpers += (binary_root / f"osmand_render_helper_sdk{suffix}",)
        library_suffix = {"win32": ".dll", "darwin": ".dylib", "linux": ".so"}[platform]
        widget = binary_root / f"osmand_native_widget{library_suffix}"
        mingw_widget = binary_root / f"libosmand_native_widget{library_suffix}"
        sdk_root = Path("tools") / "osmand_render_helper_native" / (
            "dist-macosx" if platform == "darwin" else "dist-linux"
        )
        values = {
            "sys": SimpleNamespace(platform=platform),
            "DEFAULT_HELPER_RELATIVE_PATH": helper,
            "DEFAULT_HELPER_RELATIVE_PATHS": helpers,
            "DEFAULT_NATIVE_WIDGET_RELATIVE_PATH": widget,
            "DEFAULT_NATIVE_WIDGET_RELATIVE_PATH_MSVC": widget,
            "DEFAULT_NATIVE_WIDGET_RELATIVE_PATH_MINGW": mingw_widget,
            "DEFAULT_NATIVE_WIDGET_RELATIVE_PATHS": (widget, mingw_widget),
            "SDK_HELPER_RELATIVE_PATHS": () if platform == "win32" else (sdk_root / helper.name,),
            "SDK_NATIVE_WIDGET_RELATIVE_PATHS": () if platform == "win32" else (
                sdk_root / widget.name, sdk_root / mingw_widget.name
            ),
        }
        for name, value in values.items():
            monkeypatch.setattr(map_sources, name, value)
        return platform

    return configure
