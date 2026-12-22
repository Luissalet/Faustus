"""src/miniapps/shell.py -- the page around a mini app's code: written, read back, served and saved as one file.

What is stored is a normal page (index.html of the panel folder) that a person can read: a title, the app's own style
and its code between two marks. Serving it adds the data and the kit build the app was tested with. Saving it to a file
puts everything inside, so it opens from a disk with no Faustus and no network.
"""
from __future__ import annotations

import html as _html
import json
import re
from typing import Any, Dict, List, Optional

KIT_BASE = "/api/miniapps/kit"
OPEN_CODE, CLOSE_CODE = "/* app */", "/* end */"
_CODE = re.compile(re.escape(OPEN_CODE) + r"\n(.*?)\n" + re.escape(CLOSE_CODE), re.S)
_STYLE = re.compile(r'<style id="app-css">\n?(.*?)\n?</style>', re.S)
_ROOT = re.compile(r"^\s*(?:async\s+)?function\s+([A-Z]\w*)|^\s*(?:const|let|var)\s+([A-Z]\w*)\s*=", re.M)

PAGE = """<!doctype html>
<html lang="{lang}" data-miniapp="1">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>{title}</title>
<link rel="stylesheet" href="{base}/1/kit.css">
<style id="app-css">
{css}
</style>
</head>
<body class="h">
<div id="app"></div><!--app-->
<script id="miniapp-data"></script>
<script src="{base}/1/kit.js"></script>
<script>
(function () {{
{open}
{code}
{close}
kit.scope(function (name) {{ return eval(name); }});
}})();
</script>
</body>
</html>
"""


def is_app(page: Any) -> bool:
    return isinstance(page, str) and 'data-miniapp="' in page[:400] and OPEN_CODE in page


def with_run(code: str) -> str:
    """The code always ends by starting the app; a writer that forgets says it by the last component it declares."""
    if re.search(r"(?<![\w.])run\s*\(", re.sub(r"//[^\n]*|/\*.*?\*/", "", code, flags=re.S)):
        return code
    names = [a or b for a, b in _ROOT.findall(code)]
    return f"{code.rstrip()}\n\nrun({names[-1]});" if names else code


def compose(name: str, code: str, css: str = "", lang: str = "es") -> str:
    code = with_run(code.strip("\n")).replace("</script", "<\\/script")
    return PAGE.format(lang=_html.escape(lang or "es", quote=True), title=_html.escape(name), base=KIT_BASE, css=css.strip().replace("</style", ""),
                       open=OPEN_CODE, close=CLOSE_CODE, code=code)


def parts(page: str) -> Dict[str, str]:
    """`{code, css, title, lang}` of a stored page."""
    code, css = _CODE.search(page), _STYLE.search(page)
    title = re.search(r"<title>(.*?)</title>", page, re.S)
    lang = re.search(r'<html lang="([^"]+)"', page)
    return {"code": code.group(1).replace("<\\/script", "</script") if code else "", "css": css.group(1).strip() if css else "",
            "title": _html.unescape(title.group(1)) if title else "", "lang": lang.group(1) if lang else "es"}


