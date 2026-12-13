import ast
from pathlib import Path
from types import SimpleNamespace

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "auto_translate.py"


def load_auto_translate_module():
    module = ast.parse(SCRIPT_PATH.read_text(encoding="utf-8"))
    kept_nodes = []
    for node in module.body:
        if isinstance(node, ast.Assign):
            if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                if node.targets[0].id == "DEFAULT_BROWSER_HEADERS":
                    kept_nodes.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name in {
            "_browser_headers",
            "get_request_session",
            "send_request",
            "get_google_translation",
            "convert",
            "get_last_release_content",
        }:
            kept_nodes.append(node)

    namespace = {
        "requests": __import__("requests"),
        "cloudscraper": None,
        "curl_requests": None,
        "subprocess": __import__("subprocess"),
        "os": __import__("os"),
        "sys": __import__("sys"),
        "base64": __import__("base64"),
        "time": SimpleNamespace(sleep=lambda seconds: None),
        # The script builds its session at import time from CLI args; tests
        # replace send_request, so the session itself is never used.
        "HTTP_SESSION": None,
        "__file__": str(SCRIPT_PATH),
    }
    exec(
        compile(ast.Module(body=kept_nodes, type_ignores=[]), str(SCRIPT_PATH), "exec"),
        namespace,
    )
    return namespace


def test_get_google_translation_handles_throttle_response(capsys):
    module = load_auto_translate_module()
    calls = []

    class FakeResponse:
        status_code = 429
        text = "<html>Sorry...</html>"

        def json(self):
            raise ValueError("not json")

    module["send_request"] = lambda *args, **kwargs: (
        calls.append(args) or FakeResponse()
    )

    assert module["get_google_translation"]("it", "Drying filament") is None
    assert len(calls) == 3
    output = capsys.readouterr().out
    assert "HTTP 429" in output
    assert "<html>Sorry...</html>" not in output


def test_get_google_translation_retries_server_error_and_encodes_parameters():
    module = load_auto_translate_module()
    calls = []
    delays = []

    class FakeResponse:
        def __init__(self, status_code):
            self.status_code = status_code

        def json(self):
            return [[["Traduzione", "Translation"]]]

    def send_request(*args, **kwargs):
        calls.append((args, kwargs))
        return FakeResponse(500 if len(calls) == 1 else 200)

    module["send_request"] = send_request
    module["time"].sleep = delays.append

    assert (
        module["get_google_translation"]("zh-Hant", "Right & left #1") == "Traduzione"
    )
    assert len(calls) == 2
    assert calls[0][1]["params"]["q"] == "Right & left #1"
    assert calls[0][1]["params"]["tl"] == "zh-Hant"
    assert delays == [1]


def test_get_google_translation_prints_only_final_server_error(capsys):
    module = load_auto_translate_module()
    responses = iter(
        SimpleNamespace(status_code=500, text=f"<html>Error {number}</html>")
        for number in range(1, 4)
    )
    module["send_request"] = lambda *args, **kwargs: next(responses)

    assert module["get_google_translation"]("zh-Hant", "Right extruder tray") is None
    output = capsys.readouterr().out
    assert "<html>Error 3</html>" in output
    assert "<html>Error 1</html>" not in output
    assert "<html>Error 2</html>" not in output


def test_get_google_translation_does_not_print_stale_response(capsys):
    module = load_auto_translate_module()
    responses = iter([SimpleNamespace(status_code=500, text="<html>Old error</html>")])

    def send_request(*args, **kwargs):
        response = next(responses, None)
        if response is None:
            raise module["requests"].exceptions.Timeout()
        return response

    module["send_request"] = send_request

    assert module["get_google_translation"]("it", "Drying filament") is None
    assert "<html>Old error</html>" not in capsys.readouterr().out


def test_get_google_translation_retries_network_errors_then_gives_up():
    module = load_auto_translate_module()
    calls = []
    delays = []

    def send_request(*args, **kwargs):
        calls.append(args)
        raise module["requests"].exceptions.Timeout()

    module["send_request"] = send_request
    module["time"].sleep = delays.append

    assert module["get_google_translation"]("it", "Drying filament") is None
    assert len(calls) == 3
    assert delays == [1, 2]


def test_get_google_translation_does_not_retry_permanent_http_error():
    module = load_auto_translate_module()
    calls = []
    module["send_request"] = lambda *args, **kwargs: (
        calls.append(args) or SimpleNamespace(status_code=400, text="Bad request")
    )

    assert module["get_google_translation"]("it", "Drying filament") is None
    assert len(calls) == 1


def test_get_google_translation_handles_invalid_json(capsys):
    module = load_auto_translate_module()
    calls = []

    class FakeResponse:
        status_code = 200
        text = "<html>Google error page</html>"

        def json(self):
            raise ValueError("not json")

    module["send_request"] = lambda *args, **kwargs: (
        calls.append(args) or FakeResponse()
    )

    assert module["get_google_translation"]("it", "Drying filament") is None
    assert len(calls) == 3
    assert "<html>Google error page</html>" in capsys.readouterr().out


def test_convert_keeps_existing_translation_after_server_errors():
    module = load_auto_translate_module()
    module["send_request"] = lambda *args, **kwargs: SimpleNamespace(
        status_code=500, text="Server error"
    )
    target = {"name": "existing translation"}

    module["convert"](
        {"name": "Old name"}, {"name": "Right extruder tray"}, target, "zh-Hant"
    )

    assert target == {"name": "existing translation"}


def test_get_google_translation_retries_malformed_response():
    module = load_auto_translate_module()
    responses = iter(
        [
            SimpleNamespace(status_code=200, json=lambda: [[]]),
            SimpleNamespace(status_code=200, json=lambda: [[["Valid translation"]]]),
        ]
    )
    module["send_request"] = lambda *args, **kwargs: next(responses)

    assert module["get_google_translation"]("it", "Example") == "Valid translation"


def test_convert_keeps_existing_translations_when_google_throttles():
    module = load_auto_translate_module()

    class FakeResponse:
        status_code = 429
        text = "<html>Sorry...</html>"

        def json(self):
            raise ValueError("not json")

    module["send_request"] = lambda *args, **kwargs: FakeResponse()

    target = {"drying": "Asciugatura"}
    old_source = {"drying": "Old string"}
    new_source = {"drying": "Drying filament"}

    module["convert"](old_source, new_source, target, "it")

    assert target == {"drying": "Asciugatura"}


def test_get_last_release_content_uses_repo_relative_path(monkeypatch):
    module = load_auto_translate_module()
    calls = []

    class FakeCompleted:
        returncode = 0
        stdout = '{"device_automation": {}}'

    def fake_run(args, capture_output, text):
        calls.append(args)
        return FakeCompleted()

    monkeypatch.setattr(module["subprocess"], "run", fake_run)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    assert module["get_last_release_content"]() == '{"device_automation": {}}'
    assert calls
    assert calls[0][-1] == "HEAD:custom_components/bambu_lab/translations/en.json"
