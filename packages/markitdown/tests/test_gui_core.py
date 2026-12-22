import threading
from pathlib import Path

import pytest

from markitdown import StreamInfo
from markitdown._gui_core import (
    GuiSettings,
    SettingsError,
    WorkItem,
    build_convert_kwargs,
    build_markitdown_kwargs,
    build_stream_info,
    expand_inputs,
    load_settings,
    output_path_for,
    run_batch,
    save_settings,
)


def test_defaults_build_valid_kwargs():
    kwargs = build_markitdown_kwargs(GuiSettings())
    assert kwargs["enable_plugins"] is False
    assert kwargs["block_private_addresses"] is False
    assert "transcribe_audio" not in kwargs  # off unless asked for
    assert kwargs["request_timeout"] == (10.0, 60.0)
    assert kwargs["max_download_bytes"] == 256 * 1024 * 1024
    assert "docintel_endpoint" not in kwargs and "cu_endpoint" not in kwargs
    assert build_convert_kwargs(GuiSettings())["keep_data_uris"] is False


def test_blank_numbers_fall_back_and_zero_means_unlimited():
    s = GuiSettings(read_timeout="", connect_timeout="0", max_download_mb="0")
    kwargs = build_markitdown_kwargs(s)
    assert kwargs["request_timeout"] == (None, 60.0)
    assert kwargs["max_download_bytes"] is None


@pytest.mark.parametrize(
    "field,value",
    [("read_timeout", "abc"), ("csv_max_cells", "-5"), ("archive_depth", "0"),
     ("pdf_output_chars", "1.5")],
)
def test_bad_numbers_raise_friendly_errors(field, value):
    s = GuiSettings(**{field: value})
    with pytest.raises(SettingsError):
        build_markitdown_kwargs(s) and build_convert_kwargs(s)


def test_toggles_reach_the_converter():
    s = GuiSettings(use_plugins=True, transcribe_audio=True, block_private_addresses=True,
                    exiftool_path=" C:/x/exiftool.exe ", style_map="p => p")
    kwargs = build_markitdown_kwargs(s)
    assert kwargs["enable_plugins"] and kwargs["transcribe_audio"] and kwargs["block_private_addresses"]
    assert kwargs["exiftool_path"] == "C:/x/exiftool.exe"
    assert kwargs["style_map"] == "p => p"


def test_document_intelligence_options():
    s = GuiSettings(engine="docintel", docintel_endpoint="https://x.cognitiveservices.azure.com/",
                    docintel_model_id="prebuilt-invoice", docintel_features=["barcodes"],
                    docintel_query_fields=" a, b ,, c")
    kwargs = build_markitdown_kwargs(s)
    assert kwargs["docintel_endpoint"].startswith("https://x")
    assert kwargs["docintel_model_id"] == "prebuilt-invoice"
    assert kwargs["docintel_features"] == ["barcodes"]
    assert kwargs["docintel_query_fields"] == ["a", "b", "c"]
    assert "cu_endpoint" not in kwargs
    with pytest.raises(SettingsError, match="endpoint"):
        build_markitdown_kwargs(GuiSettings(engine="docintel", docintel_endpoint=""))


def test_content_understanding_options():
    s = GuiSettings(engine="cu", cu_endpoint="https://y", cu_analyzer="prebuilt-x", cu_file_types="PDF, jpeg")
    kwargs = build_markitdown_kwargs(s)
    assert [t.value for t in kwargs["cu_file_types"]] == ["pdf", "jpeg"]
    assert kwargs["cu_analyzer_id"] == "prebuilt-x"
    with pytest.raises(SettingsError, match="Unknown"):
        build_markitdown_kwargs(GuiSettings(engine="cu", cu_endpoint="https://y", cu_file_types="nope"))
    with pytest.raises(SettingsError, match="endpoint"):
        build_markitdown_kwargs(GuiSettings(engine="cu", cu_endpoint=""))


def test_stream_info_hints_match_the_command_line():
    assert build_stream_info(GuiSettings()) is None
    info = build_stream_info(GuiSettings(extension=" PDF ", mime_type="application/pdf", charset="UTF8"))
    assert info == StreamInfo(extension=".pdf", mimetype="application/pdf", charset="utf-8")
    with pytest.raises(SettingsError, match="MIME"):
        build_stream_info(GuiSettings(mime_type="nonsense"))
    with pytest.raises(SettingsError, match="charset"):
        build_stream_info(GuiSettings(charset="not-a-charset"))


