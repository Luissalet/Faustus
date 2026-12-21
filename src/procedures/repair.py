"""When a step does not hold: what the model is told, and how what it then does becomes the next version.

The usual reason is that an answer changed its shape. The old and the new shapes are compared, every place the program reads is
moved, and the old place stays as the second option, so the earlier cases still pass. A page that changed gets new rules for the
field that was lost; a tool that is gone gets the call the model used instead. Whatever the correction, it is replayed against
the new case and the earlier ones before it is used.
"""
from __future__ import annotations

import difflib
import json
import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from src.procedures import pages as page_rules
from src.procedures.compiler import PAGE_TOOLS, CannotCompile, Compiler, _result_refs, covers
from src.procedures.program import Env, ProcedureError, Unresolved, at, first_at, fold, normalise, number, resolve, same, walk
from src.procedures.runner import replay
from src.procedures.trace import NUMBER, Said, numbers_in, useful

_RESULT_CHARS = 6_000
_HOLE_REF = re.compile(r"(\{\{\s*)([\w.-]+):(/[^|{}]*?)(\s*(?:\|[^{}]*)?\}\})")
_EACH_REF = re.compile(r"\{\{#each\s+([\w.-]+):(\S*?)((?:\s+limit\s+\d+)?\s*\}\})(.*?)\{\{/each\}\}", re.S)
_ITEM_REF = re.compile(r"(\{\{\s*)\.(/[^|{}]*?)(\s*(?:\|[^{}]*)?\}\})")
_SAME_THING = [set(g.split()) for g in (
    "price precio importe amount cost coste pvp", "name nombre title titulo label", "items results resultados rows list data entries elementos",
    "stock units unidades existencias available quantity cantidad qty", "date fecha day when", "status estado state", "url link enlace href",
    "id uid uuid code codigo key ref", "total sum suma count num", "time hora start inicio", "city ciudad place lugar location")]


# ── what the model is told ───────────────────────────────────────────────

def _cut(value: Any, limit: int = _RESULT_CHARS) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + f"… ({len(text)} characters)"


def handover(proc: Mapping[str, Any], run: Mapping[str, Any]) -> str:
    """The exact state of a run that stopped, for the model that goes on from that step."""
    failed = run.get("failed") or {}
    lines = [f"A saved procedure was carrying out the user's request and stopped. Go on from that step; the steps marked done are done, do not repeat them.",
             f"Procedure: {proc['name']} (id {proc['id']}, version {proc['version']}). Inputs: {json.dumps(run['inputs'], ensure_ascii=False)}"]
    for row in run["steps"]:
        head = f"[{row['state']}] {row['id']}: {row['tool']}"
        if "args" in row:
            head += " " + _cut(row["args"], 1500)
        lines.append(head)
        if row["state"] in ("done", "failed") and row.get("result") is not None:
            lines.append(f"  answered: {_cut(row['result'])}")
        if row["id"] == failed.get("step"):
            lines.append(f"  it stopped here: {failed.get('why')}")
    lines.append("Finish the request with your tools and answer the user as usual. If a tool now answers in another form, use what it gives: "
                 "the procedure is corrected from what you do. Do not mention the procedure unless asked.")
    return "\n".join(lines)


def for_writing(proc: Mapping[str, Any], run: Mapping[str, Any]) -> str:
    """All the steps are done; the answer needs words of its own."""
    lines = [f"The saved procedure '{proc['name']}' has already gathered what the user asks for. Write the answer from these results; "
             "call a tool only if something is clearly missing."]
    for row in run["steps"]:
        if row["state"] == "done":
            lines += [f"{row['id']}: {row['tool']} {_cut(row.get('args') or {}, 600)}", f"  answered: {_cut(row.get('result'), 30_000)}"]
    return "\n".join(lines)


# ── how a shape changed ──────────────────────────────────────────────────

def _kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "figure" if number(value) is not None else "text"
    return "list" if isinstance(value, list) else "object" if isinstance(value, dict) else "null"


def _fit(a: Any, b: Any) -> bool:
    x, y = _kind(a), _kind(b)
    return x == y or {x, y} <= {"number", "figure"} or {x, y} <= {"text", "figure"} or "null" in (x, y)


