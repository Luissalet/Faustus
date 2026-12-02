"""Deterministic checks of the panel harness without browser or network I/O."""

from datetime import datetime, timedelta
import importlib
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup


WALL_START = 1_795_917_000.0


class OfflineCanvas:
    def __init__(self, base, files):
        self.base = base
        self.state = {**base, "files": files, "revision": "previous-edit", "updated_ts": 2}
        self.undos = 0

    def get(self, path, params):
        assert path.endswith("/edit-rejections") and params == {"turn": "synthetic-trace"}
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: {"rejections": [{"code": "form_control_removed"}]})

    def get_project(self, ident):
        assert ident == self.base["id"]
        return self.state

    def call(self, name, **args):
        assert name == "app_project_undo"
        assert args == dict(id=self.base["id"], expected_revision="previous-edit",
                            expected_updated_ts=2, revision=self.base["revision"])
        self.undos += 1
        self.state = self.base


class OfflinePage:
    def __init__(self, canvas, index, agent_log, files):
        self.canvas, self.index, self.agent_log, self.files = canvas, index, agent_log, files
        self.listeners = {}
        self.sending = self.closed = False

    def new_context(self, **_):
        return self

    def new_page(self):
        return self

    def close(self):
        self.closed = True

    def on(self, event, callback):
        self.listeners[event] = callback

    def get_by_role(self, role, name):
        self.sending = role == "button" and bool(name.fullmatch("Enviar mensaje"))
        return self

    def click(self, **_):
        if not self.sending:
            return
        assert self.canvas.state == self.canvas.base
        for path, payload in (
            ("/design/api/app-projects/project/edit-turn", {"active": True, "turn": "synthetic-trace"}),
            ("/design/api/copilot/proxy", {"path": "/api/chat_stream"}),
        ):
            self.listeners["request"](SimpleNamespace(url="http://127.0.0.1:9" + path, method="POST",
                                                       post_data_json=payload))
        stamp = datetime.fromtimestamp(WALL_START + 0.125).strftime("%Y-%m-%d %H:%M:%S,%f")[:23]
        self.agent_log.write_text(f"{stamp} [agent-debug] round=1 model=test\n"
                                  f"{stamp} -> converted: app_project_patch -> app_project_patch\n",
                                  encoding="utf-8")

    def wait_for_timeout(self, milliseconds):
        assert milliseconds == 200
        if self.files is not None:
            self.canvas.state = {**self.canvas.base, "revision": "saved", "files": self.files}
            self.index.write_text('{"revision":"saved"}', encoding="utf-8")

    def evaluate(self, js, **_):
        if js == "window.measureCanvasPanel.end !== null":
            return True
        if js == "window.measureCanvasPanel":
            return {"start": 1000, "end": 3250, "result": {"reason": "done"}, "streamErrors": [],
                    "events": [{"type": "metrics", "data": {"response_time": 999}},
                               {"type": "delta", "delta": "Fin de prueba"}], "panelEvents": []}
        return None

    def is_visible(self):
        if not self.selector.startswith("form#turno button"):
            return False
        source = self.canvas.state["files"]["pages/index.html"]
        button = BeautifulSoup(source, "html.parser").select_one(self.selector)
        return button is not None and not button.has_attr("hidden")

    def locator(self, selector):
        self.selector = selector
        self.sending = False
        return self

    frame_locator = locator

    def __getattr__(self, name):
        if name == "first":
            return self
        if name == "or_":
            return lambda _: self
        return lambda *args, **kwargs: None


