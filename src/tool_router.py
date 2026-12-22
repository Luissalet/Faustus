"""Which tools a request needs, told in milliseconds and without a language model.

A small encoder trained on requests in Spanish and English places a request
next to the tools that serve it. It reads what a tool says about itself, so a
tool that appeared a minute ago is ranked like the rest: nothing here is a
list of known tools. Four more signals vote with it, all of them cheap:

* the words the request shares with a tool's name and description,
* the app the request is about, and the one the person has in front,
* what this chat used a moment ago,
* which tools served the most similar requests of the past
  (:mod:`src.tool_router_memory`).

`router.json`, next to the model, says how much each one counts; it was fitted
on requests the encoder had not seen. The same file holds the two readings
that go with the ranking: whether the message only wants conversation, and how
likely it is that the right tool is among the first ones.

The model does not come with the program. It is four files in
`DATA_DIR/tool_router` (`model.onnx`, `tokenizer.json`, `encoder.json` and
`router.json`), put there by `tool_router_use`. Without them, tool search works
by words and with the general embedder, as it did before this module existed,
and it answers too whenever the model cannot.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
from collections import Counter, OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np

logger = logging.getLogger(__name__)

FILES = ("model.onnx", "tokenizer.json", "encoder.json", "router.json")
LESSONS = "lessons.jsonl.gz"               # the written requests a model learned from, when it comes with them
TOOLS = "tools.json"                       # every tool as the model reads it, for whoever trains the next one
MODEL_PREFIX = "tool-router:"

#: From here on a message is taken as conversation, the first tools as enough, or the ranking as a guess.
TALK_ONLY, CLEAR, DOUBT = 0.9, 0.85, 0.45
FEW = 5
#: A message this short may lean on the one before it ("y el de la luz").
SHORT = 5

#: The signals, in the order `router.json` weighs them.
SIGNALS = ("meaning", "words", "name", "app_best", "app_mean", "topic", "open_app", "recent_app",
           "recent_tool", "past", "named_app", "own")


# -- texts --------------------------------------------------------------------

def spoken_name(name: str) -> str:
    """`deck_from_markdown` -> "deck from markdown"."""
    bare = name.split("__", 2)[-1] if name.startswith("mcp__") else name
    return " ".join(re.sub(r"[_\-.]+", " ", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", bare)).split()).lower()


def tool_text(name: str, description: str, app: str = "", params: Sequence[str] = (), examples: Sequence[str] = ()) -> str:
    """What the encoder reads of a tool."""
    said = " ".join(re.sub(r"^\[MCP:[^\]]*\]\s*", "", str(description or "")).split())[:520]
    text = f"{app or 'Faustus'} · {spoken_name(name)} · {said}"
    if examples:
        text += " · " + " | ".join(list(examples)[:6])
    if params:
        text += " · " + ", ".join(list(params)[:12])
    return text


@dataclass(frozen=True)
class Request:
    """A request and what is known around it."""

    text: str
    before: Tuple[str, ...] = ()          # what the person said just before, latest last
    app: str = ""                         # name of the app in front
    item: str = ""                        # what is open or selected there
    recent: Tuple[str, ...] = ()          # tools this chat used lately

    def for_encoder(self) -> str:
        said = str(self.text or "").strip()[:700]
        before = [b.strip()[:200] for b in self.before[-1:] if b and b.strip()]
        if before:
            said += "\n< " + before[0]
        if self.app or self.item:
            said += "\n@ " + " · ".join(x for x in (self.app, self.item[:120]) if x)
        return said


@dataclass(frozen=True)
class Around:
    """What is known of the moment a request arrives in."""

    owner: str = ""
    said: str = ""                        # the message itself: a search for anything else gets only the app and the tools
    before: Tuple[str, ...] = ()          # earlier messages of the person, latest last
    app: str = ""                         # app in front: its name or its preset id
    item: str = ""
    recent: Tuple[str, ...] = ()          # tools of the last turns


_around: ContextVar[Around] = ContextVar("tool_router_around", default=Around())


def set_around(**known: Any) -> None:
    """Tell the searches of this task what surrounds the request (the turn calls it once)."""
    _around.set(Around(**known))


def around() -> Around:
    return _around.get()


def _plain(content: Any) -> str:
    if isinstance(content, list):
        content = " ".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return str(content or "").strip()


def moment(messages: Iterable[Mapping[str, Any]], said: str, owner: str = "", session_id: str = "") -> Dict[str, Any]:
    """What surrounds a turn, out of its messages and of the app that opened the chat: the arguments of :func:`set_around`."""
    before: List[str] = []
    recent: List[str] = []
    asked = answers = 0
    for message in reversed(list(messages or [])):
        if not isinstance(message, Mapping):
            continue
        meta = message.get("metadata") if isinstance(message.get("metadata"), Mapping) else {}
        if message.get("role") == "user" and meta.get("trusted") is not False:
            text = _plain(message.get("content"))
            asked += bool(text)
            if text and asked > 1:                             # the first one is this very message
                before.append(text[:400])
        elif message.get("role") == "assistant":
            answers += 1
            for event in (meta.get("tool_events") or []) if answers <= 3 else []:
                name = str(event.get("tool") or "") if isinstance(event, Mapping) else ""
                if name and name not in recent:
                    recent.append(name)
        if len(before) >= 2 and answers >= 3:
            break
    app = item = ""
    if session_id:
        try:
            from services.hoard_copilot import get_store
            row = get_store().get(session_id, owner) or {}
            context = row.get("context") or {}
            app = str((row.get("origin") or {}).get("app_id") or "")
            for thing in [context.get("selection"), *(context.get("active_objects") or [])]:
                if isinstance(thing, Mapping):
                    title = next((str(thing[k]) for k in ("title", "label", "name") if thing.get(k)), "")
                    if title:
                        kind = str(thing.get("kind") or thing.get("type") or "")
                        item = f"{kind}: {title}" if kind else title
                        break
        except Exception:  # noqa: BLE001 - a chat that no app opened
            logger.debug("no app context for this chat", exc_info=True)
    return {"owner": owner or "", "said": str(said or ""), "before": tuple(reversed(before)), "app": app, "item": item[:160], "recent": tuple(recent[:12])}


@dataclass
class Route:
    tools: List[Tuple[str, float]] = field(default_factory=list)
    app: str = ""
    talk: float = 0.0                     # 1 = only conversation
    sure: float = 0.0                     # how likely the right tool is among the first ones
    ms: float = 0.0
    model: str = ""

    def names(self) -> List[str]:
        return [name for name, _ in self.tools]

    def offer(self, k: int = 8) -> List[str]:
        """The tools to put in front of the model: none for plain conversation, few when the answer is clear and more when it is not."""
        if self.talk >= TALK_ONLY and self.sure < CLEAR:
            return []
        count = min(k, FEW) if self.sure >= CLEAR else k if self.sure >= DOUBT else k + k // 2
        return self.names()[:count]


# -- the encoder --------------------------------------------------------------

class Encoder:
    """The ONNX encoder. Has the surface an embedding lane asks of its client."""

    url = "local://tool-router"

    def __init__(self, folder: os.PathLike, threads: Optional[int] = None):
        self.folder = Path(folder)
        self.info: Dict[str, Any] = json.loads((self.folder / "encoder.json").read_text(encoding="utf-8"))
        self.model = MODEL_PREFIX + str(self.info.get("id") or self.folder.name)
        self._threads = threads or max(1, min(4, (os.cpu_count() or 4) // 2))
        self._lock = threading.Lock()
        self._session = self._tokenizer = None
        # The last few texts: a turn asks for the same words when it ranks the
        # tools and when it looks for the apps they are about.
        self._recent: "OrderedDict[str, np.ndarray]" = OrderedDict()

    def _ready(self):
        with self._lock:
            if self._session is None:
                import onnxruntime as ort
                from tokenizers import Tokenizer
                options = ort.SessionOptions()
                options.intra_op_num_threads = self._threads
                options.inter_op_num_threads = 1
                options.log_severity_level = 3
                # A thread that spins between two requests eats a whole core of a machine that is doing something else.
                options.add_session_config_entry("session.intra_op.allow_spinning", "0")
                tokenizer = Tokenizer.from_file(str(self.folder / "tokenizer.json"))
                tokenizer.enable_truncation(max_length=int(self.info.get("max_tokens") or 192))
                tokenizer.no_padding()
                self._session = ort.InferenceSession(str(self.folder / "model.onnx"), options, providers=["CPUExecutionProvider"])
                self._tokenizer = tokenizer
        return self._session, self._tokenizer

    def get_sentence_embedding_dimension(self) -> int:
        return int(self.info["dims"])

    def encode(self, texts: Sequence[str], normalize_embeddings: bool = True, batch: int = 32) -> np.ndarray:
        texts = [str(t) for t in texts]
        if not texts:
            return np.zeros((0, self.get_sentence_embedding_dimension()), dtype=np.float32)
        if not normalize_embeddings or len(texts) > 8:
            return self._encode(texts, normalize_embeddings, batch)
        with self._lock:
            known = {t: self._recent[t] for t in texts if t in self._recent}
        missing = [t for t in dict.fromkeys(texts) if t not in known]
        if missing:
            known.update(zip(missing, self._encode(missing, True, batch)))
        with self._lock:
            for t in texts:
                self._recent[t] = known[t]
                self._recent.move_to_end(t)
            while len(self._recent) > 64:
                self._recent.popitem(last=False)
        return np.vstack([known[t] for t in texts])

    def _encode(self, texts: List[str], normalize_embeddings: bool, batch: int) -> np.ndarray:
        session, tokenizer = self._ready()
        coded = [e.ids for e in tokenizer.encode_batch(texts)]
        order = sorted(range(len(texts)), key=lambda i: len(coded[i]))
        out = np.zeros((len(texts), self.get_sentence_embedding_dimension()), dtype=np.float32)
        pad = int(self.info.get("pad_id") or 0)
        for start in range(0, len(order), batch):
            rows = order[start:start + batch]
            width = max(1, max(len(coded[i]) for i in rows))
            ids = np.full((len(rows), width), pad, dtype=np.int64)
            mask = np.zeros((len(rows), width), dtype=np.int64)
            for r, i in enumerate(rows):
                ids[r, :len(coded[i])] = coded[i]
                mask[r, :len(coded[i])] = 1
            got = session.run(None, {"input_ids": ids, "attention_mask": mask})[0]
            out[rows] = np.asarray(got, dtype=np.float32)[:, :out.shape[1]]
        if normalize_embeddings:
            out /= np.maximum(np.linalg.norm(out, axis=1, keepdims=True), 1e-9)
        return out


# -- the words ----------------------------------------------------------------

_STOP = frozenset("""a al algo ante aqui asi con cual cuando de del desde donde e el ella ellos en es esa ese eso esta este esto ha hay
he la las le les lo los mas me mi mis muy no nos o para pero por porque puede puedes que quiero se si sin sobre son su sus te
tengo ti tu tus un una uno unos y ya yo the a an and are as at be by can do for from has have how i if in into is it its me my of on
or please that the them this to was we what when where which with you your""".split())
_WORD = re.compile(r"[a-z0-9]+")


def words(text: str) -> List[str]:
    """Words of a text without accents, stop words nor the endings of plurals and verbs."""
    folded = "".join(c for c in unicodedata.normalize("NFKD", str(text or "").lower()) if not unicodedata.combining(c))
    return [w[:6] if len(w) > 6 and w.isalpha() else w for w in _WORD.findall(folded) if w not in _STOP and (len(w) > 1 or w.isdigit())]


class Words:
    """BM25 over the tools kept as postings: a search reads only the words asked."""

    def __init__(self, names: Sequence[str], texts: Sequence[str]):
        self.n = len(names)
        postings: Dict[str, List[Tuple[int, int]]] = {}
        titles: Dict[str, List[int]] = {}
        lengths = np.zeros(self.n, dtype=np.float32)
        self._title_size = np.ones(self.n, dtype=np.float32)
        for i, (name, text) in enumerate(zip(names, texts)):
            counts = Counter(words(text))
            lengths[i] = sum(counts.values())
            for word, count in counts.items():
                postings.setdefault(word, []).append((i, count))
            title = set(words(spoken_name(name)))
            self._title_size[i] = max(1, len(title))
            for word in title:
                titles.setdefault(word, []).append(i)
        mean = float(lengths.mean()) if self.n else 1.0
        self._idf: Dict[str, float] = {}
        self._postings: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
        for word, rows in postings.items():
            at = np.fromiter((i for i, _ in rows), dtype=np.int32, count=len(rows))
            tf = np.fromiter((c for _, c in rows), dtype=np.float32, count=len(rows))
            self._idf[word] = math.log(1 + (self.n - len(rows) + 0.5) / (len(rows) + 0.5))
            self._postings[word] = (at, tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * lengths[at] / max(mean, 1.0))))
        self._titles = {word: np.asarray(rows, dtype=np.int32) for word, rows in titles.items()}

    def scores(self, text: str) -> Tuple[np.ndarray, np.ndarray]:
        """`(words, name)`: how much of the request each tool's text and name cover, 0 to 1."""
        body, title = np.zeros(self.n, dtype=np.float32), np.zeros(self.n, dtype=np.float32)
        asked = [w for w in dict.fromkeys(words(text)) if w in self._idf]
        total = sum(self._idf[w] for w in asked)
        for word in asked:
            at, weight = self._postings[word]
            body[at] += self._idf[word] * weight
            if word in self._titles:
                title[self._titles[word]] += 1.0
        return body / max(2.2 * total, 6.0), title / (self._title_size + 1.0)


