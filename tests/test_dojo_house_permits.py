"""A card that asks leave for one call is answered as the person who gave the errand would, and it stays in the record."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from src.dojo.practicals.house import House


def test_the_leave_for_one_call_is_granted_and_written_down():
    got = []

    class Faustus(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path == "/api/session":
                body = b'{"id": "s1"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            asked = json.loads(raw)
            got.append(asked)
            events = [{"delta": "Hecho"}] if asked.get("tool_approval_id") else [
                {"type": "ask_user", "data": {"kind": "tool_approval", "approval_id": "a1", "question": "Delete the paper?"}}]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            for event in events:
                self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Faustus)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        turn = House("http://hub.invalid", "t", f"http://127.0.0.1:{server.server_address[1]}").ask(
            "Borra el recibo repetido", route={"url": "http://m/v1", "model": "m"}, seconds=30, reply="Decide tú")
    finally:
        server.shutdown()
        server.server_close()
    assert turn["answer"] == "Hecho" and turn["permits"] == ["Delete the paper?"] and turn["asked"] == []
    assert [g.get("tool_approval_decision") for g in got] == [None, "approve"] and got[1]["tool_approval_id"] == "a1"
