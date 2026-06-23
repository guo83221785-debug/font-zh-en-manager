from __future__ import annotations

import ctypes
from functools import lru_cache
import json
import logging
import queue
import re
import subprocess
import sys
import threading
import traceback
from dataclasses import asdict, dataclass
from pathlib import Path
from tkinter import BOTH, END, LEFT, X, StringVar, Tk, filedialog, messagebox, ttk
import tkinter as tk
import tkinter.font as tkfont

from fontTools.ttLib import TTCollection, TTFont

try:
    from pypinyin import Style, lazy_pinyin
except Exception:
    Style = None
    lazy_pinyin = None


APP_TITLE = "\u8f7b\u91cf\u5b57\u4f53\u7ba1\u7406\u5de5\u5177"
DATA_FILE = Path(__file__).with_name("font_manager_data.json")
LOG_FILE = Path(__file__).with_name("font_manager_error.log")
FONT_EXTENSIONS = {".ttf", ".otf", ".ttc", ".otc"}
SYSTEM_FONT_FOLDER = Path(r"C:\Windows\Fonts")
SOURCE_USER = "\u81ea\u9009\u5b57\u4f53"
SOURCE_SYSTEM = "\u7cfb\u7edf\u5b57\u4f53"
SOURCE_ALL = "\u5168\u90e8\u6765\u6e90"
PREVIEW_TEXT = "\u4eba\u95f4\u4e07\u4e8b\u81ea\u6709\u6e29\u67d4\u5f52\u671f / Hello 123"
DISPLAY_LIMIT = 500
TREE_INSERT_BATCH_SIZE = 100
PINYIN_AVAILABLE = lazy_pinyin is not None
CATEGORY_ALL = "\u5168\u90e8\u98ce\u683c"
CATEGORIES = [
    "\u672a\u5206\u7c7b",
    "\u9ed1\u4f53",
    "\u5b8b\u4f53",
    "\u4eff\u5b8b",
    "\u6977\u4f53",
    "\u5706\u4f53",
    "\u4e66\u6cd5",
    "\u624b\u5199",
    "\u5361\u901a",
    "\u6807\u9898",
    "\u88c5\u9970",
    "\u7b49\u5bbd",
]

FR_PRIVATE = 0x10
FR_NOT_ENUM = 0x20
HWND_BROADCAST = 0xFFFF
WM_FONTCHANGE = 0x001D
SMTO_ABORTIFHUNG = 0x0002


