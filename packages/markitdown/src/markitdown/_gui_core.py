"""Toolkit-independent logic behind the MarkItDown desktop GUI.

Everything here is plain Python (no Tk), so it can be unit tested: turning the
form values into ``MarkItDown`` arguments, expanding inputs, choosing output
file names and running a cancellable batch conversion.
"""

import codecs
import dataclasses
import json
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from ._archive import ArchiveLimits
from ._exceptions import UnsupportedFormatException
from ._markitdown import (
    DEFAULT_MAX_DOWNLOAD_BYTES,
    DEFAULT_REQUEST_TIMEOUT,
    MarkItDown,
    StreamInfo,
)
from ._pdf_limits import PdfLimits
from .converters._csv_converter import DEFAULT_MAX_CELLS

DOCINTEL_FEATURES = [
    "barcodes",
    "formulas",
    "keyValuePairs",
    "languages",
    "ocrHighResolution",
    "styleFont",
]
# Add-ons that Azure bills for separately.
DOCINTEL_PAID_FEATURES = {"formulas", "ocrHighResolution", "styleFont"}

_MB = 1024 * 1024
_URL_RE = re.compile(r"^(https?|file|data):", re.IGNORECASE)

# Where AI image descriptions are sent. Every entry speaks the OpenAI chat API.
# key -> (label, default base URL, placeholder API key for servers that ignore it)
LLM_PROVIDERS: Dict[str, Tuple[str, str, str]] = {
    "openai": ("OpenAI (cloud)", "", ""),
    "ollama": ("Ollama (local GPU)", "http://localhost:11434/v1", "ollama"),
    "lmstudio": ("LM Studio (local GPU)", "http://localhost:1234/v1", "lm-studio"),
    "custom": ("Other OpenAI-compatible", "", ""),
}

SETTINGS_PATH = Path.home() / ".markitdown_gui.json"
# Never written to the settings file.
SECRET_FIELDS = {"llm_api_key"}


class SettingsError(ValueError):
    """A form value is invalid; the message is shown to the user."""


