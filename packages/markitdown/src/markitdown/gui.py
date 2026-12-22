"""A desktop window for MarkItDown: pick files, pick an output folder, press Run.

Start it with ``markitdown-gui`` (or ``python -m markitdown.gui``). Drag and drop
needs the optional ``tkinterdnd2`` package (``pip install markitdown[gui]``);
without it, the Add buttons still work.
"""

import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any, Callable, Dict, List, Optional

from .__about__ import __version__
from ._gui_core import (
    DOCINTEL_FEATURES,
    DOCINTEL_PAID_FEATURES,
    LLM_PROVIDERS,
    BatchResult,
    GuiSettings,
    SettingsError,
    is_url,
    list_llm_models,
    load_settings,
    run_batch,
    save_settings,
)

try:  # Optional: drag and drop from the file manager.
    from tkinterdnd2 import DND_FILES, TkinterDnD

    _BaseTk: Any = TkinterDnD.Tk
    _HAS_DND = True
except Exception:  # not installed, or Tk could not load the extension
    _BaseTk = tk.Tk
    _HAS_DND = False

try:
    import openai  # noqa: F401

    _HAS_OPENAI = True
except ImportError:
    _HAS_OPENAI = False

FILE_TYPES = [
    ("Supported documents",
     "*.pdf *.docx *.pptx *.xlsx *.xls *.csv *.html *.htm *.epub *.msg *.zip "
     "*.json *.xml *.txt *.md *.ipynb *.rss *.atom *.jpg *.jpeg *.png *.wav *.mp3 *.m4a"),
    ("All files", "*.*"),
]