def guard_loops(code: str) -> str:
    """The code with `kit.loop(n);` as the first thing inside each `for`, `while` and `do` with braces, so a loop that
    never ends becomes an error with a name instead of a frozen window. `n` is the line. Text, comments, regular
    expressions and the words of a template are skipped; what is not understood is left as it is."""
    out: List[str] = []
    i, n, line, last = 0, len(code), 1, ""          # last: the last character that means something, to tell a regex from a division
    stack: List[str] = []                             # what closes next: "}" of a block, "`}" of a ${ } inside a template
    waiting: List[int] = []                           # depth of parentheses at which a loop's head closes
    depth, ready = 0, False

    def text_until(j: int, end: str) -> int:
        while j < n and code[j] != end:
            j += 2 if code[j] == "\\" else 1
        return min(j + 1, n)

    def template(j: int) -> int:                      # j is just after ` or after the } of a ${ }: up to the next ${ or the closing `
        while j < n:
            if code[j] == "\\":
                j += 2
            elif code[j] == "`":
                return j + 1
            elif code.startswith("${", j):
                stack.append("`}")
                return j + 2
            else:
                j += 1
        return n

    while i < n:
        c, start = code[i], i
        if code.startswith("//", i):
            i = code.find("\n", i) if code.find("\n", i) >= 0 else n
        elif code.startswith("/*", i):
            i = code.find("*/", i) + 2 if code.find("*/", i) >= 0 else n
        elif c in "'\"":
            i, last, ready = text_until(i + 1, c), "a", False
        elif c == "`":
            i, last, ready = template(i + 1), "a", False
            if code[start:i].endswith("${"):
                last = "("
        elif c == "/" and (last in "" or last in "(,=:[!&|?{};+-*%<>~^" or re.search(r"(?:return|typeof|case|in|of)\s*$", code[max(0, i - 10):i])):
            j, inside = i + 1, False
            while j < n and code[j] != "\n" and (inside or code[j] != "/"):
                inside = True if code[j] == "[" else False if code[j] == "]" else inside
                j += 2 if code[j] == "\\" else 1
            i, last, ready = min(j + 1, n), "a", False
        elif c.isalnum() or c in "_$":
            m = re.compile(r"[\w$]+").match(code, i)
            i, word = m.end(), m.group(0)
            if word in ("for", "while") and last != ".":
                k = re.compile(r"\s*(?:await\s*)?\(").match(code, i)
                if k:
                    waiting.append(depth)
            ready, last = word == "do" and last != ".", "a"
        else:
            i += 1
            if c == "(":
                depth, ready = depth + 1, False
            elif c == ")":
                depth, ready = max(0, depth - 1), False
                if waiting and waiting[-1] == depth:
                    waiting.pop()
                    ready = True
            elif c == "{":
                stack.append("}")
                if ready:
                    out.append(f"{{kit.loop({line});")
                    last, ready = "{", False
                    continue
            elif c == "}":
                closes = stack.pop() if stack else "}"
                if closes == "`}":
                    i = template(i)
                    last = "(" if code[start:i].endswith("${") else "a"
                    out.append(code[start:i])
                    line += code.count("\n", start, i)
                    continue
            elif not c.isspace():
                ready = False
            if not c.isspace():
                last = c
        out.append(code[start:i])
        line += code.count("\n", start, i)
    return "".join(out)


def _boot(boot: Dict[str, Any]) -> str:
    text = json.dumps(boot, ensure_ascii=False, separators=(",", ":"))
    return "window.__MINIAPP__=" + text.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029") + ";"


def _put(page: str, boot: Dict[str, Any]) -> str:
    return page.replace('<script id="miniapp-data"></script>', '<script id="miniapp-data">' + _boot(boot) + "</script>", 1)


def serve(page: str, boot: Dict[str, Any], build: str) -> str:
    page = _CODE.sub(lambda m: f"{OPEN_CODE}\n{guard_loops(m.group(1))}\n{CLOSE_CODE}", page, count=1)
    return _put(page, boot).replace(f"{KIT_BASE}/1/kit.", f"{KIT_BASE}/{build}/kit.")


def single_file(page: str, boot: Dict[str, Any], build: Optional[str]) -> str:
    from . import kits
    kit = kits.inline(build)
    page = _put(page, {**boot, "mode": "local", "api": ""})
    page = page.replace(f'<link rel="stylesheet" href="{KIT_BASE}/1/kit.css">', "<style>\n" + kit["css"] + "\n</style>", 1)
    return page.replace(f'<script src="{KIT_BASE}/1/kit.js"></script>', "<script>\n" + kit["js"] + "\n</script>", 1)


def line_offset(page: str) -> int:
    """How many lines of the served page come before the first line of the app's code (to name a line of an error)."""
    at = page.find(OPEN_CODE)
    return page.count("\n", 0, at) + 1 if at >= 0 else 0