def _names_alike(a: str, b: str) -> float:
    x, y = re.sub(r"[\W_]+", " ", fold(a)).split(), re.sub(r"[\W_]+", " ", fold(b)).split()
    if any(set(x) & g and set(y) & g for g in _SAME_THING):
        return 0.9
    return difflib.SequenceMatcher(None, "".join(x), "".join(y)).ratio()


def moved(old: Any, new: Any, a: str = "", b: str = "", depth: int = 0) -> Dict[str, str]:
    """Old place -> new place of everything that changed its place; list positions are ``*``."""
    out: Dict[str, str] = {}
    if depth > 8:
        return out
    if a != b:
        out[a] = b
    if isinstance(old, list) and isinstance(new, list):
        if old and new:
            out.update(moved(old[0], new[0], a + "/*", b + "/*", depth + 1))
        return out
    if isinstance(new, dict) and (isinstance(old, list) or (isinstance(old, dict) and old and not set(old) & set(new))):
        for key, value in new.items():
            if (isinstance(old, list) and isinstance(value, list) and (not old or not value or _overlap(old[0], value[0]))) or (
                    isinstance(old, dict) and isinstance(value, dict) and _overlap(old, value)):
                out.update(moved(old, value, a, f"{b}/{_esc(key)}", depth + 1))
                return out
    if not (isinstance(old, dict) and isinstance(new, dict)):
        return out
    lost, gained = [k for k in old if k not in new], [k for k in new if k not in old]
    for key in old:
        if key in new:
            out.update(moved(old[key], new[key], f"{a}/{_esc(key)}", f"{b}/{_esc(key)}", depth + 1))
    for g in list(gained):
        inner = new[g]
        if lost and isinstance(inner, dict) and len(set(lost) & set(inner)) >= max(1, 0.6 * len(lost)):
            for key in [k for k in lost if k in inner]:
                out.update(moved(old[key], inner[key], f"{a}/{_esc(key)}", f"{b}/{_esc(g)}/{_esc(key)}", depth + 1))
                lost.remove(key)
    for key in list(lost):
        inner = old[key]
        if isinstance(inner, dict) and inner and sum(k in new for k in inner) >= 0.6 * len(inner):
            for sub in [k for k in inner if k in new]:
                out.update(moved(inner[sub], new[sub], f"{a}/{_esc(key)}/{_esc(sub)}", f"{b}/{_esc(sub)}", depth + 1))
            lost.remove(key)
    pairs = sorted(((_names_alike(k, g) + (0.1 if list(old).index(k) == list(new).index(g) else 0), k, g)
                    for k in lost for g in gained if _fit(old[k], new[g])), reverse=True)
    only = len(lost) == 1 and sum(_fit(old[lost[0]], new[g]) for g in gained) == 1 if lost else False
    for score, k, g in pairs:
        if k in lost and g in gained and (score >= 0.55 or only):
            out.update(moved(old[k], new[g], f"{a}/{_esc(k)}", f"{b}/{_esc(g)}", depth + 1))
            lost.remove(k)
            gained.remove(g)
    for k in lost:                              # a plain value that now sits inside an object of its own
        if isinstance(old[k], (dict, list)):
            continue
        inside = sorted(((max(_names_alike(k, g), _names_alike(k, i)), g, i) for g in gained if isinstance(new[g], dict)
                         for i, v in new[g].items() if _kind(v) == _kind(old[k]) or {_kind(v), _kind(old[k])} == {"number", "figure"}), reverse=True)
        if inside and (inside[0][0] >= 0.55 or len(inside) == 1):
            out[f"{a}/{_esc(k)}"] = f"{b}/{_esc(inside[0][1])}/{_esc(inside[0][2])}"
    return out


def _esc(key: Any) -> str:
    return str(key).replace("~", "~0").replace("/", "~1")


def _overlap(a: Any, b: Any) -> bool:
    if isinstance(a, dict) and isinstance(b, dict):
        return bool(a) and len(set(a) & set(b)) >= 0.5 * len(a)
    return _fit(a, b)