# -- the ranking --------------------------------------------------------------

@dataclass
class Tool:
    id: str
    app: str = ""                          # name of the app that offers it, "" = Faustus
    server: str = ""                       # connector id
    text: str = ""


class Catalogue:
    """The tools on offer, ready to be compared with a request."""

    def __init__(self, tools: Sequence[Tool], vectors: np.ndarray, topics: Optional[Mapping[str, np.ndarray]] = None):
        self.tools = list(tools)
        self.ids = [t.id for t in self.tools]
        self.at = {name: i for i, name in enumerate(self.ids)}
        self.vectors = np.asarray(vectors, dtype=np.float32)
        self.words = Words(self.ids, [t.text for t in self.tools])
        self.apps = list(dict.fromkeys(t.app for t in self.tools))
        self._app_at = {app: i for i, app in enumerate(self.apps)}
        self.app_of = np.fromiter((self._app_at[t.app] for t in self.tools), dtype=np.int32, count=len(self.tools))
        order = np.argsort(self.app_of, kind="stable")
        self._order, self._starts = order, np.searchsorted(self.app_of[order], np.arange(len(self.apps)))
        self.own = np.fromiter((0.0 if t.server else 1.0 for t in self.tools), dtype=np.float32, count=len(self.tools))
        self._labels = [frozenset(words(a)) - _GENERIC for a in self.apps]
        self.topic_app: Optional[np.ndarray] = None
        self.topic_vectors: Optional[np.ndarray] = None
        rows, owners = [], []
        for app, vecs in (topics or {}).items():
            if app in self._app_at and len(vecs):
                rows.append(np.asarray(vecs, dtype=np.float32))
                owners += [self._app_at[app]] * len(vecs)
        if rows:
            self.topic_vectors, self.topic_app = np.vstack(rows), np.asarray(owners, dtype=np.int32)

    def signals(self, vector: np.ndarray, request: Request, past: Optional[Mapping[str, float]] = None) -> np.ndarray:
        """One row per tool, one column per signal (:data:`SIGNALS`)."""
        n = len(self.tools)
        out = np.zeros((n, len(SIGNALS)), dtype=np.float32)
        near = self.vectors @ vector
        out[:, 0] = near
        out[:, 1], out[:, 2] = self.words.scores(request.text)
        best = np.full(len(self.apps), -1.0, dtype=np.float32)
        np.maximum.at(best, self.app_of, near)
        mean = np.zeros(len(self.apps), dtype=np.float32)
        ranked = near[self._order]
        for a, start in enumerate(self._starts):
            stop = self._starts[a + 1] if a + 1 < len(self._starts) else n
            part = ranked[start:stop]
            mean[a] = np.sort(part)[-4:].mean() if len(part) else 0.0
        out[:, 3], out[:, 4] = best[self.app_of], mean[self.app_of]
        if self.topic_vectors is not None:
            topic = np.zeros(len(self.apps), dtype=np.float32)
            np.maximum.at(topic, self.topic_app, self.topic_vectors @ vector)
            out[:, 5] = topic[self.app_of]
        if request.app:
            here = self._app_at.get(request.app)
            if here is not None:
                out[:, 6] = self.app_of == here
        for name in request.recent:
            i = self.at.get(name)
            if i is not None:
                out[i, 8] = 1.0
                if self.tools[i].server:
                    out[:, 7] = np.maximum(out[:, 7], self.app_of == self.app_of[i])
        for name, vote in (past or {}).items():
            i = self.at.get(name)
            if i is not None:
                out[i, 9] = vote
        said = set(words(request.text))
        for a, label in enumerate(self._labels):
            if label and self.apps[a] and label <= said:
                out[:, 10] = np.maximum(out[:, 10], self.app_of == a)
        out[:, 11] = self.own
        return out


