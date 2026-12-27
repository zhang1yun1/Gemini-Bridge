"""Gemini's Quill composer, via the desktop island's Windows UI Automation stack.

Only write to an empty composer or replace a lone, verified mention. Never type
global keystrokes, submit a prompt, read the clipboard or expose the draft.
"""

import hashlib
import re
import threading
import time
from urllib.parse import urlsplit

from .control_store import CHAT_PATH

_lock = threading.Lock()
_prepared = {}

_TICKET_MARKER_RE = re.compile(r"(?:^|\n)\s*会话编号[：:]\s*GB-[0-9A-Za-z-]+\s*(?=\n|$)")
_USER_SR_PREFIX_RE = re.compile(r"^(?:You said|你说|你說)\s+", re.IGNORECASE)
_TITLE_SUFFIX_RE = re.compile(r"\s*[-–—|·]\s*(?:Google\s+)?Gemini\s*$", re.IGNORECASE)
_TITLE_ONLY_RE = re.compile(r"^(?:Google\s+)?Gemini$", re.IGNORECASE)
_GB_FILES_FENCE_RE = re.compile(r"```(?:text)?\s*\nGB_FILES_V1\n[\s\S]*?```")
_GB_FILES_INLINE_RE = re.compile(r"(?:^|\n)GB_FILES_V1\n\{[^\n]*\}\s*(?=\n|$)")
_PERM_PROMPT_QUESTION_RE = re.compile(
    r"(?:要?(?:允许|允許)\s*Gemini\s*使用.{1,120}?[吗嗎][？?]|(?:Do you want to\s+)?allow\s+Gemini\s+to\s+use\s+.{1,120}?\?)",
    re.IGNORECASE,
)
_PERM_PROMPT_DENY_RE = re.compile(r"(?:^|\n)\s*(?:不允许|不允許|Don't allow|Deny)\s*(?:\n|$)", re.IGNORECASE)
_PERM_PROMPT_ALLOW_RE = re.compile(
    r"(?:^|\n)\s*(?:允许一次|允許一次|始终允许|始終允許|一律允許|Allow once|Always allow)\s*(?:\n|$)",
    re.IGNORECASE,
)
_PERM_USER_REPLY_RE = re.compile(
    r"^(?:始终允许|始終允許|一律允許|允许一次|允許一次|不允许|不允許|Always allow|Allow once|Don't allow|Deny)$",
    re.IGNORECASE,
)


def _is_permission_prompt_turn(text):
    value = str(text or "").strip()
    if not value or len(value) > 500:
        return False
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    if len(lines) > 12:
        return False
    if not _PERM_PROMPT_QUESTION_RE.search(value):
        return False
    return bool(_PERM_PROMPT_DENY_RE.search(value) and _PERM_PROMPT_ALLOW_RE.search(value))


def _filter_handoff_turns(turns):
    filtered = []
    skip_next_approval_reply = False
    for turn in turns:
        role = turn.get("role")
        text = str(turn.get("text") or "").strip()
        if not text:
            continue
        if role == "model" and _is_permission_prompt_turn(text):
            skip_next_approval_reply = True
            continue
        if role == "user" and skip_next_approval_reply and _PERM_USER_REPLY_RE.fullmatch(text):
            skip_next_approval_reply = False
            continue
        skip_next_approval_reply = False
        filtered.append({"role": role, "text": text})
    return filtered


def _clean_handoff_title(raw_title):
    title = str(raw_title or "").replace("\ufeff", "").replace("\u200b", "").replace("\ufffc", "").strip()
    title = _TITLE_SUFFIX_RE.sub("", title)
    title = _TITLE_ONLY_RE.sub("", title)
    return " ".join(title.split())[:80]