def setup_logging() -> None:
    logging.basicConfig(
        filename=LOG_FILE,
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        encoding="utf-8",
    )
    logging.info("Application started. Python=%s Platform=%s", sys.version.replace("\n", " "), sys.platform)

    def thread_exception_hook(args) -> None:
        logging.error(
            "Background thread crashed: %s",
            args.thread.name if args.thread else "unknown",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    threading.excepthook = thread_exception_hook


def log_exception(message: str) -> None:
    logging.exception(message)


def log_text(message: str) -> None:
    logging.info(message)


@dataclass
class FontRecord:
    chinese_name: str
    english_name: str
    style: str
    postscript_name: str
    file_name: str
    path: str
    face_index: int
    category: str = ""
    category_manual: bool = False
    family_key: str = ""
    source: str = SOURCE_USER

    @property
    def display_name(self) -> str:
        return self.chinese_name or self.english_name or self.postscript_name or self.file_name

    def searchable_text(self) -> str:
        return build_search_index(self)


@dataclass
class SearchEntry:
    record: FontRecord
    index: str
    display_key: str
    name_indexes: tuple[str, ...]
    file_key: str
    path_key: str


def compact_text(text: str) -> str:
    return "".join(char for char in text.casefold() if char.isalnum() or "\u4e00" <= char <= "\u9fff")


def split_words(text: str) -> list[str]:
    words: list[str] = []
    current = []
    previous = ""

    for char in text:
        if char.isalnum() or "\u4e00" <= char <= "\u9fff":
            if previous and char.isupper() and (previous.islower() or previous.isdigit()):
                words.append("".join(current))
                current = [char]
            else:
                current.append(char)
            previous = char
        else:
            if current:
                words.append("".join(current))
                current = []
            previous = ""

    if current:
        words.append("".join(current))
    return [word for word in words if word]


def acronym_from_words(text: str) -> str:
    words = split_words(text)
    return "".join(word[0] for word in words if word).casefold()


def pinyin_variants(text: str) -> list[str]:
    if not PINYIN_AVAILABLE or not any("\u4e00" <= char <= "\u9fff" for char in text):
        return []

    full = lazy_pinyin(text, errors=lambda chars: list(chars))
    initials = lazy_pinyin(text, style=Style.FIRST_LETTER, errors=lambda chars: list(chars))
    return [
        "".join(full),
        "".join(initials),
        " ".join(full),
        " ".join(initials),
    ]


def search_variants(text: str) -> set[str]:
    variants: set[str] = set()
    if not text:
        return variants

    variants.add(text.casefold())
    variants.add(compact_text(text))
    variants.add(acronym_from_words(text))
    for word in split_words(text):
        variants.add(word.casefold())
        variants.add(compact_text(word))
    for pinyin in pinyin_variants(text):
        variants.add(pinyin.casefold())
        variants.add(compact_text(pinyin))
    return {variant for variant in variants if variant}


def build_search_index(record: FontRecord) -> str:
    fields = (
        record.chinese_name,
        record.english_name,
        record.style,
        record.postscript_name,
        record.category,
        record.file_name,
        Path(record.file_name).stem,
        record.path,
    )
    return build_search_index_cached(fields)


@lru_cache(maxsize=50000)
def build_search_index_cached(fields: tuple[str, ...]) -> str:
    variants: set[str] = set()
    for field in fields:
        variants.update(search_variants(field))
    return " ".join(sorted(variants))


def record_search_score(record: FontRecord, query: str) -> int:
    query_compact = compact_text(query)
    query_folded = query.casefold().strip()
    if not query_compact and not query_folded:
        return 1000

    names = [record.chinese_name, record.english_name, record.postscript_name, record.category, Path(record.file_name).stem]
    display = record.display_name
    score = 900

    for name in names:
        name_compact = compact_text(name)
        if query_compact and query_compact == name_compact:
            score = min(score, 0)
        elif query_compact and name_compact.startswith(query_compact):
            score = min(score, 10)
        elif query_compact and query_compact in name_compact:
            score = min(score, 20)

        variants = search_variants(name)
        if query_compact and query_compact in variants:
            score = min(score, 30)
        elif query_folded and query_folded in variants:
            score = min(score, 35)

    if query_compact and query_compact in compact_text(record.file_name):
        score = min(score, 70)
    if query_compact and query_compact in compact_text(record.path):
        score = min(score, 90)

    return score + min(len(display), 80)


def query_tokens(query: str) -> list[str]:
    raw_parts: list[str] = []
    for chunk in query.split():
        raw_parts.extend(split_words(chunk) or [chunk])
    if not raw_parts:
        raw_parts = split_words(query) or [query]
    unique_parts: list[str] = []
    seen: set[str] = set()
    for part in raw_parts:
        normalized = part.casefold().strip()
        if normalized and normalized not in seen:
            unique_parts.append(normalized)
            seen.add(normalized)
    return unique_parts


def query_variants(token: str) -> set[str]:
    variants = {
        token.casefold(),
        compact_text(token),
    }
    for pinyin in pinyin_variants(token):
        variants.add(pinyin.casefold())
        variants.add(compact_text(pinyin))
    return {variant for variant in variants if variant}


def record_matches_query(record: FontRecord, query: str) -> bool:
    tokens = query_tokens(query)
    if not tokens:
        return True
    index = record.searchable_text()
    for token in tokens:
        variants = query_variants(token) or {token.casefold()}
        if not any(variant in index for variant in variants):
            return False
    return True


def build_search_entries(records: list[FontRecord]) -> list[SearchEntry]:
    entries: list[SearchEntry] = []
    for record in records:
        name_fields = (
            record.chinese_name,
            record.english_name,
            record.postscript_name,
            record.category,
            Path(record.file_name).stem,
        )
        entries.append(
            SearchEntry(
            record=record,
            index=record.searchable_text(),
            display_key=record.display_name.casefold(),
            name_indexes=tuple(" ".join(sorted(search_variants(field))) for field in name_fields),
            file_key=record.file_name.casefold(),
            path_key=record.path.casefold(),
        )
        )
    return entries


def entry_matches_query(entry: SearchEntry, query: str) -> bool:
    tokens = query_tokens(query)
    if not tokens:
        return True
    for token in tokens:
        variants = query_variants(token) or {token.casefold()}
        if not any(variant in entry.index for variant in variants):
            return False
    return True


def entry_search_score(entry: SearchEntry, query: str) -> int:
    query_compact = compact_text(query)
    query_folded = query.casefold().strip()
    if not query_compact and not query_folded:
        return 1000

    score = 900
    for name_index in entry.name_indexes:
        if query_compact and f" {query_compact} " in f" {name_index} ":
            score = min(score, 20)
        elif query_folded and f" {query_folded} " in f" {name_index} ":
            score = min(score, 25)
        elif query_compact and query_compact in name_index:
            score = min(score, 35)

    if query_compact and query_compact in compact_text(entry.file_key):
        score = min(score, 70)
    if query_compact and query_compact in compact_text(entry.path_key):
        score = min(score, 90)

    return score + min(len(entry.display_key), 80)


def ui(text: str) -> str:
    return text


def decode_name_record(record) -> str:
    try:
        return record.toUnicode().strip()
    except Exception:
        try:
            return record.string.decode("utf-16-be", errors="ignore").strip()
        except Exception:
            return record.string.decode(errors="ignore").strip()


def is_chinese_name(record, text: str) -> bool:
    language_id = getattr(record, "langID", 0)
    return any("\u4e00" <= char <= "\u9fff" for char in text) or language_id in {
        0x0804,
        0x1004,
        0x0404,
        0x0C04,
        0x1404,
    }


def pick_name(font: TTFont, name_id: int, prefer_chinese: bool) -> str:
    if "name" not in font:
        return ""

    candidates: list[tuple[int, str]] = []
    for record in font["name"].names:
        if record.nameID != name_id:
            continue

        text = decode_name_record(record)
        if not text:
            continue

        chinese = is_chinese_name(record, text)
        score = 0 if chinese == prefer_chinese else 1
        if record.platformID == 3:
            score -= 1
        candidates.append((score, text))

    if not candidates:
        return ""

    candidates.sort(key=lambda item: (item[0], len(item[1])))
    return candidates[0][1]


def infer_category(*parts: str) -> str:
    text = compact_text(" ".join(part for part in parts if part))
    lowered = " ".join(part.casefold() for part in parts if part)

    rules = [
        ("\u4e66\u6cd5", ["\u4e66\u6cd5", "\u6bdb\u7b14", "\u884c\u4e66", "\u8349\u4e66", "\u96b6\u4e66", "\u7bc6", "calligraphy"]),
        ("\u624b\u5199", ["\u624b\u5199", "\u624b\u4e66", "\u7b14", "\u7b7e\u540d", "hand", "handwrite", "marker", "pen"]),
        ("\u5361\u901a", ["\u5361\u901a", "\u513f\u7ae5", "\u5a03\u5a03", "\u840c", "\u7ae5", "cartoon", "cute", "kids"]),
        ("\u9ed1\u4f53", ["\u9ed1", "hei", "gothic", "sans"]),
        ("\u5b8b\u4f53", ["\u5b8b", "song", "ming", "serif"]),
        ("\u4eff\u5b8b", ["\u4eff\u5b8b", "fangsong"]),
        ("\u6977\u4f53", ["\u6977", "kai"]),
        ("\u5706\u4f53", ["\u5706", "yuan", "rounded"]),
        ("\u7b49\u5bbd", ["\u7b49\u5bbd", "mono", "monospace", "code"]),
        ("\u6807\u9898", ["\u6807\u9898", "\u7279\u7c97", "\u5927\u9ed1", "display", "poster", "headline"]),
        ("\u88c5\u9970", ["\u827a", "\u7f8e", "\u9970", "\u521b\u610f", "decorative", "art"]),
    ]

    for category, keywords in rules:
        for keyword in keywords:
            normalized = compact_text(keyword)
            if normalized and normalized in text:
                return category
            if keyword.isascii() and keyword in lowered:
                return category
    return "\u672a\u5206\u7c7b"


FAMILY_WEIGHT_WORDS = [
    "thin",
    "extralight",
    "ultralight",
    "light",
    "regular",
    "medium",
    "demibold",
    "semibold",
    "bold",
    "extrabold",
    "ultrabold",
    "black",
    "heavy",
    "condensed",
    "extended",
    "narrow",
    "wide",
    "\u7ec6",
    "\u7ea4",
    "\u8f7b",
    "\u4e2d",
    "\u51c6",
    "\u7c97",
    "\u7279\u7c97",
    "\u8d85\u7c97",
    "\u5927",
    "\u5c0f",
    "\u6587\u672c\u7ec6",
    "\u6587\u672c\u4e2d",
    "\u6587\u672c\u4f53",
    "\u6587\u672c\u5927",
    "\u6587\u672c\u7c97",
    "\u6587\u672c",
]


def infer_family_key(*parts: str) -> str:
    candidates = [part for part in parts if part]
    for part in candidates:
        cleaned = part.casefold()
        cleaned = re.sub(r"\.(ttf|otf|ttc|otc)$", "", cleaned)
        cleaned = re.sub(r"[_\-\s]+", "", cleaned)
        cleaned = re.sub(r"(regular|medium|demibold|semibold|bold|light|black|heavy|thin|condensed|extended|narrow|wide)$", "", cleaned)
        for word in FAMILY_WEIGHT_WORDS:
            cleaned = cleaned.replace(compact_text(word), "")
        cleaned = compact_text(cleaned)
        if cleaned:
            return cleaned
    return ""


def read_font_record(path: Path, font: TTFont, face_index: int) -> FontRecord:
    family_zh = pick_name(font, 1, prefer_chinese=True)
    family_en = pick_name(font, 1, prefer_chinese=False)
    subfamily_zh = pick_name(font, 2, prefer_chinese=True)
    subfamily_en = pick_name(font, 2, prefer_chinese=False)
    full_zh = pick_name(font, 4, prefer_chinese=True)
    full_en = pick_name(font, 4, prefer_chinese=False)
    postscript = pick_name(font, 6, prefer_chinese=False)
    chinese_name = full_zh or family_zh
    english_name = full_en or family_en
    style = subfamily_zh or subfamily_en
    category = infer_category(chinese_name, english_name, style, postscript, path.name)
    family_key = infer_family_key(family_zh, family_en, chinese_name, english_name, postscript, path.name)

    return FontRecord(
        chinese_name=chinese_name,
        english_name=english_name,
        style=style,
        postscript_name=postscript,
        file_name=path.name,
        path=str(path),
        face_index=face_index,
        category=category,
        family_key=family_key,
    )


def scan_font_file(path: Path) -> list[FontRecord]:
    records: list[FontRecord] = []
    suffix = path.suffix.lower()

    if suffix in {".ttc", ".otc"}:
        collection = TTCollection(str(path), lazy=True)
        try:
            for index, font in enumerate(collection.fonts):
                records.append(read_font_record(path, font, index))
        finally:
            collection.close()
    else:
        font = TTFont(str(path), lazy=True)
        try:
            records.append(read_font_record(path, font, 0))
        finally:
            font.close()

    return records


def iter_font_files(folders: list[str]):
    seen: set[Path] = set()
    for folder in folders:
        root = Path(folder)
        if not root.exists():
            yield None
            continue

        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in FONT_EXTENSIONS:
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            yield path


def scan_folders(folders: list[str], progress=None, source: str = SOURCE_USER) -> tuple[list[FontRecord], int]:
    records: list[FontRecord] = []
    failures = 0
    scanned_files = 0

    for path in iter_font_files(folders):
        if path is None:
            failures += 1
            continue

        scanned_files += 1
        if progress and scanned_files % 25 == 0:
            progress(scanned_files, len(records), failures)

        try:
            file_records = scan_font_file(path)
            for record in file_records:
                record.source = source
            records.extend(file_records)
        except Exception as exc:
            failures += 1
            logging.exception("Failed to scan font file: %s (%s)", path, exc)

    normalize_family_categories(records)
    records.sort(key=lambda item: (item.display_name.casefold(), item.file_name.casefold(), item.face_index))
    if progress:
        progress(scanned_files, len(records), failures)
    return records, failures


def normalize_family_categories(records: list[FontRecord]) -> None:
    grouped: dict[str, list[FontRecord]] = {}
    for record in records:
        key = infer_family_key(
            record.chinese_name,
            record.english_name,
            record.postscript_name,
            record.file_name,
        )
        record.family_key = key
        if key:
            grouped.setdefault(key, []).append(record)

    for group in grouped.values():
        manual_categories = [record.category for record in group if record.category_manual and record.category]
        auto_categories = [
            record.category
            for record in group
            if record.category and record.category != "\u672a\u5206\u7c7b"
        ]
        category = manual_categories[0] if manual_categories else (auto_categories[0] if auto_categories else "")
        if not category:
            continue
        for record in group:
            if not record.category_manual:
                record.category = category


def load_data() -> tuple[list[str], bool, list[FontRecord]]:
    if not DATA_FILE.exists():
        return [], False, []

    try:
        raw = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        folders = [folder for folder in raw.get("folders", []) if isinstance(folder, str)]
        system_fonts_enabled = bool(raw.get("system_fonts_enabled", False))
        system_folder_text = str(SYSTEM_FONT_FOLDER)
        if system_folder_text in folders:
            folders = [folder for folder in folders if folder != system_folder_text]
            system_fonts_enabled = True
        records = []
        for item in raw.get("records", []):
            if isinstance(item, dict):
                source = item.get("source")
                if not source:
                    path_text = item.get("path", "")
                    source = SOURCE_SYSTEM if path_text.casefold().startswith(system_folder_text.casefold()) else SOURCE_USER
                item["source"] = source
                item.setdefault(
                    "category",
                    infer_category(
                        item.get("chinese_name", ""),
                        item.get("english_name", ""),
                        item.get("style", ""),
                        item.get("postscript_name", ""),
                        item.get("file_name", ""),
                    ),
                )
                item.setdefault("category_manual", False)
                item["family_key"] = infer_family_key(
                    item.get("chinese_name", ""),
                    item.get("english_name", ""),
                    item.get("postscript_name", ""),
                    item.get("file_name", ""),
                )
                records.append(FontRecord(**item))
        normalize_family_categories(records)
        return folders, system_fonts_enabled, records
    except Exception:
        log_exception("Failed to load data file.")
        return [], False, []


def save_data(folders: list[str], records: list[FontRecord], system_fonts_enabled: bool = False) -> None:
    payload = {
        "folders": folders,
        "system_fonts_enabled": system_fonts_enabled,
        "records": [asdict(record) for record in records],
    }
    try:
        DATA_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        log_exception("Failed to save data file.")
        raise


class TemporaryFontLoader:
    def __init__(self) -> None:
        self._loaded: set[str] = set()
        self._available = sys.platform.startswith("win")

    def load(self, path: str) -> bool:
        if not self._available:
            return False

        normalized = str(Path(path))
        if normalized in self._loaded:
            return True

        try:
            result = ctypes.windll.gdi32.AddFontResourceExW(normalized, FR_PRIVATE | FR_NOT_ENUM, 0)
        except Exception:
            log_exception(f"Failed to temporarily load font: {normalized}")
            return False

        if result <= 0:
            return False

        self._loaded.add(normalized)
        try:
            ctypes.windll.user32.SendMessageTimeoutW(
                HWND_BROADCAST,
                WM_FONTCHANGE,
                0,
                0,
                SMTO_ABORTIFHUNG,
                200,
                None,
            )
        except Exception:
            log_exception("Failed to broadcast WM_FONTCHANGE after temporary font load.")
            pass
        return True

    def unload_all(self) -> None:
        if not self._available:
            return

        for path in list(self._loaded):
            try:
                ctypes.windll.gdi32.RemoveFontResourceExW(path, FR_PRIVATE | FR_NOT_ENUM, 0)
            except Exception:
                log_exception(f"Failed to unload temporary font: {path}")
                pass
        self._loaded.clear()


class FontManagerApp:
    def __init__(self, root: Tk) -> None:
        self.root = root
        self.root.report_callback_exception = self.report_callback_exception
        self.root.title(APP_TITLE)
        self.root.geometry("1180x720")
        self.root.minsize(920, 560)

        self.folders, self.system_fonts_enabled, self.records = load_data()
        self.search_entries = build_search_entries(self.records)
        self.filtered_records: list[FontRecord] = []
        self.record_by_iid: dict[str, FontRecord] = {}
        self.selected_record: FontRecord | None = None
        self.is_scanning = False
        self.filter_after_id: str | None = None
        self.insert_after_id: str | None = None
        self.result_queue: queue.Queue = queue.Queue()
        self.font_loader = TemporaryFontLoader()
        self.current_preview_font = tkfont.Font(size=24)

        self.search_var = StringVar()
        self.preview_var = StringVar(value=PREVIEW_TEXT)
        self.status_var = StringVar()
        self.folder_var = StringVar()
        self.category_filter_var = StringVar(value=CATEGORY_ALL)
        self.source_filter_var = StringVar(value=SOURCE_ALL)
        self.selected_category_var = StringVar(value=CATEGORIES[0])

        self._build_ui()
        self._bind_events()
        self.refresh_folder_label()
        self.apply_filter()
        if PINYIN_AVAILABLE:
            self.set_status(f"\u5df2\u8f7d\u5165 {len(self.records)} \u6761\u5b57\u4f53\u8bb0\u5f55\uff0c\u5df2\u542f\u7528\u62fc\u97f3\u548c\u7f29\u5199\u641c\u7d22\u3002")
        else:
            self.set_status(f"\u5df2\u8f7d\u5165 {len(self.records)} \u6761\u5b57\u4f53\u8bb0\u5f55\uff0c\u672a\u5b89\u88c5 pypinyin\uff0c\u62fc\u97f3\u641c\u7d22\u4e0d\u53ef\u7528\u3002")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def report_callback_exception(self, exc_type, exc_value, exc_traceback) -> None:
        logging.error(
            "Tk callback crashed.",
            exc_info=(exc_type, exc_value, exc_traceback),
        )
        messagebox.showerror(APP_TITLE, "\u7a0b\u5e8f\u9047\u5230\u9519\u8bef\uff0c\u5df2\u5199\u5165\u62a5\u9519\u6587\u4ef6\u3002")

    def _build_ui(self) -> None:
        toolbar = ttk.Frame(self.root, padding=(10, 8))
        toolbar.pack(fill=X)

        self.add_button = ttk.Button(toolbar, text="\u6dfb\u52a0\u5b57\u4f53\u6587\u4ef6\u5939", command=self.add_folder)
        self.add_button.pack(side=LEFT)
        self.add_system_button = ttk.Button(toolbar, text="\u6dfb\u52a0\u7cfb\u7edf\u5b57\u4f53", command=self.add_system_fonts)
        self.add_system_button.pack(side=LEFT, padx=(8, 0))
        self.refresh_button = ttk.Button(toolbar, text="\u5237\u65b0\u626b\u63cf", command=self.refresh_scan)
        self.refresh_button.pack(side=LEFT, padx=(8, 0))
        ttk.Button(toolbar, text="\u91cd\u65b0\u5206\u7c7b", command=self.reclassify_records).pack(side=LEFT, padx=(8, 0))
        ttk.Button(toolbar, text="\u6253\u5f00\u6240\u5728\u4f4d\u7f6e", command=self.open_selected_location).pack(side=LEFT, padx=(8, 0))
        ttk.Button(toolbar, text="\u590d\u5236\u6587\u4ef6\u8def\u5f84", command=self.copy_selected_path).pack(side=LEFT, padx=(8, 0))
        ttk.Button(toolbar, text="\u6253\u5f00\u62a5\u9519\u6587\u4ef6", command=self.open_log_file).pack(side=LEFT, padx=(8, 0))

        ttk.Label(toolbar, text="\u641c\u7d22").pack(side=LEFT, padx=(18, 6))
        search_entry = ttk.Entry(toolbar, textvariable=self.search_var, width=32)
        search_entry.pack(side=LEFT)

        main = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        main.pack(fill=BOTH, expand=True, padx=10, pady=(0, 8))

        left = ttk.Frame(main)
        right = ttk.Frame(main, padding=(10, 0, 0, 0))
        main.add(left, weight=4)
        main.add(right, weight=2)

        columns = ("source", "category", "chinese_name", "english_name", "style", "file_name", "path")
        self.tree = ttk.Treeview(left, columns=columns, show="headings", selectmode="browse")
        self.tree.heading("source", text="\u6765\u6e90")
        self.tree.heading("category", text="\u98ce\u683c")
        self.tree.heading("chinese_name", text="\u4e2d\u6587\u540d")
        self.tree.heading("english_name", text="\u82f1\u6587\u540d")
        self.tree.heading("style", text="\u6837\u5f0f")
        self.tree.heading("file_name", text="\u6587\u4ef6\u540d")
        self.tree.heading("path", text="\u8def\u5f84")
        self.tree.column("source", width=90, minwidth=80)
        self.tree.column("category", width=80, minwidth=70)
        self.tree.column("chinese_name", width=170, minwidth=120)
        self.tree.column("english_name", width=170, minwidth=120)
        self.tree.column("style", width=90, minwidth=70)
        self.tree.column("file_name", width=150, minwidth=100)
        self.tree.column("path", width=360, minwidth=200)

        y_scroll = ttk.Scrollbar(left, orient=tk.VERTICAL, command=self.tree.yview)
        x_scroll = ttk.Scrollbar(left, orient=tk.HORIZONTAL, command=self.tree.xview)
        self.tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)

        control_frame = ttk.LabelFrame(right, text="\u5206\u7c7b\u4e0e\u5b57\u4f53\u5e93", padding=(8, 6))
        control_frame.pack(fill=X, pady=(0, 12))

        ttk.Label(control_frame, text="\u7b5b\u9009\u98ce\u683c").grid(row=0, column=0, sticky="w")
        self.category_filter_combo = ttk.Combobox(
            control_frame,
            textvariable=self.category_filter_var,
            values=[CATEGORY_ALL] + CATEGORIES,
            state="readonly",
            width=18,
        )
        self.category_filter_combo.grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=(0, 6))

        ttk.Label(control_frame, text="\u7b5b\u9009\u6765\u6e90").grid(row=1, column=0, sticky="w")
        self.source_filter_combo = ttk.Combobox(
            control_frame,
            textvariable=self.source_filter_var,
            values=[SOURCE_ALL, SOURCE_USER, SOURCE_SYSTEM],
            state="readonly",
            width=18,
        )
        self.source_filter_combo.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=(0, 6))

        ttk.Label(control_frame, text="\u9009\u4e2d\u5206\u7c7b").grid(row=2, column=0, sticky="w")
        self.selected_category_combo = ttk.Combobox(
            control_frame,
            textvariable=self.selected_category_var,
            values=CATEGORIES,
            state="readonly",
            width=18,
        )
        self.selected_category_combo.grid(row=2, column=1, sticky="ew", padx=(8, 0), pady=(0, 6))
        ttk.Button(control_frame, text="\u4fdd\u5b58\u6807\u6ce8", command=self.save_selected_category).grid(row=2, column=2, sticky="ew", padx=(8, 0), pady=(0, 6))
        ttk.Button(control_frame, text="\u53ea\u770b\u540c\u7ec4", command=self.show_selected_family).grid(row=3, column=2, sticky="ew", padx=(8, 0), pady=(0, 6))

        ttk.Label(control_frame, text="\u5b57\u4f53\u5e93").grid(row=4, column=0, sticky="nw")
        ttk.Label(control_frame, textvariable=self.folder_var, wraplength=360, foreground="#555555").grid(row=4, column=1, columnspan=2, sticky="ew", padx=(8, 0))
        control_frame.columnconfigure(1, weight=1)

        ttk.Label(right, text="\u9884\u89c8\u6587\u672c").pack(anchor="w")
        ttk.Entry(right, textvariable=self.preview_var).pack(fill=X, pady=(4, 12))

        self.preview_label = tk.Label(
            right,
            text=self.preview_var.get(),
            anchor="center",
            justify="center",
            bg="white",
            relief="solid",
            bd=1,
            wraplength=360,
            height=5,
            font=self.current_preview_font,
        )
        self.preview_label.pack(fill=X, pady=(0, 16))

        ttk.Label(right, text="\u5b57\u4f53\u4fe1\u606f").pack(anchor="w")
        self.detail_text = tk.Text(right, height=12, wrap="word", relief="solid", bd=1)
        self.detail_text.pack(fill=BOTH, expand=True, pady=(4, 0))
        self.detail_text.configure(state="disabled")

        status = ttk.Frame(self.root, padding=(10, 0, 10, 8))
        status.pack(fill=X)
        ttk.Label(status, textvariable=self.status_var).pack(side=LEFT, fill=X, expand=True)

    def _bind_events(self) -> None:
        self.search_var.trace_add("write", lambda *_: self.schedule_filter())
        self.category_filter_var.trace_add("write", lambda *_: self.schedule_filter())
        self.source_filter_var.trace_add("write", lambda *_: self.schedule_filter())
        self.preview_var.trace_add("write", lambda *_: self.update_preview())
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<Double-1>", lambda _event: self.open_selected_location())

    def set_status(self, text: str) -> None:
        self.status_var.set(text)

    def set_scanning_state(self, scanning: bool) -> None:
        self.is_scanning = scanning
        state = "disabled" if scanning else "normal"
        self.add_button.configure(state=state)
        self.add_system_button.configure(state=state)
        self.refresh_button.configure(state=state)

    def refresh_folder_label(self) -> None:
        lines = []
        if self.folders:
            lines.extend(f"{SOURCE_USER}: {folder}" for folder in self.folders)
        if self.system_fonts_enabled:
            lines.append(f"{SOURCE_SYSTEM}: {SYSTEM_FONT_FOLDER}")
        if lines:
            self.folder_var.set("\n".join(lines))
        else:
            self.folder_var.set("\u5c1a\u672a\u6dfb\u52a0\u5b57\u4f53\u5e93\u3002\u70b9\u51fb\u201c\u6dfb\u52a0\u5b57\u4f53\u6587\u4ef6\u5939\u201d\u5f00\u59cb\u3002")

    def add_folder(self) -> None:
        if self.is_scanning:
            return

        folder = filedialog.askdirectory(title="\u9009\u62e9\u5b57\u4f53\u6587\u4ef6\u5939")
        if not folder:
            return

        normalized = str(Path(folder))
        if normalized not in self.folders:
            self.folders.append(normalized)
            save_data(self.folders, self.records, self.system_fonts_enabled)
            self.refresh_folder_label()
        self.refresh_scan()

    def add_system_fonts(self) -> None:
        if self.is_scanning:
            return
        if not SYSTEM_FONT_FOLDER.exists():
            messagebox.showwarning(APP_TITLE, "\u672a\u627e\u5230\u7cfb\u7edf\u5b57\u4f53\u76ee\u5f55 C:\\Windows\\Fonts\u3002")
            return

        if not self.system_fonts_enabled:
            self.system_fonts_enabled = True
            save_data(self.folders, self.records, self.system_fonts_enabled)
            self.refresh_folder_label()
            self.set_status("\u5df2\u6dfb\u52a0\u7cfb\u7edf\u5b57\u4f53\u76ee\u5f55\uff0c\u6b63\u5728\u626b\u63cf...")
        else:
            self.set_status("\u7cfb\u7edf\u5b57\u4f53\u76ee\u5f55\u5df2\u5728\u5b57\u4f53\u5e93\u4e2d\uff0c\u6b63\u5728\u5237\u65b0...")
        self.refresh_scan()

    def refresh_scan(self) -> None:
        if self.is_scanning:
            return
        if not self.folders and not self.system_fonts_enabled:
            messagebox.showinfo(APP_TITLE, "\u8bf7\u5148\u6dfb\u52a0\u5b57\u4f53\u6587\u4ef6\u5939\u3002")
            return

        self.set_scanning_state(True)
        self.set_status("\u6b63\u5728\u540e\u53f0\u626b\u63cf\u5b57\u4f53\u6587\u4ef6\uff0c\u754c\u9762\u53ef\u7ee7\u7eed\u64cd\u4f5c...")

        def progress(scanned: int, records: int, failures: int) -> None:
            self.result_queue.put(("progress", scanned, records, failures))

        def worker() -> None:
            try:
                log_text(f"Scan started. folders={self.folders} system={self.system_fonts_enabled}")
                records, failures = scan_folders(list(self.folders), progress=progress, source=SOURCE_USER)
                if self.system_fonts_enabled:
                    system_records, system_failures = scan_folders([str(SYSTEM_FONT_FOLDER)], progress=progress, source=SOURCE_SYSTEM)
                    records.extend(system_records)
                    failures += system_failures
                    normalize_family_categories(records)
                    records.sort(key=lambda item: (item.display_name.casefold(), item.file_name.casefold(), item.face_index))
                log_text(f"Scan finished. records={len(records)} failures={failures}")
                self.result_queue.put(("done", records, failures))
            except Exception as exc:
                log_exception("Scan worker crashed.")
                self.result_queue.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()
        self.root.after(100, self.process_scan_queue)

    def reclassify_records(self) -> None:
        auto_count = sum(1 for record in self.records if not record.category_manual)
        manual_count = len(self.records) - auto_count
        confirmed = messagebox.askyesno(
            APP_TITLE,
            f"\u786e\u5b9a\u8981\u91cd\u65b0\u5206\u7c7b\u5417\uff1f\n\n"
            f"\u5c06\u91cd\u65b0\u8ba1\u7b97 {auto_count} \u6761\u975e\u4eba\u5de5\u6807\u6ce8\u8bb0\u5f55\u3002\n"
            f"{manual_count} \u6761\u4eba\u5de5\u6807\u6ce8\u4f1a\u4fdd\u7559\uff0c\u4e0d\u4f1a\u88ab\u8986\u76d6\u3002",
        )
        if not confirmed:
            self.set_status("\u5df2\u53d6\u6d88\u91cd\u65b0\u5206\u7c7b\u3002")
            return

        for record in self.records:
            if record.category_manual:
                continue
            record.category = infer_category(
                record.chinese_name,
                record.english_name,
                record.style,
                record.postscript_name,
                record.file_name,
            )
        normalize_family_categories(self.records)
        self.search_entries = build_search_entries(self.records)
        save_data(self.folders, self.records, self.system_fonts_enabled)
        self.apply_filter()
        self.set_status(f"\u5df2\u91cd\u65b0\u5206\u7c7b {len(self.records)} \u6761\u5b57\u4f53\u8bb0\u5f55\u3002")

    def process_scan_queue(self) -> None:
        try:
            while True:
                message = self.result_queue.get_nowait()
                kind = message[0]
                if kind == "progress":
                    _, scanned, records, failures = message
                    self.set_status(f"\u6b63\u5728\u626b\u63cf\uff1a{scanned} \u4e2a\u6587\u4ef6\uff0c{records} \u6761\u8bb0\u5f55\uff0c{failures} \u4e2a\u5931\u8d25\u3002")
                elif kind == "done":
                    _, records, failures = message
                    self.records = records
                    self.search_entries = build_search_entries(self.records)
                    save_data(self.folders, self.records, self.system_fonts_enabled)
                    self.apply_filter()
                    self.set_scanning_state(False)
                    self.set_status(f"\u626b\u63cf\u5b8c\u6210\uff1a{len(records)} \u6761\u5b57\u4f53\u8bb0\u5f55\uff0c{failures} \u4e2a\u6587\u4ef6\u6216\u6587\u4ef6\u5939\u8bfb\u53d6\u5931\u8d25\u3002")
                    return
                elif kind == "error":
                    _, error_text = message
                    self.set_scanning_state(False)
                    log_text(f"Scan failed in UI queue. error={error_text}")
                    messagebox.showerror(APP_TITLE, f"\u626b\u63cf\u5931\u8d25\uff1a{error_text}")
                    self.set_status("\u626b\u63cf\u5931\u8d25\u3002")
                    return
        except queue.Empty:
            pass

        if self.is_scanning:
            self.root.after(100, self.process_scan_queue)

    def schedule_filter(self) -> None:
        if self.filter_after_id is not None:
            self.root.after_cancel(self.filter_after_id)
        self.filter_after_id = self.root.after(250, self.apply_filter)

    def apply_filter(self) -> None:
        self.filter_after_id = None
        query = self.search_var.get().strip()
        category_filter = self.category_filter_var.get()
        source_filter = self.source_filter_var.get()
        entries = self.search_entries
        if source_filter and source_filter != SOURCE_ALL:
            entries = [entry for entry in entries if entry.record.source == source_filter]
        if category_filter and category_filter != CATEGORY_ALL:
            entries = [entry for entry in entries if entry.record.category == category_filter]

        family_mode = query.casefold().startswith("family:")
        if family_mode:
            family_query = query.split(":", 1)[1].strip()
            self.filtered_records = [
                entry.record
                for entry in entries
                if entry.record.family_key == family_query
            ]
            self.filtered_records.sort(key=lambda record: record.display_name.casefold())
        elif query:
            matched_entries = [
                (entry_search_score(entry, query), entry)
                for entry in entries
                if entry_matches_query(entry, query)
            ]
            matched_entries.sort(key=lambda item: (item[0], item[1].display_key))
            self.filtered_records = [entry.record for _, entry in matched_entries]
        else:
            self.filtered_records = [entry.record for entry in entries]

        if self.insert_after_id is not None:
            self.root.after_cancel(self.insert_after_id)
            self.insert_after_id = None
        self.tree.delete(*self.tree.get_children())
        self.record_by_iid = {}
        self.tree.selection_remove(self.tree.selection())
        self.tree.yview_moveto(0)
        self.tree.xview_moveto(0)
        visible_records = self.filtered_records[:DISPLAY_LIMIT]
        self.insert_tree_rows(visible_records, 0)

        extra = len(self.filtered_records) - len(visible_records)
        if extra > 0:
            self.set_status(f"\u663e\u793a {len(visible_records)} / {len(self.filtered_records)} \u6761\u5339\u914d\u8bb0\u5f55\uff0c\u8bf7\u7ee7\u7eed\u8f93\u5165\u5173\u952e\u8bcd\u7f29\u5c0f\u8303\u56f4\u3002")
        else:
            self.set_status(f"\u663e\u793a {len(self.filtered_records)} / {len(self.records)} \u6761\u5b57\u4f53\u8bb0\u5f55\u3002")

    def insert_tree_rows(self, records: list[FontRecord], start_index: int) -> None:
        end_index = min(start_index + TREE_INSERT_BATCH_SIZE, len(records))
        for index in range(start_index, end_index):
            record = records[index]
            iid = str(id(record))
            self.record_by_iid[iid] = record
            self.tree.insert(
                "",
                END,
                iid=iid,
                values=(record.source, record.category, record.chinese_name, record.english_name, record.style, record.file_name, record.path),
            )

        if end_index < len(records):
            self.insert_after_id = self.root.after(1, lambda: self.insert_tree_rows(records, end_index))
        else:
            self.insert_after_id = None

    def on_select(self, _event=None) -> None:
        selection = self.tree.selection()
        if not selection:
            self.selected_record = None
            self.update_details()
            self.update_preview()
            return

        record = self.record_by_iid.get(selection[0])
        if not record:
            return
        self.selected_record = record
        self.selected_category_var.set(self.selected_record.category or CATEGORIES[0])
        self.update_details()
        self.update_preview()

    def update_details(self) -> None:
        record = self.selected_record
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", END)

        if record:
            family_count = sum(1 for item in self.records if record.family_key and item.family_key == record.family_key)
            info = [
                f"\u98ce\u683c\uff1a{record.category or '-'}",
                f"\u6765\u6e90\uff1a{record.source or '-'}",
                f"\u5206\u7c7b\u6765\u6e90\uff1a{'\u4eba\u5de5\u6807\u6ce8' if record.category_manual else '\u81ea\u52a8\u63a8\u65ad'}",
                f"\u5bb6\u65cf\u7ec4\uff1a{record.family_key or '-'}",
                f"\u540c\u7ec4\u6570\u91cf\uff1a{family_count}",
                f"\u4e2d\u6587\u540d\uff1a{record.chinese_name or '-'}",
                f"\u82f1\u6587\u540d\uff1a{record.english_name or '-'}",
                f"\u6837\u5f0f\uff1a{record.style or '-'}",
                f"PostScript\uff1a{record.postscript_name or '-'}",
                f"\u96c6\u5408\u5e8f\u53f7\uff1a{record.face_index}",
                f"\u6587\u4ef6\u540d\uff1a{record.file_name}",
                f"\u8def\u5f84\uff1a{record.path}",
            ]
            self.detail_text.insert("1.0", "\n".join(info))

        self.detail_text.configure(state="disabled")

    def save_selected_category(self) -> None:
        record = self.selected_record
        if not record:
            messagebox.showinfo(APP_TITLE, "\u8bf7\u5148\u9009\u62e9\u4e00\u4e2a\u5b57\u4f53\u3002")
            return

        category = self.selected_category_var.get().strip() or CATEGORIES[0]
        if category not in CATEGORIES:
            category = CATEGORIES[0]

        family_key = record.family_key or infer_family_key(
            record.chinese_name,
            record.english_name,
            record.postscript_name,
            record.file_name,
        )
        changed_records = [
            item
            for item in self.records
            if family_key and item.family_key == family_key
        ]
        if not changed_records:
            changed_records = [record]

        for item in changed_records:
            item.category = category
            item.category_manual = True
        self.search_entries = build_search_entries(self.records)
        save_data(self.folders, self.records, self.system_fonts_enabled)
        self.apply_filter()
        self.selected_record = record
        self.root.after(50, lambda: self.select_record_in_tree(record))
        self.update_details()
        self.set_status(f"\u5df2\u4fdd\u5b58\u6807\u6ce8\uff1a{record.display_name} -> {category}\uff0c\u540c\u7ec4 {len(changed_records)} \u6761\u5df2\u540c\u6b65\u3002")
        names = "\n".join(item.display_name for item in changed_records[:12])
        more = "" if len(changed_records) <= 12 else f"\n... \u8fd8\u6709 {len(changed_records) - 12} \u6761"
        messagebox.showinfo(
            APP_TITLE,
            f"\u5df2\u540c\u6b65 {len(changed_records)} \u6761\u540c\u7ec4\u5b57\u4f53\u5230\u5206\u7c7b\uff1a{category}\n\n{names}{more}",
        )

    def show_selected_family(self) -> None:
        record = self.selected_record
        if not record:
            messagebox.showinfo(APP_TITLE, "\u8bf7\u5148\u9009\u62e9\u4e00\u4e2a\u5b57\u4f53\u3002")
            return
        if not record.family_key:
            messagebox.showinfo(APP_TITLE, "\u8fd9\u4e2a\u5b57\u4f53\u6ca1\u6709\u8bc6\u522b\u5230\u5bb6\u65cf\u7ec4\u3002")
            return
        self.category_filter_var.set(CATEGORY_ALL)
        self.search_var.set(f"family:{record.family_key}")

    def select_record_in_tree(self, record: FontRecord) -> None:
        target_iid = None
        for iid, item in self.record_by_iid.items():
            if item is record:
                target_iid = iid
                break
        if not target_iid:
            return
        self.tree.selection_set(target_iid)
        self.tree.focus(target_iid)
        self.tree.see(target_iid)

    def update_preview(self) -> None:
        text = self.preview_var.get() or PREVIEW_TEXT
        record = self.selected_record
        self.preview_label.configure(text=text)

        if not record:
            self.current_preview_font = tkfont.Font(size=24)
            self.preview_label.configure(font=self.current_preview_font)
            return

        loaded = self.font_loader.load(record.path)
        family_candidates = [
            record.chinese_name,
            record.english_name,
            record.postscript_name,
        ]

        for family in [name for name in family_candidates if name]:
            try:
                self.current_preview_font = tkfont.Font(family=family, size=24)
                self.preview_label.configure(font=self.current_preview_font)
                suffix = "\u5df2\u5c1d\u8bd5\u4e34\u65f6\u52a0\u8f7d\u9884\u89c8\u3002" if loaded else "\u4f7f\u7528\u53ef\u7528\u5b57\u4f53\u9884\u89c8\u3002"
                self.set_status(f"{record.display_name}\uff1a{suffix}")
                return
            except Exception:
                logging.exception("Failed to apply preview family '%s' for %s", family, record.path)
                continue

        self.current_preview_font = tkfont.Font(size=24)
        self.preview_label.configure(font=self.current_preview_font)
        self.set_status(f"{record.display_name}\uff1a\u9884\u89c8\u56de\u9000\u5230\u7cfb\u7edf\u9ed8\u8ba4\u5b57\u4f53\u3002")

    def open_selected_location(self) -> None:
        record = self.selected_record
        if not record:
            messagebox.showinfo(APP_TITLE, "\u8bf7\u5148\u9009\u62e9\u4e00\u4e2a\u5b57\u4f53\u3002")
            return

        path = Path(record.path)
        if not path.exists():
            messagebox.showwarning(APP_TITLE, "\u5b57\u4f53\u6587\u4ef6\u4e0d\u5b58\u5728\uff0c\u53ef\u80fd\u5df2\u88ab\u79fb\u52a8\u6216\u5220\u9664\u3002")
            return

        if sys.platform.startswith("win"):
            try:
                if record.source == SOURCE_SYSTEM:
                    self.root.clipboard_clear()
                    self.root.clipboard_append(record.path)
                    subprocess.Popen(["explorer", "shell:fonts"])
                    self.set_status(f"\u5df2\u6253\u5f00\u7cfb\u7edf\u5b57\u4f53\u89c6\u56fe\uff0c\u5e76\u590d\u5236\u6587\u4ef6\u8def\u5f84\uff1a{record.path}")
                else:
                    subprocess.Popen(["explorer", f"/select,{path}"])
            except Exception:
                log_exception(f"Failed to open explorer for: {path}")
                messagebox.showerror(APP_TITLE, "\u6253\u5f00\u6240\u5728\u4f4d\u7f6e\u5931\u8d25\uff0c\u8bf7\u67e5\u770b\u62a5\u9519\u6587\u4ef6\u3002")
        else:
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            try:
                subprocess.Popen([opener, str(path.parent)])
            except Exception:
                log_exception(f"Failed to open folder for: {path}")
                messagebox.showerror(APP_TITLE, "\u6253\u5f00\u6240\u5728\u4f4d\u7f6e\u5931\u8d25\uff0c\u8bf7\u67e5\u770b\u62a5\u9519\u6587\u4ef6\u3002")

    def copy_selected_path(self) -> None:
        record = self.selected_record
        if not record:
            messagebox.showinfo(APP_TITLE, "\u8bf7\u5148\u9009\u62e9\u4e00\u4e2a\u5b57\u4f53\u3002")
            return

        self.root.clipboard_clear()
        self.root.clipboard_append(record.path)
        self.set_status(f"\u5df2\u590d\u5236\u8def\u5f84\uff1a{record.path}")

    def open_log_file(self) -> None:
        if not LOG_FILE.exists():
            LOG_FILE.write_text("", encoding="utf-8")

        try:
            if sys.platform.startswith("win"):
                subprocess.Popen(["notepad", str(LOG_FILE)])
            else:
                opener = "open" if sys.platform == "darwin" else "xdg-open"
                subprocess.Popen([opener, str(LOG_FILE)])
        except Exception:
            log_exception("Failed to open log file.")
            messagebox.showerror(APP_TITLE, f"\u62a5\u9519\u6587\u4ef6\u4f4d\u7f6e\uff1a{LOG_FILE}")

    def on_close(self) -> None:
        if self.is_scanning:
            if not messagebox.askyesno(APP_TITLE, "\u626b\u63cf\u8fd8\u5728\u8fdb\u884c\uff0c\u786e\u5b9a\u8981\u5173\u95ed\u5417\uff1f"):
                return
        save_data(self.folders, self.records, self.system_fonts_enabled)
        self.font_loader.unload_all()
        self.root.destroy()


def main() -> None:
    setup_logging()
    root = Tk()
    FontManagerApp(root)
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        setup_logging()
        log_exception("Application crashed at top level.")
        traceback.print_exc()
        raise
