#!/usr/bin/env python3
"""Adaptive EPUB + dusky_granite aligner and spoiler-free scene timeline compiler.

Uses the user's NVIDIA GeForce RTX 3050 Ti Laptop GPU via scoped temporary Vulkan/EGL
vendor manifests (zero system file changes, zero sudo) with automatic fallback to
Intel Iris Xe Vulkan or CPU. Produces data/timeline.sqlite atomically under WAL so
the live companion server never experiences locks or torn reads.
"""

from __future__ import annotations

import argparse
import array
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
import html
import json
import os
from pathlib import Path
import queue
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import zipfile

# Allow importing app.config when invoked directly from scripts/
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config import load_config  # noqa: E402

NOVEL_FILES: tuple[tuple[int, str, str], ...] = (
    (0, "", "from_the_author.xhtml"),
    (1, "I", "chapter001.xhtml"),
    (2, "II", "chapter002.xhtml"),
    (3, "III", "chapter003.xhtml"),
    (4, "IV", "chapter004.xhtml"),
    (5, "V", "chapter005.xhtml"),
    (6, "VI", "chapter006.xhtml"),
    (7, "VII", "chapter007.xhtml"),
    (8, "VIII", "chapter008.xhtml"),
    (9, "IX", "chapter009.xhtml"),
    (10, "X", "chapter010.xhtml"),
    (11, "XI", "chapter011.xhtml"),
    (12, "XII", "chapter012.xhtml"),
    (13, "EPILOGUE", "epilogue.xhtml"),
)

