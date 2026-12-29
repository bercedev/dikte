"""The parts of AppKit a dictation needs on macOS and Qt does not reach.

Window and activation policies that Qt does not expose.

The first is keeping the indicator on screen. Qt draws it as a tool window,
which on macOS is an NSPanel, and an NSPanel is hidden by the system the moment
its application stops being the active one. For a dictation indicator that is
exactly backwards: you press the shortcut inside some other program, so Dikte is
never the active application, and the one window that has something to say
disappears as soon as you look away from it. Three settings AppKit has and Qt
does not expose:

  hidesOnDeactivate = NO      stay put when another application comes forward
  collectionBehavior          show on whichever desktop is in front, including
                              over a full screen window, and stay out of Cmd+Tab
  nonactivating panel         come to the front without bringing Dikte with it

The second is putting the front back. Opening the microphone activates Dikte
whatever the indicator does, so app.py watches for that and calls activate()
here. See _give_the_front_back() there for the measurement.

Home and Settings instead need to join the active Space when explicitly
requested, without acquiring the indicator's all-Spaces or panel policy.

Done through the Objective-C runtime rather than a binding, because Dikte has no
third party Python packages and this is a handful of messages to three objects.
The runtime is loaded in _appkit() rather than at import, the way paste.py loads
its frameworks in _macos_api(): that is the one function a test fakes, and it is
what lets the tests below run on a machine that has no AppKit at all.
"""

import ctypes
import ctypes.util
import os
import platform
import sys

from PyQt6 import QtWidgets, sip
from PyQt6.QtCore import QThread
from PyQt6.QtGui import QGuiApplication

# NSWindowCollectionBehavior, as of the macOS these names come from:
CAN_JOIN_ALL_SPACES = 1 << 0
MOVE_TO_ACTIVE_SPACE = 1 << 1
IGNORES_CYCLE = 1 << 6        # not a window Cmd+Tab should ever land on
FULL_SCREEN_AUXILIARY = 1 << 8
BEHAVIOUR = CAN_JOIN_ALL_SPACES | IGNORES_CYCLE | FULL_SCREEN_AUXILIARY

# NSWindowStyleMaskNonactivatingPanel. Without it, ordering the indicator to
# the front brings Dikte to the front with it, and the application the user was
# typing in loses focus the moment they start dictating: the Cmd+V at the end
# then lands on the indicator instead of their document. Qt has no flag for
# this; WA_ShowWithoutActivating governs the show, not what the panel does to
# the application afterwards.
NONACTIVATING_PANEL = 1 << 7

_appkit_runtime = None


class _Rect(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double),
                ("width", ctypes.c_double), ("height", ctypes.c_double)]


class _AppKit:
    """objc_msgSend under the signatures this file sends it through.

    It has no fixed signature of its own, and calling it through the wrong
    argument or return types is how a Mac crashes rather than raises, so each
    one is spelled out once here and used by name below.
    """

    def __init__(self, objc):
        self.objc = objc
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        self.ask = self._as(ctypes.c_void_p)
        self.ask_bool = self._as(ctypes.c_bool)
        self.ask_pid = self._as(ctypes.c_int)          # pid_t is an int32
        self.ask_unsigned = self._as(ctypes.c_ulong)   # NSUInteger
        self.ask_signed = self._as(ctypes.c_long)      # NSInteger
        self.tell_bool = self._as(None, ctypes.c_bool)
        self.tell_unsigned = self._as(None, ctypes.c_ulong)
        self.ask_of_class = self._as(ctypes.c_bool, ctypes.c_void_p)
        self.ask_of_pid = self._as(ctypes.c_void_p, ctypes.c_int)
        self.ask_with_options = self._as(ctypes.c_bool, ctypes.c_ulong)
        if platform.machine() == "x86_64":
            stret = ctypes.cast(objc.objc_msgSend_stret, ctypes.CFUNCTYPE(
                None, ctypes.POINTER(_Rect), ctypes.c_void_p, ctypes.c_void_p))

            def ask_rect(obj, selector):
                rect = _Rect()
                stret(ctypes.byref(rect), obj, selector)
                return rect

            self.ask_rect = ask_rect
        else:
            self.ask_rect = self._as(_Rect)
        self.ask_rect_arg = self._as(ctypes.c_void_p, _Rect)
        self.tell_rect = self._as(None, _Rect)
        self.tell_double = self._as(None, ctypes.c_double)
        self.tell_object = self._as(None, ctypes.c_void_p)
        self.tell_positioned = self._as(None, ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p)
        self.ask_object = self._as(ctypes.c_void_p, ctypes.c_void_p)
        self.ask_string = self._as(ctypes.c_void_p, ctypes.c_char_p)
        self.tell = self._as(None)

    def _as(self, returns, *arguments):
        return ctypes.cast(self.objc.objc_msgSend, ctypes.CFUNCTYPE(
            returns, ctypes.c_void_p, ctypes.c_void_p, *arguments))

    def selector(self, name):
        return self.objc.sel_registerName(name)

    def shared(self, class_name, selector):
        """A class's singleton, e.g. +[NSWorkspace sharedWorkspace]."""
        return ctypes.c_void_p(self.ask(
            ctypes.c_void_p(self.objc.objc_getClass(class_name)),
            self.selector(selector)))


