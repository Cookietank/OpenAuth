from collections import deque
import os
import re
import sys
import time

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

STATUS_HANDLED = "handled"
STATUS_NOT_FOUND = "not_found"
STATUS_ABORTED = "aborted"

OTP_INPUT_ID_RE = re.compile(r"(idTxtBx_SAOTCC_OTC|otc|totp|otp)", re.I)
OTP_INPUT_NAME_RE = re.compile(
    r"(enter code|verification code|one-time code|authenticator.*code|6-digit|security code)",
    re.I,
)
ALT_WAY_RE = re.compile(
    r"(sign in another way|i can't use my.*app right now|other ways to sign in)",
    re.I,
)
USE_CODE_RE = re.compile(r"(use a verification code)", re.I)
SUBMIT_BTN_RE = re.compile(r"^(verify|sign in|next|submit|continue)$", re.I)
SUBMIT_ID_RE = re.compile(r"(idSubmit_SAOTCC_Continue)", re.I)


def _walk_win_controls(root_ctrl, max_depth=14, max_nodes=400, timeout_secs=1.2):
    deadline = time.monotonic() + timeout_secs
    queue = deque([(root_ctrl, 0)])
    visited = 0
    while queue and visited < max_nodes and time.monotonic() < deadline:
        ctrl, depth = queue.popleft()
        visited += 1
        yield ctrl
        if depth >= max_depth:
            continue
        try:
            children = ctrl.GetChildren()
        except Exception:
            continue
        for child in children:
            queue.append((child, depth + 1))


def _find_win_otp_edit(fg):
    for ctrl in _walk_win_controls(fg):
        try:
            ctype = ctrl.ControlTypeName
            if ctype != "EditControl":
                continue
            auto_id = ctrl.AutomationId or ""
            name = ctrl.Name or ""
            if OTP_INPUT_ID_RE.search(auto_id) or OTP_INPUT_NAME_RE.search(name):
                if ctrl.IsEnabled:
                    return ctrl
        except Exception:
            continue
    return None


def _find_win_action(fg, pattern):
    for ctrl in _walk_win_controls(fg):
        try:
            ctype = ctrl.ControlTypeName
            if ctype not in ("ButtonControl", "HyperlinkControl", "ListItemControl", "MenuItemControl", "TextControl"):
                continue
            name = ctrl.Name or ""
            if name and pattern.search(name) and ctrl.IsEnabled:
                return ctrl
        except Exception:
            continue
    return None


def _find_win_submit(fg):
    for ctrl in _walk_win_controls(fg):
        try:
            if ctrl.ControlTypeName != "ButtonControl" or not ctrl.IsEnabled:
                continue
            auto_id = ctrl.AutomationId or ""
            name = (ctrl.Name or "").strip()
            if SUBMIT_ID_RE.search(auto_id) or SUBMIT_BTN_RE.match(name):
                return ctrl
        except Exception:
            continue
    return None


def _invoke_win_control(ctrl):
    try:
        inv = ctrl.GetInvokePattern()
        if inv is not None:
            inv.Invoke()
            return True
    except Exception:
        pass
    try:
        ctrl.Click(simulateMove=False)
        return True
    except Exception:
        return False


def _inject_and_submit_win(fg, edit_ctrl, get_fresh_code_fn):
    code = get_fresh_code_fn()
    if not code:
        return False

    injected = False
    try:
        vp = edit_ctrl.GetValuePattern()
        if vp is not None:
            vp.SetValue(code)
            injected = True
    except Exception:
        pass

    if not injected:
        try:
            edit_ctrl.SetFocus()
            edit_ctrl.SendKeys("{Ctrl}a{Back}" + str(code), interval=0.01)
            injected = True
        except Exception:
            return False

    submit_btn = _find_win_submit(fg)
    if submit_btn is not None and _invoke_win_control(submit_btn):
        return True

    try:
        edit_ctrl.SetFocus()
        edit_ctrl.SendKeys("{Enter}")
    except Exception:
        pass
    return True


def _poll_win_for(fg, finder_fn, timeout_secs=6.0, interval=0.15):
    deadline = time.monotonic() + timeout_secs
    while time.monotonic() < deadline:
        found = finder_fn(fg)
        if found is not None:
            return found
        time.sleep(interval)
    return None