def test_settings_roundtrip_never_stores_secrets(tmp_path):
    path = tmp_path / "s.json"
    save_settings(GuiSettings(keep_data_uris=True, extension="pdf", llm_api_key="sk-secret",
                              docintel_features=["barcodes"]), path)
    assert "sk-secret" not in path.read_text(encoding="utf-8")
    loaded = load_settings(path)
    assert loaded.keep_data_uris and loaded.extension == "pdf"
    assert loaded.docintel_features == ["barcodes"] and loaded.llm_api_key == ""


def test_corrupt_or_hostile_settings_file_is_ignored(tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{not json", encoding="utf-8")
    assert load_settings(path) == GuiSettings()
    path.write_text('{"keep_data_uris": "yes", "engine": "evil", "bogus": 1}', encoding="utf-8")
    loaded = load_settings(path)
    assert loaded.keep_data_uris is False and loaded.engine == "none"


def test_expand_inputs_files_folders_urls(tmp_path):
    (tmp_path / "d" / "sub").mkdir(parents=True)
    (tmp_path / "d" / "a.txt").write_text("a")
    (tmp_path / "d" / "sub" / "b.txt").write_text("b")
    (tmp_path / "d" / ".hidden").write_text("h")
    single = tmp_path / "one.txt"
    single.write_text("1")
    items = expand_inputs([str(tmp_path / "d"), str(single), str(single), "https://example.com/x.html"])
    names = [(Path(i.source).name, str(i.relative_dir)) for i in items]
    assert ("a.txt", ".") in names and ("b.txt", "sub") in names
    assert not any(n == ".hidden" for n, _ in names)
    assert sum(1 for i in items if i.source == str(single)) == 1  # de-duplicated
    assert items[-1].source.startswith("https://")
    flat = expand_inputs([str(tmp_path / "d")], recurse=False)
    assert [Path(i.source).name for i in flat] == ["a.txt"]


def test_output_names_never_collide_or_overwrite(tmp_path):
    used = set()
    a = output_path_for(WorkItem("x/report.pdf", Path(".")), tmp_path, preserve_structure=True, overwrite=False, used=used)
    b = output_path_for(WorkItem("y/report.docx", Path(".")), tmp_path, preserve_structure=True, overwrite=False, used=used)
    assert a.name == "report.md" and b.name == "report_docx.md"
    (tmp_path / "old.md").write_text("keep me")
    c = output_path_for(WorkItem("old.txt", Path(".")), tmp_path, preserve_structure=True, overwrite=False, used=set())
    assert c.name == "old (1).md"
    d = output_path_for(WorkItem("old.txt", Path(".")), tmp_path, preserve_structure=True, overwrite=True, used=set())
    assert d.name == "old.md"
    e = output_path_for(WorkItem("in/deep/f.txt", Path("deep")), tmp_path, preserve_structure=True, overwrite=False, used=set())
    assert e == tmp_path / "deep" / "f.md"
    f = output_path_for(WorkItem("in/deep/f.txt", Path("deep")), tmp_path, preserve_structure=False, overwrite=False, used=set())
    assert f == tmp_path / "f.md"


def test_hostile_names_stay_inside_output_folder(tmp_path):
    url = output_path_for(WorkItem("https://evil.test/..%2F..%2Fx<>.html", Path(".")), tmp_path,
                          preserve_structure=True, overwrite=True, used=set())
    assert url.parent == tmp_path


def test_run_batch_end_to_end(tmp_path):
    src = tmp_path / "in"
    (src / "nested").mkdir(parents=True)
    (src / "a.txt").write_text("hello world", encoding="utf-8")
    (src / "nested" / "b.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    (src / "c.unknownformat").write_bytes(b"\x00\x01\x02\xff\xfe")
    out = tmp_path / "out"
    logs, steps = [], []
    result = run_batch(GuiSettings(), [str(src)], str(out), log=logs.append,
                       progress=lambda d, t: steps.append((d, t)))
    assert (out / "a.md").read_text(encoding="utf-8").strip() == "hello world"
    assert "| x | y |" in (out / "nested" / "b.md").read_text(encoding="utf-8")
    assert result.converted == 2 and result.total == 3
    assert steps[-1] == (3, 3)
    assert any(line.startswith("Done:") for line in logs)


def test_run_batch_can_be_cancelled(tmp_path):
    for i in range(3):
        (tmp_path / f"f{i}.txt").write_text("x")
    cancel = threading.Event()
    cancel.set()
    result = run_batch(GuiSettings(), [str(tmp_path)], str(tmp_path / "out"), cancel=cancel)
    assert result.cancelled and result.converted == 0


def test_run_batch_validates_before_doing_anything(tmp_path):
    with pytest.raises(SettingsError, match="at least one"):
        run_batch(GuiSettings(), [], str(tmp_path))
    with pytest.raises(SettingsError, match="output folder"):
        run_batch(GuiSettings(), ["x"], "  ")
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(SettingsError, match="no files"):
        run_batch(GuiSettings(), [str(empty)], str(tmp_path / "o"))
    assert not (tmp_path / "o").exists()


def test_a_failing_file_does_not_stop_the_batch(tmp_path):
    (tmp_path / "ok.txt").write_text("fine")
    result = run_batch(GuiSettings(), [str(tmp_path / "missing.pdf"), str(tmp_path / "ok.txt")], str(tmp_path / "out"))
    assert result.converted == 1 and result.failed == 1
    assert (tmp_path / "out" / "ok.md").exists()


# ---------------------------------------------------------- AI providers
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

from markitdown._gui_core import LLM_PROVIDERS, list_llm_models, resolve_llm_endpoint


class _FakeModelServer:
    """Stands in for Ollama / LM Studio: answers GET /v1/models."""

    def __init__(self, status=200, body=None):
        outer = self
        self.auth_headers = []
        payload = body if body is not None else {"data": [{"id": "qwen2.5vl:7b"}, {"id": "llava:7b"}, {"id": "llava:7b"}]}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.auth_headers.append(self.headers.get("Authorization"))
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_provider_presets_point_at_the_usual_local_ports():
    assert LLM_PROVIDERS["ollama"][1] == "http://localhost:11434/v1"
    assert LLM_PROVIDERS["lmstudio"][1] == "http://localhost:1234/v1"
    assert resolve_llm_endpoint(GuiSettings(llm_provider="ollama")) == ("http://localhost:11434/v1", "ollama")
    assert resolve_llm_endpoint(GuiSettings(llm_provider="lmstudio"))[0] == "http://localhost:1234/v1"
    # Cloud: nothing is invented, the OpenAI client reads OPENAI_API_KEY itself.
    assert resolve_llm_endpoint(GuiSettings(llm_provider="openai")) == ("", "")


def test_overrides_beat_the_preset():
    s = GuiSettings(llm_provider="ollama", llm_base_url=" http://gpu-box:11434/v1 ", llm_api_key=" k ")
    assert resolve_llm_endpoint(s) == ("http://gpu-box:11434/v1", "k")


def test_unknown_provider_in_settings_file_falls_back():
    assert GuiSettings.from_dict({"llm_provider": "nonsense"}).llm_provider == "openai"
    assert GuiSettings.from_dict({"llm_provider": "ollama"}).llm_provider == "ollama"


def test_local_provider_builds_a_client_without_any_key():
    pytest.importorskip("openai")
    s = GuiSettings(llm_enabled=True, llm_provider="ollama", llm_model="llava:7b")
    kwargs = build_markitdown_kwargs(s)
    assert str(kwargs["llm_client"].base_url).startswith("http://localhost:11434/v1")
    assert kwargs["llm_model"] == "llava:7b"


def test_list_models_reads_the_servers_answer():
    server = _FakeModelServer()
    try:
        s = GuiSettings(llm_provider="custom", llm_base_url=server.url)
        assert list_llm_models(s) == ["llava:7b", "qwen2.5vl:7b"]  # sorted, de-duplicated
        local = GuiSettings(llm_provider="lmstudio", llm_base_url=server.url)
        list_llm_models(local)
        assert server.auth_headers[-1] == "Bearer lm-studio"
    finally:
        server.close()


def test_list_models_friendly_errors():
    with pytest.raises(SettingsError, match="Is it running"):
        list_llm_models(GuiSettings(llm_provider="ollama", llm_base_url="http://127.0.0.1:9/v1"), timeout=2)
    denied = _FakeModelServer(status=401, body={})
    try:
        with pytest.raises(SettingsError, match="API key"):
            list_llm_models(GuiSettings(llm_provider="custom", llm_base_url=denied.url))
    finally:
        denied.close()
    junk = _FakeModelServer(body={"data": "oops"})
    try:
        assert list_llm_models(GuiSettings(llm_provider="custom", llm_base_url=junk.url)) == []
    finally:
        junk.close()
