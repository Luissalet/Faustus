"""verification.py — VER-01/02/04/05/06: the single point where "the model
says it is done" gets checked against evidence, not against its own claim.

Nothing here replaces an existing authority — every function composes one
that already exists:

  * VER-01 `verify_criterion`/`mark_not_verifiable`/`waive_criterion`/
    `criteria_summary` add explicit, evidence-only states on top of
    `contracts.task.AcceptanceCriterion` (see the note below `CRITERION_STATES`
    for why this is a second vocabulary, not a widened one).
  * VER-02 `run_verifier` is a uniform front door onto `src.project_tests`
    (tests via `detect_test_command`/`run_tests`/`compare_with_baseline`,
    already battle-tested; lint/build/typecheck via the new
    `project_tests.detect_command`) — it runs nothing on its own.
  * VER-04 `material_proof` reconciles a task's claimed evidence through
    `src.prove.prove` (ChangeSet vs. an output_oracle-checked verification).
  * VER-05 `verify_citation` reads `src.claim_verify.verify`'s five-layer
    ladder as three words instead of a bool + layer number.

  * `verify_contract_link`/`contract_state` decide the state of a contract
    criterion (src/contract_criteria.py) from one tool call of the turn the
    model linked it to (`criteria_check`).

Stdlib only beyond the modules above. Nothing here talks to agent_loop or
Studio directly: the loop reaches `verify_contract_link` through
`contract_criteria.CriteriaBook.apply_links`.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from src import prove as _prove_mod
from src import project_tests
from src.claim_verify import verify as _verify_claim
from src.contracts.task import AcceptanceCriterion

# ─────────────────────────────────────────────────────────────────────────
# VER-01 — acceptance criteria with explicit, evidence-only states
# ─────────────────────────────────────────────────────────────────────────

#: Deliberately NOT `contracts.task.ACCEPTANCE_STATES` (pending/proven/unmet/
#: not_checked/not_applicable). That tuple is part of a frozen wire contract
#: this lot does not own (`AcceptanceCriterion.from_mapping` rejects anything
#: outside it, and `src/contracts/task.py` is not in this lot's file list) —
#: widening it would be an edit to a file the lot forbids touching, dressed
#: up as an addition. This is the vocabulary the lot literally asks for
#: (`pending | verified | failed | not_verifiable | waived(by, reason)`);
#: see the lot report for the two-line change to `contracts/task.py` that
#: would let `AcceptanceCriterion.state` carry it natively instead.
CRITERION_STATES = ("pending", "verified", "failed", "not_verifiable", "waived")


@dataclass(frozen=True)
class CriterionVerdict:
    """One criterion's VERIFICATION state — never the model's own checkbox.

    `state` only ever comes from one of the three functions below, each of
    which takes EVIDENCE (a pass/fail signal, a "cannot check this" reason,
    or a named human waiver). None of them has a parameter for "the model
    marked this done" — there is nothing a model's own claim could pass
    through this module that would move a criterion off `pending` by itself.
    """

    criterion_id: str
    state: str
    evidence_refs: Tuple[str, ...] = ()
    detail: str = ""
    waived_by: Optional[str] = None
    waived_reason: Optional[str] = None

    def to_mapping(self) -> Dict[str, Any]:
        return {
            "criterion_id": self.criterion_id, "state": self.state,
            "evidence_refs": list(self.evidence_refs), "detail": self.detail,
            "waived_by": self.waived_by, "waived_reason": self.waived_reason,
        }


def _criterion_id(criterion: Any) -> str:
    if isinstance(criterion, AcceptanceCriterion):
        return criterion.id
    if isinstance(criterion, Mapping):
        return str(criterion.get("id") or "")
    return str(getattr(criterion, "id", "") or "")


def verify_criterion(criterion: Any, *, evidence_ok: Optional[bool] = None,
                     evidence_refs: Sequence[str] = (), detail: str = "") -> CriterionVerdict:
    """The only ordinary (non-waiver) way a criterion's state moves.

    `evidence_ok` must come from evidence the caller actually looked at —
    e.g. one entry of `material_proof(task)["missing"]`, or a `run_verifier`
    result — never a raw "the model says this is done" bit (this function
    has no such parameter). `None` (no evidence examined yet, or evidence
    that neither confirms nor denies) keeps the criterion `pending`: that one
    rule is the whole of the QA-19 guarantee — a checkbox the model ticks
    with nothing behind it never becomes `verified`.
    """
    cid = _criterion_id(criterion)
    if evidence_ok is None:
        return CriterionVerdict(cid, "pending", tuple(evidence_refs), detail or "no evidence examined yet")
    state = "verified" if evidence_ok else "failed"
    return CriterionVerdict(cid, state, tuple(evidence_refs), detail)


def mark_not_verifiable(criterion: Any, *, reason: str) -> CriterionVerdict:
    """The criterion cannot be checked at all (needs a human to look at a
    screenshot, a subjective judgement call, a live external system, …) —
    distinct from `pending` ("not checked YET") and from `waived` (a human
    said "skip it" for a criterion that COULD have been checked)."""
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("mark_not_verifiable requires a non-blank reason")
    return CriterionVerdict(_criterion_id(criterion), "not_verifiable", detail=reason)


def waive_criterion(criterion: Any, *, by: str, reason: str) -> CriterionVerdict:
    """A human explicitly decided this criterion does not need to hold —
    always named (`by`) and always explained (`reason`): a "waiver" with
    either blank is not a waiver, it is a state change with the evidence
    missing, which is exactly what this module exists to refuse."""
    by = (by or "").strip()
    reason = (reason or "").strip()
    if not by or not reason:
        raise ValueError("waive_criterion requires both a non-blank `by` and `reason`")
    return CriterionVerdict(_criterion_id(criterion), "waived",
                            waived_by=by, waived_reason=reason,
                            detail=f"waived by {by}: {reason}")


#: VER-01 verdict state -> `contracts.task.ACCEPTANCE_STATES` name, for the
#: contract criteria of a turn (src/contract_criteria.py).
_CONTRACT_STATE = {"verified": "proven", "failed": "unmet", "not_verifiable": "not_applicable",
                   "waived": "not_applicable", "pending": "pending"}


def contract_state(verdict_state: str) -> str:
    return _CONTRACT_STATE.get(str(verdict_state or ""), "pending")


def _mentions(haystack: str, token: str) -> bool:
    """`token` appears in `haystack` as a whole token: letters and digits may
    not continue it on either side (an underscore or a dot may: a test named
    `test_get_memory` mentions `get`)."""
    token = (token or "").strip().lower()
    if not token:
        return False
    import re as _re
    return _re.search(r"(?<![A-Za-z0-9])" + _re.escape(token) + r"(?![A-Za-z0-9])", haystack) is not None


def _subject_mentioned(haystack: str, subject: str) -> bool:
    subject = (subject or "").strip()
    if not subject:
        return True
    if " " not in subject:
        return _mentions(haystack, subject)
    # A case phrase ("missing argument"): any of its content words will do.
    words = [w for w in subject.lower().split() if len(w) >= 4] or subject.lower().split()
    return any(_mentions(haystack, w) for w in words)


#: Units that name the same measure, for matching a limit against an output.
#: Every byte unit is one family (a measurement in bytes, KB or GiB shows a
#: limit stated in MiB); time units are kept apart (`0.31s` is not `5 ms`).
_BYTE_UNITS = ("b", "byte", "bytes", "kb", "kib", "kilobytes", "mb", "mib", "megabytes", "gb", "gib",
               "gigabytes", "tb", "tib")
_UNIT_ALIASES = (
    _BYTE_UNITS, ("ms", "msec", "milliseconds", "millisecond"), ("us", "µs", "microseconds"),
    ("ns", "nanoseconds"), ("s", "sec", "secs", "second", "seconds", "segundo", "segundos"),
    ("min", "mins", "minute", "minutes", "minuto", "minutos"), ("h", "hr", "hrs", "hour", "hours", "hora", "horas"),
    ("%", "percent"),
)


def _unit_family(unit: str) -> Tuple[str, ...]:
    u = (unit or "").strip().lower()
    for fam in _UNIT_ALIASES:
        if u in fam:
            return fam
    if u.endswith("s") and len(u) > 3:
        return (u, u[:-1])
    return (u, u + "s")


def _limit_shown(haystack: str, limit: Mapping[str, Any], *, tight: bool = False) -> bool:
    """A limit is shown by a measurement in its unit family (`31 MB` or
    `31457280 bytes` for "under 64 MiB", `12 ms` for "within 5 ms", also
    inside an identifier: `test_put_under_64mb`) or by its own number in a
    comparison (`<= 64`, `under 64`) - never by the bare digits (`5 passed` is
    not "5 ms")."""
    import re as _re
    num = str(limit.get("num") or "").strip()
    fam = [_re.escape(u) for u in _unit_family(str(limit.get("unit") or "")) if u]
    if tight:
        # The harness judging alone: a one-letter unit has to touch its
        # number (`5s`, `300b`); `1 b'` in `rc=1 b'{...}'` is not a size.
        fam = [u for u in fam if len(u) > 1] + ["(?<=\\d)" + u for u in fam if len(u) == 1]
    if fam and _re.search(r"(?<![A-Za-z0-9.])\d+(?:[.,]\d+)?[ _]?(?:" + "|".join(sorted(fam, key=len, reverse=True))
                          + r")(?![A-Za-z])", haystack, _re.I):
        return True
    if num and _re.search(r"(?:<=?|>=?|≤|≥|\b(?:under|below|above|over|max(?:imum)?|min(?:imum)?|limit|at most|"
                          r"at least|less than|more than|menos de|m[áa]s de|m[áa]ximo|m[íi]nimo)\b)\s*"
                          + _re.escape(num) + r"(?![\d.])", haystack, _re.I):
        return True
    return False


import re as _re_mod  # noqa: E402

_UNIT_FACTORS = {
    **{u: 1.0 for u in ("b", "byte", "bytes")},
    **{u: 1024.0 for u in ("kb", "kib", "kilobytes")},
    **{u: 1024.0 ** 2 for u in ("mb", "mib", "megabytes")},
    **{u: 1024.0 ** 3 for u in ("gb", "gib", "gigabytes")},
    **{u: 1024.0 ** 4 for u in ("tb", "tib")},
    **{u: 1e-3 for u in ("ms", "msec", "milliseconds", "millisecond")},
    **{u: 1e-6 for u in ("us", "µs", "microseconds")},
    **{u: 1.0 for u in ("s", "sec", "secs", "second", "seconds", "segundo", "segundos")},
    **{u: 60.0 for u in ("min", "mins", "minute", "minutes", "minuto", "minutos")},
    **{u: 3600.0 for u in ("h", "hr", "hrs", "hour", "hours", "hora", "horas")},
}
_UPPER_WORDS = _re_mod.compile(
    r"(?:<=?|≤|\b(?:at most|no more than|up to|under|below|less than|within|max(?:imum)?|"
    r"menos de|m[áa]ximo|hasta|en menos de)\b)\s*[^\d\n]{0,12}$", _re_mod.I)
_LOWER_WORDS = _re_mod.compile(
    r"(?:>=?|≥|\b(?:at least|no fewer than|no less than|over|above|more than|min(?:imum)?|"
    r"m[áa]s de|m[íi]nimo)\b)\s*[^\d\n]{0,12}$", _re_mod.I)


def _limit_measured(haystack: str, limit: Mapping[str, Any], quote: str, near_terms: Sequence[str]) -> bool:
    """The harness judging alone: a limit is shown by a measurement in the
    limit's unit family that is not zero, that respects the bound the sentence
    states (`at most 300 MB` is not shown by `400 MB`; `at least 4 lines` is not
    shown by `2 lines`), and that sits on a line (or next to one) naming a term
    of the criterion: the measured operation, not any `4 passed in 0.99s`."""
    import re as _re
    unit = str(limit.get("unit") or "").strip().lower()
    try:
        bound = float(str(limit.get("num") or "").replace(",", ""))
    except ValueError:
        return False
    fam = [u for u in _unit_family(unit) if u]
    if not fam:
        return False
    factor = _UNIT_FACTORS.get(unit)
    q = str(quote or "")
    direction = ""
    for m in _re.finditer(r"(?<![\d.,])" + _re.escape(str(limit.get("num") or "")) + r"(?![\d])", q):
        before = q[max(0, m.start() - 30):m.start()]
        if _UPPER_WORDS.search(before):
            direction = "upper"
            break
        if _LOWER_WORDS.search(before):
            direction = "lower"
            break
    if not direction:
        return False  # a size or a count the sentence states, not a bound to be shown
    pat = _re.compile(r"(?<![A-Za-z0-9.])(\d+(?:[.,]\d+)?)(?:[ _]?)(" + "|".join(
        sorted((_re.escape(u) if len(u) > 1 else "(?<=\\d)" + _re.escape(u) for u in fam), key=len, reverse=True))
        + r")(?![A-Za-z])", _re.I)
    lines = haystack.splitlines()
    terms = [t.lower() for t in near_terms if t]
    for i, line in enumerate(lines):
        for m in pat.finditer(line):
            try:
                value = float(m.group(1).replace(",", "."))
            except ValueError:
                continue
            if value <= 0:
                continue
            f_out = _UNIT_FACTORS.get(m.group(2).lower())
            if factor is not None and f_out is not None:
                value_c, bound_c = value * f_out, bound * factor
            else:
                value_c, bound_c = value, bound
            if direction == "upper" and value_c >= bound_c * 0.9999999:
                continue  # at or over the bound: the limit itself being echoed, or a breach
            if direction == "lower" and value_c < bound_c * 0.9999999:
                continue
            if any(_mentions(line.lower(), t) for t in terms):
                return True
    return False


def _status_shown(haystack: str, status: int) -> bool:
    """An HTTP status in an output: a response line (`HTTP/1.1 404 Not
    Found`), a `status: 404`/`status_code=404` field, or a curl `-w
    "%{http_code}"` line of its own (bare, or with the reason phrase). The
    number as a word in a body (`{"error": "404"}`, "item 404 Not Found in
    ...") is not a status."""
    import re as _re
    n = str(int(status))
    return bool(_re.search(r"HTTP/\d(?:\.\d)?\s+" + n + r"\b", haystack, _re.I)
                or _re.search(r"status(?:[_ ]?code)?[\"']?\s*[:=]\s*[\"']?" + n + r"\b", haystack, _re.I)
                or _re.search(r"(?m)^[ \t]*" + n + r"(?:[ \t]+[A-Z][A-Za-z]*(?:[ \t-][A-Z][A-Za-z]*)*)?[ \t]*$",
                              haystack))


_TEST_ID_RE = None


def _test_ids(command: str, output: str, named: str = "") -> List[str]:
    """Test ids a call ran: `path::name` in its command or in `-v` output,
    and the test named by the link when the command or output shows it."""
    import re as _re
    global _TEST_ID_RE
    if _TEST_ID_RE is None:
        _TEST_ID_RE = _re.compile(r"[\w./\\-]*::[\w\[\]\-.:]+")
    ids = [t for t in _TEST_ID_RE.findall(command or "")]
    # `-v` lines: `path::name PASSED`. Token scan, linear in the output (a
    # regex like `\S*::\S+\s+PASSED` is quadratic on one long token).
    for line in (output or "").splitlines():
        if "::" in line and "PASSED" in line:
            parts = line.split()
            ids += [p for p, nxt in zip(parts, parts[1:]) if "::" in p and nxt == "PASSED"]
    named = (named or "").strip()
    if named and (named.lower() in (command or "").lower() or named.lower() in (output or "").lower()
                  or named.split("::")[-1].lower() in (command or "").lower()):
        ids.append(named)
    return ids


import re as _re_mod
_FAILURE_WORDS = _re_mod.compile(r"\b(?:fail\w*|error\w*|reject\w*|refus\w*|invalid|falla\w*|rechaz\w*)\b", _re_mod.I)


#: Distinct content words a call's output must show to prove a criterion that
#: has no harder term, when the harness (not the model) picks the call.
AUTO_KEY_WINDOW = 4
AUTO_MIN_WORDS = 3

#: A key carried by at most this many criteria (but more than `AUTO_MAX_KEY_DF`)
#: counts as one unit of evidence next to another; a key in more of them
#: only counts next to a measurement (a limit, a format, an exit/status).
AUTO_SMALL_KEY_DF = 4

#: What a CRASHED run prints: the runtime or the test runner failing, as
#: opposed to the program under test reporting an error on purpose
#: (`{"error": {"code": "corrupt"}}`, `error: unknown command`). A traceback,
#: an uncaught exception line, pytest's `FAILED path::test` / `ERROR path`
#: lines or `N failed`, a command that does not exist.
_CRASH_RE = _re_mod.compile(
    r"Traceback \(most recent call last\)|\b[A-Z][A-Za-z_]*(?:Error|Exception):|"
    r"^\s*(?:FAILED|ERROR)\s+\S*(?:::|\.py\b)|\b[1-9]\d*\s+(?:failed|errors?)\b|"
    r"command not found|is not recognized as|No such file or directory",
    _re_mod.M)
_ABOUT_CRASH_RE = _re_mod.compile(r"traceback|exception|crash|stack\s*trace", _re_mod.I)

#: What a WRAPPER prints when the thing it ran did not work, even if the
#: wrapper itself exited 0: a `FAIL` / `-> FAIL` verdict line (upper case, not
#: `FAIL: 0`), `rc=1` / `exit status 2` beside a failure word, an interpreter
#: that could not start the program (`No module named meter`,
#: `ModuleNotFoundError`, `command not found`). Unlike `_CRASH_RE` no
#: criterion is exempt from it: a run that printed this did not succeed.
_HARD_FAIL_RE = _re_mod.compile(
    r"(?<!\b0 )\bFAIL(?:ED|URE)?\b(?!\s*[:=]?\s*0\b)|"
    r"\brc\s*=\s*[1-9]\d*\b[^\n]*\b(?:FAIL\w*|ERROR\w*|Traceback|No module named)|"
    r"\bexit(?:ed)?\s+(?:status|code)[:= ]+\s*[1-9]\d*\b|"
    r"No module named\b|ModuleNotFoundError|command not found|is not recognized as|"
    r"\b[1-9]\d*\s+(?:failed|errors?)\b|^\s*ERROR\s+\S+\.py\b", _re_mod.M)


def output_shows_failure(text: str) -> bool:
    """The output of a run that crashed or failed its tests (see `_CRASH_RE`).
    Used when the harness, not the model, picks the call."""
    return bool(_CRASH_RE.search(text or ""))


def output_shows_hard_failure(text: str) -> bool:
    """The output of a run that reports its own failure (see `_HARD_FAIL_RE`)."""
    return bool(_HARD_FAIL_RE.search(text or ""))


#: A term that is in most sentences of any task says nothing about one of
#: them. Used with the book's term frequencies (`CriteriaBook.term_df`).
AUTO_MAX_KEY_DF = 2      # a key counts alone when at most this many criteria carry it
AUTO_MAX_WORD_DF = 5     # a word counts at all when at most this many criteria carry it
_GENERIC_TERMS = frozenset("""
a an the and or not no yes true false none null nil ok okay error errors fail failed failure pass passed
id ids name names value values type types data file files path paths line lines text string strings number
numbers count total start starts end ends begin stop run runs running report reports result results output
outputs input inputs list lists item items key keys json csv time date day days hour hours minute minutes
second seconds command commands option options default defaults field fields format formats code status
state message messages index main test tests set get put post delete open close read write version help
usage example examples python python3 py echo bash sh zsh node npm pip cmd powershell pwsh git make curl
new old issue issues comment comments body author created updated deleted state title label labels store
item items user users project projects record records page pages size entry entries event events member
members account accounts owner message group groups summary total amount price cost
""".split())
#: A sentence that states a condition or a relation (only when, never, except,
#: computed from, A -> B) is not shown by the names in it appearing in an output.
_RELATION_RE = _re_mod.compile(
    r"\b(?:only|never|not|no|unless|except|differ\w*|different|computed|derived|applied|equal\w*|same|"
    r"before|after|than|without|kept|each|every|all|whenever|if|iff|when|once|previous|next|most|least|"
    r"unique|duplicate\w*|sorted|sort|order\w*|ascending|descending|more|less|fewer|larger|smaller|greater|"
    r"lower|higher|first|last|latest|earliest)\b|->|=>|\u2192",
    _re_mod.I)
_ESCAPE_KEY_RE = _re_mod.compile(r"\\[A-Za-z0-9\\'\"]")
#: A file name says the file exists (`ls`, `test -f`, `grep -c` show it), not
#: what it contains: it never proves alone.
_FILE_KEY_RE = _re_mod.compile(
    r"\.(?:md|markdown|txt|rst|exe|dll|cmd|bat|ps1|sh|json|jsonl|csv|tsv|toml|cfg|ini|conf|yaml|yml|xml|html|css|js|ts|"
    r"py|db|sqlite|log|lock|zip|png|jpg|pdf)$", _re_mod.I)


def generic_key(key: str) -> bool:
    """A key too generic to prove anything alone: no letters (`'1'`, `0.5`,
    `\\n`), a single character (`Z`), an escape sequence, or a common word."""
    k = str(key or "").strip().strip("`'\"").strip()
    if not k:
        return True
    if _ESCAPE_KEY_RE.search(k) or _FILE_KEY_RE.search(k):
        return True
    alnum = _re_mod.sub(r"[^A-Za-z0-9]", "", k)
    if len(alnum) <= 1 or not _re_mod.search(r"[A-Za-z]", alnum):
        return True
    if k.endswith("/") or _re_mod.match(r"^python[0-9.]*\s+-", k, _re_mod.I):  # a directory, `python -c`
        return True
    if len(alnum) == 2 and alnum.isalpha():  # `by`, `db`, `to`: a word, not an identifier
        return True
    return k.lower() in _GENERIC_TERMS


_LABEL_ECHO_RE = _re_mod.compile(
    r"\bC\d{2,4}\b|\[(?:OK|PASS|PASSED|ok)\b|^\s*(?:PASS|OK|ok|\u2713|\u2714)[ :\t]+\S", _re_mod.M)


def strip_label_echo(text: str) -> str:
    """Drop the output lines that carry a criterion id or a `[OK ...]` label: a
    script printing `[OK C012: the paraphrase]` proves its own label, not the
    behaviour."""
    if not text or not _LABEL_ECHO_RE.search(text):
        return text
    return "\n".join(l for l in text.split("\n") if not _LABEL_ECHO_RE.search(l))


def _quoted_in(hay: str, key: str) -> bool:
    """`key` appears between quotes (`"energy_wh"`, `'code'`, `"conflict"`)."""
    k = _re_mod.escape(key.strip().lower())
    return _re_mod.search(r"[\"']" + k + r"[\"']", hay) is not None


def strip_command_echo(output: str, command: str) -> str:
    """Drop the output lines that are text the model typed into its own command
    (a `print("env X not set ...")` literal): the program did not say it."""
    if not output or not command:
        return output
    cmd = command
    kept = []
    for line in output.split("\n"):
        t = line.strip()
        if len(t) >= 14 and t in cmd:
            continue
        kept.append(line)
    return "\n".join(kept)


def quote_anchors(quote: str) -> List[str]:
    """Numbers and identifier-like tokens (`snake_case`, `a.b`, `camelCase`) of
    a sentence: what a words-only criterion must show besides its words."""
    q = str(quote or "")
    nums = [n for n in _re_mod.findall(r"(?<![\w.])\d[\d.,]*(?![\w])", q) if n.strip(".,") not in ("0", "1", "")]
    idents = _re_mod.findall(r"\b[A-Za-z]+(?:[_.][A-Za-z0-9]+)+\b|\b[a-z]+[A-Z][A-Za-z]+\b", q)
    return [t.strip(".,").lower() for t in nums + idents if t.strip(".,")]


def bare_token_quote(quote: str) -> bool:
    """A criterion whose whole sentence is one token (`meters`, `Z`): there is
    nothing to demonstrate beyond the token showing up."""
    return len(_re_mod.findall(r"[A-Za-z0-9_]+", str(quote or ""))) <= 1


def raw_usage(call: Mapping[str, Any]) -> bool:
    """The output is just a usage message (argparse and the like)."""
    return str(call.get("output") or "").lstrip().lower().startswith("usage:")


def verify_contract_link(criterion: Mapping[str, Any], call: Optional[Mapping[str, Any]], *,
                         last_mutation_seq: int = -1, strict: bool = True,
                         test: str = "", budget_s: float = 0.5, auto: bool = False,
                         df: Optional[Mapping[str, int]] = None,
                         terms_out: Optional[List[str]] = None) -> CriterionVerdict:
    """Does one tool call of the turn show this contract criterion?

    The model names the call; this decides. `evidence_ok=True` only when:
      * the call exists in this turn (`call` is not None) and is not a
        print-only command (`echo`/`printf`/`Write-Output`/`Write-Host`/a
        here-doc, also piped into `tee`/`Out-File`/..., or `python -c`/
        `node -e` that only prints literals): printing your own claim proves
        nothing; nor a help or usage call (`-h`/`--help`/`help`/`/?`, or a
        failing call whose output is only usage or argv);
      * with `strict` (setting `agent_contract_criteria_strict_evidence`):
        it ran after the turn's last change to the workspace (`seq` not
        before `last_mutation_seq`);
        its OUTPUT names the criterion's subject when it has one (a check of
        `put` is not a check of `get`) - or the subject is a command or route
        template the call actually ran (`template_ran`: not grep/ls/cat/type/
        Select-String of a file, not a help call), or the call is a passing
        targeted test run whose test id names it;
        a command or route template is only a LOCATOR: when the criterion
        names one that is not its subject, the call must have run it too.
        A template proves the whole criterion only when the rule is purely
        about the invocation form (`invocation_only`): then a successful run
        (exit 0, or the failure the sentence names) is the evidence;
        otherwise it shows at least one of the criterion's terms IN THE
        OUTPUT:
          - a key (backtick literal, quoted string, dotted/snake name);
          - an output form matcher (src/contract_criteria.py
            `_literal_matcher`): a date/instant/regex format, or a JSON shape
            with ALL its keys, or a JSON document;
          - a limit as a measurement in its unit family, or its number in a
            comparison - not bare digits;
          - the exit status it names (the call's exit code), or the HTTP
            status it names, in the response (a 200 never proves a 404 rule);
        or, with none of those, one of its content words.
        Test ids of a passing targeted run count as output for these terms.
    Matching runs on a window of the output (first 2 KB + last 8 KB) in short
    segments, with regexes from the task translated into a safe subset, under
    a per-link deadline `budget_s`; past it the link is `pending` with
    "not proven (matcher timeout)", never an exception.
    The exit code is NOT required to be 0: a criterion about an error is shown
    by a command that fails with that error. Anything short of that keeps the
    criterion `pending` with the reason in `detail` - never `failed`, which
    only the model's own admission (`verify_criterion(evidence_ok=False)`)
    produces.

    `auto=True` is the harness judging a call on its own
    (`CriteriaBook.auto_link`): nobody pointed at the call, so it is stricter:
      * a run that failed (exit code other than 0, a traceback, a failed test
        line) proves nothing, unless the criterion is itself about a failure,
        and then only by a specific term (never by plain words);
      * an exit status or a bare "JSON document" only counts together with
        the criterion's subject, one of its keys, or `AUTO_MIN_WORDS` of its
        words (a bare "exit 0" rule is never proven by just any clean run);
      * a criterion with no key, form matcher, limit, exit status or HTTP
        status is only proven when at least `AUTO_MIN_WORDS` distinct content
        words of it show in the output - one shared word proves nothing;
      * a run that reports its own failure (`FAIL`, `rc=1 ... FAIL`,
        `No module named`, `command not found`) proves nothing, whatever its
        exit code, and a criterion whose whole sentence is one token is never
        proven;
      * only DISTINCTIVE terms count (`df` = in how many criteria of the book
        each term occurs). A key counts only QUOTED in the output
        (`"energy_wh":`, `'code': 'invalid'`), together with the other keys of
        its sentence inside a few lines (`AUTO_KEY_WINDOW`); a file name
        (`README.md`, `cmd.exe`), a digit, one character, an escape sequence or
        a common noun is generic and never counts. A key, a form, a limit, an
        exit status or an HTTP status is one piece of evidence and the harness
        needs two independent ones (the criterion's subject only sets the
        scene); several keys count as two when nearly all of them show and one
        is rare (`AUTO_SMALL_KEY_DF`); a word counts only when at most
        `AUTO_MAX_WORD_DF` criteria carry it;
      * a limit is a measurement in its unit family that is not zero, respects
        the bound the sentence states (direction included) and sits on a line
        that names a term of the criterion (`_limit_measured`);
      * a sentence of conditions (only, never, at most, sorted, A -> B) is not
        shown by keys alone, and a sentence about HTTP statuses needs a status
        in the output; a criterion with only words needs `AUTO_MIN_WORDS`
        distinct words AND a number or identifier of the sentence
        (`quote_anchors`), and the task statement itself is never auto-proven;
      * output lines that carry a criterion id or an `[OK ...]`/`PASS` label
        and text the model typed into its own command are not the program's
        output (`strip_label_echo`, `strip_command_echo`); pytest summaries
        with failures or errors (`3 failed`, `1 error`, `ERROR x.py`) are
        failures, with no exemption for a criterion about tests.
        `terms_out` receives the labels of the matched terms (the harness ranks
        the criteria one call proves by their number).
    """
    if call is None:
        return verify_criterion(criterion, evidence_ok=None,
                                detail="no tool call of this turn matches that reference")
    ref = str(call.get("call_id") or "")
    from src.contract_criteria import is_echo_only, matcher_shown
    command = str(call.get("command") or "")
    if is_echo_only(str(call.get("tool") or ""), command):
        return verify_criterion(criterion, evidence_ok=None, evidence_refs=[ref],
                                detail="that call only prints text you wrote (echo/printf/Write-Output/print); "
                                       "run the program or test that shows it")
    from src.contract_criteria import is_help_call
    if is_help_call(command) or raw_usage(call):
        return verify_criterion(criterion, evidence_ok=None, evidence_refs=[ref],
                                detail="that call shows help or usage text, not the behaviour; run the "
                                       "program for real")
    if not strict:
        return verify_criterion(criterion, evidence_ok=True, evidence_refs=[ref], detail="call exists")
    seq = int(call.get("seq") or 0)
    if seq < int(last_mutation_seq):
        return verify_criterion(criterion, evidence_ok=None, evidence_refs=[ref],
                                detail="stale: the workspace changed after that call; run the check again")
    from src.contract_criteria import _window
    full_out = str(call.get("output") or "")
    # Every term search runs on the same bounded window as the form matchers
    # (first 2 KB + last 8 KB); only the linear test-id scan sees it all.
    raw_out = _window(full_out)
    if auto:
        raw_out = strip_command_echo(strip_label_echo(raw_out), command)
    out = raw_out.lower()
    about_failure = bool(_FAILURE_WORDS.search(str(criterion.get("quote") or "")))
    if auto and bare_token_quote(str(criterion.get("quote") or "")):
        return verify_criterion(criterion, evidence_ok=None, evidence_refs=[ref],
                                detail="the criterion is a single token; it is not proven by a call on its own")
    if auto and output_shows_hard_failure(raw_out):
        return verify_criterion(criterion, evidence_ok=None, evidence_refs=[ref],
                                detail="that run reports a failure (FAIL, rc=1, a missing module or command); "
                                       "a clean run is needed")
    crashed = bool(auto and output_shows_failure(raw_out))
    failing = bool(auto and (crashed or call.get("exit_code") not in (0, None)))
    if crashed and not _ABOUT_CRASH_RE.search(str(criterion.get("quote") or "")):  # tests are not exempt
        # The harness picked this call: a crash or a failed test run shows
        # nothing about the program's behaviour, whatever words it contains.
        return verify_criterion(criterion, evidence_ok=None, evidence_refs=[ref],
                                detail="that run crashed or failed its tests; a clean run is needed")
    if failing and not about_failure and not crashed:
        # A non-zero exit shows a failure, so it can only prove a criterion
        # that is about one (and then only by a specific term, never plain words).
        return verify_criterion(criterion, evidence_ok=None, evidence_refs=[ref],
                                detail="that run failed (exit "
                                       f"{call.get('exit_code')}); a clean run is needed")
    located = (command + "\n" + raw_out).lower()
    passing_tests = _test_ids(command, full_out, test) if call.get("exit_code") == 0 else []
    tests_text = "\n".join(passing_tests).lower()
    import time as _time
    deadline = _time.monotonic() + float(budget_s)
    timed_out = False

    def shown(m: Mapping[str, Any]) -> bool:
        nonlocal timed_out
        r = matcher_shown(dict(m), output=raw_out, command=command, deadline=deadline)
        if r is None:
            timed_out = True
        return bool(r)

    # Command and route templates only LOCATE the call: it must have run the
    # program with that invocation (not grep/ls/cat of it, not --help).
    templates = [m for m in (criterion.get("matchers") or []) if isinstance(m, Mapping) and m.get("on") == "command"]
    subject = str(criterion.get("subject") or "")
    subject_matcher = criterion.get("subject_matcher")
    subject_is_template = isinstance(subject_matcher, Mapping) and subject_matcher.get("on") == "command"
    if subject:
        if isinstance(subject_matcher, Mapping):
            subject_ok = shown(subject_matcher)
        else:
            # In the output, in the id of a passing targeted test, or - for a
            # one-word subject - as an argument of the command that ran
            # (`python -m vault get ...` is a check of `get`; its terms must
            # still show in the output).
            args = command.split(None, 1)[1].lower() if len(command.split(None, 1)) > 1 else ""
            subject_ok = (_subject_mentioned(out, subject)
                          or bool(tests_text and _subject_mentioned(tests_text, subject))
                          or (" " not in subject.strip() and _mentions(args, subject.lower())))
        if not subject_ok:
            return verify_criterion(criterion, evidence_ok=None, evidence_refs=[ref],
                                    detail=("that call did not run `" + subject + "` (a help, usage, grep or "
                                            "listing call does not count)") if subject_is_template else
                                    f"the output of that call does not mention `{subject}`; "
                                    "check this subject on its own and print it")
    if templates and not subject_is_template and not any(shown(m) for m in templates):
        return verify_criterion(criterion, evidence_ok=None, evidence_refs=[ref],
                                detail="that call did not run the invocation the criterion names ("
                                       + ", ".join(str(m.get("src")) for m in templates[:3]) + ")")
    if test and not (_mentions(located, test.lower()) or test.lower() in located
                     or test.split("::")[-1].lower() in located):
        return verify_criterion(criterion, evidence_ok=None, evidence_refs=[ref],
                                detail=f"that call does not run or show `{test}`")
    from src.contract_criteria import invocation_only
    if auto and invocation_only(dict(criterion)):
        return verify_criterion(criterion, evidence_ok=None, evidence_refs=[ref],
                                detail="an invocation form is shown by a run the model points at, not by any clean run")
    if invocation_only(dict(criterion)):
        # Nothing but an invocation form: running it is the proof - and it
        # must succeed, unless the sentence is about a failure.
        if call.get("exit_code") not in (0, None) and not _FAILURE_WORDS.search(str(criterion.get("quote") or "")):
            return verify_criterion(criterion, evidence_ok=None, evidence_refs=[ref],
                                    detail="that invocation failed (exit "
                                           f"{call.get('exit_code')}); the form is shown by a successful run")
        return verify_criterion(criterion, evidence_ok=True, evidence_refs=[ref], detail="shown by " + ref)
    # Every other term must show in the OUTPUT.
    hay = out + ("\n" + tests_text if tests_text else "")
    keys = [str(k) for k in (criterion.get("keys") or []) if str(k).strip() and str(k) != subject]
    out_matchers = [m for m in (criterion.get("matchers") or []) if isinstance(m, Mapping) and m.get("on") == "output"]
    limits = [l for l in (criterion.get("limits") or []) if isinstance(l, Mapping)]
    exits = [x for x in (criterion.get("exits") or []) if isinstance(x, int)]
    statuses = [x for x in (criterion.get("statuses") or []) if isinstance(x, int)]
    words = [str(w) for w in (criterion.get("words") or []) if str(w).strip()]
    if keys or out_matchers or limits or exits or statuses:
        key_hit = any(_mentions(hay, k) or (not k.isalnum() and k.lower() in hay) for k in keys)
        if auto:
            # Nobody pointed at this call, so only terms that tell this
            # criterion from the others count (see the docstring).
            dfm = df or {}
            nk: List[str] = []
            for k in keys:
                kk = k.strip().strip("`'\"").strip()
                if kk and not generic_key(kk) and kk.lower() not in {x.lower() for x in nk}:
                    nk.append(kk)
            # a key counts when it shows QUOTED (`"energy_wh":`, `'code': 'invalid'`):
            # a bare word in a log line, a source listing or a test label is not the
            # program's output
            hit_keys = [k for k in nk if _quoted_in(hay, k)]
            if len(nk) >= 2 and len(hit_keys) >= 2:
                # the keys of one sentence have to show together (one record, a few
                # lines), not scattered over unrelated commands of a long output
                lines_ = hay.split("\n")[:4000]
                best: List[str] = []
                for i_ in range(len(lines_)):
                    win = "\n".join(lines_[i_:i_ + AUTO_KEY_WINDOW])
                    got = [k for k in hit_keys if _quoted_in(win, k)]
                    if len(got) > len(best):
                        best = got
                        if len(best) == len(hit_keys):
                            break
                hit_keys = best
            kdf = lambda k: int(dfm.get(k.strip().lower(), 0))  # noqa: E731
            dwords = {w.lower() for w in words
                      if int(dfm.get(w.lower(), 0)) <= AUTO_MAX_WORD_DF and _mentions(hay, w)}
            word_unit = len(dwords) >= AUTO_MIN_WORDS
            subj_unit = bool(subject) and int(dfm.get("s:" + subject.strip().lower(), 0)) <= AUTO_MAX_WORD_DF
            # A term that fits any clean run (an exit status, a bare "JSON
            # document") only counts together with the subject, a key or
            # enough distinctive words.
            co = subj_unit or bool(hit_keys) or word_unit
            hit_low = [k.lower() for k in hit_keys]
            matched = [m for m in out_matchers
                       if (co or not m.get("json_doc")) and shown(m)
                       and not any(k in str(m.get("src") or "").lower() for k in hit_low)]
            near = list(nk) + sorted(dwords)
            limit_hits = [l for l in limits
                          if _limit_measured(hay, l, str(criterion.get("quote") or ""), near)]
            exit_hit = bool(co and call.get("exit_code") in exits)
            status_hits = [s_ for s_ in statuses if _status_shown(raw_out, s_)]
            # Keys: several keys count when (nearly) all of them show and at least
            # one is rare in the book; a lone key is one unit and has to be rare.
            if len(nk) >= 2:
                need_keys = len(nk) if len(nk) <= 3 else (2 * len(nk) + 2) // 3
                key_units = 2 if (len(nk) <= 6 and len(hit_keys) >= need_keys
                                  and any(kdf(k) <= AUTO_SMALL_KEY_DF for k in hit_keys)) else 0
            else:
                key_units = 1 if (hit_keys and kdf(hit_keys[0]) <= AUTO_MAX_KEY_DF) else 0
            units = (key_units + int(bool(matched)) + int(bool(limit_hits)) + int(exit_hit)
                     + int(bool(status_hits)) + int(word_unit))
            ok = units >= 2
            others = int(bool(matched)) + int(bool(limit_hits)) + int(exit_hit) + int(bool(status_hits)) + int(word_unit)
            if ok and others == 0 and _RELATION_RE.search(str(criterion.get("quote") or "")):
                ok = False  # names appearing in an output do not show a condition
            if ok and statuses and not status_hits:
                ok = False  # a sentence about HTTP statuses needs a status in the output
            if terms_out is not None and ok:
                terms_out.extend(["k:" + k.strip().lower() for k in hit_keys]
                                 + ["w:" + w for w in sorted(dwords)]
                                 + ["m:" + str(m.get("src")) for m in matched]
                                 + ["l:" + str(l.get("num")) + str(l.get("unit")) for l in limit_hits]
                                 + (["exit"] if exit_hit else []) + ["s:%d" % s_ for s_ in status_hits])
        else:
            ok = (key_hit
                  or any(shown(m) for m in out_matchers)
                  or any(_limit_shown(hay, l) for l in limits)
                  or (call.get("exit_code") in exits)
                  or any(_status_shown(raw_out, s) for s in statuses))
        shown_terms = ", ".join(keys[:3] + [str(m.get("src")) for m in out_matchers[:2]]
                                + [f"{l.get('num')} {l.get('unit')}" for l in limits[:2]]
                                + [f"exit {x}" for x in exits[:2]] + [f"HTTP {s}" for s in statuses[:2]])
    else:
        if auto:
            dfm = df or {}
            hits = {w.lower() for w in words
                    if int(dfm.get(w.lower(), 0)) <= AUTO_MAX_WORD_DF and _mentions(hay, w)}
            anchors = quote_anchors(str(criterion.get("quote") or ""))
            anchored = any(_mentions(hay, a) or a in hay for a in anchors)
            ok = len(hits) >= AUTO_MIN_WORDS and not failing and anchored
            if terms_out is not None and ok:
                terms_out.extend(["w:" + w for w in sorted(hits)])
        else:
            ok = not words or any(_mentions(hay, w) for w in words)
        shown_terms = ", ".join(words[:6])
    if not ok:
        if timed_out:
            return verify_criterion(criterion, evidence_ok=None, evidence_refs=[ref],
                                    detail="not proven (matcher timeout)")
        return verify_criterion(criterion, evidence_ok=None, evidence_refs=[ref],
                                detail=f"the output of that call shows none of the criterion's terms ({shown_terms})")
    return verify_criterion(criterion, evidence_ok=True, evidence_refs=[ref], detail="shown by " + ref)


def criteria_summary(verdicts: Iterable[CriterionVerdict]) -> Dict[str, Any]:
    """Counts per state, and whether a task carrying these criteria may reach
    `succeeded` (contracts.task.TASK_STATES). VER-01's literal ask —
    "bloquea succeeded mientras haya alguno pendiente" — so only `pending`
    blocks; a `failed` or `not_verifiable` criterion is the caller's problem
    to resolve (retry, waive it explicitly, or settle for `partial`), not
    something this function papers over."""
    rows = list(verdicts)
    counts = {s: 0 for s in CRITERION_STATES}
    for v in rows:
        counts[v.state] = counts.get(v.state, 0) + 1
    return {
        "total": len(rows),
        **counts,
        "all_settled": counts["pending"] == 0,
        "blocks_succeeded": counts["pending"] > 0,
    }


# ─────────────────────────────────────────────────────────────────────────
# VER-02 — deterministic verifiers with a before/after baseline
# ─────────────────────────────────────────────────────────────────────────

_SHOWN_LISTS = ("new_failures", "fixed", "preexisting", "unconfirmed", "unattributed")


def _as_shown(out: Dict[str, Any], read: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """The verdict as it leaves: every failure the way `project_tests` shows
    it. Called last, once the lists are made, because what is compared is the
    failures as they were read. `read` is the result the lists were made
    from: whose each failure of the run is goes beside them, in their order,
    decided there too."""
    shown = project_tests.shown_failure
    for key in _SHOWN_LISTS:
        if isinstance(out.get(key), list):
            out[key] = [shown(f) for f in out[key]]
    for side in ("after", "baseline"):
        part = out.get(side)
        if isinstance(part, dict) and isinstance(part.get("failed"), list):
            part["failed"] = [shown(f) for f in part["failed"]]
    if read is not None and isinstance(out.get("after"), dict):
        out["after"]["whose"] = project_tests.whose_failures(dict(read))
    return out


def run_verifier(kind: str, workspace: str, *, checkpoint_sha: Optional[str] = None,
                 changed: Optional[Iterable[str]] = None, override: Optional[str] = None,
                 timeout_s: Optional[float] = None) -> Dict[str, Any]:
    """Run `kind` ("tests" | "lint" | "build" | "typecheck") after the change
    and — when `checkpoint_sha` names a pre-change tree — again before it, so
    a caller can tell a failure the patch INTRODUCED from one that predates
    it (QA-20). One uniform shape for all four kinds::

        {"kind", "ran", "ok", "inconclusive", "command", "summary",
         "baseline": {"ran", "ok", "failed": [...], "summary"} | None,
         "after":    {"ran", "ok", "failed": [...], "summary"},
         "new_failures": [...], "fixed": [...], "preexisting": [...]}

    Every failure leaves the way `project_tests` shows it: the test's name
    without the values it was run with. The lists are made first, from the
    failures as they were read, and `after["whose"]` says for each failure of
    the run, in order, whose it is ("earlier", "change", "unknown" or
    "declared"), so nobody has to look one up in another list. A failure
    matched with nothing from the earlier state is in `unattributed` and
    stays in `new_failures`: it is a failure, and nobody's as far as is known.

    For "tests" this is `src.project_tests` end to end — detection, the
    scoped pytest run, `compare_with_baseline` — reshaped into the above; the
    itemised failure identity (`test_file::test_name`) it already gets right
    is unchanged, and so is the constraint it inherits: the baseline diff
    only runs when `changed` names files pytest can scope to (see that
    function's docstring). For lint/build/typecheck there is usually no
    itemised failure list to diff (parsing every linter's own output format
    is out of scope here) — the baseline diff falls back to ONE synthetic id
    for the whole command, which still correctly tells "this command was
    already red at the checkpoint" from "this command just went red": the
    exact distinction QA-20 asks for, at a coarser grain.

    Never raises: an unknown `kind` or a command that cannot be detected
    comes back `ran=False, inconclusive=True` with the reason in `summary` —
    "could not verify", never a silent pass.
    """
    changed = list(changed or [])
    out: Dict[str, Any] = {
        "kind": kind, "ran": False, "ok": None, "inconclusive": True,
        "command": "", "summary": "", "baseline": None, "after": None,
        "new_failures": [], "fixed": [], "preexisting": [],
    }
    try:
        spec = project_tests.detect_command(kind, workspace, override)
    except ValueError as e:
        out["summary"] = str(e)
        return out
    if spec is None:
        out["summary"] = f"no {kind} command detected for this project"
        return out

    if kind == "tests":
        after = project_tests.run_tests(workspace, spec, changed=changed, scope="related", timeout_s=timeout_s)
    else:
        after = project_tests.run_tests(workspace, spec, timeout_s=timeout_s)
    out.update(ran=bool(after.get("ran")), ok=after.get("ok"),
               inconclusive=bool(after.get("inconclusive")),
               command=after.get("command") or "", summary=after.get("summary") or "")
    out["after"] = {"ran": after.get("ran"), "ok": after.get("ok"),
                    "failed": list(after.get("failures") or []), "summary": after.get("summary")}

    if not checkpoint_sha or not after.get("ran"):
        # No baseline possible: every after-failure stays unclassified rather
        # than being silently called "new" with nothing to compare it to.
        out["new_failures"] = list(after.get("failures") or [])
        out["attribution"] = "unknown"
        out["not_compared"] = ("the check did not run now" if not after.get("ran")
                               else "no checkpoint of the earlier state")
        return _as_shown(out, {"failures": after.get("failures"), "attribution": "unknown"})

    if kind == "tests":
        compared = project_tests.compare_with_baseline(workspace, checkpoint_sha, spec, dict(after), changed=changed)
        base = compared.get("baseline") or {}
        out["baseline"] = {"ran": base.get("ran"), "ok": base.get("ok"),
                           "failed": list(base.get("failures") or []), "summary": base.get("summary")}
        out["new_failures"] = list(compared.get("new_failures") or [])
        out["preexisting"] = list(compared.get("pre_existing") or [])
        out["fixed"] = list(compared.get("fixed") or [])
        # Whether the earlier state was actually compared: when it was not,
        # "new_failures" holds failures nobody attributed, not regressions.
        out["attribution"] = compared.get("attribution") or "unknown"
        if compared.get("not_compared"):
            out["not_compared"] = compared.get("not_compared")
        if compared.get("unconfirmed"):
            # failed before, not seen failing now, and not seen passing either
            out["unconfirmed"] = list(compared.get("unconfirmed") or [])
        if compared.get("unattributed"):
            # failing now and matched with nothing from the earlier state: still
            # failures (they stay in "new_failures"), and nobody's as far as is known
            out["unattributed"] = list(compared.get("unattributed") or [])
        return _as_shown(out, compared)

    baseline = _run_baseline_tree(workspace, checkpoint_sha, spec, timeout_s=timeout_s)
    if baseline is None:
        out["new_failures"] = list(after.get("failures") or [])
        return _as_shown(out, {"failures": after.get("failures"), "attribution": "unknown"})
    out["baseline"] = {"ran": baseline.get("ran"), "ok": baseline.get("ok"),
                       "failed": list(baseline.get("failures") or []), "summary": baseline.get("summary")}
    _as_shown(out)      # before the lists below: they hold the check's own label, not failures read from a run
    failed_before = bool(baseline.get("ran")) and baseline.get("ok") is False and not baseline.get("inconclusive")
    failed_after = bool(after.get("ran")) and after.get("ok") is False and not after.get("inconclusive")
    marker = f"{kind}: {spec.get('label') or spec.get('command') or kind}"
    if failed_after and failed_before:
        out["preexisting"] = [marker]
    elif failed_after and not failed_before:
        out["new_failures"] = [marker]
    elif failed_before and after.get("ran") and after.get("ok") is True and not after.get("inconclusive"):
        # Fixed is a check that failed before and is seen to succeed now; one
        # that did not run or could not conclude has shown nothing.
        out["fixed"] = [marker]
    return out


def _run_baseline_tree(workspace: str, checkpoint_sha: str, spec: Dict[str, Any], *,
                       timeout_s: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Export the checkpoint tree and run `spec` there. None when the export
    itself fails (no git, unknown sha, …) — the caller then leaves every
    after-failure unclassified instead of guessing what the checkpoint held."""
    import shutil as _shutil
    import tempfile
    try:
        from src import workspace_checkpoints as wc
    except Exception:  # pragma: no cover - defensive, matches project_tests style
        return None
    tmp = tempfile.mkdtemp(prefix="odysseus-verifier-")
    try:
        if not wc.export_tree(workspace, checkpoint_sha, tmp):
            return None
        return project_tests.run_tests(tmp, dict(spec), timeout_s=timeout_s)
    finally:
        _shutil.rmtree(tmp, ignore_errors=True)


# ─────────────────────────────────────────────────────────────────────────
# VER-04 — material proof, not just a green exit code
# ─────────────────────────────────────────────────────────────────────────

def _as_list(criteria: Any) -> List[Any]:
    if criteria is None:
        return []
    if isinstance(criteria, Mapping):
        return list(criteria.values())
    if isinstance(criteria, (str, bytes)):
        return []
    try:
        return list(criteria)
    except TypeError:
        return []


def _criterion_evidence_refs(criterion: Any) -> List[str]:
    if isinstance(criterion, AcceptanceCriterion):
        return list(criterion.evidence_refs)
    if isinstance(criterion, Mapping):
        return [str(r) for r in (criterion.get("evidence_refs") or []) if r]
    return [str(r) for r in (getattr(criterion, "evidence_refs", None) or []) if r]


def material_proof(task: Any) -> Dict[str, Any]:
    """VER-04: does a "done" task have MATERIAL evidence behind it, per
    criterion — not just a verification that ran and passed.

    `task` is a mapping (or an object with matching attributes) carrying:
      - `acceptance_criteria`: an iterable of `AcceptanceCriterion` or
        `{"id", "evidence_refs": [...]}` mappings;
      - `evidence`: the ChangeSet-shaped mapping `src.prove` reads (added /
        modified / deleted / checkpoint / source) — what a checkpoint diff
        (or the harness's mtime snapshot) actually saw change on disk;
      - `verification` (optional): an output_oracle-checked verifier result
        — typically what `run_verifier`/`project_tests.run_tests` returned,
        so a bare exit 0 has already been downgraded to
        `output_oracle.EXIT_OUTPUT_MISMATCH` wherever it lied about the
        declared output before this ever sees it.

    A criterion counts as materially proved only when it names at least one
    `evidence_refs` path AND `src.prove.prove` reconciles that path against
    the observed changes as `"proved"`. This is deliberately the QA-19
    answer at the single-criterion level: tests green with NO evidence_ref
    recorded for a criterion is exactly a criterion with empty
    `evidence_refs` — the tests passing never proves it by itself, so it
    lands in `missing` and `ok` is False (the caller keeps the task
    `partial`, never `succeeded`).

    Returns `{"ok": bool, "missing": [criterion_id, ...],
    "proofs": {criterion_id: <src.prove.prove() packet>}}`. Never raises:
    `src.prove.prove` is itself total, and a criterion this function cannot
    read evidence for is simply `missing`, not a crash.
    """
    if isinstance(task, Mapping):
        criteria = _as_list(task.get("acceptance_criteria"))
        evidence = task.get("evidence")
        verification = task.get("verification")
    else:
        criteria = _as_list(getattr(task, "acceptance_criteria", None))
        evidence = getattr(task, "evidence", None)
        verification = getattr(task, "verification", None)

    missing: List[str] = []
    proofs: Dict[str, Any] = {}
    for c in criteria:
        cid = _criterion_id(c)
        refs = _criterion_evidence_refs(c)
        if not refs:
            missing.append(cid)
            continue
        proof = _prove_mod.prove(evidence, verification, {"paths": refs})
        proofs[cid] = proof
        if proof.get("verdict") != "proved":
            missing.append(cid)
    return {"ok": bool(criteria) and not missing, "missing": missing, "proofs": proofs}


# ─────────────────────────────────────────────────────────────────────────
# VER-05 — provenance a citation must earn, not just wear
# ─────────────────────────────────────────────────────────────────────────

def verify_citation(sentence: Any, source_text: Any, *, judge: Any = None) -> str:
    """Léxico + solapamiento, sin modelo por defecto (an injected `judge` is
    passed straight through to `claim_verify.verify` for the rare caller
    that also wants its layer 5). Returns one of "supported" | "weak" |
    "unsupported".

    Built directly on `claim_verify.verify`'s five-layer ladder, read as
    three words instead of a bool + layer number:

      - **"supported"**    — `verify()["supported"]` is True (layers 1-3, or
        a judge that said yes at layer 5).
      - **"unsupported"**  — an EXPLICIT contradiction: layer 4 (the source
        is missing a figure or name the sentence states) or a judge that
        said no at layer 5. This is QA-21's case: an accessible source that
        simply does not contain the cited figure is "unsupported", never a
        stamp of a verified report.
      - **"weak"**         — nothing settled it either way (`layer` is
        `None`): the claim is plausible but no deterministic layer, and no
        judge, could confirm or refute it. "weak" is this function's word
        for exactly the case `claim_verify`'s own docstring warns against
        rounding up to "supported".

    `src.research_citations` keeps its own, more permissive
    `VERDICT_SUPPORTED/REFUTED/UNCHECKED` mapping for the citation-legend UX
    (a sentence with no figures at all reads as "sin comprobar", not
    "weak") — this function does not replace it, it is the plain
    three-tier primitive VER-05 asks for, usable directly on a
    `(sentence, source_text)` pair without a report or a source registry.
    """
    result = _verify_claim(sentence, source_text, judge=judge)
    if result.get("supported"):
        return "supported"
    if result.get("layer") in (4, 5):
        return "unsupported"
    return "weak"