def _clean_handoff_turn_text(raw_text, role, connector_name=""):
    text = (
        str(raw_text or "")
        .replace("\ufeff", "")
        .replace("\u200b", "")
        .replace("\ufffc", "")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )
    if role == "user":
        text = _TICKET_MARKER_RE.sub("\n", text)
        names = ["Gemini Bridge"]
        clean_conn = str(connector_name or "").strip().removeprefix("@").strip()
        if clean_conn and clean_conn.casefold() != "gemini bridge":
            names.append(clean_conn)
        for name in names:
            escaped = re.escape(name)
            text = re.sub(rf"^\s*@?{escaped}\s*(?:\n+|$)", "", text, flags=re.IGNORECASE)
            text = re.sub(rf"^\s*@?{escaped}\s+", "", text, flags=re.IGNORECASE)
        text = _TICKET_MARKER_RE.sub("\n", text)
    else:
        text = _GB_FILES_FENCE_RE.sub("", text)
        text = _GB_FILES_INLINE_RE.sub("\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _find_chat_document(hwnd):
    from .desktop_island import load_automation

    load_automation()
    from System import IntPtr
    from System.Windows.Automation import (
        AutomationElement, ControlType, PropertyCondition, TreeScope, TreeWalker, ValuePattern,
    )

    root = AutomationElement.FromHandle(IntPtr(hwnd))
    chat = root.FindFirst(
        TreeScope.Descendants, PropertyCondition(AutomationElement.ClassNameProperty, "chat-app")
    )
    if chat is None:
        raise ValueError("Gemini is not ready")
    walker = TreeWalker.RawViewWalker
    node = chat
    for _ in range(10):
        node = walker.GetParent(node)
        if node is None:
            break
        if node.Current.ControlType == ControlType.Document:
            document = node.GetCurrentPattern(ValuePattern.Pattern)
            url = urlsplit(document.Current.Value)
            if url.scheme != "https" or url.hostname != "gemini.google.com":
                raise ValueError("Unexpected Gemini document")
            return chat, node, url.path
    raise ValueError("Gemini document unavailable")


def _name(name):
    value = name.strip().removeprefix("@").strip()
    if not value or len(value) > 128 or not value.isprintable() or "@" in value:
        raise ValueError("Invalid Gemini connector name")
    return value


def _mention(name):
    return f"\ufeff{name}\ufeff"


class _Editor:
    def __init__(self, hwnd):
        from .desktop_island import load_automation

        load_automation()
        from System import IntPtr
        from System.Windows.Automation import (
            AutomationElement, ControlType, PropertyCondition, TreeScope, TreeWalker, ValuePattern,
        )

        self.hwnd = hwnd
        root = AutomationElement.FromHandle(IntPtr(hwnd))
        chat = root.FindFirst(
            TreeScope.Descendants, PropertyCondition(AutomationElement.ClassNameProperty, "chat-app")
        )
        if chat is None:
            raise ValueError("Gemini is not ready")
        walker = TreeWalker.RawViewWalker
        node = chat
        for _ in range(10):
            node = walker.GetParent(node)
            if node is None:
                break
            if node.Current.ControlType == ControlType.Document:
                self.document_node = node
                self.document = node.GetCurrentPattern(ValuePattern.Pattern)
                self.path = self.current_path()
                break
        else:
            node = None
        if node is None:
            raise ValueError("Gemini document unavailable")
        edits = PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit)
        for edit in chat.FindAll(TreeScope.Descendants, edits):
            if edit.Current.IsOffscreen or "ql-editor" not in edit.Current.ClassName.split():
                continue
            node = edit
            for _ in range(10):
                node = walker.GetParent(node)
                if node is None or node.Current.ClassName == "chat-app":
                    break
                if "input-area" in node.Current.ClassName.split():
                    self.edit = edit
                    self.pattern = edit.GetCurrentPattern(ValuePattern.Pattern)
                    if not self.pattern.Current.IsReadOnly:
                        return
                    break
        raise ValueError("Gemini composer unavailable")

    def current_path(self):
        url = urlsplit(self.document.Current.Value)
        if url.scheme != "https" or url.hostname != "gemini.google.com":
            raise ValueError("Unexpected Gemini document")
        return url.path

    def read(self):
        return self.pattern.Current.Value

    def blank(self):
        # Quill exposes localized placeholder text as Value even when empty.
        return "ql-blank" in self.edit.Current.ClassName.split()

    def check(self, expected):
        import win32gui

        if (win32gui.GetForegroundWindow() != self.hwnd or self.edit.Current.IsOffscreen
                or self.current_path() != self.path or self.read() != expected):
            raise ValueError("Gemini window, conversation or draft changed")

    def write(self, expected, value):
        self.check(expected)
        self.pattern.SetValue(value)


