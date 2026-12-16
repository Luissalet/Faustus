"""src/code_graph/js_modules.py -- what a name means across JavaScript files.

`business_route` follows a click through handlers, client wrappers and server
routes. Three things only make sense with more than one file open, and this is
where they are read, from the source text and without running anything:

* **modules** -- `import` / `require` / `export` (re-exports included), so a
  call to an imported name goes to the file that defines it instead of stopping
  at "two definitions with this name";
* **mounted routers** -- `app.use("/api", quotesRouter)` in one file and
  `router.post("/quotes", ...)` in another, nested mounts and plugin prefixes
  included, so a route is known by the path a client really calls;
* **clients** -- `axios.create({ baseURL: "/api" })` exported from one module
  and used as `api.post("/quotes")` in another.

A name that cannot be settled from a literal is reported as unknown. Nothing is
guessed.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
from typing import Any, Dict, List, Optional, Set, Tuple

JS_EXT = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte")
_TRY_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte")
_MAX_REEXPORTS = 6
_MAX_MOUNTS = 6

_ID = r"[A-Za-z_$][\w$]*"
_IMPORT_RE = re.compile(rf"""^[ \t]*import\s+(?!type\b)([^'";]+?)\s+from\s+['"]([^'"]+)['"]""", re.M | re.S)
_REQUIRE_RE = re.compile(rf"""(?:const|let|var)\s+({_ID}|\{{[^}}]*\}})\s*=\s*require\(\s*['"]([^'"]+)['"]\s*\)((?:\.{_ID})?)""")
_DYNAMIC_RE = re.compile(rf"""(?:const|let|var)\s+({_ID}|\{{[^}}]*\}})\s*=\s*await\s+import\(\s*['"]([^'"]+)['"]\s*\)()""")
_EXPORT_FROM_RE = re.compile(r"""^[ \t]*export\s+(\*(?:\s+as\s+\w+)?|\{[^}]*\})\s+from\s+['"]([^'"]+)['"]""", re.M)
_EXPORT_LIST_RE = re.compile(r"""^[ \t]*export\s+\{([^}]*)\}\s*;?[ \t]*$""", re.M)
_EXPORT_DEFAULT_RE = re.compile(rf"""^[ \t]*export\s+default\s+(?:async\s+)?(?:function\s*\*?\s*|class\s+|new\s+)?({_ID})""", re.M)
_MODULE_EXPORTS_ID_RE = re.compile(rf"""\bmodule\.exports\s*=\s*(?:new\s+)?({_ID})\s*(?:\([^)]*\))?\s*;?[ \t]*(?:$|\n)""", re.M)
_MODULE_EXPORTS_OBJ_RE = re.compile(r"""\bmodule\.exports\s*=\s*\{""")
_EXPORTS_PROP_RE = re.compile(rf"""(?<![\w$])(?:module\.)?exports\.({_ID})\s*=\s*({_ID})\s*;?[ \t]*(?:$|\n)""", re.M)
_CLIENT_RE = re.compile(rf"""(?:const|let|var)\s+({_ID})\s*(?::[^=]+)?=\s*(?:axios|ky|ofetch|\$fetch|got)\.(?:create|extend)\s*\(""")
_CLIENT_BASE_RE = re.compile(r"""\b(?:baseURL|prefixUrl|baseUrl)\s*:\s*([^,}\n]+)""")
_MEMBER_DEF_RES = (
    re.compile(rf"""^[ \t]*(?:public\s+|private\s+|protected\s+|static\s+)*(?:async\s+)?\*?({_ID})\s*\([^)]*\)\s*(?::\s*[^{{=]+)?\{{"""),
    re.compile(rf"""^[ \t]*(?:(?:module\.)?exports|this|{_ID}\.prototype)\.({_ID})\s*=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>|{_ID}\s*=>)"""),
    re.compile(rf"""^[ \t]*(?:public\s+|private\s+|static\s+|readonly\s+)*({_ID})\s*[:=]\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*(?::\s*[^=]+?)?=>|{_ID}\s*=>)"""),
)
_NOT_A_METHOD = {"if", "for", "while", "switch", "catch", "function", "return", "else", "do", "with", "constructor"}
_MEMBER_CALL_RE = re.compile(rf"""(?<![\w$.])(this|{_ID})\.({_ID})\s*(?:<[^>(]*>)?\(""")


def _names(clause: str) -> List[Tuple[str, str]]:
    """`{a, b as c, d: e}` -> [(exported, local)]."""
    out = []
    for part in clause.strip().strip("{}").split(","):
        bits = [b.strip() for b in re.split(r"\s+as\s+|:", part.strip()) if b.strip()]
        bits = [re.sub(r"^type\s+", "", b) for b in bits]
        if bits and re.fullmatch(_ID, bits[0]):
            local = bits[-1].split("=")[0].strip()
            if re.fullmatch(_ID, local):
                out.append((bits[0], local))
    return out


class JsModules:
    """Imports, exports, method definitions, HTTP clients and mounts of a repository."""

    def __init__(self, files: Any, is_test=lambda rel: False):
        self.files = files
        self.known: Set[str] = {p for p in files.paths if p.endswith(JS_EXT)}
        self._is_test = is_test
        self._imports: Dict[str, Dict[str, Tuple[str, str]]] = {}
        self._exports: Dict[str, Tuple[Dict[str, Tuple[str, str]], List[str]]] = {}
        self._members: Dict[str, Dict[str, List[int]]] = {}
        self._clients: Dict[str, Dict[str, str]] = {}
        self._aliases = self._read_aliases()

    # ── specifiers ───────────────────────────────────────────────────────

    def _read_aliases(self) -> List[Tuple[str, str]]:
        """`@/` style prefixes from tsconfig/jsconfig, with `src/` as the usual default."""
        out: List[Tuple[str, str]] = []
        for rel in self.files.paths:
            if posixpath.basename(rel) not in ("tsconfig.json", "jsconfig.json", "tsconfig.app.json"):
                continue
            text = re.sub(r"""("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/""", lambda m: m.group(1) or "", self.files.text(rel), flags=re.S)
            try:
                options = json.loads(re.sub(r",(\s*[}\]])", r"\1", text)).get("compilerOptions") or {}
            except (ValueError, AttributeError):
                continue
            base = posixpath.normpath(posixpath.join(posixpath.dirname(rel), str(options.get("baseUrl") or ".")))
            for key, targets in (options.get("paths") or {}).items():
                if key.endswith("*") and isinstance(targets, list) and targets and str(targets[0]).endswith("*"):
                    out.append((key[:-1], posixpath.normpath(posixpath.join(base, str(targets[0])[:-1])) + "/"))
        return out

    def _file(self, base: str) -> str:
        base = posixpath.normpath(base)
        if base.startswith(".."):
            return ""
        if base in self.known:
            return base
        stem, ext = posixpath.splitext(base)
        tries = [base + e for e in _TRY_EXT] + [posixpath.join(base, "index" + e) for e in _TRY_EXT]
        if ext in (".js", ".jsx", ".mjs"):
            tries += [stem + ".ts", stem + ".tsx"]   # TypeScript sources imported by their output name
        return next((t for t in tries if t in self.known), "")

    def target(self, rel: str, spec: str) -> str:
        """The repository file a module specifier names, or "" for a package."""
        if spec.startswith("."):
            return self._file(posixpath.join(posixpath.dirname(rel), spec))
        for prefix, folder in self._aliases:
            if spec.startswith(prefix):
                hit = self._file(folder + spec[len(prefix):])
                if hit:
                    return hit
        if spec.startswith(("@/", "~/")):
            parts = rel.split("/")
            if "src" in parts:
                return self._file("/".join(parts[:parts.index("src") + 1]) + "/" + spec[2:])
        if spec.startswith("/"):
            return self._file(spec[1:])
        return ""

    # ── imports and exports ──────────────────────────────────────────────

    def imports(self, rel: str) -> Dict[str, Tuple[str, str]]:
        """local name -> (file, exported name); "*" is the whole module."""
        if rel in self._imports:
            return self._imports[rel]
        out: Dict[str, Tuple[str, str]] = {}
        text = self.files.text(rel)
        for m in _IMPORT_RE.finditer(text):
            target = self.target(rel, m.group(2))
            if not target:
                continue
            clause = m.group(1).strip()
            braces = re.search(r"\{[^}]*\}", clause, re.S)
            if braces:
                out.update({local: (target, name) for name, local in _names(braces.group(0))})
                clause = clause.replace(braces.group(0), "")
            star = re.search(rf"\*\s+as\s+({_ID})", clause)
            if star:
                out[star.group(1)] = (target, "*")
                clause = clause.replace(star.group(0), "")
            default = re.search(_ID, clause)
            if default:
                out[default.group(0)] = (target, "default")
        for rx in (_REQUIRE_RE, _DYNAMIC_RE):
            for m in rx.finditer(text):
                target = self.target(rel, m.group(2))
                if not target:
                    continue
                if m.group(1).startswith("{"):
                    out.update({local: (target, name) for name, local in _names(m.group(1))})
                else:
                    out[m.group(1)] = (target, m.group(3)[1:] if m.group(3) else ("default" if rx is _REQUIRE_RE else "*"))
        self._imports[rel] = out
        return out

    def exports(self, rel: str) -> Tuple[Dict[str, Tuple[str, str]], List[str]]:
        """({exported: (file, local name)}, [files re-exported whole])."""
        if rel in self._exports:
            return self._exports[rel]
        out: Dict[str, Tuple[str, str]] = {}
        whole: List[str] = []
        text = self.files.text(rel)
        for m in _EXPORT_FROM_RE.finditer(text):
            target = self.target(rel, m.group(2))
            if not target:
                continue
            if m.group(1).startswith("{"):
                out.update({local: (target, name) for name, local in _names(m.group(1))})
            elif " as " in m.group(1):
                out[m.group(1).split(" as ")[1].strip()] = (target, "*")
            else:
                whole.append(target)
        for m in _EXPORT_LIST_RE.finditer(text):
            out.update({exported: (rel, local) for local, exported in _names(m.group(1))})
        for rx in (_MODULE_EXPORTS_ID_RE, _EXPORT_DEFAULT_RE):
            m = rx.search(text)
            if m and m.group(1) not in ("function", "class", "async", "new", "require"):
                out["default"] = (rel, m.group(1))
        for m in _MODULE_EXPORTS_OBJ_RE.finditer(text):
            body = text[m.end():m.end() + 2000].split("}", 1)[0]
            for part in body.split(","):
                hit = re.match(rf"^\s*({_ID})\s*(?::\s*({_ID}))?\s*$", part)
                if hit:
                    out[hit.group(1)] = (rel, hit.group(2) or hit.group(1))
        out.update({m.group(1): (rel, m.group(2)) for m in _EXPORTS_PROP_RE.finditer(text)})
        self._exports[rel] = (out, whole)
        return self._exports[rel]

    def origin(self, rel: str, name: str, depth: int = 0) -> Tuple[str, str]:
        """(file, local name) where exported `name` of `rel` is defined."""
        named, whole = self.exports(rel)
        if name in named:
            file, local = named[name]
            if file != rel and depth < _MAX_REEXPORTS:
                return (file, "*") if local == "*" else self.origin(file, local, depth + 1)
            via = self.imports(rel).get(local)
            if via and depth < _MAX_REEXPORTS:
                return via if via[1] == "*" else self.origin(via[0], via[1], depth + 1)
            return file, local
        for other in whole:
            if depth < _MAX_REEXPORTS and other != rel:
                file, local = self.origin(other, name, depth + 1)
                if file != other or local != name or re.search(rf"\bexport\b[^\n]*\b{re.escape(name)}\b", self.files.text(other)):
                    return file, local
        return rel, name

    def resolve(self, rel: str, local: str) -> Optional[Tuple[str, str]]:
        """(file, name) an imported `local` stands for, or None when it is not imported."""
        hit = self.imports(rel).get(local)
        if not hit:
            return None
        return hit if hit[1] == "*" else self.origin(*hit)

    # ── methods of objects and classes ───────────────────────────────────

    def members(self, rel: str) -> Dict[str, List[int]]:
        if rel not in self._members:
            found: Dict[str, List[int]] = {}
            for i, line in enumerate(self.files.lines(rel), 1):
                for rx in _MEMBER_DEF_RES:
                    m = rx.match(line)
                    if m and m.group(1) not in _NOT_A_METHOD:
                        found.setdefault(m.group(1), []).append(i)
                        break
            self._members[rel] = found
        return self._members[rel]

    def member(self, rel: str, obj: str, method: str) -> Optional[Tuple[str, int]]:
        """(file, line) where `obj.method` is defined, for an imported or local object."""
        if obj == "this":
            target = rel
        else:
            hit = self.resolve(rel, obj)
            if hit:
                target = hit[0]
                file, local = self.origin(hit[0], method) if hit[1] == "*" else (hit[0], method)
                if hit[1] == "*" or file != hit[0]:
                    return self._one(file, local)
            elif re.search(rf"(?:const|let|var|class)\s+{re.escape(obj)}\b", self.files.text(rel)):
                target = rel
            else:
                return None
        return self._one(target, method)

    def _one(self, rel: str, name: str) -> Optional[Tuple[str, int]]:
        lines = self.members(rel).get(name) or []
        if not lines:
            rx = re.compile(rf"^[ \t]*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\s*\*?\s*|(?:const|let|var)\s+){re.escape(name)}\b")
            lines = [i for i, line in enumerate(self.files.lines(rel), 1) if rx.match(line)]
        return (rel, lines[0]) if len(lines) == 1 else None

    def member_calls(self, body: str, base_line: int, rel: str) -> List[Tuple[str, int, Tuple[str, int]]]:
        """[(`obj.method`, line, (file, line of the definition))] in a function body."""
        out, seen = [], set()
        for m in _MEMBER_CALL_RE.finditer(body):
            key = (m.group(1), m.group(2))
            if key in seen:
                continue
            seen.add(key)
            hit = self.member(rel, *key)
            if hit:
                out.append((f"{key[0]}.{key[1]}", base_line + body.count("\n", 0, m.start()), hit))
        return out

    # ── HTTP clients with a base URL ─────────────────────────────────────

    def clients(self, rel: str) -> Dict[str, str]:
        """{name: the source text of its base URL} of the clients created in `rel`."""
        if rel not in self._clients:
            text = self.files.text(rel)
            out = {}
            for m in _CLIENT_RE.finditer(text):
                base = _CLIENT_BASE_RE.search(text[m.end():m.end() + 600].split(");", 1)[0])
                out[m.group(1)] = base.group(1).strip() if base else ""
            self._clients[rel] = out
        return self._clients[rel]

    def client(self, rel: str, name: str) -> Optional[Tuple[str, str]]:
        """(file that creates it, base URL source text) for a client called `name` in `rel`."""
        if name in self.clients(rel):
            return rel, self.clients(rel)[name]
        hit = self.resolve(rel, name)
        if hit and hit[1] in self.clients(hit[0]):
            return hit[0], self.clients(hit[0])[hit[1]]
        return None

    def client_names(self, rel: str) -> List[str]:
        return [n for n in {*self.clients(rel), *self.imports(rel)} if self.client(rel, n)]

    # ── mounted routers ──────────────────────────────────────────────────

    def mounts(self) -> "Mounts":
        return Mounts(self)


_USE_CALL_RE = re.compile(rf"""(?<![\w$.])({_ID})\.(use|register|route)\(""")
_INLINE_REQUIRE_RE = re.compile(r"""^require\(\s*['"]([^'"]+)['"]\s*\)(?:\.(\w+))?(?:\([^)]*\))?$""")
_ROUTER_VAR_RE = re.compile(rf"""(?:const|let|var)\s+({_ID})\s*(?::[^=]+)?=\s*(?:new\s+)?(?:express\.|\w+\.)?(?:Router|Hono|Koa|express|fastify|Fastify)\s*\(""")


def _split_args(inner: str) -> List[str]:
    out, depth, quote, cur = [], 0, "", ""
    for ch in inner:
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
            continue
        cur += ch
    return out + ([cur.strip()] if cur.strip() else [])


def _call_args(text: str, opening: int) -> List[str]:
    depth, quote = 0, ""
    for i in range(opening, min(len(text), opening + 4000)):
        ch = text[i]
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                return _split_args(text[opening + 1:i])
    return []


class Mounts:
    """Which prefixes each router answers under, across files."""

    def __init__(self, modules: JsModules):
        self.modules = modules
        #: (file, router) -> [(file, parent, prefix, `file:line` of the mount)]
        self.parents: Dict[Tuple[str, str], List[Tuple[str, str, str, str]]] = {}
        for rel in sorted(modules.known):
            if not modules._is_test(rel):
                self._read(rel)

    def routers(self, rel: str) -> List[str]:
        return list(dict.fromkeys(_ROUTER_VAR_RE.findall(self.modules.files.text(rel))))

    def _child(self, rel: str, arg: str) -> Optional[Tuple[str, str]]:
        arg = arg.strip()
        inline = _INLINE_REQUIRE_RE.match(arg)
        if inline:
            target = self.modules.target(rel, inline.group(1))
            hit = self.modules.origin(target, inline.group(2) or "default") if target else None
        else:
            name = re.match(rf"^(?:new\s+)?({_ID})(?:\.(?:routes|middleware|router|default)(?:\(\))?)?(?:\([^)]*\))?$", arg)
            if not name:
                return None
            hit = self.modules.resolve(rel, name.group(1))
            if hit is None:
                return (rel, name.group(1)) if name.group(1) in self.routers(rel) else None
        if not hit:
            return None
        file, local = hit
        here = self.routers(file)
        if local in here:
            return file, local
        # exported through a factory or as the whole module: only certain when the file has one router
        return (file, here[0]) if len(here) == 1 else ((file, "") if local in ("default", "*") or here == [] else None)

    def _read(self, rel: str) -> None:
        text = self.modules.files.text(rel)
        if ".use(" not in text and ".register(" not in text and ".route(" not in text:
            return
        for m in _USE_CALL_RE.finditer(text):
            args = _call_args(text, m.end() - 1)
            if not args:
                continue
            literal = re.match(r"""^(['"`])(/[^'"`$]*)\1$""", args[0])
            prefix = literal.group(2) if literal else ""
            rest = args[1:] if literal else args
            if m.group(2) == "register":
                option = re.search(r"""\bprefix\s*:\s*['"`](/[^'"`$]*)['"`]""", " ".join(args[1:]))
                prefix, rest = (option.group(1) if option else ""), args[:1]
            elif m.group(2) == "route" and not (literal and rest):
                continue
            line = text.count("\n", 0, m.start()) + 1
            for arg in rest:
                child = self._child(rel, arg)
                if child and child != (rel, m.group(1)):
                    self.parents.setdefault(child, []).append((rel, m.group(1), prefix.rstrip("/"), f"{rel}:{line}"))

    def prefixes(self, rel: str, router: str, _seen: Tuple = ()) -> List[Tuple[str, str]]:
        """[(full prefix, `file:line` of the nearest mount)] of a router; [("", "")] when it is not mounted."""
        key = (rel, router)
        edges = self.parents.get(key) or self.parents.get((rel, "")) or []
        if not edges or key in _seen or len(_seen) >= _MAX_MOUNTS:
            return [("", "")]
        out: List[Tuple[str, str]] = []
        for file, parent, prefix, evidence in edges:
            for outer, _ev in self.prefixes(file, parent, _seen + (key,)):
                out.append((outer + prefix, evidence))
        return list(dict.fromkeys(out))


__all__ = ["JsModules", "Mounts"]