_GENERIC = frozenset(words("hoard built-in local server app the hoard's sessions tools studio"))
_CLAUSE = re.compile(r"\s*(?:;|\n|\.\s+|,?\s+(?:y (?:luego|después|despues|además|ademas|también|tambien)|and (?:then|also)|luego|después|despues|y|and|then)\s+)", re.I)


def clauses(text: str) -> List[str]:
    """The separate things a message asks for, when it reads as more than one."""
    parts = [p.strip(" ,.;") for p in _CLAUSE.split(str(text or "")[:600])]
    parts = [p for p in parts if len(words(p)) >= 2]
    return parts[:4] if len(parts) > 1 else []


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, x))))


class Router:
    def __init__(self, folder: os.PathLike, threads: Optional[int] = None):
        self.folder = Path(folder)
        self.encoder = Encoder(self.folder, threads)
        said = json.loads((self.folder / "router.json").read_text(encoding="utf-8"))
        self.settings: Dict[str, Any] = said
        weights = said.get("weights") or {}
        self.weights = np.asarray([float(weights.get(name, 0.0)) for name in SIGNALS], dtype=np.float32)
        self._talk = said.get("talk") or {}
        self._sure = said.get("sure") or {}
        self._talk_vector: Optional[np.ndarray] = None

    @property
    def model(self) -> str:
        return self.encoder.model

    def score(self, catalogue: Catalogue, request: Request, vector: np.ndarray,
              past: Optional[Mapping[str, float]] = None) -> np.ndarray:
        return catalogue.signals(vector, request, past) @ self.weights

    def talk(self, vector: np.ndarray, near: float) -> float:
        """How much the message only wants conversation, 0 to 1."""
        weights = self._talk.get("vector")
        if not weights:
            return 0.0
        if self._talk_vector is None:
            text = str(self._talk.get("text") or "")
            self._talk_vector = self.encoder.encode([text])[0] if text else np.zeros_like(vector)
        return _sigmoid(float(np.dot(np.asarray(weights, dtype=np.float32), vector)) + float(self._talk.get("near", 0.0)) * near
                        + float(self._talk.get("text_near", 0.0)) * float(self._talk_vector @ vector) + float(self._talk.get("bias", 0.0)))

    def route(self, catalogue: Catalogue, request: Request, k: int = 8, *, past: Optional[Mapping[str, float]] = None,
              allowed: Optional[Callable[[str], bool]] = None, recall: Optional[Callable[[np.ndarray], Mapping[str, float]]] = None) -> Route:
        started = time.perf_counter()
        parts = clauses(request.text) if len(catalogue.tools) else []
        said, alone = request.for_encoder(), str(request.text or "").strip()[:700]
        # Past requests were kept as they were said, without what surrounded them.
        apart = [alone] if recall is not None and alone != said else []
        vectors = self.encoder.encode([said] + apart + parts)
        if recall is not None:
            past = recall(vectors[len(apart)])
        if apart:
            vectors = np.delete(vectors, 1, axis=0)
        if not catalogue.tools or k <= 0:
            return Route(model=self.model, ms=1000 * (time.perf_counter() - started))
        total = self.score(catalogue, request, vectors[0], past)
        order = self._first(catalogue, total, max(k, 10), allowed)
        lists = [order]
        for part, vector in zip(parts, vectors[1:]):
            each = self.score(catalogue, Request(part, app=request.app, recent=request.recent), vector)
            lists.append(self._first(catalogue, each, max(k, 10), allowed))
        picked = self._merge(lists, total, k)
        near = float((catalogue.vectors @ vectors[0]).max())
        top = np.sort(total)[::-1][:8]
        margin = float(top[0] - top[min(4, len(top) - 1)])
        talk = self.talk(vectors[0], near)
        sure = _sigmoid(sum(float(self._sure.get(name, 0.0)) * value for name, value in
                            (("near", near), ("top", float(top[0])), ("margin", margin), ("talk", talk), ("bias", 1.0)))) if self._sure else 0.0
        apps = Counter()
        for place, i in enumerate(order[:5]):
            apps[catalogue.tools[i].app] += 1.0 / (1 + place)
        return Route(tools=[(catalogue.ids[i], round(float(total[i]), 4)) for i in picked], app=apps.most_common(1)[0][0] if apps else "",
                     talk=round(talk, 4), sure=round(sure, 4), ms=round(1000 * (time.perf_counter() - started), 2), model=self.model)

    @staticmethod
    def _first(catalogue: Catalogue, total: np.ndarray, count: int, allowed: Optional[Callable[[str], bool]]) -> List[int]:
        wide = min(len(total), count if allowed is None else max(4 * count, 64))
        while True:
            top = np.argpartition(-total, wide - 1)[:wide] if wide < len(total) else np.arange(len(total))
            top = top[np.argsort(-total[top], kind="stable")]
            rows = [int(i) for i in top if allowed is None or allowed(catalogue.ids[int(i)])]
            if len(rows) >= count or wide >= len(total):
                return rows[:count]
            wide = min(len(total), wide * 4)

    @staticmethod
    def _merge(lists: List[List[int]], total: np.ndarray, k: int) -> List[int]:
        """The first list with the best of each part of the message put near the top."""
        if len(lists) == 1:
            return lists[0][:k]
        out: List[int] = []
        for place in range(max(len(rows) for rows in lists)):
            for rows in lists:
                if place < len(rows) and rows[place] not in out:
                    out.append(rows[place])
            if len(out) >= k:
                break
        return out[:k]


