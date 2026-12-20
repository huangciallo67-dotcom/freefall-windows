"""Local Windows shortcut and voice alias resolution."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import tempfile
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from .paths import bundled_aliases_path, is_frozen, resolve_aliases_path

try:
    from pypinyin import Style, lazy_pinyin
except ImportError:
    lazy_pinyin = None

_DEFAULTS = {
    "Limbus Company": ["边狱巴士", "林巴斯", "lemon bus", "lemon bus company"],
    "明日方舟": ["方舟", "每日方舟", "每日放舟"],
}
_CJK = re.compile(r"[\u3400-\u9fff]")
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class AppMatch:
    canonical_name: str
    matched_term: str
    path: str | None
    score: float
    second_score: float
    match_type: str
    ocr_candidates: tuple[str, ...]


@dataclass(frozen=True)
class _Features:
    norm_latin: str
    latin_tokens: tuple[str, ...]
    has_cjk: bool
    pinyin_syllables: tuple[str, ...]
    pinyin_joined: str


def _features(text):
    tokens = tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).lower()))
    norm = "".join(tokens)
    chinese = bool(_CJK.search(norm))
    syllables = ()
    if chinese:
        syllables = tuple(lazy_pinyin(norm, style=Style.NORMAL) if lazy_pinyin else norm)
    return _Features(norm, tokens, chinese, syllables, "".join(syllables))


def _directories():
    try:
        import winreg

        key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
            yield Path(os.path.expandvars(winreg.QueryValueEx(handle, "Desktop")[0]))
    except (ImportError, OSError):
        pass
    yield Path.home() / "Desktop"
    yield Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop"
    for var in ("APPDATA", "PROGRAMDATA"):
        if os.environ.get(var):
            yield Path(os.environ[var]) / "Microsoft/Windows/Start Menu/Programs"


def _ratio(a, b):
    return SequenceMatcher(None, a, b).ratio()


def _similarity(q, c):
    a, b = q.norm_latin, c.norm_latin
    if not a or not b:
        return None
    word = a in c.latin_tokens or b in q.latin_tokens
    if not word and min(len(a), len(b)) < 0.45 * max(len(a), len(b)):
        return None
    if q.has_cjk and c.has_cjk:
        qa, cb = q.pinyin_syllables, c.pinyin_syllables
        whole = _ratio(q.pinyin_joined, c.pinyin_joined)
        aligned = sum(_ratio(x, y) if x != y else 1 for x, y in zip(qa, cb)) / max(len(qa), len(cb))
        score = 0.6 * whole + 0.25 * aligned + 0.15 * _ratio(a, b)
        return min(0.97, score), "fuzzy_pinyin"
    if q.has_cjk != c.has_cjk and not set(a).intersection(b):
        return None
    bonus = 0.04 * (a[0] == b[0]) + 0.06 * (q.latin_tokens[0] == c.latin_tokens[0])
    bonus += 0.09 * (q.latin_tokens[-1] == c.latin_tokens[-1])
    bonus += 0.08 * (a in b or b in a)
    return min(0.96, _ratio(a, b) + bonus), "fuzzy_latin"


class AppIndex:
    MIN_SCORE = 0.72
    MIN_MARGIN = 0.06

    def __init__(self, aliases_path=None, scan_dirs=None):
        self.aliases_path = Path(aliases_path or resolve_aliases_path())
        self._dirs = tuple(map(Path, scan_dirs)) if scan_dirs is not None else None
        self._lock = threading.RLock()
        self._worker_lock = threading.Lock()
        self._worker = None
        self._shortcuts = None
        self._mtime = None

    def _stamp(self):
        try:
            return self.aliases_path.stat().st_mtime_ns
        except OSError:
            return None

    def _load(self):
        try:
            if not self.aliases_path.exists():
                self.aliases_path.parent.mkdir(parents=True, exist_ok=True)
                seed = bundled_aliases_path()
                content = (seed.read_text(encoding="utf-8") if is_frozen() and seed.is_file()
                           else json.dumps(_DEFAULTS, ensure_ascii=False, indent=2))
                with tempfile.NamedTemporaryFile("w", dir=self.aliases_path.parent,
                                                 encoding="utf-8", delete=False) as tmp:
                    tmp.write(content)
                try:
                    os.replace(tmp.name, self.aliases_path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
            data = json.loads(self.aliases_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not all(
                isinstance(v, list) and all(isinstance(x, str) for x in v) for v in data.values()
            ):
                raise ValueError("expected a mapping of names to string lists")
            return data
        except (OSError, ValueError) as exc:
            _LOG.warning("Cannot load %s, using default aliases: %s", self.aliases_path, exc)
            return _DEFAULTS

    def _rebuild(self):
        self._mtime = self._stamp()
        aliases = self._load()
        if self._mtime is None:
            self._mtime = self._stamp()
        names = {name.casefold(): name for name in self._shortcuts}
        self._aliases = {}
        for name, terms in aliases.items():
            canonical = names.get(name.casefold(), name)
            self._aliases.setdefault(canonical, []).extend(terms)
        self._terms = []
        for name in dict.fromkeys((*self._shortcuts, *self._aliases)):
            for term in dict.fromkeys((name, *self._aliases.get(name, ()))):
                self._terms.append((name, term, _features(term)))

    def refresh(self, force=True) -> dict[str, str]:
        with self._lock:
            if force or self._shortcuts is None:
                paths = {}
                for folder in dict.fromkeys(_directories() if self._dirs is None else self._dirs):
                    if not folder.is_dir():
                        continue
                    for dirpath, _, filenames in os.walk(
                        folder, onerror=lambda exc: _LOG.warning("Cannot scan %s: %s", exc.filename or folder, exc)
                    ):
                        for fname in filenames:
                            path = Path(dirpath) / fname
                            if path.suffix.lower() not in {".url", ".lnk"}:
                                continue
                            key = path.stem.casefold()
                            if not key.startswith(("uninstall", "卸载")):
                                paths.setdefault(key, path)
                self._shortcuts = {path.stem: str(path) for path in paths.values()}
                self._rebuild()
            return self._shortcuts.copy()

    def refresh_async(self) -> threading.Thread:
        with self._worker_lock:
            if not self._worker or not self._worker.is_alive():
                self._worker = threading.Thread(target=self.refresh, name="freefall-app-index", daemon=True)
                self._worker.start()
            return self._worker

    def get_shortcuts(self) -> dict[str, str]:
        return self.refresh(force=False)

    def resolve(self, query: str, *, min_score=MIN_SCORE, min_margin=MIN_MARGIN) -> AppMatch | None:
        with self._lock:
            if self._shortcuts is None:
                self.refresh()
            elif self._mtime != self._stamp():
                self._rebuild()
            q = _features(query)
            a = q.norm_latin
            if not a:
                return None
            short = re.fullmatch(r"[一-鿿]{1,2}|[a-z]{1,3}", a)
            best = {}
            for name, term, features in self._terms:
                if a == features.norm_latin:
                    indexed = term == name and name in self._shortcuts
                    score, kind = (1.0, "exact_index") if indexed else (0.99, "exact_alias")
                else:
                    pair = _similarity(q, features)
                    if not pair:
                        continue
                    score, kind = pair
                    if short and score < 0.92:
                        continue
                if name not in best or best[name][0] < score:
                    best[name] = score, term, kind
            if not best:
                return None
            ranked = sorted(best, key=lambda k: best[k][0], reverse=True)
            name = ranked[0]
            score, term, kind = best[name]
            second = best[ranked[1]][0] if len(ranked) > 1 else 0.0
            if score < min_score or score - second < min_margin:
                return None
            candidates = tuple(dict.fromkeys((name, term, *self._aliases.get(name, ()))))
            return AppMatch(name, term, self._shortcuts.get(name), score, second, kind, candidates)


_index = None
_index_lock = threading.Lock()


def get_app_index() -> AppIndex:
    global _index
    with _index_lock:
        if _index is None:
            _index = AppIndex()
        return _index


def warm_up_app_index_async() -> threading.Thread:
    return get_app_index().refresh_async()


def resolve_app_target(query: str) -> AppMatch | None:
    return get_app_index().resolve(query)