def _appkit():
    """The Objective-C runtime, loaded the first time something needs it.

    Loaded here rather than at import so that this module can be imported on a
    machine that has no AppKit: the tests stand on macOS from a Linux machine
    and back, and this is the one function they replace to do it.
    """
    global _appkit_runtime
    if _appkit_runtime is None:
        _appkit_runtime = _AppKit(
            ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc")))
    return _appkit_runtime


class _Point(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


def _native_menu():
    # Search the extension's dependencies even when Qt was loaded RTLD_LOCAL.
    method = ctypes.CDLL(QtWidgets.__file__)._ZN5QMenu8toNSMenuEv
    method.argtypes = [ctypes.c_void_p]
    method.restype = ctypes.c_void_p
    return method


def popup_tray_menu(menu, geometry):
    """Show the system menu instead of a Qt-drawn window.

    A selected action can run before this returns. False means the native
    menu could not be opened, so the caller should show the Qt menu instead.
    """
    try:
        api = _appkit()
        native = _native_menu()(sip.unwrapinstance(menu))
        if not native:
            return False
        primary = QGuiApplication.primaryScreen()
        screen = (QGuiApplication.screenAt(geometry.center())
                  if not geometry.isEmpty() else None)
        if (primary and screen and screen.geometry().contains(geometry)
                and geometry.top() <= screen.availableGeometry().top()):
            point = _Point(geometry.x(), primary.geometry().height()
                           - geometry.y() - geometry.height())
        else:
            point = api._as(_Point)(
                api.objc.objc_getClass(b"NSEvent"), api.selector(b"mouseLocation"))
        popup = api._as(ctypes.c_bool, ctypes.c_void_p, _Point, ctypes.c_void_p)
        popup(native, api.selector(b"popUpMenuPositioningItem:atLocation:inView:"),
              None, point, None)
        return True
    except (AttributeError, OSError, RuntimeError, ValueError):
        return False
def glass_class():
    """The glass class, or False where AppKit cannot provide it."""
    if sys.platform != "darwin" or QGuiApplication.platformName() != "cocoa":
        return False
    try:
        return _appkit().objc.objc_getClass(b"NSGlassEffectView") or False
    except (AttributeError, ctypes.ArgumentError, OSError, RuntimeError, ValueError):
        return False


class Glass:
    """A retained glass sibling, behind the current Qt native view."""

    def __init__(self):
        self.view = None
        self.parent = None
        self.window = None
        self.api = None
        self.available = None
        self.dark = None
        self.shadow = False
        self.shadow_changed = False

    def detach(self):
        view, parent, window = self.view, self.parent, self.window
        api, shadow_changed, shadow = self.api, self.shadow_changed, self.shadow
        self.view = self.parent = self.window = self.api = None
        self.shadow_changed = False
        self.dark = None
        if not api:
            return
        # The native window can be gone before QWidget emits destroyed.
        # These retains keep its original parent and window valid for cleanup.
        for obj, selector, value in ((window if shadow_changed else None, b"setHasShadow:", shadow),
                                     (view, b"removeFromSuperview", None),
                                     (view, b"release", None),
                                     (parent, b"release", None),
                                     (window, b"release", None)):
            if obj:
                try:
                    if selector == b"setHasShadow:":
                        api.tell_bool(ctypes.c_void_p(obj), api.selector(selector), value)
                    else:
                        api.tell(ctypes.c_void_p(obj), api.selector(selector))
                except (AttributeError, ctypes.ArgumentError, OSError, RuntimeError, ValueError):
                    pass

    def reset(self):
        self.available = None

    def update(self, widget, x, y, width, height, alpha, dark, radius):
        app = QGuiApplication.instance()
        if (QGuiApplication.platformName() != "cocoa" or app is None
                or QThread.currentThread() != app.thread()):
            return False
        try:
            api = _appkit()
            cls = api.objc.objc_getClass
            sel = api.selector
            if self.available is None:
                available_class = glass_class()
                workspace = api.shared(b"NSWorkspace", b"sharedWorkspace")
                self.available = (available_class if available_class and not api.ask_bool(
                    workspace, sel(b"accessibilityDisplayShouldReduceTransparency")) else 0)
                self.transaction = cls(b"CATransaction")
            if not self.available:
                self.detach()
                return False
            native = ctypes.c_void_p(int(widget.winId()))
            if not self.view:
                parent = api.ask(native, sel(b"superview"))
                window = api.ask(native, sel(b"window"))
                if not parent or not window:
                    return False
                self.api = api
                self.parent = api.ask(ctypes.c_void_p(parent), sel(b"retain"))
                self.window = api.ask(ctypes.c_void_p(window), sel(b"retain"))
                self.view = api.ask(ctypes.c_void_p(self.available), sel(b"alloc"))
                self.view = api.ask_rect_arg(ctypes.c_void_p(self.view), sel(b"initWithFrame:"),
                                             _Rect(0, 0, 0, 0))
                if not self.view:
                    self.detach()
                    return False
                view = ctypes.c_void_p(self.view)
                api.tell_unsigned(view, sel(b"setStyle:"), 0)
                self.shadow = api.ask_bool(ctypes.c_void_p(window), sel(b"hasShadow"))
                api.tell_positioned(ctypes.c_void_p(parent), sel(b"addSubview:positioned:relativeTo:"),
                                    view, -1, native)
                self.shadow_changed = True
                api.tell_bool(ctypes.c_void_p(window), sel(b"setHasShadow:"), False)
            view = ctypes.c_void_p(self.view)
            frame = api.ask_rect(native, sel(b"frame"))
            transaction = ctypes.c_void_p(self.transaction)
            api.tell(transaction, sel(b"begin"))
            try:
                api.tell_bool(transaction, sel(b"setDisableActions:"), True)
                api.tell_rect(view, sel(b"setFrame:"),
                              _Rect(frame.x + x, frame.y + y, width, height))
                api.tell_double(view, sel(b"setCornerRadius:"), radius)
                api.tell_double(view, sel(b"setAlphaValue:"), alpha)
                if dark != self.dark:
                    name = b"NSAppearanceNameDarkAqua" if dark else b"NSAppearanceNameAqua"
                    string = api.ask_string(ctypes.c_void_p(cls(b"NSString")),
                                            sel(b"stringWithUTF8String:"), name)
                    appearance = api.ask_object(ctypes.c_void_p(cls(b"NSAppearance")),
                                                sel(b"appearanceNamed:"), ctypes.c_void_p(string))
                    api.tell_object(view, sel(b"setAppearance:"), ctypes.c_void_p(appearance))
                    self.dark = dark
            finally:
                api.tell(transaction, sel(b"commit"))
            return True
        except (AttributeError, ctypes.ArgumentError, OSError, RuntimeError, ValueError):
            self.detach()
            return False


def frontmost_pid():
    """Which application is in front, by process id, or None when unasked.

    A process id rather than the object itself: the object would have to be
    retained to survive the trip, and a number needs nothing looking after it.
    """
    try:
        api = _appkit()
        workspace = api.shared(b"NSWorkspace", b"sharedWorkspace")
        running = ctypes.c_void_p(api.ask(
            workspace, api.selector(b"frontmostApplication")))
        if not running:
            return None
        return int(api.ask_pid(running, api.selector(b"processIdentifier")))
    except Exception:
        return None


def reduce_motion():
    """Whether the user has asked AppKit to reduce motion."""
    try:
        api = _appkit()
        workspace = api.shared(b"NSWorkspace", b"sharedWorkspace")
        return bool(api.ask_bool(
            workspace, api.selector(b"accessibilityDisplayShouldReduceMotion")))
    except Exception:
        return False


def activate(pid):
    """Put the application with that process id back in front.

    False when it has gone away in the meantime, or when the message could not
    be sent at all: a dictation is not worth failing over the window behind it.
    """
    if not pid:
        return False
    try:
        api = _appkit()
        running = ctypes.c_void_p(api.ask_of_pid(
            ctypes.c_void_p(api.objc.objc_getClass(b"NSRunningApplication")),
            api.selector(b"runningApplicationWithProcessIdentifier:"),
            int(pid)))
        if not running:
            return False
        # activateWithOptions: rather than the deprecated activate, and with no
        # options: bringing every one of its windows forward is not asked for,
        # only the application it was before Dikte took the front from it.
        return bool(api.ask_with_options(
            running, api.selector(b"activateWithOptions:"), 0))
    except Exception:
        return False


def is_frontmost():
    """Whether Dikte itself is the application in front.

    By process id rather than -[NSRunningApplication isActive] on our own
    process, which stays true once the application has ever been activated:
    measured True with another application plainly in front.
    """
    pid = frontmost_pid()
    return pid is not None and pid == os.getpid()


def _is_panel(api, window):
    """Whether this window is an NSPanel, which is the only kind the
    nonactivating bit is legal on: setting it on a plain NSWindow raises an
    Objective-C exception, and an exception through ctypes takes the process
    down with it."""
    panel = api.objc.objc_getClass(b"NSPanel")
    if not panel:
        return False
    return bool(api.ask_of_class(window, api.selector(b"isKindOfClass:"),
                                 ctypes.c_void_p(panel)))


def keep_on_screen(widget):
    """Ask the window behind `widget` to stay while other programs are used.

    Silent when anything is not as expected: an indicator that cannot be made
    to linger is still an indicator, and a dictation should not fail over the
    window it is drawn in.
    """
    # Only the Cocoa backend hands out a real NSView. Under the offscreen
    # platform the tests run on, winId() is a number that means something else
    # entirely, and sending an Objective-C message to it is how a test run
    # turns into a crash.
    if QGuiApplication.platformName() != "cocoa":
        return False
    try:
        api = _appkit()
        view = ctypes.c_void_p(int(widget.winId()))
        window = api.ask(view, api.selector(b"window"))
        if not window:
            return False
        window = ctypes.c_void_p(window)
        api.tell_bool(window, api.selector(b"setHidesOnDeactivate:"), False)
        api.tell_unsigned(window, api.selector(b"setCollectionBehavior:"),
                          BEHAVIOUR)
        # Only a panel may carry the nonactivating bit, and only a panel is
        # asked to: on anything else the message raises, and an Objective-C
        # exception through ctypes takes the process with it.
        if _is_panel(api, window):
            mask = api.ask_unsigned(window, api.selector(b"styleMask"))
            if not mask & NONACTIVATING_PANEL:
                api.tell_unsigned(window, api.selector(b"setStyleMask:"),
                                  mask | NONACTIVATING_PANEL)
        return True
    except (AttributeError, OSError, RuntimeError, ValueError):
        return False


def move_to_active_space(widget):
    """Let a requested Home/Settings window join the user's current Space.

    AppKit moves a window with this policy when it becomes active, instead of
    switching the user to its old Space. Unlike the indicator's policy, it
    remains on one Space. Keep unrelated collection flags and all style bits.
    Call before showing or restoring the window, which can activate it.
    """
    if QGuiApplication.platformName() != "cocoa":
        return False
    try:
        api = _appkit()
        view = ctypes.c_void_p(int(widget.winId()))
        window = api.ask(view, api.selector(b"window"))
        if not window:
            return False
        window = ctypes.c_void_p(window)
        behavior = api.ask_unsigned(window, api.selector(b"collectionBehavior"))
        wanted = (behavior & ~CAN_JOIN_ALL_SPACES) | MOVE_TO_ACTIVE_SPACE
        if wanted != behavior:
            api.tell_unsigned(window, api.selector(b"setCollectionBehavior:"), wanted)
        return True
    except (AttributeError, OSError, RuntimeError, ValueError):
        return False