def route(router: Router, catalogue: Catalogue, text: str, k: int = 8, *, allowed: Optional[Callable[[str], bool]] = None,
          here: Optional[Around] = None) -> Route:
    """The router with everything it may know: the moment, and what solved similar requests."""
    here = here or around()
    own = not here.said or str(text or "").startswith(here.said)    # the message, or a search the model writes
    if own and here.said:
        text = here.said
    before = here.before if own and len(words(text)) <= SHORT else ()
    item = here.item if own else ""
    recall = None
    try:
        from src import tool_router_memory
        memory = tool_router_memory.get(router)
        if memory is not None:
            memory.refresh_soon()
            recall = lambda vector: memory.votes(vector, here.owner)  # noqa: E731
    except Exception:  # noqa: BLE001 - one signal less
        logger.debug("tool router memory unavailable", exc_info=True)
    return router.route(catalogue, Request(text, before, here.app, item, here.recent), k, allowed=allowed, recall=recall)


_heard: Dict[Tuple[str, str], np.ndarray] = {}


def alike(text: str, phrases: Sequence[str]) -> Optional[np.ndarray]:
    """How close a request is to each phrase in meaning, -1 to 1; None without a router."""
    router = get()
    if router is None or not phrases:
        return None
    missing = [p for p in dict.fromkeys(phrases) if (router.model, p) not in _heard]
    if len(_heard) > 5000:
        _heard.clear()
        missing = list(dict.fromkeys(phrases))
    if missing:
        for phrase, vector in zip(missing, router.encoder.encode(missing)):
            _heard[(router.model, phrase)] = vector
    return np.vstack([_heard[(router.model, p)] for p in phrases]) @ router.encoder.encode([str(text or "").strip()[:700]])[0]