def relocate(pointer: str, places: Mapping[str, str]) -> str:
    """``pointer`` in the new shape."""
    parts = pointer.split("/")[1:]
    shape = ["*" if p.isdigit() else p for p in parts]
    for size in range(len(parts), -1, -1):
        target = places.get("".join("/" + p for p in shape[:size]))
        if target is None:
            continue
        numbers = iter([p for p in parts[:size] if p.isdigit()])
        head = "".join("/" + (next(numbers, "0") if p == "*" else p) for p in target.split("/")[1:])
        return head + "".join("/" + p for p in parts[size:])
    return pointer


def _options(pointer: Any, places: Mapping[str, str], base: str = "") -> Any:
    """The pointer with its new place first and the old one behind. ``base`` is the list it is relative to."""
    old = [pointer] if isinstance(pointer, str) else list(pointer or [""])
    new = []
    for p in old:
        full = relocate(base + p, places)
        if base:
            head = relocate(base, places)
            full = full[len(head):] if full.startswith(head) else p
        new.append(full)
    out = list(dict.fromkeys([*new, *old]))
    return out if len(out) > 1 else out[0]


def rewrite(value: Any, places: Mapping[str, Mapping[str, str]]) -> Any:
    """Every reference of a value pointed at the new shapes. ``places``: step id -> what `moved` said."""
    if isinstance(value, list):
        return [rewrite(v, places) for v in value]
    if isinstance(value, str) and "{{" in value:
        def each(m: "re.Match[str]") -> str:
            sid, spot, rest, body = m.groups()
            here = places.get(sid) or {}
            options = _options(spot.split(","), here)
            body = _ITEM_REF.sub(lambda i: i.group(1) + _spots(_options([p.strip() for p in i.group(2).split(" or .")], here, spot.split(",")[0] + "/*"), ".") + i.group(3), body)
            return "{{#each " + sid + ":" + (options if isinstance(options, str) else ",".join(options)) + rest + body + "{{/each}}"
        value = _EACH_REF.sub(each, value)
        return _HOLE_REF.sub(lambda m: m.group(1) + m.group(2) + ":" + _spots(_options([p.strip() for p in m.group(3).split(" or ")], places.get(m.group(2)) or {})) + m.group(4), value)
    if not isinstance(value, Mapping):
        return value
    if "$result" not in value:
        return {k: rewrite(v, places) for k, v in value.items()}
    here, out = places.get(str(value["$result"])) or {}, dict(value)
    if "in" in out:
        base = (out["in"] if isinstance(out["in"], str) else out["in"][0]) + "/*"
        out["in"] = _options(out["in"], here)
        if "where" in out:
            conds = out["where"] if isinstance(out["where"], list) else [out["where"]]
            conds = [{**c, "field": _options(c.get("field") or "", here, base), "value": rewrite(c.get("value"), places)} for c in conds]
            out["where"] = conds if isinstance(value["where"], list) else conds[0]
        if "pick" in out:
            out["pick"] = {**out["pick"], "by": _options(out["pick"].get("by") or "", here, base)}
        if "at" in out:
            out["at"] = _options(out["at"], here, base)
    elif "at" in out:
        out["at"] = _options(out["at"], here)
    return out


def _spots(options: Any, dot: str = "") -> str:
    return dot + options if isinstance(options, str) else f" or {dot}".join([dot + options[0], *options[1:]]) if options else dot


# ── the correction ───────────────────────────────────────────────────────

def _doc(proc: Mapping[str, Any]) -> Dict[str, Any]:
    return json.loads(json.dumps({k: proc[k] for k in ("name", "intent", "phrases", "params", "steps", "answer")}))