_PATRONYMIC_SUFFIXES = ("ovich", "evich", "ich", "ovna", "evna")
_BLOCK_RE = re.compile(
    r"<(h2|h3|h4|p|blockquote)([^>]*)>(.*?)</\1>", re.S | re.I
)
_CLASS_RE = re.compile(r'class="([^"]+)"', re.I)
_SUP_RE = re.compile(r"<sup[^>]*>.*?</sup>", re.S | re.I)
_NOTE_LINK_RE = re.compile(
    r"<a\b(?![^>]*href=[\"'][^\"']*(?:toc|contents)[^\"']*[\"'])"
    r"[^>]*(?:noteref|footnote|endnote|\bfn\w*|href=[\"'][^\"']*(?:#|note|foot|end)[^\"']*[\"'])[^>]*>"
    r"(?:\s|&nbsp;|&#160;|<[^>]+>)*[\[\(\*]?(?:fn\s*)?\d{1,3}(?:\s*,\s*(?:fn\s*)?\d{1,3})*[\]\)]?(?:\s|&nbsp;|&#160;|</[^>]+>)*</a>",
    re.S | re.I,
)
_NOTE_SPAN_RE = re.compile(
    r"<span\b[^>]*(?:noteref|footnote|endnote|fnref|super|\bsup\b)[^>]*>"
    r"(?:\s|&nbsp;|&#160;)*[\[\(\*]?(?:fn\s*)?\d{1,3}(?:\s*,\s*(?:fn\s*)?\d{1,3})*[\]\)]?(?:\s|&nbsp;|&#160;)*</span>",
    re.S | re.I,
)
_BARE_FN_RE = re.compile(r"(?:\b\d{1,3}\s*,\s*fn\d{1,3}\b|\bfn\d{1,3}\b)", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_TOKEN_RE = re.compile(r"[A-Za-zÀ-ÿ0-9]+(?:['’][A-Za-zÀ-ÿ]+)?")
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?…])(?:[’”\"'\)\]]+)?\s+(?=[‘“\"'A-Z])")
_WORD_CHAR_RE = re.compile(r"[A-Za-zÀ-ÿ0-9]")
_POST_POSSESSIVE_SPEECH_RE = re.compile(
    r"^(?:he|she|they|i|we|you|said|asked|replied|cried|added|muttered|whispered|and|but|or)\b"
)


def _is_apostrophe(text: str, idx: int) -> bool:
    prev_ch = text[idx - 1] if idx > 0 else ""
    next_ch = text[idx + 1] if idx + 1 < len(text) else ""
    if prev_ch and next_ch and _WORD_CHAR_RE.match(prev_ch) and _WORD_CHAR_RE.match(next_ch):
        return True  # don’t, I’m, Karamazov’s
    if (not prev_ch or prev_ch.isspace()) and next_ch and next_ch.isalpha():
        return True  # ’tis, ’em
    if prev_ch in ("s", "S") and next_ch == " ":
        tail = text[idx + 2 : idx + 20].lstrip()
        if tail and tail[0].islower() and not _POST_POSSESSIVE_SPEECH_RE.match(tail):
            return True  # brothers’ house
    return False


def _extract_quote_spans(
    text: str, open_quote_char: str | None
) -> tuple[list[tuple[int, int]], str | None]:
    """Apostrophe-aware British (‘…’) and double (“…”) dialogue quote span scanner."""
    spans: list[tuple[int, int]] = []
    q_char: str | None = open_quote_char
    q_start = 0 if open_quote_char is not None else -1
    for idx, ch in enumerate(text):
        if q_char is None:
            if ch in ("‘", "“", '"'):
                q_char = ch
                q_start = idx
        elif q_char == "‘":
            if ch == "’" and not _is_apostrophe(text, idx):
                spans.append((q_start, idx + 1))
                q_char = None
                q_start = -1
        elif q_char == "“":
            if ch == "”":
                spans.append((q_start, idx + 1))
                q_char = None
                q_start = -1
        elif q_char == '"' and ch == '"':
            spans.append((q_start, idx + 1))
            q_char = None
            q_start = -1
    if q_char is not None and q_start >= 0:
        spans.append((q_start, len(text)))
        return spans, q_char if q_char in ("‘", "“") else None
    return spans, None


def _unquoted_text(text: str, quote_ranges: tuple[tuple[int, int], ...]) -> str:
    """Replace quoted dialogue segments with spaces so narration verbs never match speech."""
    if not quote_ranges:
        return text
    parts: list[str] = []
    cur = 0
    for qs, qe in quote_ranges:
        if qs > cur:
            parts.append(text[cur:qs])
        parts.append(" " * max(1, qe - qs))
        cur = max(cur, qe)
    if cur < len(text):
        parts.append(text[cur:])
    return "".join(parts)


_CANONICAL_FIRST_BINDINGS: dict[str, tuple[str, ...]] = {
    "katerina": ("katerina",),
    "khokhlakova": ("katerina",),
    "kolya": ("nikolay", "nikolai"),
    "snegiryov": ("nikolay", "nikolai"),
    "miusov": ("pyotr", "peter"),
    "kalganov": ("pyotr", "peter"),
    "perkhotin": ("pyotr", "peter"),
}

_NON_BINDING_PREFIXES: frozenset[str] = frozenset(
    {
        "father", "elder", "madame", "mrs", "mr", "mme", "dr", "pan",
        "captain", "staff", "doctor", "lieutenant", "colonel",
        "old", "the", "from", "little", "stinking", "former", "brother", "lady",
    }
)

_KIND_RANK: dict[str, int] = {"strong": 3, "first": 2, "title": 1, "ambiguous": 0}


_SCENE_BREAK_RE = re.compile(
    r"^\s*(?:\*\s*\*\s*\*|—\s*—\s*—|\.\s*\.\s*\.|•\s*•\s*•)\s*$"
)
_SPEECH_VERB_RE = re.compile(
    r"\b(?:said|asked|replied|answered|cried|shouted|whispered|muttered|murmured|"
    r"exclaimed|began|added|continued|interrupted|spoke|told|called|"
    r"demanded|pleaded|snapped|growled|observed|remarked|retorted|repeated|"
    r"blurted|wailed|groaned|declared|insisted|protested|explained|objected|"
    r"inquired|enquired|yelled|screamed|roared|hissed|stammered|faltered|"
    r"mumbled|chuckled|interposed|urged|begged|admitted|confessed|"
    r"announced|pronounced|uttered|quoted|recited|concluded)\b",
    re.I,
)
_STRICT_SPEECH_VERB_RE = re.compile(
    r"\b(?:said|asked|replied|answered|cried|shouted|whispered|muttered|murmured|"
    r"exclaimed|interrupted|spoke|demanded|pleaded|snapped|growled|remarked|"
    r"retorted|blurted|wailed|groaned|insisted|protested|objected|inquired|"
    r"enquired|yelled|screamed|roared|hissed|stammered|faltered|mumbled|"
    r"chuckled|interposed|urged|begged)\b",
    re.I,
)


def _dialogue_quote_ratio(text: str, spans: list[tuple[int, int]]) -> float:
    """Measure genuine spoken dialogue ratio, filtering inline titles and scare quotes."""
    if not spans or not text:
        return 0.0
    unquoted = _unquoted_text(text, tuple(spans))
    has_speech_verb = bool(_SPEECH_VERB_RE.search(unquoted))
    dialogue_chars = 0
    for qs, qe in spans:
        core = text[qs:qe].strip("‘’“”\" ")
        if not core:
            continue
        is_dialogue = (
            qs <= 2
            or (len(core) >= 2 and core.endswith((".", "!", "?", "…", ",", "—", "–", ";", ":")))
            or len(core.split()) >= 5
            or (has_speech_verb and len(core) >= 2)
        )
        if is_dialogue:
            dialogue_chars += qe - qs
    return min(1.0, dialogue_chars / max(1, len(text)))
_MENTION_VERB_RE = re.compile(
    r"\b(?:thought of|remembered|recalled|spoke of|talking about|talked about|"
    r"heard about|heard of|letter from|written by|message from|reminded him of|"
    r"reminded her of|mentioned|dreamed of|died|deceased|"
    r"(?:the|his|her|my|our|their)\s+late)\b",
    re.I,
)
_EXIT_VERB_RE = re.compile(
    r"\b(?:left the (?:room|cell|house|drawing-room|cottage|hall|monastery)|"
    r"went out|walked out|hurried out|ran out|rushed out|took his leave|"
    r"took her leave|departed|withdrew|"
    r"retired\s+(?:from\s+the\s+(?:room|cell|house|hall)|to\s+(?:his|her)\s+(?:room|cell|quarters))|"
    r"had\s+gone\s+(?:out|away|off|home))\b",
    re.I,
)
_TIME_JUMP_RE = re.compile(
    r"^(?:Meanwhile|The next (?:morning|day|evening)|Next (?:morning|day)|"
    r"Two days later|Three days later|That (?:same )?evening|Early next morning|"
    r"Later that (?:day|evening)|On the (?:following|next|third|fifth) day|"
    r"Let us return)\b",
    re.I,
)
_STOP_WORDS = frozenset(
    {
        "the", "and", "of", "to", "a", "in", "that", "it", "is", "was", "i",
        "for", "on", "with", "as", "be", "at", "by", "not", "this", "but",
        "from", "or", "have", "an", "they", "which", "one", "you", "were",
        "all", "would", "there", "their", "so", "if", "had", "been",
    }
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_BR_TAG_RE = re.compile(r"<br\s*/?>", re.I)
_WS_RE = re.compile(r"[ \t\r\n\u00a0]+")
_ABBREV_TAIL_RE = re.compile(
    r"(?:^|\s)(?:Mr|Mrs|Ms|Dr|St|Lt|Col|Gen|Prof|Rev|Fr|No|Vol|Ch|Pt|[A-Z])\.$"
)


def norm_word(w: str) -> str:
    if w.isascii():
        lw = w.lower()
        return lw if lw.isalnum() else _NON_ALNUM_RE.sub("", lw)
    w = unicodedata.normalize("NFKD", w.lower())
    w = "".join(ch for ch in w if not unicodedata.combining(ch))
    return _NON_ALNUM_RE.sub("", w)


def russian_skeleton(w: str, *, normalized: bool = False) -> str:
    """Fold common Russian-transliteration & STT spelling quirks (Musova <-> Miusova)."""
    s = w if normalized else norm_word(w)
    if not s:
        return ""
    s = (
        s.replace("ph", "f")
        .replace("ck", "k")
        .replace("iu", "u")
        .replace("yu", "u")
        .replace("yo", "o")
        .replace("ey", "i")
        .replace("ei", "i")
        .replace("ay", "i")
        .replace("ai", "i")
        .replace("y", "i")
        .replace("w", "v")
        .replace("e", "i")
        .replace("o", "a")
    )
    # Collapse consecutive duplicate characters
    out: list[str] = []
    for ch in s:
        if not out or out[-1] != ch:
            out.append(ch)
    return "".join(out)


def tokenize_norm(text: str) -> list[str]:
    out: list[str] = []
    for m in _TOKEN_RE.finditer(text):
        tok = norm_word(m.group(0))
        if tok:
            out.append(tok)
    return out


@dataclass(slots=True)
class BookMeta:
    book_idx: int
    roman: str
    title: str
    word_start: int = 0
    word_end: int = 0


@dataclass(slots=True)
class ChapterMeta:
    chapter_id: int
    book_idx: int
    chapter_num: int
    title: str
    word_start: int
    word_end: int = 0


@dataclass(slots=True)
class SentenceMeta:
    sent_id: int
    chapter_id: int
    text: str
    word_start: int
    word_end: int
    quote_ranges: tuple[tuple[int, int], ...] = ()


@dataclass(slots=True)
class ParagraphMeta:
    para_idx: int
    chapter_id: int
    book_idx: int
    text: str
    quoted_ratio: float
    is_continuation_quote: bool
    is_scene_break: bool
    is_time_jump: bool
    sent_ids: list[int]
    quote_ranges: tuple[tuple[int, int], ...] = ()


@dataclass(slots=True)
class ParsedNovel:
    books: list[BookMeta]
    chapters: list[ChapterMeta]
    paragraphs: list[ParagraphMeta]
    sentences: list[SentenceMeta]
    norm_words: list[str]
    skel_words: list[str]
    char_prefix_weight: list[float]  # cumulative spoken weight per word index
    legacy_to_clean: list[int]  # exact legacy word_idx -> clean word_idx map (len = legacy_words + 1)

    def ensure_skel_words(self) -> list[str]:
        if not self.skel_words and self.norm_words:
            self.skel_words = [russian_skeleton(t, normalized=True) for t in self.norm_words]
        return self.skel_words


def _clean_html_fragment(frag: str, *, strip_note_links: bool = True) -> str:
    frag = _SUP_RE.sub("", frag)
    if strip_note_links:
        frag = _NOTE_LINK_RE.sub("", frag)
        frag = _NOTE_SPAN_RE.sub("", frag)
    frag = _BR_TAG_RE.sub(" ", frag)
    frag = _TAG_RE.sub("", frag)
    frag = html.unescape(frag)
    if strip_note_links:
        frag = _BARE_FN_RE.sub("", frag)
    return _WS_RE.sub(" ", frag).strip()


def _clean_html_with_note_flag(frag: str) -> tuple[str, bool]:
    frag = _SUP_RE.sub("", frag)
    frag, n1 = _NOTE_LINK_RE.subn("", frag)
    frag, n2 = _NOTE_SPAN_RE.subn("", frag)
    frag = _BR_TAG_RE.sub(" ", frag)
    frag = _TAG_RE.sub("", frag)
    frag = html.unescape(frag)
    frag, n3 = _BARE_FN_RE.subn("", frag)
    return _WS_RE.sub(" ", frag).strip(), (n1 + n2 + n3) > 0


def _map_paragraph_words(
    legacy_toks: list[str],
    clean_toks: list[str],
    clean_base: int,
) -> list[int]:
    """Map each pre-footnote-strip token in a paragraph to its exact clean word index."""
    if len(legacy_toks) == len(clean_toks):
        return [clean_base + i for i in range(len(legacy_toks))]
    mapped: list[int] = []
    ci = 0
    n_clean = len(clean_toks)
    for lt in legacy_toks:
        if ci < n_clean:
            ct = clean_toks[ci]
            if lt == ct or (lt.startswith(ct) and lt[len(ct) :].isdigit()):
                mapped.append(clean_base + ci)
                ci += 1
                continue
            if lt.isdigit() or (lt.startswith("fn") and lt[2:].isdigit()):
                mapped.append(clean_base + ci)
                continue
            found = -1
            for k in range(ci + 1, min(n_clean, ci + 5)):
                if clean_toks[k] == lt:
                    found = k
                    break
            if found >= 0:
                mapped.append(clean_base + found)
                ci = found + 1
                continue
        mapped.append(clean_base + min(ci, n_clean))
    return mapped


def _split_sentences(text: str) -> list[str]:
    text = text.strip()
    if not text:
        return []
    parts = [p.strip() for p in _SENT_SPLIT_RE.split(text) if p.strip()]
    # Merge lone or trailing abbreviation/initial fragments back (preserves exact token stream)
    merged: list[str] = []
    for p in parts:
        if merged and (
            (len(merged[-1]) <= 4 and merged[-1].endswith("."))
            or _ABBREV_TAIL_RE.search(merged[-1]) is not None
        ):
            merged[-1] = f"{merged[-1]} {p}"
        else:
            merged.append(p)
    return merged


def parse_epub(epub_path: Path) -> ParsedNovel:
    """Strictly parse only Dostoyevsky's narrative XHTML files (zero front matter/notes)."""
    books: list[BookMeta] = []
    chapters: list[ChapterMeta] = []
    paragraphs: list[ParagraphMeta] = []
    sentences: list[SentenceMeta] = []
    norm_words: list[str] = []
    skel_words: list[str] = []
    weight_accum: list[float] = [0.0]
    legacy_to_clean: list[int] = []

    next_ch_id = 1
    next_para_idx = 0
    next_sent_id = 0

    with zipfile.ZipFile(epub_path, "r") as zf:
        available = set(zf.namelist())
        for book_idx, roman, fn in NOVEL_FILES:
            member = f"EPUB/xhtml/{fn}"
            if member not in available:
                continue
            raw = zf.read(member).decode("utf-8", errors="ignore")
            book = BookMeta(book_idx=book_idx, roman=roman, title="", word_start=len(norm_words))
            books.append(book)

            cur_ch: ChapterMeta | None = None
            pending_ch_num = 0
            open_quote_char: str | None = None

            if book_idx == 0:
                book.title = "From the Author"
                cur_ch = ChapterMeta(
                    chapter_id=next_ch_id,
                    book_idx=book_idx,
                    chapter_num=0,
                    title="From the Author",
                    word_start=len(norm_words),
                )
                chapters.append(cur_ch)
                next_ch_id += 1

            for m in _BLOCK_RE.finditer(raw):
                tag = m.group(1).lower()
                attrs = m.group(2)
                raw_frag = m.group(3)
                if tag in ("h2", "h3"):
                    inner = _clean_html_fragment(raw_frag, strip_note_links=False)
                    stripped_notes = False
                else:
                    inner, stripped_notes = _clean_html_with_note_flag(raw_frag)
                if not inner:
                    continue
                cls_m = _CLASS_RE.search(attrs)
                cls = cls_m.group(1).lower() if cls_m else ""

                if tag == "h2":
                    if "chapter_title" in cls and book_idx > 0:
                        book.title = inner
                    elif "chapter_number" in cls:
                        continue
                    continue

                if tag == "h3":
                    if inner.isdigit():
                        pending_ch_num = int(inner)
                    continue

                if tag == "h4":
                    if cur_ch is not None:
                        cur_ch.word_end = len(norm_words)
                    cur_ch = ChapterMeta(
                        chapter_id=next_ch_id,
                        book_idx=book_idx,
                        chapter_num=pending_ch_num or (1 if cur_ch is None else cur_ch.chapter_num + 1),
                        title=inner,
                        word_start=len(norm_words),
                    )
                    chapters.append(cur_ch)
                    next_ch_id += 1
                    pending_ch_num = 0
                    open_quote_char = None
                    continue

                # Ensure chapter exists for narrative paragraphs
                if cur_ch is None:
                    cur_ch = ChapterMeta(
                        chapter_id=next_ch_id,
                        book_idx=book_idx,
                        chapter_num=1 if book_idx > 0 else 0,
                        title=book.title or f"Book {roman}",
                        word_start=len(norm_words),
                    )
                    chapters.append(cur_ch)
                    next_ch_id += 1

                if _SCENE_BREAK_RE.match(inner):
                    paragraphs.append(
                        ParagraphMeta(
                            para_idx=next_para_idx,
                            chapter_id=cur_ch.chapter_id,
                            book_idx=book_idx,
                            text=inner,
                            quoted_ratio=0.0,
                            is_continuation_quote=False,
                            is_scene_break=True,
                            is_time_jump=False,
                            sent_ids=[],
                        )
                    )
                    next_para_idx += 1
                    open_quote_char = None
                    continue

                # Apostrophe-aware quote span tracking (McDuff uses British ‘…’ single quotes)
                starts_quote = inner.startswith(("‘", "“", '"'))
                is_cont_quote = open_quote_char is not None and starts_quote
                cont_char = open_quote_char if is_cont_quote else None
                para_q_spans, open_quote_char = _extract_quote_spans(inner, cont_char)
                q_ratio = _dialogue_quote_ratio(inner, para_q_spans)

                is_time_jump = bool(_TIME_JUMP_RE.match(inner))
                sent_texts = _split_sentences(inner)
                p_sent_ids: list[int] = []
                para_clean_start = len(norm_words)
                search_cursor = 0

                for si, stext in enumerate(sent_texts):
                    toks = tokenize_norm(stext)
                    if not toks:
                        continue
                    s_off = inner.find(stext, search_cursor)
                    if s_off < 0:
                        s_off = search_cursor
                    s_end_off = s_off + len(stext)
                    search_cursor = s_end_off
                    sent_q_ranges = tuple(
                        (max(0, qs - s_off), min(len(stext), qe - s_off))
                        for qs, qe in para_q_spans
                        if qe > s_off and qs < s_end_off
                    )
                    w_start = len(norm_words)
                    for t in toks:
                        norm_words.append(t)
                        # Spoken weight per word: chars + tiny punctuation bonus
                        w_wt = float(len(t) + 1)
                        weight_accum.append(weight_accum[-1] + w_wt)
                    w_end = len(norm_words)

                    # Pause bonuses at sentence / paragraph boundary
                    pause_bonus = 10.0 + (18.0 if si == len(sent_texts) - 1 else 0.0)
                    weight_accum[-1] += pause_bonus

                    sentences.append(
                        SentenceMeta(
                            sent_id=next_sent_id,
                            chapter_id=cur_ch.chapter_id,
                            text=stext,
                            word_start=w_start,
                            word_end=w_end,
                            quote_ranges=sent_q_ranges,
                        )
                    )
                    p_sent_ids.append(next_sent_id)
                    next_sent_id += 1

                if stripped_notes:
                    legacy_toks = tokenize_norm(_clean_html_fragment(raw_frag, strip_note_links=False))
                    if legacy_toks:
                        legacy_to_clean.extend(
                            _map_paragraph_words(
                                legacy_toks,
                                norm_words[para_clean_start:],
                                para_clean_start,
                            )
                        )
                else:
                    para_n = len(norm_words) - para_clean_start
                    if para_n:
                        legacy_to_clean.extend(range(para_clean_start, para_clean_start + para_n))

                if p_sent_ids:
                    paragraphs.append(
                        ParagraphMeta(
                            para_idx=next_para_idx,
                            chapter_id=cur_ch.chapter_id,
                            book_idx=book_idx,
                            text=inner,
                            quoted_ratio=q_ratio,
                            is_continuation_quote=is_cont_quote,
                            is_scene_break=False,
                            is_time_jump=is_time_jump,
                            sent_ids=p_sent_ids,
                            quote_ranges=tuple(para_q_spans),
                        )
                    )
                    next_para_idx += 1

            if cur_ch is not None and cur_ch.word_end == 0:
                cur_ch.word_end = len(norm_words)
            book.word_end = len(norm_words)

    # Drop empty section-header chapters (zero words) before per-book chapter_num disambiguation
    chapters = [ch for ch in chapters if ch.word_end > ch.word_start]

    # Disambiguate colliding subsection chapter_num values (e.g. Book VI) without touching other books
    chs_by_book: dict[int, list[ChapterMeta]] = defaultdict(list)
    for ch in chapters:
        chs_by_book[ch.book_idx].append(ch)
    for b_chs in chs_by_book.values():
        if len({c.chapter_num for c in b_chs}) < len(b_chs):
            for seq_num, ch in enumerate(b_chs, start=1):
                ch.chapter_num = seq_num

    legacy_to_clean.append(len(norm_words))
    return ParsedNovel(
        books=books,
        chapters=chapters,
        paragraphs=paragraphs,
        sentences=sentences,
        norm_words=norm_words,
        skel_words=skel_words,
        char_prefix_weight=weight_accum,
        legacy_to_clean=legacy_to_clean,
    )


class NgramIndex:
    """Fast 3-gram (+ 2-gram fallback) inverted index over normalized EPUB words."""

    __slots__ = ("trigrams", "bigrams", "novel")

    def __init__(self, novel: ParsedNovel) -> None:
        self.novel = novel
        novel.ensure_skel_words()
        nw = novel.norm_words
        tri: dict[tuple[str, str, str], list[int]] = defaultdict(list)
        bi: dict[tuple[str, str], list[int]] = defaultdict(list)
        n = len(nw)
        for i in range(n - 2):
            a, b, c = nw[i], nw[i + 1], nw[i + 2]
            if not (a in _STOP_WORDS and b in _STOP_WORDS and c in _STOP_WORDS):
                tri[(a, b, c)].append(i)
            if not (a in _STOP_WORDS and b in _STOP_WORDS):
                bi[(a, b)].append(i)
        # Drop ultra-frequent grams to keep voting fast & discriminating
        self.trigrams = {k: tuple(v) for k, v in tri.items() if len(v) <= 40}
        self.bigrams = {k: tuple(v) for k, v in bi.items() if len(v) <= 60}

    def match(
        self,
        transcript: str,
        win_start: int,
        win_end: int,
    ) -> tuple[int, float, int]:
        """Return (best_word_idx, confidence_score, matched_tokens) inside [win_start, win_end]."""
        q_norm = tokenize_norm(transcript)
        if len(q_norm) < 6:
            return -1, 0.0, 0
        q_skel = [russian_skeleton(t, normalized=True) for t in q_norm]

        # Try full clip, plus halves if straddling a chapter heading/pause
        probes = [(q_norm, q_skel)]
        if len(q_norm) >= 24:
            mid = int(len(q_norm) * 0.6)
            probes.append((q_norm[:mid], q_skel[:mid]))
            probes.append((q_norm[-mid:], q_skel[-mid:]))

        best_w = -1
        best_score = 0.0
        best_hits = 0

        for pn, ps in probes:
            w, sc, hits = self._match_probe(pn, ps, win_start, win_end)
            if sc > best_score:
                best_w, best_score, best_hits = w, sc, hits
            if best_score >= 0.72:
                break

        return best_w, best_score, best_hits

    def _match_probe(
        self,
        q_norm: list[str],
        q_skel: list[str],
        win_start: int,
        win_end: int,
    ) -> tuple[int, float, int]:
        votes: Counter[int] = Counter()
        # Bucket offset (pos - q_pos) to tolerance 4 words
        for qi in range(len(q_norm) - 2):
            hits = self.trigrams.get((q_norm[qi], q_norm[qi + 1], q_norm[qi + 2]))
            if not hits:
                continue
            for pos in hits:
                if win_start <= pos <= win_end:
                    votes[(pos - qi) // 4 * 4] += 3

        if len(votes) < 2:
            for qi in range(len(q_norm) - 1):
                hits = self.bigrams.get((q_norm[qi], q_norm[qi + 1]))
                if not hits:
                    continue
                for pos in hits:
                    if win_start <= pos <= win_end:
                        votes[(pos - qi) // 4 * 4] += 1

        if not votes:
            return -1, 0.0, 0

        nw = self.novel.norm_words
        sw = self.novel.skel_words
        n_total = len(nw)
        qn_len = len(q_norm)

        top_candidates = votes.most_common(12)
        scored: list[tuple[float, int, int]] = []
        for approx_pos, _ in top_candidates:
            start = max(0, approx_pos - 8)
            end = min(n_total, approx_pos + qn_len + 16)
            ref_n = nw[start:end]
            ref_s = sw[start:end]
            score, hits, exact_offset = _score_local(q_norm, q_skel, ref_n, ref_s)
            scored.append((score, start + exact_offset, hits))

        scored.sort(key=lambda x: x[0], reverse=True)
        top_score, top_w, top_hits = scored[0]

        # Disambiguated confidence check against second disjoint location
        second_score = 0.0
        for sc, w, _ in scored[1:]:
            if abs(w - top_w) > 120:
                second_score = sc
                break

        if top_score < 0.44:
            return -1, top_score, top_hits
        if top_score < 0.62 and (top_score - second_score) < 0.08:
            return -1, top_score, top_hits
        return top_w, top_score, top_hits


def _score_local(
    q_norm: list[str],
    q_skel: list[str],
    ref_n: list[str],
    ref_s: list[str],
) -> tuple[float, int, int]:
    """Order-preserving fuzzy overlap using exact + Russian skeleton matching."""
    ref_len = len(ref_n)
    if ref_len == 0:
        return 0.0, 0, 0
    # Build quick lookup from token/skeleton to ref indices
    pos_exact: dict[str, list[int]] = defaultdict(list)
    pos_skel: dict[str, list[int]] = defaultdict(list)
    for idx in range(ref_len):
        pos_exact[ref_n[idx]].append(idx)
        pos_skel[ref_s[idx]].append(idx)

    # Greedy monotonic alignment from best anchor seed
    score_sum = 0.0
    hits = 0
    last_r = -1
    first_r = -1
    for qi, (qn, qs) in enumerate(zip(q_norm, q_skel)):
        best_r = -1
        best_pts = 0.0
        # Exact match first
        for r in pos_exact.get(qn, ()):
            if r > last_r and r <= last_r + (18 if last_r >= 0 else ref_len):
                best_r = r
                best_pts = 1.0
                break
        if best_r < 0:
            for r in pos_skel.get(qs, ()):
                if r > last_r and r <= last_r + (14 if last_r >= 0 else ref_len):
                    best_r = r
                    best_pts = 0.85
                    break
        if best_r >= 0:
            if first_r < 0:
                first_r = max(0, best_r - qi)
            last_r = best_r
            score_sum += best_pts
            hits += 1

    norm_score = score_sum / max(1, len(q_norm))
    return norm_score, hits, max(0, first_r)


def _discover_gpu_bdf(vendor_hex: str) -> str | None:
    """Discover a display/3D PCI GPU BDF by sysfs vendor ID (e.g. 0x10de NVIDIA, 0x8086 Intel)."""
    pci_root = Path("/sys/bus/pci/devices")
    if not pci_root.is_dir():
        return None
    want = vendor_hex.lower()
    try:
        for dev in sorted(pci_root.iterdir()):
            try:
                cls = (dev / "class").read_text(encoding="ascii").strip().lower()
                if not (cls.startswith("0x0300") or cls.startswith("0x0302")):
                    continue
                vend = (dev / "vendor").read_text(encoding="ascii").strip().lower()
                if vend == want:
                    return dev.name
            except OSError:
                continue
    except OSError:
        return None
    return None


def _discover_dusky_worker() -> tuple[Path, Path, Path]:
    """Locate dusky_worker via KARAMAZOV_DUSKY_WORKER, PATH, or default user install."""
    env_bin = os.environ.get("KARAMAZOV_DUSKY_WORKER")
    candidates: list[Path] = []
    if env_bin:
        candidates.append(Path(env_bin).expanduser())
    which_bin = shutil.which("dusky_worker")
    if which_bin:
        candidates.append(Path(which_bin))
    candidates.append(Path.home() / "contained_apps" / "uv" / "dusky_stt" / "dusky_worker")
    for cand in candidates:
        if cand.is_file():
            resolved = cand.resolve()
            app_dir = resolved.parent
            return app_dir, resolved, app_dir / "config.json"
    default_dir = Path.home() / "contained_apps" / "uv" / "dusky_stt"
    return default_dir, default_dir / "dusky_worker", default_dir / "config.json"


class DuskyWorkerClient:
    """Persistent warm dusky_worker client prioritizing NVIDIA Vulkan via scoped temp ICDs."""

    def __init__(self, prefer_gpu: str = "nvidia") -> None:
        self.app_dir, self.worker_bin, self.config_path = _discover_dusky_worker()
        self._td: tempfile.TemporaryDirectory[str] | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._sock: socket.socket | None = None
        self._rf = None
        self._req_id = 0
        self.device_label = "unknown"
        self.prefer_gpu = prefer_gpu

    def start(self) -> None:
        if not self.worker_bin.is_file():
            raise RuntimeError(f"dusky_worker not found at {self.worker_bin}")
        self._td = tempfile.TemporaryDirectory(prefix="karamazov_vk_")
        base_env = dict(os.environ)
        for k in (
            "VK_ICD_FILENAMES",
            "VK_DRIVER_FILES",
            "__EGL_VENDOR_LIBRARY_FILENAMES",
            "__NV_PRIME_RENDER_OFFLOAD",
        ):
            base_env.pop(k, None)

        attempts: list[tuple[str, list[str], dict[str, str]]] = []
        nv_bdf = _discover_gpu_bdf("0x10de")
        intel_bdf = _discover_gpu_bdf("0x8086")
        amd_bdf = _discover_gpu_bdf("0x1002")

        nv_icd_inactive = Path("/usr/share/vulkan/icd.d/nvidia_icd.json_inactive")
        nv_egl_inactive = Path("/usr/share/glvnd/egl_vendor.d/10_nvidia.json_inactive")
        nv_icd_active = Path("/usr/share/vulkan/icd.d/nvidia_icd.json")
        nv_egl_active = Path("/usr/share/glvnd/egl_vendor.d/10_nvidia.json")

        if self.prefer_gpu in ("auto", "nvidia"):
            nv_args = ["--backend", "gpu", *(["--gpu-device", nv_bdf] if nv_bdf else [])]
            # Preserve RTD3/D3cold on hybrid laptops using scoped temporary vendor manifests.
            nv_icd_path: Path | None = None
            if nv_icd_inactive.is_file():
                nv_icd_path = Path(self._td.name) / "nvidia_icd.json"
                shutil.copy2(nv_icd_inactive, nv_icd_path)
            elif nv_icd_active.is_file():
                nv_icd_path = nv_icd_active

            nv_egl_path: Path | None = None
            if nv_egl_inactive.is_file():
                nv_egl_path = Path(self._td.name) / "10_nvidia.json"
                shutil.copy2(nv_egl_inactive, nv_egl_path)
            elif nv_egl_active.is_file():
                nv_egl_path = nv_egl_active

            if nv_icd_path is not None:
                nv_env = dict(base_env)
                nv_env["VK_DRIVER_FILES"] = str(nv_icd_path)
                if nv_egl_path is not None:
                    nv_env["__EGL_VENDOR_LIBRARY_FILENAMES"] = str(nv_egl_path)
                nv_env["__NV_PRIME_RENDER_OFFLOAD"] = "1"
                attempts.append(("NVIDIA Vulkan", nv_args, nv_env))

        if self.prefer_gpu in ("auto", "nvidia", "intel"):
            igpu_bdf = intel_bdf or amd_bdf
            igpu_args = ["--backend", "gpu", *(["--gpu-device", igpu_bdf] if igpu_bdf else [])]
            attempts.append(("Integrated/Default Vulkan", igpu_args, dict(base_env)))
        attempts.append(("CPU", ["--backend", "cpu"], dict(base_env)))

        last_err = ""
        for idx_att, (label, extra_args, run_env) in enumerate(attempts):
            parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
            child.set_inheritable(True)
            parent.settimeout(60.0)
            stderr_path = Path(self._td.name) / f"worker_{idx_att}.stderr"
            cmd = [
                str(self.worker_bin),
                "--config", str(self.config_path),
                "--fd", str(child.fileno()),
                "--ppid", str(os.getpid()),
                *extra_args,
            ]
            with stderr_path.open("wb") as err_f:
                proc = subprocess.Popen(
                    cmd,
                    cwd=self.app_dir,
                    env=run_env,
                    close_fds=True,
                    pass_fds=(child.fileno(),),
                    stderr=err_f,
                )
            child.close()
            rf = parent.makefile("r", encoding="utf-8")
            try:
                line = rf.readline()
            except (TimeoutError, OSError) as exc:
                line = ""
                last_err = f"{label}: startup read failed ({exc})"
            if not line:
                stderr_tail = ""
                try:
                    stderr_tail = stderr_path.read_text(encoding="utf-8", errors="ignore").strip()[-300:]
                except OSError:
                    pass
                if not last_err.startswith(f"{label}:"):
                    last_err = f"{label}: worker exited early"
                if stderr_tail:
                    last_err = f"{last_err} | {stderr_tail}"
                rf.close()
                parent.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                continue
            try:
                ready = json.loads(line)
            except json.JSONDecodeError as exc:
                last_err = f"{label}: malformed ready JSON ({exc})"
                rf.close()
                parent.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                continue
            if ready.get("ok"):
                self._proc = proc
                self._sock = parent
                self._rf = rf
                self.device_label = f"{ready.get('device', label)} ({ready.get('backend', '?')})"
                print(f"[worker] Ready: {self.device_label}", flush=True)
                return
            last_err = f"{label}: {ready.get('error', 'init failed')}"
            rf.close()
            parent.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

        raise RuntimeError(f"Failed to start dusky_worker on any backend: {last_err}")

    def transcribe_pcm(self, pcm_path: Path) -> str | None:
        assert self._sock is not None and self._rf is not None
        n_samples = pcm_path.stat().st_size // 2
        if n_samples <= 0:
            return ""
        self._req_id += 1
        rid = f"a{self._req_id}"
        with pcm_path.open("rb") as af:
            msg = (
                json.dumps(
                    {
                        "op": "recognize",
                        "request_id": rid,
                        "samples": n_samples,
                        "encoding": "s16le",
                    }
                )
                + "\n"
            ).encode("utf-8")
            self._sock.sendmsg(
                [msg],
                [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [af.fileno()]))],
            )
        while True:
            try:
                ln = self._rf.readline()
            except TimeoutError as exc:
                raise RuntimeError("dusky_worker timed out mid-transcription") from exc
            if not ln:
                raise RuntimeError("dusky_worker disconnected mid-transcription")
            obj = json.loads(ln)
            if obj.get("event") == "progress":
                continue
            resp_id = obj.get("request_id")
            if resp_id is not None and resp_id != rid:
                continue
            if not obj.get("ok"):
                return None
            return str(obj.get("text") or "").strip()

    def close(self) -> None:
        try:
            if self._sock is not None and self._rf is not None:
                try:
                    self._sock.sendall(b'{"op":"shutdown","request_id":"bye"}\n')
                    self._rf.readline()
                except OSError:
                    pass
            if self._rf is not None:
                try:
                    self._rf.close()
                except OSError:
                    pass
                self._rf = None
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None
            if self._proc is not None:
                try:
                    self._proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    self._proc.terminate()
                    try:
                        self._proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self._proc.kill()
                        self._proc.wait()
                self._proc = None
        finally:
            if self._td is not None:
                self._td.cleanup()
                self._td = None


def _extract_pcm_clip(
    m4b: Path, t_sec: float, dur_sec: float, out_path: Path, ffmpeg_bin: str = "ffmpeg"
) -> bool:
    cmd = [
        ffmpeg_bin, "-y", "-v", "error",
        "-ss", f"{max(0.0, t_sec):.3f}",
        "-t", f"{dur_sec:.3f}",
        "-i", str(m4b),
        "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le",
        str(out_path),
    ]
    try:
        r = subprocess.run(cmd, check=False, timeout=60)
    except subprocess.TimeoutExpired:
        return False
    return r.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 1600


def _probe_duration(m4b: Path, ffprobe_bin: str = "ffprobe") -> float:
    r = subprocess.run(
        [ffprobe_bin, "-v", "quiet", "-show_entries", "format=duration", "-of", "csv=p=0", str(m4b)],
        capture_output=True, text=True, check=True,
    )
    return float(r.stdout.strip())


def _init_db(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS anchors (
            t_sec REAL PRIMARY KEY,
            word_idx INTEGER,
            score REAL,
            status TEXT,
            transcript TEXT
        );
        CREATE TABLE IF NOT EXISTS books (
            book_idx INTEGER PRIMARY KEY,
            roman TEXT,
            title TEXT,
            is_aligned INTEGER
        );
        CREATE TABLE IF NOT EXISTS chapters (
            chapter_id INTEGER PRIMARY KEY,
            book_idx INTEGER,
            chapter_num INTEGER,
            title TEXT,
            start_sec REAL,
            end_sec REAL
        );
        CREATE TABLE IF NOT EXISTS sentences (
            sent_id INTEGER PRIMARY KEY,
            chapter_id INTEGER,
            start_sec REAL,
            end_sec REAL,
            text TEXT,
            entity_spans_json TEXT
        );
        CREATE TABLE IF NOT EXISTS scene_spans (
            span_id INTEGER PRIMARY KEY,
            chapter_id INTEGER,
            start_sec REAL,
            end_sec REAL,
            mode TEXT,
            speaking_ids_json TEXT,
            in_scene_ids_json TEXT,
            mentioned_ids_json TEXT,
            location_id TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_scene_spans_time ON scene_spans(start_sec, end_sec);
        CREATE INDEX IF NOT EXISTS idx_sentences_time ON sentences(start_sec);
        """
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Dual-Mode Spoiler-Free Character Matcher & Scene State Machine
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class AliasRule:
    tokens: tuple[str, ...]
    char_id: str
    kind: str  # "strong" | "first" | "title" | "ambiguous"


_BOOK_DEFAULT_LOCATION: dict[int, str] = {
    0: "town_overview",
    1: "town_overview",
    2: "monastery_hermitage",
    3: "karamazov_house",
    4: "khokhlakov_estate",
    5: "karamazov_house",
    6: "monastery_cell",
    7: "monastery_hermitage",
    8: "town_tavern",
    9: "town_tavern",
    10: "snegiryov_cottage",
    11: "town_overview",
    12: "town_overview",
    13: "town_overview",
}

_CHAPTER_OPENING_LOCATION: dict[tuple[int, int], str] = {
    (1, 5): "monastery_hermitage",
    (2, 2): "monastery_cell",
    (2, 5): "monastery_cell",
    (2, 6): "monastery_cell",
    (3, 10): "katerina_salon",
    (3, 11): "market_square",
    (4, 1): "monastery_cell",
    (4, 2): "karamazov_house",
    (4, 3): "schoolboys_lane",
    (4, 6): "snegiryov_cottage",
    (4, 7): "snegiryov_cottage",
    (5, 1): "khokhlakov_estate",
    (5, 3): "town_tavern",
    (5, 4): "town_tavern",
    (5, 5): "town_tavern",
    (7, 1): "monastery_cell",
    (7, 3): "grushenka_cottage",
    (7, 4): "monastery_cell",
    (8, 1): "town_overview",
    (8, 2): "country_road",
    (8, 3): "khokhlakov_estate",
    (8, 4): "grushenka_cottage",
    (8, 5): "grushenka_cottage",
    (8, 6): "country_road",
    (9, 1): "market_square",
    (9, 2): "town_overview",
    (10, 1): "town_overview",
    (10, 2): "town_overview",
    (10, 3): "schoolboys_lane",
    (10, 4): "market_square",
    (11, 1): "grushenka_cottage",
    (11, 2): "khokhlakov_estate",
    (11, 3): "khokhlakov_estate",
    (11, 5): "katerina_salon",
    (13, 3): "snegiryov_cottage",
}

_MOBILE_CHAPTERS: frozenset[tuple[int, int]] = frozenset(
    {
        (1, 4),
        (2, 1), (2, 2), (2, 3), (2, 4), (2, 6), (2, 7),
        (3, 11),
        (4, 1), (4, 7),
        (5, 2),
        (7, 1), (7, 2), (7, 4),
        (8, 1), (8, 3), (8, 4), (8, 5), (8, 6),
        (9, 1), (9, 2),
        (10, 1), (10, 3), (10, 4),
        (13, 3),
    }
)

_DEPARTURE_PREFIX_RE = re.compile(
    r"\b(?:left|leaving|quitted|departed\s+from|walked\s+out\s+of|went\s+out\s+of|"
    r"came\s+out\s+of|hurried\s+out\s+of|ran\s+out\s+of|rushed\s+out\s+of|"
    r"away\s+from|out\s+from)\s*$",
    re.I,
)

_CELL_EXIT_RE = re.compile(
    r"\b(?:left\s+the\s+cell|went\s+out\s+of\s+the\s+cell|came\s+out\s+of\s+the\s+cell|"
    r"walked\s+out\s+of\s+the\s+cell|outside\s+the\s+cell|onto\s+the\s+(?:porch|veranda|gallery|steps)|"
    r"into\s+the\s+(?:courtyard|pine\s+wood|grounds|open\s+air)|father\s+ferapont'?s|"
    r"(?:to|at|in)\s+(?:the\s+)?(?:abbot'?s|father\s+superior'?s)|vault\s+of\s+heaven|starry)\b",
    re.I,
)

_LOCATION_TIER_A: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("monastery_cell", re.compile(r"\b(?:elder'?s\s+cell|zosima'?s\s+cell|into\s+the\s+cell|entered\s+the\s+cell|in\s+the\s+cell|his\s+cell|hermitage\s+cell)\b", re.I)),
    ("monastery_hermitage", re.compile(r"\b(?:arrived\s+at\s+the\s+monastery|entered\s+the\s+monastery|monastery\s+gates?|hermitage\s+gates?|to\s+the\s+monastery|at\s+the\s+hermitage|father\s+ferapont'?s|pine\s+wood)\b", re.I)),
    ("snegiryov_cottage", re.compile(r"\b(?:snegiryov'?s\s+(?:house|cottage|izba|room|gate)|staff-captain'?s\s+(?:house|cottage|izba)|into\s+the\s+izba|in\s+the\s+izba|by\s+ilyusha'?s\s+bedside)\b", re.I)),
    ("khokhlakov_estate", re.compile(r"\b(?:khokhlakova'?s\s+(?:house|drawing-room|gate|courtyard)|(?:at|to)\s+(?:madame\s+|mrs\s+)?khokhlakova'?s|lise'?s\s+room)\b", re.I)),
    ("katerina_salon", re.compile(r"\b(?:katerina\s+ivanovna'?s\s+(?:house|drawing-room|room|apartment|lodging)|(?:at|to)\s+katerina\s+ivanovna'?s|katya'?s\s+(?:house|drawing-room|room))\b", re.I)),
    ("grushenka_cottage", re.compile(r"\b(?:grushenka'?s\s+(?:house|cottage|room|lodging|gate|courtyard)|(?:at|to)\s+grushenka'?s|agrafena\s+aleksandrovna'?s\s+(?:house|lodging|room)|morozova'?s\s+house)\b", re.I)),
    ("town_tavern", re.compile(r"\b(?:metropolis\s+tavern|(?:into|in|at|to)\s+the\s+(?:tavern|traktir|inn)|mokroye\s+inn|coaching\s+inn)\b", re.I)),
    ("karamazov_house", re.compile(r"\b(?:fyodor\s+pavlovich'?s\s+(?:house|garden|gate|yard|courtyard)|his\s+father'?s\s+(?:house|garden|gate|yard)|lackeys'?\s+hall|servants'?\s+quarters|garden\s+fence|the\s+gazebo|the\s+arbour|summerhouse)\b", re.I)),
    ("schoolboys_lane", re.compile(r"\b(?:footbridge|by\s+the\s+ditch|the\s+big\s+stone|ilyusha'?s\s+stone|(?:to|at)\s+the\s+stone|the\s+schoolboys)\b", re.I)),
    ("market_square", re.compile(r"\b(?:market\s+square|plotnikov'?s\s+shop|the\s+bazaar|cathedral\s+square|market-place)\b", re.I)),
    ("country_road", re.compile(r"\b(?:troika|post-chaise|(?:along|on)\s+the\s+(?:highway|road)|road\s+to\s+(?:mokroye|chermashnya)|open\s+road|drove\s+out\s+of\s+town)\b", re.I)),
)

_LOCATION_TIER_B: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("monastery_hermitage", re.compile(r"\b(?:monastery|hermitage|skete|monastic|bell-tower)\b", re.I)),
    ("snegiryov_cottage", re.compile(r"\b(?:izba)\b", re.I)),
    ("town_tavern", re.compile(r"\b(?:traktir|tavern-keeper|billiard)\b", re.I)),
    ("market_square", re.compile(r"\b(?:shopkeeper|market\s+stalls|town\s+square)\b", re.I)),
    ("country_road", re.compile(r"\b(?:coachman|versts?|muddy\s+road|birch\s+trees?)\b", re.I)),
    ("schoolboys_lane", re.compile(r"\b(?:satchel|snowballs?)\b", re.I)),
)


def _chapter_location_config(book_idx: int, chapter_num: int) -> tuple[str, bool]:
    loc = _CHAPTER_OPENING_LOCATION.get(
        (book_idx, chapter_num),
        _BOOK_DEFAULT_LOCATION.get(book_idx, "town_overview"),
    )
    return loc, (book_idx, chapter_num) in _MOBILE_CHAPTERS


def _has_arrival_match(text: str, pat: re.Pattern[str]) -> bool:
    for m in pat.finditer(text):
        prefix = text[max(0, m.start() - 28) : m.start()]
        if not _DEPARTURE_PREFIX_RE.search(prefix):
            return True
    return False


def _resolve_location(
    unquoted_text: str,
    current_loc: str,
    *,
    is_mobile: bool,
    pending_loc: str | None,
    pending_streak: int,
    para_idx: int,
    pending_para_idx: int,
) -> tuple[str, str | None, int, int]:
    """Resolve backdrop strictly from unquoted narration with cell-lock and 2-para Tier B hysteresis."""
    if not is_mobile or not unquoted_text.strip():
        return current_loc, pending_loc, pending_streak, pending_para_idx
    text = unquoted_text.replace("’", "'")

    if current_loc == "monastery_cell":
        for loc_id, pat in _LOCATION_TIER_A:
            if loc_id not in ("monastery_cell", "monastery_hermitage") and _has_arrival_match(text, pat):
                return loc_id, None, 0, -1
        if _CELL_EXIT_RE.search(text):
            return "monastery_hermitage", None, 0, -1
        return current_loc, None, 0, -1

    for loc_id, pat in _LOCATION_TIER_A:
        if _has_arrival_match(text, pat):
            return loc_id, None, 0, -1

    for loc_id, pat in _LOCATION_TIER_B:
        if loc_id == "snegiryov_cottage" and current_loc in (
            "grushenka_cottage",
            "town_tavern",
            "country_road",
        ):
            continue
        if _has_arrival_match(text, pat):
            if loc_id == current_loc:
                return current_loc, None, 0, -1
            if loc_id == pending_loc:
                if para_idx == pending_para_idx:
                    return current_loc, pending_loc, pending_streak, pending_para_idx
                if pending_streak + 1 >= 2:
                    return loc_id, None, 0, -1
                return current_loc, loc_id, pending_streak + 1, para_idx
            return current_loc, loc_id, 1, para_idx

    return current_loc, pending_loc, pending_streak, pending_para_idx


_LEADING_SUBORD_RE = re.compile(
    r"^\s*[\"'“‘(\[]*(?:having|after|before|while|when|although|though|despite|"
    r"leaving|getting|taking|hearing|seeing|knowing|without|once|until|unless|"
    r"besides|except|instead\s+of|in|on|upon)\b",
    re.IGNORECASE,
)

_PREP_BEFORE_RE = re.compile(
    r"\b(?:of|to|for|with|from|by|about|concerning|at|in|on|toward|towards|"
    r"against|between|beside|behind|near|into|onto|upon|through|over|under|"
    r"without|regarding|like|than)\s+"
    r"(?:(?:the|a|an|his|her|their|my|our|your|this|that|poor|old|young|little|dear)\s+){0,2}"
    r"[\"'“‘]*$",
    re.IGNORECASE,
)

_SUBJECT_LEADIN_RE = re.compile(
    r"^(?:[\"'“‘(\[]*\s*)"
    r"(?:(?:and|but|yet|so|then|for|or|nor|however|meanwhile|suddenly|now|"
    r"presently|soon|finally|indeed|perhaps|still|nevertheless|moreover|"
    r"besides|also|even|only|at\s+last|at\s+once|in\s+fact|of\s+course)\b[,:\s]*){0,2}"
    r"(?:(?:the|a|an|this|that|our|my|his|her|their|poor|old|young|little|dear|"
    r"good|worthy|elder|father|madame|mrs\.?|mr\.?|captain|doctor|pan)\s+){0,3}"
    r"[\"'“‘]*$",
    re.IGNORECASE,
)

_COORD_AFTER_COMMA_RE = re.compile(
    r"^\s*(?:and|but|yet|so|then|for|however|meanwhile|suddenly|now|soon|finally)\b",
    re.IGNORECASE,
)

_VOCATIVE_LEADIN_RE = re.compile(
    r"^(?:(?:oh|ah|eh|well|no|yes|listen|look|wait|come|tell\s+me|hear\s+me|"
    r"forgive\s+me|thank\s+you|please|stay|hush|stop|nay|why|hey|alas|"
    r"my\s+dear|dear|good|poor|little)\b[,!?\s]*){0,3}$",
    re.IGNORECASE,
)

_PRONOUN_CONTINUITY_RE = re.compile(
    r"\b(?:he|him|his|himself|she|her|hers|herself|they|them|their|theirs|"
    r"themselves|the\s+old\s+man|the\s+widow|the\s+boy|the\s+girl|the\s+monk|"
    r"the\s+elder|the\s+lady|the\s+woman|the\s+child|the\s+father|the\s+mother|"
    r"the\s+brother|the\s+servant|the\s+general(?:'s|’s)\s+widow)\b",
    re.IGNORECASE,
)
_CLAUSE_SPLIT_RE = re.compile(r"[;:—–]")
_SENT_CLAUSE_SEP_RE = re.compile(
    r"[;—–]|,\s+(?:and|but|yet|so|for|while|though|although|however|meanwhile)\b",
    re.IGNORECASE,
)
_LEADING_ADVERB_COMMA_RE = re.compile(
    r"^\s*[\"'“‘(\[]*(?:and|but|yet|so|then|for|or|nor|however|meanwhile|suddenly|now|"
    r"presently|soon|finally|indeed|perhaps|still|nevertheless|moreover|besides|also|"
    r"even|only|at\s+last|at\s+once|in\s+fact|of\s+course)\s*$",
    re.IGNORECASE,
)
_VOCATIVE_FINAL_PREFIX_RE = re.compile(r",\s*(?:my\s+dear\s+|dear\s+)?$", re.IGNORECASE)
_VOCATIVE_FINAL_TAIL_RE = re.compile(r"^\s*[!?.…—–]*$")
_VOCATIVE_APPOSITIVE_RE = re.compile(
    r"\b(?:my|his|her|our|your|their|the|this|that|a|an)\s+"
    r"(?:(?:dear|poor|old|young|little|eldest|elder|younger|youngest|late|own|good|only|foster|former|fellow)\s+){0,2}"
    r"(?:son|daughter|brother|sister|father|mother|wife|husband|fianc[ée]e?|friend|cousin|"
    r"relative|servant|maid|cook|valet|mentor|elder|novice|patron|ward|child|boy|girl|man|"
    r"woman|neighbor|neighbour|guest|host|client|rival|enemy|ally|master|mistress|doctor|"
    r"captain|officer|monk|pupil|teacher|lodger|orderly|widow),\s*(?:my\s+dear\s+|dear\s+)?$",
    re.IGNORECASE,
)


class CharacterSceneCompiler:
    """Compiles 44 spoiler-free characters into smooth speaking/in-scene/mentioned spans."""

    def __init__(self, characters_json: Path) -> None:
        raw = json.loads(characters_json.read_text(encoding="utf-8"))
        self.characters = raw["characters"]
        self.circle_of = {c["id"]: c["circle"] for c in self.characters}
        self.priority = {c["id"]: int(c.get("priority", 50)) for c in self.characters}

        # Build symmetric connection affinity graph from structured relationships (with blurb fallback)
        self.affinity: dict[str, set[str]] = {c["id"]: set() for c in self.characters}
        rels = raw.get("relationships", [])
        if rels:
            for rel in rels:
                a = rel.get("a")
                b = rel.get("b")
                if a in self.affinity and b in self.affinity and a != b:
                    self.affinity[a].add(b)
                    self.affinity[b].add(a)
        else:
            for c in self.characters:
                blob = " ".join(c.get("connections", [])).lower()
                for other in self.characters:
                    if other["id"] == c["id"]:
                        continue
                    check_terms = [other["short_name"].lower().split("(")[0].strip()]
                    check_terms.extend(n.lower() for n in other.get("nicknames", [])[:2])
                    if any(len(t) >= 4 and t in blob for t in check_terms):
                        self.affinity[c["id"]].add(other["id"])
                        self.affinity[other["id"]].add(c["id"])

        # Compile longest-span-first phrase matcher (deduplicated per (toks, char_id) by strongest tier)
        best_rule: dict[tuple[tuple[str, ...], str], AliasRule] = {}
        for c in self.characters:
            cid = c["id"]
            m = c.get("match", {})
            for kind in ("strong", "first", "titles", "ambiguous"):
                norm_kind = "title" if kind == "titles" else kind
                for phrase in m.get(kind, []):
                    toks = tuple(tokenize_norm(phrase))
                    if not toks:
                        continue
                    # Never let single ultra-generic words pollute matching
                    if len(toks) == 1 and toks[0] in ("father", "elder", "officer", "doctor"):
                        continue
                    key = (toks, cid)
                    prev_r = best_rule.get(key)
                    if prev_r is None or _KIND_RANK[norm_kind] > _KIND_RANK[prev_r.kind]:
                        best_rule[key] = AliasRule(toks, cid, norm_kind)

        alias_map: dict[tuple[str, ...], list[AliasRule]] = defaultdict(list)
        for rule in best_rule.values():
            alias_map[rule.tokens].append(rule)
        for rules in alias_map.values():
            rules.sort(key=lambda r: (-_KIND_RANK[r.kind], -self.priority[r.char_id], r.char_id))

        self.alias_map = alias_map
        self.by_first_tok: dict[str, list[tuple[str, ...]]] = defaultdict(list)
        for toks in alias_map:
            self.by_first_tok[toks[0]].append(toks)
        for k in self.by_first_tok:
            self.by_first_tok[k].sort(key=lambda t: (-len(t), t))

    def _scan_candidate_mentions(
        self,
        text: str,
        quote_ranges: tuple[tuple[int, int], ...],
    ) -> list[tuple[int, int, str, bool, bool, tuple[str, ...], list[AliasRule]]]:
        """Tokenize and locate longest-match alias rule spans once per sentence."""
        tok_matches = list(_TOKEN_RE.finditer(text))
        if not tok_matches:
            return []
        tok_norms: list[str] = []
        tok_is_poss: list[bool] = []
        for m in tok_matches:
            raw_tok = m.group(0)
            is_poss = len(raw_tok) > 2 and raw_tok.endswith(("'s", "’s", "'S", "’S"))
            tok_is_poss.append(is_poss)
            tok_norms.append(norm_word(raw_tok[:-2] if is_poss else raw_tok))

        candidates: list[tuple[int, int, str, bool, bool, tuple[str, ...], list[AliasRule]]] = []
        i = 0
        n = len(tok_norms)
        while i < n:
            cands = self.by_first_tok.get(tok_norms[i])
            if not cands:
                i += 1
                continue
            matched_len = 0
            matched_toks: tuple[str, ...] | None = None
            for toks in cands:
                L = len(toks)
                if i + L <= n and tuple(tok_norms[i : i + L]) == toks:
                    matched_len = L
                    matched_toks = toks
                    break
            if matched_toks is None:
                i += 1
                continue

            rules = self.alias_map[matched_toks]
            has_strong = rules[0].kind == "strong"

            # Shield 1: drop bare patronymics (but never strong surnames).
            last_tok = tok_norms[i + matched_len - 1]
            if matched_len == 1 and not has_strong and last_tok.endswith(_PATRONYMIC_SUFFIXES):
                i += 1
                continue

            # Shield 2: drop 1-token first name immediately followed by an unmatched
            # patronymic (e.g. "Nikolay Parfenovich" != Kolya/Snegiryov; "Mikhail Makarovich" != Rakitin).
            if (
                matched_len == 1
                and not has_strong
                and i + 1 < n
                and tok_norms[i + 1].endswith(_PATRONYMIC_SUFFIXES)
            ):
                i += 2
                continue

            st = tok_matches[i].start()
            last_idx = i + matched_len - 1
            en = tok_matches[last_idx].end() - (2 if tok_is_poss[last_idx] else 0)
            in_q = any(qs <= st < qe for qs, qe in quote_ranges)
            candidates.append(
                (st, en, text[st:en], in_q, tok_is_poss[last_idx], matched_toks, rules)
            )
            i += matched_len
        return candidates

    def _resolve_candidate_mentions(
        self,
        candidates: list[tuple[int, int, str, bool, bool, tuple[str, ...], list[AliasRule]]],
        chapter_bindings: dict[str, str],
        in_scene: list[str],
    ) -> list[dict]:
        """Disambiguate pre-scanned alias spans against live bindings and scene state."""
        mentions: list[dict] = []
        for st, en, snippet, in_q, is_poss, matched_toks, rules in candidates:
            chosen = self._disambiguate(rules, matched_toks, chapter_bindings, in_scene)
            if chosen is None:
                continue
            if chosen.kind == "strong":
                if len(matched_toks) >= 2 and matched_toks[0] not in _NON_BINDING_PREFIXES:
                    chapter_bindings[matched_toks[0]] = chosen.char_id
                if chosen.char_id in _CANONICAL_FIRST_BINDINGS:
                    for bind_key in _CANONICAL_FIRST_BINDINGS[chosen.char_id]:
                        chapter_bindings[bind_key] = chosen.char_id
            mentions.append(
                {
                    "start": st,
                    "end": en,
                    "char_id": chosen.char_id,
                    "text": snippet,
                    "kind": chosen.kind,
                    "in_quote": in_q,
                    "is_poss": is_poss,
                }
            )
        return mentions

    def _find_mentions_in_text(
        self,
        text: str,
        quote_ranges: tuple[tuple[int, int], ...],
        chapter_bindings: dict[str, str],
        in_scene: list[str],
    ) -> list[dict]:
        """Return list of {start, end, char_id, text, kind, in_quote} strictly longest-match."""
        candidates = self._scan_candidate_mentions(text, quote_ranges)
        return self._resolve_candidate_mentions(candidates, chapter_bindings, in_scene)

    def _disambiguate(
        self,
        rules: list[AliasRule],
        toks: tuple[str, ...],
        chapter_bindings: dict[str, str],
        in_scene: list[str],
    ) -> AliasRule | None:
        if len(rules) == 1:
            r = rules[0]
            if r.kind == "ambiguous" and r.char_id not in in_scene:
                return None
            return r

        # Filter to strongest kind available (rules are pre-sorted by kind rank)
        top_rank = _KIND_RANK[rules[0].kind]
        best = [r for r in rules if _KIND_RANK[r.kind] == top_rank]
        if len(best) == 1:
            r = best[0]
            if r.kind == "ambiguous" and r.char_id not in in_scene:
                return None
            return r

        cand_ids = {r.char_id for r in best}
        # 1. Chapter-local binding memory
        bound = chapter_bindings.get(toks[0])
        if bound in cand_ids:
            return next(r for r in best if r.char_id == bound)

        # 2. Currently in-scene candidate
        in_scene_hits = [r for r in best if r.char_id in in_scene]
        if in_scene_hits:
            return min(in_scene_hits, key=lambda r: (-self.priority[r.char_id], r.char_id))

        # For ambiguous-only groups, don't hallucinate someone if unbound and off-stage
        if top_rank == 0:
            return None

        # 3. Circle / connection affinity with active scene
        if in_scene:
            def _aff_score(r: AliasRule) -> tuple[int, int, str]:
                cid = r.char_id
                aff = sum(1 for s in in_scene if s in self.affinity[cid])
                circ = sum(1 for s in in_scene if self.circle_of[s] == self.circle_of[cid])
                return (-(aff * 2 + circ), -self.priority[cid], cid)
            return min(best, key=_aff_score)

        # 4. Priority tie-break
        return min(best, key=lambda r: (-self.priority[r.char_id], r.char_id))

    @staticmethod
    def _enclosing_quote(
        quote_ranges: tuple[tuple[int, int], ...],
        pos: int,
    ) -> tuple[int, int] | None:
        for qs, qe in quote_ranges:
            if qs <= pos < qe:
                return (qs, qe)
        return None

    @classmethod
    def _is_scare_quote(
        cls,
        quote_ranges: tuple[tuple[int, int], ...],
        pos: int,
        para_quoted_ratio: float,
    ) -> bool:
        if para_quoted_ratio >= 0.15:
            return False
        qr = cls._enclosing_quote(quote_ranges, pos)
        return qr is not None and (qr[1] - qr[0]) <= 28

    @classmethod
    def _is_vocative_in_quote(
        cls,
        text: str,
        quote_ranges: tuple[tuple[int, int], ...],
        st: int,
        en: int,
    ) -> bool:
        qr = cls._enclosing_quote(quote_ranges, st)
        if qr is None:
            return False
        qs, qe = qr
        q_before = text[qs:st].lstrip("\"'“‘—– \t")
        q_after = text[en:qe].rstrip("\"'”’ \t")
        # Quote-initial vocative: "Alyosha, listen..." / "Oh, Mitya!"
        if len(q_before) <= 22 and _VOCATIVE_LEADIN_RE.match(q_before):
            after_s = q_after.lstrip()
            if not after_s or after_s[0] in (",", "!", "?", "—", "–", "…"):
                return True
        # Quote-final / parenthetical vocative (excluding appositives like "his brother, Alyosha,")
        if _VOCATIVE_FINAL_PREFIX_RE.search(q_before) and not _VOCATIVE_APPOSITIVE_RE.search(q_before):
            if _VOCATIVE_FINAL_TAIL_RE.match(q_after):
                return True
            if q_after.lstrip().startswith(","):
                return True
        return False

    @staticmethod
    def _is_leading_subordinate(text: str, st: int, en: int) -> bool:
        prefix = text[:st]
        if "," in prefix:
            return False
        if not _LEADING_SUBORD_RE.match(prefix):
            return False
        return "," in text[en:]

    @staticmethod
    def _is_main_clause_subject(text: str, st: int) -> bool:
        prefix = text[:st]
        if not prefix.strip():
            return True
        # Split on strong clause boundaries first
        tail = _CLAUSE_SPLIT_RE.split(prefix)[-1]
        if "," not in tail:
            return bool(_SUBJECT_LEADIN_RE.match(tail))
        # Allow main-clause subject right after a leading adverb, subordinate clause, or coordinator
        first_comma = tail.find(",")
        before_first = tail[:first_comma]
        after_last = tail.rsplit(",", 1)[-1]
        if _LEADING_ADVERB_COMMA_RE.match(before_first) and _SUBJECT_LEADIN_RE.match(after_last):
            return True
        if _LEADING_SUBORD_RE.match(before_first) and _SUBJECT_LEADIN_RE.match(after_last):
            return True
        if _COORD_AFTER_COMMA_RE.match(after_last) and _SUBJECT_LEADIN_RE.match(after_last):
            return True
        return False

    @staticmethod
    def _sent_dialogue_ratio(
        text: str,
        quote_ranges: tuple[tuple[int, int], ...],
        para_quoted_ratio: float,
    ) -> float:
        if not text or not quote_ranges:
            return 0.0
        q_chars = 0
        for qs, qe in quote_ranges:
            span_len = max(0, qe - qs)
            if para_quoted_ratio < 0.15 and span_len <= 28:
                continue
            q_chars += span_len
        return min(1.0, q_chars / max(1, len(text)))

    def _score_sentence_mentions(
        self,
        text: str,
        unquoted: str,
        quote_ranges: tuple[tuple[int, int], ...],
        hits: list[dict],
        para_quoted_ratio: float,
        s_dial_ratio: float,
        mention_starts: list[int],
        speech_positions: list[int],
        strict_speech_positions: list[int],
        exit_starts: list[int],
    ) -> dict:
        """Compute syntactic/discourse weights for every entity hit in one sentence."""
        unq_raw: dict[str, list[tuple[float, bool]]] = defaultdict(list)
        pres_raw: dict[str, list[float]] = defaultdict(list)
        narr_pres_raw: dict[str, list[float]] = defaultdict(list)
        qtopic_raw: dict[str, list[float]] = defaultdict(list)
        speech_tagged: list[str] = []
        mentioned_only: list[str] = []
        exit_cids: set[str] = set()
        exit_subject_cands: list[tuple[int, str]] = []

        active_speech_pos = (
            speech_positions
            if (s_dial_ratio > 0.0 or para_quoted_ratio >= 0.12)
            else strict_speech_positions
        )

        for h in hits:
            cid = h["char_id"]
            st = h["start"]
            en = h["end"]
            is_poss = bool(h.get("is_poss", False))
            strong_mult = 1.15 if h["kind"] in ("strong", "first") else 1.0
            in_dialogue_quote = h["in_quote"] and not self._is_scare_quote(
                quote_ranges, st, para_quoted_ratio
            )

            if in_dialogue_quote:
                if self._is_vocative_in_quote(text, quote_ranges, st, en):
                    pres_raw[cid].append(1.0)
                    qtopic_raw[cid].append(0.65 * strong_mult)
                else:
                    qtopic_raw[cid].append(1.0 * strong_mult)
                    mentioned_only.append(cid)
                continue

            # Unquoted narration (or short scare-quoted sobriquet inside narration)
            is_prep = bool(_PREP_BEFORE_RE.search(text[:st]))
            is_speech_tag = False
            if active_speech_pos and not is_poss and not is_prep:
                for sp in active_speech_pos:
                    if abs(st - sp) <= 45:
                        lo, hi = (en, sp) if st < sp else (sp, st)
                        if ";" not in unquoted[lo:hi] and not any(
                            qs >= lo and qe <= hi for qs, qe in quote_ranges
                        ):
                            is_speech_tag = True
                            break

            is_main_subj = self._is_main_clause_subject(text, st)
            is_post_mention = False
            if mention_starts and not is_main_subj:
                for ms in mention_starts:
                    if 0 < st - ms <= 60 and _SENT_CLAUSE_SEP_RE.search(unquoted[ms:st]) is None:
                        is_post_mention = True
                        break
            is_leading_sub = self._is_leading_subordinate(text, st, en)

            if is_speech_tag:
                w_focus = 2.2 * strong_mult
                w_pres = 2.4 * strong_mult
                is_peripheral = False
                if cid not in speech_tagged:
                    speech_tagged.append(cid)
                exit_subject_cands.append((en, cid))
            elif is_post_mention:
                w_focus = 0.40 * strong_mult
                w_pres = 0.0
                is_peripheral = True
                mentioned_only.append(cid)
            elif is_leading_sub:
                w_focus = 0.45 * strong_mult
                w_pres = 0.45 * strong_mult
                is_peripheral = True
            elif is_poss:
                w_focus = 0.75 * strong_mult
                w_pres = 0.65 * strong_mult
                is_peripheral = False
            elif is_prep:
                w_focus = 0.75 * strong_mult
                w_pres = 0.75 * strong_mult
                is_peripheral = False
            elif is_main_subj:
                w_focus = 1.80 * strong_mult
                w_pres = 1.80 * strong_mult
                is_peripheral = False
                exit_subject_cands.append((en, cid))
            else:
                w_focus = 1.05 * strong_mult
                w_pres = 1.05 * strong_mult
                is_peripheral = False
                exit_subject_cands.append((en, cid))

            unq_raw[cid].append((w_focus, is_peripheral))
            if w_pres > 0.0:
                pres_raw[cid].append(w_pres)
                narr_pres_raw[cid].append(w_pres)

        # Attribute each exit verb strictly to the nearest preceding clause subject within 45 chars
        if exit_starts and exit_subject_cands:
            for ex in exit_starts:
                best_cid: str | None = None
                best_en = -1
                for hit_en, cid in exit_subject_cands:
                    if hit_en <= ex and (ex - hit_en) <= 45 and hit_en > best_en:
                        if _SENT_CLAUSE_SEP_RE.search(unquoted[hit_en:ex]) is None:
                            best_en = hit_en
                            best_cid = cid
                if best_cid is not None:
                    exit_cids.add(best_cid)

        def _combine_diminishing(vals: list[float]) -> float:
            if not vals:
                return 0.0
            ordered = sorted(vals, reverse=True)
            return ordered[0] + 0.35 * sum(ordered[1:])

        focus_w: dict[str, float] = {}
        sole_unquoted = len(unq_raw) == 1
        for cid, items in unq_raw.items():
            base = _combine_diminishing([w for w, _ in items])
            has_non_peripheral = any(not periph for _, periph in items)
            if sole_unquoted and has_non_peripheral:
                base *= 1.15
            focus_w[cid] = base

        presence_w = {cid: _combine_diminishing(vals) for cid, vals in pres_raw.items()}
        narr_presence_w = {cid: _combine_diminishing(vals) for cid, vals in narr_pres_raw.items()}
        quote_topic_w = {cid: _combine_diminishing(vals) for cid, vals in qtopic_raw.items()}
        if len(quote_topic_w) == 1:
            only_cid = next(iter(quote_topic_w))
            quote_topic_w[only_cid] *= 1.10

        return {
            "focus_w": focus_w,
            "presence_w": presence_w,
            "narr_presence_w": narr_presence_w,
            "quote_topic_w": quote_topic_w,
            "speech_tagged": speech_tagged,
            "mentioned_only": list(dict.fromkeys(mentioned_only)),
            "exit_cids": exit_cids,
            "has_pronoun_continuity": (not hits) and bool(_PRONOUN_CONTINUITY_RE.search(unquoted)),
        }

    def compile(
        self,
        novel: ParsedNovel,
        sent_times: dict[int, tuple[float, float]],
    ) -> tuple[list[tuple], list[tuple]]:
        """Return (sentence_rows, scene_span_rows) ready for atomic SQLite swap."""
        sentence_rows: list[tuple] = []
        raw_spans: list[dict] = []
        chapter_by_id = {ch.chapter_id: ch for ch in novel.chapters}

        # Group paragraphs by chapter preserving novel order
        paras_by_chapter: list[tuple[int, list]] = []
        for para in novel.paragraphs:
            if not para.sent_ids:
                continue
            if not paras_by_chapter or paras_by_chapter[-1][0] != para.chapter_id:
                paras_by_chapter.append((para.chapter_id, [para]))
            else:
                paras_by_chapter[-1][1].append(para)

        # Dual-salience hyperparameters (time-domain, book-agnostic)
        TAU_FOCUS = 50.0
        TAU_PRES = 180.0
        LOOKAHEAD_SEC = 55.0
        THETA_ENTER_FOCUS = 1.20
        THETA_KEEP_FOCUS = 0.50
        THETA_ENTER_PRES = 1.15
        THETA_KEEP_PRES_SMALL = 0.15
        THETA_KEEP_PRES_CROWD = 0.55
        CAST_DWELL_SEC = 18.0
        REORDER_DWELL_SEC = 25.0
        SWAP_MARGIN = 1.30
        MONOLOGUE_HOLD_SEC = 45.0
        TWO_HANDER_HOLD_SWAP_SEC = 50.0

        for ch_id, ch_paras in paras_by_chapter:
            ch_meta = chapter_by_id.get(ch_id)
            if ch_meta is not None:
                current_location, is_mobile_chapter = _chapter_location_config(
                    ch_meta.book_idx, ch_meta.chapter_num
                )
            else:
                current_location, is_mobile_chapter = "town_overview", False
            pending_loc: str | None = None
            pending_loc_streak = 0
            pending_para_idx = -1

            # Build chapter sentence stream + Pass 1 preliminary scan (isolated bindings;
            # used strictly for rolling dialogue-mode detection and causal lookahead confirmation).
            ch_recs: list[dict] = []
            p1_bindings: dict[str, str] = {}
            p1_recent: list[str] = []
            seg_id = 0

            for para in ch_paras:
                if para.is_scene_break or para.is_time_jump:
                    seg_id += 1
                    p1_recent = []
                    pending_loc = None
                    pending_loc_streak = 0
                    pending_para_idx = -1

                para_unquoted = _unquoted_text(para.text, para.quote_ranges)
                para_has_strict_speech = bool(_STRICT_SPEECH_VERB_RE.search(para_unquoted))

                para_rec_indices: list[int] = []
                for pos_in_para, sid in enumerate(para.sent_ids):
                    s = novel.sentences[sid]
                    st, en = sent_times[sid]
                    unquoted = _unquoted_text(s.text, s.quote_ranges)
                    current_location, pending_loc, pending_loc_streak, pending_para_idx = _resolve_location(
                        unquoted,
                        current_location,
                        is_mobile=is_mobile_chapter,
                        pending_loc=pending_loc,
                        pending_streak=pending_loc_streak,
                        para_idx=para.para_idx,
                        pending_para_idx=pending_para_idx,
                    )
                    mention_starts = [mm.start() for mm in _MENTION_VERB_RE.finditer(unquoted)]
                    exit_starts = [em.start() for em in _EXIT_VERB_RE.finditer(unquoted)]
                    speech_positions = [sm.start() for sm in _SPEECH_VERB_RE.finditer(unquoted)]
                    strict_speech_positions = [
                        sm.start() for sm in _STRICT_SPEECH_VERB_RE.finditer(unquoted)
                    ]
                    sent_has_strict = bool(strict_speech_positions)
                    s_dial_ratio = self._sent_dialogue_ratio(
                        s.text, s.quote_ranges, para.quoted_ratio
                    )

                    cand_mentions = self._scan_candidate_mentions(s.text, s.quote_ranges)
                    p1_hits = self._resolve_candidate_mentions(
                        cand_mentions, p1_bindings, p1_recent
                    )
                    p1_scored = self._score_sentence_mentions(
                        s.text,
                        unquoted,
                        s.quote_ranges,
                        p1_hits,
                        para.quoted_ratio,
                        s_dial_ratio,
                        mention_starts,
                        speech_positions,
                        strict_speech_positions,
                        exit_starts,
                    )
                    for h in p1_hits:
                        if not h["in_quote"] and h["kind"] in ("strong", "first"):
                            cid = h["char_id"]
                            if cid in p1_recent:
                                p1_recent.remove(cid)
                            p1_recent.append(cid)
                            if len(p1_recent) > 4:
                                p1_recent.pop(0)

                    rec_idx = len(ch_recs)
                    para_rec_indices.append(rec_idx)
                    ch_recs.append(
                        {
                            "sent": s,
                            "para": para,
                            "seg_id": seg_id,
                            "st": st,
                            "en": en,
                            "dur": max(0.0, en - st),
                            "is_para_start": pos_in_para == 0,
                            "para_rec_indices": para_rec_indices,
                            "para_has_strict_speech": para_has_strict_speech,
                            "unquoted": unquoted,
                            "mention_starts": mention_starts,
                            "exit_starts": exit_starts,
                            "speech_positions": speech_positions,
                            "strict_speech_positions": strict_speech_positions,
                            "sent_has_strict": sent_has_strict,
                            "s_dial_ratio": s_dial_ratio,
                            "location_id": current_location,
                            "cand_mentions": cand_mentions,
                            "p1_scored": p1_scored,
                        }
                    )

                if pending_loc is not None and pending_para_idx != para.para_idx:
                    pending_loc = None
                    pending_loc_streak = 0
                    pending_para_idx = -1

            # Pass 2: strictly causal sentence-level dual-salience state machine
            chapter_bindings: dict[str, str] = {}
            F: dict[str, float] = {}
            P: dict[str, float] = {}
            last_heard_s: dict[str, float] = {}
            last_spoke_s: dict[str, float] = {}
            mentioned_until: dict[str, float] = {}
            active_in_scene: list[str] = []
            prev_display: list[str] = []
            prev_monologue_topic: str | None = None
            current_speaker: str | None = None
            last_speaker: str | None = None
            speaker_hold_start_s = 0.0
            unquoted_speaker_streak_s = 0.0
            unquoted_mode_streak_s = 0.0
            current_mode = "focus"
            last_cast_change_s = -1e9
            last_reorder_s = -1e9
            prev_st: float | None = None
            prev_seg = -1

            def _lookahead_confirm(rec_i: int, cid: str, channel: str) -> float:
                """Strictly causal validation bonus: only ever invoked for a cid ALREADY spoken at rec_i."""
                cur = ch_recs[rec_i]
                base_st = cur["st"]
                cur_seg = cur["seg_id"]
                total = 0.0
                j = rec_i + 1
                while j < len(ch_recs):
                    nxt = ch_recs[j]
                    if nxt["seg_id"] != cur_seg:
                        break
                    dt_fut = nxt["st"] - base_st
                    if dt_fut > LOOKAHEAD_SEC:
                        break
                    if dt_fut > 0.0:
                        fw = nxt["p1_scored"][channel].get(cid, 0.0)
                        if fw > 0.0:
                            total += fw * (0.5 ** (dt_fut / TAU_FOCUS))
                    j += 1
                return min(1.25, 0.60 * total)

            def _rolling_dialogue_stats(rec_i: int) -> tuple[float, bool, int]:
                cur = ch_recs[rec_i]
                cur_st = cur["st"]
                cur_seg = cur["seg_id"]
                cur_pidx = cur["para"].para_idx
                q_weighted = 0.0
                dur_total = 0.0
                has_strict = False
                speech_turns = 0
                last_b_pidx = -1
                cur_pidx_counted = False

                # Scan backward up to 60s within same scene segment
                j = rec_i
                while j >= 0:
                    r = ch_recs[j]
                    if r["seg_id"] != cur_seg or (cur_st - r["st"]) > 60.0:
                        break
                    d = max(1.0, r["dur"])
                    q_weighted += r["s_dial_ratio"] * d
                    dur_total += d
                    if r["sent_has_strict"]:
                        has_strict = True
                    pidx = r["para"].para_idx
                    if r["p1_scored"]["speech_tagged"] and pidx != last_b_pidx:
                        last_b_pidx = pidx
                        speech_turns += 1
                        if pidx == cur_pidx:
                            cur_pidx_counted = True
                    j -= 1

                # Scan forward up to 25s within same scene segment (mode signal only; zero entity leakage)
                last_f_pidx = cur_pidx if cur_pidx_counted else -1
                j = rec_i + 1
                while j < len(ch_recs):
                    r = ch_recs[j]
                    if r["seg_id"] != cur_seg or (r["st"] - cur_st) > 25.0:
                        break
                    d = max(1.0, r["dur"])
                    q_weighted += r["s_dial_ratio"] * d
                    dur_total += d
                    if r["sent_has_strict"]:
                        has_strict = True
                    pidx = r["para"].para_idx
                    if r["p1_scored"]["speech_tagged"] and pidx != last_f_pidx:
                        last_f_pidx = pidx
                        speech_turns += 1
                    j += 1

                return (q_weighted / max(1.0, dur_total), has_strict, speech_turns)

            for i, rec in enumerate(ch_recs):
                s = rec["sent"]
                para = rec["para"]
                st = rec["st"]
                en = rec["en"]
                dur = rec["dur"]
                seg = rec["seg_id"]

                if seg != prev_seg:
                    F = {}
                    P = {}
                    last_heard_s = {}
                    last_spoke_s = {}
                    mentioned_until = {}
                    active_in_scene = []
                    prev_display = []
                    prev_monologue_topic = None
                    current_speaker = None
                    last_speaker = None
                    speaker_hold_start_s = st
                    unquoted_speaker_streak_s = 0.0
                    unquoted_mode_streak_s = 0.0
                    last_cast_change_s = -1e9
                    last_reorder_s = -1e9
                    prev_st = st
                    prev_seg = seg
                    r_q, r_strict, r_turns = _rolling_dialogue_stats(i)
                    current_mode = (
                        "scene"
                        if (r_q >= 0.22 and (r_strict or r_turns >= 2 or r_q >= 0.45))
                        else "focus"
                    )

                # Extract true mentions using cached spans + live active_in_scene & causal chapter_bindings
                hits = self._resolve_candidate_mentions(
                    rec["cand_mentions"], chapter_bindings, active_in_scene
                )
                spans_json = json.dumps(
                    [
                        {
                            "start": h["start"],
                            "end": h["end"],
                            "char_id": h["char_id"],
                            "text": h["text"],
                        }
                        for h in hits
                    ],
                    ensure_ascii=False,
                )
                sentence_rows.append(
                    (s.sent_id, s.chapter_id, round(st, 3), round(en, 3), s.text, spans_json)
                )

                scored = self._score_sentence_mentions(
                    s.text,
                    rec["unquoted"],
                    s.quote_ranges,
                    hits,
                    para.quoted_ratio,
                    rec["s_dial_ratio"],
                    rec["mention_starts"],
                    rec["speech_positions"],
                    rec["strict_speech_positions"],
                    rec["exit_starts"],
                )

                # Continuous exponential decay (halved across pronoun-continuity sentences)
                raw_dt = max(0.0, st - (prev_st if prev_st is not None else st))
                eff_dt = raw_dt * (0.5 if scored["has_pronoun_continuity"] else 1.0)
                prev_st = st
                if eff_dt > 0.0:
                    f_decay = 0.5 ** (eff_dt / TAU_FOCUS)
                    p_decay = 0.5 ** (eff_dt / TAU_PRES)
                    F = {c: v * f_decay for c, v in F.items() if v * f_decay >= 0.03}
                    P = {c: v * p_decay for c, v in P.items() if v * p_decay >= 0.03}

                # Rolling-window mode classification with calm hysteresis
                r_q, r_strict, r_turns = _rolling_dialogue_stats(i)
                if rec["s_dial_ratio"] < 0.08 and not scored["speech_tagged"]:
                    unquoted_mode_streak_s += dur
                else:
                    unquoted_mode_streak_s = 0.0

                if current_mode == "focus":
                    if r_q >= 0.22 and (r_strict or r_turns >= 2 or r_q >= 0.45):
                        current_mode = "scene"
                else:
                    if (
                        unquoted_mode_streak_s >= 75.0
                        and r_q < 0.08
                        and not scored["speech_tagged"]
                    ):
                        current_mode = "focus"
                        current_speaker = None
                        last_speaker = None

                # Update Focus & Presence from current sentence's unquoted/vocative hits
                focus_w = scored["focus_w"]
                presence_w = scored["presence_w"]
                narr_presence_w = scored["narr_presence_w"]
                quote_topic_w = scored["quote_topic_w"]
                speech_tagged = scored["speech_tagged"]
                exit_cids = scored["exit_cids"]

                for cid, wf in focus_w.items():
                    last_heard_s[cid] = st
                    bonus = _lookahead_confirm(i, cid, "focus_w")
                    F[cid] = F.get(cid, 0.0) + wf + bonus

                for cid, wp in presence_w.items():
                    last_heard_s[cid] = st
                    if cid in exit_cids and cid in active_in_scene:
                        P[cid] = 0.0
                        F[cid] = min(F.get(cid, 0.0), 0.30)
                        if current_speaker == cid:
                            current_speaker = None
                        if last_speaker == cid:
                            last_speaker = None
                    else:
                        p_bonus = 0.35 * _lookahead_confirm(i, cid, "presence_w")
                        P[cid] = P.get(cid, 0.0) + wp + p_bonus

                # Check whether dramatic scene has any tracked physical presence (same threshold as scene cast)
                keep_p_thresh = (
                    THETA_KEEP_PRES_SMALL if len(active_in_scene) <= 2 else THETA_KEEP_PRES_CROWD
                )
                has_physical_presence = any(
                    P.get(c, 0.0) >= (keep_p_thresh if c in active_in_scene else THETA_ENTER_PRES)
                    for c in P
                ) or (current_speaker is not None and current_speaker in active_in_scene)

                # Untracked-speaker topic promotion (e.g., Book XII prosecutor/defense speeches)
                untracked_speech = (
                    current_mode == "scene"
                    and not has_physical_presence
                    and (rec["s_dial_ratio"] >= 0.15 or r_q >= 0.25)
                )

                if untracked_speech and quote_topic_w:
                    for cid, wq in quote_topic_w.items():
                        last_heard_s[cid] = st
                        q_bonus = _lookahead_confirm(i, cid, "quote_topic_w")
                        F[cid] = F.get(cid, 0.0) + 0.85 * wq + 0.85 * q_bonus

                eff_mode = "focus" if (current_mode == "focus" or not has_physical_presence) else "scene"
                active_speaking: list[str] = []

                if eff_mode == "focus":
                    current_speaker = None
                    last_speaker = None
                    prev_monologue_topic = None
                    unquoted_speaker_streak_s = 0.0

                    # Candidate selection with Schmitt-trigger retention
                    eligible = [
                        c
                        for c, sc in F.items()
                        if sc >= (THETA_KEEP_FOCUS if c in active_in_scene else THETA_ENTER_FOCUS)
                    ]
                    eligible.sort(
                        key=lambda c: (-F.get(c, 0.0), -last_heard_s.get(c, -1e9), -self.priority[c], c)
                    )

                    target_cast: list[str] = []
                    if eligible:
                        f1 = F[eligible[0]]
                        target_cast.append(eligible[0])
                        if len(eligible) >= 2:
                            c2 = eligible[1]
                            ratio2 = 0.30 if c2 in active_in_scene else 0.42
                            if F[c2] >= ratio2 * f1:
                                target_cast.append(c2)
                        if len(target_cast) == 2 and len(eligible) >= 3:
                            c3 = eligible[2]
                            in_cur = c3 in active_in_scene
                            if F[c3] >= (THETA_KEEP_FOCUS if in_cur else 1.40 * THETA_ENTER_FOCUS) and F[c3] >= (
                                (0.50 if in_cur else 0.65) * f1
                            ):
                                target_cast.append(c3)

                    # Cast dwell & reorder guards
                    if not target_cast:
                        new_cast: list[str] = []
                        if active_in_scene:
                            last_cast_change_s = st
                            last_reorder_s = st
                    elif not active_in_scene:
                        new_cast = target_cast
                        last_cast_change_s = st
                        last_reorder_s = st
                    elif set(target_cast) == set(active_in_scene):
                        # Same cast: reorder only after dwell + clear margin
                        if (
                            len(active_in_scene) >= 2
                            and target_cast != active_in_scene
                            and (st - last_reorder_s) >= REORDER_DWELL_SEC
                            and F.get(target_cast[0], 0.0) >= SWAP_MARGIN * max(0.01, F.get(active_in_scene[0], 0.0))
                        ):
                            new_cast = target_cast
                            last_reorder_s = st
                        else:
                            new_cast = list(active_in_scene)
                    elif set(active_in_scene).issubset(set(target_cast)):
                        # Immediate causal arrival when adding a co-subject
                        added = [c for c in target_cast if c not in active_in_scene]
                        if (
                            (st - last_reorder_s) >= REORDER_DWELL_SEC
                            and F.get(target_cast[0], 0.0) >= SWAP_MARGIN * max(0.01, F.get(active_in_scene[0], 0.0))
                        ):
                            new_cast = target_cast
                            last_reorder_s = st
                        else:
                            new_cast = list(active_in_scene) + added
                        last_cast_change_s = st
                    else:
                        # Replacement or shrinkage: allow immediately if incumbent expired, else enforce dwell + margin
                        dropped = [c for c in active_in_scene if c not in target_cast]
                        all_dropped_expired = all(F.get(c, 0.0) < THETA_KEEP_FOCUS for c in dropped)
                        challengers = [c for c in target_cast if c not in active_in_scene]
                        strong_override = bool(
                            challengers
                            and dropped
                            and (st - last_cast_change_s) >= CAST_DWELL_SEC
                            and max(F.get(c, 0.0) for c in challengers)
                            >= SWAP_MARGIN * max(0.01, min(F.get(c, 0.0) for c in dropped))
                        )
                        if all_dropped_expired or strong_override or (
                            not challengers and (st - last_cast_change_s) >= CAST_DWELL_SEC
                        ):
                            new_cast = target_cast
                            last_cast_change_s = st
                            last_reorder_s = st
                        else:
                            new_cast = list(active_in_scene)

                    active_in_scene = new_cast[:3]
                    display_in_scene = list(active_in_scene)
                    mode = "focus" if display_in_scene else "narration"

                else:
                    # Dramatic scene mode: physical room tracking + causal speaker attribution
                    para_has_dialogue = para.quoted_ratio >= 0.12
                    sent_has_dialogue = rec["s_dial_ratio"] >= 0.08 or bool(speech_tagged)

                    # Paragraph-internal speaker tag lookup ONLY for characters ALREADY on stage (zero spoilers!);
                    # scan backward first so later sentences don't revert to an earlier tag in the same paragraph.
                    para_incumbent_speaker: str | None = None
                    if para_has_dialogue and not speech_tagged:
                        para_idxs = rec["para_rec_indices"]
                        for pidx_rec in reversed(para_idxs):
                            if pidx_rec < i:
                                for cand in ch_recs[pidx_rec]["p1_scored"]["speech_tagged"]:
                                    if cand in active_in_scene:
                                        para_incumbent_speaker = cand
                                        break
                                if para_incumbent_speaker is not None:
                                    break
                        if para_incumbent_speaker is None:
                            for pidx_rec in para_idxs:
                                if pidx_rec > i:
                                    for cand in ch_recs[pidx_rec]["p1_scored"]["speech_tagged"]:
                                        if cand in active_in_scene:
                                            para_incumbent_speaker = cand
                                            break
                                    if para_incumbent_speaker is not None:
                                        break

                    # Update speaker state
                    if para_has_dialogue:
                        unquoted_speaker_streak_s = 0.0
                        prev_spk = current_speaker
                        chosen_spk: str | None = None
                        if speech_tagged:
                            chosen_spk = speech_tagged[0]
                        elif para_incumbent_speaker is not None:
                            chosen_spk = para_incumbent_speaker
                        elif rec["is_para_start"]:
                            narr_cands = [
                                c
                                for c in narr_presence_w
                                if P.get(c, 0.0) >= THETA_ENTER_PRES or c in active_in_scene
                            ]
                            if narr_cands and (
                                (para.quoted_ratio >= 0.25 and rec["para_has_strict_speech"])
                                or para.quoted_ratio >= 0.55
                            ):
                                chosen_spk = narr_cands[0]
                            elif (
                                not para.is_continuation_quote
                                and len(active_in_scene) == 2
                                and last_speaker in active_in_scene
                            ):
                                chosen_spk = (
                                    active_in_scene[1]
                                    if active_in_scene[0] == last_speaker
                                    else active_in_scene[0]
                                )
                            elif last_speaker in active_in_scene:
                                chosen_spk = last_speaker
                            elif len(active_in_scene) == 1 and para.quoted_ratio >= 0.35:
                                chosen_spk = active_in_scene[0]
                        else:
                            chosen_spk = current_speaker or (
                                last_speaker if last_speaker in active_in_scene else None
                            )

                        if chosen_spk is not None:
                            if chosen_spk != prev_spk:
                                speaker_hold_start_s = st
                            current_speaker = chosen_spk
                            last_speaker = chosen_spk
                            last_spoke_s[chosen_spk] = st
                            P[chosen_spk] = max(P.get(chosen_spk, 0.0), 2.50)
                            F[chosen_spk] = max(F.get(chosen_spk, 0.0), 1.50)
                            last_heard_s[chosen_spk] = st
                    else:
                        current_speaker = None
                        unquoted_speaker_streak_s += dur
                        if unquoted_speaker_streak_s >= 35.0:
                            last_speaker = None

                    # Embedded Topic Promotion during long tracked-orator monologues (e.g., Book VI Zosima)
                    monologue_active = (
                        current_speaker is not None
                        and (st - speaker_hold_start_s) >= MONOLOGUE_HOLD_SEC
                    )
                    if monologue_active and quote_topic_w:
                        for cid, wq in quote_topic_w.items():
                            if cid == current_speaker:
                                continue
                            last_heard_s[cid] = st
                            q_bonus = _lookahead_confirm(i, cid, "quote_topic_w")
                            F[cid] = F.get(cid, 0.0) + 0.75 * wq + 0.75 * q_bonus

                    # Physical scene cast selection (1–4 cards)
                    phys_cands = [
                        c
                        for c, pv in P.items()
                        if pv >= (keep_p_thresh if c in active_in_scene else THETA_ENTER_PRES)
                    ]
                    if current_speaker is not None and current_speaker not in phys_cands:
                        phys_cands.append(current_speaker)

                    def _scene_rank_key(cid: str) -> tuple[int, int, float, int, str]:
                        is_spk = 1 if cid == current_speaker else 0
                        recent_spk = 1 if (st - last_spoke_s.get(cid, -1e9)) <= 40.0 else 0
                        comp = P.get(cid, 0.0) + 0.50 * F.get(cid, 0.0)
                        return (-is_spk, -recent_spk, -comp, -self.priority[cid], cid)

                    phys_cands.sort(key=_scene_rank_key)
                    target_scene = phys_cands[:4]

                    # Scene cast dwell & anti-ping-pong order lock
                    if not target_scene:
                        new_scene: list[str] = []
                        if active_in_scene:
                            last_cast_change_s = st
                            last_reorder_s = st
                    elif not active_in_scene:
                        new_scene = target_scene
                        last_cast_change_s = st
                        last_reorder_s = st
                    elif set(target_scene) == set(active_in_scene):
                        if len(active_in_scene) == 2:
                            # Two-person dialogue lock: zero ping-pong on alternating turns
                            if (
                                current_speaker == active_in_scene[1]
                                and (st - speaker_hold_start_s) >= TWO_HANDER_HOLD_SWAP_SEC
                                and (st - last_reorder_s) >= REORDER_DWELL_SEC
                            ):
                                new_scene = [active_in_scene[1], active_in_scene[0]]
                                last_reorder_s = st
                            else:
                                new_scene = list(active_in_scene)
                        elif len(active_in_scene) >= 3:
                            old_top = active_in_scene[0]
                            new_top = target_scene[0]
                            old_comp = P.get(old_top, 0.0) + 0.50 * F.get(old_top, 0.0)
                            new_comp = P.get(new_top, 0.0) + 0.50 * F.get(new_top, 0.0)
                            spk_promote = (
                                new_top == current_speaker
                                and (st - speaker_hold_start_s) >= 15.0
                            )
                            if (
                                new_top != old_top
                                and (st - last_reorder_s) >= REORDER_DWELL_SEC
                                and (spk_promote or new_comp >= SWAP_MARGIN * max(0.01, old_comp))
                            ):
                                new_scene = target_scene
                                last_reorder_s = st
                            else:
                                new_scene = list(active_in_scene)
                        else:
                            new_scene = list(active_in_scene)
                    else:
                        # Membership change: preserve relative anchor order for incumbents when merely adding
                        dropped = [c for c in active_in_scene if c not in target_scene]
                        added = [c for c in target_scene if c not in active_in_scene]
                        urgent_add = current_speaker in added
                        if (
                            not urgent_add
                            and dropped
                            and not added
                            and (st - last_cast_change_s) < CAST_DWELL_SEC
                            and all(P.get(c, 0.0) >= 0.35 for c in dropped)
                        ):
                            new_scene = list(active_in_scene)
                        else:
                            if not dropped and added and len(active_in_scene) == 2 and current_speaker in active_in_scene:
                                new_scene = list(active_in_scene) + added
                            else:
                                new_scene = target_scene
                            last_cast_change_s = st
                            last_reorder_s = st

                    active_in_scene = new_scene[:4]

                    # Optional embedded monologue topic slot kept strictly out of physical active_in_scene
                    display_topic: str | None = None
                    if monologue_active and len(active_in_scene) < 4:
                        topic_cands = [
                            c
                            for c, fv in F.items()
                            if c not in active_in_scene
                            and fv >= (0.60 if c == prev_monologue_topic else 1.55)
                        ]
                        if topic_cands:
                            topic_cands.sort(
                                key=lambda c: (-F.get(c, 0.0), -last_heard_s.get(c, -1e9), -self.priority[c], c)
                            )
                            display_topic = topic_cands[0]
                    prev_monologue_topic = display_topic
                    display_in_scene = (
                        [*active_in_scene, display_topic]
                        if display_topic is not None
                        else list(active_in_scene)
                    )

                    if (
                        current_speaker is not None
                        and current_speaker in active_in_scene
                        and sent_has_dialogue
                    ):
                        active_speaking = [current_speaker]
                    else:
                        active_speaking = []
                    mode = "scene" if display_in_scene else "narration"

                # Update Mentioned strip (strictly causal & deterministic total order)
                seen_in_sent = dict.fromkeys(
                    (*focus_w, *presence_w, *quote_topic_w, *scored["mentioned_only"])
                )
                for cid in seen_in_sent:
                    if cid not in display_in_scene:
                        mentioned_until[cid] = max(mentioned_until.get(cid, 0.0), en + 55.0)
                for cid in prev_display:
                    if cid not in display_in_scene:
                        mentioned_until[cid] = max(mentioned_until.get(cid, 0.0), en + 45.0)
                prev_display = list(display_in_scene)

                mentioned_until = {
                    cid: exp
                    for cid, exp in mentioned_until.items()
                    if exp > st and cid not in display_in_scene
                }
                active_mentioned = [
                    cid
                    for cid, _ in sorted(
                        mentioned_until.items(),
                        key=lambda kv: (-kv[1], -F.get(kv[0], 0.0), -self.priority[kv[0]], kv[0]),
                    )
                ][:6]

                raw_spans.append(
                    {
                        "chapter_id": ch_id,
                        "seg_id": seg,
                        "start_sec": st,
                        "end_sec": en,
                        "mode": mode,
                        "speaking": active_speaking,
                        "in_scene": display_in_scene,
                        "mentioned": active_mentioned,
                        "location_id": rec["location_id"],
                    }
                )

        # Pass 1: merge identical adjacent spans & bounded micro-narration gaps (<= 8s total, never crossing seg_id)
        merged: list[dict] = []
        bridged_sec = 0.0
        for sp in raw_spans:
            if (
                merged
                and merged[-1]["chapter_id"] == sp["chapter_id"]
                and merged[-1]["seg_id"] == sp["seg_id"]
            ):
                prev = merged[-1]
                if (
                    prev["mode"] == sp["mode"]
                    and prev["in_scene"] == sp["in_scene"]
                    and prev["speaking"] == sp["speaking"]
                    and prev["mentioned"] == sp["mentioned"]
                    and prev["location_id"] == sp["location_id"]
                ):
                    prev["end_sec"] = sp["end_sec"]
                    bridged_sec = 0.0
                    continue
                gap_dur = sp["end_sec"] - sp["start_sec"]
                if (
                    sp["mode"] == "narration"
                    and prev["in_scene"]
                    and not prev["speaking"]
                    and prev["location_id"] == sp["location_id"]
                    and (bridged_sec + gap_dur) <= 8.0
                ):
                    prev["end_sec"] = sp["end_sec"]
                    if sp["mentioned"]:
                        prev_in_set = set(prev["in_scene"])
                        prev["mentioned"] = list(
                            dict.fromkeys(
                                [*prev["mentioned"], *(c for c in sp["mentioned"] if c not in prev_in_set)]
                            )
                        )[:6]
                    bridged_sec += gap_dur
                    continue
            merged.append(sp)
            bridged_sec = 0.0

        # Pass 2: suppress brief A -> B... -> A foreground cast blips (< 15s, same seg_id, no unique speaker inside B)
        cast_runs: list[tuple[int, int, int, int, str, tuple[str, ...]]] = []
        idx = 0
        while idx < len(merged):
            ch_id = merged[idx]["chapter_id"]
            seg_id_r = merged[idx]["seg_id"]
            loc_id = merged[idx]["location_id"]
            cast_key = tuple(merged[idx]["in_scene"])
            end_idx = idx + 1
            while (
                end_idx < len(merged)
                and merged[end_idx]["chapter_id"] == ch_id
                and merged[end_idx]["seg_id"] == seg_id_r
                and merged[end_idx]["location_id"] == loc_id
                and tuple(merged[end_idx]["in_scene"]) == cast_key
            ):
                end_idx += 1
            cast_runs.append((idx, end_idx, ch_id, seg_id_r, loc_id, cast_key))
            idx = end_idx

        for r_idx in range(1, len(cast_runs) - 1):
            _, _, prev_ch, prev_seg_r, prev_loc, prev_cast = cast_runs[r_idx - 1]
            r_start, r_end, cur_ch, cur_seg_r, cur_loc, cur_cast = cast_runs[r_idx]
            _, _, next_ch, next_seg_r, next_loc, next_cast = cast_runs[r_idx + 1]
            if not prev_cast:
                continue
            live_prev_cast = tuple(merged[r_start - 1]["in_scene"])
            live_next_cast = tuple(merged[r_end]["in_scene"])
            if live_prev_cast != prev_cast or live_next_cast != next_cast:
                continue
            run_dur = merged[r_end - 1]["end_sec"] - merged[r_start]["start_sec"]
            prev_set = set(prev_cast)
            has_unique_speaker = any(
                spk not in prev_set
                for k in range(r_start, r_end)
                for spk in merged[k]["speaking"]
            )
            if (
                prev_ch == cur_ch == next_ch
                and prev_seg_r == cur_seg_r == next_seg_r
                and prev_loc == cur_loc == next_loc
                and prev_cast == next_cast
                and cur_cast != prev_cast
                and run_dur < 15.0
                and not has_unique_speaker
            ):
                prev_mode = merged[r_start - 1]["mode"]
                for k in range(r_start, r_end):
                    extras = [c for c in merged[k]["in_scene"] if c not in prev_set]
                    merged[k]["in_scene"] = list(prev_cast)
                    merged[k]["mode"] = prev_mode
                    merged[k]["speaking"] = (
                        [c for c in merged[k]["speaking"] if c in prev_set]
                        if prev_mode == "scene"
                        else []
                    )
                    new_men = list(dict.fromkeys(extras + [
                        c for c in merged[k]["mentioned"] if c not in prev_set
                    ]))[:6]
                    merged[k]["mentioned"] = new_men

        # Pass 3: suppress brief A -> B... -> A location runs (< 25s total) within the same chapter & segment
        runs: list[tuple[int, int, int, int, str]] = []
        idx = 0
        while idx < len(merged):
            ch_id = merged[idx]["chapter_id"]
            seg_id_r = merged[idx]["seg_id"]
            loc_id = merged[idx]["location_id"]
            end_idx = idx + 1
            while (
                end_idx < len(merged)
                and merged[end_idx]["chapter_id"] == ch_id
                and merged[end_idx]["seg_id"] == seg_id_r
                and merged[end_idx]["location_id"] == loc_id
            ):
                end_idx += 1
            runs.append((idx, end_idx, ch_id, seg_id_r, loc_id))
            idx = end_idx

        for r_idx in range(1, len(runs) - 1):
            _, _, prev_ch, prev_seg_r, prev_loc = runs[r_idx - 1]
            r_start, r_end, cur_ch, cur_seg_r, cur_loc = runs[r_idx]
            _, _, next_ch, next_seg_r, next_loc = runs[r_idx + 1]
            if merged[r_start - 1]["location_id"] != prev_loc or merged[r_end]["location_id"] != next_loc:
                continue
            run_dur = merged[r_end - 1]["end_sec"] - merged[r_start]["start_sec"]
            if (
                prev_ch == cur_ch == next_ch
                and prev_seg_r == cur_seg_r == next_seg_r
                and prev_loc == next_loc
                and cur_loc != prev_loc
                and run_dur < 25.0
            ):
                for k in range(r_start, r_end):
                    merged[k]["location_id"] = prev_loc

        # Pass 4: coalesce any spans made identical by blip suppression
        final_spans: list[dict] = []
        for sp in merged:
            if final_spans and final_spans[-1]["chapter_id"] == sp["chapter_id"]:
                prev = final_spans[-1]
                if (
                    prev["mode"] == sp["mode"]
                    and prev["in_scene"] == sp["in_scene"]
                    and prev["speaking"] == sp["speaking"]
                    and prev["mentioned"] == sp["mentioned"]
                    and prev["location_id"] == sp["location_id"]
                ):
                    prev["end_sec"] = sp["end_sec"]
                    continue
            final_spans.append(sp)

        span_rows = [
            (
                idx,
                sp["chapter_id"],
                round(sp["start_sec"], 3),
                round(sp["end_sec"], 3),
                sp["mode"],
                json.dumps(sp["speaking"]),
                json.dumps(sp["in_scene"]),
                json.dumps(sp["mentioned"]),
                sp["location_id"],
            )
            for idx, sp in enumerate(final_spans, start=1)
        ]
        return sentence_rows, span_rows


# ---------------------------------------------------------------------------
# Alignment Pipeline
# ---------------------------------------------------------------------------

def _interpolate_times(
    novel: ParsedNovel,
    locked_anchors: list[tuple[float, int]],
    total_dur: float,
) -> dict[int, tuple[float, float]]:
    """Pause-weighted interpolation mapping every sentence to non-overlapping (start_sec, end_sec)."""
    total_words = len(novel.norm_words)
    pts: list[tuple[float, int]] = [
        (t, max(0, min(w, total_words)))
        for t, w in sorted(locked_anchors, key=lambda x: x[0])
    ]
    if not pts:
        pts = [(0.0, 0), (total_dur, total_words)]
    else:
        if pts[0][1] > 0:
            pts.insert(0, (max(0.0, pts[0][0] - pts[0][1] / 2.65), 0))
        if pts[-1][1] < total_words:
            # Extrapolate tail at clamped trailing speaking rate so post-novel audio never stretches the ending
            tail_wps = 2.65
            if len(pts) >= 2:
                dt_tail = pts[-1][0] - pts[-2][0]
                dw_tail = pts[-1][1] - pts[-2][1]
                if dt_tail > 0.0 and dw_tail > 0:
                    tail_wps = max(1.8, min(3.5, dw_tail / dt_tail))
            tail_t = min(total_dur, pts[-1][0] + (total_words - pts[-1][1]) / tail_wps)
            pts.append((tail_t, total_words))

    # Enforce strict monotonic non-decreasing word index
    mono: list[tuple[float, int]] = [pts[0]]
    for t, w in pts[1:]:
        if t > mono[-1][0] and w >= mono[-1][1]:
            mono.append((t, w))

    wt = novel.char_prefix_weight
    seg_idx = 0
    num_segs = len(mono) - 1

    def _word_time(w_idx: int) -> float:
        nonlocal seg_idx
        w_clamped = max(0, min(w_idx, total_words))
        while seg_idx + 1 < num_segs and mono[seg_idx + 1][1] < w_clamped:
            seg_idx += 1
        while seg_idx > 0 and mono[seg_idx][1] > w_clamped:
            seg_idx -= 1
        t0, w0 = mono[seg_idx]
        t1, w1 = mono[min(seg_idx + 1, num_segs)]
        if w1 <= w0:
            return t0
        dw = wt[w1] - wt[w0]
        if dw <= 0:
            frac = (w_clamped - w0) / (w1 - w0)
        else:
            frac = (wt[w_clamped] - wt[w0]) / dw
        return t0 + max(0.0, min(1.0, frac)) * (t1 - t0)

    raw_times = [(_word_time(s.word_start), _word_time(s.word_end)) for s in novel.sentences]
    out: dict[int, tuple[float, float]] = {}
    n_sents = len(novel.sentences)
    for idx, s in enumerate(novel.sentences):
        st, en_raw = raw_times[idx]
        en = max(st + 0.25, en_raw)
        if idx + 1 < n_sents:
            next_st = raw_times[idx + 1][0]
            if next_st > st:
                en = min(en, next_st)
        out[s.sent_id] = (st, en)
    return out


def _repair_outliers(anchors: list[tuple[float, int, float]]) -> list[tuple[float, int]]:
    """Keep strictly monotonic anchors consistent with plausible speaking speed."""
    ordered = sorted(anchors, key=lambda x: x[0])
    if len(ordered) < 3:
        return [(t, w) for t, w, _ in ordered]

    start_idx = 0
    for i in range(len(ordered) - 1):
        ti, wi, _ = ordered[i]
        for j in range(i + 1, min(len(ordered), i + 6)):
            dt = ordered[j][0] - ti
            if dt > 0 and 0.8 <= (ordered[j][1] - wi) / dt <= 5.2:
                start_idx = i
                break
        else:
            continue
        break

    good: list[tuple[float, int]] = []
    for t, w, _sc in ordered[start_idx:]:
        if not good:
            good.append((t, w))
            continue
        prev_t, prev_w = good[-1]
        dt = t - prev_t
        if dt <= 0:
            continue
        wps = (w - prev_w) / dt
        if 0.8 <= wps <= 5.2:
            good.append((t, w))
        elif dt > 300 and w > prev_w and wps <= 5.2:
            # Allow long non-prose gaps without accepting wild forward jumps
            good.append((t, w))
    return good


def _remap_anchors_if_legacy(
    novel: ParsedNovel,
    rows: list[tuple],
) -> tuple[list[tuple[float, int, float]], bool]:
    """Remap pre-footnote-strip anchor word indices to clean word space with zero cumulative drift."""
    raw = [(float(r[0]), int(r[1]), float(r[2])) for r in rows]
    l2c = novel.legacy_to_clean
    n_clean = len(novel.norm_words)
    if not raw or len(l2c) <= n_clean + 1:
        return raw, False

    needs_remap = any(w > n_clean for _, w, _ in raw)
    if not needs_remap:
        nw = novel.norm_words
        raw_hits = 0
        map_hits = 0
        checked = 0
        for r in reversed(rows):
            w = int(r[1])
            if w < 0 or w >= len(l2c) or l2c[w] == w:
                continue
            q_toks = set(tokenize_norm(str(r[3] or ""))) - _STOP_WORDS
            if len(q_toks) < 4:
                continue
            mw = l2c[w]
            raw_hits += len(q_toks & set(nw[w : min(n_clean, w + 50)]))
            map_hits += len(q_toks & set(nw[mw : min(n_clean, mw + 50)]))
            checked += 1
            if checked >= 30:
                break
        needs_remap = checked > 0 and map_hits > raw_hits

    if not needs_remap:
        return raw, False

    max_idx = len(l2c) - 1
    remapped = [(t, l2c[max(0, min(w, max_idx))], sc) for t, w, sc in raw]
    print(
        f"[compile] Remapped {len(remapped)} legacy-space anchors -> clean word space "
        f"(max_w {max(w for _, w, _ in raw)}->{max(w for _, w, _ in remapped)}, zero drift)",
        flush=True,
    )
    return remapped, True


def compile_and_commit(
    conn: sqlite3.Connection,
    novel: ParsedNovel,
    compiler: CharacterSceneCompiler,
    total_dur: float,
    device_label: str,
) -> None:
    """Build sentences, chapters, books, and scene_spans in memory and swap atomically."""
    rows = conn.execute(
        "SELECT t_sec, word_idx, score, transcript FROM anchors WHERE status = 'accepted' AND word_idx >= 0 ORDER BY t_sec"
    ).fetchall()
    meta_rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    n_clean = len(novel.norm_words)
    already_clean = (
        meta_rows.get("word_space") == "clean"
        and meta_rows.get("clean_word_count") == str(n_clean)
    )
    if already_clean:
        aligned_rows = [(float(r[0]), int(r[1]), float(r[2])) for r in rows]
        did_remap = False
    else:
        aligned_rows, did_remap = _remap_anchors_if_legacy(novel, rows)

    locked = _repair_outliers(aligned_rows)
    print(f"[compile] Using {len(locked)} monotonic accepted anchors (from {len(rows)} raw accepted)", flush=True)

    sent_times = _interpolate_times(novel, locked, total_dur)
    sent_rows, span_rows = compiler.compile(novel, sent_times)

    # Compute chapter start/end from their sentences
    ch_bounds: dict[int, list[float]] = {}
    for s in novel.sentences:
        st, en = sent_times[s.sent_id]
        if s.chapter_id not in ch_bounds:
            ch_bounds[s.chapter_id] = [st, en]
        else:
            if st < ch_bounds[s.chapter_id][0]:
                ch_bounds[s.chapter_id][0] = st
            if en > ch_bounds[s.chapter_id][1]:
                ch_bounds[s.chapter_id][1] = en

    chapter_rows: list[tuple] = []
    for ch in novel.chapters:
        if ch.chapter_id not in ch_bounds:
            continue
        st, en = ch_bounds[ch.chapter_id]
        chapter_rows.append((ch.chapter_id, ch.book_idx, ch.chapter_num, ch.title, round(st, 3), round(en, 3)))

    locked_min_w = locked[0][1] if locked else -1
    locked_max_w = locked[-1][1] if locked else -1
    book_rows = [
        (
            b.book_idx,
            b.roman,
            b.title,
            1 if (locked and b.word_end > locked_min_w and b.word_start <= locked_max_w) else 0,
        )
        for b in novel.books
    ]

    # Ensure location_id column exists when upgrading an existing timeline.sqlite
    existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(scene_spans)").fetchall()}
    if "location_id" not in existing_cols:
        conn.execute("ALTER TABLE scene_spans ADD COLUMN location_id TEXT DEFAULT 'town_overview';")

    effective_device = device_label
    if device_label in ("compile-only", "cached"):
        prev_dev = meta_rows.get("device")
        if prev_dev and prev_dev not in ("compile-only", "cached"):
            effective_device = str(prev_dev)

    # Atomic WAL snapshot swap — live reader never sees partial state
    conn.execute("BEGIN IMMEDIATE;")
    try:
        if did_remap:
            conn.executemany(
                "UPDATE anchors SET word_idx = ? WHERE t_sec = ?;",
                [(w, t) for t, w, _ in aligned_rows],
            )
        conn.execute("DELETE FROM books;")
        conn.execute("DELETE FROM chapters;")
        conn.execute("DELETE FROM sentences;")
        conn.execute("DELETE FROM scene_spans;")
        conn.executemany("INSERT INTO books VALUES (?, ?, ?, ?);", book_rows)
        conn.executemany("INSERT INTO chapters VALUES (?, ?, ?, ?, ?, ?);", chapter_rows)
        conn.executemany("INSERT INTO sentences VALUES (?, ?, ?, ?, ?, ?);", sent_rows)
        conn.executemany("INSERT INTO scene_spans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);", span_rows)
        conn.executemany(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?);",
            [
                ("m4b_duration", f"{total_dur:.3f}"),
                ("device", effective_device),
                ("aligned_at", str(int(time.time()))),
                ("anchor_count", str(len(locked))),
                ("word_space", "clean"),
                ("clean_word_count", str(n_clean)),
            ],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    conn.execute("PRAGMA wal_checkpoint(PASSIVE);")

    print(
        f"[compile] Committed atomically: {len(book_rows)} books, {len(chapter_rows)} chapters, "
        f"{len(sent_rows)} sentences, {len(span_rows)} scene spans.",
        flush=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Align Brothers Karamazov EPUB to M4B via GPU dusky_granite")
    parser.add_argument("--config", default=None, help="Path to optional config.json")
    parser.add_argument("--m4b", default=None, help="Path to audiobook .m4b file")
    parser.add_argument("--epub", default=None, help="Path to matching David McDuff .epub file")
    parser.add_argument("--step", type=float, default=60.0, help="Anchor interval in seconds (default: 60)")
    parser.add_argument("--clip", type=float, default=18.0, help="Anchor clip duration in seconds (default: 18)")
    parser.add_argument("--gpu", choices=("nvidia", "intel", "auto", "cpu"), default="nvidia", help="Preferred GPU backend")
    parser.add_argument("--max-time", type=float, default=0.0, help="Optional cap in seconds (0 = full audiobook)")
    parser.add_argument("--compile-only", action="store_true", help="Skip STT; recompile scene spans from existing anchors")
    parser.add_argument("--dry-run", action="store_true", help="Parse EPUB and report counts only")
    args = parser.parse_args(argv)

    cfg = load_config(
        config_file=args.config,
        audiobook_m4b=args.m4b,
        epub_path=args.epub,
    )
    if cfg.audiobook_m4b is None or not cfg.audiobook_m4b.is_file():
        print("Error: audiobook .m4b not found", file=sys.stderr)
        return 1
    if cfg.epub_path is None or not cfg.epub_path.is_file():
        print("Error: matching .epub not found", file=sys.stderr)
        return 1

    t0 = time.monotonic()
    print(f"[epub] Parsing {cfg.epub_path.name} ...", flush=True)
    novel = parse_epub(cfg.epub_path)
    print(
        f"[epub] Parsed {len(novel.books)} books, {len(novel.chapters)} chapters, "
        f"{len(novel.paragraphs)} paragraphs, {len(novel.sentences)} sentences, "
        f"{len(novel.norm_words)} words in {time.monotonic() - t0:.2f}s",
        flush=True,
    )
    if args.dry_run:
        return 0

    ffmpeg_bin = os.environ.get("KARAMAZOV_FFMPEG_BIN") or shutil.which("ffmpeg") or "ffmpeg"
    total_dur = _probe_duration(cfg.audiobook_m4b, cfg.ffprobe_bin)
    conn = sqlite3.connect(str(cfg.timeline_db), timeout=10.0)
    try:
        _init_db(conn)
        compiler = CharacterSceneCompiler(cfg.characters_json)

        if args.compile_only:
            compile_and_commit(conn, novel, compiler, total_dur, "compile-only")
            return 0

        # Load existing anchors for seamless resume (retry prior extract_fail clips automatically)
        existing: dict[int, tuple[int, float, str]] = {}
        for row in conn.execute(
            "SELECT t_sec, word_idx, score, status FROM anchors WHERE status != 'extract_fail'"
        ):
            existing[int(round(float(row[0])))] = (int(row[1]), float(row[2]), str(row[3]))

        end_t = total_dur - args.clip if args.max_time <= 0 else min(total_dur - args.clip, args.max_time)
        targets: list[float] = []
        cur_t = 15.0
        while cur_t < end_t:
            if int(round(cur_t)) not in existing:
                targets.append(cur_t)
            cur_t += args.step

        print(
            f"[align] Duration={total_dur:.1f}s ({total_dur/3600:.2f}h) | "
            f"Already stored={len(existing)} | Remaining anchors={len(targets)} (step={args.step}s, clip={args.clip}s)",
            flush=True,
        )

        if targets:
            index = NgramIndex(novel)
            print(f"[index] Built {len(index.trigrams)} trigrams, {len(index.bigrams)} bigrams", flush=True)
            worker = DuskyWorkerClient(prefer_gpu=args.gpu)
            try:
                worker.start()
                with tempfile.TemporaryDirectory(prefix="karamazov_pcm_") as pcm_td:
                    pcm_dir = Path(pcm_td)
                    q: queue.Queue[tuple[float, Path | None] | None] = queue.Queue(maxsize=6)
                    stop_prefetch = threading.Event()

                    def _prefetch() -> None:
                        for idx_p, ts in enumerate(targets):
                            if stop_prefetch.is_set():
                                break
                            out_p = pcm_dir / f"c_{idx_p}.pcm"
                            ok = _extract_pcm_clip(
                                cfg.audiobook_m4b, ts, args.clip, out_p, ffmpeg_bin  # type: ignore[arg-type]
                            )
                            while not stop_prefetch.is_set():
                                try:
                                    q.put((ts, out_p if ok else None), timeout=0.25)
                                    break
                                except queue.Full:
                                    continue
                        while not stop_prefetch.is_set():
                            try:
                                q.put(None, timeout=0.25)
                                break
                            except queue.Full:
                                continue

                    t_pf = threading.Thread(target=_prefetch, daemon=True)
                    t_pf.start()
                    try:
                        # Maintain sorted accepted anchors for accurate resume and out-of-order infill
                        acc_ts: list[float] = []
                        acc_ws: list[int] = []
                        for row in conn.execute(
                            "SELECT t_sec, word_idx FROM anchors "
                            "WHERE status='accepted' AND word_idx >= 0 ORDER BY t_sec"
                        ):
                            acc_ts.append(float(row[0]))
                            acc_ws.append(int(row[1]))

                        n_words = len(novel.norm_words)
                        done = 0
                        accepted = 0
                        run_start = time.monotonic()

                        while True:
                            item = q.get()
                            if item is None:
                                break
                            ts, pcm_path = item
                            if pcm_path is None:
                                conn.execute(
                                    "INSERT OR REPLACE INTO anchors VALUES (?, -1, 0.0, 'extract_fail', '')",
                                    (ts,),
                                )
                                conn.commit()
                                continue

                            try:
                                text = worker.transcribe_pcm(pcm_path)
                            finally:
                                pcm_path.unlink(missing_ok=True)

                            if text is None:
                                print(f"[align] Worker error at t={ts:.1f}s; skipping without caching non_prose", flush=True)
                                continue

                            # Banded search around expected word offset using sorted accepted neighbors
                            pos = bisect_right(acc_ts, ts)
                            if 0 < pos < len(acc_ts):
                                dt_span = acc_ts[pos] - acc_ts[pos - 1]
                                frac = (ts - acc_ts[pos - 1]) / dt_span if dt_span > 0.0 else 0.0
                                expected = acc_ws[pos - 1] + frac * (acc_ws[pos] - acc_ws[pos - 1])
                                band = 8000
                            elif pos > 0:
                                expected = acc_ws[pos - 1] + (ts - acc_ts[pos - 1]) * 2.68
                                band = 8000
                            elif acc_ts:
                                expected = acc_ws[0] - (acc_ts[0] - ts) * 2.68
                                band = 12000
                            else:
                                expected = int((ts / total_dur) * n_words)
                                band = 25000

                            w_lo = max(0, int(expected - band))
                            w_hi = min(n_words - 1, int(expected + band))

                            w_idx, score, _hits = index.match(text, w_lo, w_hi)
                            if w_idx < 0 and band < 35000:
                                # One wider rescue search (handles skips/chapter openings)
                                w_lo2 = max(0, int(expected - 35000))
                                w_hi2 = min(n_words - 1, int(expected + 35000))
                                w_idx, score, _hits = index.match(text, w_lo2, w_hi2)

                            status = "accepted" if w_idx >= 0 else "non_prose"
                            if w_idx >= 0:
                                accepted += 1
                                prev_ok = pos == 0 or w_idx >= acc_ws[pos - 1]
                                next_ok = pos == len(acc_ws) or w_idx <= acc_ws[pos]
                                if prev_ok and next_ok:
                                    acc_ts.insert(pos, ts)
                                    acc_ws.insert(pos, w_idx)

                            conn.execute(
                                "INSERT OR REPLACE INTO anchors VALUES (?, ?, ?, ?, ?)",
                                (ts, w_idx, round(score, 4), status, text[:500]),
                            )
                            done += 1
                            if done % 20 == 0 or done == 1:
                                conn.commit()
                                elapsed = time.monotonic() - run_start
                                rate = done / max(0.01, elapsed)
                                eta = (len(targets) - done) / max(0.01, rate)
                                print(
                                    f"[align] {done}/{len(targets)} ({100*done/len(targets):.1f}%) "
                                    f"t={ts/3600:.2f}h accepted={accepted} last_score={score:.2f} "
                                    f"rate={rate:.1f}/s ETA={eta:.0f}s",
                                    flush=True,
                                )
                        conn.commit()
                    finally:
                        stop_prefetch.set()
                        t_pf.join(timeout=5)
                    device_label = worker.device_label
            finally:
                worker.close()
        else:
            device_label = "cached"

        # Re-compile final timeline atomically
        compile_and_commit(conn, novel, compiler, total_dur, device_label)
    finally:
        conn.close()
    print(f"[done] Total elapsed: {time.monotonic() - t0:.1f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
