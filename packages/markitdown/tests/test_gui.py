import os
import sys
import time

import pytest

tk = pytest.importorskip("tkinter")


@pytest.fixture(scope="module")
def app():
    from markitdown.gui import MarkItDownApp

    try:
        window = MarkItDownApp()
    except tk.TclError as exc:
        pytest.skip(f"no display available: {exc}")
    window.withdraw()
    # A test must never block on a real dialog or touch the user's saved settings.
    patch = pytest.MonkeyPatch()
    from tkinter import messagebox

    def refuse(*args, **kwargs):
        raise AssertionError(f"unexpected dialog: {args[:2]}")

    for name in ("askokcancel", "askyesno", "showerror", "showwarning", "showinfo"):
        patch.setattr(messagebox, name, refuse)
    patch.setattr("markitdown.gui.save_settings", lambda settings: None)
    yield window
    patch.undo()
    window.destroy()


def test_form_roundtrips_every_setting(app):
    from markitdown._gui_core import GuiSettings

    original = GuiSettings(
        keep_data_uris=True, use_plugins=True, extension="pdf", engine="cu",
        cu_endpoint="https://x", read_timeout="5", archive_depth="3",
        docintel_features=["barcodes", "languages"], style_map="p => p",
    )
    app._apply_settings(original)
    collected = app._collect_settings()
    for name in original.to_dict(include_secrets=False):
        assert getattr(collected, name) == getattr(original, name), name


def test_run_converts_into_the_output_folder(app, tmp_path):
    from markitdown._gui_core import GuiSettings

    app._apply_settings(GuiSettings())  # earlier tests change the form
    app._update_engine_state()
    source = tmp_path / "note.txt"
    source.write_text("from the window", encoding="utf-8")
    app._add_paths([str(source)])
    app.output_var.set(str(tmp_path / "out"))
    app._on_run()
    deadline = time.time() + 60
    while time.time() < deadline and not app.status_var.get().startswith("Finished"):
        app.update()
        time.sleep(0.02)
    assert (tmp_path / "out" / "note.md").read_text(encoding="utf-8").strip() == "from the window"
    assert "1 converted" in app.status_var.get()


def test_provider_dropdown_follows_the_setting(app):
    from markitdown._gui_core import GuiSettings, LLM_PROVIDERS

    app._apply_settings(GuiSettings(llm_provider="lmstudio", llm_model="llava"))
    assert app._provider_box.get() == LLM_PROVIDERS["lmstudio"][0]
    assert "1234" in app._provider_hint.cget("text")
    app._provider_box.set(LLM_PROVIDERS["ollama"][0])
    app._on_provider_picked()
    assert app._collect_settings().llm_provider == "ollama"
    app._apply_settings(GuiSettings())