def test(doc: Mapping[str, Any], cases: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The program against each stored case: it has to finish and say the same data."""
    rows = []
    for case in cases:
        try:
            run = replay(doc, case, case.get("inputs") or {}, useful(case))
        except ProcedureError as exc:
            rows.append({"case": case.get("id"), "request": case["request"], "ok": False, "why": str(exc)})
            continue
        ok, why = run["state"] == "done", (run.get("failed") or {}).get("why") or ""
        if ok and (doc.get("answer") or {}).get("text"):
            ok, why = covers(run["answer"], case["answer"], case)
        rows.append({"case": case.get("id"), "request": case["request"], "ok": ok, **({"why": why} if why else {}), "answer": run["answer"][:400]})
    return {"passed": sum(r["ok"] for r in rows), "total": len(rows), "cases": rows}


def _checks_that_hold(doc: Dict[str, Any], case: Mapping[str, Any], notes: List[str]) -> None:
    """A check the new, good case does not meet is either widened to include it or dropped."""
    for _round in range(12):
        run = replay(doc, case, case["inputs"], useful(case))
        failed = run.get("failed") or {}
        if failed.get("stage") != "checks":
            return
        step = next(s for s in doc["steps"] if s["id"] == failed["step"])
        for wrong in failed["checks"]:
            row = next((c for c in step["checks"] if c["key"] == wrong["key"]), None)
            if row is None:
                continue
            found = number(wrong.get("found"))
            if row["op"] == "between" and found is not None and isinstance(wrong.get("found"), (int, float)):
                row["expected"] = [min(row["expected"][0], round(found / 20, 4)), max(row["expected"][1], round(found * 20, 4))]
                notes.append(f"{step['id']}: {row['field']} may now be {found:g}")
            else:
                step["checks"].remove(row)
                notes.append(f"{step['id']}: the check '{row['key']}' no longer applies")


def _page_step(doc: Dict[str, Any], case: Mapping[str, Any], earlier: Sequence[Mapping[str, Any]], notes: List[str]) -> None:
    """New rules for the fields a page no longer gives, from the page itself and what the model answered."""
    steps = useful(case)
    for step in doc["steps"]:
        if step["tool"] != "page_fields":
            continue
        seen = next((s["pages"][-1] for s in steps if s["tool"] in ("page_fields", *PAGE_TOOLS) and s.get("pages")), None)
        if seen is None:
            continue
        page = page_rules.Page(seen["body"], seen["url"])
        read = page_rules.read(seen["body"], step["args"]["fields"], seen["url"])
        for name in read["missing"]:
            spec = step["args"]["fields"][name]
            kind, rules = page_rules._rules(spec)
            known = [v for v in read["fields"].values() if v is not None]
            learned = None
            for value in _said_values(doc, step["id"], name, kind, case, known):
                learned = page_rules.learn([page], [value], kind=kind)
                if learned:
                    break
            if not learned:
                raise CannotCompile(f"No rule was found for '{name}' on the page")
            old_pages = [(page_rules.Page(p["body"], p["url"])) for c in earlier for s in useful(c) for p in (s.get("pages") or [])[-1:]]
            before = [page_rules.read_field(p, spec) for p in old_pages]
            for order in ([*learned["rules"], *rules], [*rules, *learned["rules"]]):
                merged = {"kind": kind, "rules": list({json.dumps(r, sort_keys=True): r for r in order}.values())[:6]}
                if all(same(page_rules.read_field(p, merged), b) for p, b in zip(old_pages, before)) and page_rules.read_field(page, merged) is not None:
                    step["args"]["fields"][name] = merged
                    notes.append(f"{step['id']}: new rules for '{name}'")
                    break
            else:
                raise CannotCompile(f"The new rules for '{name}' do not read the earlier pages")


def _said_values(doc: Mapping[str, Any], sid: str, field: str, kind: str, case: Mapping[str, Any], known: List[Any]) -> Iterable[Any]:
    """What the good answer says where the program's answer has this field; then any figure of that kind nobody else explains."""
    text, answer = (doc.get("answer") or {}).get("text") or "", case["answer"]
    names = [n for n, r in ((doc.get("answer") or {}).get("values") or {}).items() if f"/fields/{field}" in json.dumps(r)]
    pattern, last = "", 0
    for m in re.finditer(r"\{\{([^{}]+)\}\}", text):
        body = m.group(1).partition("|")[0].strip()
        pattern += re.escape(text[last:m.start()]) + ("(.+?)" if body == f"{sid}:/fields/{field}" or body in names else ".+?")
        last = m.end()
    if "(" in pattern.replace("\\(", ""):
        hit = re.search(pattern + re.escape(text[last:]) + r"\s*$", answer, re.S)
        if hit:
            yield hit.group(1)
    if kind in ("money", "number"):
        asked = numbers_in(case["request"])
        for m in NUMBER.finditer(answer):
            n = number(m.group(0))
            if n is not None and n not in asked and not any(number(k) == n for k in known):
                yield m.group(0)


def _by_value(doc: Mapping[str, Any], steps: Sequence[Mapping[str, Any]], case: Mapping[str, Any], shapes: Dict[str, Dict[str, str]], notes: List[str]) -> None:
    """A place whose new name says nothing is found by its value: the one the good answer says, or the next call used."""
    ids, said = [s["id"] for s in doc["steps"]], Said(case["answer"])
    refs = [(r, said) for r in _result_refs(doc["answer"])]
    for k, step in enumerate(doc["steps"][:len(steps)]):
        actual = dict(walk(steps[k]["args"]))
        refs += [(r, actual.get(pointer)) for pointer, r in _places(step["args"])]
    taken = set()
    for ref, wanted in refs:
        if "in" in ref or "after" in ref or ref.get("list") or ref["$result"] not in ids[:len(steps)] or wanted is None:
            continue
        payload, here = steps[ids.index(ref["$result"])]["payload"], shapes.setdefault(ref["$result"], {})
        options = _options(ref.get("at") or "", here)
        if first_at(payload, options)[0]:
            taken.add((ref["$result"], next(o for o in ([options] if isinstance(options, str) else options) if at(payload, o)[0])))
            continue
        old = ref["at"] if isinstance(ref["at"], str) else ref["at"][0]
        fits = [(_names_alike(old.split("/")[-1], p.split("/")[-1]), p) for p, v in walk(payload)
                if (v in wanted if isinstance(wanted, Said) else same(v, wanted)) and (ref["$result"], p) not in taken]
        if fits:
            here[old] = max(fits)[1]
            taken.add((ref["$result"], here[old]))
            notes.append(f"{ref['$result']}: {old} is now {here[old]}")


def _places(value: Any, path: str = "") -> List[Tuple[str, Dict[str, Any]]]:
    if isinstance(value, Mapping):
        if "$result" in value:
            return [(path, dict(value))]
        return [r for k, v in value.items() for r in _places(v, f"{path}/{_esc(k)}")]
    return [r for i, v in enumerate(value) for r in _places(v, f"{path}/{i}")] if isinstance(value, list) else []


def _same_steps(doc: Dict[str, Any], steps: Sequence[Mapping[str, Any]]) -> bool:
    def name(s: Mapping[str, Any]) -> str:
        return "page" if s["tool"] in ("page_fields", *PAGE_TOOLS) else f"{s.get('app') or ''}/{s['tool']}"
    return [name(s) for s in doc["steps"] if not s.get("when")] == [name(s) for s in steps] or [name(s) for s in doc["steps"]] == [name(s) for s in steps]


def _new_steps(doc: Dict[str, Any], case: Mapping[str, Any], notes: List[str]) -> None:
    """The model used other calls: they take the place of the steps that no longer work."""
    steps = useful(case)
    guide = Compiler([case], [steps])
    guide.params = {n: {"surfaces": [str(v)], "type": "text"} for n, v in case["inputs"].items()}
    old, env, out = {s["id"]: s for s in doc["steps"]}, Env(case["inputs"], {}, guide.days[0]), []
    renamed: Dict[str, str] = {}
    for k, step in enumerate(steps):
        kept = None
        for s in doc["steps"]:
            if s["id"] in old and s["tool"] == step["tool"] and (s.get("app") or "") == (step.get("app") or ""):
                try:
                    if resolve(s["args"], env) == step["args"]:
                        kept = s
                        break
                except Unresolved:
                    pass
        if kept is not None:
            sid, row = kept["id"], dict(kept)
            old.pop(sid)
        else:
            sid = guide._step_id(step["tool"])
            stale = next((i for i in old if i not in [o["id"] for o in out]), None)
            row = {"id": sid, "tool": step["tool"], "timeout_s": max(30, int(5 * (step.get("ms") or 0) / 1000)), **({"app": step["app"]} if step.get("app") else {}), "args": guide._unify([step["args"]], k, "", sid),
                   "effect": step["effect"], "label": {}, "checks": [], **({"confirm": True} if step.get("approved") else {})}
            if stale is not None:
                renamed[stale] = sid
                notes.append(f"{stale}: {old[stale]['tool']} is replaced by {step['tool']}")
                old.pop(stale)
        guide.ids.append(sid)
        env.results[sid] = step["payload"]
        out.append(row)
    guide.cases[0] = dict(case)
    from src.procedures.answer import build_answer
    doc["steps"] = out
    doc["answer"] = build_answer(guide)
    for k, row in enumerate(out):
        if guide.fields.get(k):
            row.update(tool="page_fields", args={"url": row["args"].get("url"), "fields": guide.fields[k]})
    uses: Dict[str, List[Mapping[str, Any]]] = {}
    for ref in _result_refs([r["args"] for r in out]) + _result_refs(doc["answer"]):
        uses.setdefault(str(ref["$result"]), []).append(ref)
    for k, row in enumerate(out):
        if not row["checks"]:
            row["checks"] = guide._checks(k, uses.get(row["id"], []))


def correct(proc: Mapping[str, Any], case: Mapping[str, Any], earlier: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, Any], Dict[str, Any], str]:
    """(document, test report, note) of the version that also solves ``case``. `CannotCompile` when there is none."""
    if test(_doc(proc), [case])["passed"] == 1:
        raise ProcedureError("The procedure solves this request as it is: the failure was a passing one", "procedures.passing")
    notes: List[str] = []
    steps = useful(case)
    attempts: List[Callable[[], Dict[str, Any]]] = []

    def same_program() -> Dict[str, Any]:
        doc = _doc(proc)
        _page_step(doc, case, earlier, notes)
        shapes: Dict[str, Dict[str, str]] = {}
        for k, step in enumerate(steps[:len(doc["steps"])]):
            for old_case in reversed(earlier):
                before = useful(old_case)
                if k < len(before) and before[k]["tool"] == step["tool"] and step["tool"] not in PAGE_TOOLS:
                    change = moved(before[k]["payload"], step["payload"])
                    if change:
                        shapes[doc["steps"][k]["id"]] = change
                        notes.extend(f"{doc['steps'][k]['id']}: {a or '/'} is now {b or '/'}" for a, b in list(change.items())[:4])
                    break
        _by_value(doc, steps, case, shapes, notes)
        for step in doc["steps"]:
            step["args"] = rewrite(step["args"], shapes)
            here = shapes.get(step["id"]) or {}
            step["checks"] = [{**c, "field": _options(c["field"], here) if here else c["field"], "expected": rewrite(c.get("expected"), shapes)} for c in step["checks"]]
            if step.get("when"):
                step["when"] = rewrite(step["when"], shapes)
        doc["answer"] = rewrite(doc["answer"], shapes)
        return doc

    def other_calls() -> Dict[str, Any]:
        doc = _doc(proc)
        _new_steps(doc, case, notes)
        return doc

    attempts = [same_program, other_calls] if _same_steps(_doc(proc), steps) else [other_calls]
    why = ""
    for attempt in attempts:
        notes.clear()
        try:
            doc = attempt()
            _checks_that_hold(doc, case, notes)
            doc = normalise(doc)
            new, old = test(doc, [case]), test(doc, earlier)
        except (ProcedureError, Unresolved) as exc:
            why = why or str(exc)
            continue
        if new["passed"] != 1:
            why = why or new["cases"][0].get("why") or "it does not solve the new case"
            continue
        replaced = attempt is other_calls
        if old["passed"] < old["total"] and not replaced:
            why = why or "it no longer solves an earlier case: " + str(next(r.get("why") for r in old["cases"] if not r["ok"]))
            continue
        report = {"passed": new["passed"] + old["passed"], "total": 1 + old["total"], "cases": [*new["cases"], *old["cases"]]}
        if replaced and old["passed"] < old["total"]:
            report["not_comparable"] = old["total"] - old["passed"]
        return doc, report, "; ".join(dict.fromkeys(notes)) or "It follows what the model did"
    raise CannotCompile(why or "What the model did does not give a correction")


__all__ = ["handover", "for_writing", "moved", "rewrite", "relocate", "correct", "test"]
