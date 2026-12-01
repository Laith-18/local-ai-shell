"""/image: asking the local model about a picture."""

import base64
import http.server
import json
import threading

import pytest

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 32


@pytest.mark.parametrize("head, kind", [(PNG, "PNG"), (JPEG, "JPEG"), (WEBP, "WebP"),
                                        (b"%PDF-1.7", None), (b"", None), (b"RIFF\x00\x00\x00\x00WAVE", None)])
def test_image_kind(ai, head, kind):
    assert ai.image_kind(head[:16]) == kind


@pytest.mark.parametrize("args, path, question", [
    ("", None, ""),
    ("   ", None, ""),
    ("~/a.png", "~/a.png", ""),
    ("~/a.png what is this?", "~/a.png", "what is this?"),
    ('"~/My Pictures/a.png" what is this?', "~/My Pictures/a.png", "what is this?"),
    ("'~/My Pictures/a.png'", "~/My Pictures/a.png", ""),
    (r"~/My\ Pictures/a.png read the error", "~/My Pictures/a.png", "read the error"),
    ("file:///home/me/My%20Pictures/a.png hi", "/home/me/My Pictures/a.png", "hi"),
    ("~/a.png what's this?", "~/a.png", "what's this?"),  # apostrophe in the question
])
def test_parse_image_request(ai, args, path, question):
    assert ai.parse_image_request(args) == (path, question)


def test_parse_image_request_unbalanced_quote_falls_back(ai):
    assert ai.parse_image_request('"~/a.png what') == ('"~/a.png', "what")


def test_load_image_ok(ai, tmp_path):
    f = tmp_path / "shot.png"
    f.write_bytes(PNG)
    data, error = ai.load_image(str(f))
    assert error is None and base64.b64decode(data) == PNG


def test_load_image_missing(ai, tmp_path):
    data, error = ai.load_image(str(tmp_path / "nope.png"))
    assert data is None and "No such file" in error


def test_load_image_not_an_image(ai, tmp_path):
    f = tmp_path / "notes.png"  # extension lies; the bytes decide
    f.write_text("hello")
    data, error = ai.load_image(str(f))
    assert data is None and "isn't a PNG" in error


def test_load_image_too_big(ai, tmp_path, monkeypatch):
    monkeypatch.setattr(ai, "MAX_IMAGE_BYTES", 10)
    f = tmp_path / "big.png"
    f.write_bytes(PNG)
    data, error = ai.load_image(str(f))
    assert data is None and "limit" in error


# ------------------------------------------------------------- fake Ollama --
class FakeVisionOllama(http.server.BaseHTTPRequestHandler):
    capabilities = ["completion", "vision"]
    requests = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeVisionOllama.requests.append((self.path, body))
        self.send_response(200)
        self.end_headers()
        if self.path == "/api/show":
            self.wfile.write(json.dumps({"capabilities": FakeVisionOllama.capabilities}).encode())
            return
        if self.path == "/api/generate":  # unload
            self.wfile.write(b"{}")
            return
        for piece in ["A terminal ", "showing an error."]:
            self.wfile.write(json.dumps({"message": {"content": piece}, "done": False}).encode() + b"\n")
        self.wfile.write(json.dumps({"message": {"content": ""}, "done": True, "eval_count": 6}).encode() + b"\n")


@pytest.fixture
def vision_ollama(ai, monkeypatch, tmp_path):
    FakeVisionOllama.requests = []
    FakeVisionOllama.capabilities = ["completion", "vision"]
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeVisionOllama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(ai, "OLLAMA_URL", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setattr(ai, "VISION_MODEL", None)
    monkeypatch.setattr(ai, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ai, "LOG_FILE", tmp_path / "history.jsonl")
    monkeypatch.setattr(ai, "run_command", lambda *a, **k: pytest.fail("/image must never run a command"),
                        raising=False)
    yield FakeVisionOllama
    server.shutdown()


def chat_requests(fake):
    return [body for path, body in fake.requests if path == "/api/chat"]


def test_ask_about_image_sends_image_and_question(ai, vision_ollama, tmp_path, capsys):
    f = tmp_path / "err.png"
    f.write_bytes(PNG)
    session = ai.Session("qwen3.5:4b", keep_alive="10m")
    ai.ask_about_image(session, f"{f} what does this error mean?")
    (sent,) = chat_requests(vision_ollama)
    user = sent["messages"][-1]
    assert user["content"] == "what does this error mean?"
    assert base64.b64decode(user["images"][0]) == PNG
    assert sent["model"] == "qwen3.5:4b"
    assert "showing an error" in capsys.readouterr().out
    assert session.used_model
    # follow-ups get the text answer, never the image bytes
    assert session.history[-1]["content"] == "A terminal showing an error."
    assert all("images" not in m for m in session.history)
    assert "images" not in (tmp_path / "history.jsonl").read_text()


def test_ask_about_image_default_question(ai, vision_ollama, tmp_path):
    f = tmp_path / "a.jpg"
    f.write_bytes(JPEG)
    ai.ask_about_image(ai.Session("m", keep_alive="10m"), str(f))
    assert chat_requests(vision_ollama)[0]["messages"][-1]["content"] == "Describe this image."


def test_ask_about_image_model_without_vision(ai, vision_ollama, tmp_path, capsys):
    vision_ollama.capabilities = ["completion"]
    f = tmp_path / "a.png"
    f.write_bytes(PNG)
    ai.ask_about_image(ai.Session("textonly", keep_alive="10m"), str(f))
    assert chat_requests(vision_ollama) == []
    assert "AI_SHELL_VISION_MODEL" in capsys.readouterr().out


def test_separate_vision_model_is_used_and_unloaded(ai, vision_ollama, tmp_path, monkeypatch):
    monkeypatch.setattr(ai, "VISION_MODEL", "qwen2.5vl:3b")
    f = tmp_path / "a.png"
    f.write_bytes(PNG)
    session = ai.Session("qwen3.5:4b", keep_alive="10m")
    ai.ask_about_image(session, str(f))
    assert chat_requests(vision_ollama)[0]["model"] == "qwen2.5vl:3b"
    unloads = [b for p, b in vision_ollama.requests if p == "/api/generate"]
    assert unloads == [{"model": "qwen2.5vl:3b", "keep_alive": 0}]


def test_ask_about_image_missing_file_sends_nothing(ai, vision_ollama, tmp_path, capsys):
    ai.ask_about_image(ai.Session("m", keep_alive="10m"), str(tmp_path / "gone.png"))
    assert vision_ollama.requests == []
    assert "No such file" in capsys.readouterr().out


def test_usage_message(ai, vision_ollama, capsys):
    ai.ask_about_image(ai.Session("m", keep_alive="10m"), "")
    assert "Usage: /image" in capsys.readouterr().out