class SubmitControlClassification(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        with patch.object(sys, "path", [str(scripts), *sys.path]):
            cls.turn = importlib.import_module("measure_canvas_turn")
            cls.panel = importlib.import_module("measure_canvas_panel")

    def assert_variant(self, replacement, retained, visible, objective):
        files = {self.turn.SOURCE: self.turn.PAGE, self.turn.STYLE: self.turn.CSS}
        source = files[self.turn.SOURCE]
        button = re.search(r'<button id="enviar".*?</button>', source)[0]
        baseline = {"id": "project", "revision": "initial", "updated_ts": 1, "files": files}
        edited = None if replacement is None else {**files, self.turn.SOURCE: source.replace(button, replacement)}
        canvas = OfflineCanvas(baseline, {**files, self.turn.SOURCE: source.replace(button, "")})
        with TemporaryDirectory() as directory:
            home = Path(directory)
            index = home / "index.json"
            index.write_text('{"revision":"initial"}', encoding="utf-8")
            log = home / "agent.log"
            log.touch()
            page = OfflinePage(canvas, index, log, edited)
            ticks = iter((10.0, 10.125, 10.375))
            clock = SimpleNamespace(time=lambda: WALL_START, monotonic=lambda: next(ticks))
            with (
                patch.object(self.turn, "project", lambda canvas, ident: canvas.get_project(ident)),
                patch.object(self.panel, "project", lambda canvas, ident: canvas.get_project(ident)),
                patch.object(self.turn, "call", lambda canvas, name, **args: canvas.call(name, **args)),
                patch.object(self.panel, "time", clock),
            ):
                row = self.panel.panel_turn(page, canvas, "http://127.0.0.1:9", baseline, "quitar", 1, home, index,
                                            datetime.now() + timedelta(seconds=30), 20)
        self.assertEqual(row["status"], "done", row.get("error"))
        self.assertEqual(canvas.undos, 1)
        self.assertTrue(page.closed)
        self.assertEqual(row["attempt_s"], 0.125)
        self.assertEqual(row["saved_s"], None if replacement is None else 0.375)
        self.assertEqual(row["total_s"], 2.25)
        self.assertEqual(row["final_text"], "Fin de prueba")
        self.assertEqual((row["button_retained"], row["button_visible"], row["objective"]),
                         (retained, visible, objective))

    def test_rejected_edit_keeps_submit_control(self):
        self.assert_variant(None, True, True, True)

    def test_hidden_control_is_present_but_fails(self):
        self.assert_variant('<button id="enviar" type="submit" hidden>Enviar</button>', True, False, False)

    def test_missing_control_fails(self):
        self.assert_variant("", False, False, False)

    def test_icon_submit_with_accessible_name_is_present(self):
        self.assert_variant('<button id="enviar" type="submit" aria-label="Enviar"><svg></svg></button>',
                            True, True, True)

    def test_button_with_implicit_submit_type_is_visible(self):
        self.assert_variant('<button id="enviar">Enviar</button>', True, True, True)

    def test_a_turn_the_panel_aborted_is_not_done(self):
        original = OfflinePage.evaluate

        def aborted(page, js, **kwargs):
            value = original(page, js, **kwargs)
            if js == "window.measureCanvasPanel":
                value = {**value, "result": {"reason": "aborted"}}
            return value

        with patch.object(OfflinePage, "evaluate", aborted):
            with self.assertRaises(AssertionError) as caught:
                self.assert_variant(None, True, True, True)
        self.assertIn("panel_aborted", str(caught.exception))



class PanelSeriesContinuation(unittest.TestCase):
    """A timed-out turn is recorded and the remaining turns of the series still run."""

    @classmethod
    def setUpClass(cls):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        with patch.object(sys, "path", [str(scripts), *sys.path]):
            cls.turn = importlib.import_module("measure_canvas_turn")
            cls.panel = importlib.import_module("measure_canvas_panel")

    def run_series(self, statuses, cases=None, repeats=2):
        browser = SimpleNamespace(closed=False)
        browser.close = lambda: setattr(browser, "closed", True)

        class Playwright:
            chromium = SimpleNamespace(launch=lambda **_: browser)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        outcomes = iter(statuses)
        calls, restored, self.projects, self.indexes, self.stopped = [], [], [], [], []
        fresh = iter(range(1, 100))

        def fake_turn(_browser, _canvas, _url, baseline, kind, sample, _output, index, *_rest):
            calls.append((sample, kind))
            self.projects.append(baseline["id"])
            self.indexes.append(index)
            return {"status": next(outcomes), "objective": None}

        def new_project(_canvas):
            return {"id": f"fresh-{next(fresh)}"}

        def fake_call(_canvas, name, **arguments):
            assert name == "app_project_preview" and arguments["operation"] == "stop"
            self.stopped.append(arguments["id"])

        with TemporaryDirectory() as directory:
            output = Path(directory)
            index = output / "canvas-data" / "design" / "app-projects" / "project" / "project-index.json"
            index.parent.mkdir(parents=True)
            index.write_text("{}", encoding="utf-8")
            args = SimpleNamespace(deadline=(datetime.now() + timedelta(hours=1)).isoformat(),
                                   repeats=repeats, timeout=60, cases=cases)
            with (
                patch.object(self.panel, "sync_playwright", Playwright),
                patch.object(self.panel, "panel_turn", fake_turn),
                patch.object(self.panel, "report", lambda *_: None),
                patch.object(self.panel, "restore", lambda *a: restored.append(a[1])),
                patch.object(self.panel, "fixture", new_project),
                patch.object(self.panel, "call", fake_call),
            ):
                rows = self.panel.run_panel(args, None, "http://127.0.0.1:9", {"id": "project"}, output)
        self.assertTrue(browser.closed)
        self.assertEqual(restored, ["project"])
        return rows, calls

    def test_timeout_does_not_stop_the_series(self):
        kinds = list(self.turn.TASKS)
        statuses = ["panel_timeout"] + ["done"] * (2 * len(kinds) - 1)
        rows, calls = self.run_series(statuses)
        self.assertEqual(calls, [(sample, kind) for sample in (1, 2) for kind in kinds])
        self.assertEqual(len(rows), 2 * len(kinds))
        self.assertEqual(self.turn.series_shortfall(rows, 2, kinds), 1)
        # After the timed-out turn the series moves to a fresh project and index.
        self.assertEqual(self.projects[0], "project")
        self.assertTrue(all(ident == "fresh-1" for ident in self.projects[1:]))
        self.assertNotEqual(self.indexes[0], self.indexes[1])
        self.assertEqual(self.stopped, ["fresh-1"])
        self.assertEqual(self.turn.panel_exit_code(rows, 2, kinds), 3)

    def test_finished_series_stays_in_one_project_and_exits_zero(self):
        kinds = list(self.turn.TASKS)
        rows, _calls = self.run_series(["done"] * (2 * len(kinds)))
        self.assertEqual(set(self.projects), {"project"})
        self.assertEqual(self.turn.panel_exit_code(rows, 2, kinds), 0)

    def test_aborted_or_missing_turns_exit_three(self):
        kinds = list(self.turn.TASKS)
        done = [{"status": "done"}] * (len(kinds) - 1)
        self.assertEqual(self.turn.panel_exit_code(done + [{"status": "panel_aborted"}], 1, kinds), 3)
        self.assertEqual(self.turn.panel_exit_code(done, 1, kinds), 3)
        self.assertEqual(self.turn.panel_exit_code(done + [{"status": "done"}], 1, kinds), 0)

    def test_selected_cases_only(self):
        kinds = list(self.turn.TASKS)
        chosen = self.turn.selected_cases([kinds[-1], kinds[0]])
        self.assertEqual(chosen, [kinds[0], kinds[-1]])
        rows, calls = self.run_series(["done"] * 4, cases=chosen)
        self.assertEqual(calls, [(1, kinds[0]), (1, kinds[-1]), (2, kinds[0]), (2, kinds[-1])])
        self.assertEqual(self.turn.series_shortfall(rows, 2, chosen), 0)

    def test_unknown_case_is_rejected(self):
        with self.assertRaises(ValueError):
            self.turn.selected_cases(["no-such-case"])

    def test_deadline_shortfall_counts_missing_turns(self):
        kinds = list(self.turn.TASKS)
        self.assertEqual(self.turn.series_shortfall([{"status": "done"}], 2, kinds), 2 * len(kinds) - 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