def _state(editor, name):
    return {
        "available": True,
        "active": _mention(name).casefold() in editor.read().casefold(),
        "chatPath": editor.path,
    }


def connector_state(hwnd, name):
    try:
        with _lock:
            return _state(_Editor(hwnd), _name(name))
    except Exception:
        # Accessibility elements can disappear during a navigation.
        return {"available": False, "active": False, "chatPath": ""}


def _change(editor, name, active, get_text=None):
    original = editor.read()
    marker = _mention(name).casefold()
    if get_text is None and (marker in original.casefold()) == active:
        return _state(editor, name)
    if active and get_text is None:
        if not editor.blank():
            raise ValueError("Activate the connector before entering a draft")
    elif original.rstrip("\r\n").casefold() != marker and (
        active or _prepared.get(editor.hwnd) != (editor.path, hashlib.sha256(original.encode()).digest())
    ):
        raise ValueError("Only a single connector without a draft can be replaced")

    # Gemini resolves @name automatically. A literal query is not activation.
    request = "@" + name if active else ""
    suffix = ""
    if get_text is not None:
        editor.check(original)
        text = get_text()
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Empty session ticket")
        suffix = " " + text
    editor.write(original, request + suffix)
    deadline = time.monotonic() + 1.5
    while True:
        current = editor.read()
        if editor.current_path() != editor.path:
            raise ValueError("Gemini conversation changed")
        if not active and editor.blank():
            _prepared.pop(editor.hwnd, None)
            return _state(editor, name)
        if active and current.casefold().startswith(marker) and current[len(_mention(name)):].strip() == suffix.strip():
            if suffix:
                _prepared[editor.hwnd] = (editor.path, hashlib.sha256(current.encode()).digest())
            return _state(editor, name)
        if time.monotonic() >= deadline:
            # Roll back only the exact unconverted query, never new user input.
            if active and current == request + suffix:
                editor.write(current, request if get_text else "")
            raise ValueError("Gemini could not confirm the connector change")
        time.sleep(0.04)


def set_connector(hwnd, name, active):
    with _lock:
        return _change(_Editor(hwnd), _name(name), active)


def fill_ticket(hwnd, name, path, get_text):
    with _lock:
        editor = _Editor(hwnd)
        if editor.path != path or not (CHAT_PATH.fullmatch(path) or re.fullmatch(r"/(?:u/\d+/)?(?:app/?)?", path)):
            raise ValueError("Open the intended Gemini conversation first")
        _change(editor, _name(name), True, get_text)
        return True


def has_ticket(hwnd, path, token):
    """Bind a home draft only after finding its token in a sent user turn."""
    if not token or not CHAT_PATH.fullmatch(path):
        return False
    try:
        editor = _Editor(hwnd)
        if editor.path != path:
            return False
        from System.Windows.Automation import TextPattern, TreeWalker

        document = editor.document_node.GetCurrentPattern(TextPattern.Pattern)
        match = document.DocumentRange.FindText(token, False, False)
        if match is None:
            return False
        node = match.GetEnclosingElement()
        for _ in range(16):
            if node is None:
                break
            classes = set(node.Current.ClassName.split())
            if classes & {"user-query", "user-query-container", "user-query-content", "query-text"}:
                return editor.current_path() == path
            if classes & {"chat-app", "model-response", "input-area", "ql-editor"}:
                break
            node = TreeWalker.RawViewWalker.GetParent(node)
    except Exception:
        # The document can be reconstructed while Gemini streams the answer.
        pass
    return False