@dataclass
class GuiSettings:
    """Every option the GUI exposes. All numeric values are kept as text, exactly
    as typed; a blank value means "use the default"."""

    # --- Output
    overwrite: bool = False
    preserve_structure: bool = True
    recurse_folders: bool = True

    # --- Conversion
    keep_data_uris: bool = False
    use_plugins: bool = False
    transcribe_audio: bool = False

    # --- Hints (apply to every input)
    extension: str = ""
    mime_type: str = ""
    charset: str = ""

    # --- Cloud engine: "none", "docintel" or "cu"
    engine: str = "none"
    docintel_endpoint: str = field(
        default_factory=lambda: os.environ.get("MARKITDOWN_DOCINTEL_ENDPOINT", "")
    )
    docintel_model_id: str = ""
    docintel_api_version: str = ""
    docintel_features: List[str] = field(default_factory=list)
    docintel_query_fields: str = ""
    cu_endpoint: str = field(
        default_factory=lambda: os.environ.get("MARKITDOWN_CU_ENDPOINT", "")
    )
    cu_analyzer: str = ""
    cu_file_types: str = ""

    # --- Network and limits (blank = default, 0 = unlimited where noted)
    connect_timeout: str = str(DEFAULT_REQUEST_TIMEOUT[0] if DEFAULT_REQUEST_TIMEOUT else 10)
    read_timeout: str = str(DEFAULT_REQUEST_TIMEOUT[1] if DEFAULT_REQUEST_TIMEOUT else 60)
    max_download_mb: str = str(DEFAULT_MAX_DOWNLOAD_BYTES // _MB)
    block_private_addresses: bool = False
    csv_max_cells: str = str(DEFAULT_MAX_CELLS)
    archive_member_mb: str = str(ArchiveLimits().max_member_bytes // _MB)
    archive_total_mb: str = str(ArchiveLimits().max_total_bytes // _MB)
    archive_entries: str = str(ArchiveLimits().max_entries)
    archive_depth: str = str(ArchiveLimits().max_depth)
    archive_ratio: str = str(ArchiveLimits().max_compression_ratio)
    pdf_input_mb: str = str(PdfLimits().max_input_bytes // _MB)
    pdf_chars_per_page: str = str(PdfLimits().max_chars_per_page)
    pdf_total_chars: str = str(PdfLimits().max_total_chars)
    pdf_output_chars: str = str(PdfLimits().max_output_chars)

    # --- Advanced
    exiftool_path: str = ""
    style_map: str = ""
    llm_enabled: bool = False
    llm_provider: str = "openai"
    llm_model: str = ""
    llm_prompt: str = ""
    llm_base_url: str = ""
    llm_api_key: str = ""  # never persisted

    # ------------------------------------------------------------ persistence
    def to_dict(self, include_secrets: bool = False) -> Dict[str, Any]:
        data = dataclasses.asdict(self)
        if not include_secrets:
            for name in SECRET_FIELDS:
                data.pop(name, None)
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "GuiSettings":
        """Tolerant loader: unknown keys and wrongly typed values are ignored."""
        base = cls()
        for f in dataclasses.fields(cls):
            if f.name not in data or f.name in SECRET_FIELDS:
                continue
            current = getattr(base, f.name)
            value = data[f.name]
            if isinstance(current, bool) and isinstance(value, bool):
                setattr(base, f.name, value)
            elif isinstance(current, str) and isinstance(value, str):
                setattr(base, f.name, value)
            elif isinstance(current, list) and isinstance(value, list):
                setattr(base, f.name, [str(v) for v in value])
        if base.engine not in ("none", "docintel", "cu"):
            base.engine = "none"
        if base.llm_provider not in LLM_PROVIDERS:
            base.llm_provider = "openai"
        return base


def load_settings(path: Path = SETTINGS_PATH) -> GuiSettings:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return GuiSettings.from_dict(data)
    except (OSError, ValueError):
        pass
    return GuiSettings()


def save_settings(settings: GuiSettings, path: Path = SETTINGS_PATH) -> None:
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(settings.to_dict(), fh, indent=2)
    except OSError:
        pass  # Not being able to remember settings must never break a run.


# ------------------------------------------------------------------- parsing
def _num(
    text: str,
    label: str,
    default: Any,
    *,
    kind: type = int,
    zero_is_none: bool = False,
) -> Any:
    text = (text or "").strip()
    if not text:
        return default
    try:
        value = kind(text)
    except ValueError:
        raise SettingsError(f"{label} must be a number (got {text!r}).") from None
    if value < 0 or (value == 0 and not zero_is_none):
        raise SettingsError(f"{label} must be greater than zero.")
    return None if value == 0 else value


def build_stream_info(settings: GuiSettings) -> Optional[StreamInfo]:
    """Same validation the command line applies to -x, -m and -c."""
    extension = settings.extension.strip().lower() or None
    if extension and not extension.startswith("."):
        extension = "." + extension

    mime_type = settings.mime_type.strip() or None
    if mime_type and mime_type.count("/") != 1:
        raise SettingsError(f"Invalid MIME type: {mime_type}")

    charset = settings.charset.strip() or None
    if charset:
        try:
            charset = codecs.lookup(charset).name
        except LookupError:
            raise SettingsError(f"Invalid charset: {charset}") from None

    if extension is None and mime_type is None and charset is None:
        return None
    return StreamInfo(extension=extension, mimetype=mime_type, charset=charset)


def _split(text: str) -> List[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def build_markitdown_kwargs(settings: GuiSettings) -> Dict[str, Any]:
    """Translate the form into MarkItDown(...) keyword arguments."""
    kwargs: Dict[str, Any] = {
        "enable_plugins": settings.use_plugins,
        "block_private_addresses": settings.block_private_addresses,
    }
    if settings.transcribe_audio:
        kwargs["transcribe_audio"] = True

    # Network limits
    connect = _num(
        settings.connect_timeout, "Connect timeout", DEFAULT_REQUEST_TIMEOUT[0],
        kind=float, zero_is_none=True,
    )
    read = _num(
        settings.read_timeout, "Read timeout", DEFAULT_REQUEST_TIMEOUT[1],
        kind=float, zero_is_none=True,
    )
    kwargs["request_timeout"] = (connect, read)
    max_mb = _num(
        settings.max_download_mb, "Max download size",
        DEFAULT_MAX_DOWNLOAD_BYTES // _MB, zero_is_none=True,
    )
    kwargs["max_download_bytes"] = None if max_mb is None else max_mb * _MB

    # Archive and PDF limits
    archive_defaults = ArchiveLimits()
    member = _num(settings.archive_member_mb, "Archive member size", archive_defaults.max_member_bytes // _MB)
    total = _num(settings.archive_total_mb, "Archive total size", archive_defaults.max_total_bytes // _MB)
    kwargs["archive_limits"] = ArchiveLimits(
        max_member_bytes=member * _MB,
        max_total_bytes=total * _MB,
        max_entries=_num(settings.archive_entries, "Archive entries", archive_defaults.max_entries),
        max_depth=_num(settings.archive_depth, "Archive depth", archive_defaults.max_depth),
        max_compression_ratio=_num(
            settings.archive_ratio, "Compression ratio",
            archive_defaults.max_compression_ratio, kind=float,
        ),
    )
    pdf_defaults = PdfLimits()
    kwargs["pdf_limits"] = PdfLimits(
        max_input_bytes=_num(settings.pdf_input_mb, "PDF input size", pdf_defaults.max_input_bytes // _MB) * _MB,
        max_chars_per_page=_num(settings.pdf_chars_per_page, "PDF characters per page", pdf_defaults.max_chars_per_page),
        max_total_chars=_num(settings.pdf_total_chars, "PDF total characters", pdf_defaults.max_total_chars),
        max_output_chars=_num(settings.pdf_output_chars, "PDF output characters", pdf_defaults.max_output_chars),
    )

    if settings.exiftool_path.strip():
        kwargs["exiftool_path"] = settings.exiftool_path.strip()
    if settings.style_map.strip():
        kwargs["style_map"] = settings.style_map

    # Cloud engines (mutually exclusive, as on the command line)
    if settings.engine == "docintel":
        endpoint = settings.docintel_endpoint.strip()
        if not endpoint:
            raise SettingsError("Document Intelligence needs an endpoint URL.")
        kwargs["docintel_endpoint"] = endpoint
        if settings.docintel_model_id.strip():
            kwargs["docintel_model_id"] = settings.docintel_model_id.strip()
        if settings.docintel_api_version.strip():
            kwargs["docintel_api_version"] = settings.docintel_api_version.strip()
        if settings.docintel_features:
            kwargs["docintel_features"] = list(settings.docintel_features)
        fields = _split(settings.docintel_query_fields)
        if fields:
            kwargs["docintel_query_fields"] = fields
    elif settings.engine == "cu":
        endpoint = settings.cu_endpoint.strip()
        if not endpoint:
            raise SettingsError("Content Understanding needs an endpoint URL.")
        kwargs["cu_endpoint"] = endpoint
        if settings.cu_analyzer.strip():
            kwargs["cu_analyzer_id"] = settings.cu_analyzer.strip()
        if settings.cu_file_types.strip():
            from .converters import ContentUnderstandingFileType

            types = []
            for name in _split(settings.cu_file_types.lower()):
                try:
                    types.append(ContentUnderstandingFileType(name))
                except ValueError:
                    raise SettingsError(f"Unknown Content Understanding file type: {name}") from None
            kwargs["cu_file_types"] = types

    # LLM image descriptions
    if settings.llm_enabled:
        if not settings.llm_model.strip():
            raise SettingsError("Image descriptions need a model name.")
        try:
            from openai import OpenAI
        except ImportError:
            raise SettingsError(
                "Image descriptions need the 'openai' package (pip install openai)."
            ) from None
        base_url, api_key = resolve_llm_endpoint(settings)
        client_args: Dict[str, Any] = {}
        if api_key:
            client_args["api_key"] = api_key
        if base_url:
            client_args["base_url"] = base_url
        try:
            kwargs["llm_client"] = OpenAI(**client_args)
        except Exception as exc:  # e.g. no API key anywhere
            raise SettingsError(f"Could not create the LLM client: {exc}") from None
        kwargs["llm_model"] = settings.llm_model.strip()
        if settings.llm_prompt.strip():
            kwargs["llm_prompt"] = settings.llm_prompt

    return kwargs


def resolve_llm_endpoint(settings: GuiSettings) -> Tuple[str, str]:
    """Base URL and API key for the chosen provider. Local servers ignore the key
    but the OpenAI client insists on one, so they get a placeholder."""
    _, default_url, placeholder_key = LLM_PROVIDERS.get(
        settings.llm_provider, LLM_PROVIDERS["openai"]
    )
    base_url = settings.llm_base_url.strip() or default_url
    api_key = settings.llm_api_key.strip() or placeholder_key
    return base_url, api_key


def list_llm_models(settings: GuiSettings, timeout: float = 5.0) -> List[str]:
    """Ask the running server which models it offers (GET {base_url}/models).

    Raises SettingsError with a friendly message when it cannot be reached."""
    import requests

    base_url, api_key = resolve_llm_endpoint(settings)
    if not base_url:
        base_url = "https://api.openai.com/v1"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        response = requests.get(base_url.rstrip("/") + "/models", headers=headers, timeout=timeout)
        response.raise_for_status()
        entries = response.json().get("data", [])
    except requests.exceptions.ConnectionError:
        name = LLM_PROVIDERS.get(settings.llm_provider, ("the server",))[0]
        raise SettingsError(f"Cannot reach {name} at {base_url}. Is it running?") from None
    except requests.exceptions.Timeout:
        raise SettingsError(f"{base_url} did not answer in {timeout:.0f} s.") from None
    except requests.exceptions.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else "?"
        hint = " Check the API key." if code in (401, 403) else ""
        raise SettingsError(f"The server answered HTTP {code}.{hint}") from None
    except (ValueError, AttributeError, requests.exceptions.RequestException):
        raise SettingsError("The server's answer was not a model list.") from None
    return sorted({str(e["id"]) for e in entries if isinstance(e, dict) and "id" in e})


def build_convert_kwargs(settings: GuiSettings) -> Dict[str, Any]:
    """Per-call keyword arguments for MarkItDown.convert()."""
    kwargs: Dict[str, Any] = {"keep_data_uris": settings.keep_data_uris}
    cells = _num(settings.csv_max_cells, "CSV cell limit", DEFAULT_MAX_CELLS)
    kwargs["csv_max_cells"] = cells
    return kwargs


# -------------------------------------------------------------------- inputs
def is_url(source: str) -> bool:
    return bool(_URL_RE.match(source.strip()))


@dataclass(frozen=True)
class WorkItem:
    source: str  # a file path or a URL
    relative_dir: Path  # folder structure below a dropped folder, else "."


def expand_inputs(sources: List[str], recurse: bool = True) -> List[WorkItem]:
    """Turn the input list (files, folders, URLs) into individual work items."""
    items: List[WorkItem] = []
    seen = set()

    def add(item: WorkItem) -> None:
        key = item.source if is_url(item.source) else os.path.normcase(os.path.abspath(item.source))
        if key not in seen:
            seen.add(key)
            items.append(item)

    for source in sources:
        source = source.strip()
        if not source:
            continue
        if is_url(source):
            add(WorkItem(source, Path(".")))
        elif os.path.isdir(source):
            root = Path(source)
            walker = root.rglob("*") if recurse else root.glob("*")
            for path in sorted(walker):
                if path.is_file() and not path.name.startswith("."):
                    add(WorkItem(str(path), path.parent.relative_to(root)))
        else:
            add(WorkItem(source, Path(".")))
    return items


_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_stem(source: str) -> str:
    if is_url(source):
        parsed = urlparse(source)
        name = Path(unquote(parsed.path)).name if parsed.scheme != "data" else ""
        stem = Path(name).stem if name else (parsed.netloc or "download")
    else:
        stem = Path(source).stem
    stem = _BAD_CHARS.sub("_", stem).strip(" .") or "output"
    return stem[:120]


def output_path_for(
    item: WorkItem,
    out_dir: Path,
    *,
    preserve_structure: bool,
    overwrite: bool,
    used: set,
) -> Path:
    """Choose the .md path for an item.

    Two inputs that would produce the same name in one run (a.pdf and a.docx)
    never overwrite each other; existing files are kept unless ``overwrite``.
    """
    target_dir = out_dir / item.relative_dir if preserve_structure else out_dir
    stem = _safe_stem(item.source)
    candidate = target_dir / f"{stem}.md"

    key = os.path.normcase(str(candidate))
    if key in used:
        suffix = Path(unquote(urlparse(item.source).path)).suffix if is_url(item.source) else Path(item.source).suffix
        tag = suffix.lstrip(".") or "file"
        candidate = target_dir / f"{stem}_{tag}.md"
    n = 1
    base = candidate.stem
    while os.path.normcase(str(candidate)) in used or (not overwrite and candidate.exists()):
        candidate = target_dir / f"{base} ({n}).md"
        n += 1
    used.add(os.path.normcase(str(candidate)))
    return candidate


# ----------------------------------------------------------------- batch run
@dataclass
class BatchResult:
    converted: int = 0
    skipped: int = 0
    failed: int = 0
    cancelled: bool = False

    @property
    def total(self) -> int:
        return self.converted + self.skipped + self.failed


def run_batch(
    settings: GuiSettings,
    sources: List[str],
    out_dir: str,
    *,
    log: Callable[[str], None] = lambda message: None,
    progress: Callable[[int, int], None] = lambda done, total: None,
    cancel: Optional[threading.Event] = None,
) -> BatchResult:
    """Convert every input into ``out_dir``. Raises SettingsError for bad input
    that stops the whole run; per-file problems are logged and counted."""
    if not sources:
        raise SettingsError("Add at least one file, folder or URL to convert.")
    if not out_dir.strip():
        raise SettingsError("Choose an output folder.")

    stream_info = build_stream_info(settings)
    md_kwargs = build_markitdown_kwargs(settings)
    convert_kwargs = build_convert_kwargs(settings)
    items = expand_inputs(sources, settings.recurse_folders)
    if not items:
        raise SettingsError("The chosen folders contain no files.")

    out_path = Path(out_dir)
    try:
        out_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SettingsError(f"Cannot create the output folder: {exc}") from None

    if settings.transcribe_audio:
        log("Note: audio transcription uploads audio to a web speech service (Google).")
    markitdown = MarkItDown(**md_kwargs)
    cancel = cancel or threading.Event()
    result = BatchResult()
    used: set = set()
    total = len(items)
    progress(0, total)

    for index, item in enumerate(items, start=1):
        if cancel.is_set():
            result.cancelled = True
            log("Stopped.")
            break
        try:
            converted = markitdown.convert(
                item.source, stream_info=stream_info, **convert_kwargs
            )
            target = output_path_for(
                item,
                out_path,
                preserve_structure=settings.preserve_structure,
                overwrite=settings.overwrite,
                used=used,
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "w", encoding="utf-8") as fh:
                fh.write(converted.markdown)
            result.converted += 1
            log(f"OK       {item.source}  ->  {target}")
        except UnsupportedFormatException:
            result.skipped += 1
            log(f"SKIPPED  {item.source}  (unsupported file type)")
        except Exception as exc:  # one bad file must not stop the batch
            result.failed += 1
            detail = str(exc).strip().splitlines()
            log(f"FAILED   {item.source}  ({type(exc).__name__}: {detail[0] if detail else ''})")
        progress(index, total)

    log(
        f"Done: {result.converted} converted, {result.skipped} skipped, "
        f"{result.failed} failed."
    )
    return result