def _try_windows_uia(get_fresh_code_fn, notify_fn=None):
    try:
        import uiautomation as auto
    except ImportError:
        return STATUS_NOT_FOUND, "uiautomation unavailable"

    action_taken = False
    try:
        with auto.UIAutomationInitializerInThread():
            fg = auto.GetForegroundControl()
            if fg is None:
                return STATUS_NOT_FOUND, "no foreground window"

            try:
                if fg.ProcessId == os.getpid():
                    return STATUS_NOT_FOUND, "foreground window is OpenAuth"
            except Exception:
                pass

            # 1. Direct OTP box already visible
            otp_edit = _find_win_otp_edit(fg)
            if otp_edit is not None:
                action_taken = True
                if _inject_and_submit_win(fg, otp_edit, get_fresh_code_fn):
                    return STATUS_HANDLED, "Filled code via Windows UIA"
                return STATUS_ABORTED, "Failed to inject code into verification box"

            # 2. Method chooser screen ("Use a verification code")
            use_code_ctrl = _find_win_action(fg, USE_CODE_RE)
            if use_code_ctrl is not None:
                action_taken = True
                if not _invoke_win_control(use_code_ctrl):
                    return STATUS_ABORTED, "Could not click 'Use a verification code'"
                otp_edit = _poll_win_for(fg, _find_win_otp_edit)
                if otp_edit is not None and _inject_and_submit_win(fg, otp_edit, get_fresh_code_fn):
                    return STATUS_HANDLED, "Navigated & filled via Windows UIA"
                return STATUS_ABORTED, "Timed out waiting for verification code box"

            # 3. Push screen ("Sign in another way" / "I can't use my app right now")
            alt_way_ctrl = _find_win_action(fg, ALT_WAY_RE)
            if alt_way_ctrl is not None:
                action_taken = True
                if not _invoke_win_control(alt_way_ctrl):
                    return STATUS_ABORTED, "Could not click 'Sign in another way'"

                deadline = time.monotonic() + 6.0
                while time.monotonic() < deadline:
                    otp_edit = _find_win_otp_edit(fg)
                    if otp_edit is not None:
                        if _inject_and_submit_win(fg, otp_edit, get_fresh_code_fn):
                            return STATUS_HANDLED, "Completed flow via Windows UIA"
                        return STATUS_ABORTED, "Failed to inject code into verification box"

                    use_code_ctrl = _find_win_action(fg, USE_CODE_RE)
                    if use_code_ctrl is not None:
                        _invoke_win_control(use_code_ctrl)
                        otp_edit = _poll_win_for(fg, _find_win_otp_edit)
                        if otp_edit is not None and _inject_and_submit_win(fg, otp_edit, get_fresh_code_fn):
                            return STATUS_HANDLED, "Completed Microsoft flow via Windows UIA"
                        return STATUS_ABORTED, "Timed out waiting for verification code box"

                    time.sleep(0.15)

                return STATUS_ABORTED, "Timed out waiting for verification options"

            return STATUS_NOT_FOUND, "No recognizable UI controls"
    except Exception as exc:
        if action_taken:
            return STATUS_ABORTED, f"UIA error mid-flow: {exc}"
        return STATUS_NOT_FOUND, f"UIA inspection skipped: {exc}"


def _ax_get(elem, attr):
    try:
        import ApplicationServices
        err, val = ApplicationServices.AXUIElementCopyAttributeValue(elem, attr, None)
        if err == 0:
            return val
    except Exception:
        pass
    return None


def _walk_mac_ax(root_elem, max_depth=12, max_nodes=300, timeout_secs=1.2):
    deadline = time.monotonic() + timeout_secs
    queue = deque([(root_elem, 0)])
    visited = 0
    while queue and visited < max_nodes and time.monotonic() < deadline:
        elem, depth = queue.popleft()
        visited += 1
        yield elem
        if depth >= max_depth:
            continue
        children = _ax_get(elem, "AXChildren")
        if children:
            for child in children:
                queue.append((child, depth + 1))


def _try_macos_ax(get_fresh_code_fn, notify_fn=None):
    try:
        import ApplicationServices
        if not ApplicationServices.AXIsProcessTrusted():
            return STATUS_NOT_FOUND, "macOS Accessibility permission not granted"
    except ImportError:
        return STATUS_NOT_FOUND, "ApplicationServices unavailable"

    action_taken = False
    try:
        sys_elem = ApplicationServices.AXUIElementCreateSystemWide()
        focused_app = _ax_get(sys_elem, "AXFocusedApplication")
        focused_win = _ax_get(focused_app, "AXFocusedWindow") if focused_app else None
        if focused_win is None:
            return STATUS_NOT_FOUND, "no focused macOS window"

        def find_ax_otp(win):
            for el in _walk_mac_ax(win):
                role = _ax_get(el, "AXRole") or ""
                if role != "AXTextField":
                    continue
                ident = _ax_get(el, "AXIdentifier") or ""
                desc = _ax_get(el, "AXDescription") or ""
                placeholder = _ax_get(el, "AXPlaceholderValue") or ""
                if OTP_INPUT_ID_RE.search(str(ident)) or OTP_INPUT_NAME_RE.search(f"{desc} {placeholder}"):
                    return el
            return None

        def find_ax_submit(win):
            for el in _walk_mac_ax(win):
                role = _ax_get(el, "AXRole") or ""
                if role != "AXButton":
                    continue
                title = str(_ax_get(el, "AXTitle") or "").strip()
                if SUBMIT_BTN_RE.match(title):
                    return el
            return None

        otp_el = find_ax_otp(focused_win)
        if otp_el is not None:
            action_taken = True
            code = get_fresh_code_fn()
            if not code:
                return STATUS_ABORTED, "No TOTP code available"
            ApplicationServices.AXUIElementSetAttributeValue(otp_el, "AXValue", str(code))
            submit_el = find_ax_submit(focused_win)
            if submit_el is not None:
                ApplicationServices.AXUIElementPerformAction(submit_el, "AXPress")
            return STATUS_HANDLED, "Filled code via macOS AX"

        return STATUS_NOT_FOUND, "No recognizable AX controls"
    except Exception as exc:
        if action_taken:
            return STATUS_ABORTED, f"macOS AX error mid-flow: {exc}"
        return STATUS_NOT_FOUND, f"macOS AX skipped: {exc}"


def try_smart_autologin(get_fresh_code_fn, notify_fn=None):
    """Attempt zero-timing UIA/AX auto-login; return (status, detail)."""
    if IS_WIN:
        return _try_windows_uia(get_fresh_code_fn, notify_fn=notify_fn)
    if IS_MAC:
        return _try_macos_ax(get_fresh_code_fn, notify_fn=notify_fn)
    return STATUS_NOT_FOUND, "Unsupported platform for UIA"