# -- which model is in use ----------------------------------------------------

_lock = threading.Lock()
_router: Optional[Router] = None
_looked = 0.0
_stamp: Tuple = ()


def home() -> Path:
    from src.constants import DATA_DIR
    return Path(DATA_DIR) / "tool_router"


def folder() -> Optional[Path]:
    """The folder of the model, when its four files are there."""
    place = home()
    return place if all((place / name).is_file() for name in FILES) else None


def write_tools(tools: Iterable[Tool]) -> bool:
    """Leave the tools beside the model, as it reads them, for the training of the next one (docs/api/tool_router.md). Written only when they
    changed; True when it did."""
    text = json.dumps([{"id": t.id, "app": t.app, "text": t.text} for t in tools], ensure_ascii=False)
    path = home() / TOOLS
    try:
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            return False
        from core.atomic_io import atomic_write_text
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(str(path), text)
        return True
    except OSError as e:
        logger.debug("tools not written for the next training: %s", e)
        return False


def enabled() -> bool:
    try:
        from src.settings import get_setting
        return bool(get_setting("agent_tool_router", True))
    except Exception:  # noqa: BLE001
        return True


def get() -> Optional[Router]:
    """The router in use, or None. Looks again for a new model at most once a minute."""
    global _router, _looked, _stamp
    if not enabled():
        return None
    now = time.monotonic()
    if _looked and now - _looked < 60.0:
        return _router
    with _lock:
        if _looked and now - _looked < 60.0:
            return _router
        _looked = now
        place = folder()
        stamp = (str(place), (place / "router.json").stat().st_mtime_ns) if place else ()
        if stamp == _stamp and (_router is not None or place is None):
            return _router
        try:
            _router, _stamp = (Router(place) if place else None), stamp
            if place:
                logger.info("tool router: %s from %s", _router.model, place)
        except Exception as e:  # noqa: BLE001 - search goes on as it was without it
            logger.warning("tool router not loaded from %s: %s", place, e)
            _router, _stamp = None, stamp
        return _router


def reset() -> None:
    """Look for the model again at the next request (a new one was put in place, or a test)."""
    global _router, _looked, _stamp
    with _lock:
        _router, _looked, _stamp = None, 0.0, ()
