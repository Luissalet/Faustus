"""src/code_graph/js_elements.py -- buttons, links and forms a script creates.

`business_route` looks for the thing a person presses. In a page written in
HTML or JSX the element is in the markup; in a page built by a script it is
three or four statements: create the element, give it a text, attach a
listener. This reads those statements back into one element, from:

* `document.createElement("button")` plus later `btn.textContent = …`,
  `btn.setAttribute(…)`, `btn.append(…)`, `btn.addEventListener(…)`,
  `btn.onclick = …`;
* element helpers: `h("button", { onClick: save }, "Save")`,
  `React.createElement("button", …)`, `el("button", { text: "Save", onclick: save })`;
* `$("<button>Save</button>").on("click", save)`.

Only literal texts count. A label computed at run time leaves the element out.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterator, List, Optional, Tuple

_TAGS = "button|a|input|form|div|span|li|label"
_CREATE_RE = re.compile(rf"""([A-Za-z_$][\w$.]*)\s*=\s*document\.createElement\(\s*['"`]({_TAGS})['"`]""")
_HELPER_RE = re.compile(r"""(?<![\w$])(?:[A-Za-z_$][\w$]*\.)?([A-Za-z_$][\w$]*)\(\s*['"`](button|a|input|form)(?:[.#][\w.#-]*)?['"`]\s*,""")
_JQUERY_RE = re.compile(rf"""(?:([A-Za-z_$][\w$.]*)\s*=\s*)?(?:\$|jQuery)\(\s*(['"`])\s*<({_TAGS})\b([^>]*)>(.*?)\2""", re.S)
_NOT_HELPERS = {"querySelector", "querySelectorAll", "createElement", "closest", "matches", "getElementsByTagName", "describe",
                "it", "test", "expect", "require", "createElementNS", "find", "is"}
_STR = r"""(['"`])((?:\\.|(?!\{q}).)*)\{q}"""
_LABEL_KEYS = r"(?:text|textContent|innerText|innerHTML|label|title|value|html|['\"]?aria-label['\"]?|ariaLabel)"
_WINDOW = 4000


def _literal(text: str) -> Optional[str]:
    m = re.match(r"""\s*(['"`])((?:\\.|(?!\1).)*)\1""", text, re.S)
    if not m or (m.group(1) == "`" and "${" in m.group(2)):
        return None
    return re.sub(r"<[^>]*>", " ", m.group(2)).strip()


def _balanced_end(text: str, start: int) -> int:
    depth, quote, i = 0, "", start
    end = min(len(text), start + _WINDOW)
    while i < end:
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = ""
        elif ch in "'\"`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return end


def _handler(text: str, offset: int) -> Dict[str, Any]:
    """What stands at `offset`: a function name, or an inline function."""
    tail = text[offset:offset + 400]
    name = re.match(r"\s*(?:this\.|window\.)?([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)?)\s*(?:[,;)}\n]|$)", tail)
    if name and name.group(1) not in ("async", "function", "null", "undefined"):
        return {"name": name.group(1), "offset": offset}
    return {"name": "", "offset": offset + len(tail) - len(tail.lstrip())}


def _element(tag: str, texts: List[str], offset: int, *, el_id: str = "",
             handler: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    texts = [t for t in texts if t]
    if not texts and not el_id:
        return None
    return {"tag": tag, "text": texts[0] if texts else "", "texts": texts, "id": el_id, "offset": offset, "handler": handler}


def _of_variable(text: str, var: str, start: int) -> Tuple[List[str], str, Optional[Dict[str, Any]]]:
    """What later statements say about `var`, until it is assigned again."""
    esc = re.escape(var)
    again = re.compile(rf"(?<![\w$.]){esc}\s*=(?!=)").search(text, start)
    body = text[start:min(again.start() if again else len(text), start + _WINDOW)]
    texts, el_id, handler = [], "", None
    for m in re.finditer(rf"(?<![\w$.]){esc}\.(textContent|innerText|innerHTML|value|title|ariaLabel|id)\s*=\s*", body):
        value = _literal(body[m.end():])
        if value and m.group(1) == "id":
            el_id = value
        elif value:
            texts.append(value)
    for m in re.finditer(rf"""(?<![\w$.]){esc}\.setAttribute\(\s*['"](id|aria-label|title|value)['"]\s*,\s*""", body):
        value = _literal(body[m.end():])
        if value and m.group(1) == "id":
            el_id = value
        elif value:
            texts.append(value)
    for m in re.finditer(rf"(?<![\w$.]){esc}\.(?:append|appendChild|text|html)\(\s*(?:document\.createTextNode\(\s*)?", body):
        value = _literal(body[m.end():])
        if value:
            texts.append(value)
    bound = re.search(rf"""(?<![\w$.]){esc}\s*\.\s*(?:(?:addEventListener|on)\(\s*['"](?:click|submit)['"]\s*,\s*|(?:onclick|onsubmit)\s*=\s*|(?:click|submit)\(\s*(?=[\w(]))""", body)
    if bound:
        handler = _handler(text, start + bound.end())
    return texts, el_id, handler


def created_elements(text: str) -> Iterator[Dict[str, Any]]:
    """`{tag, text, texts, id, offset, handler: {name, offset} | None}` for each element built in `text`."""
    if "createElement" in text:
        for m in _CREATE_RE.finditer(text):
            texts, el_id, handler = _of_variable(text, m.group(1), m.end())
            el = _element(m.group(2), texts, m.start(), el_id=el_id, handler=handler)
            if el:
                yield el
    for m in _HELPER_RE.finditer(text):
        if m.group(1) in _NOT_HELPERS and not text[max(0, m.start() - 1):m.end()].lstrip().startswith("React."):
            continue
        opening = text.index("(", m.start())
        end = _balanced_end(text, opening)
        rest_at = m.end()
        rest = text[rest_at:end]
        texts = [v for v in (_literal(rest[k.end():]) for k in re.finditer(rf"(?<![\w$.-]){_LABEL_KEYS}\s*:\s*", rest)) if v]
        el_id = next((v for v in (_literal(rest[k.end():]) for k in re.finditer(r"(?<![\w$.-])id\s*:\s*", rest)) if v), "")
        stripped = rest.strip()
        if stripped.startswith("{"):
            after = rest[rest.index("{"):]
            children = after[_balanced_end(after, 0) + 1:]
        else:
            children = rest
        child = _literal(re.sub(r"^\s*(?:null|undefined)?\s*,?\s*\[?\s*", "", children))
        if child:
            texts.insert(0, child)
        bound = re.search(r"(?<![\w$.-])on:?(?:[cC]lick|[sS]ubmit)\s*:\s*", rest)
        handler = _handler(text, rest_at + bound.end()) if bound else None
        el = _element(m.group(2), texts, m.start(), el_id=el_id, handler=handler)
        if el:
            yield el
    for m in _JQUERY_RE.finditer(text):
        texts = [re.sub(r"<[^>]*>", " ", m.group(5)).strip()] if "${" not in m.group(5) else []
        idm = re.search(r"""\bid\s*=\s*\\?["']([^"'\\]+)""", m.group(4))
        close = _balanced_end(text, text.index("(", m.start(2) - 2 if m.start(2) >= 2 else 0))
        chain = text[close + 1:close + 1 + _WINDOW].split(";", 1)[0]
        label = re.search(r"\.text\(\s*", chain)
        if label and _literal(chain[label.end():]):
            texts.insert(0, _literal(chain[label.end():]) or "")
        bound = re.search(r"""\.(?:on\(\s*['"](?:click|submit)['"]\s*,\s*|(?:click|submit)\(\s*(?=[\w(]))""", chain)
        handler = _handler(text, close + 1 + bound.end()) if bound else None
        if m.group(1) and (handler is None or not any(texts)):
            more, _el_id, later = _of_variable(text, m.group(1), close + 1)
            texts, handler = texts + more, handler or later
        el = _element(m.group(3), texts, m.start(), el_id=idm.group(1) if idm else "", handler=handler)
        if el:
            yield el


__all__ = ["created_elements"]