class MarkItDownApp(_BaseTk):  # type: ignore[misc, valid-type]
    def __init__(self) -> None:
        super().__init__()
        self.title(f"MarkItDown {__version__}")

        self._events: "queue.Queue[Any]" = queue.Queue()
        self._cancel = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._vars: Dict[str, tk.Variable] = {}
        self._feature_vars: Dict[str, tk.BooleanVar] = {}
        self._settings = load_settings()

        self._build()
        self._apply_settings(self._settings)
        self._update_engine_state()
        self._fit_to_screen()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll_events)

    def _fit_to_screen(self) -> None:
        """Open just big enough for every control, but never taller than the screen."""
        self.update_idletasks()
        scale = self.winfo_fpixels("1i") / 96.0
        width = max(self.winfo_reqwidth(), int(900 * scale))
        height = min(self.winfo_reqheight() + int(110 * scale), int(self.winfo_screenheight() * 0.92))
        self.geometry(f"{width}x{height}")
        self.minsize(int(780 * scale), min(height, int(560 * scale)))

    # ------------------------------------------------------------------ helpers
    def _var(self, name: str, kind: Callable[..., tk.Variable]) -> tk.Variable:
        var = kind(self)
        self._vars[name] = var
        return var

    def _entry(
        self, parent: ttk.Frame, row: int, label: str, name: str, *,
        width: int = 36, browse: Optional[str] = None, show: str = "", hint: str = "",
        col: int = 0,
    ) -> ttk.Entry:
        ttk.Label(parent, text=label).grid(row=row, column=col, sticky="w", padx=(0, 8), pady=3)
        entry = ttk.Entry(parent, textvariable=self._var(name, tk.StringVar), width=width, show=show)
        entry.grid(row=row, column=col + 1, sticky="ew" if width > 20 else "w", pady=3)
        if browse:
            ttk.Button(
                parent, text="Browse…", command=lambda: self._browse_file(name)
            ).grid(row=row, column=2, padx=(6, 0))
        if hint:
            ttk.Label(parent, text=hint, foreground="#666").grid(
                row=row, column=3, sticky="w", padx=(8, 0)
            )
        return entry

    def _check(self, parent: ttk.Frame, row: int, text: str, name: str, *,
               span: int = 4, command: Optional[Callable[[], None]] = None) -> ttk.Checkbutton:
        chk = ttk.Checkbutton(parent, text=text, variable=self._var(name, tk.BooleanVar), command=command)
        chk.grid(row=row, column=0, columnspan=span, sticky="w", pady=2)
        return chk

    def _browse_file(self, name: str) -> None:
        path = filedialog.askopenfilename(parent=self)
        if path:
            self._vars[name].set(path)  # type: ignore[attr-defined]

    # -------------------------------------------------------------------- layout
    def _build(self) -> None:
        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(4, weight=1)

        self._build_inputs(outer)
        self._build_output(outer)
        self._build_tabs(outer)
        self._build_run(outer)

    def _build_inputs(self, outer: ttk.Frame) -> None:
        box = ttk.LabelFrame(outer, text="1. Input files", padding=8)
        box.grid(row=0, column=0, sticky="ew")
        box.columnconfigure(0, weight=1)

        self.listbox = tk.Listbox(box, height=5, selectmode="extended", activestyle="none")
        scroll = ttk.Scrollbar(box, command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=scroll.set)
        self.listbox.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")

        buttons = ttk.Frame(box)
        buttons.grid(row=0, column=2, sticky="n", padx=(8, 0))
        for text, command in (
            ("Add files…", self._add_files),
            ("Add folder…", self._add_folder),
            ("Remove selected", self._remove_selected),
            ("Clear all", lambda: self.listbox.delete(0, "end")),
        ):
            ttk.Button(buttons, text=text, command=command, width=16).pack(pady=2)

        hint = (
            "Drag files or folders here, or use the buttons."
            if _HAS_DND
            else "Use the buttons to add files. (Drag and drop: pip install tkinterdnd2)"
        )
        ttk.Label(box, text=hint, foreground="#666").grid(row=1, column=0, sticky="w", pady=(4, 0))

        url_row = ttk.Frame(box)
        url_row.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        url_row.columnconfigure(1, weight=1)
        ttk.Label(url_row, text="Or a web address:").grid(row=0, column=0, padx=(0, 8))
        self.url_var = tk.StringVar()
        url_entry = ttk.Entry(url_row, textvariable=self.url_var)
        url_entry.grid(row=0, column=1, sticky="ew")
        url_entry.bind("<Return>", lambda _e: self._add_url())
        ttk.Button(url_row, text="Add URL", command=self._add_url).grid(row=0, column=2, padx=(6, 0))

        if _HAS_DND:
            for widget in (self.listbox, box):
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self._on_drop)

    def _build_output(self, outer: ttk.Frame) -> None:
        box = ttk.LabelFrame(outer, text="2. Output folder", padding=8)
        box.grid(row=1, column=0, sticky="ew", pady=8)
        box.columnconfigure(0, weight=1)
        self.output_var = tk.StringVar()
        ttk.Entry(box, textvariable=self.output_var).grid(row=0, column=0, sticky="ew")
        ttk.Button(box, text="Browse…", command=self._browse_output).grid(row=0, column=1, padx=(6, 0))
        ttk.Button(box, text="Open folder", command=self._open_output).grid(row=0, column=2, padx=(6, 0))
        if _HAS_DND:
            self.output_var_entry = box
            box.drop_target_register(DND_FILES)
            box.dnd_bind("<<Drop>>", self._on_drop_output)

    def _build_tabs(self, outer: ttk.Frame) -> None:
        box = ttk.LabelFrame(outer, text="3. Settings", padding=4)
        box.grid(row=2, column=0, sticky="ew")
        tabs = ttk.Notebook(box)
        tabs.pack(fill="x")

        def tab(title: str) -> ttk.Frame:
            frame = ttk.Frame(tabs, padding=10)
            frame.columnconfigure(1, weight=1)
            tabs.add(frame, text=title)
            return frame

        # --- General
        general = tab("General")
        self._check(general, 0, "Keep data URIs (full base64 images) in the output", "keep_data_uris")
        self._check(general, 1, "Use installed third-party plugins", "use_plugins")
        self._check(
            general, 2,
            "Transcribe speech in audio files (WARNING: uploads audio to Google's web speech service)",
            "transcribe_audio",
        )
        self._check(general, 3, "Scan sub-folders of added folders", "recurse_folders")
        self._check(general, 4, "Keep the folder structure of added folders in the output", "preserve_structure")
        self._check(general, 5, "Overwrite existing .md files (otherwise a number is added: name (1).md)", "overwrite")

        # --- Format hints
        hints = tab("Format hints")
        ttk.Label(
            hints, foreground="#666", wraplength=700,
            text="Optional. Apply to every input — useful when a file has no extension or a wrong one.",
        ).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 6))
        self._entry(hints, 1, "File extension", "extension", width=20, hint="e.g. pdf or .docx")
        self._entry(hints, 2, "MIME type", "mime_type", width=20, hint="e.g. application/pdf")
        self._entry(hints, 3, "Character set", "charset", width=20, hint="e.g. utf-8, cp932")

        # --- Cloud
        cloud = tab("Azure (cloud)")
        self._engine_var = self._var("engine", tk.StringVar)
        radios = ttk.Frame(cloud)
        radios.grid(row=0, column=0, columnspan=4, sticky="w")
        for value, text in (
            ("none", "Offline conversion (default)"),
            ("docintel", "Azure Document Intelligence"),
            ("cu", "Azure Content Understanding"),
        ):
            ttk.Radiobutton(
                radios, text=text, value=value, variable=self._engine_var,
                command=self._update_engine_state,
            ).pack(side="left", padx=(0, 16))
        ttk.Label(
            cloud, foreground="#666",
            text="Cloud engines send your files to Azure and may be billed. Sign-in uses your Azure default credentials.",
        ).grid(row=1, column=0, columnspan=4, sticky="w", pady=(2, 6))

        self._cloud_widgets: Dict[str, List[tk.Widget]] = {"docintel": [], "cu": []}
        r = 2
        self._cloud_widgets["docintel"].append(self._entry(cloud, r, "DI endpoint", "docintel_endpoint")); r += 1
        self._cloud_widgets["docintel"].append(self._entry(cloud, r, "DI model ID", "docintel_model_id", hint="blank = prebuilt-layout")); r += 1
        self._cloud_widgets["docintel"].append(self._entry(cloud, r, "DI API version", "docintel_api_version", hint="blank = default")); r += 1
        self._cloud_widgets["docintel"].append(self._entry(cloud, r, "DI query fields", "docintel_query_fields", hint="comma separated, billable")); r += 1
        feat = ttk.Frame(cloud)
        feat.grid(row=r, column=0, columnspan=4, sticky="w", pady=3)
        ttk.Label(feat, text="DI add-ons:").pack(side="left", padx=(0, 8))
        for name in DOCINTEL_FEATURES:
            var = tk.BooleanVar(self)
            self._feature_vars[name] = var
            label = name + (" ($)" if name in DOCINTEL_PAID_FEATURES else "")
            chk = ttk.Checkbutton(feat, text=label, variable=var)
            chk.pack(side="left", padx=4)
            self._cloud_widgets["docintel"].append(chk)
        r += 1
        self._cloud_widgets["cu"].append(self._entry(cloud, r, "CU endpoint", "cu_endpoint")); r += 1
        self._cloud_widgets["cu"].append(self._entry(cloud, r, "CU analyzer ID", "cu_analyzer", hint="blank = automatic by file type")); r += 1
        self._cloud_widgets["cu"].append(self._entry(cloud, r, "CU file types", "cu_file_types", hint="e.g. pdf,jpeg,mp4 (blank = all)"))

        # --- Limits
        limits = tab("Network & limits")
        ttk.Label(
            limits, foreground="#666",
            text="Blank = default. For timeouts and the download size, 0 = unlimited. Protects against huge or hostile files.",
        ).grid(row=0, column=0, columnspan=8, sticky="w", pady=(0, 6))
        self._entry(limits, 1, "Connect timeout (s)", "connect_timeout", width=10)
        self._entry(limits, 2, "Read timeout (s)", "read_timeout", width=10)
        self._entry(limits, 3, "Max download (MB)", "max_download_mb", width=10)
        self._entry(limits, 4, "CSV cell limit", "csv_max_cells", width=10)
        self._entry(limits, 1, "ZIP member size (MB)", "archive_member_mb", width=10, col=3)
        self._entry(limits, 2, "ZIP total size (MB)", "archive_total_mb", width=10, col=3)
        self._entry(limits, 3, "ZIP max entries", "archive_entries", width=10, col=3)
        self._entry(limits, 4, "ZIP nesting depth", "archive_depth", width=10, col=3)
        self._entry(limits, 5, "ZIP compression ratio", "archive_ratio", width=10, col=3)
        self._entry(limits, 1, "PDF input size (MB)", "pdf_input_mb", width=10, col=6)
        self._entry(limits, 2, "PDF chars per page", "pdf_chars_per_page", width=10, col=6)
        self._entry(limits, 3, "PDF total chars", "pdf_total_chars", width=10, col=6)
        self._entry(limits, 4, "PDF output chars", "pdf_output_chars", width=10, col=6)
        self._check(limits, 6, "Refuse web addresses that point to private or internal networks", "block_private_addresses", span=8)
        limits.columnconfigure(1, weight=0)
        for c in (2, 5):
            limits.columnconfigure(c, minsize=24)

        # --- Advanced
        adv = tab("Advanced")
        self._entry(adv, 0, "ExifTool path", "exiftool_path", browse="file", hint="for audio/image metadata")
        ttk.Label(adv, text="Word style map").grid(row=1, column=0, sticky="nw", pady=3)
        self.style_map_text = tk.Text(adv, height=3, width=40)
        self.style_map_text.grid(row=1, column=1, sticky="ew", pady=3)
        ttk.Label(adv, text="mammoth rules, one per line", foreground="#666").grid(row=1, column=3, sticky="nw", padx=(8, 0), pady=3)
        ttk.Separator(adv).grid(row=2, column=0, columnspan=4, sticky="ew", pady=8)
        self._llm_chk = self._check(
            adv, 3, "Describe images with an AI model (OpenAI-compatible)", "llm_enabled",
            command=self._update_llm_state,
        )
        if not _HAS_OPENAI:
            self._llm_chk.state(["disabled"])
            ttk.Label(adv, text="Needs: pip install openai", foreground="#a00").grid(row=3, column=3, sticky="w")
        # Provider: the variable holds the key, the combobox shows the label.
        self._provider_labels = {key: v[0] for key, v in LLM_PROVIDERS.items()}
        ttk.Label(adv, text="Provider").grid(row=4, column=0, sticky="w", pady=3)
        self._provider_box = ttk.Combobox(
            adv, state="readonly", width=30, values=list(self._provider_labels.values())
        )
        self._provider_box.grid(row=4, column=1, sticky="w", pady=3)
        self._provider_box.bind("<<ComboboxSelected>>", self._on_provider_picked)
        self._provider_hint = ttk.Label(adv, foreground="#666")
        self._provider_hint.grid(row=4, column=3, sticky="w", padx=(8, 0))
        self._var("llm_provider", tk.StringVar).trace_add("write", lambda *_: self._sync_provider())

        ttk.Label(adv, text="Model").grid(row=5, column=0, sticky="w", pady=3)
        self._model_box = ttk.Combobox(adv, textvariable=self._var("llm_model", tk.StringVar), width=34)
        self._model_box.grid(row=5, column=1, sticky="ew", pady=3)
        self._refresh_btn = ttk.Button(adv, text="Refresh list", command=self._refresh_models)
        self._refresh_btn.grid(row=5, column=2, padx=(6, 0))
        self._model_hint = ttk.Label(adv, text="vision model, e.g. gpt-4o, qwen2.5vl, llava", foreground="#666")
        self._model_hint.grid(row=5, column=3, sticky="w", padx=(8, 0))

        self._llm_widgets = [
            self._provider_box,
            self._model_box,
            self._refresh_btn,
            self._entry(adv, 6, "Base URL", "llm_base_url", hint="blank = the provider's default"),
            self._entry(adv, 7, "API key", "llm_api_key", show="•", hint="not saved; local servers need none"),
            self._entry(adv, 8, "Prompt", "llm_prompt", hint="blank = default"),
        ]

    def _build_run(self, outer: ttk.Frame) -> None:
        bar = ttk.Frame(outer)
        bar.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        bar.columnconfigure(2, weight=1)
        self.run_button = ttk.Button(bar, text="▶  Run", command=self._on_run, width=14)
        self.run_button.grid(row=0, column=0)
        self.stop_button = ttk.Button(bar, text="Stop", command=self._on_stop, state="disabled", width=8)
        self.stop_button.grid(row=0, column=1, padx=6)
        self.status_var = tk.StringVar(value="Ready.")
        ttk.Label(bar, textvariable=self.status_var).grid(row=0, column=2, sticky="w", padx=8)
        ttk.Button(bar, text="Reset settings", command=self._reset_settings).grid(row=0, column=3)

        frame = ttk.Frame(outer)
        frame.grid(row=4, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        self.progress = ttk.Progressbar(frame, mode="determinate")
        self.progress.grid(row=0, column=0, sticky="ew", pady=6)
        self.log_box = scrolledtext.ScrolledText(frame, height=5, state="disabled", wrap="none")
        self.log_box.grid(row=1, column=0, sticky="nsew")

    # ------------------------------------------------------------- input handling
    def _add_paths(self, paths: List[str]) -> None:
        existing = set(self.listbox.get(0, "end"))
        for path in paths:
            path = path.strip()
            if path and path not in existing:
                self.listbox.insert("end", path)
                existing.add(path)

    def _add_files(self) -> None:
        self._add_paths(list(filedialog.askopenfilenames(parent=self, filetypes=FILE_TYPES)))

    def _add_folder(self) -> None:
        folder = filedialog.askdirectory(parent=self)
        if folder:
            self._add_paths([os.path.normpath(folder)])

    def _add_url(self) -> None:
        url = self.url_var.get().strip()
        if not url:
            return
        if not is_url(url):
            messagebox.showwarning("Web address", "Enter an address starting with http:// or https://", parent=self)
            return
        self._add_paths([url])
        self.url_var.set("")

    def _remove_selected(self) -> None:
        for index in reversed(self.listbox.curselection()):
            self.listbox.delete(index)

    def _on_drop(self, event: Any) -> None:
        self._add_paths([os.path.normpath(p) for p in self.tk.splitlist(event.data)])

    def _on_drop_output(self, event: Any) -> None:
        dropped = [p for p in self.tk.splitlist(event.data)]
        if dropped:
            path = dropped[0]
            self.output_var.set(os.path.normpath(path if os.path.isdir(path) else os.path.dirname(path)))

    def _browse_output(self) -> None:
        folder = filedialog.askdirectory(parent=self)
        if folder:
            self.output_var.set(os.path.normpath(folder))

    def _open_output(self) -> None:
        folder = self.output_var.get().strip()
        if not folder or not os.path.isdir(folder):
            messagebox.showinfo("Output folder", "The output folder does not exist yet.", parent=self)
            return
        if sys.platform == "win32":
            os.startfile(folder)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", folder])
        else:
            subprocess.Popen(["xdg-open", folder])

    # ------------------------------------------------------------------ settings
    def _apply_settings(self, s: GuiSettings) -> None:
        data = s.to_dict(include_secrets=True)
        for name, var in self._vars.items():
            if name in data:
                var.set(data[name])  # type: ignore[attr-defined]
        for name, var in self._feature_vars.items():
            var.set(name in s.docintel_features)
        self.style_map_text.delete("1.0", "end")
        self.style_map_text.insert("1.0", s.style_map)
        self._update_llm_state()

    def _collect_settings(self) -> GuiSettings:
        data: Dict[str, Any] = {name: var.get() for name, var in self._vars.items()}  # type: ignore[attr-defined]
        s = GuiSettings.from_dict(data)
        s.docintel_features = [n for n, v in self._feature_vars.items() if v.get()]
        s.style_map = self.style_map_text.get("1.0", "end").strip("\n")
        s.llm_api_key = str(data.get("llm_api_key", ""))
        return s

    def _reset_settings(self) -> None:
        if messagebox.askyesno("Reset settings", "Restore every setting to its default?", parent=self):
            self._apply_settings(GuiSettings())
            self._update_engine_state()

    def _update_engine_state(self) -> None:
        engine = self._engine_var.get()
        for key, widgets in self._cloud_widgets.items():
            for w in widgets:
                try:
                    w.state(["!disabled"] if key == engine else ["disabled"])  # type: ignore[attr-defined]
                except tk.TclError:
                    pass

    def _sync_provider(self) -> None:
        key = self._vars["llm_provider"].get()  # type: ignore[attr-defined]
        if key not in LLM_PROVIDERS:
            key = "openai"
        self._provider_box.set(self._provider_labels[key])
        default_url = LLM_PROVIDERS[key][1]
        if default_url:
            hint = f"default address: {default_url}"
        elif key == "openai":
            hint = "uses your OpenAI account (needs an API key)"
        else:
            hint = "enter the server address below"
        self._provider_hint.configure(text=hint)

    def _on_provider_picked(self, _event: Any = None) -> None:
        chosen = self._provider_box.get()
        for key, label in self._provider_labels.items():
            if label == chosen:
                self._vars["llm_provider"].set(key)  # type: ignore[attr-defined]
        self._model_box.configure(values=[])

    def _refresh_models(self) -> None:
        settings = self._collect_settings()
        self._refresh_btn.state(["disabled"])
        self._model_hint.configure(text="Asking the server…", foreground="#666")

        def ask() -> None:
            try:
                self._events.put(("models", list_llm_models(settings)))
            except SettingsError as exc:
                self._events.put(("models_error", str(exc)))

        threading.Thread(target=ask, daemon=True).start()

    def _update_llm_state(self) -> None:
        on = bool(self._vars["llm_enabled"].get()) and _HAS_OPENAI  # type: ignore[attr-defined]
        for w in self._llm_widgets:
            w.state(["!disabled"] if on else ["disabled"])

    # ----------------------------------------------------------------- running
    def _on_run(self) -> None:
        sources = list(self.listbox.get(0, "end"))
        out_dir = self.output_var.get().strip()
        if not sources:
            messagebox.showwarning("Nothing to convert", "Add at least one file, folder or web address.", parent=self)
            return
        if not out_dir:
            messagebox.showwarning("Output folder", "Choose an output folder first.", parent=self)
            return
        settings = self._collect_settings()
        if settings.transcribe_audio and not messagebox.askokcancel(
            "Audio upload",
            "Audio transcription uploads your audio to a web speech service (Google).\n\nContinue?",
            parent=self,
        ):
            return
        if settings.engine != "none" and not messagebox.askokcancel(
            "Cloud conversion",
            "Your files will be sent to Azure and may be billed.\n\nContinue?",
            parent=self,
        ):
            return

        save_settings(settings)
        self._cancel.clear()
        self._set_running(True)
        self._clear_log()
        self.progress.configure(value=0, maximum=1)
        self.status_var.set("Working…")
        self._worker = threading.Thread(
            target=self._work, args=(settings, sources, out_dir), daemon=True
        )
        self._worker.start()

    def _work(self, settings: GuiSettings, sources: List[str], out_dir: str) -> None:
        try:
            result = run_batch(
                settings, sources, out_dir,
                log=lambda m: self._events.put(("log", m)),
                progress=lambda d, t: self._events.put(("progress", d, t)),
                cancel=self._cancel,
            )
            self._events.put(("done", result))
        except SettingsError as exc:
            self._events.put(("error", str(exc)))
        except Exception as exc:  # last resort so the window never hangs in "Working"
            self._events.put(("error", f"Unexpected error: {type(exc).__name__}: {exc}"))

    def _on_stop(self) -> None:
        self._cancel.set()
        self.status_var.set("Stopping after the current file…")

    def _poll_events(self) -> None:
        try:
            while True:
                event = self._events.get_nowait()
                kind = event[0]
                if kind == "log":
                    self._log(event[1])
                elif kind == "progress":
                    self.progress.configure(maximum=max(event[2], 1), value=event[1])
                    self.status_var.set(f"Converting… {event[1]} / {event[2]}")
                elif kind == "done":
                    result: BatchResult = event[1]
                    self.status_var.set(
                        f"{'Stopped' if result.cancelled else 'Finished'}: {result.converted} converted, "
                        f"{result.skipped} skipped, {result.failed} failed."
                    )
                    self._set_running(False)
                elif kind == "models":
                    self._refresh_btn.state(["!disabled"])
                    models = event[1]
                    self._model_box.configure(values=models)
                    self._model_hint.configure(
                        text=f"{len(models)} models found" if models else "The server has no models loaded.",
                        foreground="#060" if models else "#a00",
                    )
                elif kind == "models_error":
                    self._refresh_btn.state(["!disabled"])
                    self._model_hint.configure(text=event[1], foreground="#a00")
                elif kind == "error":
                    self.status_var.set("Could not start.")
                    self._log(f"ERROR    {event[1]}")
                    self._set_running(False)
                    messagebox.showerror("MarkItDown", event[1], parent=self)
        except queue.Empty:
            pass
        self.after(100, self._poll_events)

    def _set_running(self, running: bool) -> None:
        self.run_button.configure(state="disabled" if running else "normal")
        self.stop_button.configure(state="normal" if running else "disabled")

    def _log(self, message: str) -> None:
        self.log_box.configure(state="normal")
        self.log_box.insert("end", message + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _on_close(self) -> None:
        if self._worker and self._worker.is_alive():
            if not messagebox.askyesno("Quit", "A conversion is still running. Stop it and quit?", parent=self):
                return
            self._cancel.set()
        save_settings(self._collect_settings())
        self.destroy()


def main() -> None:
    if sys.platform == "win32":
        try:  # crisp text on high-DPI screens
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    MarkItDownApp().mainloop()


if __name__ == "__main__":
    main()
