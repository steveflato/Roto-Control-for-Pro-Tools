"""The Roto Bridge app: a small window, a Dock icon and a menu bar icon around the bridge. The interface runs on the main thread, the bridge on its own."""
import os
import plistlib
import queue
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

HOME = Path.home()
LOG = HOME / "Library/Logs/Roto Bridge.log"
AGENT = HOME / "Library/LaunchAgents/com.flato.rotobridge.plist"
LAUNCHER = HOME / "Applications/Roto Bridge.app/Contents/MacOS/roto-bridge"

if __name__ == "__main__":
    LOG.parent.mkdir(parents=True, exist_ok=True)
    sys.stdout = sys.stderr = open(LOG, "w", buffering=1)

import objc                                                             # noqa: E402
from AppKit import (NSAlert, NSAlertFirstButtonReturn, NSApplication,   # noqa: E402
                    NSBackingStoreBuffered, NSButton, NSImage, NSMakeRect, NSMenu, NSMenuItem, NSStatusBar, NSTextField,
                    NSVariableStatusItemLength, NSWindow, NSWorkspace)
from Foundation import NSObject, NSProcessInfo, NSRunLoop, NSRunLoopCommonModes, NSTimer, NSURL  # noqa: E402

import roto_protools as rp                                              # noqa: E402

REGULAR = 0                             # NSApplicationActivationPolicyRegular: has a Dock icon
WINDOW_STYLE = 1 | 2 | 4                # titled, closable, miniaturizable
CHECKBOX = 3                            # NSButtonTypeSwitch
SHOW = Path(tempfile.gettempdir()) / "roto-bridge.show"     # a second launch asks for the window
KEEP_AWAKE = 0x00FFFFFF & ~(1 << 20) | 0xFF00000000     # user-initiated (idle sleep allowed), latency critical


def alert(text, *buttons):
    """Shows a dialog; True if the first button was pressed."""
    NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
    box = NSAlert.alloc().init()
    box.setMessageText_("Roto Bridge")
    box.setInformativeText_(text)
    for title in buttons or ("OK",):
        box.addButtonWithTitle_(title)
    return box.runModal() == NSAlertFirstButtonReturn


class Worker(threading.Thread):
    """Runs the bridge; questions for the user go to the main thread and back."""

    def __init__(self, app):
        super().__init__(daemon=True)
        self.app, self.jobs = app, queue.Queue()
        self.question = self.answer = self.report = None
        self.busy, self.stopping = False, False

    def ask(self, text):
        self.answer, self.question = None, text
        while self.answer is None:
            if self.stopping:
                return False
            self.app.step()
        return self.answer

    def calibrate(self):
        self.report = self.app.calibrate(self.ask)

    def run(self):
        while not self.stopping:
            try:
                self.app.step()
                try:
                    job = self.jobs.get_nowait()
                except queue.Empty:
                    continue
                self.busy = True
                job()
            except Exception:
                if self.stopping:
                    break
                traceback.print_exc()
                if self.busy:
                    self.report = "Something went wrong. Choose Show Log for the details."
            self.busy = False
        self.app.close()