def _uia_find_first(root, predicate, walker, max_depth=12):
    def walk(node, depth):
        if node is None or depth > max_depth:
            return None
        try:
            if predicate(node):
                return node
        except Exception:
            return None
        child = walker.GetFirstChild(node)
        while child is not None:
            found = walk(child, depth + 1)
            if found is not None:
                return found
            child = walker.GetNextSibling(child)
        return None

    return walk(root, 0)


def _uia_range_text(text_pattern, node):
    if node is None:
        return ""
    try:
        text_range = text_pattern.RangeFromChild(node)
        return str(text_range.GetText(-1) or "") if text_range is not None else ""
    except Exception:
        return ""


def _extract_user_query_text(query_node, text_pattern, walker):
    lines = []
    child = walker.GetFirstChild(query_node)
    while child is not None:
        try:
            classes = set((child.Current.ClassName or "").split())
        except Exception:
            classes = set()
        if not (classes & {"cdk-visually-hidden", "screen-reader-user-query-label"}):
            chunk = _uia_range_text(text_pattern, child).strip()
            if chunk:
                lines.append(chunk)
        child = walker.GetNextSibling(child)
    if lines:
        return "\n".join(lines)
    raw = _uia_range_text(text_pattern, query_node).strip()
    return _USER_SR_PREFIX_RE.sub("", raw, count=1)


def extract_conversation_turns(hwnd, expected_path=None, connector_name=""):
    """Read conversation turns from the Gemini desktop window via UI Automation."""
    with _lock:
        chat, document_node, path = _find_chat_document(hwnd)
        if not CHAT_PATH.fullmatch(path):
            raise ValueError("Open a Gemini conversation first")
        if expected_path and CHAT_PATH.fullmatch(expected_path) and path != expected_path:
            raise ValueError("Open the intended Gemini conversation first")
        from System.Windows.Automation import TextPattern, TreeWalker

        walker = TreeWalker.RawViewWalker
        text_pattern = document_node.GetCurrentPattern(TextPattern.Pattern)
        title = _clean_handoff_title(getattr(document_node.Current, "Name", ""))
        history = _uia_find_first(
            chat,
            lambda el: (el.Current.AutomationId or "") == "chat-history",
            walker,
            max_depth=14,
        )
        if history is None:
            return {"path": path, "title": title, "turns": []}
        containers = []

        def collect_containers(node, depth):
            if node is None or depth > 4:
                return
            try:
                classes = set((node.Current.ClassName or "").split())
            except Exception:
                classes = set()
            if "conversation-container" in classes:
                containers.append(node)
                return
            child = walker.GetFirstChild(node)
            while child is not None:
                collect_containers(child, depth + 1)
                child = walker.GetNextSibling(child)

        collect_containers(history, 0)
        turns = []
        for container in containers:
            query_node = _uia_find_first(
                container,
                lambda el: "query-text" in (el.Current.ClassName or "").split(),
                walker,
                max_depth=10,
            )
            if query_node is None:
                query_node = _uia_find_first(
                    container,
                    lambda el: "query-content" in (el.Current.ClassName or "").split(),
                    walker,
                    max_depth=8,
                )
            if query_node is not None:
                raw_user = _extract_user_query_text(query_node, text_pattern, walker)
                clean_user = _clean_handoff_turn_text(raw_user, "user", connector_name)
                if clean_user:
                    turns.append({"role": "user", "text": clean_user})
            model_node = _uia_find_first(
                container,
                lambda el: (el.Current.AutomationId or "").startswith("message-content-id-"),
                walker,
                max_depth=8,
            )
            if model_node is None:
                model_node = _uia_find_first(
                    container,
                    lambda el: bool(
                        set((el.Current.ClassName or "").split())
                        & {"markdown-main-panel", "markdown", "model-response-text"}
                    ),
                    walker,
                    max_depth=10,
                )
            if model_node is not None:
                raw_model = _uia_range_text(text_pattern, model_node)
                clean_model = _clean_handoff_turn_text(raw_model, "model", connector_name)
                if clean_model:
                    turns.append({"role": "model", "text": clean_model})
        return {"path": path, "title": title, "turns": _filter_handoff_turns(turns)}