class Controller(NSObject):
    worker = None

    def applicationDidFinishLaunching_(self, _note):
        try:
            self.start()
        except SystemExit as e:
            # Already running: have that one show its window, then leave
            SHOW.touch()
            time.sleep(1.5)
            if SHOW.exists():
                SHOW.unlink()
                alert(str(e).replace("look in the menu bar", "perhaps in a Terminal window"))
            NSApplication.sharedApplication().terminate_(None)
        except Exception:
            traceback.print_exc()
            alert("The bridge couldn't start. The details are in\n" + str(LOG))
            NSApplication.sharedApplication().terminate_(None)

    def applicationShouldHandleReopen_hasVisibleWindows_(self, _app, _visible):
        self.showWindow_(None)          # the Dock icon was clicked
        return True

    def applicationShouldTerminateAfterLastWindowClosed_(self, _app):
        return False

    def applicationWillTerminate_(self, _note):
        if self.worker:                 # let go of faders and modifiers in Pro Tools
            self.worker.stopping = self.app.cancelled = True
            self.worker.join(2)

    @objc.python_method
    def build_window(self):
        self.window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, 320, 216), WINDOW_STYLE, NSBackingStoreBuffered, False)
        self.window.setTitle_("Roto Bridge")
        self.window.setReleasedWhenClosed_(False)
        view = self.window.contentView()
        self.labels = []
        for y in (176, 152, 128):
            label = NSTextField.labelWithString_("")
            label.setFrame_(NSMakeRect(20, y, 280, 20))
            view.addSubview_(label)
            self.labels.append(label)
        self.login_box = NSButton.alloc().initWithFrame_(NSMakeRect(18, 92, 280, 22))
        self.login_box.setButtonType_(CHECKBOX)
        self.login_box.setTitle_("Start at Login")
        self.login_box.setTarget_(self)
        self.login_box.setAction_("toggleLogin:")
        view.addSubview_(self.login_box)
        self.cal_button = self.button(view, "Calibrate…", "calibrate:", 14, 48)
        self.button(view, "Show Log", "showLog:", 160, 48)
        self.button(view, "Refresh Roto", "refreshRoto:", 14, 14)
        self.button(view, "Quit", "quit:", 160, 14)
        self.window.center()

    @objc.python_method
    def button(self, view, title, action, x, y):
        button = NSButton.buttonWithTitle_target_action_(title, self, action)
        button.setFrame_(NSMakeRect(x, y, 146, 32))
        view.addSubview_(button)
        return button

    def showWindow_(self, _sender):
        self.window.makeKeyAndOrderFront_(None)
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)

    @objc.python_method
    def main_menu(self):
        bar, holder, menu = NSMenu.alloc().init(), NSMenuItem.alloc().init(), NSMenu.alloc().init()
        for title, action, key in (("Show Window", "showWindow:", "0"), ("Quit Roto Bridge", "quit:", "q")):
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, key)
            item.setTarget_(self)
            menu.addItem_(item)
        holder.setSubmenu_(menu)
        bar.addItem_(holder)
        NSApplication.sharedApplication().setMainMenu_(bar)

    @objc.python_method
    def log_icon(self):
        """Says in the log where macOS put the menu bar icon."""
        window = self.item.button().window()
        rp.log("menu bar icon: visible=%s, frame=%s, on screen=%s" % (
            self.item.isVisible(), window.frame() if window else None,
            bool(window and window.occlusionState() & 2)))

    def start(self):
        self.app = rp.App(rp.load_config())
        self.app.pumping = False
        self.worker = Worker(self.app)
        bar = NSStatusBar.systemStatusBar()
        self.item = bar.statusItemWithLength_(NSVariableStatusItemLength)
        image = NSImage.imageWithSystemSymbolName_accessibilityDescription_("slider.horizontal.3", "Roto Bridge")
        if image:
            image.setTemplate_(True)
            self.item.button().setImage_(image)
            self.item.button().setImagePosition_(2)     # icon, then text
        self.item.button().setTitle_("Roto")
        self.item.setVisible_(True)
        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)
        self.roto_line = self.add(menu, "", None)
        self.pt_line = self.add(menu, "", None)
        self.name_line = self.add(menu, "", None)
        menu.addItem_(NSMenuItem.separatorItem())
        self.add(menu, "Show Window", "showWindow:")
        self.cal_item = self.add(menu, "Calibrate…", "calibrate:")
        self.login_item = self.add(menu, "Start at Login", "toggleLogin:")
        self.add(menu, "Show Log", "showLog:")
        menu.addItem_(NSMenuItem.separatorItem())
        self.add(menu, "Quit Roto Bridge", "quit:")
        self.item.setMenu_(menu)
        self.timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(0.5, self, "refresh:", None, True)
        NSRunLoop.mainRunLoop().addTimer_forMode_(self.timer, NSRunLoopCommonModes)
        self.build_window()
        self.main_menu()
        self.ticks = 0
        self.refresh_(None)
        self.worker.start()
        # Keeps macOS from slowing the bridge down while it sits in the background
        self.activity = NSProcessInfo.processInfo().beginActivityWithOptions_reason_(
            KEEP_AWAKE, "Live MIDI control")
        if "--login" not in sys.argv:
            self.showWindow_(None)

    @objc.python_method
    def add(self, menu, title, action):
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, "")
        item.setTarget_(self)
        item.setEnabled_(action is not None)
        menu.addItem_(item)
        return item

    def refresh_(self, _timer):
        b, w = self.app.bridge, self.worker
        self.ticks += 1
        if self.ticks in (6, 60):
            self.log_icon()
        if SHOW.exists():
            SHOW.unlink()
            self.showWindow_(None)
        lines = ["Roto-Control: " + ("connected" if b.connected else "not found"),
                 "Pro Tools: " + ("connected" if b.pt_online else "waiting"),
                 "Track names: " + ("full" if b.names and b.names.tracks else "4 letters")]
        for item, label, line in zip((self.roto_line, self.pt_line, self.name_line), self.labels, lines):
            item.setTitle_(line)
            label.setStringValue_(line)
        for control in (self.cal_item, self.cal_button):
            control.setTitle_("Calibrating…" if w.busy else "Calibrate…")
            control.setEnabled_(b.pt_online and not w.busy)
        for control in (self.login_item, self.login_box):
            control.setState_(1 if AGENT.exists() else 0)
        self.item.button().setAppearsDisabled_(not (b.connected and b.pt_online))
        if w.question:
            text, w.question = w.question, None
            w.answer = alert(text, "Continue", "Cancel")
        elif w.report:
            text, w.report = w.report, None
            alert(text)

    def calibrate_(self, _sender):
        self.worker.busy = True
        self.worker.jobs.put(self.worker.calibrate)

    def toggleLogin_(self, _sender):
        if AGENT.exists():
            AGENT.unlink()
        else:
            AGENT.parent.mkdir(parents=True, exist_ok=True)
            AGENT.write_bytes(plistlib.dumps({
                "Label": "com.flato.rotobridge",
                "ProgramArguments": [str(LAUNCHER), "--login"],
                "RunAtLoad": True,
                "ProcessType": "Interactive",
            }))
        self.refresh_(None)

    def refreshRoto_(self, _sender):
        self.worker.jobs.put(self.app.bridge.forget)

    def showLog_(self, _sender):
        NSWorkspace.sharedWorkspace().openURL_(NSURL.fileURLWithPath_(str(LOG)))

    def quit_(self, _sender):
        NSApplication.sharedApplication().terminate_(None)


def main():
    ns = NSApplication.sharedApplication()
    ns.setActivationPolicy_(REGULAR)
    icon = NSImage.imageWithSystemSymbolName_accessibilityDescription_("slider.horizontal.3", "Roto Bridge")
    if icon:
        icon.setSize_((128, 100))
        ns.setApplicationIconImage_(icon)
    controller = Controller.alloc().init()
    ns.setDelegate_(controller)
    ns.run()


if __name__ == "__main__":
    os.chdir(Path(__file__).parent)
    main()
