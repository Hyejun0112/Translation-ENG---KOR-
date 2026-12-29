# -*- coding: utf-8 -*-
"""
pdf_engine.py - PDF 레이아웃 유지 텍스트 교체
=============================================
- classify_page  : 페이지 진단 (네이티브 / 스캔 / 글자깨짐 / 숨은 OCR층 / 빈 페이지)
- extract_units  : 텍스트 블록·표 셀 단위로 번역 단위(Unit) 추출
- prepare_units  : 진단 → 추출 → (필요 시) OCR → 번역 범위 판단 → 보호 토큰화
- render_page    : 원문 글자만 지우고(선·그림·배경 보존) 같은 자리에 한글 삽입.
                   OCR 영역은 원본 배경색 패치 후 삽입. 폭/높이 확장 → 글자 축소 순으로 맞춤.
                   텍스트 겹침/페이지 밖 검사
- 폰트           : 맑은 고딕(Windows) 자동 사용, 사용 글자만 서브셋 삽입. 한글 글꼴에 없는 기호는 대체 글꼴(MixFont)
- 주석 보존      : detach_annotations / restore_annotations (Markup·스탬프·링크는 번역 과정에서 건드리지 않음)
- 밑줄           : 번역할 문구의 밑줄은 지우고 번역문 폭에 맞춰 다시 그림
"""
from __future__ import annotations

import copy
import gzip
import hashlib
import inspect
import json
import os
import math
import pickle
import re
import sys
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass, field, fields as dataclass_fields
from pathlib import Path
from statistics import median
from typing import Optional

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24.3
except ImportError:  # pragma: no cover
    import fitz  # type: ignore

import config
from config import Config
from engines.glossary_engine import BULLET_RE, Protector, clean_text, needs_translation
from engines.scope_engine import A4_AREA, CERT_BODY_RES, graph_regions, large_brochure_page, large_drawing_page, load_scope_keywords, page_scope, smooth_scopes
from engines.table_engine import (
    TERMINAL_RE, WORD_CONNECTOR_END_RE, mark_free_parts_lists, mark_header_parts_lists, cell_merge, column_merge, continues, find_table_cells, is_tabular, layout_available, line_merge, mark_keep_columns,
    mark_keep_tables, precompute_layouts, spec_value_row,
    merge_unruled_cells, invisible_white_fills, strong_continuation, x_ok, extend_last_column, _centered, _ink_x0, _ink_x1,
)
from engines.translation_engine import Cache

TEXT_FLAGS = (
    getattr(fitz, "TEXTFLAGS_TEXT", 0)
    | getattr(fitz, "TEXT_PRESERVE_WHITESPACE", 0)
)


TEXT_FLAGS &= ~getattr(fitz, "TEXT_PRESERVE_LIGATURES", 0)


@dataclass
class Unit:
    page: int
    idx: int
    rect: "fitz.Rect"
    text: str
    size: float
    color: int
    bold: bool
    origin_y: float
    align: str = "left"
    rotated: bool = False
    kind: str = "text"  # text | toc
    ocr: bool = False
    source: str = "native"  # native | ocr-page | ocr-figure | toc
    conf: float = 100.0
    cell: Optional["fitz.Rect"] = None  # 표 셀 경계(번역문이 넘지 않을 한계)
    tkey: Optional[tuple] = None  # 표 셀 위치 (table_id, row, col)
    scope_keep: str = ""  # 번역 범위 밖 사유 (데이터시트/도면/표 Tag·Value 열 등)
    fg: Optional[tuple] = None  # OCR: 글자색 (0~1 RGB)
    bg: Optional[tuple] = None  # OCR: 배경색 (0~1 RGB) → 원문을 덮는 패치 색
    ptxt: str = ""
    tokens: list = field(default_factory=list)
    status: str = ""
    ko: Optional[str] = None
    notes: list = field(default_factory=list)
    used_size: float = 0.0
    last_x1: float = 0.0     # 마지막 줄의 오른쪽 끝 (문단 이어짐 판단용)
    leader: bool = False     # 목차 줄: 제목 뒤 점선(......)을 번역 후 다시 채움
    leader_num: str = ""     # 점선 뒤 쪽번호가 같은 글자 상자에 있으면 보관
    bullet: bool = False     # 글머리표/번호로 시작하는 항목 (앞 문구와 합치지 않음)
    lines: list = field(default_factory=list)  # 원문 줄별 (x0, y0, x1, y1, 기준선 y, 크기) → 줄 단위로만 지운다
    dirn: tuple = (1.0, 0.0)  # 글자 진행 방향 (0,-1)=위로 읽는 회전 글자, (0,1)=아래로
    icon_map: dict = field(default_factory=dict)  # 문장 속 아이콘 표시 기호 '⟦I3⟧' → 원래 아이콘 자리(Rect)
    icon_img: dict = field(default_factory=dict)  # 그림 아이콘의 표시 기호 → 그림 번호(xref) (새 자리에 같은 그림을 넣는다)
    obstacles: list = field(default_factory=list)  # 문단 안의 작은 아이콘(도형/그림): 번역문이 피해 가야 할 자리
    first_w: float = 0.0     # >0: 번역문 첫 줄의 최대 폭 (원문 첫 줄이 아이콘/옆 글에 막혀 짧게 끝난 문단)
    ocr_lines: list = field(default_factory=list)  # OCR: 글자 줄 상자 [(x0, y0, x1, y1)] → 줄마다 덮는다
    uls: list = field(default_factory=list)    # 밑줄: {"rect", "x0", "x1", "oy", "size", "color"} (번역 폭에 맞춰 다시 그림)
    segs: list = field(default_factory=list, repr=False)  # 원문 줄 조각 (문단 이어짐 판단용)
    tab: bool = False        # 괘선 없는 표/다단 블록에서 나온 문구 (다른 블록과 합치지 않음)
    hang: float = 0.0        # 내어쓰기: 둘째 줄부터 왼쪽 시작이 첫 줄보다 안쪽인 정도 ("1. 글…" 의 다음 줄)
    #                          음수면 첫 줄 들여쓰기: 첫 줄만 그만큼 안쪽에서 시작 ('7   Fig. 22 shows …' 단계 문단)
    symbol: bool = False     # 첨자가 붙은 기호 (P wbox, V PA total, T bed ave …) → 번역하지 않고 원본 그대로
    callouts: list = field(default_factory=list)  # 문장 속 네모 번호(① 등)의 원래 테두리 자리 → 번역 그릴 때 지운다
    outline_lines: list = field(default_factory=list)  # 윤곽선 글자(도형) 줄 상자: 텍스트 줄과 한 문단으로 합친 경우 → 도형을 지운다


PUNCT = set("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")


MAX_PAGE_IMAGES = 2000


PAGE_CLASS_KO = {
    "native": "네이티브", "scanned": "스캔(이미지)", "garbled": "글자깨짐",
    "invisible": "스캔+숨은OCR층", "empty": "빈 페이지", "forced": "강제OCR",
}


def classify_page(page) -> str:
    """native | scanned | garbled | invisible | empty"""
    raw = page.get_text("text")
    raw = re.sub(r"(?:[.·…_-]\s*){3,}", " ", raw)  # 목차 점선/밑줄은 '깨진 글자' 판단에서 제외
    raw = FFFD_LEADER_RE.sub(" ", raw)  # 코드표 없는 글꼴의 목차 점선('���…3')도 제외 (STG 0008-0010 RITAG 목차)
    s = "".join(raw.split())
    try:
        imgs = page.get_image_info()
    except Exception:  # noqa: BLE001
        imgs = []
    area = max(1.0, abs(page.rect))
    cov = 0.0
    for im in imgs:
        cov = max(cov, abs(fitz.Rect(im["bbox"]) & page.rect) / area)
    if len(s) < 5:
        if imgs:
            return "scanned"
        # 글자가 모두 윤곽선(벡터 도형)으로 바뀐 쪽(글자층도 그림도 없음): 윤곽선 글자 OCR 로 읽는다
        # (빈 쪽으로 보면 경고문·설명이 통째로 영어로 남는다)
        try:
            if len(page.get_cdrawings()) >= 200 and outlined_text_regions(page, []):
                return "native"
        except Exception:  # noqa: BLE001
            pass
        return "empty"
    bad = sum(1 for c in s if c == "\ufffd" or 0xE000 <= ord(c) <= 0xF8FF or ord(c) < 32)
    punct = sum(1 for c in s if c in PUNCT)
    letters = sum(1 for c in s if c.isalpha())
    if bad / len(s) > 0.10 or (len(s) > 40 and punct / len(s) > 0.40 and letters / len(s) < 0.4):
        return "garbled"
    try:
        tr = page.get_texttrace()
        tot = sum(len(t["chars"]) for t in tr)
        inv = sum(len(t["chars"]) for t in tr if t.get("type") == 3 or t.get("opacity", 1) == 0)
        # 글자층 대부분이 '보이지 않는 글자'(OCR 숨은 층)인 쪽 = 눈에 보이는 글자는 그림이나 윤곽선 도형.
        # 페이지를 덮는 큰 그림 한 장(스캔본)만이 아니라, 그림을 조각조각 붙였거나(0041 p.251)
        # 글자를 윤곽선 도형으로 그린 쪽(0041 SKF 근접스위치 p.286~293)도 같다.
        # 일반 쪽으로 다루면 숨은 글자만 지워지고 보이는 원문(도형) 위에 번역문이 겹쳐 찍힌다
        if tot and inv / tot > 0.8 and (cov > 0.6 or inv >= 50):
            return "invisible"
    except Exception:  # noqa: BLE001
        pass
    return "native"


# 글머리표/번호 기호만 있는 조각: "–", "•", "1.", "a)", "1.2.3"
# (ZapfDingbats 글머리표 ✱ ✔ ❏ ❐ ❒ ◆ ❖ ✦ 도: 'Q'(✱ 자리에 상자 모양) 가 아래 설명 줄에 붙어 소제목 'Outdoor operation' 이
#  4pt 로 줄고 기호가 '*' 로 바뀌었다 - STG 0008-0010 4116쪽 Deublin 회전 이음 금지 항목)
# ('a/ Regular inspection' 처럼 빗금 붙인 영문 항목 기호 'a/'·'b/' 도 글머리 번호: 기호가 아래 문단에 붙고 제목이 따로 떨어져
#  4pt 로 줄었다 - STG 0008-0010 10040쪽 배관 지지대 점검 설명서)
MARKER_RE = re.compile(r"^(?:[•●▪■◦○‣·*\-–—−►▶➢➤✓✧□❑o!✱✔❏❐❒◆❖✦]|[\u2460-\u24ff\u2776-\u2793]|\(?\d{1,3}[.)]|\(?[a-zA-Z][.)]|[a-z]-|[a-h]/"
                       r"|\d{1,2}(?:\.\d{1,2}){0,3}\.?"
                       r"|\(?(?:I{1,3}|IV|VI{0,3}|IX|XI{0,3}|XIV|XVI{0,3}|i{1,3}|iv|vi{0,3}|ix|xi{0,3})[.)]?)$")  # 로마 숫자 I, II, IV.


def is_math_span(s: dict) -> bool:
    """수식 글꼴(Cambria Math 등) 또는 수학용 기울임 문자(𝑃, 𝑚𝑒𝑎𝑠𝑢𝑟𝑒𝑑 …)로 된 글자 조각"""
    if s.get("_icon"):
        return True  # 글꼴 전용 아이콘(참조 표시 등): 수식처럼 원본 그대로 둔다
    f = (s.get("font") or "").lower()
    if "math" in f or "stix" in f or f.startswith("cmmi") or f.startswith("cmsy"):
        return True
    t = s.get("text") or ""
    return any(0x1D400 <= ord(c) <= 0x1D7FF for c in t)


_SUP = str.maketrans("0123456789+-\u2212n()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻ⁿ⁽⁾")
_SUB = str.maketrans("0123456789+-\u2212", "₀₁₂₃₄₅₆₇₈₉₊₋₋")
# 한글 글꼴에 없을 때 되돌릴 글자 (모양은 조금 달라도 뜻은 같음)
DENORM = {**{k: v for k, v in zip("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻ⁿ⁽⁾", "0123456789+-n()")},
          **{k: v for k, v in zip("₀₁₂₃₄₅₆₇₈₉₊₋", "0123456789+-")},
          "\u2212": "-", "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2015": "-", "\u00a0": " ",
          "\u2009": " ", "\u202f": " ", "\u2264": "<=", "\u2265": ">=", "\u2260": "!=", "\u2248": "~",
          "\u00d7": "x", "\u2022": "-", "\u2026": "...", "\u2032": "'", "\u2033": '"'}


def seg_text(sg: list[dict]) -> str:
    """줄 조각의 글자. 작게 올려/내려 쓴 숫자(cm², m³, H₂O, CO₂)는 위/아래 첨자 글자로 바꿔
    번역 후에도 'cm2', 'H2O' 처럼 풀어지지 않게 한다."""
    sizes = [s["size"] for s in sg if re.search(r"[A-Za-z0-9]", s["text"])]
    main = max(sizes) if sizes else 0.0
    out: list[str] = []
    base_y = None
    for s in sg:
        t = s["text"]
        core = t.strip()
        small = bool(main and core and s["size"] <= 0.8 * main and len(core) <= 6)
        if small and base_y is not None and out and re.search(r"[A-Za-z0-9)\]]$", out[-1]):
            dy = s["origin"][1] - base_y
            if (s["flags"] & 1 or dy < -0.2 * main) and all(c in "0123456789+-\u2212n()" for c in core):
                t = t.translate(_SUP)
            elif dy > -0.1 * main and all(c in "0123456789" for c in core) and re.search(r"[A-Za-z)]$", out[-1]):
                t = t.translate(_SUB)
        elif main and s["size"] >= 0.95 * main:
            base_y = s["origin"][1]
        if s.get("_lsp") and out and out[-1] and not out[-1][-1].isspace():
            t = " " + t
        out.append(t)
    return "".join(out).strip()


# Symbol / Wingdings 글꼴의 사용자 정의 영역 글자 → 같은 모양의 표준 글자 (그대로 두면 한글 글꼴에서 □ 로 깨짐)
SYMBOL_PUA = {0xF0B1: "±", 0xF0B0: "°", 0xF0B4: "×", 0xF0B7: "•", 0xF0A3: "≤", 0xF0B3: "≥", 0xF06D: "µ",
              0xF0D7: "·", 0xF0A2: "′", 0xF0B2: "″", 0xF0BB: "≈", 0xF0B9: "≠", 0xF0AE: "→", 0xF0AC: "←",
              0xF057: "Ω", 0xF044: "Δ", 0xF061: "α", 0xF062: "β", 0xF064: "δ", 0xF070: "π", 0xF071: "θ",
              0xF06C: "λ", 0xF068: "η", 0xF072: "ρ", 0xF073: "σ", 0xF0C6: "∅", 0xF0A5: "∞", 0xF0D6: "√",
              0xF02D: "−", 0xF0BC: "…", 0xF0A0: " ", 0xF020: " "}
# 기호 글꼴이 ASCII 코드로 기호를 찍은 경우 (글자층에는 영문자로 나온다)
ZAPF_ASCII = {"l": "●", "m": "❍", "n": "■", "o": "❏", "p": "❐", "q": "❑", "r": "❒", "s": "▲", "t": "▼",
              "u": "◆", "v": "❖", "w": "◗", "3": "✓", "4": "✔", "5": "✕", "6": "✖", "7": "✗", "8": "✘",
              "H": "★", "I": "✩", "Q": "✱", "a": "✁", "F": "✦", "G": "✧", "+": "☛", "*": "☛", "%": "✆"}
SYMBOL_ASCII = {**dict(zip("abgdezhqiklmnxprstufcywjJDFGLPQSWXY",
                            "αβγδεζηθικλμνξπρστυφχψωϕϑΔΦΓΛΠΘΣΩΞΨ")), "o": "ο", "A": "Α", "B": "Β", "E": "Ε"}
WINGDINGS_PUA = {0xF0A7: "▪", 0xF06E: "■", 0xF0FC: "✓", 0xF0D8: "➢", 0xF09F: "•", 0xF0B7: "•", 0xF06C: "●",
                 0xF071: "❑", 0xF0A8: "◻", 0xF0E0: "→", 0xF076: "❖",
                 0xF0F0: "⇨", 0xF0FB: "✗", 0xF0FD: "☒", 0xF0FE: "☑", 0xF0E8: "➔", 0xF06F: "□",
                 0xF0B2: "✧",  # ✧: SIPROTEC 매뉴얼 조건 목록 글머리표 ('²' 로 읽혀 위첨자 2 로 찍히던 문제, STG 0008-0010)
                 0xF079: "●"}  # 'y': Danfoss 데이터시트 ● 글머리표 ('yy IP32 …' 로 읽힘, STG 0008-0010 1554쪽)
# Wingdings 2 가 ASCII 코드로 찍힌 경우 ('R' = ☑ 체크된 상자, 'P' = ✓, 'O' = ✗)
WINGDINGS2_ASCII = {"R": "☑", "P": "✓", "O": "✗", "y": "●"}  # 'y' = ● 글머리표 (C.C.JENSEN 데이터시트, STG 0008-0010 1533쪽)


ICON_RUN_RE = re.compile(r"[\ue000-\uf8ff]+(?:[ \u00a0]*\d{1,4}(?![\w.]))?")


def _is_icon_char(c: str) -> bool:
    o = ord(c)
    return 0xE000 <= o <= 0xF8FF and o not in SYMBOL_PUA and o not in WINGDINGS_PUA


WIDE_SPACE_RE = re.compile(r"(?<=\S) {3,}(?=\S)")


def _base_jump(c1: dict, c2: dict, size: float) -> bool:
    """두 글자의 기준선(origin y)이 글자 크기의 25% 넘게 다른가 (한 글자 조각 안에서 높이를 바꿔 찍은 수식)"""
    try:
        return abs(c1["origin"][1] - c2["origin"][1]) > 0.25 * max(size, 1.0)
    except (KeyError, IndexError, TypeError):
        return False
CTRL_LEAD_RE = re.compile(r"[\x00-\x08\x0b-\x1f]+")


def split_icon_spans(page, d: dict) -> None:
    """(1) 제작사 글꼴 전용 아이콘(사용자 정의 영역 글자, 예: '→ [문서 아이콘] 8' 쪽 참조)이 든 글자 조각을
    아이콘 앞/아이콘(+쪽번호)/뒤로 나눈다. 아이콘 조각은 수식처럼 원본 그대로 두고 나머지만 번역한다.
    (한글 글꼴에는 이 글자가 없어서, 나누지 않으면 문구 전체를 영어로 남기게 된다)
    (2) 한 조각 안에 공백을 여러 칸 넣어 자리를 비워 두고 그 자리에 다른 글자(세로 분수 1/10, 기호)를
    따로 찍은 경우: 넓은 공백에서 조각을 나눈다. 나누지 않으면 줄 전체를 지울 때 그 자리의 글자까지 지워지고
    번역문이 그 위를 덮는다 (예: 'e. g.  ¹⁄₁₀  specifies the quarter')."""
    blocks = [b for b in d.get("blocks", []) if b.get("type") == 0]
    for b in blocks:  # 본문 글꼴의 사용자 정의 영역 하이픈(U+E02D)은 아이콘이 아니다 → '-' (글자 수 그대로)
        for ln in b["lines"]:
            for sp in ln["spans"]:
                t0 = sp["text"]
                if (t0 and all("\x01" <= c <= "\x1f" and c not in "\t\n\r" for c in t0)
                        and sp["bbox"][2] - sp["bbox"][0] > 0.5 and (sp.get("font") or "").lower() not in ("", "helvetica")):
                    # 기호 글꼴의 글자가 제어 문자 번호로 찍힌 것(InterleafSymbols '\x05' = ©): 보이는 기호다.
                    # 글자로는 쓸 수 없으므로 아이콘으로 바꿔 원본 그대로 둔다 (안 그러면 줄과 함께 지워져 '©' 가 사라짐)
                    sp["text"] = "\ue000" * len(t0)
                    continue
                fl = (sp.get("font") or "").lower()
                if "\ue02d" in sp["text"] and not any(k in fl for k in ("symbol", "ding", "wing", "icon")):
                    # 줄 끝에서만 보이는 '선택 하이픈': 줄 끝이면 '-', 줄 중간(뒤에 공백)이면 공백 (원본에도 안 보임)
                    sp["text"] = re.sub("\ue02d(?=\\s*$)", "\u00ad", sp["text"]).replace("\ue02d", " ")
    has_icon = any(_is_icon_char(c) for b in blocks for ln in b["lines"] for sp in ln["spans"] for c in sp["text"])
    has_gap = any(WIDE_SPACE_RE.search(sp["text"]) for b in blocks for ln in b["lines"] for sp in ln["spans"])
    has_ctrl = any(CTRL_LEAD_RE.match(sp["text"]) for b in blocks for ln in b["lines"] for sp in ln["spans"])
    if not (has_icon or has_gap or has_ctrl):
        return
    try:
        raw = page.get_text("rawdict", flags=TEXT_FLAGS)
    except Exception:  # noqa: BLE001
        return
    all_spans = [sp for b in blocks for ln in b["lines"] for sp in ln["spans"]]
    chars: dict[tuple, list] = {}
    for b in raw.get("blocks", []):
        for ln in b.get("lines", []) if b.get("type") == 0 else []:
            for sp in ln["spans"]:
                chars[tuple(round(v, 1) for v in sp["bbox"])] = sp.get("chars", [])
    for b in blocks:
        for ln in b["lines"]:
            new = []
            for sp in ln["spans"]:
                t = sp["text"]
                cs = chars.get(tuple(round(v, 1) for v in sp["bbox"]))
                if not cs or len(cs) != len(t):
                    new.append(sp)
                    continue
                m = CTRL_LEAD_RE.match(t)
                if m and m.end() < len(t) and not CTRL_LEAD_RE.search(t[m.end():]) and "\x00" not in t:
                    # 앞쪽의 보이지 않는 제어 문자(번호 상자 ① 자리를 비워 두는 '\x03\x03'): 떼고 실제 첫 글자 위치에서 시작
                    k = m.end()
                    sp = dict(sp, text=t[k:], bbox=(cs[k]["bbox"][0], sp["bbox"][1], sp["bbox"][2], sp["bbox"][3]))
                    t, cs = sp["text"], cs[k:]
                if not any(_is_icon_char(c) for c in t):
                    def gap_used(m) -> bool:
                        """빈자리에 다른 글자가 찍혀 있거나(세로 분수 등), 열 간격처럼 아주 넓은가"""
                        gx0, gx1 = cs[m.start() - 1]["bbox"][2], cs[m.end()]["bbox"][0]
                        right = re.split(r"\S {3,}", t[m.end():])[0]
                        if (re.search(r"[a-z]{2,}[.!?]$", t[:m.start()]) and len(re.findall(r"[A-Za-z]{2,}", right)) >= 3
                                and re.search(r"[.!?]\s*$", right.strip()) and not _base_jump(cs[m.start() - 1], cs[m.end()], sp["size"])):
                            return False  # 문단 마지막 줄의 문장 사이 긴 빈칸('… double socket.     Recommendation: …adhesive.')
                        if gx1 - gx0 >= 4.0 * sp["size"]:
                            return True
                        if _base_jump(cs[m.start() - 1], cs[m.end()], sp["size"]):
                            return True  # 빈칸 양쪽의 기준선이 다르다: 분수식('6 x rpm' 위 / '+' 가운데 / '= …')
                        if gx1 - gx0 < 1.0 * sp["size"]:
                            return False
                        y0, y1 = sp["bbox"][1], sp["bbox"][3]
                        return any(o is not sp and o["text"].strip() and o["bbox"][0] < gx1 - 0.5 and o["bbox"][2] > gx0 + 0.5
                                   and o["bbox"][1] < y1 and o["bbox"][3] > y0 for o in all_spans)
                    cut = [m for m in WIDE_SPACE_RE.finditer(t) if gap_used(m)]
                    if not cut:
                        new.append(sp)
                        continue
                    pos = 0
                    for m in cut + [None]:
                        a, e = pos, (m.start() if m else len(t))
                        if t[a:e].strip():
                            piece = dict(sp, text=t[a:e], bbox=(cs[a]["bbox"][0], sp["bbox"][1],
                                                                cs[e - 1]["bbox"][2], sp["bbox"][3]))
                            if any(_base_jump(cs[0], c, sp["size"]) for c in cs[a:e]) or _base_jump(cs[0], cs[a], sp["size"]):
                                # 조각마다 기준선이 다르면 그 조각 글자의 실제 높이·기준선을 쓴다 (분수식의 분자/연산자 자리)
                                ink = [c for c in cs[a:e] if c["c"].strip()] or cs[a:e]
                                piece["bbox"] = (cs[a]["bbox"][0], min(c["bbox"][1] for c in ink),
                                                 cs[e - 1]["bbox"][2], max(c["bbox"][3] for c in ink))
                                piece["origin"] = tuple(ink[0]["origin"])
                            new.append(piece)
                        pos = m.end() if m else len(t)
                    continue
                pos = 0
                parts = []
                for m in ICON_RUN_RE.finditer(t):
                    if not any(_is_icon_char(c) for c in m.group(0)):
                        continue
                    if m.start() > pos:
                        parts.append((pos, m.start(), False))
                    parts.append((m.start(), m.end(), True))
                    pos = m.end()
                if pos < len(t):
                    parts.append((pos, len(t), False))
                for a, e, icon in parts:
                    sub = dict(sp, text=t[a:e], bbox=(cs[a]["bbox"][0], sp["bbox"][1], cs[e - 1]["bbox"][2], sp["bbox"][3]))
                    if icon:
                        sub["_icon"] = True
                    new.append(sub)
            ln["spans"] = new


RKSJ_UNIT_FIX = {"\u060f": "MΩ", "\u060e": "kΩ",
                 # 같은 글꼴의 기호가 다른 문자 코드로 읽힌다 (원본 글꼴로 그린 모양을 보고 맞춤):
                 # 'ƃ' = ≥, 'ž' = ±, 'ţ' = °, 'Ƙ' = ※, 'ƛ' = ◯(표의 동그라미 표시 - 글머리표로 보지 않게 큰 원), 'Ӌ' = •, '۝'·'۞' = ⑤·⑥ (①~④ 는 앞 번호)
                 "\u0183": "≥", "\u017e": "±", "\u0163": "°", "\u0198": "※", "\u019b": "◯", "\u04cb": "•",
                 "\u06d9": "①", "\u06da": "②", "\u06db": "③", "\u06dc": "④", "\u06dd": "⑤",
                 "\u06de": "⑥"}


# 목차 점선이 글자 코드표 없는 글꼴(RobotoCondensed TrueType)로 찍혀 '�' 로 읽히는 경우:
# '1. General Notes\u2003 ������…3' → 쪽 전체가 '글자깨짐'으로 OCR 되어 점선은 '© © ©', 쪽번호는 엉뚱하게 읽혔다
# (STG 0008-0010 RITAG 역지 밸브 설명서 목차). 줄 끝 쪽번호 앞의 '�' 3개 이상 묶음 = 점선으로 본다.
FFFD_LEADER_RE = re.compile(r"[\s\x08]*(?:\ufffd[\s\x08]*){3,}(?=\d{1,4}[ \t]*$)", re.M)


def _fffd_leader(m: "re.Match") -> str:
    return " " + "." * max(4, m.group(0).count("\ufffd")) + " "


def _fix_span(s: dict) -> dict:
    """글자 조각 보정: (1) Symbol/Wingdings 사용자 정의 글자를 표준 글자로,
    (2) 앞쪽 공백(스페이스로 들여쓴 줄, '•' 뒤의 공백)만큼 시작 위치를 오른쪽으로 옮긴다
        → 번역문이 들여쓰기 없이 왼쪽으로 당겨지지 않게"""
    t = s["text"]
    fl = (s.get("font") or "").lower().split("+")[-1]
    if ("rksj" in fl or "90ms" in fl) and any(c in RKSJ_UNIT_FIX for c in t):
        # 일본어 CID 글꼴(HYGoThic-Medium-90msp-RKSJ)의 단위 기호가 아랍 문자 코드로 읽힌다: '؏' = ㏁(MΩ), '؎' = ㏀(kΩ)
        t = "".join(RKSJ_UNIT_FIX.get(c, c) for c in t)
    if "dingbat" in fl and any(c.isascii() and not c.isspace() for c in t):
        t = "".join(ZAPF_ASCII.get(c, c) for c in t)  # ZapfDingbats 'n' = ■, 'l' = ●, '4' = ✔
    elif "wingdings2" in fl.replace(" ", "").replace("-", ""):
        t = "".join(WINGDINGS2_ASCII.get(c, c) for c in t)
    elif "wingding" in fl and any(" " < c < "\u0100" for c in t):
        # Wingdings 가 사용자 정의 영역(U+F0xx) 대신 라틴 문자 코드로 찍힌 경우: 'ü' = ✓, 'ð' = ⇨ (참조 화살표)
        # → 그대로 두면 한글 글꼴로 다시 그릴 때 'ü (ð 7.5.1절…' 처럼 엉뚱한 글자로 찍힌다
        t = "".join(WINGDINGS_PUA.get(0xF000 + ord(c), c) if " " < c < "\u0100" else c for c in t)
    elif fl in ("symbol", "symbolmt", "symbol-regular") and any(c.isascii() and c.isalpha() for c in t):
        t = "".join(SYMBOL_ASCII.get(c, c) for c in t)  # Symbol 'm' = μ, 'W' = Ω, 'j' = φ
    if any(0xF000 <= ord(c) <= 0xF0FF for c in t):
        table = WINGDINGS_PUA if "wingding" in (s.get("font") or "").lower() else SYMBOL_PUA
        t = "".join(table.get(ord(c), SYMBOL_PUA.get(ord(c), c)) for c in t)
    if "\ufffd" in t:
        t = FFFD_LEADER_RE.sub(_fffd_leader, t)
    n = len(t) - len(t.lstrip(" \u00a0"))
    if t.strip() and n and s.get("_lead_x") is not None and s["bbox"][0] < s["_lead_x"] < s["bbox"][2]:
        # \uc55e \uacf5\ubc31 \uc790\ub9ac\uc5d0 \uccb4\ud06c\ubc15\uc2a4 \uac19\uc740 \ub3c4\ud615\uc774 \uc788\ub294 \uc904: \uc5b4\ub9bc \ub300\uc2e0 \uc2e4\uc81c \uccab \uae00\uc790 \uc704\uce58(snap_icon_lead_spans)
        x0, y0, x1, y1 = s["bbox"]
        return dict(s, text=t[n:], bbox=(s["_lead_x"], y0, x1, y1), _lsp=True)
    if t.strip() and n:
        x0, y0, x1, y1 = s["bbox"]
        # 공백 폭은 글꼴마다 0.2~0.28em: 크게 잡으면 첫 글자('hard' 의 h)가 지울 영역 밖에 남는다 → 작게 잡는다
        shift = min(n * 0.2 * s["size"], max(0.0, (x1 - x0) - 0.4 * s["size"] * len(t.strip())))
        # _lsp: 앞 공백을 뗐다는 표시 → 줄 중간 조각이면 seg_text 가 낱말 사이 공백을 되살린다 ('mm' '²' ' or' → 'mm² or')
        return dict(s, text=t[n:], bbox=(x0 + max(shift, 0.0), y0, x1, y1), _lsp=True)
    return dict(s, text=t) if t is not s["text"] else s


BULLET_CH_RE = re.compile(r"^[•●▪■◦○‣·►▶➢➤✓✧□❑–—\-\u2212\uf0b7\uf0a7\u2460-\u24ff\u2776-\u2793]$")  # \u2212: SymbolMT 빼기 기호 글머리표(STG 0008-0009)


# 그림 기호 전용 글꼴 ('Warnzeichen' 의 'L' = 경고 삼각형, Webdings/Zapf Dingbats 등): 글자처럼 보이지만 아이콘
_SYMBOL_FONT_RE = re.compile(r"warnzeichen|webdings|dingbat|zapf|pictogram|e\+?-?h-?symbol", re.I)


# 주문 코드표의 큰 코드 글자 ('1A', '3K', 'F', '4', '2C')
_BIG_CODE_RE = re.compile(r"\d{1,2}[A-Z]?|[A-Z]\d?|\d[A-Z]{1,2}")


def _symbol_glyph(sp: dict) -> bool:
    """줄 맨 앞의 그림 기호 한두 글자(경고 삼각형 등): 번역문에 섞이지 않게 글머리표처럼 원래 글자 그대로 둔다"""
    t = (sp.get("text") or "").strip()
    if 0 < len(t) <= 2 and "wingding" in (sp.get("font") or "").lower() and t.isascii():
        # Wingdings 글자인데 표로 못 바꾼 것 (Elmo Rietschle 설명서 'M8: 18 – 22 Nm' 앞 초록 체크표시가 '9' 로 읽혀
        # 번역문에 '9 M8: …' 로 찍혔다) → 글머리 기호로 보고 원래 모양 그대로 둔다
        return True
    return 0 < len(t) <= 2 and bool(_SYMBOL_FONT_RE.search(sp.get("font", "")))


def split_line_segments(ln: dict, vedges: Optional[list] = None, cols: Optional[list] = None,
                        icons: Optional[list] = None) -> list[dict]:
    """한 줄 안에서 열 간격이 크게 벌어진 텍스트(표의 셀 등)를 별도 세그먼트로 분리.
    - 세로 괘선을 사이에 둔 글자도 분리 (괘선 표인데 표 인식이 안 된 경우: 개정 이력 표 등)
    - 맨 앞이 글머리표/번호 기호만이면 기호는 원문 그대로 두고(번역 단위에서 제외),
      다음 조각에 '_marker' 표시 → 표로 오인하지 않고 항목 시작으로 처리
    - 공백만 있는 조각은 글자 사이의 공백으로 남긴다 ('•' + ' ' + 'Text' 가 '•Text' 로 붙지 않게)
    - cols: 같은 블록에서 여러 줄이 시작하는 x 위치. 그 위치에서 시작하는 조각은 간격이 좁아도 열로 나눈다
      (기호 | 설명 범례에서 '⌀d₁ Raised face' 처럼 간격이 좁은 행)"""
    y0, y1 = ln["bbox"][1], ln["bbox"][3]
    # 세로 괘선이 줄 높이의 가운데 부분을 덮으면 벽으로 본다. 글자 상자 위쪽(글꼴 여백)이 칸 위 가로선보다
    # 1pt 넘게 올라가 있으면 '줄 전체를 덮는 선'이 아니게 되어, 표 첫 행의 왼쪽 칸('Start permissive')과
    # 오른쪽 칸('FG Lube oil supply ON …')이 한 줄로 붙어 번역문이 괘선을 넘어 겹쳤다 (STG 0008-0009 인터록 표)
    _pad = max(1.0, 0.3 * (y1 - y0))
    walls = [x for x, a, b in (vedges or []) if a <= y0 + _pad and b >= y1 - _pad]
    spans_in = [_fix_span(s) for s in ln["spans"]]
    # 글머리표 바로 옆에 겹쳐 찍힌 폭 좁은 유령 글자(Danfoss: Wingdings ● 옆 MyriadPro 'y' 폭 2pt → 'yy IP32 …')는 뺀다
    _bl = [s for s in spans_in if BULLET_CH_RE.match(s["text"].strip() or " ")]
    if _bl:
        spans_in = [s for s in spans_in
                    if not (len(s["text"].strip()) == 1 and s["text"].strip().isalpha()
                            and s["bbox"][2] - s["bbox"][0] < 0.3 * max(s["size"], 1.0)
                            and any(b is not s and b["bbox"][0] - 1.0 <= s["bbox"][0] <= b["bbox"][2] + 1.5 for b in _bl))]
    # 양쪽 정렬 문장: 낱말 사이가 고르게 넓게 벌어진 줄은 표의 열이 아니다 → 간격으로 나누지 않는다
    real = [s for s in spans_in if s["text"].strip()]
    gaps = [b["bbox"][0] - a["bbox"][2] for a, b in zip(real, real[1:])]
    wide = [g for g in gaps if g > max(6.0, 0.8 * max(real[0]["size"], 1.0))] if real else []
    justified = ln.get("_justified") or (len(wide) >= 3 and max(wide) <= 1.8 * min(wide) and max(wide) < 2.5 * max(real[0]["size"], 1.0)
                 and all(re.search(r"[A-Za-z]{2,}", s["text"]) for s in real)
                 # (소문자 낱말이 절반 이상: 코드·제품명이 고르게 벌어진 머리글 행 '(mm) | 120ZK | 120LD' 은 열이다 - 한 문구로
                 #  묶여 'Thickness' 와 겹쳐 4pt 로 줄었다, STG 0008-0010 10019쪽 단열재 카탈로그)
                 and 2 * sum(1 for s in real if re.search(r"[a-z]{2,}", s["text"])) >= len(real))
    segs, cur, last = [], [], None
    for s in spans_in:
        if not s["text"].strip():
            if cur:
                cur.append(s)  # 글자 사이 공백
            continue
        if last is not None:
            px, nx = last["bbox"][2], s["bbox"][0]
            gap = nx - px
            size = max(s["size"], 1.0)
            wall = any(px - 0.5 <= x <= nx + 0.5 for x in walls)
            math_edge = is_math_span(last) != is_math_span(s)  # 수식 ↔ 일반 글자 경계
            n_real = sum(1 for x in cur if x["text"].strip())
            bullet = not segs and n_real == 1 and (bool(BULLET_CH_RE.match(last["text"].strip()))
                                                   or _symbol_glyph(last))
            col = gap > 0.3 * size and sum(1 for c in (cols or []) if abs(nx - c) < 0.6) >= 2
            if col and not segs and n_real == 1 and MARKER_RE.match(last["text"].strip()):
                # 번호 항목('4. Gently drive …')의 둘째·셋째 줄이 글자 시작 위치에 맞춰 내어 쓴 것: 열이 아니다
                # (나누면 번호만 원문 글꼴·크기로 남아 다른 번호보다 커 보인다)
                col = False
            # 문장 중간의 아이콘(키 모양·소프트키 그림)이 사이에 있으면 열이 아니라 한 문장: 나누지 않는다
            # (번역문은 mark_inline_icons 로 등록된 아이콘 자리를 피해 줄을 바꾼다)
            ic = None
            line_words = len(re.findall(r"[A-Za-z]{2,}", "".join(x["text"] for x in spans_in)))
            rest = "".join(x["text"] for x in spans_in[spans_in.index(s):]) if s in spans_in else s["text"]
            # (앞 조각이 줄끝 하이픈 '<Year of man-' 으로 끝나면 낱말이 다음 줄로 이어진다 → 오른쪽 아이콘은 옆 칸
            #  - Flender 커플링 Ex 표시 표: '<Year of man- [Ex] I M2 Ex h Mb X' 로 묶이던 문제)
            if icons and line_words >= 3 and re.search(r"[A-Za-z]{2,}", last["text"]) and \
                    not re.search(r"[a-z]-$", last["text"].rstrip()) and (
                    re.search(r"[A-Za-z]{2,}", s["text"])
                    # 아이콘 바로 뒤가 문장부호(',' '.')이고 그 뒤에 낱말이 이어짐: 'The SPEED SPH [아이콘], SPEED SPL'
                    or (re.fullmatch(r"\s*[,.;:)]\s*", s["text"]) and re.search(r"[A-Za-z]{2,}", rest))):
                ic = _icon_in_gap(icons, px, nx, y0, y1, size)
            icon_gap = ic is not None
            # 좁은 칸의 양쪽 정렬 줄('between      shaft'): 두 낱말 사이가 넓어도 한 문구 (다음 낱말이 소문자)
            narrow_just = (ln["bbox"][2] - ln["bbox"][0] < 120 and len(real) == 2 and gap < 6.0 * size
                           and re.fullmatch(r"[A-Za-z]{2,}", last["text"].strip() or "-") is not None
                           and re.fullmatch(r"[a-z]{2,}[.,]?", s["text"].strip()) is not None)
            # 큰 굵은 코드 글자 + 작은 설명 ('1A' 10.8pt + '3NC/1NO, slow acting,' 6.5pt - 주문 코드표): 다른 칸이다
            big_code = (not segs and n_real == 1 and bool(_BIG_CODE_RE.fullmatch(last["text"].strip()))
                        and last["size"] >= 1.4 * s["size"] and gap > 0.25 * s["size"])
            hard = wall or bullet or big_code or s.get("_tabcol") or (col and not icon_gap) or (gap > max(6.0, 0.8 * size) and not justified and not icon_gap
                                                                 and not narrow_just)
            if hard or math_edge:
                segs.append(cur)
                cur = []
                if not hard:
                    s = dict(s, _soft=True)  # 수식 경계로만 나뉨 (문장 중간 수식이면 다시 붙임)
            elif icon_gap and (ic["vec"] or ic.get("xref")):  # 문장 중간 아이콘 → 표시 기호 (번역문과 함께 옮김)
                cur.append(dict(s, text=f" ⟦I{ic['id']}⟧" + ("" if s.get("_icon_tight") else " "), bbox=tuple(ic["r"]),
                                _icon_id=ic["id"], _icon_rect=tuple(ic["r"]), _icon_xref=ic.get("xref") or 0))
        cur.append(s)
        last = s
    if cur:
        # 줄 끝 바로 뒤의 도형 아이콘('Use [아이콘] or [아이콘]' 의 두 번째): 표시 기호로 붙여 함께 옮긴다
        lastr = [x for x in cur if x["text"].strip()]
        tail = re.findall(r"[A-Za-z]+", lastr[-1]["text"])[-1:] if lastr else []
        cur_text = "".join(x["text"] for x in cur)
        if icons and tail and tail[0].lower() in ICON_LEAD_WORDS and \
                (tail[0].lower() not in ("and", "or", "the", "with") or "⟦I" in cur_text) and \
                len(re.findall(r"[A-Za-z]{2,}", cur_text)) >= 3:
            # ('and'·'or' 로 끝난 줄은 앞에 이미 아이콘이 있을 때만: 'Use [아이콘] or [아이콘]'.
            #  '… o-rings 11R and' 뒤 그림 테두리 조각을 아이콘으로 잡아 문장 속에 빈칸이 생기던 문제)
            sz = max(lastr[-1]["size"], 1.0)
            ex = lastr[-1]["bbox"][2]
            for ic in icons:
                r = ic["r"]
                if ic["vec"] and not ic.get("has_text") and 0 <= r.x0 - ex <= 1.5 * sz and r.width <= 2.5 * sz and \
                        y0 - 0.2 * sz <= (r.y0 + r.y1) / 2 <= y1 + 0.2 * sz:
                    cur.append(dict(lastr[-1], text=f" ⟦I{ic['id']}⟧", bbox=tuple(r), _icon_id=ic["id"],
                                    _icon_rect=tuple(r)))
                    break
        segs.append(cur)
    for sg in segs:  # 끝에 붙은 공백 조각 제거
        while sg and not sg[-1]["text"].strip():
            sg.pop()
    out = []
    for sg in segs:
        r = fitz.Rect(sg[0]["bbox"])
        for s in sg[1:]:
            if s["text"].strip():
                r |= fitz.Rect(s["bbox"])
        text = seg_text(sg)
        if text:
            out.append({"bbox": tuple(r), "spans": sg, "dir": ln["dir"], "_text": text,
                        "_math": all(is_math_span(x) for x in sg)})
    # 수식 조각(줄 앞/뒤의 𝑃 기호, 첨자 등)은 번역하지 않고 원본 그대로 둔다
    # 예) "𝑃 measured/windbox = Current measured windbox pressure" → "= 현재 측정된 …" 만 번역
    lead = 0
    while lead < len(out) - 1 and out[lead]["_math"]:
        lead += 1
    trail = len(out)
    while trail > lead + 1 and out[trail - 1]["_math"]:
        trail -= 1
    trimmed = bool(lead or trail < len(out))
    if trimmed:
        out = out[lead:trail]
    # 문장 중간의 수식(예: "where 𝑥 is …")은 떼지 않고 다시 한 문장으로
    j = 1
    while j < len(out):
        if out[j]["spans"][0].get("_soft"):
            a, b = out[j - 1], out[j]
            out[j - 1] = dict(a, bbox=tuple(fitz.Rect(a["bbox"]) | fitz.Rect(b["bbox"])), spans=a["spans"] + b["spans"],
                              _text=a["_text"] + " " + b["_text"], _math=a["_math"] and b["_math"])
            del out[j]
        else:
            j += 1
    if lead:
        # 수식 뒤 설명 = 항목 시작 (앞 줄과 합치지 않음). 줄 '끝'의 기호만 뗀 경우('… section. → [아이콘] 21')는
        # 문장의 둘째 줄일 수 있으므로 항목 시작으로 보지 않는다
        out[0]["_marker"] = True
    if out and all(o["_math"] for o in out):
        return []  # 수식만 있는 줄
    if len(out) >= 2 and MARKER_RE.match(out[0]["_text"]):
        gap = out[1]["bbox"][0] - out[0]["bbox"][2]
        far = gap > 3.0 * max(out[0]["spans"][0].get("size", 1.0), 1.0)
        mx0 = out[0]["bbox"][0]
        out = out[1:]
        if not far:  # 멀리 떨어진 왼쪽 글자(그림 속 기호 등)는 이 줄의 글머리표가 아니다 → 새 항목으로 보지 않음
            out[0]["_marker"] = True
            # 기호 위치: 다음 줄이 기호 아래(왼쪽)로 돌아가는 글머리 항목('• two-piece stem - … higher' / 'values of Kv/Cv …')을
            # 잇는 데 쓴다. 없으면 둘째 줄이 따로 떨어져 다음 항목의 둘째 줄과 묶이고 4pt 로 줄었다 (STG 0008-0010 2082쪽 ABO 카탈로그)
            out[0]["_marker_x0"] = mx0
    elif (len(out) >= 2 and re.fullmatch(r"\d{1,2}", out[0]["_text"].strip()) and re.match(r"[A-Z][a-z]", out[1]["_text"])
          and out[1]["bbox"][0] - out[0]["bbox"][2] >= 0.9 * max(out[0]["spans"][0]["size"], 1.0)):
        # 장 제목의 번호('4   Design and Function'): 점 없는 번호도 번호 칸에 그대로 두고 제목만 번역
        # (붙여서 번역하면 '4 설계 및 기능' 이 번호 자리에서 시작해 다른 제목들과 줄이 어긋난다)
        out = out[1:]
        out[0]["_marker"] = True
    return out


def join_hyphenated(parts: list[str]) -> str:
    """여러 줄을 한 문장으로 잇는다. 줄 끝 하이픈 처리:
    - 선택 하이픈(U+00AD, 줄 끝에서만 보이는 하이픈): 지우고 붙인다  'param\xad' + 'eters' → 'parameters'
    - 보이는 하이픈: 원래 하이픈이 있는 복합어/번호일 수 있으므로 남기고 띄어 쓰지 않는다
      'start-' + 'up' → 'start-up', 'VP-220202-16-101-0001-' + '0474' → 'VP-220202-16-101-0001-0474'"""
    out = ""
    for t in parts:
        t = t.strip()
        if not t:
            continue
        if not out:
            out = t
        elif out.endswith("\u00ad"):
            out = out[:-1] + t
        elif out.endswith("\u2010") and len(out) > 2 and out[-2].islower() and t[:1].islower():
            out = out[:-1] + t  # 줄 끝 U+2010 = 낱말을 끊은 하이픈 ('regula‐' + 'tions' → 'regulations')
        elif out.endswith("-") and len(out) > 2 and out[-2] not in " -" and t[:1].isalnum():
            out = out + t
        else:
            out = out + " " + t
    return out


# 굵은 글꼴 이름: Bold 외에 Demi/SemiBold/Heavy/Black ('E+-HSerif-Demi' 제목이 보통 글씨로 번역되던 문제)
# Impact 는 이름에 Bold 가 없지만 아주 굵은 제목 글꼴 (STG 0008-0010 2082쪽 ABO 카탈로그 빨간 제목 'DESIGN ADVANTAGES' 가 가는 글씨로 찍힘)
BOLD_FONT_RE = re.compile(r"bold|demi|heavy|black|impact|[-,](?:bd|hv)\b", re.I)


def _group_to_unit(page, g: list[dict], cell=None) -> Optional[Unit]:
    rect = fitz.Rect(g[0]["bbox"])
    for ln in g[1:]:
        rect |= fitz.Rect(ln["bbox"])
    text = clean_text(join_hyphenated([ln["_text"] for ln in g]))
    if not text:
        return None
    w = Counter()
    alnum = Counter()  # 굵기 비율은 글자·숫자로만 센다 ('::Data Sheet:: | ::Chapter 3:' 의 일반체 기호는 빼고)
    for ln in g:
        for s in ln["spans"]:
            if s["text"].strip():
                bold = bool(s["flags"] & 16) or bool(BOLD_FONT_RE.search(s["font"]))
                # 크기·색은 글자·숫자로 센다 (목차의 8pt 점선 '. . . .' 이 12pt 제목보다 많아 제목이 작게 그려지던 문제)
                n_al = sum(1 for ch in s["text"] if ch.isalnum())
                w[(round(s["size"], 1), s["color"], bold)] += n_al * 1000 + len(s["text"].strip())
                alnum[bold] += sum(1 for ch in s["text"] if ch.isalnum())
    (size, color, bold), _ = w.most_common(1)[0]
    # 작은 대문자(small caps: 'O' 10pt + 'PERATING' 8pt): 작은 글자가 많아 작은 크기가 대표가 되면
    # 번역문이 작게 그려진다 → 첫 글자(큰 대문자) 크기를 쓴다
    sc_big, sc_n, tot_n = 0.0, 0, 0
    for ln in g:
        sps = [x for x in ln["spans"] if x["text"].strip()]
        for x in sps:
            tot_n += sum(1 for ch in x["text"] if ch.isalnum())
        for a_, b_ in zip(sps, sps[1:]):
            ta, tb = a_["text"].strip(), b_["text"].strip()
            if (re.fullmatch(r"[A-Z]", ta[-1:] or "") and (len(ta) == 1 or ta[-2:-1] == " ")
                    and re.fullmatch(r"[A-Z][A-Z'’\-]*", tb) and 0.65 * a_["size"] <= b_["size"] <= 0.9 * a_["size"]):
                sc_big = max(sc_big, a_["size"])
                sc_n += len(tb) + 1
    if sc_big and tot_n and sc_n >= 0.5 * tot_n and size < sc_big:
        size = round(sc_big, 1)
    if alnum[True] + alnum[False]:
        # 굵기는 글자·숫자로만 정한다: 앞머리만 굵은 문장('For version … only: Slide thrower …')은 보통 글씨,
        # 굵은 제목 뒤 보통 글씨 점선('2. Safety Instructions……')은 굵은 글씨 (점선 개수에 끌려가지 않게)
        bold = alnum[True] >= 0.8 * (alnum[True] + alnum[False])
    first = g[0]["spans"][0]
    rotated = any(abs(ln["dir"][0]) < 0.99 for ln in g)
    align = "left"
    if len(g) == 1 and g[0].get("_align"):
        align = g[0]["_align"]  # 줄 나누기 단계에서 정해 둔 정렬 (오른쪽 맞춘 '항목 :' - split_label_value_rows)
    listed = bool(g[0].get("_marker") or BULLET_RE.match(text) or NUMBERING_RE.match(text))
    if len(g) > 1 and not listed:
        # (번호·글머리 항목은 내어쓰기라 왼쪽 끝이 줄마다 다르다: 두 줄이 우연히 같은 곳에서 끝나도
        #  오른쪽 정렬이 아니다 - '2. Version with … Slide the primary ring' 이 오른쪽 정렬로 그려지던 문제)
        L = [ln["bbox"][0] for ln in g]
        R = [ln["bbox"][2] for ln in g]
        C = [(ln["bbox"][0] + ln["bbox"][2]) / 2 for ln in g]
        Ci = [(_ink_x0(ln) + _ink_x1(ln)) / 2 for ln in g]  # 줄 끝 공백을 뺀 가운데
        # 내어쓰기 문단('Note: - If the negative pressure …' / '(-100mbar(g)) the filter …'): 둘째 줄부터 같은 곳에서
        # 시작하고 첫 줄만 왼쪽(항목 이름)에서 시작한다. 줄 길이가 우연히 맞아 가운데가 같으면 가운데 정렬로 잡혀
        # 번역문 둘째 줄이 가운데에 찍혔다 (STG 0008-0009 Franke 필터 '참고:' 문단)
        hang_par = (all(abs(x - L[1]) < 1.0 for x in L[1:]) and L[0] < L[1] - 1.5
                    and (len(g) >= 3 or bool(re.match(r"\s*[A-Za-z][A-Za-z .]{0,24}:\s", text))))
        if max(L) - min(L) < 1.5:
            align = "left"
        elif hang_par:
            align = "left"
        elif (min(max(C) - min(C), max(Ci) - min(Ci)) < max(1.5, 0.25 * size)  # 줄 끝 공백 때문에 가운데가 조금 어긋나는 것까지 허용
              or (max(L) - min(L) >= 1.5 * size and max(Ci) - min(Ci) < 0.6 * size)):
            align = "center"
        elif max(R) - min(R) < 1.5:
            align = "right"
    elif cell is not None:  # 한 줄짜리 셀: 셀 안에서 가운데 정렬인지 확인
        lm, rm = rect.x0 - cell.x0, cell.x1 - rect.x1
        # 글머리표 항목('-  IEC 61158 …')은 여백이 우연히 비슷해도 왼쪽 정렬 목록이다
        if lm > 4 and rm > 4 and abs(lm - rm) < max(2.0, 0.1 * (lm + rm)) and not g[0].get("_marker"):
            align = "center"
        elif lm > 3 * max(rm, 1) and rm < 6 and not re.search(r"[A-Za-z]{3,}", text):
            align = "right"  # 오른쪽 정렬은 숫자 위주 칸만 (글자 칸은 왼쪽 정렬로 둔다)
    lines = [(*ln["bbox"], ln.get("_oy", ln["spans"][0]["origin"][1]), ln.get("_size", ln["spans"][0]["size"]))
             for ln in g]
    # 기호 + 글자 첨자(P wbox, T bed ave): 번역하면 첨자 모양이 사라지므로 원본 그대로 둔다
    symbol = False
    if len(g) == 1 and len(text) <= 24 and len(text.split()) <= 3:
        sp = [s for s in g[0]["spans"] if re.search(r"[A-Za-z0-9]", s["text"])]
        big = max((s["size"] for s in sp), default=0.0)
        symbol = (any(s["size"] >= 0.95 * big and len(s["text"].strip()) <= 3 for s in sp)
                  and any(s["size"] <= 0.8 * big and re.search(r"[A-Za-z]", s["text"]) for s in sp))
    uls = [ul for ln in g for ul in ln.get("_uls", [])]
    return Unit(page=page.number, idx=0, rect=rect, text=text, size=size, color=color,
                bold=bold, origin_y=first["origin"][1], align=align, rotated=rotated,
                dirn=tuple(round(v, 3) for v in g[0].get("dir", (1.0, 0.0))),
                cell=fitz.Rect(cell) if cell is not None else None, last_x1=g[-1]["bbox"][2],
                bullet=bool(g[0].get("_marker") or BULLET_RE.match(text)),
                lines=lines, uls=uls, segs=list(g), symbol=symbol,
                hang=_hang_of(g, text, cell),
                icon_map={f"⟦I{sp['_icon_id']}⟧": fitz.Rect(sp["_icon_rect"]) for ln in g for sp in ln["spans"]
                          if sp.get("_icon_id") and f"⟦I{sp['_icon_id']}⟧" in text},
                icon_img={f"⟦I{sp['_icon_id']}⟧": sp["_icon_xref"] for ln in g for sp in ln["spans"]
                          if sp.get("_icon_id") and sp.get("_icon_xref") and f"⟦I{sp['_icon_id']}⟧" in text},
                callouts=[tuple(sp["_callout"]) for ln in g for sp in ln["spans"] if sp.get("_callout")])


def _hang_of(g: list[dict], text: str, cell) -> float:
    """내어쓰기(+) / 첫 줄 들여쓰기(-). 표 셀 안은 0."""
    if len(g) < 2 or cell is not None:
        return 0.0
    d = g[1]["bbox"][0] - g[0]["bbox"][0]
    rest_same = all(abs(x["bbox"][0] - g[1]["bbox"][0]) < 1.5 for x in g[1:])
    if 2.0 < d < 60.0 and (BULLET_RE.match(text) or rest_same):
        return d  # 내어쓰기: 둘째 줄부터 같은 만큼 안쪽 (글머리표 항목, 부품 목록의 둘째 줄)
    rest_aligned = len(g) < 3 or abs(g[2]["bbox"][0] - g[1]["bbox"][0]) < 2.0
    if -60.0 < d < -2.0 and rest_aligned:
        return d  # 첫 줄만 안쪽에서 시작하는 문단 (탭 들여쓰기, 단계 번호 뒤)
    return 0.0


# 목차 점선: "Purpose of the manual ........" / "Title . . . . ." / "Title ……"
LEADER_RE = re.compile(r"^(.*?[^.\s·…\-–_](?:\.(?=\s+[\-–_]))?)\s*(?:(?:[.·…]\s*){4,}|(?:[\-–_]\s*){5,})((?:(?:pag|page|pg|p|s|seite)\.?\s*)?\d{1,4}|(?:pag|page|pg|seite)\.?)?\s*$", re.I)  # 점선 또는 줄표 선(-----)
NUMBERING_RE = re.compile(r"^\s*(?:\d+(?:\.\d+)*\.?|[A-Z]\.|\(?[a-z]\))\s+\S")


def _rule_between(a, b, hedges) -> bool:
    """a(위)와 b(아래) 사이에 가로 괘선(표의 행 경계 등)이 있는지"""
    lo, hi = min(a.y1, b.y0) - 1.0, max(a.y1, b.y0) + 1.0
    x0, x1 = max(a.x0, b.x0), min(a.x1, b.x1)
    if x1 <= x0:
        x0, x1 = min(a.x0, b.x0), max(a.x1, b.x1)
    for y, xa, xb in hedges or []:
        if lo <= y <= hi and xa < x1 and xb > x0:
            return True
    return False


_WORD_CONN_END_RE = re.compile(r"\b(?:and|or|of|the|a|an|to|with|for|in|on|by|from|at|as|into|than|per|via)\s*$", re.I)


def _row_label(units: list, r, size: float) -> bool:
    """r 줄의 바로 왼쪽(같은 높이)에 ':' 로 끝나는 항목 이름이 있는가"""
    return any(o.rect.x1 <= r.x0 + 2 and r.x0 - o.rect.x1 < 250 and abs(o.rect.y0 - r.y0) < 0.5 * max(size, 1.0)
               and o.text.rstrip().endswith(":") and len(o.text) <= 60 for o in units)


# ─── 영어가 아닌 글 판단은 engines/lang_engine.py (번역 요청 쪽에서도 같은 기준을 쓴다) ───────────
from engines.lang_engine import (_en_loan, _is_foreign, _lang_score, detect_doc_languages, foreign_lang_name,  # noqa: E402
                                 foreign_words, interleaved_languages, line_lang, set_doc_languages)


def _doc_languages(doc, label: str = "") -> Optional[frozenset]:
    """문서 글(많으면 고르게 600쪽까지)에서 쓰인 외국어 (lang_engine.detect_doc_languages)."""
    n = len(doc)
    step = max(1, n // 600)
    texts = []
    for i in range(0, n, step):
        try:
            texts.append(doc[i].get_text("text"))
        except Exception:  # noqa: BLE001
            pass
    langs = detect_doc_languages(texts)
    if langs:
        from engines.lang_engine import LANG_KO
        names = ", ".join(LANG_KO.get(x, x) for x in sorted(langs))
        print(f"  [{label}] 영어 외 언어가 쓰인 문서: {names} → 이 언어 글은 번역하지 않고 원문 유지")
    return langs


LANG_NAME_RE = re.compile(r"(?i)(?:english|e?n?g?lish|deutsch|fran[cç]ais|svenska|nederlands|italiano|espa[nñ]ol|"
                          r"portugu[eê]s|dansk|norsk|suomi|polski|[čc]e[šs]tina|magyar)")


def _foreign_column_headings(cand: list, verdict: dict) -> list:
    """언어별 단이 나란한 쪽(독일어 | 영어 | 프랑스어)에서 영어와 철자가 같은 외국어 단의 짧은 제목('3.4. Dangers', 'Danger !')을
    찾는다: 그 단의 본문이 모두 외국어면 제목도 외국어다 (프랑스어 단 제목만 한글이 되던 문제 - STG 0008-0010 9781쪽).
    한 단에 세 언어를 위아래로 쌓은 큰 제목('3. Safety instructions')은 단 본문보다 위에 있어 건드리지 않는다."""
    cols: list = []  # [x0, x1, y0(본문 맨 위), y1, 외국어 문단 수, 영어 문단 수]
    for u in sorted(cand, key=lambda q: q.rect.x0):
        en, fo = line_lang(u.text)[:2]
        if u.rotated or u.tkey or len(re.findall(r"[A-Za-zÀ-ÿ]{2,}", u.text)) < 5 or max(en, fo) < 3:
            continue
        f = verdict[id(u)]
        c = next((c for c in cols if abs(c[0] - u.rect.x0) <= 12), None)
        if c is None:
            cols.append([u.rect.x0, u.rect.x1, u.rect.y0, u.rect.y1, int(f), int(not f)])
        else:
            c[1], c[2], c[3] = max(c[1], u.rect.x1), min(c[2], u.rect.y0), max(c[3], u.rect.y1)
            c[4] += int(f)
            c[5] += int(not f)
    cols = [c for c in cols if c[4] + c[5] >= 3]
    fcols = [c for c in cols if c[5] == 0]
    ecols = [c for c in cols if c[4] == 0]
    if not fcols or not ecols:
        return []
    out = []
    for u in cand:
        ws = re.findall(r"[A-Za-zÀ-ÿ]{2,}", u.text)
        if verdict[id(u)] or u.rotated or u.tkey or not ws or len(ws) > 3:
            continue
        c = next((c for c in fcols if c[0] - 3 <= u.rect.x0 and u.rect.x1 <= c[1] + 3), None)
        if c is None or any(e[0] - 3 <= u.rect.x0 < e[1] for e in ecols):
            continue
        row = any(o is not u and abs(o.rect.y0 - u.rect.y0) <= 3 and abs(o.size - u.size) <= 0.5
                  and any(e[0] - 3 <= o.rect.x0 < e[1] for e in ecols) for o in cand)  # 영어 단의 같은 높이 제목
        if row or c[2] <= u.rect.y0 <= c[3]:
            out.append(u)
    return out


def _stray_ocr_words(us: list) -> list:
    """여러 언어 쪽(외국어 원문 문구 3개 이상)에 홀로 남은 소문자 한 낱말 OCR 토막('light', 'ate', 'aon'): 못 읽은 제목·목차 줄의
    끝 조각이라 그것만 번역하면 원문 줄에 한글 한 낱말이 끼거나 4pt 로 준다 (STG 0008-0010 9787·9772쪽) → 원문 유지"""
    mixed = [k for k in us if "옆 단과 섞여 읽힘" in (k.scope_keep or "")]
    if sum(1 for u in us if (u.scope_keep or "").startswith("병기")) < 3 and not mixed and not any(
            (u.scope_keep or "").startswith("OCR 로 못 읽은") for u in us):
        return []

    def beside(u) -> bool:
        # 옆 단과 섞여 읽힌 문단에 바로 붙은 나머지 줄('-10 °C to +50 °C.', 'into account.' - 9793쪽): 문단 가운데 한 줄만
        # 한글이 되지 않게 그 문단과 같이 원문
        for k in mixed:
            for r in (k.ocr_lines or [tuple(k.rect)]):
                if (max(u.rect.y0 - r[3], r[1] - u.rect.y1) <= 0.6 * max(u.size, 4.0)
                        and u.rect.x0 >= k.rect.x0 - 3 and u.rect.x1 <= k.rect.x1 + 3
                        and abs(u.size - k.size) <= 0.15 * max(k.size, 4.0)):
                    return True
        return False
    return [u for u in us if not u.scope_keep and u.source in ("ocr-page", "ocr-outline") and u.cell is None
            and not u.tkey and (re.fullmatch(r"[a-z]{2,12}", (u.text or "").strip()) or beside(u))]


def mark_foreign_language(page, units: list[Unit], force: bool = False) -> int:
    """영어가 아닌 글을 원문 유지로 표시. 판단할 낱말이 없는 조각('intatte', 'pulite' - 양쪽 정렬로 쪼개진 낱말)은
    그 조각이 들어 있는 원본 글 묶음(PyMuPDF 블록) 전체로 판단한다. 반환: 표시한 수.
    문서 전체가 영어가 아닌 경우(이탈리아어만 있는 매뉴얼)는 건드리지 않는다 - 그 판단은 페이지마다 영어가 있을 때만."""
    # OCR 글(스캔·윤곽선 글자 쪽)도 판단한다. 단 그림 속 라벨(ocr-image)은 빼고, 글자층이 없으니 글 묶음으로 미루지 않는다
    # (Rittal 조명 다국어 설명서 스캔 쪽의 독일어·프랑스어 칸이 번역기로 보내지고 '번역 누락 의심' 경보가 나던 문제 - STG 0008-0010)
    cand = [u for u in units if not u.scope_keep and (not u.ocr or u.source in ("ocr-page", "ocr-outline"))
            and re.search(r"[A-Za-zÀ-ÿ]{2,}", u.text or "")]
    if not cand:
        return 0
    try:
        blocks = [(fitz.Rect(b[:4]), b[4]) for b in page.get_text("blocks") if len(b) > 6 and b[6] == 0]
    except Exception:  # noqa: BLE001
        blocks = []
    verdict: dict = {}
    for u in cand:
        v = _is_foreign(u.text)
        if v is None and blocks and not u.ocr:
            best, area = None, 0.0
            for r, t in blocks:
                a = abs(r & u.rect) if r.intersects(u.rect) else 0.0
                if a > area:
                    best, area = t, a
            if best and area >= 0.5 * max(abs(u.rect), 1e-6):
                en, fo, morph = _lang_score(best)
                v = en == 0 and fo >= 2 and fo + morph >= 3  # 영어가 섞이지 않은 외국어 글 묶음만
        verdict[id(u)] = bool(v)
    # 근거가 약한 한두 낱말 조각('attrezzature', 'controllando' - 양쪽 정렬로 쪼개진 이탈리아어 낱말)은
    # 바로 옆(같은 줄 또는 위아래 줄, 같은 단) 문구를 따른다: 근처가 외국어뿐이면 외국어
    def weak(u) -> bool:
        en, fo, morph = _lang_score(u.text)
        return en == 0 and fo == 0 and morph <= 1 and len(re.findall(r"[A-Za-zÀ-ÿ]{2,}", u.text)) <= 2

    def near(a, b) -> float:  # 가까우면 거리(pt), 아니면 -1
        h = max(a.size, b.size, 4.0)
        dy = max(0.0, max(a.rect.y0, b.rect.y0) - min(a.rect.y1, b.rect.y1))
        dx = max(0.0, max(a.rect.x0, b.rect.x0) - min(a.rect.x1, b.rect.x1))
        if dy <= 0.3 * h and dx <= 4 * h:
            return dx  # 같은 줄
        if dx <= 0 and dy <= 1.6 * h:
            return dy  # 같은 단의 위아래 줄
        return -1.0

    for u in [x for x in cand if not verdict[id(x)] and weak(x)]:
        nb = sorted(((d, o) for o in cand if o is not u and not weak(o) for d in [near(u, o)] if d >= 0),
                    key=lambda x: x[0])
        if not nb:
            continue
        fo_n = sum(1 for _, o in nb if verdict[id(o)])
        en_n = sum(1 for _, o in nb if not verdict[id(o)] and _lang_score(o.text)[0] >= 1)
        if fo_n and verdict[id(nb[0][1])] and fo_n > en_n:
            verdict[id(u)] = True
    # 쪽 거의 전부가 한 외국어인 쪽(Sferaco 프랑스어 설치 설명서 'NOTICE MONTAGE ET ENTRETIEN …'): 영어와 철자가 같은
    # 제목('MAINTENANCE', 'OPERATION DE MAINTENANCE EN ATELIER')·바닥글('Date : 05/20', 'E-mail : …')만 번역되어
    # 프랑스어 쪽에 한글 제목 몇 개가 섞였다 → 뚜렷한 영어 문장(영어 근거 3개 이상, 외국어 근거 없음)이 아니면 쪽의 말을 따른다
    def _letters(u) -> int:
        return sum(1 for ch in u.text if ch.isalpha())
    fo_l = sum(_letters(u) for u in cand if verdict[id(u)])
    all_l = sum(_letters(u) for u in cand)
    fo_n0 = sum(1 for u in cand if verdict[id(u)])
    # 단, 여러 나라 말이 나란히 있고 뚜렷한 영어 문장도 있는 쪽(나라별 깃발 칸에 같은 주의 문구를 적은 다국어 쪽)은
    # '한 외국어 쪽'이 아니다 → 짧은 문구는 바로 위·아래(같은 칸) 문단의 말을 따른다. 영어 칸 제목 'CAUTION:'·머리말
    # 'PREFACE'·바닥글 'Page 5 of 48' 이 외국어로 남았다 (프랑스어 칸 'ATTENTION:'·네덜란드어 끝 줄 'product.' 는 원문,
    # STG 0008-0010 1314쪽 John Crane)
    fo_langs = {line_lang(u.text)[4] for u in cand if verdict[id(u)] and line_lang(u.text)[1] >= 2.0} - {""}
    en_prose = any(not verdict[id(u)] and _lang_score(u.text)[0] >= 3 and _lang_score(u.text)[1] == 0 for u in cand)
    multi = len(fo_langs) >= 3 and en_prose
    if fo_n0 >= 5 and all_l and fo_l >= 0.85 * all_l:
        v1 = dict(verdict)
        for u in cand:
            if verdict[id(u)]:
                continue
            en, fo, _m = _lang_score(u.text)
            # (낱말 3개 이하 꼬리표 'REF. NM-RTS-3P', 'Rev.' 도 쪽의 말을 따른다 - 프랑스어 쪽에 '전사.'·'개정' 이 섞였다)
            if ((en or fo) and not (en >= 3 and fo == 0)) or (
                    en <= 1 and len(re.findall(r"[A-Za-zÀ-ÿ]{2,}", u.text)) <= 3):
                if multi:
                    nb = sorted(((dd, o) for o in cand if o is not u and (v1[id(o)] or _lang_score(o.text)[0] >= 3)
                                 for dd in [near(u, o)] if dd >= 0), key=lambda x: x[0])
                    if not (nb and v1[id(nb[0][1])]):
                        continue
                verdict[id(u)] = True
    # 이 페이지에 영어 글이 있을 때만 (영어가 하나도 없는 쪽은 외국어 전용 문서일 수 있어 번역을 막지 않는다).
    # force: 문서의 다른 쪽에 영어 본문이 있는 병기 문서 → 영어가 없는 쪽(독일어 쪽 등)의 외국어 글도 원문 유지
    en_units = sum(1 for u in cand if not verdict[id(u)] and _lang_score(u.text)[0] >= 2)
    # 표 단위: 외국어 칸이 여럿이고 뚜렷한 영어 칸이 없는 표(핀란드어 부품표)는 판단이 애매한 칸
    # ('KPL', 'Kara', 'AISI 304', 'Vinyl')도 그 표의 언어를 따른다 → 표 하나가 반은 번역되고 반은 원문인 일 방지
    tables: dict = {}
    for u in cand:
        if u.tkey:
            tables.setdefault(u.tkey[0], []).append(u)
            tables.setdefault((u.tkey[0], "col", u.tkey[2]), []).append(u)  # 열 단위도 (언어별 열이 나란한 표)
    # 괘선으로 표를 못 잡은 표(배경색 칸만 있는 부품표)도 왼쪽 끝이 같은 짧은 문구들(한 열)을 한 묶음으로 본다
    short = [u for u in cand if not u.tkey and len(re.findall(r"[A-Za-zÀ-ÿ]{2,}", u.text)) <= 4]
    short.sort(key=lambda u: u.rect.x0)
    run: list = []
    for u in short + [None]:
        if u is not None and run and abs(u.rect.x0 - run[0].rect.x0) <= 2.5:
            run.append(u)
            continue
        if len(run) >= 4:
            tables[("xcol", round(run[0].rect.x0))] = run
        run = [u] if u is not None else []
    for key, cells in tables.items():
        n_fo = sum(1 for u in cells if verdict[id(u)] and line_lang(u.text)[1] >= 1.0)
        n_en = sum(1 for u in cells if not verdict[id(u)] and line_lang(u.text)[0] >= 1.0)
        n_en_strong = sum(1 for u in cells if not verdict[id(u)] and line_lang(u.text)[0] >= 2.0)
        col = isinstance(key, tuple)
        if n_fo >= 3 and (n_fo >= 4 * n_en or (col and n_en_strong == 0 and n_fo >= 2 * n_en)):
            # 열 하나가 거의 외국어면 그 열의 애매한 칸('Buna-N', 'Nylon-6', 스웨덴어 열 머리글 'Material')도 원문
            lim = 2.0 if col and n_en_strong == 0 else 1.0
            for u in cells:
                if not verdict[id(u)] and line_lang(u.text)[0] < lim:
                    ws = re.findall(r"[A-Za-z]{3,}", u.text)
                    if (n_en and ws and len(ws) <= 2 and all(_en_loan(w) for w in ws)
                            and isinstance(key, tuple) and key[0] == "xcol"):
                        # 언어별 낱말을 한 칸씩 쌓은 머리글 열('Mitta / Dimensioner / Dimension / Koko / Storlek / Size')의
                        # 흔한 영어 낱말('Dimension' - 프랑스어와 철자가 같아 점수 0)은 영어 (0042_1 60쪽)
                        continue
                    verdict[id(u)] = True
    for key, cells in tables.items():
        # 영어 칸이 대부분인 표 열의 약한 외국어 칸('Excitation ON' - 'excitation' 이 프랑스어 빈도가 조금 높아 프랑스어로
        # 판정, 신호 목록 열에서 그 칸만 원문으로 남았다 - STG 0008-0010 9929쪽)은 열의 말(영어)을 따른다
        if not (isinstance(key, tuple) and len(key) == 3 and key[1] == "col"):
            continue
        en_c = sum(1 for u in cells if not verdict[id(u)] and line_lang(u.text)[0] >= 1.0)
        fo_strong = sum(1 for u in cells if verdict[id(u)] and line_lang(u.text)[1] >= 2.0)
        if en_c >= 4 and fo_strong * 4 <= en_c:
            for u in cells:
                if verdict[id(u)] and line_lang(u.text)[1] < 2.0 and len(re.findall(r"[A-Za-zÀ-ÿ]{2,}", u.text)) <= 4:
                    verdict[id(u)] = False
    for key, cells in tables.items():
        # 언어별 낱말을 한 칸씩 쌓은 머리글 열(핀란드어·스웨덴어·영어): 흔한 영어 낱말 칸은 영어로 되돌린다
        # ('Mitta / Dimensioner / Dimension / Koko / Storlek / Size' 의 'Dimension' 이 이웃 칸을 따라 외국어로 남던 문제 - 0042_1 60쪽)
        if not (isinstance(key, tuple) and key[0] == "xcol"):
            continue
        if not any(not verdict[id(u)] and line_lang(u.text)[0] >= 1.0 for u in cells):
            continue
        for u in cells:
            ws = re.findall(r"[A-Za-z]{3,}", u.text)
            if (verdict[id(u)] and ws and len(ws) <= 2 and line_lang(u.text)[1] < 1.0
                    and all(_en_loan(w) for w in ws)):
                verdict[id(u)] = False
    # 글씨 모양으로 언어를 나눈 병기 쪽(AVS: 핀란드어는 바로 선 글씨, 영어는 기울임 글씨): 판단이 애매한 문구
    # ('Sarja Ecostar 77 & Ballstar 50' - 제품명뿐이라 낱말 근거가 약함)는 같은 글씨 모양의 다른 문구 언어를 따른다
    def _ital(u) -> Optional[bool]:
        for sg in u.segs or []:
            for sp in sg.get("spans", []):
                if sp.get("text", "").strip():
                    f = (sp.get("font") or "").lower()
                    return bool(sp.get("flags", 0) & 2) or "italic" in f or "oblique" in f
        return None
    sty: dict = {}
    for u in cand:
        it = _ital(u)
        if it is None:
            continue
        en, fo, _, _, _ = line_lang(u.text)
        c = sty.setdefault(it, [0, 0])
        if verdict[id(u)] and fo >= 1.0:
            c[0] += 1
        elif not verdict[id(u)] and en >= 1.0:
            c[1] += 1
    for it in (True, False):
        fo_c, en_c = sty.get(it, [0, 0])
        o_fo, o_en = sty.get(not it, [0, 0])
        if fo_c >= 5 and en_c <= 0.15 * fo_c and o_en >= 5 and o_fo <= 0.15 * o_en:
            for u in cand:
                if not verdict[id(u)] and _ital(u) is it and line_lang(u.text)[0] < 1.0:
                    verdict[id(u)] = True
    # 머리글 행이 모두 외국어인 표(핀란드어 부품표 'NO | NIMI | MATERIAALI | KPL'): 표 전체가 그 언어다.
    # 영어로도 읽히는 칸('Vinyl', 'CF3M (hits. päät AISI 316 L)')도 원문 (옆의 영어 표가 따로 번역된다)
    heads: dict = {}
    for u in cand:
        if u.tkey and u.tkey[1] == 0:
            heads.setdefault(u.tkey[0], []).append(u)
    for tk, hs in heads.items():
        hs_w = [h for h in hs if re.search(r"[A-Za-zÀ-ÿ]{3,}", h.text)]
        if len(hs_w) < 2 or not all(verdict[id(h)] for h in hs_w):
            continue
        body = [u for u in cand if u.tkey and u.tkey[0] == tk and u.tkey[1] > 0]
        n_fo = sum(1 for u in body if verdict[id(u)] and line_lang(u.text)[1] >= 1.0)
        if n_fo < 3:
            continue
        for u in body:
            en, fo, n_en, _, _ = line_lang(u.text)
            if not verdict[id(u)] and not (n_en >= 3 and fo == 0):
                verdict[id(u)] = True
    # 외국어 근거가 약한 문구(한 낱말 라벨 'Spanner', 'Lever', 상표 이름)는 이 쪽에 뚜렷한 외국어 글이 여럿
    # (3개 이상) 있을 때만 외국어로 본다 → 영어 매뉴얼 쪽의 낱말 하나가 원문으로 남지 않게
    # (영어 조각만 번역하는 나란히 쓴 머리글 'Mitat | Dimensioner | Dimensions (mm)' 의 외국어 조각도 센다 →
    #  그 머리글이 영어 쪽으로 바뀌었다고 같은 표의 핀란드어 낱말 'Ruuvivaihde' 가 번역으로 풀리지 않게 - 0042_1 57쪽)
    strong = sum(1 for u in cand if line_lang(u.text)[1] >= 2.0 and (verdict[id(u)] or foreign_words(u.text)))
    if strong < 3:
        for u in cand:
            if verdict[id(u)] and line_lang(u.text)[1] < 2.0:
                verdict[id(u)] = False
    # 나라 깃발별 칸의 제목: 바로 아래 항목이 모두 다른 나라 말이면 제목도 그 칸의 말로 본다.
    # (0042_1 56쪽: 제조사가 제목을 바꿔 적어 스웨덴 깃발 칸 제목이 영어 'Onnline butterfly valve 8000' →
    #  제목만 한글, 아래는 스웨덴어로 남아 어색했다. 영국 깃발 칸의 스웨덴어 제목은 원래대로 원문)
    v0 = dict(verdict)
    for u in cand:
        if verdict[id(u)] or u.tkey or len(re.findall(r"[A-Za-z]{2,}", u.text)) > 8:
            continue
        if not any(v0[id(o)] and o is not u and abs(o.size - u.size) <= 0.5 for o in cand):
            continue  # 같은 크기의 다른 나라 말 제목이 나란히 있는 쪽(언어별 칸)만
        below = sorted((o for o in cand if o is not u and o.rect.y0 >= u.rect.y1 - 1
                        and abs(o.rect.x0 - u.rect.x0) <= 1.5 * u.size and o.size < u.size - 0.5),
                       key=lambda o: o.rect.y0)
        run, last = [], u.rect.y1
        for o in below:
            if o.rect.y0 - last > 1.5 * max(o.size, 4.0):
                break
            run.append(o)
            last = o.rect.y1
        if len(run) >= 2 and all(verdict[id(o)] for o in run):
            verdict[id(u)] = True
    if multi:
        # 다국어 쪽: 외국어 근거가 약한 짧은 문구(깃발 칸 제목 'CAUTION:' - 같은 열 제목들이 '언어별 머리글 열'로 묶여
        # 외국어가 됨)는 바로 아래·위 문단(뚜렷한 영어 문장 / 뚜렷한 외국어 문장)의 말을 따른다 (STG 0008-0010 1314쪽)
        def _strong(o) -> Optional[bool]:
            en_o, fo_o = line_lang(o.text)[:2]
            if verdict[id(o)] and fo_o >= 2.0:
                return True
            if not verdict[id(o)] and _lang_score(o.text)[0] >= 3:
                return False
            return None
        for u in cand:
            if not verdict[id(u)] or line_lang(u.text)[1] >= 1.0 or len(re.findall(r"[A-Za-zÀ-ÿ]{2,}", u.text)) > 3:
                continue
            nb = sorted(((dd, o) for o in cand if o is not u and _strong(o) is not None
                         for dd in [near(u, o)] if dd >= 0), key=lambda x: x[0])
            if nb and _strong(nb[0][1]) is False:
                verdict[id(u)] = False
    for u in _foreign_column_headings(cand, verdict):
        verdict[id(u)] = True
    fo_units = [u for u in cand if verdict[id(u)]]
    if not fo_units or (en_units == 0 and not force):
        return 0
    for u in fo_units:
        u.scope_keep = f"병기: 영어 외 언어({foreign_lang_name(u.text)}) → 원문 유지"
    if len(fo_units) >= 3:
        # 다국어 설명서의 언어 이름 머리글('Deutsch | Français | English'): 다른 언어 머리글처럼 원문으로 둔다.
        # 윤곽선 머리글을 OCR 이 'Eng' + 'lish' 로 갈라 읽어 'lish' 만 번역되던 문제 (Rittal - STG 0008-0010)
        for u in cand:
            if not verdict[id(u)] and LANG_NAME_RE.fullmatch((u.text or "").strip()):
                u.scope_keep = "병기: 언어 이름 머리글(언어 이름) → 원문 유지"
    return len(fo_units)


def english_prose_units(units: list[Unit]) -> int:
    """영어 문장(영어 근거 3개 이상이고 외국어가 아닌 글) 수 - 문서에 영어 본문이 있는 쪽인지 판단용"""
    return sum(1 for u in units if not u.ocr and _lang_score(u.text)[0] >= 3 and _is_foreign(u.text) is False)


_HYPHEN_TAIL_RE = re.compile(r"[a-z]{2,8}[.,:;)]*")
_HYPHEN_END_RE = re.compile(r"[A-Za-z]{2,}[\u2010\u00ad-]\s*$")


def merge_paragraphs(units: list[Unit], hedges: Optional[list] = None) -> list[Unit]:
    """블록이 나뉘어 따로 저장된 문단을 하나의 번역 단위로 합친다.
    블록 안에서 줄을 잇는 것과 같은 규칙(continues)을 쓴다. 표/다단 문구, 글머리표/번호/목차 줄은 합치지 않음."""
    def ok(u: Unit) -> bool:
        return (u.kind == "text" and u.cell is None and not u.rotated and not u.tab and bool(u.segs)
                and u.source in ("native", "native-ocr") and bool(re.search(r"[A-Za-z]{2,}", u.text))
                and not u.segs[0].get("_kvrow"))

    out: list[Unit] = []
    for b in sorted(units, key=lambda u: (round(u.rect.y0, 1), u.rect.x0)):
        target = None
        if b.kind == "text" and not b.rotated and _HYPHEN_TAIL_RE.fullmatch(b.text.strip()):
            # 표 칸 안 가운데 맞춘 글의 줄 끝 하이픈 뒷조각('Input 1 (I1): 5-wire potentiome‐' / 'ter'): 표 칸 글은 아래
            # 문단 합치기 대상이 아니라 'ter' 가 따로 떨어져 외국어(포르투갈어)로 판정돼 원문으로 남았다 (STG 0008-0010 2524쪽)
            for a in reversed(out[-8:]):
                sz = max(a.size, 1.0)
                if (a.kind == "text" and a.cell == b.cell and not a.rotated and _HYPHEN_END_RE.search(a.text)
                        and abs(a.size - b.size) <= 0.6 and -0.5 * sz <= b.rect.y0 - a.rect.y1 <= 0.6 * sz
                        and b.rect.x0 >= a.rect.x0 - 1 and b.rect.x1 <= a.rect.x1 + 1):
                    target = a
                    b._ccont = _centered(a.segs[-1], b.segs[0]) if a.segs and b.segs else False
                    break
        if (target is None and ok(b) and not b.bullet and not BULLET_RE.match(b.text) and not NUMBERING_RE.match(b.text)
                and not LEADER_RE.match(b.text) and not getattr(b, "_item_start", False)):
            recent = out[-8:]
            for a in reversed(recent):
                # 사이에 다른 글 줄이 끼어 있으면(같은 열, a 와 b 사이 높이) 건너뛰어 합치지 않는다 ('(1) - stem axis' /
                # '(2) - stem offset' 사이를 건너 'is off the sealing surface' + 'off the pipeline axis' 가 한 문구가 되어
                # 범례 두 항목이 섞였다 - STG 0008-0010 2082쪽 ABO 카탈로그)
                if any(c is not a and c.kind == "text" and c.rect.y0 >= a.rect.y1 - 1 and c.rect.y1 <= b.rect.y0 + 1
                       and min(c.rect.x1, b.rect.x1) - max(c.rect.x0, b.rect.x0)
                       >= 0.5 * max(min(c.rect.width, b.rect.width), 1.0)
                       and re.search(r"[A-Za-z]{2,}", c.text) for c in recent):
                    continue
                # 그림 속 상자 글(괘선 없는 표 행으로 잡힌 'tab' 줄): 가운데가 같고 바로 아래 줄로 이어지는 미완 문장이면
                # 블록이 나뉘었어도 같은 문구 (0041 209쪽 고장표 'Check if all coils are connected and' / 'if so proceed …')
                tab_cont = (a.tab and a.kind == "text" and a.cell is None and not a.rotated and bool(a.segs)
                            and a.source in ("native", "native-ocr")
                            and (_centered(a.segs[-1], b.segs[0]) or abs(a.segs[-1]["bbox"][0] - b.segs[0]["bbox"][0]) < 2.0)
                            and not re.search(r"[.!?:;]\s*$", a.segs[-1]["_text"])
                            and (re.match(r"[a-z]", b.text.lstrip()) or _WORD_CONN_END_RE.search(a.segs[-1]["_text"]))
                            and -max(1.0, 0.6 * max(a.size, 1.0)) <= b.rect.y0 - a.rect.y1 <= 0.8 * max(a.size, 1.0))
                if (not ok(a) and not tab_cont) or LEADER_RE.match(a.text):
                    continue
                if abs(a.size - b.size) > 0.6 or a.bold != b.bold or a.color != b.color:
                    continue
                a.segs[-1]["_grp_text"] = a.text  # 문단 전체 낱말 수로 '이어지는 문장' 판단
                # 가운데 맞춘 문단의 마지막 줄(줄 상자의 공백 때문에 가운데가 몇 pt 어긋남): 윗줄이 연결어로 끝나고
                # 아랫줄이 소문자로 시작하며 문단 폭 안에 있으면 같은 문단 ('… damage to' / 'euipment or installations.')
                inside = (b.rect.x0 >= a.rect.x0 - 1 and b.rect.x1 <= a.rect.x1 + 1 and b.rect.x0 > a.rect.x0 + 2.0
                          and strong_continuation(a.segs[-1], b.segs[0])
                          and (_WORD_CONN_END_RE.search(a.segs[-1]["_text"])
                               or (re.match(r"[a-z]", b.text.lstrip())
                                   and abs((a.rect.x0 + a.rect.x1) / 2 - (b.rect.x0 + b.rect.x1) / 2) < 0.6 * max(a.size, 1.0))))
                # 가운데 맞춘 경고 상자 글('… there is a possible danger from rotating parts' / 'and/or live terminals.'):
                # 줄마다 시작 위치가 달라 x_ok 가 맞지 않는다 → 가운데가 같고 바로 아래 줄이며 윗줄이 문장 끝이 아니면 같은 문단
                if (not inside and _centered(a.segs[-1], b.segs[0]) and not re.search(r"[.!?:;]\s*$", a.segs[-1]["_text"])
                        # (줄 상자가 겹칠 만큼 줄 간격이 좁은 그림 속 상자 글도 - 0041 209쪽 고장표 'Check if all coils are
                        #  connected and' / 'if so proceed …': 줄 상자 높이 14.6, 줄 간격 9)
                        and -max(1.0, 0.6 * max(a.size, 1.0)) <= b.rect.y0 - a.rect.y1 <= 0.8 * max(a.size, 1.0)
                        and abs(a.rect.x0 - b.rect.x0) > 2.0
                        and (re.match(r"[a-z]", b.text.lstrip()) or _WORD_CONN_END_RE.search(a.segs[-1]["_text"]))):
                    inside = True
                # 문장 속 아이콘(버튼 그림)이 글자보다 커서 그 줄만 줄 간격이 벌어진 문단 ('To start the test,' /
                # 'press HP CV TEST - ON and [버튼] . Press SPEED SPH [아이콘] …' - STG 0008-0010 WinCC 설명서):
                # 아랫줄 아이콘의 윗변이 윗줄 바로 아래까지 올라와 있으면 같은 문단의 줄 간격으로 본다
                icon_cont = False
                if (b.icon_map or a.icon_map) and abs(a.rect.x0 - b.rect.x0) < 2.0 and abs(a.size - b.size) <= 0.6 \
                        and not re.search(r"[.!?:]\s*$", a.segs[-1]["_text"]):
                    b_top = [r.y0 for r in b.icon_map.values() if r.y0 < b.rect.y0 + 0.5 * b.size]
                    a_bot = [r.y1 for r in a.icon_map.values() if r.y1 > a.rect.y1 - 0.5 * a.size]
                    g_txt = b.rect.y0 - a.rect.y1
                    g_ic = min([min(b_top) - a.rect.y1] if b_top else [g_txt] + ([b.rect.y0 - max(a_bot)] if a_bot else []))
                    icon_cont = -0.5 * a.size <= g_txt <= 1.3 * a.size and g_ic <= 0.5 * a.size
                if not icon_cont and ((not x_ok(a.segs, b.segs[0]) and not inside)
                                      or not continues(a.segs[-1], b.segs[0], hedges)):
                    continue
                # 줄마다 왼쪽에 항목 이름('FM detector:' / 'Ambient light detection:')이 있는 값 칸:
                # 값('switched off (green checkmark not visible)')이 칸을 꽉 채워도 행마다 따로
                lb = fitz.Rect(a.lines[-1][:4]) if a.lines else a.rect
                # (단, 윗줄이 연결어로 끝나고 아랫줄이 소문자로 이어지는 문장은 한 문구 - 0041 209쪽 'It has been reached the' /
                #  'maximum pressure value …': 왼쪽의 'DESCRIPTION' 을 행 이름으로 보아 끊기던 문제)
                if (_row_label(units, lb, a.size) and _row_label(units, b.rect, b.size)
                        and not (_WORD_CONN_END_RE.search(a.segs[-1]["_text"]) and re.match(r"[a-z]", b.text.lstrip()))):
                    continue
                # 같은 높이에 다른 글이 나란히 있으면(표의 행) 문단이 아니다
                # 2단 편집 쪽: 윗줄이 단 너비를 꽉 채운 미완 문장이고 아랫줄이 소문자로 이어지면
                # ('… in accordance with' / 'this documentation …') 옆 단에 글이 있어도 같은 문단이다
                la = a.segs[-1]
                colw = max(la.get("_limit", la["bbox"][2]) - la.get("_left", la["bbox"][0]), 1.0)
                # (번호 'D)' 를 뗀 항목은 글 시작이 번호 오른쪽: 그 자리에 맞춰 내어 쓴 다음 줄도 같은 문단)
                a_x0 = min(a.rect.x0, a.segs[0]["bbox"][0]) if a.segs else a.rect.x0
                wrapped = (strong_continuation(la, b.segs[0]) and la["bbox"][2] - la["bbox"][0] >= 0.85 * colw
                           and (abs(a.rect.x0 - b.rect.x0) < 2.0 or abs(la["bbox"][0] - b.rect.x0) < 2.0
                                or abs(a_x0 - b.rect.x0) < 2.0
                                or ((a.bullet or NUMBERING_RE.match(a.text)) and len(a.lines or [1]) == 1
                                    and 0 < b.rect.x0 - a.rect.x0 <= 4.0 * max(a.size, 1.0)))
                           and a.text.strip() != b.text.strip())
                # 연결어(of the / to / and)로 끝난 미완 문장 + 소문자로 시작하는 다음 줄(내어쓰기 포함):
                # 'M = Centre-to-centre distance of the' / 'process connections' (옆 열에 사양 글이 있어도 한 문장)
                if (not wrapped and strong_continuation(la, b.segs[0]) and _WORD_CONN_END_RE.search(la["_text"])
                        and 0 <= b.rect.x0 - a.rect.x0 <= 4.0 * max(a.size, 1.0) and a.text.strip() != b.text.strip()):
                    wrapped = True
                # 가운데 맞춘 여러 줄 글(경고 상자 'CONTAINED WITHIN THIS' / 'DOCUMENT MAY COMPROMISE')은
                # 멀리 떨어진 옆 글(왼쪽 주소 칸)이 같은 높이에 있어도 같은 문단
                near = min(20.0, 1.6 * max(b.size, 1.0))  # 옆 상자 글과의 거리 (10.5pt 글 → 16.8pt, 0041 209쪽)
                centered_cont = (_centered(la, b.segs[0]) and not re.search(r"[.!?:;]\s*$", la["_text"])
                                 and not any(o is not a and o is not b and o.rect.y1 > b.rect.y0 + 1 and o.rect.y0 < b.rect.y1 - 1
                                             and (b.rect.x0 - near < o.rect.x1 <= b.rect.x0 or b.rect.x1 <= o.rect.x0 < b.rect.x1 + near)
                                             for o in units))
                if not wrapped and not centered_cont and any(
                        o is not a and o is not b and o.rect.y1 > b.rect.y0 + 1 and o.rect.y0 < b.rect.y1 - 1
                        and (o.rect.x1 < b.rect.x0 or o.rect.x0 > b.rect.x1) and re.search(r"\w{2,}", o.text)
                        for o in units):
                    continue
                target = a
                b._ccont = bool((centered_cont and not wrapped) or (inside and a.align == "center"))
                break
        if target is None:
            out.append(b)
            continue
        target.text = join_hyphenated([target.text, b.text])
        # 가운데 맞춘 두 줄 제목(표지 제목 등)은 합친 뒤에도 가운데 정렬
        ca, cb = (target.rect.x0 + target.rect.x1) / 2, (b.rect.x0 + b.rect.x1) / 2
        if target.segs and b.segs:  # 줄 끝 공백을 뺀 가운데로도 비교
            ta, tb_ = target.segs[-1], b.segs[0]
            ia, ib = (_ink_x0(ta) + _ink_x1(ta)) / 2, (_ink_x0(tb_) + _ink_x1(tb_)) / 2
            if abs(ia - ib) < abs(ca - cb):
                ca, cb = ia, ib
        dx0 = abs(target.rect.x0 - b.rect.x0)
        centered = ((target.align == "center" or len(target.lines) == 1) and dx0 > 2.0 and
                    (abs(ca - cb) < max(1.5, 0.25 * target.size) or (dx0 >= 1.5 * target.size and abs(ca - cb) < 0.6 * target.size))) \
            or (getattr(b, "_ccont", False) and abs(ca - cb) < max(1.5, 0.25 * target.size))
        target.rect |= b.rect
        target.last_x1 = b.last_x1
        target.align = "center" if centered else "left"
        target.lines += b.lines
        target.uls += b.uls
        target.segs += b.segs
        target.icon_map.update(b.icon_map)
        target.icon_img.update(b.icon_img)
        target.obstacles += b.obstacles
        if not centered:  # 합친 뒤 들여쓰기 다시 계산 (첫 줄만 안쪽: 글머리표 뒤 첫 줄, 탭 들여쓰기)
            target.hang = _hang_of(target.segs, target.text, None)
    return mark_right_aligned_blocks(merge_centered_stacks(out))


def mark_right_aligned_blocks(units: list) -> list:
    """한 줄짜리 문구 여러 개가 오른쪽 끝을 맞춰 쌓인 덩어리(표지 오른쪽 정렬 제목·모델명 줄)를 오른쪽 정렬로 표시한다.
    줄마다 따로 저장되면 한 줄 문구는 정렬을 알 수 없어 왼쪽부터 그려져 표지 모양이 흐트러졌다.
    조건: 표 칸 밖, 위아래로 이어진(줄 간격 2.5줄 이내) 한 줄 문구 3개 이상의 오른쪽 끝이 ±1.5pt 안에서 같고,
    왼쪽 시작점은 20pt 이상 서로 다르다."""
    cand = [u for u in units if u.cell is None and not u.rotated and u.kind == "text" and len(u.lines or [1]) <= 1
            and u.align in ("left", "center") and u.size and not u.leader]
    cand.sort(key=lambda u: (u.page, u.rect.y0))
    used = set()
    for i, u in enumerate(cand):
        if id(u) in used:
            continue
        grp = [u]
        for v in cand[i + 1:]:
            if v.page != u.page:
                break
            last = grp[-1]
            if v.rect.y0 - last.rect.y1 > 2.5 * max(last.size, 1.0):
                break
            if abs(v.rect.x1 - u.rect.x1) <= 1.5:
                grp.append(v)
        # 왼쪽 끝이 본문의 다른 줄과 같은 글(글머리 항목·본문 줄)은 오른쪽 끝이 우연히 맞아도 왼쪽 정렬
        # ('- Material Storage and preservation guideline VP-…' 가 위쪽 문서 번호 열과 끝이 같아 오른쪽으로 밀리던 문제)
        ids_ = {id(g) for g in grp}
        grp = [g for g in grp if not any(id(o) not in ids_ and o.page == g.page and abs(o.rect.x0 - g.rect.x0) < 2.0
                                         and abs(o.rect.y0 - g.rect.y0) > 2.0 and o.kind == "text" and o.align != "right"
                                         for o in units)]
        if len(grp) >= 3 and max(g.rect.x0 for g in grp) - min(g.rect.x0 for g in grp) >= 20:
            for g in grp:
                g.align = "right"
                used.add(id(g))
    return units


def merge_centered_stacks(units: list) -> list:
    """좁은 칸에 가운데 맞춰 여러 줄로 쓴 행 이름이 PDF 안에서 따로따로 저장된 것을 잇는다
    ('2x TMT 4 to 20 mA or HART® in' / 'the terminal head with a high' / 'cover' → 한 문구).
    조건: 바로 아래 줄(줄 간격 이내), 줄 가운데가 같음, 폭 120pt 이하, 같은 크기·굵기,
    윗줄이 문장 끝이 아니고 아랫줄이 소문자로 시작하거나 윗줄이 연결어(in, of, and …)로 끝남."""
    out: list = []
    for b in sorted(units, key=lambda u: (u.page, round(u.rect.y0, 1), u.rect.x0)):
        hit = None
        for a in reversed(out[-120:]):  # (사이에 표의 다른 칸 '+', 'i', '(#1)' 이 많이 낀다)
            if (a.page != b.page or a.cell is not None or b.cell is not None or a.rotated or b.rotated
                    or a.kind != "text" or b.kind != "text" or a.source != b.source or a.leader or b.leader):
                continue
            if a.rect.width > 120 or b.rect.width > 120 or abs(a.size - b.size) > 0.6 or bool(a.bold) != bool(b.bold):
                continue
            la = fitz.Rect((a.lines or [tuple(a.rect)])[-1][:4])
            fb = fitz.Rect((b.lines or [tuple(b.rect)])[0][:4])
            gap = fb.y0 - la.y1
            if not (-1.0 <= gap <= 0.6 * max(a.size, 1.0)):
                continue
            if abs((la.x0 + la.x1) / 2 - (fb.x0 + fb.x1) / 2) > max(1.5, 0.25 * a.size) or abs(la.x0 - fb.x0) < 2.0:
                continue
            if re.search(r"[.!?:;]\s*$", a.text.strip()):
                continue
            if len(re.findall(r"[A-Za-z]{2,}", a.text)) < 2:
                continue  # 한 글자 칸('A' 개정 기호)·단어 하나는 행 이름의 첫 줄이 아니다
            if re.search(r"www\.|https?://|@\w", b.text + " " + a.text, re.I):
                continue  # 주소·누리집 줄('SUMITOMO SHI FW' / 'www.shi-fw.com')은 따로
            if la.width < 0.65 * fb.width:
                continue  # 윗줄이 짧다 = 칸이 좁아서 꺾인 줄이 아니다 ('soft seated' / 'see techn. appendix: KWD-1')
            if not (re.match(r"[a-z]", b.text.lstrip())
                    or re.search(r"\b(?:and|or|of|the|to|with|for|in|on|by|from|at|as|into|than|per|via)\s*$", a.text)):
                continue
            hit = a
            break
        if hit is None:
            out.append(b)
            continue
        hit.text = join_hyphenated([hit.text, b.text])
        hit.rect |= b.rect
        hit.lines = list(hit.lines) + list(b.lines)
        hit.segs = list(hit.segs) + list(b.segs)
        hit.last_x1 = b.last_x1
        hit.align = "center"
        hit.scope_keep = hit.scope_keep or b.scope_keep
    return out


DOTS_RE = re.compile(r"^\s*(?:(?:[.·…]\s*){4,}|(?:[\-–_]\s*){5,})$")


def merge_leader_rows(segs: list[dict]) -> list[dict]:
    """목차 한 줄이 [제목] [. . . . 점선] [쪽번호] 세 조각으로 따로 저장된 경우 한 조각으로 합친다.
    → 기존 목차 처리(LEADER_RE: 점선은 번역 뒤 다시 채움, 쪽번호 유지)가 적용되고,
    제목끼리/점선끼리 위아래로 묶여 한 문단이 되는 일을 막는다."""
    if not any(DOTS_RE.match(sg["_text"]) for sg in segs):
        return segs
    used: set = set()
    out: list[dict] = []
    for d in segs:
        if not DOTS_RE.match(d["_text"]) or id(d) in used:
            continue
        cy, h = (d["bbox"][1] + d["bbox"][3]) / 2, max(1.0, d["bbox"][3] - d["bbox"][1])
        row = [x for x in segs if x is not d and id(x) not in used
               and abs((x["bbox"][1] + x["bbox"][3]) / 2 - cy) < 0.35 * h]
        left = [x for x in row if x["bbox"][2] <= d["bbox"][0] + 1.0 and not DOTS_RE.match(x["_text"])]
        right = [x for x in row if x["bbox"][0] >= d["bbox"][2] - 1.0 and re.fullmatch(r"\d{1,4}", x["_text"].strip())]
        if not left:
            continue
        t = max(left, key=lambda x: x["bbox"][2])
        n = min(right, key=lambda x: x["bbox"][0]) if right else None
        parts = [t, d] + ([n] if n else [])
        spans = []
        for k, x in enumerate(parts):
            if k:
                ref = x["spans"][0]
                spans.append(dict(ref, text=" ", bbox=(parts[k - 1]["bbox"][2], ref["bbox"][1], x["bbox"][0], ref["bbox"][3])))
            spans += x["spans"]
        bb = (t["bbox"][0], min(x["bbox"][1] for x in parts), parts[-1]["bbox"][2], max(x["bbox"][3] for x in parts))
        merged = dict(t, spans=spans, bbox=bb, _text=" ".join(x["_text"].strip() for x in parts), _math=False)
        for x in parts:
            used.add(id(x))
        out.append((id(t), merged))
    if not used:
        return segs
    repl = dict(out)
    return [repl.get(id(x), x) for x in segs if id(x) not in used or id(x) in repl]


def _ocr_junk_head(t: str) -> bool:
    """그림을 글자로 잘못 읽은 세 글자 이하 토막이 8개 이상 이어진 뒤 글이 나오는 줄인가
    ('Q 50) E 2 re) 2 4 a Ss rte 3 ra S WLE D system light …' - STG 0008-0010 9787쪽). 숫자 눈금·짧은 영어 낱말은 세지 않는다"""
    from engines.lang_engine import _en_known
    head = (t or "").split()[:8]
    if len(head) < 8 or any(len(w) > 3 for w in head):
        return False
    junk = [w for w in head if re.search(r"[A-Za-z]", w) and (
        re.search(r"[^A-Za-z]", w) or not _en_known(w) or (len(w) == 1 and w not in ("a", "A", "I")))]
    return len(junk) >= 4


def merge_justified_rows(lines: list) -> list:
    """양쪽 정렬로 낱말 사이가 넓게 벌어져 낱말마다 따로 저장된 줄을 한 줄로 되돌린다.
    (같은 높이에 낱말 4개 이상이 고른 간격으로 놓인 경우만 - 표의 열은 간격이 고르지 않다)"""
    out: list = []
    i = 0
    while i < len(lines):
        row = [lines[i]]
        j = i + 1
        while j < len(lines) and abs(lines[j]["bbox"][1] - lines[i]["bbox"][1]) < 1.0 \
                and lines[j]["bbox"][0] >= row[-1]["bbox"][2] - 0.5 and abs(lines[j]["dir"][0]) > 0.99:
            row.append(lines[j])
            j += 1
        need = 4
        if len(row) >= 4:
            # 맨 앞의 단계 번호/기호('7', '3.', 'a)')는 간격이 따로 넓다 → 번호는 그대로 두고 나머지를 합친다
            t0 = "".join(sp["text"] for sp in row[0]["spans"]).strip()
            if re.fullmatch(r"\(?\d{1,2}[.)]?|[a-z][.)]|[•●▪■–-]", t0):
                out.append(row[0])
                i += 1
                row = row[1:]
                need = 3
        if need == 4 and len(row) == 3 and j < len(lines):
            # 낱말 3개만 넓게 벌어진 줄: 바로 아래 줄이 같은 오른쪽 끝까지 꽉 찬 문장이면 양쪽 정렬 문단의 첫 줄
            nx = lines[j]
            nt = "".join(sp["text"] for sp in nx["spans"])
            if (abs(nx["bbox"][2] - row[-1]["bbox"][2]) < 2.0 and 0 < nx["bbox"][1] - row[0]["bbox"][1] < 2.0 * (
                    row[0]["bbox"][3] - row[0]["bbox"][1]) and len(re.findall(r"[A-Za-z]{2,}", nt)) >= 3):
                need = 3
        if need == 4 and len(row) == 3 and i > 0:
            # 낱말 3개만 넓게 벌어진 줄: 바로 위 줄과 오른쪽 끝이 같으면 양쪽 정렬 문단의 가운데 줄
            # ('bottom (20) and top' / '(21)   pinion   o-rings' - 0028 9쪽, '(21)' 이 따로 떨어져 그림 위로 겹치던 문제)
            pv = lines[i - 1]
            pt = "".join(sp["text"] for sp in pv["spans"])
            if (abs(pv["bbox"][2] - row[-1]["bbox"][2]) < 2.0 and abs(pv["bbox"][0] - row[0]["bbox"][0]) < 2.0
                    and 0 < row[0]["bbox"][1] - pv["bbox"][1] < 2.0 * (row[0]["bbox"][3] - row[0]["bbox"][1])
                    and len(re.findall(r"[A-Za-z]{2,}", pt)) >= 2):
                need = 3
        if len(row) >= need:
            size = max((sp["size"] for sp in row[0]["spans"]), default=10.0)
            gaps = [b["bbox"][0] - a["bbox"][2] for a, b in zip(row, row[1:])]
            toks = ["".join(sp["text"] for sp in ln["spans"]).strip() for ln in row]
            # 낱말 조각이 대부분이고, 나머지는 짧은 숫자/기호('Fig. 22 shows')일 때만 (표의 숫자 열은 제외)
            n_word = sum(1 for t in toks if re.search(r"[A-Za-z]{2,}", t))
            words_ok = n_word >= need - 1 and n_word >= (0.6 if len(toks) == 3 else 0.7) * len(toks) and all(
                re.search(r"[A-Za-z]{2,}", t) or re.fullmatch(r"[\d.,:;()%&/+=×x-]{1,6}", t) for t in toks)
            # 바로 위·아래 줄의 조각들이 이 줄 낱말들과 같은 x 에서 시작하면 괘선 없는 작은 표의 행
            # ('Price | Price | Weight | Pack' / '1 piece | group | 1 piece | unit' - 머리글과 값이 한 문구로 묶였다, STG 0008-0010 9688쪽)
            hgt = max(row[0]["bbox"][3] - row[0]["bbox"][1], 1.0)
            near_x0 = [ln["bbox"][0] for ln in lines if all(ln is not r_ for r_ in row)
                       and 0 < abs(ln["bbox"][1] - row[0]["bbox"][1]) < 2.0 * hgt]
            col_hits = sum(1 for ln in row[1:] if any(abs(ln["bbox"][0] - x) < 0.8 for x in near_x0))
            if words_ok and col_hits < 2 and min(gaps) > 0 and max(gaps) <= 1.8 * min(gaps) and max(gaps) < 2.5 * size:
                spans = []
                for k, ln in enumerate(row):
                    if k:
                        ref = ln["spans"][0]
                        spans.append(dict(ref, text=" ", bbox=(row[k - 1]["bbox"][2], ref["bbox"][1],
                                                               ln["bbox"][0], ref["bbox"][3])))
                    spans += ln["spans"]
                bb = (row[0]["bbox"][0], min(ln["bbox"][1] for ln in row), row[-1]["bbox"][2],
                      max(ln["bbox"][3] for ln in row))
                out.append(dict(row[0], spans=spans, bbox=bb, _justified=True))
                i = j
                continue
        out.append(lines[i])
        i += 1
    return out


def _icon_in_gap(icons: list, gx0: float, gx1: float, y0: float, y1: float, size: float) -> Optional[dict]:
    for ic in icons or []:
        if _inline_icon_in_gap(ic["r"], gx0, gx1, y0, y1, size) and not ic.get("has_text"):
            return ic
    return None


def _inline_icon_in_gap(r, gx0: float, gx1: float, y0: float, y1: float, size: float) -> bool:
    """간격(gx0~gx1)이 문장 중간 아이콘 자리인가: 아이콘이 간격 안에 있고, 앞뒤 빈칸이 좁으며(합쳐 글자 1.5개 이하),
    아이콘 가운데가 줄 높이 안에 있다. (단 사이 여백에 놓인 작은 도형은 해당 없음)"""
    if not (r.x0 >= gx0 - 1.0 and r.x1 <= gx1 + 1.0):
        return False
    if (gx1 - gx0) - r.width > 1.5 * size:
        return False
    cy = (r.y0 + r.y1) / 2
    return y0 - 0.2 * size <= cy <= y1 + 0.2 * size


def snap_icon_lead_spans(page, d: dict, icons: list) -> int:
    """앞 공백으로 자리를 비워 두고 그 자리에 도형(체크박스 □ 등)을 그린 줄: '        Repair Warranty'
    _fix_span 은 공백 폭을 0.2em 로 어림해(실제 Helvetica 는 0.28em) 번역문이 상자 안쪽에서 시작해 상자와 겹쳤다
    (0045_1 55쪽 FPZ RMA 양식 체크박스). 그런 줄만 실제 첫 글자 위치(rawdict)를 '_lead_x' 로 적어 둔다.
    도형 오른쪽 끝보다 앞이면 도형 끝 + 0.5pt 로 민다."""
    shapes = [ic["r"] for ic in icons or [] if not ic.get("has_text")]
    if not shapes:
        return 0
    cand = []
    for b in d.get("blocks", []):
        if b.get("type") != 0:
            continue
        for ln in b["lines"]:
            for sp in ln["spans"]:
                t = sp["text"]
                n = len(t) - len(t.lstrip("  "))
                if not n or not t.strip():
                    continue
                x0, y0, x1, y1 = sp["bbox"]
                sz = max(sp["size"], 1.0)
                est = x0 + n * 0.2 * sz
                hit = [r for r in shapes
                       if r.x0 < est + 0.5 * sz and r.x1 > x0 - 0.5 and r.x0 >= x0 - 2.0 * sz
                       and y0 - 0.3 * sz <= (r.y0 + r.y1) / 2 <= y1 + 0.3 * sz]
                if hit:
                    cand.append((sp, n, max(r.x1 for r in hit)))
    if not cand:
        return 0
    try:
        raw = page.get_text("rawdict", flags=TEXT_FLAGS)
    except Exception:  # noqa: BLE001
        return 0
    chars: dict = {}
    for b in raw.get("blocks", []):
        for ln in b.get("lines", []) if b.get("type") == 0 else []:
            for sp in ln["spans"]:
                chars[tuple(round(v, 1) for v in sp["bbox"])] = sp.get("chars", [])
    k = 0
    for sp, n, shape_x1 in cand:
        cs = chars.get(tuple(round(v, 1) for v in sp["bbox"]))
        if not cs or len(cs) != len(sp["text"]):
            continue
        gx = cs[n]["bbox"][0]
        if shape_x1 > gx - 0.5:
            gx = shape_x1 + 0.5
        x0, x1 = sp["bbox"][0], sp["bbox"][2]
        if x0 < gx < x1 - 0.5 * max(sp["size"], 1.0):
            sp["_lead_x"] = gx
            k += 1
    return k


def split_spans_at_icons(page, d: dict, icons: list) -> int:
    """한 글자 조각 안의 빈칸(공백 글자) 자리에 도형으로 그린 기호가 있으면 그 자리에서 조각을 나눈다.
    (0043 AVS 토크 표 주석 'Torque lbft at [Δ 도형]p 232 PSI': Δ 가 글자가 아니라 선으로 그려져 있다.
    나누지 않으면 Δ 는 제자리 장애물이 되어 번역문이 그 앞에서 줄을 바꾸고 'p 232 PSI에서의 Δ / 토크 lbft' 처럼
    엉뚱한 낱말 옆에 남았다. 나누면 split_line_segments 가 표시 기호 ⟦I⟧ 로 바꿔 번역문과 함께 옮긴다)"""
    vec = [ic for ic in icons if ic["vec"] and not ic.get("has_text")]
    if not vec:
        return 0
    blocks = [b for b in d.get("blocks", []) if b.get("type") == 0]
    cand = []
    for b in blocks:
        for ln in b["lines"]:
            for sp in ln["spans"]:
                if " " not in sp["text"].strip():
                    continue
                r = fitz.Rect(sp["bbox"])
                sz = max(sp["size"], 1.0)
                if any(ic["r"].x0 > r.x0 and ic["r"].x1 < r.x1 and ic["r"].width <= 1.5 * sz
                       and r.y0 - 0.2 * sz <= (ic["r"].y0 + ic["r"].y1) / 2 <= r.y1 + 0.2 * sz for ic in vec):
                    cand.append((ln, sp))
    if not cand:
        return 0
    try:
        raw = page.get_text("rawdict", flags=TEXT_FLAGS)
    except Exception:  # noqa: BLE001
        return 0
    chars: dict = {}
    for b in raw.get("blocks", []):
        for ln in b.get("lines", []) if b.get("type") == 0 else []:
            for sp in ln["spans"]:
                chars[tuple(round(v, 1) for v in sp["bbox"])] = sp.get("chars", [])
    n = 0
    for ln, sp in cand:
        t = sp["text"]
        cs = chars.get(tuple(round(v, 1) for v in sp["bbox"]))
        if not cs or len(cs) != len(t):
            continue
        sz = max(sp["size"], 1.0)
        cuts = []
        for m in re.finditer(r" +", t):
            a, e = m.start(), m.end()
            if a == 0 or e >= len(t):
                continue
            gx0, gx1 = cs[a - 1]["bbox"][2], cs[e]["bbox"][0]
            for ic in vec:
                r = ic["r"]
                if (r.x0 >= gx0 - 1.0 and r.x1 <= gx1 + 1.0 and r.width <= 1.5 * sz
                        and sp["bbox"][1] - 0.2 * sz <= (r.y0 + r.y1) / 2 <= sp["bbox"][3] + 0.2 * sz):
                    # 기호 바로 뒤에 글자가 붙어 있으면('Δp') 번역문에서도 띄우지 않는다
                    cuts.append((a, e, gx1 - r.x1 < 0.25 * sz))
                    break
        if not cuts:
            continue
        pieces, pos, tight = [], 0, False
        for a, e, tg in cuts + [(len(t), len(t), False)]:
            if a > pos:
                pc = dict(sp, text=t[pos:a], bbox=(cs[pos]["bbox"][0], sp["bbox"][1], cs[a - 1]["bbox"][2], sp["bbox"][3]),
                          origin=tuple(cs[pos]["origin"]))
                if tight:
                    pc["_icon_tight"] = True
                pieces.append(pc)
            pos, tight = e, tg
        i = ln["spans"].index(sp)
        ln["spans"][i:i + 1] = pieces
        n += len(cuts)
    return n


def join_icon_split_lines(d: dict, icons: list, vedges: Optional[list] = None, cells: Optional[list] = None) -> None:
    """한 줄이 문장 중간의 아이콘 때문에 두 줄(같은 블록 또는 다른 블록)로 갈라져 저장된 경우
    ('…five softkeys [아이콘] below the …') 오른쪽 조각을 왼쪽 줄 끝에 이어 붙인다
    → 한 문장으로 번역되고, 아이콘은 mark_inline_icons 의 장애물로 피해 간다.
    표의 세로 괘선을 사이에 두었거나 서로 다른 칸에 있는 조각은 잇지 않는다
    (행 이름 'Coefficient of' 와 옆 칸들의 'αw max.'(α 가 도형) 가 한 문장으로 이어져 칸 위에 겹쳐 쓰이던 문제)."""

    def cell_of(bb):
        cx, cy = (bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2
        for k, c in enumerate(cells or []):
            r = fitz.Rect(c[0])
            if r.x0 - 0.5 <= cx <= r.x1 + 0.5 and r.y0 - 0.5 <= cy <= r.y1 + 0.5:
                return k
        return None
    blocks = [b for b in d.get("blocks", []) if b.get("type") == 0 and b.get("lines")]
    pairs = [(b, ln) for b in blocks for ln in b["lines"] if ln.get("spans") and abs(ln["dir"][0]) >= 0.99]
    gone: set = set()
    for bb, lb in sorted(pairs, key=lambda t: t[1]["bbox"][0]):
        if id(lb) in gone:
            continue
        hb = lb["bbox"][3] - lb["bbox"][1]
        size = max(sp["size"] for sp in lb["spans"])
        lb_text = "".join(sp["text"] for sp in lb["spans"])
        # (아이콘 뒤가 마침표뿐인 줄 끝 '… click on [아이콘].' 도 문장 속 아이콘 - STG 0008-0010 WinCC 트렌드 설명)
        lb_punct = bool(re.fullmatch(r"\s*[.,;:)]{1,2}\s*", lb_text))
        if not re.search(r"[A-Za-z]{2,}", lb_text) and not lb_punct:
            continue
        hit = None
        for ba, la in pairs:
            if la is lb or id(la) in gone:
                continue
            if not re.search(r"[A-Za-z]{2,}", "".join(sp["text"] for sp in la["spans"])):
                continue  # 양쪽 모두 낱말이어야 문장 중간 아이콘 (그림 라벨 '1▷ FEMALE' 의 번호는 해당 없음)
            if re.search(r"[a-z]-$", "".join(sp["text"] for sp in la["spans"]).rstrip()):
                continue  # 줄끝 하이픈('<Year of man-'): 낱말이 다음 줄로 이어짐 → 오른쪽은 옆 칸 (Flender Ex 표시 표)
            if abs(la["bbox"][1] - lb["bbox"][1]) > 0.3 * hb or abs(la["bbox"][3] - lb["bbox"][3]) > 0.3 * hb:
                continue
            gx0, gx1 = la["bbox"][2], lb["bbox"][0]
            if not (0 < gx1 - gx0 < 6.0 * size):
                continue
            y0_, y1_ = lb["bbox"][1], lb["bbox"][3]
            if any(gx0 - 0.5 <= x <= gx1 + 0.5 and a <= y0_ + 1 and b >= y1_ - 1 for x, a, b in (vedges or [])):
                continue  # 사이에 세로 괘선 = 다른 칸
            if cells and cell_of(la["bbox"]) != cell_of(lb["bbox"]):
                continue
            # 조각 끝·앞의 빈칸 글자는 아이콘 자리와 겹친다 ('If the symbol ␣' 이 아이콘 왼쪽 1.7pt 를 덮음 →
            # 문장이 아이콘 자리에서 세 조각으로 갈려 서로 겹쳐 쓰였다 - STG 0008-0010 KTR 커플링 Ex 표시 문장)
            la_t = "".join(sp["text"] for sp in la["spans"])
            n_tr = len(la_t) - len(la_t.rstrip())
            n_ld = len(lb_text) - len(lb_text.lstrip())
            # (쉼표처럼 왼쪽 여백이 있는 글자는 글자 상자가 아이콘에 조금 걸친다: 0.2 글자 더 봐준다)
            ic = _icon_in_gap(icons, gx0 - 0.35 * size * n_tr - 0.2 * size, gx1 + 0.35 * size * n_ld + 0.2 * size,
                              lb["bbox"][1], lb["bbox"][3], size)
            if ic is not None and lb_punct and ic["r"].x1 < lb["bbox"][0] - 1.5 * size:
                ic = None  # 마침표가 아이콘에 붙어 있을 때만
            both = "".join(sp["text"] for sp in la["spans"] + lb["spans"])
            if ic is not None and len(re.findall(r"[A-Za-z]{2,}", both)) >= 3:
                hit = (ba, la, ic)
                break
        if hit is None:
            continue
        ba, la, ic = hit
        ref = lb["spans"][0]
        gap = dict(ref, text=" ", bbox=(la["bbox"][2], ref["bbox"][1], lb["bbox"][0], ref["bbox"][3]))
        if ic["vec"] or ic.get("xref"):  # 도형·그림 아이콘: 문장 안의 표시 기호로 → 번역문과 함께 옮겨 다시 그린다
            gap = dict(gap, text=f" ⟦I{ic['id']}⟧ ", _icon_id=ic["id"], _icon_rect=tuple(ic["r"]),
                       _icon_xref=ic.get("xref") or 0)
        la["spans"] = la["spans"] + [gap] + lb["spans"]
        la["bbox"] = (la["bbox"][0], min(la["bbox"][1], lb["bbox"][1]), lb["bbox"][2], max(la["bbox"][3], lb["bbox"][3]))
        ba["bbox"] = tuple(fitz.Rect(ba["bbox"]) | fitz.Rect(la["bbox"]))
        gone.add(id(lb))
    if gone:
        for b in blocks:
            b["lines"] = [ln for ln in b["lines"] if id(ln) not in gone]
        d["blocks"] = [b for b in d.get("blocks", []) if b.get("type") != 0 or b.get("lines")]


ICON_TOKEN_RE = re.compile(r"⟦I\d+⟧")
# 줄 끝 아이콘을 받는 말 ('Use [아이콘] or [아이콘]', 'press [아이콘]') - 도면 라벨·바닥글 끝의 도형과 구별
ICON_LEAD_WORDS = {"or", "and", "press", "use", "select", "the", "with", "then", "push", "hold", "tap", "touch",
                   "click", "via", "using", "key", "button", "symbol", "icon"}


def inline_icons(page) -> list[dict]:
    """글자 사이에 놓일 수 있는 작은 아이콘 후보 [{"r": Rect, "vec": 도형 아이콘인가, "id": 번호}].
    도형은 붙어 있는 조각(원+화살표 등)을 한 아이콘으로 묶는다. 크기 2~30pt, 낱말과 겹치지 않는 것만
    (글자 밑 배경 무늬·하이라이트 제외). 도형 아이콘은 번역문과 함께 옮길 수 있고, 그림 아이콘은 제자리 장애물."""
    vec, img = [], []
    try:
        for d in page.get_drawings():
            r = d["rect"]
            if 0.5 <= r.width <= 30 and 0.5 <= r.height <= 30:
                vec.append(fitz.Rect(r))
        infos = page.get_image_info(xrefs=True)
        # 작은 그림 아이콘(30pt 이하)과 문장 속 버튼 그림('HP CV TEST - ON and [✔ 버튼] .', 폭 80pt·높이 30pt 이하,
        # 가로세로 비 4 이하 - STG 0008-0010 WinCC 운전 설명서)
        img_info = [i for i in infos
                    if 2.0 <= i["bbox"][3] - i["bbox"][1] <= 30 and 2.0 <= i["bbox"][2] - i["bbox"][0]
                    and (i["bbox"][2] - i["bbox"][0] <= 30
                         or (i["bbox"][2] - i["bbox"][0] <= 80
                             and i["bbox"][2] - i["bbox"][0] <= 4 * (i["bbox"][3] - i["bbox"][1])))]
        img = [fitz.Rect(i["bbox"]) for i in img_info]
        big_imgs = [fitz.Rect(i["bbox"]) for i in infos if i not in img_info]
        if not vec and not img:
            return []
        words = [fitz.Rect(w[:4]) for w in page.get_text("words")]
    except Exception:  # noqa: BLE001
        return []
    # 붙어 있는 도형 조각 묶기 (0.8pt 안에 닿는 조각끼리 한 묶음, 묶음 상자가 커지며 닿게 된 조각도 포함)
    clusters = [fitz.Rect(b) for b in _cluster_boxes([tuple(r) for r in vec], 0.8)]
    wb = [tuple(w) for w in words]
    wgrid = _box_grid(wb)
    out = []
    xref_of = {}
    for i in (img_info if vec or img else []):
        xref_of.setdefault(tuple(round(v, 2) for v in fitz.Rect(i["bbox"])), i.get("xref") or 0)
    for kind, rects in ((True, clusters), (False, img)):
        for r in rects:
            if not (2.0 <= r.width <= (30 if kind else 80) and 2.0 <= r.height <= 30):
                continue
            ra = max(r.get_area(), 1e-6)
            hit = False
            for j in _grid_near(wgrid, tuple(r)):
                w = wb[j]
                ix = min(r.x1, w[2]) - max(r.x0, w[0])
                iy = min(r.y1, w[3]) - max(r.y0, w[1])
                if ix > 0 and iy > 0 and ix * iy > 0.15 * ra:
                    hit = True
                    break
            if hit:
                continue
            ic = {"r": r, "vec": kind, "id": len(out) + 1}
            if not kind:
                # 그림 아이콘도 번역문과 함께 옮길 수 있게 그림 번호를 기억한다 (다른 그림과 겹치지 않을 때만:
                # 원래 자리를 지울 때 겹친 큰 그림까지 지워지면 안 된다)
                xr = xref_of.get(tuple(round(v, 2) for v in r), 0)
                if xr and not any((r & b).get_area() > 0.5 for b in big_imgs) and \
                        sum(1 for o in img if (r & o).get_area() > 0.5) == 1:
                    ic["xref"] = xr
            out.append(ic)
    return out


_GRID = 32.0


def _box_grid(boxes: list) -> dict:
    """상자 목록 → {(칸x, 칸y): [번호]} (32pt 칸). 가까운 상자만 빨리 찾기 위함."""
    g: dict = {}
    for i, b in enumerate(boxes):
        for gx in range(int(b[0] // _GRID), int(b[2] // _GRID) + 1):
            for gy in range(int(b[1] // _GRID), int(b[3] // _GRID) + 1):
                g.setdefault((gx, gy), []).append(i)
    return g


def _grid_near(g: dict, b, pad: float = 0.0) -> set:
    out: set = set()
    for gx in range(int((b[0] - pad) // _GRID), int((b[2] + pad) // _GRID) + 1):
        for gy in range(int((b[1] - pad) // _GRID), int((b[3] + pad) // _GRID) + 1):
            out.update(g.get((gx, gy), ()))
    return out


def _cluster_boxes(boxes: list, pad: float) -> list:
    """pad 안으로 닿는 상자끼리 합친 묶음 상자들. 합친 상자가 다른 상자에 닿으면 다시 합친다 (더 안 바뀔 때까지).
    (도형 조각이 수천 개인 쪽에서 예전 방식은 쪽마다 10~20초 걸렸다 - FHS 0057 p.3917~3918)"""
    cur = list(boxes)
    while True:
        n = len(cur)
        parent = list(range(n))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        g = _box_grid(cur)
        for i, a in enumerate(cur):
            for j in _grid_near(g, a, pad):
                if j <= i:
                    continue
                b = cur[j]
                if a[0] - pad < b[2] and b[0] < a[2] + pad and a[1] - pad < b[3] and b[1] < a[3] + pad:
                    ri, rj = find(i), find(j)
                    if ri != rj:
                        parent[rj] = ri
        groups: dict = {}
        for i, a in enumerate(cur):
            r = find(i)
            x = groups.get(r)
            groups[r] = a if x is None else (min(x[0], a[0]), min(x[1], a[1]), max(x[2], a[2]), max(x[3], a[3]))
        nxt = list(groups.values())
        if len(nxt) == n:
            return nxt
        cur = nxt


def inline_icon_rects(page) -> list:
    return [ic["r"] for ic in inline_icons(page)]


def mark_inline_icons(page, units: list[Unit]) -> None:
    """문단 안(문단 상자 안쪽)에 놓인 작은 아이콘(키 모양 도형, 작은 그림)을 그 문단의 장애물로 등록한다.
    번역문은 줄바꿈할 때 아이콘 앞에서 줄을 바꾼다 → 'press the setting tool [아이콘] and [아이콘] keys' 에서
    한글이 아이콘 위로 지나가지 않는다."""
    cand = [u for u in units if u.cell is None and not u.rotated and u.align == "left" and u.size and not u.ocr]
    if not cand:
        return
    rects = inline_icon_rects(page)
    if not rects:
        return
    for u in cand:
        R = u.rect
        moving = list(u.icon_map.values())
        # 문단 상자와 세로로 절반 이상 겹치고 가로로는 상자 안에 있는 아이콘 (줄보다 조금 튀어나와도 포함)
        obs = [r for r in rects if r.width <= 6 * u.size and r.height <= 2.5 * u.size and r.height >= 0.4 * u.size
               and r.x0 >= R.x0 + 0.5 and r.x1 <= R.x1 - 0.5
               and min(r.y1, R.y1) - max(r.y0, R.y0) >= 0.5 * r.height
               and not any(abs(r.x0 - m.x0) < 0.6 and abs(r.y0 - m.y0) < 0.6 for m in moving)]
        if obs:
            u.obstacles = obs


def mark_blocked_first_lines(page, units: list[Unit]) -> None:
    """문단 첫 줄 오른쪽이 다른 글/그림(문장 중간의 아이콘, 메뉴 경로)으로 막혀 짧게 끝난 경우,
    번역문 첫 줄도 그 길이까지만 쓰게 한다 (first_w). 안 그러면 첫 줄이 아이콘·옆 글 위로 넘어간다."""
    cand = [u for u in units if len(u.lines) >= 2 and u.cell is None and not u.rotated and u.align == "left"]
    if not cand:
        return
    try:
        imgs = [fitz.Rect(i["bbox"]) for i in page.get_image_info()]
    except Exception:  # noqa: BLE001
        imgs = []
    for u in cand:
        x0, y0, x1, y1 = u.lines[0][:4]
        right = max(ln[2] for ln in u.lines[1:])
        if x1 > right - 2.0 * u.size:
            continue
        row = fitz.Rect(x1 + 0.5, y0 + 0.2 * (y1 - y0), right, y1 - 0.2 * (y1 - y0))
        blocked = any(o is not u and o.page == u.page and fitz.Rect(o.rect).intersects(row) for o in units) \
            or any(r.intersects(row) for r in imgs)
        if blocked:
            u.first_w = x1 - x0 + 0.3 * u.size


def mark_centered_lines(units: list[Unit], vedges: list, page_rect) -> None:
    """한 줄짜리 글(표지 제목, 그림 제목, 상자 안 표제)이 틀(좌우 세로선) 또는 페이지의 가운데에 놓여 있으면
    가운데 정렬로 표시한다 → 번역문이 원문보다 짧아도 왼쪽으로 치우치지 않고 가운데에 놓인다.
    왼쪽 정렬된 본문과 구분: 같은 왼쪽 시작점을 쓰는 다른 글이 있거나, 같은 높이에 다른 글이 있으면(표의 행) 제외.
    틀이 없으면 쪽 가운데뿐 아니라 본문 단(여러 줄 양쪽 맞춤 문단의 왼쪽~오른쪽 끝) 가운데도 본다: 왼쪽 여백이 더 넓은
    쪽의 강조 문장('The result is a clean stream of air.')은 쪽 가운데가 아니라 본문 단 가운데에 있다
    (STG 0008-0010 Franke 오일 미스트 분리기 11쪽 - 번역문이 왼쪽으로 치우쳐 '조잡해 보인다')."""
    body = [o for o in units if o.cell is None and not o.rotated and len(o.lines or []) >= 3
            and o.rect.width >= 0.6 * page_rect.width]
    col = None
    if body:
        cl = median([o.rect.x0 for o in body])
        cr = median([o.rect.x1 for o in body])
        if sum(1 for o in body if abs(o.rect.x0 - cl) <= 1.5 and abs(o.rect.x1 - cr) <= 3.0) >= 1:
            col = (cl, cr)
    for u in units:
        if (u.cell is not None or u.align != "left" or len(u.lines) != 1 or u.bullet or u.rotated or u.symbol
                or not u.size or LEADER_RE.match(u.text)):
            continue
        raw = "".join(sp["text"] for sg in u.segs for sp in sg["spans"]).strip()
        if re.search(r"\s{3,}", raw):
            continue  # 공백으로 양쪽 끝에 벌려 놓은 줄(머리글/바닥글)은 가운데 정렬이 아니다
        cy = (u.rect.y0 + u.rect.y1) / 2
        lefts = [x for x, y0, y1 in vedges if y0 < cy < y1 and x <= u.rect.x0 + 0.5]
        rights = [x for x, y0, y1 in vedges if y0 < cy < y1 and x >= u.rect.x1 - 0.5]
        if not lefts and not rights:
            spans_ = [(page_rect.x0, page_rect.x1)] + ([col] if col and col[0] < u.rect.x0 and u.rect.x1 < col[1] else [])
        elif lefts and rights:
            spans_ = [(max(lefts), min(rights))]
        else:
            continue
        ok_ = False
        for left, right in spans_:
            lm, rm = u.rect.x0 - left, right - u.rect.x1
            if lm >= 3 and rm >= 3 and abs(lm - rm) <= max(2.0, 0.015 * (right - left), 0.45 * u.size):
                ok_ = True
                break
        if not ok_:
            continue
        # 같은 왼쪽 시작점을 쓰는 글이 여럿이거나 바로 위아래에 있으면 왼쪽 정렬된 본문/목록
        shared = [o for o in units if o is not u and abs(o.rect.x0 - u.rect.x0) <= 2.0]
        near = 2.5 * u.size
        if len(shared) >= 2 or any(abs(o.rect.y0 - u.rect.y1) < near or abs(u.rect.y0 - o.rect.y1) < near
                                   for o in shared):
            continue
        if any(o is not u and o.rect.y1 > u.rect.y0 + 1 and o.rect.y0 < u.rect.y1 - 1 for o in units):
            continue  # 같은 높이에 다른 글 = 표의 행
        u.align = "center"


def _on_own_line(wr, own: list) -> bool:
    """낱말이 이 문구의 어느 줄에 속하는가 (세로로 절반 이상 겹침)"""
    return any(min(wr.y1, o.y1) - max(wr.y0, o.y0) >= 0.5 * min(wr.height, o.height) for o in own if wr.height > 0)


def _spare_rows(r, lr, own: list, page_words: list) -> tuple[float, float]:
    """지우기 상자 r 에 걸친 위·아래 행의 다른 글자(분수의 분모 '63,000', 머리글 아래 문서번호, 촘촘한 줄의 이웃 줄)를
    피하는 세로 한계 (top, bot). 같은 행의 글자는 좌우로 피하므로 여기서 보지 않고, 이 문구의 다른 줄 글자는
    어차피 지우므로 제외. 상자가 원래 높이의 45% 미만으로 줄어들면 그 글자는 피하지 않는다 (원문이 남는 편이 더 위험)."""
    top, bot = -1e9, 1e9
    h0 = r.height
    for wr in page_words:
        if not wr.intersects(r) or wr.height <= 0:
            continue
        if min(wr.y1, lr.y1) - max(wr.y0, lr.y0) >= 0.5 * min(wr.height, lr.height):
            continue  # 같은 행의 글자
        if any(min(wr.y1, o.y1) - max(wr.y0, o.y0) >= 0.5 * min(wr.height, o.height)
               and min(wr.x1, o.x1) - max(wr.x0, o.x0) > 0.5 * wr.width for o in own):
            continue  # 이 문구의 다른 줄 글자
        if (wr.y0 + wr.y1) / 2 > (r.y0 + r.y1) / 2:
            nb = min(bot, wr.y0 + 0.5)
            if nb - max(r.y0, top) >= 0.45 * h0:
                bot = nb
        else:
            nt = max(top, wr.y1 - 0.5)
            if min(r.y1, bot) - nt >= 0.45 * h0:
                top = nt
    return top, bot


def mark_right_aligned_lines(units: list[Unit], page_rect) -> None:
    """오른쪽에 붙여 쓴 머리글('Quick Start Guide' 위 / 'D103556X012' 아래처럼 오른쪽 끝이 같은 두 줄)의 한 줄짜리 글은
    오른쪽 정렬로 표시한다 → 번역문이 짧아져도 오른쪽 끝이 원본처럼 맞는다 (왼쪽에서 시작하면 머리글이 가운데로 떠 보임).
    페이지 오른쪽 절반에서 시작하고, 바로 위/아래 줄과 오른쪽 끝은 같고 왼쪽 시작은 다를 때만."""
    W = page_rect.width
    for u in units:
        if (u.cell is not None or u.align != "left" or len(u.lines) != 1 or u.bullet or u.rotated or u.symbol
                or not u.size or u.rect.x0 < page_rect.x0 + 0.45 * W):
            continue
        if any(o is not u and abs(o.rect.x0 - u.rect.x0) <= 2.0 for o in units):
            continue  # 같은 왼쪽 시작점의 글이 있으면 왼쪽 정렬된 목록/표
        if any(o is not u and o.rect.y1 > u.rect.y0 + 1 and o.rect.y0 < u.rect.y1 - 1 and o.rect.x0 >= u.rect.x1 - 1
               for o in units):
            continue  # 같은 높이 오른쪽에 다른 글이 있다 (표의 행)
        near = 2.5 * u.size
        if any(o is not u and abs(o.rect.x1 - u.rect.x1) <= 1.5 and abs(o.rect.x0 - u.rect.x0) > 3.0
               and (0 <= o.rect.y0 - u.rect.y1 < near or 0 <= u.rect.y0 - o.rect.y1 < near
                    or (o.rect.y0 > u.rect.y0 and o.rect.y0 - u.rect.y0 < near))
               for o in units):
            u.align = "right"


def _seg_style(sg: dict) -> tuple:
    w = Counter()
    for sp in sg["spans"]:
        n = len(sp["text"].strip())
        if n:
            w[(round(sp["size"], 1), sp["origin"][1])] += n
    (size, oy), _ = w.most_common(1)[0]
    return size, oy


def annotate_segments(blocks: list, cells: list, vedges: list, thin: list) -> set:
    """줄 조각마다 이어 붙이기 판단에 쓸 값을 계산한다.
    _size/_oy(대표 글자 크기·기준선), _fw(첫 단어 폭), _pitch(그 문단의 줄 간격),
    _left/_limit(그 줄이 쓸 수 있는 폭), _ul/_uls(밑줄), _cell(표 셀 번호).
    반환: 밑줄로 쓰인 가로선 (y, x0, x1) 모음 → 표의 행 경계선 판단에서 뺀다."""
    allsegs = [sl for bl in blocks for sl in bl[0]]
    for sg in allsegs:
        sg["_size"], sg["_oy"] = _seg_style(sg)
        raw = "".join(sp["text"] for sp in sg["spans"]).strip()
        first = raw.split(" ", 1)[0] if raw else ""
        width = sg["bbox"][2] - sg["bbox"][0]
        sg["_fw"] = width * len(first) / max(len(raw), 1)
        bb = sg["bbox"]
        cx, cy = (bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2
        hit, best = None, None
        for i, (c, *_meta) in enumerate(cells):
            if c.x0 <= cx <= c.x1 and c.y0 <= cy <= c.y1:
                area = abs(c)
                if best is None or area < best:
                    hit, best = i, area
        sg["_cell"] = hit
    # 줄 간격: 블록 안 최소값과 페이지에서 가장 흔한 값 중 작은 쪽
    page_pitch: dict[int, Counter] = {}
    block_pitch: list[Optional[float]] = []
    # 블록 안을 빈 줄 간격으로 나눈 묶음(run)마다, 문장이 분명히 이어지는 줄 사이의 간격 (아래 _pitch 보정용)
    seg_cont: dict[int, float] = {}
    for seg_lines, _tab in blocks:
        vals = []
        run: list = [seg_lines[0]] if seg_lines else []
        cvals: list[float] = []

        def _close_run():
            if cvals and len(run) >= 2:
                for q in run:
                    seg_cont[id(q)] = min(cvals)
        for a, b in zip(seg_lines, seg_lines[1:]):
            pitch = b["_oy"] - a["_oy"]
            if abs(a["bbox"][0] - b["bbox"][0]) < 1.0 and abs(a["_size"] - b["_size"]) < 0.6 \
                    and 0.9 * a["_size"] <= pitch <= 2.0 * a["_size"]:
                vals.append(pitch)
                page_pitch.setdefault(round(a["_size"]), Counter())[round(pitch * 2) / 2] += 1
            if 0.9 * a["_size"] <= pitch <= 1.6 * a["_size"] and abs(a["_size"] - b["_size"]) < 0.6:
                ta = "".join(sp["text"] for sp in a["spans"]).strip()
                tb = "".join(sp["text"] for sp in b["spans"]).strip()
                if (abs(a["bbox"][0] - b["bbox"][0]) < 1.0 and ta and not TERMINAL_RE.search(ta)
                        and len(re.findall(r"[A-Za-z]{2,}", ta)) >= 3
                        and (re.match(r"[a-z]{2,}", tb) or WORD_CONNECTOR_END_RE.search(ta))):
                    cvals.append(pitch)
                run.append(b)
            else:
                _close_run()
                run, cvals = [b], []
        _close_run()
        block_pitch.append(min(vals) if len(vals) >= 2 else None)
    mode = {k: min(p for p, n in c.items() if n == max(c.values())) for k, c in page_pitch.items()}
    # 줄 간격이 넓은 문서(2줄 간격, 줄마다 따로 저장): 바로 아래 줄이 문장을 분명히 잇는 경우
    # ('… specification in' / 'plant construction.', 'Air leak at suction side of' / 'pump')의 줄 간격이
    # 쪽 안에서 3번 이상 같으면 그 간격을 이 글자 크기의 '보통 줄 간격'으로 본다 (_wpitch)
    wide_cnt: dict[int, Counter] = {}
    by_x = sorted(allsegs, key=lambda q: (round(q["bbox"][0]), q["_oy"]))
    for a in allsegs:
        ta = "".join(sp["text"] for sp in a["spans"]).strip()
        if not ta or TERMINAL_RE.search(ta) or len(re.findall(r"[A-Za-z]{2,}", ta)) < 2:
            continue
        below = [b for b in by_x if b is not a and -1.0 < b["bbox"][0] - a["bbox"][0] < 3.0 * max(a["_size"], 1.0)
                 and abs(b["_size"] - a["_size"]) < 0.6 and 0 < b["_oy"] - a["_oy"] <= 2.6 * max(a["_size"], 1.0)]
        if not below:
            continue
        b = min(below, key=lambda q: q["_oy"])
        tb = "".join(sp["text"] for sp in b["spans"]).strip()
        if not (re.match(r"[a-z]", tb) or WORD_CONNECTOR_END_RE.search(ta)):
            continue
        pitch = b["_oy"] - a["_oy"]
        if pitch > 2.0 * a["_size"] * 0.75:
            wide_cnt.setdefault(round(a["_size"]), Counter())[round(pitch)] += 1
    wide = {}
    for k, c in wide_cnt.items():
        pv, n = max(c.items(), key=lambda kv: kv[1])
        n += c.get(pv - 1, 0) + c.get(pv + 1, 0)
        if n >= 3:
            wide[k] = float(pv)
    if wide:
        for sg in allsegs:
            w = wide.get(round(sg["_size"]))
            if w:
                sg["_wpitch"] = w
    used_rules = set()
    free = [sg for sg in allsegs if sg["_cell"] is None]
    cell_segs: dict[int, list] = {}
    for sg in allsegs:
        if sg["_cell"] is not None:
            cell_segs.setdefault(sg["_cell"], []).append(sg)
    for (seg_lines, _tab), bp in zip(blocks, block_pitch):
        bmax = max((sg["bbox"][2] for sg in seg_lines), default=0.0)
        for sg in seg_lines:
            size = max(sg["_size"], 1.0)
            cands = [v for v in (bp, mode.get(round(sg["_size"]))) if v]
            sg["_pitch"] = min(cands) if cands else 1.35 * size
            bc = seg_cont.get(id(sg))
            if bc and bc > sg["_pitch"]:
                # 같은 묶음(빈 줄 사이) 안에서 문장이 분명히 이어지는 줄('… taking into account the' / 'regulations …')의
                # 간격이 쪽에서 가장 흔한 간격(경고 상자 안의 좁은 줄 간격)보다 넓으면 그 간격이 이 묶음의 줄 간격이다.
                # (STG 0008-0010 1748쪽: 'Definition of … VBG' / '4 (accident …)' 가 끊겨 앞 줄만 독일어로 판정돼 원문 유지,
                #  'EN' / '60204-1.' 도 따로 번역)
                sg["_pitch"] = bc
            bb = sg["bbox"]
            if sg["_cell"] is not None:
                c = cells[sg["_cell"]][0]
                # 표 인식이 빈 옆 칸까지 한 칸으로 잡아도(오른쪽 '조건' 칸이 빈 행) 칸 안의 세로 괘선까지만 쓸 수 있다
                # (안 그러면 꽉 찬 줄도 덜 찬 줄로 보여 한 문장이 줄마다 따로 번역된다 - STG 0008-0009 인터록 표)
                lx_, rx_ = _vrule_bounds([sg], vedges, c)
                sg["_left"], sg["_limit"] = lx_ + 2.0, rx_ - 2.0
                # 셀 안에 세로선 없이 열이 더 있으면(여러 줄이 같은 위치에서 시작하는 오른쪽 글) 그 열 앞까지만
                gap = max(6.0, 0.8 * size)
                mates = cell_segs.get(sg["_cell"], [])
                if len(cells[sg["_cell"]]) > 4 and cells[sg["_cell"]][4] >= 2 and mates:
                    # 가로선 없이 여러 행을 합친 칸(괘선 없는 표): 표 인식이 칸 오른쪽 끝을 표 끝까지 넓게 잡기도 한다
                    # (STG 0008-0009 고장 조치표 REMEDY 칸 351–599pt, 글은 ~530pt 까지) → 덜 찬 줄로 보여
                    # 'Otherwise contact the' / 'manufacturer.' 가 다른 문구로 나뉘어 따로 번역됐다.
                    # 오른쪽에 세로 괘선이 없으면 그 칸 글이 실제로 닿는 오른쪽 끝을 칸 폭으로 본다
                    cy_ = (bb[1] + bb[3]) / 2
                    ruled_r = any(abs(x - c.x1) <= 4.0 and y0 < cy_ < y1 for x, y0, y1 in vedges)
                    if not ruled_r:
                        sg["_limit"] = min(sg["_limit"], max(max(o["bbox"][2] for o in mates), bb[2]))
                starts = [o["bbox"][0] for o in mates if o is not sg and o["bbox"][0] > bb[2] + gap]
                nxt = [x for x in starts if sum(1 for y in starts if abs(x - y) < 2.0) >= 2
                       or any(o["bbox"][0] == x and abs(o["_oy"] - sg["_oy"]) < 0.35 * size for o in mates)]
                if nxt:
                    sg["_left"], sg["_limit"] = bb[0], max(min(nxt) - 3.0, bb[2])
                    sg["_subcol"] = sg["_rowmate"] = True
                elif any(o is not sg and o["bbox"][2] < bb[0] - gap for o in mates):
                    sg["_left"] = bb[0]
                    sg["_subcol"] = sg["_rowmate"] = True
            else:
                measure = bmax
                if len(seg_lines) < 3:  # 줄 수가 적은 블록: 같은 시작점의 다른 문단 폭을 참고
                    measure = max([measure] + [o["bbox"][2] for o in free
                                               if abs(o["bbox"][0] - bb[0]) <= size])
                cy = (bb[1] + bb[3]) / 2
                for o in free:  # 같은 줄 오른쪽의 다른 글 / 세로 괘선까지만
                    ob = o["bbox"]
                    if o is sg or not (ob[1] < cy < ob[3]):
                        continue
                    if ob[0] >= bb[2] - 1.0:
                        measure = min(measure, ob[0] - 3.0)
                    code_r = ob[0] >= bb[2] - 1.0 and bool(_DOC_NO_RE.fullmatch(o["_text"].strip()))
                    if ob[0] >= bb[2] + 6.0 or ob[2] <= bb[0] - 6.0 or code_r:
                        sg["_rowmate"] = True  # 같은 줄에 떨어져 있는 다른 글 = 표/다단의 한 행
                    if code_r:
                        sg["_rowcode"] = True  # 같은 줄 오른쪽 열에 문서 번호 ('Valve list | VP-…0031')
                for x, y0, y1 in vedges:
                    if x >= bb[2] - 0.5 and y0 < cy < y1:
                        measure = min(measure, x - 2.0)
                sg["_left"], sg["_limit"] = bb[0], max(measure, bb[2])
            # 밑줄: 기준선 바로 아래, 글자 폭 안에 있는 가는 가로선 (표 괘선은 글자보다 길어서 제외)
            uls = []
            for r, color in thin:
                yc = (r.y0 + r.y1) / 2
                if not (sg["_oy"] + 0.03 * size <= yc <= sg["_oy"] + 0.32 * size):
                    continue
                if r.x0 < bb[0] - 1.5 or r.x1 > bb[2] + 1.5 or r.width < 4.0:
                    continue
                if any((abs(x - r.x0) < 1.5 or abs(x - r.x1) < 1.5) and y0 - 1 <= yc <= y1 + 1 and y1 - y0 > 3
                       for x, y0, y1 in vedges):
                    continue  # 세로선과 만나는 선 = 표/박스 테두리
                uls.append({"rect": fitz.Rect(r), "x0": bb[0], "x1": bb[2], "oy": sg["_oy"], "size": size,
                            "color": color})
            if uls:
                sg["_uls"] = uls
                sg["_ul"] = sum(u["rect"].width for u in uls) / max(bb[2] - bb[0], 1.0)
                for u in uls:
                    used_rules.add((round(u["rect"].y0, 1), round(u["rect"].x0, 1), round(u["rect"].x1, 1)))
                    used_rules.add((round(u["rect"].y1, 1), round(u["rect"].x0, 1), round(u["rect"].x1, 1)))
            else:
                sg["_ul"] = 0.0
    return used_rules


_CALLOUT_TXT_RE = re.compile(r"^(?:[1-9]|1\d|20|[A-Z])$")


def _box_border_visible(page, fr) -> bool:
    """네모 테두리(선 4개)가 실제로 보이는가: 쪽을 그려 네 변 자리에 잉크가 있는 변이 3개 이상.
    흰 가림판 뒤에 숨겨 둔 그림 선이 번호를 둘러싼 것처럼 잡히는 경우를 거른다 (STG 0008-0010 OIC 매뉴얼 250쪽:
    분해도 가림판 뒤 선 때문에 문장 속 굵은 부품 번호 '12' '14' '15' 를 네모 번호로 보고 '테두리 지우기'를 하면서
    그림 묶음이 다시 쓰여 숨긴 분해도가 드러나고 그림 번호가 까만 덩어리가 됐다)"""
    try:
        z = 4.0
        pix = page.get_pixmap(matrix=fitz.Matrix(z, z), clip=fitz.Rect(fr) + (-1, -1, 1, 1),
                              colorspace=fitz.csGRAY, alpha=False, annots=False)
    except Exception:  # noqa: BLE001
        return True
    w, h, buf = pix.width, pix.height, pix.samples
    if w < 4 or h < 4:
        return True

    def dark(x, y):
        return 0 <= x < w and 0 <= y < h and buf[y * w + x] < 140

    bx0, by0 = int(round(1 * z)), int(round(1 * z))
    bx1, by1 = w - 1 - int(round(1 * z)), h - 1 - int(round(1 * z))
    band = int(round(0.8 * z))

    def cover(horizontal: bool, at: int) -> float:
        rng = range(bx0 + band, bx1 - band + 1) if horizontal else range(by0 + band, by1 - band + 1)
        if len(rng) <= 0:
            return 0.0
        hit = 0
        for i in rng:
            if any(dark(i, at + k) if horizontal else dark(at + k, i) for k in range(-band, band + 1)):
                hit += 1
        return hit / len(rng)

    edges = [cover(True, by0), cover(True, by1), cover(False, bx0), cover(False, bx1)]
    return sum(1 for e in edges if e >= 0.6) >= 3


def convert_inline_callouts(page, d: dict) -> None:
    """문장 속 네모 테두리 번호('Remove caps [1] from the compensators [2].')를 ①②로 바꾼다.
    테두리는 글자가 아니라 선 4개로 그려져 있어, 번역하면 번호만 옮겨지고 빈 테두리가 영어 자리에 남아
    한글 위에 겹친다 → 번호는 동그라미 숫자로 번역문에 넣고, 테두리 자리는 번역 그릴 때 지운다(callouts).
    줄 맨 앞의 번호(그림 범례·단계 번호)는 그대로 둔다."""
    try:
        paths = [fitz.Rect(x["rect"]) for x in page.get_drawings()
                 if x.get("fill") is None and x.get("color") is not None and x["rect"].width <= 14 and x["rect"].height <= 14
                 and 1 <= len(x.get("items", [])) <= 6]
    except Exception:  # noqa: BLE001
        return
    if len(paths) < 3:
        return
    for b in d.get("blocks", []):
        for ln in b.get("lines", []):
            spans = ln.get("spans", [])
            seen_text = False
            for sp in spans:
                t = sp["text"].strip()
                if not t:
                    continue
                if seen_text and _CALLOUT_TXT_RE.match(t):
                    r = fitz.Rect(sp["bbox"])
                    zone = r + (-4, -3, 4, 3)
                    near = [q for q in paths if zone.contains(q)]
                    if len(near) >= 3:
                        fr = fitz.Rect(near[0])
                        for q in near[1:]:
                            fr |= q
                        if (fr.width <= 15 and fr.height <= 15 and fr.x0 <= r.x0 + 0.5 and fr.x1 >= r.x1 - 0.5
                                and fr.y0 <= (r.y0 + r.y1) / 2 <= fr.y1 and _box_border_visible(page, fr)):
                            sp["text"] = sp["text"].replace(t, chr(0x2460 + int(t) - 1) if t.isdigit()
                                                            else chr(0x24B6 + ord(t) - 65))
                            sp["_callout"] = (fr.x0, fr.y0, fr.x1, fr.y1)
                if re.search(r"[A-Za-z]{2,}", t):
                    seen_text = True


def split_heading_number_spans(page, d: dict) -> None:
    """'4   Design and Function' 처럼 장 번호와 제목이 넓은 간격(탭)으로 떨어져 있는데 한 조각(span)으로 저장된 줄:
    글자 위치를 보고 번호와 제목을 두 조각으로 나눈다 (→ 번호는 번호 칸에 두고 제목만 번역)."""
    for b in d.get("blocks", []):
        for ln in b.get("lines", []):
            spans = ln.get("spans", [])
            if not spans:
                continue
            sp = spans[0]
            m = re.match(r"^(\d{1,2})(\s+)([A-Z][a-z])", sp["text"])
            if not m or sp["size"] < 11:
                continue
            try:
                raw = page.get_text("rawdict", clip=fitz.Rect(sp["bbox"]) + (-1, -1, 1, 1))
            except Exception:  # noqa: BLE001
                continue
            chars = [c for rb in raw.get("blocks", []) for rl in rb.get("lines", []) for rs in rl.get("spans", [])
                     for c in rs.get("chars", [])]
            num_end = title_x = None
            for i, c in enumerate(chars):
                if c["c"] == m.group(1)[-1] and num_end is None:
                    num_end = c["bbox"][2]
                elif num_end is not None and c["c"] == m.group(3)[0]:
                    title_x = c["bbox"][0]
                    break
            if num_end is None or title_x is None or title_x - num_end < 0.9 * sp["size"]:
                continue
            x0, y0, x1, y1 = sp["bbox"]
            a = dict(sp, text=m.group(1), bbox=(x0, y0, num_end, y1))
            b2 = dict(sp, text=sp["text"][m.end(2):], bbox=(title_x, y0, x1, y1),
                      origin=(title_x, sp["origin"][1]))
            ln["spans"] = [a, b2] + spans[1:]


def split_spans_at_walls(page, d: dict, vedges: list, cells: Optional[list] = None) -> int:
    """한 글자 조각이 세로 괘선을 넘어 두 칸에 걸친 경우('Revision date: Revised Information:' 이 한 조각인데
    170pt 세로 괘선이 'date:' 와 'Revised' 사이를 지남): 괘선 자리에서 조각을 나눈다. 안 나누면 두 칸 글이
    한 문구로 번역되어 번역문이 괘선 위로 겹쳐 찍혔다 (0357 보일러 정비 매뉴얼 3쪽 개정 이력 표 머리글).
    괘선이 글자 사이 빈칸(공백)을 지날 때만 나눈다. 반환: 나눈 수."""
    if not vedges or not cells:
        return 0
    crects = [fitz.Rect(c[0]) for c in cells]
    n = 0
    for b in d.get("blocks", []):
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", []):
            if abs(ln.get("dir", (1, 0))[0]) < 0.99:
                continue
            new_spans = []
            for sp in ln.get("spans", []):
                x0, y0, x1, y1 = sp["bbox"]
                t = sp["text"]
                pad = max(1.0, 0.3 * (y1 - y0))
                # (표 칸 경계인 세로 괘선만: 그림의 짧은 세로 획은 괘선이 아니다 - STG 0008-0010 OIC 매뉴얼 505쪽
                #  'Place the idle screws left and right of the main screw' 가 그림 선 때문에 'of' 앞뒤로 갈려
                #  세 조각이 겹쳐 쓰였다)
                cy_ = (y0 + y1) / 2
                walls = [x for x, a, bb in vedges if x0 + 2.0 < x < x1 - 2.0 and a <= y0 + pad and bb >= y1 - pad
                         and any(c.y0 - 1 <= cy_ <= c.y1 + 1 and (abs(c.x0 - x) <= 1.5 or abs(c.x1 - x) <= 1.5)
                                 for c in crects)]
                if not walls or " " not in t.strip():
                    new_spans.append(sp)
                    continue
                try:
                    raw = page.get_text("rawdict", clip=fitz.Rect(sp["bbox"]) + (-0.5, -0.5, 0.5, 0.5))
                    chars = [c for bb2 in raw.get("blocks", []) for l2 in bb2.get("lines", []) for s2 in l2.get("spans", [])
                             if abs(s2["size"] - sp["size"]) < 0.05 for c in s2.get("chars", [])]
                except Exception:  # noqa: BLE001
                    chars = []
                if "".join(c["c"] for c in chars).startswith(t):
                    chars = chars[:len(t)]
                if "".join(c["c"] for c in chars) != t:
                    new_spans.append(sp)
                    continue
                cuts = []
                for x in sorted(walls):
                    for i in range(1, len(chars)):
                        a, c = chars[i - 1], chars[i]
                        # 괘선이 공백 글자 안이나 공백 바로 옆 글자 사이를 지남
                        if a["c"] == " " and a["bbox"][0] - 0.5 <= x <= c["bbox"][0] + 0.5 and "".join(
                                ch["c"] for ch in chars[:i]).strip():
                            cuts.append(i)
                            break
                if not cuts:
                    new_spans.append(sp)
                    continue
                last = 0
                for i in cuts + [len(chars)]:
                    piece = chars[last:i]
                    while piece and piece[-1]["c"] == " ":
                        piece = piece[:-1]  # 끝 공백은 뺀다 (괘선을 넘는 공백 상자 때문에 괘선 판단이 빗나가지 않게)
                    if piece and "".join(c["c"] for c in piece).strip():
                        r = fitz.Rect(piece[0]["bbox"])
                        for c in piece[1:]:
                            r |= fitz.Rect(c["bbox"])
                        new_spans.append(dict(sp, text="".join(c["c"] for c in piece), bbox=tuple(r),
                                              origin=(piece[0]["origin"][0], sp["origin"][1])))
                    last = i
                n += 1
            ln["spans"] = new_spans
    return n


# 문서 번호(VP-220202-16-101-0001-0031 등): 대문자로 시작, 하이픈으로 이은 마디 3개 이상, 숫자 포함
_DOC_NO_RE = re.compile(r"(?=[A-Z0-9-]*\d)[A-Z][A-Z0-9]{0,5}(?:-[A-Z0-9]{1,8}){2,}")


def split_space_runs(page, d: dict) -> int:
    """한 글자 조각 안에 긴 빈칸으로 떨어진 두 칸의 글 ('Motor Name Tags              *  Tag numbers have been …'):
    빈칸 자리에서 조각을 나눈다 → 항목 이름과 값이 한 문장으로 번역되지 않는다. 반환: 나눈 수."""
    n = 0
    # 문서 번호 열: 다른 줄에서 따로 시작하는 문서 번호 조각의 x 위치 (y 와 함께)
    # 'Valve list        VP-…0031' (두 조각) 아래 'Equipment List  VP-…0007' (한 조각, 빈칸 두 개로 열 맞춤):
    # 둘째 줄은 번호가 항목 이름과 한 조각이라 두 줄이 한 문구로 묶여 번역되고 번호 크기·위치가 윗줄과 달랐다
    # (0357 보일러 정비 매뉴얼 55쪽, 사용자 지적 'VP number 중구난방')
    code_x = [(sp["bbox"][0], sp["bbox"][1], max(sp.get("size", 1.0), 1.0))
              for b in d.get("blocks", []) if b.get("type") == 0 for ln in b.get("lines", [])
              for sp in ln.get("spans", []) if _DOC_NO_RE.fullmatch(sp["text"].strip())]
    for b in d.get("blocks", []):
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", []):
            if abs(ln.get("dir", (1, 0))[0]) < 0.99:
                continue
            new_spans = []
            for sp in ln.get("spans", []):
                t = sp["text"]
                size = max(sp.get("size", 1.0), 1.0)
                code_run = None
                if code_x and not re.search(r"\S {4,}\S", t):
                    mm = re.search(r"(?<=\S) {2,3}(?=\S)", t)
                    if mm and _DOC_NO_RE.fullmatch(t[mm.end():].strip()) and re.search(r"[A-Za-z]{2,}", t[:mm.start()]):
                        code_run = mm
                if not re.search(r"\S {4,}\S", t) and code_run is None:
                    new_spans.append(sp)
                    continue
                try:
                    raw = page.get_text("rawdict", clip=fitz.Rect(sp["bbox"]) + (-0.5, -0.5, 0.5, 0.5))
                    chars = [c for bb in raw.get("blocks", []) for l2 in bb.get("lines", []) for s2 in l2.get("spans", [])
                             if abs(s2["size"] - sp["size"]) < 0.05 for c in s2.get("chars", [])]
                except Exception:  # noqa: BLE001
                    chars = []
                if "".join(c["c"] for c in chars).startswith(t):
                    chars = chars[:len(t)]  # (상자에 걸친 다음 조각의 글자는 뺀다)
                if "".join(c["c"] for c in chars) != t:
                    new_spans.append(sp)
                    continue
                cuts = []
                if code_run is not None:
                    m = code_run
                    cx = chars[m.end()]["bbox"][0]
                    y = sp["bbox"][1]
                    if any(abs(x - cx) <= 3.0 and 0.5 * size < abs(yy - y) <= 3.5 * size and abs(sz - size) <= 0.6
                           for x, yy, sz in code_x):
                        cuts.append((m.start(), m.end()))
                    if not cuts:
                        new_spans.append(sp)
                        continue
                tabcol = bool(cuts)  # (번호 열 자리에서만 나눈 조각)
                for m in re.finditer(r"(?<=\S) {4,}(?=\S)", t):
                    gx0, gx1 = chars[m.start() - 1]["bbox"][2], chars[m.end()]["bbox"][0]
                    left, right = t[:m.start()], re.split(r"\S {4,}", t[m.end():])[0]
                    if (re.search(r"[a-z]{2,}[.!?]$", left)
                            and len(re.findall(r"[A-Za-z]{2,}", right)) >= 3 and re.search(r"[.!?]\s*$", right.strip())):
                        continue  # 문단 마지막 줄의 문장 사이 긴 빈칸('… double socket.     Recommendation: Loctite 542 adhesive.')
                    if (sp["bbox"][2] - sp["bbox"][0] < 120 and re.fullmatch(r"\s*[A-Za-z]{2,}", left)
                            and re.fullmatch(r"[a-z]{2,}[.,]?\s*", t[m.end():])):
                        continue  # 좁은 표 칸의 양쪽 정렬 줄('between      shaft'): 한 문구
                    if gx1 - gx0 >= 1.5 * size:
                        cuts.append((m.start(), m.end()))
                if not cuts:
                    new_spans.append(sp)
                    continue
                last = 0
                for a, e in cuts + [(len(t), len(t))]:
                    piece = chars[last:a]
                    if piece and "".join(c["c"] for c in piece).strip():
                        r = fitz.Rect(piece[0]["bbox"])
                        for c in piece[1:]:
                            r |= fitz.Rect(c["bbox"])
                        ns = dict(sp, text="".join(c["c"] for c in piece), bbox=tuple(r),
                                  origin=(piece[0]["origin"][0], sp["origin"][1]))
                        if tabcol and last > 0:
                            ns["_tabcol"] = True  # 열 맞춘 번호: 간격이 좁아도 다른 칸 (split_line_segments)
                        new_spans.append(ns)
                    last = e
                n += 1
            ln["spans"] = new_spans
    return n


def split_at_column_starts(page, d: dict) -> int:
    """괘선 없는 2열 표에서 첫 칸 글이 길어 둘째 칸 글과 빈칸 하나로 붙어 한 조각이 된 줄
    ('Assembly instructions * Description of the assembly …' - Elmo Rietschle 6쪽 '다른 유효 문서' 표):
    이웃 행(위아래 6줄 안)들이 같은 두 x 위치(이 줄 시작, 둘째 열 시작)에서 나란히 시작하면, 그 둘째 열 시작 자리에서
    조각을 나눈다 → 두 칸 글이 한 문장으로 번역돼 첫 칸에서 둘째 칸까지 가로질러 찍히지 않는다. 반환: 나눈 수."""
    lines = [ln for b in d.get("blocks", []) if b.get("type") == 0 for ln in b.get("lines", [])
             if abs(ln.get("dir", (1, 0))[0]) >= 0.99 and ln.get("spans")]
    starts = [(ln["bbox"][0], ln["bbox"][1], ln["bbox"][3]) for ln in lines
              if (ln["spans"][0].get("text") or "").strip()]
    n = 0
    for ln in lines:
        if len(ln["spans"]) != 1:
            continue
        sp = ln["spans"][0]
        t = sp.get("text") or ""
        if not re.search(r"\S \S", t):
            continue
        x0, y0, y1 = ln["bbox"][0], ln["bbox"][1], ln["bbox"][3]
        h = max(y1 - y0, 1.0)
        x1 = ln["bbox"][2]
        # 이웃 행: 이 줄 시작 x 와 같은 x 로 시작하는 줄과, 같은 높이에서 오른쪽(둘째 열)에서 시작하는 줄의 짝
        cols, above, below = Counter(), set(), set()
        for ax, ay0, ay1 in starts:
            if abs(ax - x0) > 0.8 or abs(ay0 - y0) < 0.5 * h or abs(ay0 - y0) > 6 * h:
                continue
            for bx, by0, by1 in starts:
                if x0 + 30 < bx < x1 - 20 and abs(by0 - ay0) <= 1.0:
                    cols[round(bx, 0)] += 1
                    (above if ay0 < y0 else below).add(round(bx, 0))
        # 표 행 사이에 낀 줄만 (위·아래 모두 같은 두 열의 행이 있어야): 표 바로 위 제목 줄
        # ('Jacking oil pump 1 and 2 (PU-8204A …)' 아래에 'Operation | Operating value' 표)을 나누지 않는다
        cand = [x for x, c in cols.items() if c >= 2 and x in above and x in below]
        # (문단 줄은 아니어야: 위아래 3줄 안에서 같은 x 로 시작하는 다른 줄은 모두 둘째 열 앞에서 끝난다)
        cand = [x for x in cand if not any(
            o is not ln and abs(o["bbox"][0] - x0) <= 0.8 and abs(o["bbox"][1] - y0) <= 3 * h and o["bbox"][2] > x + 5
            for o in lines)]
        if not cand:
            continue
        try:
            raw = page.get_text("rawdict", clip=fitz.Rect(sp["bbox"]) + (-0.5, -0.5, 0.5, 0.5))
            chars = [c for bb in raw.get("blocks", []) for l2 in bb.get("lines", []) for s2 in l2.get("spans", [])
                     if abs(s2["size"] - sp["size"]) < 0.05 for c in s2.get("chars", [])]
        except Exception:  # noqa: BLE001
            continue
        if "".join(c["c"] for c in chars).startswith(t):
            chars = chars[:len(t)]
        if "".join(c["c"] for c in chars) != t:
            continue
        cut = None
        for i in range(1, len(t)):
            if t[i - 1] == " " and t[i] != " " and any(abs(chars[i]["bbox"][0] - x) <= 1.0 for x in cand):
                cut = i
                break
        if cut is None or not t[:cut].strip() or not t[cut].isupper():
            # (둘째 칸 글은 대문자로 시작: 'Jacking oil pump | 1 and 2 (PU-8204A …)' 처럼 숫자·소문자에서 자르지 않는다)
            continue
        pieces = []
        for a, e in ((0, cut), (cut, len(t))):
            piece = chars[a:e]
            r = fitz.Rect(piece[0]["bbox"])
            for c in piece[1:]:
                r |= fitz.Rect(c["bbox"])
            ns = dict(sp, text="".join(c["c"] for c in piece), bbox=tuple(r),
                      origin=(piece[0]["origin"][0], sp["origin"][1]))
            if a > 0:
                ns["_tabcol"] = True  # 다른 칸 (split_line_segments)
            pieces.append(ns)
        ln["spans"] = pieces
        n += 1
    return n


def split_label_value_rows(page, d: dict) -> int:
    """'항목 : 값' 두 열 목록 (Sferaco 볼밸브 데이터시트 'Size :  DN15 to DN100' / 'Connection :  Flanged PN40 RF' …):
    항목 이름은 ':' 에서 오른쪽 맞춤, 값은 같은 x 에서 왼쪽 맞춤인데 두 열 사이가 좁아 한 조각으로 묶이고
    줄끼리도 한 문단으로 합쳐져 번역문이 세로 줄 없이 흩어졌다. → 3행 이상 이런 줄이 있으면 행마다 항목·값을 따로
    (한 줄짜리 블록으로) 나누고, 항목은 오른쪽 맞춤으로 그린다. 값 열에서 시작하는 이어지는 값 줄도 따로. 반환: 나눈 행 수"""
    blocks = [b for b in d.get("blocks", []) if b.get("type") == 0]
    rows = []  # (block, line, label spans, value spans, V, label x1)
    for b in blocks:
        for ln in b.get("lines", []):
            if abs(ln.get("dir", (1, 0))[0]) < 0.99:
                continue
            sps = ln.get("spans", [])
            for i, sp in enumerate(sps):
                if not sp["text"].rstrip().endswith(":") or len(sp["text"].strip()) < 2:
                    continue
                rest = [x for x in sps[i + 1:] if x["text"].strip()]
                lab = [x for x in sps[:i + 1] if x["text"].strip()]
                if not rest or not re.search(r"[A-Za-z]{2,}", " ".join(x["text"] for x in lab)):
                    continue
                gap = rest[0]["bbox"][0] - sp["bbox"][2]
                if not (0.0 <= gap <= 3.0 * max(sp["size"], 1.0)):
                    continue
                rows.append((b, ln, sps[:i + 1], sps[i + 1:], rest[0]["bbox"][0], sp["bbox"][2]))
                break
    if len(rows) < 3:
        return 0
    groups: dict = {}
    for r in rows:
        key = next((k for k in groups if abs(k[0] - r[4]) <= 1.5 and abs(k[1] - r[5]) <= 2.0), None)
        groups.setdefault(key or (r[4], r[5]), []).append(r)
    n = 0
    for (V, X1), rs in groups.items():
        if len(rs) < 3 or len({round(r[1]["bbox"][0]) for r in rs}) < 2:
            continue  # (항목 이름 왼쪽 끝이 모두 같으면 오른쪽 맞춤 목록이 아니다: 일반 '이름: 설명' 문단은 그대로)
        ys = [r[1]["bbox"][1] for r in rs]
        h = max(r[1]["bbox"][3] - r[1]["bbox"][1] for r in rs)
        lo, hi = min(ys) - 0.5 * h, max(ys) + 4 * h
        cont = []
        for b in blocks:
            for ln in b.get("lines", []):
                if any(ln is r[1] for r in rs) or not (lo <= ln["bbox"][1] <= hi):
                    continue
                real = [x for x in ln.get("spans", []) if x["text"].strip()]
                if real and abs(real[0]["bbox"][0] - V) <= 1.5:
                    cont.append((b, ln, [], ln["spans"], V, X1))
        for b, ln, lab, val, _, _ in rs + cont:
            pieces = []
            for part, al in ((lab, "right"), (val, None)):
                part = [x for x in part]
                while part and not part[0]["text"].strip():
                    part.pop(0)
                while part and not part[-1]["text"].strip():
                    part.pop()
                if not part:
                    continue
                r = fitz.Rect(part[0]["bbox"])
                for x in part[1:]:
                    r |= fitz.Rect(x["bbox"])
                nl = dict(ln, spans=part, bbox=tuple(r), _kvrow=True)
                if al:
                    nl["_align"] = al
                pieces.append(nl)
            if not pieces:
                continue
            try:
                b["lines"].remove(ln)
            except ValueError:
                continue
            for nl in pieces:
                d["blocks"].append({"type": 0, "bbox": nl["bbox"], "lines": [nl], "number": len(d["blocks"])})
            n += 1
    d["blocks"] = [b for b in d["blocks"] if b.get("type") != 0 or b.get("lines")]
    return n


def fold_stacked_scripts(page, d: dict) -> int:
    """본문 줄의 빈칸 자리에 따로 저장된 작은 첨자 글자를 그 자리에 넣는다.
    'Air at 32°F  [m   /h]' + 따로 저장된 위첨자 '3'·아래첨자 'n' (m³ₙ/h) 처럼 첨자를 겹쳐 쌓은 단위는
    본문 줄에 빈칸만 남고 첨자는 다른 줄로 추출된다 → 번역문에서 '3' 이 사라지고 'n' 이 엉뚱한 곳에 붙었다.
    위첨자 숫자는 ³ 처럼, 아래첨자 숫자는 ₃ 처럼, 아래첨자 글자는 그냥 글자로 넣는다(한글 글꼴에 ₙ 이 없음).
    반환: 넣은 첨자 수."""
    blocks = [b for b in d.get("blocks", []) if b.get("type") == 0]
    small = []  # (block, line, span): 한두 글자짜리 작은 줄
    for b in blocks:
        for ln in b.get("lines", []):
            real = [s for s in ln.get("spans", []) if s["text"].strip()]
            if len(real) == 1 and len(real[0]["text"].strip()) <= 2 and abs(ln.get("dir", (1, 0))[0]) >= 0.99:
                small.append((b, ln, real[0]))
    if not small:
        return 0
    done = 0
    used = set()
    for b in blocks:
        for ln in b.get("lines", []):
            if abs(ln.get("dir", (1, 0))[0]) < 0.99:
                continue
            for si, sp in enumerate(ln.get("spans", [])):
                t = sp["text"]
                if "  " not in t.strip() or len(t.strip()) < 4:
                    continue
                x0, y0, x1, y1 = sp["bbox"]
                size = max(sp["size"], 1.0)
                cands = [(lb, ll, ss) for lb, ll, ss in small if id(ss) not in used and ll is not ln
                         and ss["size"] <= 0.8 * size and x0 < (ss["bbox"][0] + ss["bbox"][2]) / 2 < x1
                         and y0 - 0.6 * size <= (ss["bbox"][1] + ss["bbox"][3]) / 2 <= y1 + 0.3 * size]
                if not cands:
                    continue
                try:  # 본문 글자들의 실제 x 위치
                    raw = page.get_text("rawdict", clip=fitz.Rect(sp["bbox"]) + (-0.5, -0.5, 0.5, 0.5))
                    chars = [c for bb in raw.get("blocks", []) for l2 in bb.get("lines", []) for s2 in l2.get("spans", [])
                             if abs(s2["size"] - sp["size"]) < 0.05 for c in s2.get("chars", [])]
                except Exception:  # noqa: BLE001
                    continue
                if "".join(c["c"] for c in chars) != t:
                    continue
                # 두 칸 이상 빈칸 자리마다 그 안에 든 첨자 → 위첨자 먼저, 아래첨자 다음
                runs = [(m.start(), m.end()) for m in re.finditer(r" {2,}", t)]
                ins = {}
                for lb, ll, ss in cands:
                    cx = (ss["bbox"][0] + ss["bbox"][2]) / 2
                    for a, e in runs:
                        if a == 0 or e >= len(t.rstrip()) + 1:
                            continue
                        gx0, gx1 = chars[a - 1]["bbox"][2], chars[e]["bbox"][0] if e < len(chars) else x1
                        if gx0 - 0.5 <= cx <= gx1 + 0.5:
                            ch = ss["text"].strip()
                            sup = ss["origin"][1] < sp["origin"][1] - 0.15 * size
                            if sup:
                                v = ch.translate(_SUP)
                                if any(c.isascii() and c.isalnum() for c in v):
                                    break  # 위첨자로 바꿀 수 없는 글자
                            else:
                                v = ch.translate(_SUB)
                            ins.setdefault(a, []).append((0 if sup else 1, v, ss, ll, lb))
                            break
                if not ins:
                    continue
                out, last = "", 0
                for a in sorted(ins):
                    e = next(e for a2, e in runs if a2 == a)
                    out += t[last:a] + "".join(v for _, v, *_ in sorted(ins[a], key=lambda z: z[0]))
                    # 첨자 뒤로 빈칸이 남아 있으면 띄어 쓴다 ('p₁ [mbar]'), 바로 붙어 있으면 붙인다 ('m³n/h')
                    sx1 = max(z[2]["bbox"][2] for z in ins[a])
                    if e < len(chars) and chars[e]["bbox"][0] - sx1 > 0.25 * size:
                        out += " "
                    last = e
                out += t[last:]
                r = fitz.Rect(sp["bbox"])
                for a in ins:
                    for _, _, ss, ll, lb in ins[a]:
                        r |= fitz.Rect(ss["bbox"])
                        used.add(id(ss))
                        ll["spans"] = [s for s in ll["spans"] if s is not ss]
                        done += 1
                ln["spans"][si] = dict(sp, text=out, bbox=tuple(r))
                ln["bbox"] = tuple(fitz.Rect(ln["bbox"]) | r)
    if done:
        for b in blocks:
            b["lines"] = [ln for ln in b.get("lines", []) if any(s["text"].strip() for s in ln.get("spans", []))]
        d["blocks"] = [b for b in d.get("blocks", []) if b.get("type") != 0 or b.get("lines")]
    return done


def join_justified_word_lines(d: dict) -> int:
    """양쪽 정렬 문단에서 낱말 하나하나가 따로 줄(블록)로 저장된 행('CIRCUIT ' | 'BREAKER/DISCONNECTOR ' | 'POSITION ' |
    'INDICATOR' | '– ' | 'position ' …)을 기준선이 같은 한 줄로 다시 잇는다. 굵은 머리말 낱말들이 낱말마다 따로 번역되고
    그 사이에 본문이 4pt 로 눌려 찍혔다 (STG 0008-0010 9864쪽 GCP 설명서 'CIRCUIT BREAKER/DISCONNECTOR POSITION INDICATOR').
    조건: 한 낱말짜리 줄 3개 이상, 같은 기준선·같은 크기, 앞 낱말이 빈칸으로 끝나고 사이 간격이 글자 크기의 1.6배 이하.
    반환: 이은 행 수."""
    items = []
    for bi, b in enumerate(d.get("blocks", [])):
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", []):
            sps = [sp for sp in ln.get("spans", []) if sp.get("text")]
            if not sps or abs(ln.get("dir", (1, 0))[0]) < 0.99:
                continue
            t = "".join(sp["text"] for sp in sps)
            if not t.strip() or re.search(r"\S\s+\S", t.strip()):
                continue
            sz = max((sp.get("size", 0) for sp in sps if sp["text"].strip()), default=0)
            items.append((bi, ln, t, sz, sps[0]["origin"][1]))
    if len(items) < 3:
        return 0
    items.sort(key=lambda it: (round(it[4]), it[1]["bbox"][0]))
    rows: list = []
    for it in items:
        if rows and abs(rows[-1][-1][4] - it[4]) < 0.6 and abs(rows[-1][-1][3] - it[3]) <= 0.3:
            rows[-1].append(it)
        else:
            rows.append([it])
    n = 0
    gone: set = set()
    for row in rows:
        row.sort(key=lambda it: it[1]["bbox"][0])
        chains, cur = [], [row[0]]
        for a, b_ in zip(row, row[1:]):
            gap = b_[1]["bbox"][0] - a[1]["bbox"][2]
            if a[2].endswith((" ", "\u00a0")) and -0.5 <= gap <= 1.6 * max(a[3], 1.0):
                cur.append(b_)
            else:
                chains.append(cur)
                cur = [b_]
        chains.append(cur)
        for ch in chains:
            if len(ch) < 3:
                continue
            # 낱말 줄이어야 한다(숫자 칸 '94.0 | 80.9 | 73.0' 은 표 - 이으면 칸 글자가 사라졌다, STG 2350쪽) +
            # 바로 위·아래에 왼쪽·오른쪽 끝이 같은 보통 줄이 있어야 양쪽 정렬 문단 (표 머리글 행과 구분)
            n_w = sum(1 for it in ch if re.search(r"[A-Za-z]{2,}", it[2]))
            if n_w < 3 or n_w < 0.7 * len(ch):
                continue
            cx0, cx1 = ch[0][1]["bbox"][0], ch[-1][1]["bbox"][2]
            cy0, cy1 = ch[0][1]["bbox"][1], ch[0][1]["bbox"][3]
            sz = max(ch[0][3], 1.0)
            mates = [ln for b in d.get("blocks", []) if b.get("type") == 0 for ln in b.get("lines", [])
                     if abs(ln["bbox"][0] - cx0) < 2.0 and abs(ln["bbox"][2] - cx1) < 3.0
                     and (0 <= ln["bbox"][1] - cy1 + 1.0 < 1.5 * sz or 0 <= cy0 - ln["bbox"][3] + 1.0 < 1.5 * sz)]
            if not mates:
                continue
            first = ch[0][1]
            first["_justified"] = True  # 낱말 사이 넓은 간격으로 다시 나누지 않게 (split_line_segments)
            for it in ch[1:]:
                first["spans"] = list(first["spans"]) + list(it[1]["spans"])
                first["bbox"] = tuple(fitz.Rect(first["bbox"]) | fitz.Rect(it[1]["bbox"]))
                gone.add(id(it[1]))
            n += 1
    if gone:
        for b in d.get("blocks", []):
            if b.get("type") == 0:
                b["lines"] = [ln for ln in b.get("lines", []) if id(ln) not in gone]
                if b["lines"]:
                    b["bbox"] = tuple(_union_rect([ln["bbox"] for ln in b["lines"]]))
        d["blocks"] = [b for b in d.get("blocks", []) if b.get("type") != 0 or b.get("lines")]
    return n


def join_char_lines(page, d: dict) -> int:
    """글자 하나하나가 따로 줄로 저장된 블록(오른쪽부터 거꾸로 찍은 PDF: 'N','O','I','T','P','I','R','C','S','E','D')을
    같은 기준선의 낱말·줄로 다시 잇는다. PyMuPDF 버전에 따라 이어 주기도 하고 글자마다 나누기도 해서
    번역 단위가 글자 하나씩이 되는 것을 막는다. 반환: 이은 줄 수."""
    n = 0
    raw = None
    for bi, b in enumerate(d.get("blocks", [])):
        if b.get("type") != 0:
            continue
        lines = b.get("lines", [])
        singles = [ln for ln in lines if len(ln.get("spans", [])) == 1 and len(ln["spans"][0]["text"].strip()) == 1
                   and abs(ln.get("dir", (1, 0))[0]) >= 0.99]
        if len(singles) < 4 or len(singles) < 0.5 * len(lines):
            continue
        rows: list = []
        for ln in sorted(lines, key=lambda l: (round(l["spans"][0]["origin"][1], 0) if l.get("spans") else 0, l["bbox"][0])):
            if not ln.get("spans") or abs(ln.get("dir", (1, 0))[0]) < 0.99:
                rows.append([ln])
                continue
            oy = ln["spans"][0]["origin"][1]
            if rows and rows[-1][0].get("spans") and abs(rows[-1][0]["spans"][0]["origin"][1] - oy) < 0.5:
                rows[-1].append(ln)
            else:
                rows.append([ln])
        new_lines = []
        for row in rows:
            n_single = sum(1 for ln in row if len(ln.get("spans", [])) == 1 and len(ln["spans"][0]["text"].strip()) <= 2)
            mixed_size = any(len({round(sp.get("size", 0), 1) for sp in ln.get("spans", []) if sp["text"].strip()}) > 1
                             for ln in row)
            if len(row) == 1 or mixed_size or n_single < 0.6 * len(row):
                # (보통 줄이 섞인 행 - 첨자가 붙은 'g₂' 등 - 은 그대로 둔다)
                new_lines.extend(row)
                continue
            # 여러 글자짜리 보통 줄('- Impeller')은 그대로 두고, 한두 글자 줄끼리만 잇는다
            others = [ln for ln in row if not (len(ln.get("spans", [])) == 1 and len(ln["spans"][0]["text"].strip()) <= 2)]
            group = [ln for ln in row if ln not in others]
            grew = True
            while grew:  # 한두 글자 줄에 바로 붙은 긴 줄(거꾸로 찍은 낱말 조각)은 함께 잇는다
                grew = False
                for ln in list(others):
                    sz = max(ln["spans"][0].get("size", 1.0), 1.0)
                    if any(min(abs(ln["bbox"][0] - g["bbox"][2]), abs(g["bbox"][0] - ln["bbox"][2])) <= 0.45 * sz
                           for g in group):
                        group.append(ln)
                        others.remove(ln)
                        grew = True
            new_lines.extend(others)
            row = group
            if not row:
                continue
            # 글자 단위로 다시 만든다 (거꾸로 찍은 PDF 는 두 글자짜리 조각의 글자 순서도 뒤집혀 있다: 'of' = 'fo')
            if raw is None:
                try:
                    raw = page.get_text("rawdict", flags=TEXT_FLAGS)
                except Exception:  # noqa: BLE001
                    raw = {}
            rb = raw.get("blocks", [])[bi] if bi < len(raw.get("blocks", [])) else None
            if len(row) == 1:
                new_lines.append(row[0])
                continue
            row_box = fitz.Rect(row[0]["bbox"])
            for ln in row[1:]:
                row_box |= fitz.Rect(ln["bbox"])
            chars = []
            if rb is not None and rb.get("type") == 0:
                for l2 in rb.get("lines", []):
                    for s2 in l2.get("spans", []):
                        for c in s2.get("chars", []):
                            cb = fitz.Rect(c["bbox"])
                            if cb.intersects(row_box) and abs(c["origin"][1] - row[0]["spans"][0]["origin"][1]) < 0.5:
                                chars.append(dict(s2, text=c["c"], bbox=tuple(cb), origin=c["origin"]))
            spans = sorted(chars, key=lambda sp: sp["bbox"][0]) if chars else \
                sorted((sp for ln in row for sp in ln["spans"]), key=lambda sp: sp["bbox"][0])
            spans = [dict(sp) for sp in spans]
            for sp in spans:
                sp.pop("chars", None)
            # 가까운 글자끼리 한 줄 조각으로 (글자 크기의 1.5배 넘게 떨어지면 다른 칸)
            parts, cur = [], [spans[0]]
            for sp in spans[1:]:
                size = max(sp.get("size", 1.0), 1.0)
                # 낱말 안 글자는 붙어 있고 낱말 사이 빈칸은 글자 폭 정도 → 그보다 멀면 다른 칸(표의 한 글자 칸들은 따로)
                if sp["bbox"][0] - cur[-1]["bbox"][2] > 0.45 * size:
                    parts.append(cur)
                    cur = [sp]
                else:
                    cur.append(sp)
            parts.append(cur)
            for part in parts:
                text = ""
                for k, sp in enumerate(part):
                    if k and sp["bbox"][0] - part[k - 1]["bbox"][2] > 0.22 * max(sp.get("size", 1.0), 1.0) \
                            and not text.endswith(" ") and not sp["text"].startswith(" "):
                        text += " "
                    text += sp["text"]
                r = fitz.Rect(part[0]["bbox"])
                for sp in part[1:]:
                    r |= fitz.Rect(sp["bbox"])
                merged = dict(part[0], text=text, bbox=tuple(r))
                base = row[0]
                new_lines.append(dict(base, spans=[merged], bbox=tuple(r)))
                n += 1
        b["lines"] = new_lines
    return n


def mark_medium_bold(d: dict) -> int:
    """본문이 가는 글꼴(Light/Thin)인 쪽에서는 같은 글꼴 가족의 Medium 글씨가 굵은 글씨 역할을 한다
    ('HelveticaNeue-Light' 본문 + 'HelveticaNeue-Medium' 강조 문단·목차 제목) → 굵게 표시. 반환: 표시한 조각 수."""
    from collections import Counter as _C
    spans = [s for b in d.get("blocks", []) if b.get("type") == 0 for ln in b.get("lines", []) for s in ln.get("spans", [])
             if s.get("text", "").strip()]
    cnt = _C()
    for s in spans:
        cnt[s.get("font", "")] += sum(1 for ch in s["text"] if ch.isalnum())
    if not cnt:
        return 0
    body = cnt.most_common(1)[0][0]
    if not re.search(r"light|thin", body, re.I):
        return 0
    fam = re.split(r"[-,]", body.split("+")[-1])[0].lower()
    n = 0
    for s in spans:
        f = s.get("font", "")
        if re.search(r"medium|[-,]md\b", f, re.I) and re.split(r"[-,]", f.split("+")[-1])[0].lower() == fam:
            s["flags"] = s.get("flags", 0) | 16
            n += 1
    return n


def reorder_block_lines(d: dict) -> int:
    """블록 안에서 그리는 순서가 읽는 순서와 다른 줄을 제자리로 옮긴다.
    아랫줄이 윗줄보다 먼저 그려진 경우 ('150 kW)' 다음에 '– Ecodesign Directive … maximum rated power of'),
    줄 잇기가 거꾸로 되어 둘째 줄이 따로 남는다 (KSB 0045 적합성 선언서 '150 kW)' 만 영어로 남은 문제).
    가로 줄이고, 뒤에 그려진 줄이 확실히 위에 있으며 가로 범위가 겹칠 때만 옮긴다 (다른 단은 건드리지 않음).
    반환: 옮긴 줄 수."""
    n = 0
    for b in d.get("blocks", []):
        if b.get("type") != 0:
            continue
        lines = b.get("lines", [])
        if len(lines) < 2 or any(abs(ln.get("dir", (1, 0))[1]) > 0.05 for ln in lines):
            continue
        for _ in range(len(lines)):
            moved = False
            for i, ln in enumerate(lines):
                r = fitz.Rect(ln["bbox"])
                h = max(r.height, 1.0)
                j = None
                for k in range(i + 1, len(lines)):
                    o = fitz.Rect(lines[k]["bbox"])
                    if o.y1 <= r.y0 + 0.25 * h and min(o.x1, r.x1) - max(o.x0, r.x0) > 0.5 * min(r.width, o.width) \
                            and r.y0 - o.y1 < 1.5 * h:
                        j = k
                if j is not None:
                    # 뒤에 그려진 윗줄(들) 가운데 마지막 줄 바로 뒤로 옮긴다
                    lines.insert(j, lines.pop(i))
                    n += 1
                    moved = True
                    break
            if not moved:
                break
        b["lines"] = lines
    return n


def drop_microscopic_spans(d: dict) -> int:
    """눈에 안 보이는 극소 글자(0.5pt 미만, 글자 상자 높이 1pt 미만)를 뺀다.
    FrameMaker 문서는 머리말 변수용 절 제목('2.2 Intended use')을 0.003pt 글자로 제목 옆에 숨겨 둔다
    → 번역하면 제목 옆·아래에 작은 한글 제목이 한 번 더 찍힌다 (STG 0008-0010 Flender 커플링 설명서). 반환: 뺀 조각 수.
    글자로 그린 괘선도 뺀다: 크기 1pt 의 Type3 글자 ':'·'|' 를 줄마다 찍어 표의 세로 괘선을 그린 문서(ABB 부품 목록
    'Machine Parts List', Courier 글꼴)는 괘선 글자가 글로 읽혀 한 행의 칸들이 ':36 :Cooler element :XYK 210 …' 한 덩어리로
    이어지고 부품 목록(BOM)으로도 판정되지 않아 통째 번역됐다 (STG 0008-0010 4440~4442쪽). 괘선 모양은 도형으로도 잡힌다."""
    n = 0

    def _glyph_rule(sp) -> bool:
        return (sp.get("size", 9) <= 2.0 and sp.get("text", "").strip() in (":", "|", "¦")
                and str(sp.get("font", "")).startswith("Type3") and sp["bbox"][3] - sp["bbox"][1] >= 6.0)

    for b in d.get("blocks", []):
        if b.get("type") != 0:
            continue
        lines = []
        for ln in b.get("lines", []):
            sp_keep = [sp for sp in ln.get("spans", [])
                       if not (sp.get("size", 1) < 0.5 and sp["bbox"][3] - sp["bbox"][1] < 1.0 and sp.get("text", "").strip())
                       and not _glyph_rule(sp)]
            n += len(ln.get("spans", [])) - len(sp_keep)
            if sp_keep:
                if len(sp_keep) != len(ln.get("spans", [])):
                    ln["spans"] = sp_keep
                    ln["bbox"] = tuple(_union_rect([x["bbox"] for x in sp_keep]))
                lines.append(ln)
        b["lines"] = lines
    if n:
        d["blocks"] = [b for b in d.get("blocks", []) if b.get("type") != 0 or b.get("lines")]
    return n


def _union_rect(boxes) -> fitz.Rect:
    r = fitz.Rect(boxes[0])
    for x in boxes[1:]:
        r |= fitz.Rect(x)
    return r


def drop_overdrawn_spans(d: dict) -> int:
    """같은 글을 같은 자리에 두 번 그린 조각(겹쳐 그린 중복)을 뺀다.
    한 줄로 묶이면 'M8 aluminium M8 aluminium' 처럼 글이 두 번 들어가 번역도 두 번 나온다 (KSB 0045 조임 토크 표).
    반환: 뺀 조각 수.
    (그림자처럼 0.5pt 어긋나게 다시 그린 글은 다른 글 덩어리로 나온다 → 쪽 전체에서 찾는다: STG 0008-0010 709쪽
     WinCC 설명 상자 'Communication FAIL between OS and PLC' 가 두 번 번역돼 겹쳐 써졌다)"""
    n = 0
    kept: list = []
    for b in d.get("blocks", []):
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", []):
            new_spans = []
            for sp in ln.get("spans", []):
                t = sp.get("text", "").strip()
                if t:  # (한 글자 조각도: 'Tr'+'i'+'p' 로 그린 'Trip' 의 'i'·'p' 만 남아 'ip' 로 번역됐다 - 708쪽)
                    r = fitz.Rect(sp["bbox"])
                    dup = False
                    for t2, r2 in kept:
                        if t2 == t:
                            inter = abs(r & r2)
                            if inter >= 0.7 * max(min(abs(r), abs(r2)), 1e-6):
                                dup = True
                                break
                    if dup:
                        n += 1
                        continue
                    kept.append((t, r))
                new_spans.append(sp)
            ln["spans"] = new_spans
        b["lines"] = [ln for ln in b.get("lines", []) if ln.get("spans")]
    return n


def normalize_rotation(page) -> None:
    """회전된 쪽을 보이는 모습 그대로 회전값 0 으로 바꾼다 (한글이 똑바로 들어가도록).
    PyMuPDF remove_rotation() 은 잘라내기 상자(CropBox)를 버린다: 인쇄용 재단 여백·재단 표시가 드러나고
    쪽 크기가 커지며 내용이 한쪽으로 밀린다 (STG 0008-0010 SIRIUS 카탈로그 16쪽, 원본 850×652 중 794×595 만 보이던 쪽).
    → 먼저 MediaBox 를 보이는 영역(CropBox)으로 맞춘 뒤 회전을 푼다 (렌더 결과가 원본과 같음)."""
    if not page.rotation or not hasattr(page, "remove_rotation"):
        return
    try:
        if page.cropbox != page.mediabox:
            page.set_mediabox(page.cropbox)
    except Exception:  # noqa: BLE001
        pass
    page.remove_rotation()


def drop_image_hidden_spans(page, d: dict) -> int:
    """나중에 그려진 불투명 그림에 덮여 화면에 (거의) 안 보이는 글자를 추출에서 뺀다.
    STG 0008-0010 WinCC 매뉴얼 66쪽: 그림 설명 상자('ESV closed', 'Primary color', 'TRIP SOB – border')를
    다른 화면 그림이 덮어 원본에서는 'T' 한 글자만 보이는데, 번역문은 맨 위에 그려져 그림 위에 드러났다.
    - 그리기 순서(bboxlog)로 글자보다 나중에 그려진 그림만 본다 (글자 아래 깔린 바탕 그림은 해당 없음)
    - 투명 부분이 있는 그림(마스크)·쪽 절반 넘는 큰 그림(스캔 쪽 숨은 글자층)은 제외
    - 글 조각 면적의 60% 이상이 나중 그림 상자 안에 있고, 그 글을 지운 사본과 화면 픽셀이 거의 같아야 뺀다
      (같은 글이 두 번 그려져 하나는 보이거나, 그림이 잘려 글이 보이면 남는다)"""
    try:
        log = page.get_bboxlog()
        infos = page.get_image_info()
    except Exception:  # noqa: BLE001
        return 0
    pa = abs(page.rect)
    masked = [fitz.Rect(i["bbox"]) for i in infos if i.get("has-mask")]
    imgs = []
    for k, (t, r) in enumerate(log):
        if t != "fill-image":
            continue
        r = fitz.Rect(r)
        if r.is_empty or abs(r) > 0.5 * pa:
            continue
        if any(abs(m & r) >= 0.9 * abs(r) and abs(m & r) >= 0.9 * abs(m) for m in masked):
            continue
        imgs.append((k, r))
    if not imgs:
        return 0
    texts = []  # (글자 상자, 가려진 면적)
    for k, (t, r) in enumerate(log):
        if "text" not in t:
            continue
        r = fitz.Rect(r)
        if r.is_empty or abs(r) <= 0:
            continue
        cov = max((abs(ir & r) for j, ir in imgs if j > k and ir.intersects(r)), default=0.0)
        texts.append((r, cov))
    if not any(c > 0 for _, c in texts):
        return 0
    cands = []
    for b in d.get("blocks", []):
        for ln in b.get("lines", []):
            for sp in ln.get("spans", []):
                sr = fitz.Rect(sp["bbox"])
                if sp["text"].strip() and abs(sr) > 0:
                    inside = [(r, c) for r, c in texts if r.intersects(sr) and abs(r & sr) >= 0.5 * abs(r)]
                    tot = sum(abs(r) for r, _ in inside)
                    if tot > 0 and sum(c for _, c in inside) >= 0.6 * tot:
                        cands.append(sp)
    if not cands:
        return 0
    # 그림 상자(bboxlog)는 잘라내기(clip)를 모른다: 그림이 실제로는 잘려 글자가 보이는 경우가 있다
    # (5470쪽 'Product description' - 사진 그림 상자 안이지만 화면에 보임) → 글자를 지운 사본과 픽셀로 견줘
    # 지워도 화면이 거의 그대로(바뀐 점 4% 미만)일 때만 가려진 글자로 본다
    try:
        import numpy as np
        tmp = fitz.open()
        tmp.insert_pdf(page.parent, from_page=page.number, to_page=page.number)
        tp = tmp[0]
        for sp in cands:
            tp.add_redact_annot(fitz.Rect(sp["bbox"]))
        tp.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=getattr(fitz, "PDF_REDACT_LINE_ART_NONE", 0),
                            text=getattr(fitz, "PDF_REDACT_TEXT_REMOVE", 0))
        mat = fitz.Matrix(2, 2)
        hidden_ids = set()
        for sp in cands:
            r = fitz.Rect(sp["bbox"]) & page.rect
            if r.is_empty:
                continue
            a = page.get_pixmap(matrix=mat, clip=r, alpha=False, colorspace=fitz.csRGB)
            b2 = tp.get_pixmap(matrix=mat, clip=r, alpha=False, colorspace=fitz.csRGB)
            if (a.width, a.height) != (b2.width, b2.height):
                continue
            x = np.frombuffer(a.samples, np.uint8).astype(np.int16)
            y = np.frombuffer(b2.samples, np.uint8).astype(np.int16)
            ch = (np.abs(x - y).reshape(-1, 3).max(1) > 40).mean()
            if ch < 0.04:
                hidden_ids.add(id(sp))
        tmp.close()
    except Exception:  # noqa: BLE001
        return 0
    if not hidden_ids:
        return 0
    n = 0
    for b in d.get("blocks", []):
        for ln in b.get("lines", []):
            keep = []
            for sp in ln.get("spans", []):
                if id(sp) in hidden_ids:
                    n += 1
                    continue
                keep.append(sp)
            ln["spans"] = keep
        if "lines" in b:
            b["lines"] = [ln for ln in b["lines"] if any(sp["text"].strip() for sp in ln.get("spans", []))]
            for ln in b["lines"]:
                r = fitz.Rect(ln["spans"][0]["bbox"])
                for sp in ln["spans"][1:]:
                    r |= fitz.Rect(sp["bbox"])
                ln["bbox"] = tuple(r)
    return n


def drop_hidden_spans(page, d: dict) -> int:
    """다른 불투명 도형(흰 상자 등)에 완전히 덮여 화면에 안 보이는 글자를 추출에서 뺀다.
    문서를 고칠 때 예전 글('14.9 HLE5 …')을 흰 상자로 가리고 새 글('14.9.2 HLE6 …')을 위에 쓴 쪽:
    가려진 글까지 번역하면 번역문이 맨 위에 그려져 두 번역이 겹쳐 보인다. 반환: 뺀 조각 수."""
    def cover_box(x) -> bool:
        """글자를 가리는 상자: 아주 밝은 색(흰색·연회색·연한 바탕색) 불투명 '사각형 하나'.
        (노란 형광펜은 비쳐 보이고, 표 괘선 묶음은 외곽 상자만 크지 실제로는 가는 선이라 제외)"""
        f = x.get("fill")
        if f is None or len(f) < 3 or (x.get("fill_opacity") not in (None, 1, 1.0) and x.get("fill_opacity", 1) < 0.99):
            return False
        if min(f[:3]) < 0.85:  # 흰색·연회색·아주 연한 바탕색(연하늘 상자) - 노란 형광펜(파랑 0)은 제외
            return False
        items = x.get("items") or []
        if not items or len(items) > 1 or items[0][0] not in ("re", "qu"):
            return False
        return abs(fitz.Rect(x["rect"])) <= 0.3 * abs(page.rect)

    try:
        fills = [x for x in page.get_drawings() if cover_box(x)]
    except Exception:  # noqa: BLE001
        return 0
    if not fills or len(fills) > 6000:
        return 0
    try:
        trace = page.get_texttrace()
    except Exception:  # noqa: BLE001
        return 0
    hidden = []
    shown = []  # 가려지지 않은 글 조각 (가려진 글과 같은 글이 같은 자리에 다시 쓰인 경우를 가리기 위해)
    for t in trace:
        r = fitz.Rect(t["bbox"])
        if r.is_empty or abs(r) <= 0:
            continue
        sq = t.get("seqno", -1)
        later = [fitz.Rect(x["rect"]) for x in fills if x.get("seqno", -1) > sq and fitz.Rect(x["rect"]).intersects(r)]
        font = re.sub(r"^[A-Z]{6}\+", "", t.get("font", "") or "")
        if not later:
            txt = re.sub(r"\s+", "", "".join(chr(c[0]) for c in t["chars"]))
            if txt:
                shown.append((r, txt, font))
            continue
        if any(abs(fr & r) >= 0.85 * abs(r) for fr in later):
            txt = re.sub(r"\s+", "", "".join(chr(c[0]) for c in t["chars"]))
            if txt:
                hidden.append((r, txt, font))
            continue
        # 여러 줄이 한 덩어리로 그려진 글: 줄마다 따로 본다 (0041 182쪽 - 'PIN 14- PIN 13' 줄은 상자 밖이라 보이고,
        # 그 아래 옛 설명 'The lenght of the wiring …' 은 흰 상자에 가려짐. 덩어리 전체로는 82%만 가려져 못 뺐다)
        rows: dict = {}
        for c in t["chars"]:
            cb = fitz.Rect(c[3])
            if cb.is_empty:
                continue
            rows.setdefault(round((cb.y0 + cb.y1) / 2), []).append((chr(c[0]), cb))
        for ch in rows.values():
            rr = fitz.Rect(ch[0][1])
            for _, cb in ch[1:]:
                rr |= cb
            if abs(rr) > 0 and any(abs(fr & rr) >= 0.85 * abs(rr) for fr in later):
                txt = re.sub(r"\s+", "", "".join(x for x, _ in ch))
                if txt:
                    hidden.append((rr, txt, font))
    if not hidden:
        return 0

    def cover(sr, st, sf, lst, exact=False):
        """글 조각 sr 을 같은 글·같은 글꼴의 조각들이 덮는 비율 (한 줄이 여러 조각으로 그려졌으면 합쳐서 -
        'no components can be ' + 'damaged when lifting.' : 조각 하나로는 절반만 덮여 못 뺐다, STG 0008-0010 원본 1056쪽)"""
        rs = [hr for hr, ht, hf in lst if hf == sf and hr.intersects(sr) and (ht == st if exact else (st in ht or ht in st))]
        return min(1.0, sum(abs(sr & r) for r in rs) / max(abs(sr), 1e-6)), rs

    # 1차: 조각마다 판정. 같은 글이 가려진 것과 보이는 것 둘 다 같은 자리에 있으면(고친 경고 상자의 'Warning' 제목)
    # 둘 다 빼면 보이는 제목까지 번역에서 빠진다 → 그런 조각은 위치 순서로 짝지어 가려진 쪽만 뺀다
    verdict: dict = {}
    amb: list = []
    for b in d.get("blocks", []):
        for ln in b.get("lines", []):
            for sp in ln.get("spans", []):
                st = re.sub(r"\s+", "", sp["text"])
                if not st:
                    continue
                sr = fitz.Rect(sp["bbox"])
                sf = re.sub(r"^[A-Z]{6}\+", "", sp.get("font", "") or "")
                # 같은 글이 가려진 옛 글꼴과 보이는 새 글꼴로 겹쳐 있기도 하다 → 글꼴까지 같아야 가려진 조각
                ch, hrs = cover(sr, st, sf, hidden)
                if ch < 0.6:
                    continue
                cv, vrs = cover(sr, st, sf, shown, exact=True)
                if cv >= 0.6:
                    amb.append((sp, st, sf, sr, [(r, True) for r in hrs] + [(r, False) for r in vrs]))
                else:
                    verdict[id(sp)] = True
    for sp, st, sf, sr, items in amb:
        items = sorted(items, key=lambda x: (round(x[0].y0, 1), x[0].x0))
        mates = sorted([(o_sr, k) for k, (o_sp, o_st, o_sf, o_sr, _) in enumerate(amb)
                        if o_st == st and o_sf == sf and o_sr.intersects(sr)], key=lambda x: (round(x[0].y0, 1), x[0].x0, x[1]))
        rank = next(i for i, (_, k) in enumerate(mates) if amb[k][0] is sp)
        if rank < len(items) and items[rank][1]:
            verdict[id(sp)] = True
    n = 0
    for b in d.get("blocks", []):
        for ln in b.get("lines", []):
            keep = []
            for sp in ln.get("spans", []):
                if verdict.get(id(sp)):
                    n += 1
                    continue
                keep.append(sp)
            ln["spans"] = keep
        if "lines" in b:
            b["lines"] = [ln for ln in b["lines"] if any(sp["text"].strip() for sp in ln.get("spans", []))]
            for ln in b["lines"]:  # 남은 조각에 맞춰 줄 상자 다시 계산
                r = fitz.Rect(ln["spans"][0]["bbox"])
                for sp in ln["spans"][1:]:
                    r |= fitz.Rect(sp["bbox"])
                ln["bbox"] = tuple(r)
    return n


def mark_stroked_spans(page, d: dict) -> None:
    """채움+외곽선('2 Tr')으로 굵게 보이게 그린 글자(글꼴 이름엔 Bold 가 없음)를 굵은 글씨로 표시한다.
    표시하지 않으면 'Basic requirements', 'WARNING' 같은 굵은 소제목이 번역 후 보통 글씨가 된다."""
    try:
        tr = page.get_texttrace()
    except Exception:  # noqa: BLE001
        return
    rects = [fitz.Rect(t["bbox"]) for t in tr if t.get("type") == 1 and (t.get("linewidth") or 0) > 0.05]
    if not rects:
        return
    for b in d.get("blocks", []):
        for ln in b.get("lines", []):
            for sp in ln.get("spans", []):
                if not sp["text"].strip():
                    continue
                r = fitz.Rect(sp["bbox"])
                area = max(abs(r), 1e-6)
                if any(abs(r & q) >= 0.6 * area for q in rects if q.intersects(r)):
                    sp["flags"] = sp.get("flags", 0) | 16


def _fix_wing_arrow_bullets(lines: list) -> int:
    """글꼴 이름이 감춰진(예: 'FEFF5505C43') Wingdings 의 화살표 글머리표 ➢ 는 글자 코드 0xD8 = 'Ø' 로 읽힌다.
    'Ø' 를 글머리표로 못 알아보면 기호 줄이 둘째 줄에 붙고('Ø SV and PV is above …') 첫 줄은 따로 번역돼
    같은 칸에 겹쳐 그려진다 (0009 Start-up burner 포지셔너 고장 코드 표 p.496-497).
    'Ø' 한 글자가 다른 글꼴의 영어 낱말 바로 왼쪽(같은 높이, 2.5em 이내)에 있을 때만 ➢ 로 바꾼다
    (지름 기호 'Ø 25' 는 뒤가 숫자라 해당 없음). 반환: 바꾼 수"""
    n = 0
    flat = []
    for b, ln in lines:
        if abs(ln.get("dir", (1, 0))[0] - 1.0) > 0.01:
            continue
        sps = [s for s in ln.get("spans", []) if s.get("text", "").strip()]
        if sps:
            flat.append((ln, sps))

    def _word_right(sp, cands):
        # cands: (첫 조각, 그 조각부터 줄 끝까지의 글) — 'C' + 'heck air …' 처럼 글꼴이 바뀌며 갈린 낱말도 본다
        x1, y0, y1 = sp["bbox"][2], sp["bbox"][1], sp["bbox"][3]
        size = max(sp.get("size", 1.0), 1.0)
        for nx, txt in cands:
            if nx.get("font") == sp.get("font") or not re.match(r"\s*[A-Za-z]{2,}", txt):
                continue
            nb = nx["bbox"]
            if -0.5 <= nb[0] - x1 <= 2.5 * size and abs(nb[3] - y1) <= 0.35 * size and abs(nb[1] - y0) <= 0.6 * size:
                return True
        return False

    for ln, sps in flat:
        sp = sps[0]
        if sp["text"].strip() not in ("Ø", "ø"):
            continue
        if len(sps) > 1:
            cands = [(sps[1], "".join(x["text"] for x in sps[1:]))]
        else:
            cands = [(o[1][0], "".join(x["text"] for x in o[1])) for o in flat if o[0] is not ln]
        if _word_right(sp, cands):
            sp["text"] = sp["text"].replace("Ø", "➢").replace("ø", "➢")
            n += 1
    return n


def join_bullet_lines(d: dict) -> None:
    """글머리표('➤', '•')만 따로 한 줄로 저장된 PDF: 같은 높이 바로 오른쪽 줄 앞에 붙인다.
    떨어진 채로 두면 문장의 둘째 줄이 글머리표 아래 내어쓰기로 보여 글머리표 쪽에 붙고
    ('➤ greased type.'), 첫 줄과 둘째 줄이 따로 번역돼 같은 자리에 겹쳐 그려진다."""
    lines = [(b, ln) for b in d.get("blocks", []) for ln in b.get("lines", [])]
    _fix_wing_arrow_bullets(lines)
    for b, ln in lines:
        # 기호 글꼴 글자는 표준 글자로 바꿔 본다 (Wingdings '²' = ✧ 글머리표, STG 0008-0010 SIPROTEC)
        t = "".join(_fix_span(s)["text"] for s in ln.get("spans", [])).strip()
        if not (t and BULLET_CH_RE.match(t)) or abs(ln.get("dir", (1, 0))[0] - 1.0) > 0.01:
            continue
        if t in "-–—\u2212" or "\u2460" <= t <= "\u24ff" or "\u2776" <= t <= "\u2793":
            continue  # 줄표('-' = 표의 '해당 없음')·동그라미 번호(범례 번호)는 옆 칸 글과 붙이지 않는다
        x0, y0, x1, y1 = ln["bbox"]
        size = max(max(s["size"] for s in ln["spans"]), 1.0)
        best = None
        for b2, m in lines:
            if m is ln or not m.get("spans"):
                continue
            mx0, my0, mx1, my1 = m["bbox"]
            if abs(my1 - y1) > 0.35 * size or abs(my0 - y0) > 0.6 * size:
                continue
            if (y1 - y0) > 1.6 * max(my1 - my0, 0.1):
                continue  # 여러 줄에 걸친 큰 아이콘(참고 책 그림 등)은 글머리표가 아니다 (둘째 줄에 붙으면 문장이 끊긴다)
            gap = mx0 - x1
            if -0.5 <= gap <= 2.5 * size and (best is None or gap < best[0]):
                best = (gap, b2, m)
        if best is None:
            continue
        _, b2, m = best
        m["spans"] = list(ln["spans"]) + m["spans"]
        m["bbox"] = (x0, min(y0, m["bbox"][1]), m["bbox"][2], max(y1, m["bbox"][3]))
        ln["spans"] = []
    for b in d.get("blocks", []):
        if "lines" in b:
            b["lines"] = [ln for ln in b["lines"] if ln.get("spans")]


_GARBLED_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def keep_inked_blank_spans(page, d: dict) -> int:
    """글자깨짐 쪽: 글자 코드가 공백(' ')이나 공백으로 치는 제어문자('\x1c'~'\x1f')로 깨졌는데 실제로는 숫자가 그려지는
    줄 앞 조각을 자리 글자('x')로 바꿔 남긴다. 공백으로 보고 버리면 그 줄 문구가 숫자 오른쪽부터 시작해 OCR 이 읽은
    번호('2')가 들어갈 자리가 없고, 원본 번호만 원래 크기로 남아 다른 줄 번호보다 커 보였다
    (STG 0008-0010 Franke 오일 미스트 분리기 목차 '2 Structure of safety requirements', '4 Foreseeable defective use').
    줄 맨 앞 조각(글자 2개 이하)만 보고, 그 자리를 그려 보아 잉크가 있을 때만 바꾼다. 반환: 바꾼 조각 수"""
    n = 0
    all_lns = [(ln, fitz.Rect(ln["bbox"])) for b in d.get("blocks", []) for ln in b.get("lines", [])
               if any(sp.get("text", "").strip() for sp in ln.get("spans", []))]
    for b in d.get("blocks", []):
        for ln in b.get("lines", []):
            sps = ln.get("spans", [])
            if not sps:
                continue
            sp = sps[0]
            t = sp.get("text", "")
            if not t or t.strip() or len(t) > 2:
                continue
            x0, y0, x1, y1 = sp["bbox"]
            sz = max(sp.get("size", 1.0), 1.0)
            if x1 - x0 < 0.25 * sz:
                continue
            sr = fitz.Rect(x0, y0, x1, y1)
            if any(m is not ln and abs(sr & r) > 0.2 * max(abs(sr), 1e-6) for m, r in all_lns):
                continue  # 다른 글 줄 위에 놓인 탭·공백 조각: 그 자리 잉크는 다른 글자 ('CAUTION' 상자 안 탭 → 'CAUTION U')
            w, h = x1 - x0, y1 - y0
            clip = fitz.Rect(x0 + 0.15 * w, y0 + 0.2 * h, x1 - 0.15 * w, y1 - 0.2 * h)
            if clip.is_empty:
                continue
            try:
                pm = page.get_pixmap(clip=clip, matrix=fitz.Matrix(4, 4), colorspace=fitz.csGRAY, alpha=False)
            except Exception:  # noqa: BLE001
                continue
            dark = sum(1 for v in pm.samples if v < 128)
            if dark >= 0.03 * max(1, pm.width * pm.height):
                sp["text"] = "x" * len(t)
                n += 1
    return n


def fill_garbled_control_spans(d: dict) -> int:
    """글자깨짐 쪽: 글자 코드가 모두 제어문자(\\x01~\\x1f)로 깨진 줄 조각은 글자를 지우면 빈 줄이 되어 버려졌다
    → OCR 이 읽은 글을 넣을 자리(문구)가 없어 그 줄만 번역되지 않고 원문으로 남았다
    (STG 0008-0010 Franke 오일 미스트 분리기 설명서: 'Connection', 'Technical data:', 'Has the geodetic height been kept?',
     'The result is a clean stream of air.', 'Attention:', 'dust' 등 - 같은 쪽에서 몇 글자가 우연히 '!', '3', '#' 처럼
     보이는 문자로 깨진 줄만 번역되어 쪽마다 들쭉날쭉 누락).
    제어문자 2개 이상인 조각은 제어문자를 자리 글자('x')로 바꿔 문구로 남긴다 (글 내용은 어차피 OCR 로 다시 읽는다.
    OCR 이 아무것도 못 읽으면 빈 글 → 원본 글자 그대로). 반환: 바꾼 조각 수"""
    n = 0
    for b in d.get("blocks", []):
        for ln in b.get("lines", []):
            sps = [sp for sp in ln.get("spans", []) if sp.get("text", "").strip()]
            # 줄 앞의 글머리표('•' Symbol, '-' TimesNewRoman)도 제어문자 한 글자로 깨져 지워졌다 → 항목 구분이 없어
            # 목록 줄들이 한 문단으로 합쳐지고('ambient temperatures dust soiling height of installation',
            # '• Switch off … • Unscrew …' 가 한 덩어리로 작게) 번역됐다. 본문과 다른 글꼴의 한 글자 + 띄운 글 조각이면
            # 글머리표('•')로 바꿔 둔다 (원래 글머리표 글자는 그대로 남고 뒤 글만 항목으로 번역)
            if (len(sps) >= 2 and len(sps[0]["text"].strip()) == 1 and _GARBLED_CTRL_RE.match(sps[0]["text"].strip())
                    and sps[0].get("font") != sps[1].get("font")
                    and sps[0]["bbox"][2] - sps[0]["bbox"][0] <= 1.0 * max(sps[0].get("size", 1.0), 1.0)
                    and sps[1]["bbox"][0] - sps[0]["bbox"][2] >= 0.4 * max(sps[1].get("size", 1.0), 1.0)):
                sps[0]["text"] = "\u2022"
                # 글머리표와 글 사이의 탭·공백 조각은 뺀다 (항목 글 상자가 탭 자리부터 시작해 번역문이 왼쪽으로 밀리지 않게)
                k0 = next(i for i, sp in enumerate(ln["spans"]) if sp is sps[0])
                ln["spans"] = ln["spans"][:k0 + 1] + [sp for sp in ln["spans"][k0 + 1:]
                                                      if sp.get("text", "").strip() or sp["bbox"][0] >= sps[1]["bbox"][0]]
                n += 1
    # 글머리표만 따로 한 줄로 저장된 경우: 같은 높이 바로 오른쪽(글자 0.4~2.5개 띄움)에 다른 글꼴의 글 줄이 있으면 글머리표
    lns = [ln for b in d.get("blocks", []) for ln in b.get("lines", [])]
    for ln in lns:
        sps = [sp for sp in ln.get("spans", []) if sp.get("text", "").strip()]
        if len(sps) != 1 or len(sps[0]["text"].strip()) != 1 or not _GARBLED_CTRL_RE.match(sps[0]["text"].strip()):
            continue
        bx0, by0, bx1, by1 = sps[0]["bbox"]
        sz = max(sps[0].get("size", 1.0), 1.0)
        if bx1 - bx0 > 1.0 * sz:
            continue
        for m in lns:
            if m is ln or not m.get("spans"):
                continue
            ms = [sp for sp in m["spans"] if sp.get("text", "").strip()]
            if not ms or ms[0].get("font") == sps[0].get("font") or len(ms[0]["text"].strip()) < 2:
                continue
            mx0, my0, mx1, my1 = m["bbox"]
            if abs(my1 - by1) <= 0.45 * sz and 0.4 * sz <= mx0 - bx1 <= 2.5 * sz:
                sps[0]["text"] = "\u2022"
                n += 1
                break
    for b in d.get("blocks", []):
        for ln in b.get("lines", []):
            for sp in ln.get("spans", []):
                t = sp.get("text", "")
                if len(_GARBLED_CTRL_RE.findall(t)) >= 2:
                    sp["text"] = re.sub(r"[\x00-\x1f]", "x", t)
                    n += 1
    return n


def join_garbled_fragments(d: dict) -> int:
    """글자깨짐 쪽: 같은 기준선에서 서로 겹치거나 맞닿은 줄 조각을 한 줄로 잇는다. 반환: 이은 수.
    깨진 Type3 글꼴은 글자 폭이 모두 1em 으로 적혀 있어(실제 위치는 따로 지정) 글자 상자가 다음 조각과 겹치고,
    한 줄이 5~7 조각으로 나뉜다(FHS 0057 SKF 선언서) → 조각마다 따로 번역돼 좁은 칸에 아주 작은 글씨로 들어간다.
    글자 내용은 어차피 OCR 로 다시 읽으므로 위치만 잇는다. 떨어진 칸(간격 0.5em 넘음)은 잇지 않는다"""
    items = []
    for bi, b in enumerate(d.get("blocks", [])):
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", []):
            sp = [s for s in ln.get("spans", []) if s.get("text", "").strip()]
            if not sp or tuple(round(v, 2) for v in ln.get("dir", (1, 0))) != (1.0, 0.0):
                continue
            items.append([bi, ln, sp[0]["origin"][1], max(s["size"] for s in sp)])
    items.sort(key=lambda t: (round(t[2], 0), t[1]["bbox"][0]))
    gone = set()
    n = 0
    for i, (bi, ln, oy, sz) in enumerate(items):
        if id(ln) in gone:
            continue
        for bj, ln2, oy2, sz2 in items[i + 1:]:
            if id(ln2) in gone:
                continue
            if abs(oy2 - oy) > 0.25 * max(sz, sz2) or abs(sz2 - sz) > 0.15 * sz:
                continue
            if ln2["bbox"][0] < ln["bbox"][0] or ln2["bbox"][0] > ln["bbox"][2] + 0.5 * sz:
                continue
            ln["spans"] = ln["spans"] + ln2["spans"]
            ln["bbox"] = (ln["bbox"][0], min(ln["bbox"][1], ln2["bbox"][1]),
                          max(ln["bbox"][2], ln2["bbox"][2]), max(ln["bbox"][3], ln2["bbox"][3]))
            gone.add(id(ln2))
            n += 1
    if gone:
        for b in d.get("blocks", []):
            if b.get("type") == 0:
                b["lines"] = [ln for ln in b.get("lines", []) if id(ln) not in gone]
        d["blocks"] = [b for b in d.get("blocks", []) if b.get("type") != 0 or b.get("lines")]
    # 한 줄 안에서 서로 겹친 같은 글꼴 조각(1em 글자 폭 때문)도 한 조각으로: 겹친 조각은 뒤에서 따로 끊겨
    # 'Tab' + 'le of contents' 처럼 낱말 중간이 갈라진다
    for b in d.get("blocks", []):
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", []):
            out = []
            for sp in ln.get("spans", []):
                pv = out[-1] if out else None
                if (pv is not None and pv.get("font") == sp.get("font") and abs(pv["size"] - sp["size"]) < 0.1
                        and pv.get("flags") == sp.get("flags") and pv.get("color") == sp.get("color")
                        and sp["bbox"][0] <= pv["bbox"][2] + 0.5 * sp["size"]):
                    pv["text"] = pv["text"] + sp["text"]
                    pv["bbox"] = (min(pv["bbox"][0], sp["bbox"][0]), min(pv["bbox"][1], sp["bbox"][1]),
                                  max(pv["bbox"][2], sp["bbox"][2]), max(pv["bbox"][3], sp["bbox"][3]))
                    n += 1
                    continue
                out.append(dict(sp))
            ln["spans"] = out
    return n


# 글자 코드가 엉뚱하게 저장된 기호 글꼴의 글자 → 모양을 그려 비교할 후보 글자
_GLYPH_CANDS = "°•■□▪≤≥<>±×µΩΔ∅→←·–−%[]{}|ΨΣΦ∫^~®©™√∞≈≠‰†‡§¶αβγδεθλπστφω"
_GLYPH_REF: dict = {}
_GLYPH_CACHE: dict = {}
_GLYPH_N = 24


def _ink_box(samples: bytes, w: int, h: int, n: int):
    """회색조/색 픽셀 → 잉크(어두운 점) 상자 (x0, y0, x1, y1) 또는 None"""
    xs0, ys0, xs1, ys1 = w, h, -1, -1
    for y in range(h):
        row = samples[y * w * n:(y + 1) * w * n:n]
        idx = [i for i, v in enumerate(row) if v < 140]
        if idx:
            xs0, xs1 = min(xs0, idx[0]), max(xs1, idx[-1])
            ys0, ys1 = min(ys0, y), max(ys1, y)
    return None if xs1 < 0 else (xs0, ys0, xs1 + 1, ys1 + 1)


def _glyph_sig(pix, base_y: float, size_px: float):
    """잉크 모양 서명: (24x24 이진 그림, 가로세로 비, 위·아래 끝의 기준선 대비 높이(글자 크기 단위), 높이)"""
    n = pix.n
    s = pix.samples
    bx = _ink_box(s, pix.width, pix.height, n)
    if bx is None:
        return None
    x0, y0, x1, y1 = bx
    bw, bh = x1 - x0, y1 - y0
    side = max(bw, bh, 1)
    grid = [0] * (_GLYPH_N * _GLYPH_N)
    grid2 = [0] * (_GLYPH_N * _GLYPH_N)  # 가로·세로를 따로 늘려 맞춘 모양 (글꼴마다 다른 납작함 무시: KSB '≥')
    ox, oy = (side - bw) / 2.0, (side - bh) / 2.0
    for gy in range(_GLYPH_N):
        for gx in range(_GLYPH_N):
            px = int(x0 - ox + (gx + 0.5) * side / _GLYPH_N)
            py = int(y0 - oy + (gy + 0.5) * side / _GLYPH_N)
            if x0 <= px < x1 and y0 <= py < y1 and s[(py * pix.width + px) * n] < 140:
                grid[gy * _GLYPH_N + gx] = 1
            px = int(x0 + (gx + 0.5) * bw / _GLYPH_N)
            py = int(y0 + (gy + 0.5) * bh / _GLYPH_N)
            if s[(py * pix.width + px) * n] < 140:
                grid2[gy * _GLYPH_N + gx] = 1
    return (grid, bw / max(bh, 1), (base_y - y0) / size_px, (base_y - y1) / size_px, bh / size_px, grid2)


def _dilate(g: list) -> list:
    N = _GLYPH_N
    out = list(g)
    for y in range(N):
        for x in range(N):
            if g[y * N + x]:
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        yy, xx = y + dy, x + dx
                        if 0 <= yy < N and 0 <= xx < N:
                            out[yy * N + xx] = 1
    return out


def _glyph_refs() -> dict:
    """후보 글자를 기본 글꼴로 그린 모양 서명 (한 번만 계산)"""
    if _GLYPH_REF:
        return _GLYPH_REF
    fonts = []
    for fn in ("helv", "symb", "zadb", "cjk"):
        try:
            fonts.append((fn, fitz.Font(fn)))
        except Exception:  # noqa: BLE001
            pass
    S = 60.0
    for ch in _GLYPH_CANDS:
        for fn, f in fonts:
            if not f.has_glyph(ord(ch)):
                continue
            try:
                doc = fitz.open()
                pg = doc.new_page(width=S * 2, height=S * 2)
                tw = fitz.TextWriter(pg.rect)
                tw.append(fitz.Point(S * 0.5, S * 1.3), ch, font=f, fontsize=S)
                tw.write_text(pg)
                pix = pg.get_pixmap(clip=fitz.Rect(0, 0, S * 2, S * 2), colorspace=fitz.csGRAY)
                sig = _glyph_sig(pix, S * 1.3, S)
                doc.close()
            except Exception:  # noqa: BLE001
                sig = None
            if sig is not None:
                _GLYPH_REF[ch] = sig
                break
    return _GLYPH_REF


def _match_glyph(sig) -> tuple:
    """모양 서명 → (가장 닮은 글자, 점수, 둘째 점수)"""
    best = []
    for ch, ref in _glyph_refs().items():
        ious = []
        for a, b in ((sig[0], ref[0]), (sig[5], ref[5])):
            # 획 굵기가 달라도 같은 모양이면 맞게: 한 칸 번진 상대 모양 안에 드는 비율(양쪽)의 조화 평균
            da, db = _dilate(a), _dilate(b)
            na, nb = sum(a) or 1, sum(b) or 1
            prec = sum(1 for p, q in zip(a, db) if p and q) / na
            rec = sum(1 for p, q in zip(b, da) if p and q) / nb
            inter = sum(1 for p, q in zip(a, b) if p and q)
            union = sum(1 for p, q in zip(a, b) if p or q) or 1
            # (번진 비교만 쓰면 '•' 와 '▪' 처럼 모서리만 다른 글자를 못 가른다 → 그대로 겹친 비율과 반반)
            ious.append(0.5 * inter / union + 0.5 * 2 * prec * rec / max(prec + rec, 1e-6))
        iou = max(ious[0], ious[1] - 0.05)
        dens = abs(sum(sig[5]) - sum(ref[5])) / float(_GLYPH_N * _GLYPH_N)  # 잉크 비율 ('■' 꽉 참 ↔ '≥' 획)
        pen = (0.35 * min(abs(sig[2] - ref[2]), 1.0) + 0.35 * min(abs(sig[3] - ref[3]), 1.0)
               + 0.08 * min(abs(sig[1] - ref[1]) / max(ref[1], 0.2), 1.0) + 0.4 * dens)
        best.append((iou - pen, ch))
    best.sort(reverse=True)
    if not best:
        return "", 0.0, 0.0
    # 둘째 후보가 같은 무리(글머리표 •▪·, 줄표 –−)면 차이가 작아도 첫째로 정한다
    fam = ("•▪·●", "–−-", "≥≧", "≤≦")
    k = 1
    while k < len(best) and any(best[0][1] in f and best[k][1] in f for f in fam):
        k += 1
    return best[0][1], best[0][0], (best[k][0] if k < len(best) else 0.0)


_ODD_SYMBOL_CH_RE = re.compile(r"[-Ͱ-Ͽ∀-⋿\[\]{}|^~]")


def fix_remapped_symbol_glyphs(page, d: dict) -> int:
    """글자 코드가 엉뚱하게 저장된 기호 글꼴 바로잡기 (KSB 형식 책자 0043 p.19~26: Interleaf 에서 만든 PDF).
    기호 하나만 따로 찍힌 글꼴(TT1C2o00 등)에서 '>' 가 '[' 로, '<' 가 'Ψ' 로, '≥' 가 '∫' 로, '≤'·'°'·'•'·'■' 가
    사용자 정의 영역 글자(U+F8E8 등)로 나온다 → 번역하면 기호가 빠지거나 엉뚱한 글자로 찍혔다 ('DN ≤ 25' → 'DN  25').
    그 글자의 실제 모양을 그려 기본 글꼴의 후보 글자와 비교해 같은 모양의 글자로 바꾼다.
    또 같은 글꼴의 '-' 두 개를 겹쳐 찍은 줄표('EN 558--1', '--10 °C')는 '–' 한 글자로 바꾼다. 반환: 바꾼 글자 수"""
    blocks = [b for b in d.get("blocks", []) if b.get("type") == 0]
    spans = [(ln, sp) for b in blocks for ln in b["lines"] for sp in ln["spans"]]
    odd = []
    for ln, sp in spans:
        t = sp["text"].strip()
        if not t:
            continue
        if "--" in sp["text"]:
            odd.append(sp)
            continue
        if not (len(t) <= 2 and _ODD_SYMBOL_CH_RE.search(t)):
            continue
        fl = (sp.get("font") or "").lower()
        if any(k in fl for k in ("wingding", "dingbat", "webding", "zapf")):
            continue  # 알려진 기호 글꼴은 따로 처리 (_fix_span)
        if fl.split("+")[-1] in ("symbol", "symbolmt", "symbol-regular") and all(
                0xF000 <= ord(c) <= 0xF0FF or c.isascii() for c in t):
            continue
        others = [o for o in ln["spans"] if o is not sp and o["text"].strip()]
        if not others or all(o.get("font") == sp.get("font") for o in others):
            if not any(0xE000 <= ord(c) <= 0xF8FF for c in t):
                continue  # 같은 글꼴 글 사이의 진짜 '[' · '|' (기호만 다른 글꼴로 찍힌 경우만 본다)
        odd.append(sp)
    if not odd:
        return 0
    try:
        raw = page.get_text("rawdict", flags=TEXT_FLAGS)
    except Exception:  # noqa: BLE001
        return 0
    chars: dict = {}
    for b in raw.get("blocks", []):
        for ln in b.get("lines", []) if b.get("type") == 0 else []:
            for sp in ln["spans"]:
                chars[tuple(round(v, 1) for v in sp["bbox"])] = sp.get("chars", [])
    n_fix = 0
    for sp in odd:
        cs = chars.get(tuple(round(v, 1) for v in sp["bbox"]))
        t = sp["text"]
        if not cs or len(cs) != len(t):
            continue
        out = list(t)
        if "--" in t:
            for i in range(len(t) - 1):
                if t[i] == "-" and t[i + 1] == "-" and out[i] == "-":
                    a, b2 = cs[i]["bbox"], cs[i + 1]["bbox"]
                    wa = max(a[2] - a[0], 0.1)
                    if b2[0] < a[2] - 0.3 * wa:  # 둘째 '-' 가 첫째와 겹침 = 한 줄표
                        out[i], out[i + 1] = "–", ""
                        n_fix += 1
            sp["text"] = "".join(out)
            continue
        fkey = (sp.get("font") or "").split("+")[-1]
        for i, c in enumerate(t):
            if c.isspace():
                continue
            key = (id(page.parent), fkey, c)
            if key not in _GLYPH_CACHE:
                ch = ""
                try:
                    cb = fitz.Rect(cs[i]["bbox"])
                    oy = cs[i]["origin"][1]
                    size = max(sp["size"], 1.0)
                    zoom = 60.0 / size
                    clip = fitz.Rect(cb.x0, oy - 1.05 * size, max(cb.x1, cb.x0 + 0.3), oy + 0.35 * size)
                    pix = page.get_pixmap(clip=clip, matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csGRAY)
                    sig = _glyph_sig(pix, (oy - clip.y0) * zoom, 60.0)
                    if sig is not None:
                        m, sc, sc2 = _match_glyph(sig)
                        if sc >= 0.5 and sc - sc2 >= 0.05:
                            ch = m
                except Exception:  # noqa: BLE001
                    ch = ""
                _GLYPH_CACHE[key] = ch
            ch = _GLYPH_CACHE[key]
            if ch and ch != c:
                out[i] = ch
                n_fix += 1
        sp["text"] = "".join(out)
    return n_fix


# ---- 글자 코드표(ToUnicode) 없이 넣은 Type0 글꼴 풀기 ----
# WIKA 데이터시트(STG 0008-0010 압력계 160~163쪽): 같은 HelveticaWorld 글꼴이 '코드표 있는 글꼴'과 '코드표 없는
# Identity-H 글꼴' 두 벌로 들어 있다. 뒤쪽으로 찍힌 글('for contents measurement and filter monitoring',
# '¹·ÄƑ º»Æ»Ä…', 머리말 'º·Ê· É¾»»Ê')은 추출하면 글자 번호(GID)가 그대로 나와 엉터리 글자가 되고, 번역문에 섞이거나
# 줄째 영어로 남았다. 글자 모양(윤곽선 좌표)은 같은 글꼴이므로 같은 쪽·이웃 쪽의 코드표 있는 글꼴 글자와 모양을
# 맞춰 원래 글자를 정확히 되찾는다 (OCR 보다 정확). 모양 짝이 없는 글자는 같은 글꼴 안의 알파벳·숫자 순서
# (GID 가 a~z 차례로 붙음), 문서 낱말(fi/fl/ff 합자), 그린 모양(■ · ≤)으로 채운다. 끝내 못 푼 글자가 있는 조각은
# 그대로 두고(문구는 '글자 인코딩 깨짐 → 원문 유지') 엉터리 글자를 번역문에 넣지 않는다.
_CID_TT_CACHE: dict = {}
_CID_REF_CACHE: dict = {}
_CID_DEC_CACHE: dict = {}
_CID_LIGATURES = ("fi", "fl", "ff", "ffi", "ffl")
# 합자 낱말 맞추기의 기본 낱말 (문서 둘레에 그 낱말이 코드표 있는 글꼴로 한 번도 안 나올 때)
_CID_BASE_WORDS = set("""effect effects effective efficiency efficient different difference differential office offer off
sufficient affect affected buffer coefficient diffuser staff stiff stuffing flow flows flowing flange flanges fluid fluids
filter filters filtering field fields final finally first fire fix fixed fitted fitting fittings file files figure fill
filled filling flat flexible float flush flushing flame floor profile specific specified specification specifications
certificate certificates certified modification modifications classification identification confirm configuration
define defined definition notification verification satisfied qualified inflow outflow overflow reflect conflict
influence fine finish finished firm fluctuating flammable inflammable deflection deflect flash flushed suffix prefix
traffic official benefit benefits magnifying amplifier""".split())


def _cid_unmapped_fonts(page) -> dict:
    """코드표(ToUnicode) 없이 Identity 로 넣은 Type0 글꼴 {글꼴 이름(접두어 뺀): [xref, ...]}"""
    doc = page.parent
    out: dict = {}
    try:
        for f in page.get_fonts(full=True):
            xref, typ, base, enc = f[0], f[2], f[3], f[5]
            if typ != "Type0" or "Identity" not in (enc or ""):
                continue
            if doc.xref_get_key(xref, "ToUnicode")[0] != "null":
                continue
            fl = (base or "").lower()
            if any(k in fl for k in ("wingding", "webding", "dingbat", "zapf", "symbol", "math", "icon")):
                continue  # 기호·아이콘 글꼴은 글자가 아니다 (아이콘 처리 그대로)
            out.setdefault((base or "").split("+")[-1], []).append(xref)
    except Exception:  # noqa: BLE001
        return {}
    return out


def _cid_tt(doc, xref):
    """글꼴 파일(TrueType 윤곽선 'glyf' 있는 것만) - 문서·글꼴별로 한 번만 읽는다"""
    key = (id(doc), xref)
    if key not in _CID_TT_CACHE:
        tt = None
        try:
            import io
            from fontTools.ttLib import TTFont
            buf = doc.extract_font(xref)[3]
            if buf:
                tt = TTFont(io.BytesIO(buf), lazy=True)
                if "glyf" not in tt:
                    tt = None
        except Exception:  # noqa: BLE001
            tt = None
        _CID_TT_CACHE[key] = tt
    return _CID_TT_CACHE[key]


def _cid_outline(tt, gid: int):
    """글자 윤곽선 서명 (좌표·윤곽 끝 번호). 빈 글자(띄어쓰기)는 'empty', 없는 번호는 None"""
    try:
        order = tt.getGlyphOrder()
        if not 0 <= gid < len(order):
            return None
        glyf = tt["glyf"]
        g = glyf[order[gid]]
        if g.numberOfContours == 0:
            return "empty"
        c, e, _ = g.getCoordinates(glyf)
        xs, ys = [p[0] for p in c], [p[1] for p in c]
        if not xs or max(xs) == min(xs) or max(ys) == min(ys):
            return "empty"  # 넓이 없는 윤곽(점 하나) = 좁은 띄어쓰기 (Elmo Rietschle 'G-BH1 | G-BH9')
        return (tuple(c), tuple(e))
    except Exception:  # noqa: BLE001
        return None


def _cid_advance_ok(tt, gid: int, size: float, width: float) -> bool:
    """추출한 글자 폭이 글꼴의 글자 폭과 맞는지 (같은 이름 다른 글꼴의 같은 번호를 잘못 짝짓지 않게)"""
    try:
        adv = tt["hmtx"][tt.getGlyphOrder()[gid]][0]
        upem = tt["head"].unitsPerEm or 1000
        want = adv * size / upem
        return abs(want - width) <= max(0.12 * want, 0.25)
    except Exception:  # noqa: BLE001
        return False


def _cid_refs(doc, pno: int) -> dict:
    """글자 모양 → 글자 후보 {윤곽선 서명: {글자}}: 이 쪽과 앞뒤 3쪽의 코드표 있는 글꼴로 찍힌 글자에서 모은다"""
    st = _CID_REF_CACHE.setdefault(id(doc), {"pages": set(), "ref": {}, "words": set()})
    for q in range(max(0, pno - 3), min(len(doc), pno + 4)):
        if q in st["pages"]:
            continue
        st["pages"].add(q)
        try:
            pg = doc[q]
            fonts = pg.get_fonts(full=True)
            bad = {x for xs in _cid_unmapped_fonts(pg).values() for x in xs}
            trace = pg.get_texttrace()
        except Exception:  # noqa: BLE001
            continue
        for t in trace:
            chs = [c for c in t.get("chars", ()) if c[0] != 0xFFFD and c[0] >= 32]
            if not chs:
                continue
            st["words"].update(w.lower() for w in re.findall(r"[A-Za-z]{3,}", "".join(chr(c[0]) for c in t["chars"]
                                                                                  if c[0] != 0xFFFD)))
            size = t.get("size") or 0
            for f in fonts:
                if (f[3] or "").split("+")[-1] != t.get("font") or f[0] in bad:
                    continue
                tt = _cid_tt(doc, f[0])
                if tt is None:
                    continue
                for c in chs:
                    u, g, bb = c[0], c[1], c[3]
                    if not _cid_advance_ok(tt, g, size, bb[2] - bb[0]):
                        continue
                    s = _cid_outline(tt, g)
                    if s and s != "empty":
                        st["ref"].setdefault(s, set()).add(chr(u))
    return st["ref"]


def _cid_char_class(ch: str) -> str:
    if len(ch) != 1:
        return ""
    return "l" if "a" <= ch <= "z" else "u" if "A" <= ch <= "Z" else "d" if "0" <= ch <= "9" else ""


def _cid_fill_runs(dec: dict, gids: set) -> None:
    """모양 짝이 없는 글자: 같은 글꼴 안 알파벳·숫자 차례(GID 연속)로 채운다 ('v'=204, 'x'=206 → 205='w')"""
    for _ in range(3):
        changed = False
        for g in sorted(gids - set(dec)):
            lo = next((k for k in range(1, 7) if _cid_char_class(dec.get(g - k, ""))), None)
            hi = next((k for k in range(1, 7) if _cid_char_class(dec.get(g + k, ""))), None)
            guess = None
            if lo and hi:
                a, b = dec[g - lo], dec[g + hi]
                if _cid_char_class(a) == _cid_char_class(b) and ord(b) - ord(a) == lo + hi:
                    guess = chr(ord(a) + lo)
            elif lo and _cid_char_class(dec.get(g - lo - 1, "")) == _cid_char_class(dec[g - lo]) \
                    and ord(dec[g - lo]) - ord(dec[g - lo - 1]) == 1:
                guess = chr(ord(dec[g - lo]) + lo)
                if _cid_char_class(guess) != _cid_char_class(dec[g - lo]):
                    guess = None
            elif hi and _cid_char_class(dec.get(g + hi + 1, "")) == _cid_char_class(dec[g + hi]) \
                    and ord(dec[g + hi + 1]) - ord(dec[g + hi]) == 1:
                guess = chr(ord(dec[g + hi]) - hi)
                if _cid_char_class(guess) != _cid_char_class(dec[g + hi]):
                    guess = None
            if guess:
                dec[g] = guess
                changed = True
        if not changed:
            break


def _cid_shape_char(page, inst) -> str:
    """그린 모양으로 기호 찾기 (■ · ≤ 등). inst = (글자 상자, 기준선 y, 크기)"""
    try:
        cb, oy, size = inst
        size = max(size, 1.0)
        zoom = 60.0 / size
        clip = fitz.Rect(cb[0], oy - 1.05 * size, max(cb[2], cb[0] + 0.3), oy + 0.35 * size)
        pix = page.get_pixmap(clip=clip, matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csGRAY)
        sig = _glyph_sig(pix, (oy - clip.y0) * zoom, 60.0)
        if sig is None:
            return ""
        m, sc, sc2 = _match_glyph(sig)
        return m if sc >= 0.5 and sc - sc2 >= 0.05 else ""
    except Exception:  # noqa: BLE001
        return ""


def _cid_decoder(page, name: str, xrefs: list, trace: list) -> tuple[dict, set]:
    """코드표 없는 글꼴 하나의 풀이표 {원래 추출 글자(chr(GID)): 글자} 와 이 쪽에서 그 글꼴로 찍힌 GID 모음"""
    doc = page.parent
    used: set = set()
    inst: dict = {}
    for t in trace:
        if t.get("font") != name:
            continue
        for c in t.get("chars", ()):
            if c[0] == 0xFFFD:
                used.add(c[1])
                inst.setdefault(c[1], (c[3], c[2][1], t.get("size") or 0))
    if not used:
        return {}, used
    ref = _cid_refs(doc, page.number)
    words = _CID_REF_CACHE.get(id(doc), {}).get("words", set()) | _CID_BASE_WORDS
    tts = [tt for tt in (_cid_tt(doc, x) for x in xrefs) if tt is not None]
    if not tts:
        return {}, used
    tt = tts[0]
    key = (id(doc), xrefs[0])
    dec: dict = dict(_CID_DEC_CACHE.get(key, {}))
    for g in used - set(dec):
        s = _cid_outline(tt, g)
        if s == "empty":
            dec[g] = " "
        elif s in ref and len(ref[s]) == 1:
            dec[g] = next(iter(ref[s]))
    _cid_fill_runs(dec, used)
    # 합자(fi·fl·ff): 이 글자가 낀 낱말을 문서 낱말과 맞춰 본다 ('Ű'+'lter' → 'filter')
    seqs = ["".join(chr(c[1]) for c in t.get("chars", ()) if c[0] == 0xFFFD) for t in trace if t.get("font") == name]
    for g in sorted(used - set(dec)):
        ctx = [w for s in seqs for w in re.findall(r"\S+", "".join(dec.get(ord(ch), "\x00") if ord(ch) != g else "\x01"
                                                                for ch in s)) if "\x01" in w]
        if ctx and all(re.search(r"[A-Za-z]\x01|\x01[A-Za-z]", w) for w in ctx):
            score = {}
            for lig in _CID_LIGATURES:
                n = 0
                for w in ctx:
                    core = re.sub(r"[^A-Za-z\x01\x00]", "", w).lower()
                    pat = "".join(lig if ch == "\x01" else "[a-z]" if ch == "\x00" else re.escape(ch) for ch in core)
                    ln_ = len(core) - 1 + len(lig)
                    if any(len(x) == ln_ and re.fullmatch(pat, x) for x in words):
                        n += 1
                score[lig] = n
            best = sorted(score.items(), key=lambda kv: -kv[1])
            if best and best[0][1] > 0 and (len(best) < 2 or best[0][1] > best[1][1]):
                dec[g] = best[0][0]
            continue  # 낱말 속 글자는 모양 비교로 정하지 않는다 ('Certiﬁcates' 의 합자가 'δ' 로 잡히던 문제)
        ch = _cid_shape_char(page, inst[g]) if g in inst else ""
        if ch:
            dec[g] = ch
    _CID_DEC_CACHE[key] = {g: v for g, v in dec.items()}
    return {chr(g): v for g, v in dec.items()}, used


def decode_unmapped_cid_spans(page, d: dict) -> int:
    """코드표 없이 넣은 Type0 글꼴로 찍힌 조각의 글자를 원래 글자로 바꾼다 (위 설명). 반환: 바꾼 조각 수"""
    um = _cid_unmapped_fonts(page)
    if not um:
        return 0
    try:
        trace = page.get_texttrace()
    except Exception:  # noqa: BLE001
        return 0
    decs = {name: _cid_decoder(page, name, xrefs, trace) for name, xrefs in um.items()}
    # 같은 글꼴 가족(HelveticaWorld Regular/Bold)은 글자 번호(GID) 차례가 같다: 겹치는 글자가 모두 같으면
    # 한쪽에서 못 푼 글자를 다른 쪽 풀이로 채운다 (굵은 'Temperature effect' 의 'T'·'ff' - 본문 글꼴에서 풀림)
    for name, (dec, used) in decs.items():
        miss = {chr(g) for g in used} - set(dec)
        if not miss:
            continue
        for other, (dec2, _u2) in decs.items():
            if other == name or other.split("-")[0] != name.split("-")[0]:
                continue
            both = set(dec) & set(dec2)
            if len(both) >= 5 and all(dec[c] == dec2[c] for c in both):
                tmp = {ord(c): v for c, v in dec2.items()}
                _cid_fill_runs(tmp, {ord(c) for c in miss})  # (다른 글꼴의 알파벳 차례로도 채운다)
                for c in miss:
                    if ord(c) in tmp:
                        dec[c] = tmp[ord(c)]
    n = 0
    for name, (dec, used) in decs.items():
        if not used:
            continue
        usedc = {chr(g) for g in used}
        for b in d.get("blocks", []):
            for ln in b.get("lines", []) if b.get("type") == 0 else []:
                for sp in ln["spans"]:
                    if (sp.get("font") or "").split("+")[-1] != name:
                        continue
                    t = sp.get("text") or ""
                    core = [c for c in t if not c.isspace() or c in usedc]
                    if not core or sum(1 for c in core if c in usedc) < 0.8 * len(core):
                        continue
                    if not all(c in dec or (c.isspace() and c not in usedc) for c in t):
                        sp["_cid_undecoded"] = True  # 끝내 못 푼 글자 → 원문 유지 (엉터리 글자를 번역하지 않게)
                        continue
                    sp["text"] = "".join(dec.get(c, c) for c in t)
                    n += 1
    return n


# 쪽 번호 숫자가 기호 한 글자로 추출되고 전체 쪽 수는 글자층에 없는 바닥글 ('[ Page $ of' - 화면엔 '[ Page 2 of 14 ]',
# STG 0008-0010 2173~2202쪽): 번역하면 다시 그린 '$' 와 그려진 숫자가 겹치고 6.5pt 로 줄었다 → 원문 유지
_BROKEN_PAGE_NO_RE = re.compile(r"\s*\[?\s*Page\s+[^\w\s]\s+of\s*\]?\s*$")
_GID_SHIFT = 29  # 표준 TrueType 글자 차례: GID 3 = 공백(U+0020) … GID 97 = '~'(U+007E)


def _gid_shift_decode(t: str) -> str:
    return "".join(chr(ord(c) + _GID_SHIFT) if 3 <= ord(c) <= 0x61 else c for c in t)


def decode_shifted_gid_spans(d: dict) -> int:
    """글자 번호(GID)가 그대로 나오는 글꼴('ArialUnicodeMS-KSCms-UHC' Identity-H, 코드표 없음): 추출 글이 29칸 밀려
    '3UHVVXUH\x03WUDQVPLWWHU' (= 'Pressure transmitter') 처럼 나온다 (STG 0008-0010 2573·2707·2708쪽 Siemens 그림 라벨).
    외국어로 판정돼 원문으로 남았다 → 글꼴마다 쪽 안의 조각을 모두 29칸 당겨 보고, 영어 낱말이 되면 그 글꼴 조각을 모두 바꾼다.
    (소문자 a~z 는 GID 로 'D'~']' 가 되므로 밀린 글에는 소문자가 없다.) 반환: 바꾼 조각 수"""
    from engines.lang_engine import _en_known
    by_font: dict = {}
    for b in d.get("blocks", []):
        for ln in b.get("lines", []) if b.get("type") == 0 else []:
            for sp in ln["spans"]:
                t = sp.get("text") or ""
                if t.strip(" \x03"):
                    by_font.setdefault((sp.get("font") or "").split("+")[-1], []).append(sp)
    n = 0
    for _name, sps in by_font.items():
        sps = [sp for sp in sps if not re.search(r"[a-z]", sp["text"]) and all(ord(c) <= 0x61 for c in sp["text"])]
        texts = [sp["text"] for sp in sps]
        dec_words = [w for t in texts for w in re.findall(r"[A-Za-z]{3,}", _gid_shift_decode(t))]
        org_words = [w for t in texts for w in re.findall(r"[A-Za-z]{3,}", t)]
        if len(dec_words) < 2:
            continue
        k_dec = sum(1 for w in dec_words if _en_known(w))
        k_org = sum(1 for w in org_words if _en_known(w))
        if k_dec < 0.6 * len(dec_words) or k_dec < 2 or k_org > 0.3 * max(len(org_words), 1):
            continue
        for sp in sps:
            sp["text"] = _gid_shift_decode(sp["text"])
            n += 1
    return n


NAMEPLATE_TOKEN_RE = re.compile(r"(?i)\b(?:rpm|1/min|kw|hz|bar|m³/h|m3/h|ip\s?\d\d|s/?n|sn|id|po|serial|"
                                r"mat\.?\s*no|fabr\.?-?nr|year|jahr|typ|type|code|eff\.|cos\s*φ?|ins\.?\s*cl|°c)\b")


KO_BILINGUAL_KEEP = "영한 병기: 원문에 이미 한글 번역이 있음 → 원문 유지"
KO_POLISH_NOTE = "제조사 한글에 영어 낱말이 섞임 → 매끄러운 한글로 다듬음"


def _hangul_unit(u) -> bool:
    # 영어 원문에는 한글이 없다 → 한글 글자 3개 이상이면 제조사가 쓴 한글 ('… main fuel line 과 flame scanner 를 위한 …')
    return len(re.findall(r"[가-힣]", u.text or "")) >= 3


_KO_SENT_END_RE = re.compile(r"(?:[.!?:。]|다)[\"”’)]*\s*$")


def _en_prose_unit(u) -> bool:
    # 한글 없는 영어 문장 (소문자 낱말 5개 이상)
    return not re.search(r"[가-힣]", u.text or "") and len(re.findall(r"\b[a-z]{3,}\b", u.text or "")) >= 5


def korean_bilingual_page(units: list) -> bool:
    """영어 문장과 제조사 한글 문장이 함께 있는 쪽 (영·한 병기). 한글로만 된 쪽(국내 제조사 한글 카탈로그
    'PP3 시리즈' 0009 536~538쪽)은 아니다 → 그 쪽 한글은 손대지 않고 원문 유지."""
    return (any(_en_prose_unit(u) for u in units if not u.rotated)
            and any(_hangul_unit(u) for u in units if not u.rotated))


def merge_korean_lines(units: list) -> list:
    """영·한 병기 문서(Zeeco 버너 매뉴얼 0009)에서 제조사가 쓴 한글 문단은 줄마다 따로 잡힌다
    (영어 문단과 달리 줄 잇기 규칙이 한글 줄을 잇지 않음). 번역기가 문장 전체를 보고 다듬을 수 있게
    같은 왼쪽 위치·같은 글꼴로 일정한 줄 간격으로 이어지는 한글 줄을 한 문단으로 합친다.
    윗줄이 문장 끝('…합니다.')이 아니면 줄 간격이 조금 넓거나 시작 위치가 어긋나도
    ('… 작업이' / '이루어졌습니까?', '… 불균형으로' / '확인됩니다.') 같은 문장으로 본다.
    문단 사이(줄 간격이 벌어진 곳), 다른 글이 끼어든 곳, 글머리표·번호 줄에서는 끊는다. 병기 쪽에서만."""
    if not korean_bilingual_page(units):
        return units

    def ok(u):
        return (u.kind == "text" and u.cell is None and not u.rotated and bool(u.segs)
                and u.source in ("native", "native-ocr") and _hangul_unit(u) and not u.scope_keep)

    out: list = []
    for b in sorted(units, key=lambda u: (round(u.rect.y0, 1), u.rect.x0)):
        target = None
        if ok(b) and not b.bullet and not BULLET_RE.match(b.text):
            for a in reversed(out[-6:]):
                if not ok(a):
                    continue
                sz = max(a.size or 10.0, 1.0)
                # (닫히지 않은 괄호로 끝난 줄 '… (Boiler Load Max.' 도 문장 중간)
                open_end = not _KO_SENT_END_RE.search(a.text) or a.text.count("(") > a.text.count(")")
                if NUMBERING_RE.match(b.text) and not (open_end and re.match(r"\d+(?:\.\d+)?\s*%", b.text)):
                    continue  # 번호 줄은 새 항목 ('… (Boiler Load Max.' / '53%) 값 내에서' 는 이어지는 문장)
                if abs(a.size - b.size) > 0.6 or a.bold != b.bold or a.color != b.color:
                    continue
                dx = abs(a.rect.x0 - b.rect.x0)
                if dx > 2.0 and not (open_end and dx <= 4.0 * sz and b.rect.x1 <= a.rect.x1 + 2 * sz):
                    continue
                gap = b.rect.y0 - a.rect.y1
                if not (-0.3 * sz <= gap <= (1.2 if open_end else 0.7) * sz):
                    continue
                if (a.tab or b.tab) and not (open_end and a.rect.width >= 15 * sz):
                    continue  # 괘선 없는 표의 행(짧은 한글 칸)은 잇지 않는다
                if any(o is not a and o is not b and o.rect.y0 >= a.rect.y1 - 0.5 and o.rect.y1 <= b.rect.y0 + 0.5
                       and min(o.rect.x1, b.rect.x1) > max(o.rect.x0, b.rect.x0) for o in units):
                    continue  # 사이에 다른 글
                if any(o is not a and o is not b and o.rect.y1 > b.rect.y0 + 1 and o.rect.y0 < b.rect.y1 - 1
                       and (o.rect.x1 <= b.rect.x0 or o.rect.x0 >= b.rect.x1) and re.search(r"\w{2,}", o.text)
                       for o in units):
                    continue  # 같은 높이에 다른 글(표의 행)
                target = a
                break
        if target is None:
            out.append(b)
            continue
        target.text = join_hyphenated([target.text, b.text])
        target.rect |= b.rect
        target.last_x1 = b.last_x1
        target.align = "left"
        target.lines += b.lines
        target.uls += b.uls
        target.segs += b.segs
        target.icon_map.update(b.icon_map)
        target.icon_img.update(b.icon_img)
        target.obstacles += b.obstacles
        target.hang = _hang_of(target.segs, target.text, None)
    return out


def mark_korean_bilingual(units: list, page_rect=None) -> int:
    """원문에 제조사가 만든 한글 번역이 영어 문단 바로 아래에 붙어 있는 영·한 병기 문서(Zeeco 버너 매뉴얼 0009):
    - 한글로만 된 줄은 원문 그대로 (이미 한글)
    - 영어 낱말이 섞인 제조사 한글('Burner 를 설치하기 전, Boiler steel layout 도면과 …')은 번역기로 보내
      매끄러운 한글로 다듬는다 (사용자 요청 2026-12-14: '번역이 되다 만 것 같다, 영어 낱말 섞인 구어체 고쳐 달라').
      다듬는 규칙은 translation_engine SYSTEM_PROMPT 12번, 그대로 돌아오면 korean_unpolished 로 다시 요청.
    - 영어 문단은 다른 쪽처럼 번역 (예전 결과물과 같게).
    반환: 원문 유지로 바꾼 문구 수."""
    from engines.translation_engine import korean_mixed_words
    n = 0
    polish = korean_bilingual_page(units)  # 한글로만 된 쪽(국내 제조사 한글 카탈로그)은 다듬지 않고 원문
    for u in units:
        if (u.text or "").strip() and not u.rotated and _hangul_unit(u) and not u.scope_keep:
            if polish and korean_mixed_words(u.text):
                if KO_POLISH_NOTE not in u.notes:
                    u.notes.append(KO_POLISH_NOTE)
                continue
            u.scope_keep = KO_BILINGUAL_KEEP
            n += 1
    return n


def nameplate_regions(page, units: list) -> list:
    """명판 예시 그림(색 바탕 상자 안에 'ID / SN / PO / rpm / kW / Hz / bar' 같은 짧은 항목이 모인 것)의 영역.
    문장(4낱말 이상 소문자 문장)이 있는 상자(경고·참고 상자, 색 칸 표)는 명판이 아니다."""
    try:
        drawings = page.get_drawings()
    except Exception:  # noqa: BLE001
        return []
    out = []
    for d in drawings:
        f = d.get("fill")
        r = d.get("rect")
        if f is None or r is None or len(f) < 3 or min(f[:3]) >= 0.95 or max(f[:3]) < 0.3:
            continue  # 흰 바탕·검은 채움은 제외 (명판 예시는 회색·은색 등 옅은 색 바탕)
        if not (100 <= r.width <= 0.75 * page.rect.width and 40 <= r.height <= 0.4 * page.rect.height):
            continue
        inside = [u for u in units if fitz.Rect(r.x0 - 1, r.y0 - 1, r.x1 + 1, r.y1 + 1).contains(fitz.Rect(u.rect))]
        if len(inside) < 6:
            continue
        if any(len(re.findall(r"\b[a-z]{3,}\b", re.sub(r"(?i)\b(?:https?://|www\.)\S+|\S+@\S+", " ", u.text))) >= 5
               for u in inside):
            continue
        toks = sum(len(NAMEPLATE_TOKEN_RE.findall(u.text)) for u in inside)
        if toks >= 4 and sum(len(u.text) for u in inside) / len(inside) <= 30:
            out.append(fitz.Rect(r))
    return out


def _drop_text_underlines(d: dict, hedges: list) -> list:
    """가로선 중 글 밑줄(글 기준선 바로 아래, 그 줄 글자 폭 안의 짧은 선)을 뺀 목록.
    괘선 없는 표에서 행마다 밑줄 친 칸 이름('Emergency trip due to' / 'overspeed', 줄마다 밑줄)의 밑줄을
    행 경계선으로 보아 칸이 줄마다 나뉘고, 한 항목이 줄마다 따로 번역되던 문제 (STG 0008-0009 고장 조치표)"""
    if not hedges:
        return hedges
    lines = []
    for b in d.get("blocks", []):
        for ln in b.get("lines", []):
            sp = [s for s in ln.get("spans", []) if s.get("text", "").strip()]
            if not sp:
                continue
            bb = ln["bbox"]
            sz = max(max(s.get("size", 1.0) for s in sp), 1.0)
            oy = max(s["origin"][1] for s in sp)
            lines.append((bb[0], bb[2], oy, sz))
    if not lines:
        return hedges
    out = []
    for h in hedges:
        y, xa, xb = h
        if any(x0 - 2.0 <= xa and xb <= x1 + 2.0 and oy - 0.05 * sz <= y <= oy + 0.32 * sz and xb - xa >= 0.3 * (x1 - x0)
               for x0, x1, oy, sz in lines):
            continue
        out.append(h)
    return out


_STRAY_PUNCT_RE = re.compile(r"[()\[\]{}.,;:]{1,2}")


def drop_stray_punct(units: list) -> list:
    """다른 문장 글자 위에 겹쳐 있는 괄호·쉼표 한두 글자 조각을 뺀다.
    Word 가 칸 경계에 잘린 줄 끝 ')' 를 다음 줄에 한 번 더 찍은 PDF: 화면엔 거의 안 보이는데
    따로 남은 ')' 가 아랫칸 번역문의 장애물이 되어 번역문이 4.5pt 로 줄었다 (0009 Start-up burner 화염감지기 선정표 p.73).
    글자가 실제로 겹친 자리이므로 정상 배치에서는 생기지 않는다."""
    out = []
    for u in units:
        t = (u.text or "").strip()
        if t and _STRAY_PUNCT_RE.fullmatch(t) and not u.ocr and abs(u.rect) > 0:
            hit = any(o is not u and re.search(r"[A-Za-z]{2,}", o.text or "")
                      and abs(u.rect & o.rect) >= 0.3 * abs(u.rect) for o in units)
            if hit:
                continue
        out.append(u)
    return out


def _vrule_cover(vedges: list, x: float, lo: float, hi: float) -> float:
    """x 근처(±0.8pt) 세로 괘선 조각들이 [lo, hi] 를 덮는 비율 (0~1)"""
    if hi <= lo:
        return 0.0
    segs = sorted((max(a, lo), min(b, hi)) for vx, a, b in vedges if abs(vx - x) <= 0.8 and b > lo and a < hi)
    cov, cur = 0.0, lo
    for a, b in segs:
        if b <= cur:
            continue
        cov += b - max(a, cur)
        cur = b
    return cov / (hi - lo)


def _split_by_vrules(g: list[dict], vedges: list) -> list[tuple[list[dict], float, float]]:
    """한 번역 단위로 묶인 줄 조각들 사이에 보이는 세로 괘선이 있으면 괘선마다 나눈다.
    표 인식(배치 분석)이 왼쪽 칸과 오른쪽 칸을 한 칸으로 잡으면 'Start permissive FG' + 'FG Lube oil supply ON …' 이
    한 문장으로 번역되어 번역문이 괘선을 넘어 옆 칸 글과 겹쳤다 (STG 0008-0009 2.2.3 인터록 표).
    반환: [(조각들, 왼쪽 괘선 x, 오른쪽 괘선 x)] (괘선이 없으면 -inf / +inf). 조각을 가로지르는 선은 칸 경계가 아니다."""
    if len(g) < 2 or not vedges:
        return [(g, float("-inf"), float("inf"))]
    gx0 = min(sg["bbox"][0] for sg in g)
    gx1 = max(sg["bbox"][2] for sg in g)
    seps = []
    for x in sorted({round(vx, 1) for vx, a, b in vedges if gx0 + 1.0 < vx < gx1 - 1.0}):
        if any(sg["bbox"][0] < x - 0.5 and sg["bbox"][2] > x + 0.5 for sg in g):
            continue  # 글자를 가로지르는 선 (그림 속 선·밑줄 끝 등)
        left = [sg for sg in g if sg["bbox"][2] <= x + 0.5]
        right = [sg for sg in g if sg["bbox"][0] >= x - 0.5]
        if not left or not right:
            continue
        lo = max(min(sg["bbox"][1] for sg in left), min(sg["bbox"][1] for sg in right))
        hi = min(max(sg["bbox"][3] for sg in left), max(sg["bbox"][3] for sg in right))
        if hi - lo < 2.0:  # 양쪽 글이 세로로 겹치지 않음: 두 글 전체 높이를 본다
            lo = min(sg["bbox"][1] for sg in g)
            hi = max(sg["bbox"][3] for sg in g)
        if _vrule_cover(vedges, x, lo + 1.0, hi - 1.0) >= 0.8:
            if not seps or x - seps[-1] > 2.0:  # 굵은 선의 양쪽 가장자리(158.0 / 158.5)는 한 선
                seps.append(x)
    if not seps:
        return [(g, float("-inf"), float("inf"))]
    out: dict[int, list] = {}
    for sg in g:
        k = sum(1 for x in seps if sg["bbox"][0] >= x - 0.5)
        out.setdefault(k, []).append(sg)
    bounds = [float("-inf")] + seps + [float("inf")]
    return [(out[k], bounds[k], bounds[k + 1]) for k in sorted(out)]


def _vrule_bounds(g: list[dict], vedges: list, rect) -> tuple[float, float]:
    """칸(rect) 안의 세로 괘선 중 이 조각들의 높이를 덮는 가장 가까운 왼쪽·오른쪽 선 (없으면 칸 끝).
    표 인식이 두 열을 한 칸으로 잡아도 번역문이 옆 열 자리로 넓어지지 않게 칸을 그 선까지로 좁힌다."""
    gx0 = min(sg["bbox"][0] for sg in g)
    gx1 = max(sg["bbox"][2] for sg in g)
    gy0 = min(sg["bbox"][1] for sg in g)
    gy1 = max(sg["bbox"][3] for sg in g)
    lx, rx = rect.x0, rect.x1
    for x in {round(vx, 1) for vx, a, b in vedges if rect.x0 + 1.0 < vx < rect.x1 - 1.0}:
        if any(sg["bbox"][0] < x - 0.5 and sg["bbox"][2] > x + 0.5 for sg in g):
            continue
        if _vrule_cover(vedges, x, gy0 + 1.0, gy1 - 1.0) < 0.8:
            continue
        if x <= gx0 + 0.5:
            lx = max(lx, x)
        elif x >= gx1 - 0.5:
            rx = min(rx, x)
    return lx, rx


def extract_units(page, table_cells: Optional[list] = None, garbled: bool = False) -> list[Unit]:
    """네이티브(텍스트 레이어가 있는) 페이지에서 번역 단위를 추출. garbled: 글자깨짐 쪽(줄 조각 잇기)"""
    d = page.get_text("dict", flags=TEXT_FLAGS)
    if garbled:
        keep_inked_blank_spans(page, d)
        fill_garbled_control_spans(d)
        join_garbled_fragments(d)
    drop_microscopic_spans(d)
    join_char_lines(page, d)
    join_justified_word_lines(d)  # 낱말마다 따로 저장된 양쪽 정렬 줄 (STG 0008-0010 9864쪽)
    reorder_block_lines(d)
    drop_overdrawn_spans(d)
    drop_hidden_spans(page, d)
    drop_image_hidden_spans(page, d)  # 나중에 그려진 그림에 덮인 글 (STG 0008-0010 WinCC 66쪽)
    decode_unmapped_cid_spans(page, d)  # 코드표 없는 Type0 글꼴 글자 풀기 (WIKA 데이터시트)
    decode_shifted_gid_spans(d)  # 글자 번호가 29칸 밀려 나오는 글꼴 풀기 (Siemens 그림 라벨 '3UHVVXUH' = 'Pressure')
    fix_remapped_symbol_glyphs(page, d)
    split_space_runs(page, d)
    split_at_column_starts(page, d)
    split_label_value_rows(page, d)
    fold_stacked_scripts(page, d)
    try:
        has_t3 = any(f[2] == "Type3" for f in page.get_fonts())
    except Exception:  # noqa: BLE001
        has_t3 = True
    if not (garbled and not has_t3):
        # (글자깨짐 쪽의 TrueType 깨진 글꼴: 사설 영역 코드는 아이콘이 아니라 깨진 글자다 - 0041 SKF LAGD 'Make' 의
        #  'Ma' 가 아이콘으로 떨어져 원문으로 남고 그 뒤에 번역문이 4pt 로 찍히던 문제.
        #  Type3 깨진 글꼴 쪽(0057 SKF 목차 등)은 예전 방식 그대로)
        split_icon_spans(page, d)
    split_heading_number_spans(page, d)
    mark_stroked_spans(page, d)
    mark_medium_bold(d)
    convert_inline_callouts(page, d)
    join_bullet_lines(d)
    vedges, hedges, thin = page_geometry(page)
    cells = merge_unruled_cells(find_table_cells(page) if table_cells is None else table_cells,
                                _drop_text_underlines(d, hedges))
    split_spans_at_walls(page, d, vedges, cells)  # 세로 괘선을 넘어 두 칸에 걸친 글자 조각 나누기 (0357 3쪽)
    cells = extend_last_column(cells, hedges, page.rect.x1)
    units: list[Unit] = []
    seen = set()
    cell_lines: dict[int, list[dict]] = {}

    def add(u: Optional[Unit], tab: bool = False):
        if u is None:
            return
        key = (round(u.rect.x0), round(u.rect.y0), round(u.rect.x1), round(u.rect.y1), u.text)
        if key in seen:  # 겹쳐 그린 중복 텍스트(가짜 볼드 등) 제거
            return
        seen.add(key)
        u.idx = len(units)
        u.tab = tab
        units.append(u)

    icons = inline_icons(page)
    if icons:
        # 문장 속 아이콘의 테두리 선은 표의 세로 괘선이 아니다: 괘선으로 두면 아이콘 앞뒤에서 문장이 다시 갈려
        # 조각끼리 겹쳐 쓰였다 (STG 0008-0010 KTR 커플링 'If the symbol [Ex] was punched in addition to marking [CE], …')
        vedges = [v for v in vedges
                  if not any((abs(v[0] - ic["r"].x0) < 0.8 or abs(v[0] - ic["r"].x1) < 0.8)
                             and v[1] >= ic["r"].y0 - 0.8 and v[2] <= ic["r"].y1 + 0.8 for ic in icons)]
        snap_icon_lead_spans(page, d, icons)
        split_spans_at_icons(page, d, icons)
        join_icon_split_lines(d, icons, vedges, cells)
    # 1차: 블록별 줄 조각
    blocks = []
    for b in d.get("blocks", []):
        if b.get("type") != 0:
            continue
        seg_lines: list[dict] = []
        tabular = False
        b_lines = merge_justified_rows(b.get("lines", []))
        cols = [sp["bbox"][0] for ln in b_lines for sp in ln["spans"][:1] if sp["text"].strip()]
        for ln in b_lines:
            segs = split_line_segments(ln, vedges, cols, icons)
            if len(segs) > 1:
                tabular = True
            if ln.get("_align") and len(segs) == 1:
                segs[0]["_align"] = ln["_align"]
            if ln.get("_kvrow"):
                for sg in segs:
                    sg["_kvrow"] = True  # '항목 : 값' 목록의 한 행: 이웃 행과 한 문단으로 합치지 않는다
            seg_lines += segs
        seg_lines = merge_leader_rows(seg_lines)
        blocks.append([seg_lines, tabular])
    # 2차: 글머리표 기호가 따로 떨어진 줄("–" 혼자)이면 같은 높이 오른쪽 글자에 '항목 시작' 표시 후 기호는 원문 유지
    allsegs = [sl for bl in blocks for sl in bl[0]]
    drop = set()
    for m in allsegs:
        if not MARKER_RE.match(m["_text"]):
            continue
        mb = m["bbox"]
        mh = max(mb[3] - mb[1], 1.0)
        best = None
        for t in allsegs:
            if t is m or MARKER_RE.match(t["_text"]):
                continue
            tb = t["bbox"]
            ov = min(mb[3], tb[3]) - max(mb[1], tb[1])
            # 글머리표와 글 사이는 글자 크기의 몇 배 이내 (8pt 글자에서 40pt 떨어진 그림 속 기호는 글머리표가 아니다)
            if ov < 0.5 * min(mh, tb[3] - tb[1]) or tb[0] < mb[2] - 0.5 or tb[0] - mb[2] > min(45.0, max(18.0, 4.0 * max(m["spans"][0].get("size", 1.0), 1.0))):
                continue
            # (같은 x 에서 시작하는 줄이 여럿이면 = 여러 줄에 걸친 큰 아이콘: 첫 줄이 항목 시작)
            if best is None or (round(tb[0], 1), tb[1]) < (round(best["bbox"][0], 1), best["bbox"][1]):
                best = t
        if best is not None:
            best["_marker"] = True
            best["_marker_x0"] = mb[0]  # 번호/기호 위치: 다음 줄이 번호 아래로 돌아가는 단계 문단을 잇는 데 쓴다
            drop.add(id(m))
    # 주문 코드표의 큰 코드 글자('1E' 10.8pt)가 따로 한 줄이면 같은 높이의 작은 설명 줄('3/4 -14 NPT' 6.5pt)과
    # 한 행으로 묶여 '3/4 -14 NPT 1E' 가 되고 번역문이 옆 줄과 겹쳤다 (0009 Start-up burner Honeywell BX 코드표 p.518)
    # → 오른쪽 가까이에 1.4배 넘게 작은 글자가 있는 코드 글자는 떼어 원문 그대로 둔다
    codes: list = []
    for m in allsegs:
        if id(m) in drop or not _BIG_CODE_RE.fullmatch(m["_text"].strip()):
            continue
        mb = m["bbox"]
        msz = max((sp["size"] for sp in m["spans"] if sp["text"].strip()), default=0.0)
        for t in allsegs:
            if t is m or id(t) in drop or not re.search(r"[A-Za-z0-9]{2,}", t["_text"]):
                continue
            tsz = max((sp["size"] for sp in t["spans"] if sp["text"].strip()), default=0.0)
            tb = t["bbox"]
            if (tsz > 0 and msz >= 1.4 * tsz and 0.25 * tsz < tb[0] - mb[2] <= 2.5 * tsz
                    and tb[1] >= mb[1] - 0.5 * tsz and tb[3] <= mb[3] + 0.5 * tsz):
                drop.add(id(m))
                codes.append(mb)
                break
    for m in allsegs:  # 코드 글자 왼쪽 위에 붙은 표시 기호('∆4K' 의 ∆ = 각주 표시)도 함께 원문 그대로
        t = m["_text"].strip()
        if id(m) in drop or len(t) != 1 or t.isalnum():
            continue
        mb = m["bbox"]
        if any(-1.5 <= cb[0] - mb[2] <= 2.0 and min(cb[3], mb[3]) - max(cb[1], mb[1]) > 0 for cb in codes):
            drop.add(id(m))
    for bl in blocks:
        bl[0] = [sl for sl in bl[0] if id(sl) not in drop]
    blocks = [bl for bl in blocks if bl[0]]
    # 떼어 낸 글머리 기호/번호('7.1', '•')는 원본 그대로 두지만, 옆 문구가 그 자리를 침범하지 않도록 원문 유지 문구로 남긴다
    for m in allsegs:
        if id(m) in drop and m.get("spans"):
            sp0 = m["spans"][0]
            add(Unit(page=page.number, idx=0, rect=fitz.Rect(m["bbox"]), text=m["_text"].strip(),
                     size=max(s_["size"] for s_ in m["spans"]), color=sp0.get("color", 0),
                     bold=bool(BOLD_FONT_RE.search(sp0.get("font", "") or "")),
                     origin_y=sp0["origin"][1], scope_keep="글머리 기호/번호 (원문 유지)"))
    # 3차: 줄 조각별 폭/줄 간격/밑줄 계산 → 밑줄은 '행 경계선'에서 제외
    used = annotate_segments(blocks, cells, vedges, thin)
    if used:
        hedges = [h for h in hedges if (round(h[0], 1), round(h[1], 1), round(h[2], 1)) not in used]
    # 4차: 괘선 표 셀 안의 줄은 셀 단위로, 나머지는 블록 단위로 모은다
    rests: list[list] = []
    for seg_lines, tabular in blocks:
        rest = []
        for sl in seg_lines:
            if sl["_cell"] is None:
                rest.append(sl)
            else:
                cell_lines.setdefault(sl["_cell"], []).append(sl)
        if rest:
            rests.append([rest, tabular or is_tabular(rest)])
    # 선 없는 표는 열마다 다른 블록으로 저장되기도 한다 → 두 줄 이상 나란히 놓인 좁은 블록끼리는 한 표로 묶는다
    parent = list(range(len(rests)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    narrow = 0.25 * page.rect.width
    widths = [max(s["bbox"][2] - s["bbox"][0] for s in r[0]) for r in rests]

    def prose(r) -> bool:
        """여러 단 편집의 본문 단(표의 열이 아님): 3줄 이상, 줄마다 낱말이 많고, 문장으로 이어지는 줄이 대부분"""
        lines = r[0]
        if len(lines) < 3:
            return False
        wpl = sum(len(re.findall(r"[A-Za-z]{2,}", x["_text"])) for x in lines) / len(lines)
        # (명령형 줄 규칙은 빼고 본다: 'Connection of …' / 'Connect pipes …' 처럼 새 지시문이 시작돼도 본문 단은 본문 단)
        cont = sum(1 for a, b in zip(lines, lines[1:]) if continues(a, b, None, imperative=False))
        return wpl >= 4.0 and cont >= 0.5 * (len(lines) - 1)
    is_prose = [prose(r) for r in rests]
    for i in range(len(rests)):
        for j in range(i + 1, len(rests)):
            if min(widths[i], widths[j]) > narrow:
                continue
            if is_prose[i] and is_prose[j]:
                continue  # 나란한 본문 단끼리는 표로 묶지 않는다 (Rotork 4단 소책자 등)
            shared = set()
            for a in rests[i][0]:
                for b in rests[j][0]:
                    if abs(a["_oy"] - b["_oy"]) < 0.35 * max(a["_size"], b["_size"], 1.0) and (
                            a["bbox"][0] >= b["bbox"][2] + 6.0 or b["bbox"][0] >= a["bbox"][2] + 6.0):
                        shared.add(round(a["_oy"]))
            if len(shared) >= 2:
                parent[find(j)] = find(i)
    sets: dict[int, list] = {}
    for i, (rest, tabular) in enumerate(rests):
        st = sets.setdefault(find(i), [[], False, 0])
        st[0] += rest
        st[1] = st[1] or tabular
        st[2] += 1
    for rest, tabular, n in sets.values():
        tabular = tabular or n > 1
        groups = column_merge(rest, hedges) if tabular else line_merge(rest, hedges)
        for g in groups:
            for sub, _lx, _rx in _split_by_vrules(g, vedges):
                add(_group_to_unit(page, sub), tabular)

    # 셀: 가로선 없이 여러 행이 들어 있는 칸(band)은 같은 표의 다른 열과 함께 '행' 단위로 판단한다
    bands: dict[int, list] = {}
    for ci, lines in cell_lines.items():
        if cells[ci][4] >= 2:
            bands.setdefault(cells[ci][1], []).extend(lines)
        else:
            bands[-1 - ci] = lines
    for key, lines in bands.items():
        groups = column_merge(lines, hedges) if key >= 0 else cell_merge(lines, hedges)
        split: list = []
        for g in groups:  # 서로 다른 칸(열)의 조각이 한 그룹이 되면 칸마다 나눈다 ('multiple' + 'C3/C3E')
            by: dict = {}
            for sg in g:
                by.setdefault(sg["_cell"], []).append(sg)
            split += list(by.values())
        groups = split
        groups = [sub for g in groups for sub, _lx, _rx in _split_by_vrules(g, vedges)]
        for g in groups:
            rect, ti, ri, col = cells[g[0]["_cell"]][:4]
            lx, rx = _vrule_bounds(g, vedges, rect)
            if lx > rect.x0 or rx < rect.x1:  # 칸 안에 세로 괘선이 있음(두 열을 한 칸으로 잡은 표 인식): 칸도 그 괘선까지
                rect = fitz.Rect(lx, rect.y0, rx, rect.y1)
            u = _group_to_unit(page, g, rect)
            if u is not None:
                u.tkey = (ti, ri, col)
                if key >= 0 or any(sg.get("_subcol") for sg in g):  # 숨은 열/행: 셀 가운데 정렬로 보지 않는다
                    u.tab = True
                    if len(g) == 1:
                        u.align = "left"
            add(u, bool(u is not None and u.tab))
    units = drop_stray_punct(units)
    mark_centered_lines(units, vedges, page.rect)
    mark_right_aligned_lines(units, page.rect)
    mark_blocked_first_lines(page, units)
    mark_inline_icons(page, units)
    mark_keep_columns(units)
    mark_keep_tables(units)
    mark_free_parts_lists(units)
    mark_header_parts_lists(units)
    try:
        mk = flattened_markup(page)
    except Exception:  # noqa: BLE001
        mk = {"text": [], "strings": []}
    norm = lambda t: re.sub(r"\W+", "", t or "").lower()  # noqa: E731
    toks = lambda t: re.findall(r"[a-z0-9]+", (t or "").lower())  # noqa: E731
    mstr = [norm(x) for x in mk.get("strings", []) if norm(x)]
    mwords = {w for x in mk.get("strings", []) for w in toks(x)}
    for u in units:  # 페이지에 박힌 검토 의견('Please apply minor comments …')은 문서 내용이 아니다 → 번역 안 함
        nu = norm(u.text)
        if not nu or not any(r.intersects(u.rect) for r in mk.get("text", [])):
            continue
        tw = toks(u.text)
        # 같은 의견이 겹쳐 두 번 찍혀 글자가 섞여 나오는 경우('Consiteny check Consiteny check with …')도 낱말로 비교
        by_words = bool(tw) and any(len(w) >= 3 for w in tw) and sum(1 for w in tw if w in mwords) >= 0.7 * len(tw)
        if by_words or any(nu in m or (len(m) >= 6 and m in nu) for m in mstr):
            u.scope_keep = "검토 마크업(페이지에 박힌 의견) → 번역 안 함"
    mark_trailing_refs(page, units)
    return units


def mark_trailing_refs(page, units: list) -> int:
    """문장 끝 바로 뒤에 원래 글자로 남는 쪽 참조('… section. → [책 아이콘] 21'): 아이콘 글꼴의 사용자 정의 글자와
    뒤따르는 쪽번호는 번역문에 들어가지 않고 제자리에 남는다 → 번역문이 그 위를 덮어 쓰지 않게 장애물로 등록.
    반환: 등록한 수."""
    try:
        raw = page.get_text("rawdict", flags=TEXT_FLAGS)
    except Exception:  # noqa: BLE001
        return 0
    refs = []
    for b in raw.get("blocks", []):
        for ln in b.get("lines", []):
            chars = [c for s in ln.get("spans", []) for c in s.get("chars", [])]
            for i, c in enumerate(chars):
                if 0xE000 <= ord(c["c"]) <= 0xF8FF:
                    r, digits = fitz.Rect(c["bbox"]), 0
                    for d in chars[i + 1:i + 6]:  # 뒤따르는 쪽번호 '21'
                        if d["c"].isdigit() or (d["c"] == " " and r.width < 40):
                            r |= fitz.Rect(d["bbox"])
                            digits += d["c"].isdigit()
                        else:
                            break
                    if digits:  # 쪽번호가 붙은 참조 아이콘만 (문장 속 기호 글자 '°' 등은 제외)
                        refs.append(r)
    n = 0
    for r in refs:
        for u in units:
            if u.rotated or not u.text:
                continue
            last = fitz.Rect((u.lines or [tuple(u.rect)])[-1][:4])
            yov = min(last.y1, r.y1) - max(last.y0, r.y0)
            if yov > 0.5 * min(last.height, r.height) and 0 <= r.x0 - last.x1 <= 3.0 * max(u.size, 1.0):
                u.obstacles = list(u.obstacles) + [r]
                u._trail_refs = list(getattr(u, "_trail_refs", [])) + [tuple(r)]
                n += 1
                break
    return n


def figure_regions(page, min_w: float = 40, min_h: float = 20) -> list["fitz.Rect"]:
    """페이지에 배치된 래스터 이미지(그림/사진/스캔 도면) 영역. 겹치면 합친다."""
    try:
        infos = page.get_image_info()
    except Exception:  # noqa: BLE001
        return []
    rects = []
    for im in infos:
        r = fitz.Rect(im["bbox"]) & page.rect
        if r.is_empty or r.width < min_w or r.height < min_h:
            continue
        rects.append(r)
    changed = True
    while changed:
        changed = False
        out: list = []
        for r in rects:
            for k, o in enumerate(out):
                if r.intersects(o):
                    out[k] = o | r  # 목록의 항목을 직접 바꾼다 (지역 변수만 바꾸면 합쳐진 그림이 사라진다)
                    changed = True
                    break
            else:
                out.append(fitz.Rect(r))
        rects = out
    return rects


def photo_regions(page) -> list[tuple]:
    """스캔 페이지에서 '사진'으로 보고 OCR 에서 뺄 그림 영역.
    그림들이 페이지의 70% 이상을 덮으면 그 그림이 곧 페이지(스캔본, 여러 조각으로 잘라 저장한 스캔 포함)이므로
    아무것도 빼지 않는다 → 빈 목록. (그 경우 사진 위의 짧은 글자는 OCR 엔진의 배경 검사로 걸러진다)"""
    try:
        infos = page.get_image_info()
    except Exception:  # noqa: BLE001
        return []
    pr = page.rect
    rects = []
    bilevel = []
    for im in infos:
        r = fitz.Rect(im["bbox"]) & pr
        if not r.is_empty and r.width >= 40 and r.height >= 20:
            rects.append(r)
            # 1비트(흑백 두 색) 그림은 사진이 아니다: 표 행 배경 띠·음영 마스크·글자 스캔 조각
            # (0041 SKF 분배기 기술자료: 하늘색 행 배경이 1비트 그림 → 사진으로 빼면 그 행만 OCR 이 안 돼
            #  같은 표에서 흰 행만 번역되고 색칠한 행은 영어로 남는다)
            bilevel.append(im.get("bpc") == 1)
    if not rects:
        return []
    gw, gh = 60, 84  # 겹친 그림을 두 번 세지 않도록 격자에 칠해서 덮인 비율을 잰다
    grid = [[False] * gw for _ in range(gh)]
    for r in rects:
        x0 = max(0, int((r.x0 - pr.x0) / pr.width * gw))
        x1 = min(gw, int((r.x1 - pr.x0) / pr.width * gw + 0.999))
        y0 = max(0, int((r.y0 - pr.y0) / pr.height * gh))
        y1 = min(gh, int((r.y1 - pr.y0) / pr.height * gh + 0.999))
        for y in range(y0, y1):
            row = grid[y]
            for x in range(x0, x1):
                row[x] = True
    if sum(sum(row) for row in grid) >= 0.7 * gw * gh:
        return []
    return [tuple(r) for r, bl in zip(rects, bilevel) if abs(r) < 0.6 * abs(pr) and not bl]


def build_ocr_engine(cfg: Config):
    """OCR 엔진 준비. OCR 끔이면 None, Tesseract가 없으면 available=False 인 엔진."""
    if cfg.ocr_mode == "off":
        return None
    try:
        from engines.ocr_engine import OcrEngine
    except Exception as e:  # noqa: BLE001
        print(f"! OCR 모듈 로드 실패: {e}", file=sys.stderr)
        return None
    return OcrEngine(lang=cfg.ocr_lang, dpi=cfg.ocr_dpi, min_conf=cfg.ocr_min_conf,
                     fig_min_conf=cfg.ocr_fig_min_conf, tesseract_cmd=cfg.tesseract_cmd or None,
                     deskew=cfg.deskew, bullet_re=BULLET_RE)


_PAREN_INITIAL_RE = re.compile(r"(?<![\w(])\)([a-z]{3,})\b")


def drop_repeated_tail(text: str) -> str:
    """겹쳐 읽은 OCR 줄 끝의 되풀이('… point t “Flattering”. “Flattering”.') → 한 번만"""
    ws = text.split()
    for k in (3, 2, 1):
        if len(ws) >= 2 * k + 1 and ws[-k:] == ws[-2 * k:-k] and len(" ".join(ws[-k:])) >= 6 \
                and re.search(r"[A-Za-z]{3,}", " ".join(ws[-k:])):
            return " ".join(ws[:-k])
    return text


def fix_ocr_paren_initial(text: str) -> str:
    """OCR 이 큰 글자 'O'·'C' 를 ')' 로 읽은 낱말 (')perating' → 'Operating'): 앞 글자 후보를 붙여 흔한 영어 낱말이면 바꾼다"""
    text = re.sub(r"\bbv\b", "by", text)  # 밑줄을 지우며 'y' 꼬리가 잘린 경우 ('held fast bv all')
    text = re.sub(r"^[‘’'`]+(?=[a-z])", "", text)  # 글머리 '-' 를 따옴표로 읽은 조각 ('‘when carrying out')
    text = re.sub(r"^L\s+(?=Spare\b)", "└ ", text)  # 표 밑 '└ Spare parts' 의 꺾쇠를 'L' 로 읽은 것
    if ")" not in text:
        return text
    try:
        from engines.lang_engine import _load
        d = _load()
        en = d["words"]["en"] if d else {}
    except Exception:  # noqa: BLE001
        en = {}

    def rep(m):
        rest = m.group(1)
        best = max(((en.get((c + rest).lower(), 0), c) for c in "OCDGQ"), default=(0, ""))
        return best[1] + rest if best[0] >= 30 else m.group(0)
    return _PAREN_INITIAL_RE.sub(rep, text)


def extend_outline_unit_edges(page, units: list) -> None:
    """윤곽선 글자 OCR 문구 상자의 오른쪽 끝을 바로 옆 글자 도형까지 넓힌다.
    (OCR 낱말 상자가 마지막 글자를 빠뜨리면 - 'twisting' 의 'g' - 흰 패치 밖에 원문 글자가 홀로 남았다: ARI 안전밸브 2-12쪽)"""
    us = [u for u in units if u.source == "ocr-outline" and u.text]
    if not us:
        return
    glyphs = []
    try:
        for d in page.get_drawings():
            r = d.get("rect")
            f = d.get("fill")
            if r is None or d.get("type") not in ("f", "fs") or not f:
                continue
            if r.width <= 0 or r.height <= 0 or r.width > 20 or r.height > 30:
                continue
            glyphs.append(fitz.Rect(r))
    except Exception:  # noqa: BLE001
        return
    if not glyphs:
        return
    for u in us:
        r = fitz.Rect(u.rect)
        lim = max(1.2, 0.2 * u.size)
        added: list = []
        for _ in range(4):
            add = [g for g in glyphs if r.x1 - 0.5 < g.x0 <= r.x1 + lim and g.height <= 1.6 * u.size
                   and r.y0 - 1 <= (g.y0 + g.y1) / 2 <= r.y1 + 1 and g.x1 > r.x1 + 0.5]
            if not add:
                break
            added += add
            r.x1 = max(g.x1 for g in add)
        # 왼쪽도: 큰 첫 글자('Operating' 의 'O' 를 OCR 이 ')' 로 읽고 상자에서 뺐다 → 'O' 가 번역문 앞에 남음)
        inside = [g.height for g in glyphs if r.contains(g)]
        hmax = max(inside) if inside else 0
        for _ in range(2):
            add = [g for g in glyphs if g.x1 >= r.x0 - max(1.0, 0.15 * u.size) and g.x0 < r.x0 - 0.5 and g.x1 < r.x1
                   and r.y0 - 1 <= (g.y0 + g.y1) / 2 <= r.y1 + 1 and hmax and g.height >= 0.6 * hmax
                   and g.height <= 1.3 * hmax]
            if not add:
                break
            added += add
            r.x0 = min(g.x0 for g in add)
        if r.x1 > u.rect.x1 + 0.5 or r.x0 < u.rect.x0 - 0.5:
            ol_ = getattr(u, "ocr_lines", None) or []
            if len(ol_) == 1:
                u.ocr_lines = [tuple(r)]
            elif len(ol_) >= 2:
                # 여러 줄 문구는 지울 자리가 줄 상자라 줄 상자도 넓힌다 (두 줄 표지 제목 'Operating … instructions' /
                # 'Safety valves SAFE' 의 'O' 가 'C' 처럼 남았다 - STG 0008-0010 1624쪽 ARI SAFE 표지)
                nl = []
                for lb in ol_:
                    lb2 = fitz.Rect(lb)
                    for g in added:
                        if lb2.y0 - 1 <= (g.y0 + g.y1) / 2 <= lb2.y1 + 1:
                            lb2.x0, lb2.x1 = min(lb2.x0, g.x0), max(lb2.x1, g.x1)
                    nl.append(tuple(lb2))
                u.ocr_lines = nl
            u.rect = r


def _ocr_blocks_in_region(blocks: list, reg) -> list:
    """윤곽선 글자 영역을 넓혀 OCR 한 결과에서 원래 영역 밖 줄(그림 선을 'L' 로 읽은 조각 등)을 뺀다
    (ARI 안전밸브 설명서 표지 제목 'Operating … Safety valves SAFE L' - 아래 밸브 그림 윗부분이 섞였다)."""
    out = []
    for b in blocks:
        lines = list(getattr(b, "lines", None) or [])
        if len(lines) < 2:
            r = fitz.Rect(b.rect)
            cy = (r.y0 + r.y1) / 2
            if reg.y0 - 2 <= cy <= reg.y1 + 2 or not lines:
                out.append(b)
            continue
        keep = [ln for ln in lines if reg.y0 - 2 <= (ln[1] + ln[3]) / 2 <= reg.y1 + 2]
        if not keep:
            continue
        if len(keep) < len(lines):
            b = copy.copy(b)
            b.lines = keep
            b.text = clean_text(join_hyphenated([ln[4] for ln in keep]))
            b.rect = (min(ln[0] for ln in keep), min(ln[1] for ln in keep),
                      max(ln[2] for ln in keep), max(ln[3] for ln in keep))
            b.n_lines = len(keep)
        out.append(b)
    return out


def split_ocr_blocks_at_rules(blocks: list, hlines: list) -> list:
    """OCR 이 표의 위아래 칸을 한 덩어리로 읽은 것('Spindle guide' + 'Gasket', 'O-ring' + 'Lift button')을
    칸 사이 가로 괘선에서 나눈다. 한 덩어리로 번역되면 번역문이 줄 위치와 상관없이 몰려 써져 칸을 침범했다
    (ARI-SAFE 12/21 데이터시트 Parts 표 - 글자가 윤곽선이라 OCR 로 읽는 쪽)."""
    if not hlines:
        return blocks
    out = []
    for b in blocks:
        lines = list(getattr(b, "lines", None) or [])
        if len(lines) < 2 or any(len(ln) < 5 for ln in lines):
            out.append(b)
            continue
        lines.sort(key=lambda ln: ln[1])
        groups = [[lines[0]]]
        for a, c in zip(lines, lines[1:]):
            # (OCR 줄 상자가 괘선에 딱 붙어 괘선 가운데가 허용 범위를 0.2pt 벗어나 안 나뉘었다 - STG p.1644 색 띠 머리줄
            #  'Spring ranges: Standard design' + 아래 행 '(barü) 0,2 - 0,45' → 두 줄 가운데 사이에 있으면 2pt 까지 허용)
            lo, hi = min(a[3], c[1]) - 2.0, max(a[3], c[1]) + 2.0
            ma, mc = (a[1] + a[3]) / 2, (c[1] + c[3]) / 2
            x0, x1 = min(a[0], c[0]), max(a[2], c[2])
            cut = hi > lo and any(lo <= (h.y0 + h.y1) / 2 <= hi and ma < (h.y0 + h.y1) / 2 < mc
                                  and min(h.x1, x1) - max(h.x0, x0) >= 0.5 * (x1 - x0) for h in hlines)
            if cut:
                groups.append([c])
            else:
                groups[-1].append(c)
        if len(groups) == 1:
            out.append(b)
            continue
        for g in groups:
            nb = copy.copy(b)
            nb.lines = g
            nb.text = clean_text(join_hyphenated([ln[4] for ln in g]))
            nb.rect = (min(ln[0] for ln in g), min(ln[1] for ln in g), max(ln[2] for ln in g), max(ln[3] for ln in g))
            nb.n_lines = len(g)
            nb.origin_y = g[-1][3]
            out.append(nb)
    return out


def split_ocr_lines_at_vrules(blocks: list, vlines: list, page) -> list:
    """OCR 이 세로 괘선 양쪽 칸을 한 줄로 읽은 것('Fig. 901/902/911/912 | TÜV · SV · . . -663 · D/G')을 괘선에서 나눈다.
    OCR 결과에는 낱말 위치가 없으므로 괘선 왼쪽·오른쪽 글자 도형 수로 나눌 글자 자리를 정하고 가까운 빈칸에서 자른다
    (KR_OM ARI 'Edition 12/21' 데이터시트 Type-test approval 행 - 한 문구로 번역돼 칸 경계를 넘었다). 한 줄 덩어리만."""
    if not vlines or not blocks:
        return blocks
    glyphs = None
    out = []
    for b in blocks:
        lines = list(getattr(b, "lines", None) or [])
        if len(lines) != 1 or len(lines[0]) < 5:
            out.append(b)
            continue
        x0, y0, x1, y1, txt = lines[0][:5]
        cy = (y0 + y1) / 2
        # 줄 위아래로 더 뻗은 선만 괘선 (윤곽선 글자 'l'·'I' 의 가는 세로 획 도형은 줄 안에 들어 있다 - 본문 줄이
        # 'It is' | 'the re…' 처럼 낱말 조각으로 잘렸다, ARI 설명서 22쪽)
        cuts = sorted({round((v.x0 + v.x1) / 2, 1) for v in vlines
                       if x0 + 3 < (v.x0 + v.x1) / 2 < x1 - 3 and v.y0 <= y0 - 1.0 and v.y1 >= y1 + 1.0})
        if not cuts:
            out.append(b)
            continue
        if glyphs is None:
            try:
                glyphs = [fitz.Rect(d["rect"]) for d in page.get_drawings()
                          if d.get("fill") is not None and 0.2 <= d["rect"].width <= 16 and 0.5 <= d["rect"].height <= 18]
            except Exception:  # noqa: BLE001
                glyphs = []
        gl = sorted((g for g in glyphs if x0 - 1 <= (g.x0 + g.x1) / 2 <= x1 + 1 and y0 - 1 <= (g.y0 + g.y1) / 2 <= y1 + 1),
                    key=lambda g: g.x0)
        n_ch = len(re.sub(r"\s", "", txt))
        if len(gl) < 4 or not (0.6 * n_ch <= len(gl) <= 1.6 * n_ch):
            out.append(b)
            continue
        pieces, start_t, start_x = [], 0, x0
        for vx in cuts:
            left = [g for g in gl if (g.x0 + g.x1) / 2 < vx and (g.x0 + g.x1) / 2 >= start_x - 1]
            right = [g for g in gl if (g.x0 + g.x1) / 2 > vx]
            if len(left) < 2 or len(right) < 2:
                continue
            # 왼쪽 글자 수만큼(빈칸 빼고) 지난 자리에서 가장 가까운 빈칸
            k = len([g for g in gl if (g.x0 + g.x1) / 2 < vx])
            seen, pos = 0, len(txt)
            for j, ch in enumerate(txt):
                if not ch.isspace():
                    seen += 1
                    if seen >= round(k * n_ch / len(gl)):
                        pos = j + 1
                        break
            sp = [m.start() for m in re.finditer(r"\s", txt)]
            sp = [q for q in sp if q > start_t and abs(q - pos) <= 3]
            if not sp:
                continue
            q = min(sp, key=lambda q: abs(q - pos))
            lx1 = max(g.x1 for g in left)
            pieces.append((txt[start_t:q].strip(), start_x, lx1))
            start_t, start_x = q, min(g.x0 for g in right)
        if not pieces:
            out.append(b)
            continue
        pieces.append((txt[start_t:].strip(), start_x, x1))
        for t, a, c in pieces:
            if not t:
                continue
            nb = copy.copy(b)
            nb.lines = [(a, y0, c, y1, t)]
            nb.text = t
            nb.rect = (a, b.rect[1], c, b.rect[3])
            nb.n_lines = 1
            nb.cell = None
            out.append(nb)
    return out


def strip_rule_as_letter(blocks: list, vlines: list) -> list:
    """표 칸 왼쪽 세로 괘선을 OCR 이 글자 'I'·'|' 로 읽어 붙인 것('IWorking pressure …')을 뗀다 (ARI 고장 원인 표)"""
    if not vlines:
        return blocks
    out = []
    for b in blocks:
        lines = list(getattr(b, "lines", None) or [])
        changed = False
        new_lines = []
        for ln in lines:
            if len(ln) >= 5 and re.match(r"^[I|l](?=[A-Z][a-z])", str(ln[4])) and any(
                    abs(v.x1 - ln[0]) <= 5 and v.y0 <= (ln[1] + ln[3]) / 2 <= v.y1 for v in vlines):
                ln = (ln[0], ln[1], ln[2], ln[3], str(ln[4])[1:]) + tuple(ln[5:])
                changed = True
            new_lines.append(ln)
        if not lines and re.match(r"^[I|l](?=[A-Z][a-z])", b.text) and any(
                abs(v.x1 - b.rect[0]) <= 5 and v.y0 <= (b.rect[1] + b.rect[3]) / 2 <= v.y1 for v in vlines):
            b = copy.copy(b)
            b.text = b.text[1:]
        elif changed:
            b = copy.copy(b)
            b.lines = new_lines
            b.text = clean_text(join_hyphenated([ln[4] for ln in new_lines]))
        out.append(b)
    return out


def tighten_overlapping_outline_boxes(page, units: list) -> int:
    """OCR 줄 상자가 실제 글자보다 아래로 길게 잡혀 바로 아래 작은 글 줄 상자와 겹친 큰 제목 줄
    ('ARI-SAFE-SN ANSI (Semi-Nozzle-TUV) 901 / …' 상자가 부제 'Technical data' 아래끝까지 내려옴): 상자를 이 줄의 실제
    글자 도형 범위로 줄이고, 글자 크기도 글자 높이로 다시 잰다. 그대로 두면 부제 높이까지 섞여 크기가 8pt 대로 잡혀
    같은 꼴의 다른 쪽 제목(15pt)보다 작게 찍혔다 (ARI 12/21 데이터시트 머리말)."""
    us = [u for u in units if u.source == "ocr-outline" and u.text and not u.rotated
          and len(getattr(u, "ocr_lines", None) or []) == 1]
    if len(us) < 2:
        return 0
    glyph = None
    n = 0
    for u in us:
        others = [o for o in us if o is not u and o.rect.intersects(u.rect) and o.rect.height < 0.8 * u.rect.height]
        if not others:
            continue
        if glyph is None:
            try:
                glyph = [fitz.Rect(d["rect"]) for d in page.get_drawings() if d.get("fill") is not None
                         and d.get("rect") is not None and 1.5 <= d["rect"].height <= 18 and 0.4 <= d["rect"].width <= 16]
            except Exception:  # noqa: BLE001
                return n
        gs = [g for g in glyph if u.rect.contains(fitz.Point((g.x0 + g.x1) / 2, (g.y0 + g.y1) / 2))
              and not any(o.rect.contains(fitz.Point((g.x0 + g.x1) / 2, (g.y0 + g.y1) / 2)) for o in others)]
        if len(gs) < 5:
            continue
        bb = fitz.Rect(gs[0])
        for g in gs[1:]:
            bb |= g
        if bb.y1 > u.rect.y1 - 2 and bb.y0 < u.rect.y0 + 2:
            continue
        # 대문자 높이: 기준선과 윗선이 모두 가장 흔한 자리에 맞는 글자 (괄호·움라우트 점·꼬리 글자 제외)
        base = Counter(round(g.y1 * 2) / 2 for g in gs).most_common(1)[0][0]
        top = Counter(round(g.y0 * 2) / 2 for g in gs if abs(g.y1 - base) <= 0.8
                      and g.height >= 2.5).most_common(1)
        hs = sorted(g.height for g in gs if top and abs(g.y1 - base) <= 0.8 and abs(g.y0 - top[0][0]) <= 0.8)
        u.rect = fitz.Rect(u.rect.x0, bb.y0 - 0.5, u.rect.x1, bb.y1 + 0.5)
        u.ocr_lines = [tuple(u.rect)]
        if len(hs) >= 2:
            u.size = round(hs[len(hs) // 2] / 0.70, 2)  # (같은 꼴 제목 OCR 크기: 대문자 10.8pt → 15.4pt)
        u.origin_y = float(base)
        n += 1
    return n


def outline_cap_heights(page, units: list) -> None:
    """윤곽선 글자 한 줄 문구마다 글자 모양의 대문자·긴 글자 높이(위끝이 맞는 글자들의 높이 중앙값)를 적어 둔다
    (문서 전체 크기 맞추기용)."""
    us = [u for u in units if u.source == "ocr-outline" and u.text and len(getattr(u, "ocr_lines", None) or []) == 1]
    if not us:
        return
    try:
        glyph = [fitz.Rect(d["rect"]) for d in page.get_drawings() if d.get("fill") is not None
                 and d.get("rect") is not None and 1.5 <= d["rect"].height <= 18 and 0.4 <= d["rect"].width <= 16]
    except Exception:  # noqa: BLE001
        return
    for u in us:
        gs = [g for g in glyph if u.rect.contains(fitz.Point((g.x0 + g.x1) / 2, (g.y0 + g.y1) / 2))]
        if len(gs) < 5:
            continue
        top = min(g.y0 for g in gs)
        hs = sorted(g.height for g in gs if g.y0 <= top + 0.8)
        if len(hs) >= 2:
            u._cap_h = hs[len(hs) // 2]


def harmonize_outline_sizes(units: list) -> int:
    """문서 전체의 윤곽선 글자 줄 중 글자 높이·굵기가 같은 줄은 같은 크기로 (OCR 상자 높이로 잰 크기가 줄마다 달라
    같은 꼴의 장 제목 '10.0 Dismantling …' 만 작게 찍혔다 - ARI 안전밸브 설명서 2-17쪽)."""
    # (목차 쪽 줄은 목차끼리 따로 맞췄으므로 넣지 않는다)
    us = sorted((u for u in units if getattr(u, "_cap_h", None) and u.size and not getattr(u, "_toc_page", False)),
                key=lambda u: u._cap_h)
    n = 0
    for bold in (True, False):
        grp_all = [u for u in us if bool(u.bold) == bold]
        groups: list = []
        for u in grp_all:
            if groups and u._cap_h <= groups[-1][0]._cap_h * 1.05:
                groups[-1].append(u)
            else:
                groups.append([u])
        for g in groups:
            if len(g) < 3:
                continue
            m = median([u.size for u in g])
            for u in g:
                if u.size != m and 0.75 * m <= u.size <= 1.3 * m:
                    u.size = m
                    n += 1
    return n


def outline_glyph_colors(page, units: list) -> int:
    """윤곽선 글자 OCR 문구의 글자색을 실제 글자 도형의 채움색으로 정한다. OCR 은 둘레 그림에서 색을 재어
    파란 장 제목 옆의 검정 소항목이 파랗게, 파란 제목이 검게 찍혔다 (ARI 안전밸브 설명서 목차)."""
    us = [u for u in units if u.source == "ocr-outline" and u.text]
    if not us:
        return 0
    try:
        gl = [(fitz.Rect(d["rect"]), tuple(d["fill"][:3])) for d in page.get_drawings()
              if d.get("fill") and len(d["fill"]) >= 3 and d.get("rect") is not None
              and 1.5 <= d["rect"].height <= 18 and 0.3 <= d["rect"].width <= 16]
    except Exception:  # noqa: BLE001
        return 0
    n = 0
    for u in us:
        boxes = [fitz.Rect(b[:4]) for b in (getattr(u, "ocr_lines", None) or [])] or [fitz.Rect(u.rect)]
        cnt: dict = {}
        for g, c in gl:
            cx, cy = (g.x0 + g.x1) / 2, (g.y0 + g.y1) / 2
            if any(b.x0 - 0.5 <= cx <= b.x1 + 0.5 and b.y0 - 0.5 <= cy <= b.y1 + 0.5 for b in boxes):
                k = tuple(round(v, 2) for v in c)
                cnt[k] = cnt.get(k, 0) + g.get_area()
        if not cnt:
            continue
        c = max(cnt, key=cnt.get)
        if cnt[c] >= 0.6 * sum(cnt.values()) and 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2] < 0.75:
            if tuple(u.fg or ()) != c:
                u.fg = c
                n += 1
    return n


def _local_rule_cell(r, hl: list, vl: list, size: float):
    """글 상자 r 을 둘러싼 가장 가까운 괘선 네 변으로 만든 칸 (표 찾기가 칸을 못 찾은 쪽 - 선분 경로로 그린 표).
    네 변이 모두 있고 높이가 글자 6줄 이하일 때만."""
    cx, cy = (r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2
    vl = [v for v in vl if v.y0 <= r.y0 - 0.5 and v.y1 >= r.y1 + 0.5]  # 글 줄보다 긴 선만 (글자 'l' 획 도형 제외)
    lefts = [v.x1 for v in vl if v.x1 <= r.x0 + 1.0]
    rights = [v.x0 for v in vl if v.x0 >= r.x1 - 1.0]
    if not lefts or not rights:
        return None
    x0, x1 = max(lefts), min(rights)
    span = lambda h: h.x0 <= max(x0 + 2, cx) and h.x1 >= min(x1 - 2, cx)  # noqa: E731
    tops = [h.y1 for h in hl if h.y1 <= r.y0 + 1.0 and span(h)]
    bots = [h.y0 for h in hl if h.y0 >= r.y1 - 1.0 and span(h)]
    if not tops or not bots:
        return None
    c = fitz.Rect(x0, max(tops), x1, min(bots))
    if c.height > 6 * max(size, 4) or c.height < 0.8 * r.height or c.width < 0.8 * r.width:
        return None
    return c


def assign_outline_table_cells(page, units: list) -> int:
    """윤곽선 글자 OCR 문구가 표 칸 안에 있으면 그 칸을 번역문 한계로 준다 (칸을 넘어 옆·아래 칸을 덮지 않게).
    OCR 엔진은 그림의 괘선으로 칸을 찾는데, 연한 괘선·배경색 줄무늬 표는 칸을 못 찾아 번역문이 칸 밖으로 나갔다."""
    us = [u for u in units if u.source == "ocr-outline" and u.text]
    if not us:
        return 0
    try:
        cells = [fitz.Rect(c) for c in find_table_cells(page)]
        drawings = page.get_drawings()
    except Exception:  # noqa: BLE001
        return 0
    hl, vl = rule_segments(drawings)
    # 색 띠(표 머리줄 파란 바탕)의 위·아래 변도 칸 경계
    for d in drawings:
        q = d.get("rect")
        if d.get("fill") is not None and q is not None and q.width >= 40 and 6 <= q.height <= 200:
            hl.append(fitz.Rect(q.x0, q.y0 - 0.1, q.x1, q.y0 + 0.1))
            hl.append(fitz.Rect(q.x0, q.y1 - 0.1, q.x1, q.y1 + 0.1))
    n = 0
    for u in us:
        r = u.rect
        if u.cell is None:
            cx, cy = (r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2
            cand = [c for c in cells if c.x0 - 1 <= cx <= c.x1 + 1 and c.y0 - 1 <= cy <= c.y1 + 1
                    and c.y0 - 2 <= r.y0 and r.y1 <= c.y1 + 2 and c.x0 - 3 <= r.x0 and c.height <= 6 * max(u.size, 4)]
            if not cand:
                lc = _local_rule_cell(r, hl, vl, u.size or 8.0)
                if lc is not None:
                    cand = [lc]
            if cand:
                u.cell = min(cand, key=lambda c: c.get_area())
                # 칸 아래 괘선을 OCR 이 밑줄로 본 것 → 번역문 밑에 짧은 밑줄이 하나 더 그려졌다 (괘선은 원본 그대로 남으므로 뺀다)
                u.uls = [ul for ul in (u.uls or []) if abs(fitz.Rect(ul["rect"]).y1 - u.cell.y1) > 2.5]
                n += 1
        # 덮개 색은 글자 바로 둘레의 배경색으로 다시 잰다 (OCR 은 넓게 재서 표 머리줄의 파란 배경까지 섞여
        # 흰 칸에 파란 덮개가 생겼다 - ARI 데이터시트 '-10°C to +300°C')
        clip = r + (-1, -1, 1, 1)
        if u.cell is not None:
            clip &= (u.cell + (1.2, 1.2, -1.2, -1.2))
        if clip.is_empty or clip.width < 2 or clip.height < 2:
            continue
        try:
            pix = page.get_pixmap(clip=clip, dpi=96, colorspace=fitz.csRGB, alpha=False)
        except Exception:  # noqa: BLE001
            continue
        sm, cnt = pix.samples, {}
        for k in range(0, len(sm) - 2, 3):
            c = (sm[k], sm[k + 1], sm[k + 2])
            if 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2] >= 150:
                cnt[c] = cnt.get(c, 0) + 1
        if cnt:
            c = max(cnt, key=cnt.get)
            if cnt[c] >= 0.3 * (len(sm) // 3):
                u.bg = (c[0] / 255, c[1] / 255, c[2] / 255)
    return n


def outlined_text_regions(page, words: Optional[list] = None, min_main: int = 6, logos: Optional[list] = None) -> list:
    """글자가 텍스트가 아니라 '윤곽선(벡터 도형)'으로 그려진 영역을 찾는다.
    일부 PDF(제조사 문서를 편집·합본한 것 등)는 목차·주의문·문단 중간 줄을 글자 모양의 채움 도형으로
    바꿔 넣는다 → 텍스트 추출에 안 잡혀 번역이 통째로 빠진다. 이 영역을 OCR 로 읽어 번역하기 위해 찾는다.
    판정: 높이 2.5~14pt 의 채움 도형(글자 1개=도형 1개)이 기준선을 맞춰 한 줄에 6개 이상, 높이가 고르고
    줄이 가로로 길 것. 그림의 잘게 쪼갠 음영 조각(높이 1pt 안팎·들쭉날쭉)은 걸러진다.
    텍스트 레이어 낱말과 겹치는 도형은 제외(이미 텍스트로 번역되는 자리)."""
    try:
        drawings = page.get_drawings()
        if words is None:
            words = [fitz.Rect(w[:4]) for w in page.get_text("words")]
    except Exception:  # noqa: BLE001
        return []
    # 표 칸 세로 괘선: 이웃 칸 글자를 한 줄로 잇지 않는다 (OCR 이 'Safety valve seat leaking. Working pressure …' 처럼
    # 두 칸을 한 문장으로 읽어 번역문이 칸 경계를 넘었다 - ARI 안전밸브 설명서 고장 원인 표)
    vrules = rule_segments(drawings)[1]
    main, tiny = [], []
    dark: list = []  # 검정 계열 글자 상자 (로고·브랜드 문구 구분용)
    blue: list = []  # 순파랑 글자 상자 (목차 제목·링크 글씨)
    for d in drawings:
        if d.get("fill") is None:
            continue
        r = d["rect"]
        if not (0.2 <= r.width <= 16 and 0.2 <= r.height <= 18):
            continue
        if any(r.intersects(w) for w in words):
            continue
        (main if r.height >= 2.5 else tiny).append(fitz.Rect(r))
        if r.height >= 2.5:
            fill = d.get("fill") or ()
            if fill and max(fill[:3]) <= 0.25:
                dark.append(fitz.Rect(r))
            elif fill and len(fill) >= 3 and fill[2] >= 0.5 and fill[0] <= 0.2 and fill[1] <= 0.75:
                # (순파랑 + ARI 데이터시트 소제목의 하늘색 (0, 0.62, 0.88))
                blue.append(fitz.Rect(r))
    if len(main) < min_main:
        return []
    dark_keys = {(round(g.x0, 2), round(g.y0, 2), round(g.x1, 2), round(g.y1, 2)) for g in dark}
    blue_keys = {(round(g.x0, 2), round(g.y0, 2), round(g.x1, 2), round(g.y1, 2)) for g in blue}
    logo_keys: set = set()  # 로고로 뺀 줄의 글자 (영역 판단에서 세지 않는다)
    lines: list[dict] = []
    # 작은 글씨(4~5pt)는 소문자(x 높이 2pt 안팎)가 'tiny' 라 줄 잇기에서 빠지면 대문자·긴 글자 사이가 벌어져
    # 줄이 끊긴다 → 첫 낱말('Flow', 'Max')이 영역에서 빠져 OCR 이 'low up to', 'lax pressure' 로 읽고 원래 글자
    # 'Fl'·'M' 이 번역문 옆에 남았다 (atos C400 - STG 0008-0010 p.1107). 소문자 크기 조각도 줄 잇기에는 쓰고,
    # 글자 줄 판단(개수·높이)은 그대로 큰 글자로만 한다.
    bridge = [t for t in tiny if 1.5 <= t.height < 2.5 and t.width <= 4.5]
    main_ids = {id(g) for g in main}
    for g in sorted(main + bridge, key=lambda r: r.x0):
        for ln in lines:
            h = ln["h"]
            if abs(g.y1 - ln["y1"]) <= 0.35 * h + 1.0 or (g.y0 >= ln["y0"] - 0.3 * h and g.y1 <= ln["y1"] + 0.45 * h):
                if -0.5 * h <= g.x0 - ln["rect"].x1 <= 2.0 * h + 1.0 and not any(
                        ln["rect"].x1 - 0.3 <= (v.x0 + v.x1) / 2 <= g.x0 + 0.3 and v.y0 <= (g.y0 + g.y1) / 2 <= v.y1
                        for v in vrules):
                    ln["rect"] |= g
                    if id(g) in main_ids:
                        ln["gs"].append(g)
                    break
        else:
            lines.append({"rect": fitz.Rect(g), "y1": g.y1, "y0": g.y0, "h": max(g.height, 3.0),
                          "gs": [g] if id(g) in main_ids else []})
    good = []
    # 윤곽선 글자 줄이 여럿인 쪽(글 전체가 윤곽선인 데이터시트)에서는 3~5글자짜리 짧은 칸 글('Body', 'Disc', 'O-ring',
    # 'Parts', 'Pos.')도 글자 줄로 본다. 6글자 미만이라 빠져 표의 부품 이름 일부만 번역되었다 (ARI-SAFE 12/21 데이터시트)
    n_long = sum(1 for ln in lines if len(ln["gs"]) >= min_main)
    for ln in lines:
        hs = [g.height for g in ln["gs"]]
        short = len(hs) < min_main
        if short and not (n_long >= 8 and len(hs) >= 3):
            continue
        mh = median(hs)
        # (10글자 넘는 큰 제목 줄은 18pt 까지: ARI 안전밸브 설명서 표지 굵은 부제목 'Safety valves SAFE' 글자 높이 14.3)
        if not (2.5 <= mh <= 14 or (mh <= 18 and len(hs) >= 10)):
            continue
        if sum(1 for h in hs if 0.55 * mh <= h <= 1.6 * mh) < 0.6 * len(hs):
            continue  # 높이가 들쭉날쭉 → 글자가 아니라 그림 조각
        if ln["rect"].width < (2.0 if short else 3.0) * mh:
            continue  # 세로로 쌓인 조각 → 글자 줄이 아님
        if short and (mh > 9 or any((round(g.x0, 2), round(g.y0, 2), round(g.x1, 2), round(g.y1, 2)) not in dark_keys
                                    and (round(g.x0, 2), round(g.y0, 2), round(g.x1, 2), round(g.y1, 2)) not in blue_keys
                                    for g in ln["gs"])):
            continue  # 짧은 줄은 보통 크기 검정(또는 하늘색 양식 칸 이름 'Fax:', 'Date:') 글자만 (그림 기호·색 로고 조각 제외)
        # 검정(또는 순파랑) 글자가 아닌 줄(흰 글자 로고 'ARI ARMATUREN')은 여기서 뺀다: 문단으로 묶은 뒤 영역 전체를
        # 로고로 보아 버리면 그 옆·아래의 머리말·장 제목까지 통째 번역되지 않았다 (ARI 설명서 '10.0 Dismantling …')
        nd_ = sum(1 for g in ln["gs"] if (round(g.x0, 2), round(g.y0, 2), round(g.x1, 2), round(g.y1, 2)) in dark_keys)
        if nd_ + sum(1 for g in ln["gs"] if (round(g.x0, 2), round(g.y0, 2), round(g.x1, 2), round(g.y1, 2)) in blue_keys) \
                < 0.6 * len(ln["gs"]):
            logo_keys.update((round(g.x0, 2), round(g.y0, 2), round(g.x1, 2), round(g.y1, 2)) for g in ln["gs"])
            if logos is not None:
                logos.append(fitz.Rect(ln["rect"]))  # (OCR 할 때 이 자리는 빼고 읽는다 - 로고를 글로 읽어 덮지 않게)
            continue
        r = fitz.Rect(ln["rect"])
        for t in tiny:  # 마침표·i 점·하이픈 같은 작은 조각은 줄 범위 안이면 포함
            if r.y0 - 1 <= t.y0 and t.y1 <= r.y1 + 1.5 and r.x0 - mh <= t.x0 <= r.x1 + mh:
                r |= t
        good.append({"rect": r, "h": mh})
    rects: list = []
    for ln in sorted(good, key=lambda l: (l["rect"].y0, l["rect"].x0)):  # 세로로 이어지는 줄 → 문단
        r = ln["rect"]
        for k, b in enumerate(rects):
            vgap = r.y0 - b.y1
            xov = min(r.x1, b.x1) - max(r.x0, b.x0)
            if -2 <= vgap <= 1.4 * ln["h"] + 3 and xov > 0.3 * min(r.width, b.width):
                rects[k] = b | r  # (fitz.Rect 의 |= 는 목록 안 원소를 바꾸지 않으므로 직접 넣는다)
                break
        else:
            rects.append(fitz.Rect(r))
    merged = True
    while merged:  # 서로 겹치는 영역 합치기
        merged = False
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                if rects[i].intersects(rects[j]):
                    rects[i] |= rects[j]
                    del rects[j]
                    merged = True
                    break
            if merged:
                break
    out = []
    for r in rects:
        # 본문 윤곽선 글자는 검정. 회색·브랜드 색이 섞인 영역은 로고·슬로건·인증 마크
        # ('Part of your business', 'DNVGL.COM/AF') → 번역해서 덮으면 로고가 망가지므로 제외
        n = sum(1 for g in main if r.contains(g)
                and (round(g.x0, 2), round(g.y0, 2), round(g.x1, 2), round(g.y1, 2)) not in logo_keys)
        nd = sum(1 for g in dark if r.contains(g))
        nb = sum(1 for g in blue if r.contains(g))
        # (검정 + 순파랑 글자로 된 여러 줄 영역도 본문: ARI 안전밸브 설명서 목차는 장 제목이 파란 글씨라
        #  로고로 보아 목차 전체가 번역되지 않았다 - STG 0008-0010)
        # (파란 글씨만으로 된 소제목 줄 'ARI-SAFE-TCP - Standard safety valve D/G/F' 도 본문 - 12/21 데이터시트)
        # (하늘색 양식 칸 이름 'Customer:', 'Date:', 'Fax:' 도 본문: 글자 수가 적어(12개 미만) 빠져 양식 칸 이름만 영어로
        #  남았다 - ARI 'Rupture disc before safety valves - Checklist')
        if n and (nd >= 0.85 * n or (nd >= 0.3 * n and nd + nb >= 0.9 * n and n >= 60) or (nb >= 0.9 * n and n >= 3)):
            out.append(r + (-1.5, -1.5, 1.5, 1.5))
    return out


def outlined_vertical_lines(page, words: Optional[list] = None, regs: Optional[list] = None) -> list:
    """90° 돌려 쓴 윤곽선(벡터 도형) 글자 줄: 세로 방향으로 늘어선 검정 글자 도형 줄의 상자 목록.
    가로로 돌아간 도면 쪽(쪽 전체를 옆으로 눕혀 넣은 분해도)의 머리말·바닥글·절 제목
    ('Operating and installation instructions', '7.2 Representation', '- Translated original instructions -')이
    세로 글자라 가로 OCR 로는 읽히지 않아, 같은 문서의 다른 쪽에서는 번역되는 머리말이 이 쪽만 영어로 남았다
    (ARI 안전밸브 설명서 2-14쪽, STG 0008-0010 p.1637).
    판정: 좌표를 90° 돌려(x↔y) 가로 줄 판정과 같게 본다. 글자 사이 틈이 좁을 것(중앙값 ≤ 글자 두께의 35%):
    왼쪽 정렬 문단의 줄 첫 글자들이 세로로 늘어선 것(틈 = 줄 간격)과 구별한다.
    가로 윤곽선 글자 영역(regs) 안의 도형과 텍스트 낱말과 겹치는 도형은 뺀다."""
    try:
        drawings = page.get_drawings()
        if words is None:
            words = [fitz.Rect(w[:4]) for w in page.get_text("words")]
    except Exception:  # noqa: BLE001
        return []
    regs = regs or []
    gl = []
    gin: list = []
    for d in drawings:
        fill = d.get("fill")
        if fill is None or max(fill[:3]) > 0.25:
            continue
        r = d["rect"]
        if not (0.2 <= r.height <= 16 and 2.5 <= r.width <= 18):
            continue
        if any(r.intersects(w) for w in words):
            continue
        if any(g.contains(r) for g in regs):
            gin.append(fitz.Rect(r))  # 가로 영역 안 도형: 찾은 세로 줄을 위아래로 잇는 데만 쓴다
            continue
        gl.append(fitz.Rect(r))
    if len(gl) < 8 and len(gin) < 12:
        return []

    def _group(glyphs):
        lines_: list = []
        for g in sorted(glyphs, key=lambda r: r.y0):
            for ln in lines_:
                h = ln["h"]
                if (abs(g.x0 - ln["x0"]) <= 0.35 * h + 1.0 or abs(g.x1 - ln["x1"]) <= 0.35 * h + 1.0
                        or (g.x0 >= ln["r"].x0 - 0.3 * h and g.x1 <= ln["r"].x1 + 0.3 * h)):
                    if -0.5 * h <= g.y0 - ln["r"].y1 <= 2.0 * h + 1.0:
                        ln["gaps"].append(g.y0 - ln["r"].y1)
                        ln["r"] |= g
                        ln["gs"].append(g)
                        break
            else:
                lines_.append({"r": fitz.Rect(g), "x0": g.x0, "x1": g.x1, "h": max(g.width, 3.0), "gs": [g],
                               "gaps": [], "inreg": False})
        return lines_

    # 돌린 좌표: 읽는 방향 = 페이지 y, 글자 높이 = 페이지 x 폭
    lines: list = _group(gl) if len(gl) >= 8 else []
    # 표 첫 열 세로 라벨이 통째로 옆 칸('(barg)' 열)과 함께 가로 윤곽선 영역 안에 들어가 씨앗이 없었다
    # (STG p.1662 'Standard safety valve Fig. 921/923' → 가로로 잘못 읽혀 '안전밸브 921/923 표준 도면 번호')
    # → 영역 안 도형으로도 세로 줄을 찾되 더 엄격하게(12글자 이상, 글자 사이 틈 더 좁게)
    for ln in _group(gin) if len(gin) >= 12 else []:
        ln["inreg"] = True
        lines.append(ln)
    out = []
    W = page.rect.width
    for ln in lines:
        hs = [g.width for g in ln["gs"]]
        # (쪽 가장자리의 짧은 바닥글 'Page 2-14' 는 5글자 이상이면 - 본문 쪽에서는 8글자 이상)
        edge = ln["r"].x1 <= page.rect.x0 + 0.12 * W or ln["r"].x0 >= page.rect.x1 - 0.12 * W
        if len(hs) < (12 if ln["inreg"] else 5 if edge else 8):
            continue
        mh = median(hs)
        if not (2.5 <= mh <= 14):
            continue
        if sum(1 for h in hs if 0.55 * mh <= h <= 1.6 * mh) < (0.75 if ln["inreg"] else 0.6) * len(hs):
            continue
        if ln["r"].height < 4.0 * mh or ln["r"].height < 3.0 * ln["r"].width:
            continue
        if ln["inreg"] and ln["r"].width > 3.0 * mh + 2.0:
            continue  # 가로 문단 글자들이 칸 폭만큼 엉겨 붙은 것 (ARI 11쪽 보증 문단) - 세로 한 줄은 폭이 좁다
        if median(ln["gaps"]) > (0.25 if ln["inreg"] else 0.35) * mh:
            continue  # 줄 첫 글자들이 세로로 늘어선 것 (틈 = 줄 간격)
        r = fitz.Rect(ln["r"])
        # 표 첫 열 세로 라벨('Full lift safety valve Fig. 901/902/911/912')의 일부가 이웃 칸 글과 함께 가로 윤곽선
        # 영역으로 잡혀 세로 줄의 절반만 찾았다(STG p.1644) → 같은 세로 띠에서 틈 없이 이어지는 가로 영역 안 도형으로 잇는다
        grown = True
        while grown:
            grown = False
            for g in gin:
                if (r.x0 - 0.35 * mh - 1.0 <= g.x0 and g.x1 <= r.x1 + 0.35 * mh + 1.0 and not r.contains(g)
                        and -0.5 * mh <= max(r.y0 - g.y1, g.y0 - r.y1) <= 0.6 * mh + 0.5):
                    r |= g
                    grown = True
        for d in drawings:  # 마침표·하이픈·작은 글자 조각
            t = d["rect"]
            if (d.get("fill") is not None and t.width < 2.5 and t.height <= 16 and r.x0 - 1.5 <= t.x0
                    and t.x1 <= r.x1 + 1.5 and r.y0 - mh <= t.y0 <= r.y1 + mh):
                r |= t
        if ln["inreg"] and any(r.intersects(o) for o in out):
            continue  # 영역 밖 씨앗으로 이미 찾은 줄
        out.append(r)
    # 나란한 세로 줄(두 줄 머리말)은 한 영역으로
    out.sort(key=lambda r: (r.x0, r.y0))
    merged: list = []
    for r in out:
        for k, b in enumerate(merged):
            gap = r.x0 - b.x1
            yov = min(r.y1, b.y1) - max(r.y0, b.y0)
            if -2 <= gap <= 0.8 * min(r.width, b.width) + 3 and yov > 0.3 * min(r.height, b.height):
                merged[k] = b | r
                break
        else:
            merged.append(fitz.Rect(r))
    return [r + (-1.5, -1.5, 1.5, 1.5) for r in merged]


def vertical_ocr_units(jobs: list, vert_jobs: dict, res: dict) -> list:
    """세로 윤곽선 글자 줄 OCR 결과(돌린 그림 기준 좌표) → 페이지 좌표의 회전 글자 문구.
    같은 영역을 두 방향(k=1: 위→아래로 읽는 글, k=3: 아래→위)으로 읽어 신뢰도·낱말이 나은 쪽을 쓴다."""
    by_reg: dict = {}
    for i, (vr, k) in vert_jobs.items():
        by_reg.setdefault((jobs[i][0], tuple(round(v, 2) for v in vr)), []).append((i, k))
    out = []
    for (pno, _), lst in by_reg.items():
        best = None
        for i, k in lst:
            bl = [b for b in res.get(i, []) if re.search(r"[A-Za-z]{2,}", b.text)]
            ws = [w for b in bl for w in re.findall(r"[A-Za-z]{3,}", b.text)]
            # (신뢰도 우선: 거꾸로 읽은 쪽도 엉터리 낱말 'LoLS OOOLOVOVOO' 을 내므로 낱말 수는 동점일 때만)
            score = (sum(b.conf * len(b.text) for b in bl) / max(1, sum(len(b.text) for b in bl)) if bl else 0,
                     len(ws))
            if best is None or score > best[0]:
                best = (score, i, k, bl)
        if not best or not best[3]:
            continue
        _, i, k, bl = best
        clip = fitz.Rect(jobs[i][2])
        vr = vert_jobs[i][0]
        W, H = clip.width, clip.height

        def back(r, k=k, clip=clip, W=W, H=H):
            X0, Y0, X1, Y1 = r[:4]
            if k == 1:
                return fitz.Rect(clip.x0 + W - Y1, clip.y0 + X0, clip.x0 + W - Y0, clip.y0 + X1)
            return fitz.Rect(clip.x0 + Y0, clip.y0 + H - X1, clip.x0 + Y1, clip.y0 + H - X0)

        for b in bl:
            good = [w for w in re.findall(r"[A-Za-z]{3,}", b.text) if re.search(r"[aeiouyAEIOUY]", w)]
            # 낱말 하나뿐인 줄은 확실히 읽혔을 때만 (STG p.2398 '72 Renresentatic' 처럼 굵은 제목을 잘못 읽은 것 제외)
            if b.conf < 85 and len(good) < 2:
                continue
            # 글자보다 숫자·기호가 많은 줄은 도면 치수·날짜·문서번호 (STG p.2641 'bore 6,604 (0.26)',
            # p.4914 '1/07 2022', 'Rev. 0040401000') → 번역할 글이 아니다
            if sum(len(w) for w in good) < 0.5 * len(re.sub(r"\s", "", b.text)):
                continue
            pr = back(b.rect)
            c = fitz.Point((pr.x0 + pr.x1) / 2, (pr.y0 + pr.y1) / 2)
            if not (vr + (-3, -3, 3, 3)).contains(c):
                continue  # 넓혀 읽은 범위의 다른 글 (옆 줄·로고)
            u = block_to_unit(pno, b)
            u.scope_keep = ""  # (돌린 그림에서는 가로 글자 - '세로 글자(스캔)' 판정은 해당 없음)
            u.text = fix_ocr_paren_initial(u.text)
            u.rect = pr
            u.ocr_lines = [tuple(back(ln)) for ln in (getattr(b, "lines", None) or []) if len(ln) >= 4]
            u._ocr_line_texts = []
            u.uls = []
            u.cell = None
            u.source = "ocr-outline"
            u.rotated = True
            u.dirn = (0.0, 1.0) if k == 1 else (0.0, -1.0)
            # 회전 글자 배치는 상자 두께(가로 폭)를 줄 높이로 쓴다: OCR 상자는 글자 잉크만 잡으므로 줄 수만큼 넓힌다
            # (글자 윗부분 쪽은 그대로 두고 밑줄 쪽으로)
            need = max(1, b.n_lines) * u.size * LINE_H
            if u.rect.width < need:
                if k == 1:
                    u.rect.x0 = u.rect.x1 - need
                else:
                    u.rect.x1 = u.rect.x0 + need
            out.append(u)
    return out


def dot_leader_rects(drawings) -> list:
    """점선(……) 칸 줄: 작은 점 도형이 한 줄에 고르게 8개 이상 늘어선 것의 상자 목록.
    양식 줄 'To ARI-Armaturen to the att. of Mrs./Mr. ………… Fax No. +49 …' 을 OCR 이 점선까지 'ccccsssss…' 로 읽어
    줄째 엉터리로 버려졌다 → OCR 할 때만 점선을 지우고 읽는다 (결과 쪽의 점선은 그대로)."""
    dots = []
    for d in drawings:
        if d.get("fill") is None:
            continue
        r = d["rect"]
        if 0.3 <= r.width <= 1.6 and 0.3 <= r.height <= 1.6 and abs(r.width - r.height) <= 0.6:
            dots.append(fitz.Rect(r))
    rows: dict = {}
    for r in dots:
        rows.setdefault(round((r.y0 + r.y1) / 2 * 2) / 2, []).append(r)
    out = []
    for _, rs in rows.items():
        rs.sort(key=lambda r: r.x0)
        run = [rs[0]]
        for r in rs[1:] + [None]:
            if r is not None and 0 <= r.x0 - run[-1].x1 <= 4.0:
                run.append(r)
                continue
            if len(run) >= 8:
                u = fitz.Rect(run[0])
                for q in run[1:]:
                    u |= q
                out.append(u + (-0.3, -0.3, 0.3, 0.3))
            if r is not None:
                run = [r]
    return out


def text_image_regions(page, min_white: float = 0.6) -> list:
    """표·문서를 스크린샷으로 붙인 큰 그림: 폭 25%·높이 8% 이상이고 흰 배경이 60% 이상.
    현장 사진은 흰 배경이 0~45% 라 제외된다 (내화물 정비 매뉴얼: 점검표 82%·70%, 사진 0~45%)."""
    out = []
    W, H = page.rect.width, page.rect.height
    for im in page.get_image_info():
        r = fitz.Rect(im["bbox"]) & page.rect
        if r.is_empty or r.width < 0.25 * W or r.height < 0.08 * H:
            continue
        try:
            s = page.get_pixmap(clip=r, dpi=40, colorspace=fitz.csGRAY).samples
        except Exception:  # noqa: BLE001
            continue
        if s and sum(s.count(bytes([v])) for v in range(225, 256)) >= min_white * len(s):
            out.append(r)
    return out


_OCR_MIXED_RE = re.compile(r"[a-z][A-Z]|^[A-Z]{2,}[a-z]")  # 'PeCormTHANenNded', 'USagde', 'ADOVe'
# 숫자 자리에 다른 글자가 끼어든 OCR 수치: '$38 °C'(538), '(B50 °F)'(850), '595 *C', '(850 "F}'
_OCR_BAD_NUM_RE = re.compile(r"[$§£]\s?\d|\b[BOSlI]\d{2,}\s?°|\d[Oo]\d|\d\s?[*\"]\s?[CF]\b|°\s?[CF]\s?\}")


def ocr_garbage_ratio(texts: list) -> tuple[float, int]:
    """그림 속 글자 OCR 결과가 엉터리인 정도: (엉터리 비율, 엉터리 수).
    엉터리 = 낱말 안에서 대소문자가 뒤섞인 것('PeCormTHANenNded', 'USagde', 'OFeT'), 모음 없는 3글자 이상 소문자 낱말,
    3글자 이상 낱말이 하나도 없는 글자 조각('oe', 'ly', 'Lf', 'TG') - 저해상도 표 그림을 잘못 읽은 결과."""
    bad = tot = 0
    for t in texts:
        if not re.search(r"[A-Za-z]", t or ""):
            continue  # 숫자만 있는 칸은 판단에서 뺀다
        ws = re.findall(r"[A-Za-z]{3,}", t)
        if not ws:
            tot += 1
            if not re.search(r"\d", t):
                bad += 1  # 숫자도 긴 낱말도 없는 글자 조각
            continue
        for w in ws:
            tot += 1
            if _OCR_MIXED_RE.search(w) or (not re.search(r"[aeiouyAEIOUY]", w) and not (w.isupper() and len(w) <= 5)):
                bad += 1
    return (bad / tot if tot else 0.0), bad


def clean_ocr_image_text(t: str) -> str:
    """표 스크린샷 OCR 잡음 정리: 칸 테두리선을 읽은 '|', 물음표 앞 따옴표('operation’?'), 괄호 '{'."""
    t = re.sub(r"^[\s|]+|[\s|]+$", "", t)
    t = re.sub(r"\s*\|\s*", " ", t) if t.count("|") == 1 else t
    t = re.sub(r"[’'`‘]\s*\?", "?", t)
    if "{" in t and "}" not in t:  # 짝 없는 '{' 는 '(' 오인식: 이미 여는 괄호가 충분하면 지운다
        t = t.replace("{", "(" if t.count("(") < t.count(")") else "")
    return t.strip()


def merge_image_cells(units: list) -> list:
    """표 그림에서 같은 칸('Refractory Condition' / '& Operating Status')이 두 덩어리로 읽힌 것을 읽는 순서대로
    하나로 합친다 → 따로 번역돼 칸 안에서 줄이 어긋나는 것을 막는다. 반환: 합쳐져 없어진 단위들."""
    gone = []
    groups: dict = {}
    for u in units:
        if u.cell is None:
            continue
        key = (u.page, round(u.cell.x0), round(u.cell.y0), round(u.cell.x1), round(u.cell.y1))
        groups.setdefault(key, []).append(u)
    for us in groups.values():
        if len(us) < 2:
            continue
        us.sort(key=lambda u: (u.rect.y0, u.rect.x0))
        head = us[0]
        for v in us[1:]:
            head.text = f"{head.text} {v.text}".strip()
            head.rect |= v.rect
            head.ocr_lines += v.ocr_lines
            head.uls += v.uls
            head.conf = min(head.conf, v.conf)
            head.notes += [n for n in v.notes if n not in head.notes]
            gone.append(v)
    return gone


_NUMTOK_RE = re.compile(r"^[^A-Za-z]*$|^[^A-Za-z]*\d|^(?:mm|cm|m|kg|bar|mbar|kPa|MPa|psi|°C|°F|h|min|s|L)\W*$", re.I)


def split_numeric_image_unit(page, u, ocr) -> list:
    """표 그림의 숫자 든 칸을 '글자 낱말 묶음' 단위로 쪼갠다. 숫자·부호·단위 낱말(<, 10, mm, 60%, ≤)은 단위로
    만들지 않아 원본 그림 그대로 남고, 사이의 글자 묶음('Width', 'Residual thickness', 'or exposed stud pin')만
    번역해 그 자리에 덮어 쓴다. 낱말 위치를 못 얻으면 [] (→ 칸 전체 원문 유지)."""
    if ocr is None:
        return []
    box = (u.cell or u.rect) + (1.0, 1.0, -1.0, -1.0)
    try:
        import cv2  # noqa: PLC0415
        dpi = ocr.dpi
        gray = cv2.cvtColor(ocr.render(page, clip=box, dpi=dpi), cv2.COLOR_RGB2GRAY)
        words = ocr._tess(gray, 6)
    except Exception:  # noqa: BLE001
        return []
    sc = dpi / 72.0
    ws = []
    for w in words:
        t = (w.text or "").strip()
        if not t:
            continue
        r = fitz.Rect(box.x0 + w.x0 / sc, box.y0 + w.y0 / sc, box.x0 + w.x1 / sc, box.y0 + w.y1 / sc)
        ws.append((r, t))
    if not ws:
        return []
    ws.sort(key=lambda x: (round(x[0].y1 / max(u.size, 4.0)), x[0].x0))
    segs, cur = [], []
    for r, t in ws:
        is_txt = not _NUMTOK_RE.match(t) and re.search(r"[A-Za-z]{2,}", t)
        joinable = cur and re.fullmatch(r"[:/,&\-–]+", t)  # 낱말 사이 ':' '/' ',' 는 묶음에 포함
        same_line = cur and abs(r.y1 - cur[-1][0].y1) < 0.6 * max(r.height, cur[-1][0].height)
        if (is_txt or joinable) and (not cur or same_line):
            cur.append((r, t))
        else:
            if cur:
                segs.append(cur)
            cur = [(r, t)] if is_txt else []
    if cur:
        segs.append(cur)
    # 칸을 다시 읽은 낱말이 처음 OCR 문구와 맞아야 한다. 큰 칸(여러 줄 주석·표 전체)을 다시 읽으면 저해상도 그림에서
    # 엉터리('PeCormTHANenNded', 'ee', 'ay')가 나와 그대로 번역·덮어쓰기된다(게이트밸브 압력-온도 표)
    # → 다시 읽은 글자 낱말의 80% 이상이 원래 문구에 있을 때만 쪼갠다. 아니면 [] (칸 전체 원문 유지)
    orig = {w.lower() for w in re.findall(r"[A-Za-z]{2,}", u.text or "")}
    seg_ws = [w.lower() for sg in segs for _, t in sg for w in re.findall(r"[A-Za-z]{2,}", t)]
    if not seg_ws or sum(1 for w in seg_ws if w in orig) < 0.8 * len(seg_ws):
        return []
    out = []
    for sg in segs:
        while sg and re.fullmatch(r"[:/,&\-–]+", sg[-1][1]):  # 끝에 남은 구두점은 원본 그대로
            sg = sg[:-1]
        if not sg or not re.search(r"[A-Za-z]{2,}", " ".join(t for _, t in sg)):
            continue
        rr = fitz.Rect(sg[0][0])
        for r, _ in sg[1:]:
            rr |= r
        v = Unit(page=u.page, idx=0, rect=fitz.Rect(rr), text=clean_text(" ".join(t for _, t in sg)), size=u.size,
                 color=0, bold=u.bold, origin_y=rr.y1 - 0.18 * rr.height, align="left", ocr=True, source="ocr-image",
                 conf=u.conf, cell=rr + (-1.6, -1.6, 1.6, 1.6), fg=u.fg, bg=u.bg)
        v.ocr_lines = [tuple(rr)]
        v.notes = list(u.notes)
        out.append(v)
    return out


def keep_image_numeric_cells(units: list) -> None:
    """표·문서 그림(저해상도 스크린샷)에서 숫자가 든 칸은 번역하지 않고 원본 그림 그대로 둔다.
    작은 부호(<, ≤, ≥)를 OCR 이 '=' 로 읽거나 빼먹어('Width < 10 mm' → 'Width = 10 mm') 점검 기준이
    틀리게 번역될 위험이 있다. 같은 칸의 다른 줄도 함께 원문 유지(한 칸 안에서 한글·영어 섞임 방지)."""
    def same(a, b) -> bool:  # 같은 칸: 칸 경계가 거의 같다 (겹친 넓이가 둘 다의 80% 이상)
        i = (a & b).get_area()
        return i > 0.8 * a.get_area() and i > 0.8 * b.get_area()

    for u in units:
        if u.cell is None and len(re.findall(r"\b[a-z]{2,}\b", u.text)) >= 6:
            continue  # 그림으로 넣은 설명 문단('Group 1: Large machines with rated power above 300 kW …')은 번역
        box = u.cell or u.rect
        if any(v.page == u.page and (v is u or (u.cell is not None and v.cell is not None and same(u.cell, v.cell)))
               and re.search(r"\d", v.text) for v in units):
            u.scope_keep = "그림 속 수치·부호 → 원문 유지 (OCR 오인식 위험, 필요하면 '수정 번역(입력)' 열에 입력)"


def keep_suspect_image_numbers(units: list, regions: list) -> None:
    """표·문서 그림의 문장 속 수치가 OCR 오인식으로 보이면('At temperature over $38 °C' ← 538, '(B50 °F)' ← 850)
    번역문에 틀린 수치가 들어가므로 원문 그림 그대로 둔다. 같은 그림 안의 수치가 든 다른 문장(주석 목록)도 함께
    원문 유지 - 주석 (a)~(m) 중 일부만 번역되어 섞이지 않게. 수치 없는 문장('All data, subject to …')은 번역."""
    for pno, _mode, clip in regions:
        inside = [u for u in units if u.page == pno and not u.scope_keep
                  and fitz.Rect(clip).contains(fitz.Point((u.rect.x0 + u.rect.x1) / 2, (u.rect.y0 + u.rect.y1) / 2))]
        if not any(_OCR_BAD_NUM_RE.search(u.text or "") for u in inside):
            continue
        for u in inside:
            if re.search(r"\d", u.text or "") and re.search(r"[A-Za-z]{3,}", u.text or ""):
                u.scope_keep = "그림 속 수치 OCR 오인식 의심 → 원문 유지 (필요하면 '수정 번역(입력)' 열에 입력)"


def _page_char_boxes(page) -> list:
    """쪽의 글자 하나하나 상자 (지우기 경계를 글자 단위로 정할 때)."""
    out = []
    try:
        for bl in page.get_text("rawdict", flags=TEXT_FLAGS).get("blocks", []):
            for ln in bl.get("lines", []):
                for sp in ln.get("spans", []):
                    for ch in sp.get("chars", []):
                        if ch.get("c", "").strip():
                            out.append(fitz.Rect(ch["bbox"]))
    except Exception:  # noqa: BLE001
        pass
    return out


def column_right(u, units: list, page_rect, hedges=None) -> float:
    """이 문구가 속한 단의 오른쪽 끝: 같은 단(이 문구 오른쪽 끝보다 왼쪽에서 시작하는) 원문 글자나 단 폭 가로선
    (표 테두리·구분선, 쪽 폭 40% 이상)이 가장 멀리 간 오른쪽 끝. 머리말·바닥글(쪽 위/아래 8%)은 제외
    → 2단 편집에서 왼쪽 단 글이 오른쪽 단 빈자리로 번지지 않는다."""
    H, W = page_rect.height, page_rect.width
    top, bot = page_rect.y0 + 0.08 * H, page_rect.y1 - 0.08 * H
    xs = [o.rect.x1 for o in units
          if o is not u and not o.ocr and o.text and not o.rotated and o.rect.x0 < u.rect.x1 - 5
          and o.rect.y0 > top and o.rect.y1 < bot and o.rect.x1 <= page_rect.x1 - 12]
    near = 10 * max(u.size, 6.0)  # 이 문단 근처(위아래 글자 10줄 이내)의 표·구분선만 — 먼 곳의 전체 폭 띠는 제외
    xs += [x1 for y, x0, x1 in (hedges or [])
           if top < y < bot and x1 - x0 >= 0.4 * W and x0 < u.rect.x1 - 5 and x1 <= page_rect.x1 - 12
           and u.rect.y0 - near < y < u.rect.y1 + near]
    return max([u.rect.x1] + xs)


def is_garbled_text(t: str) -> bool:
    """글자 코드표가 깨진 글꼴에서 나온 문자열: 영어 문서에 나올 일 없는 라틴 확장 문자(Ă ƌ ď Ž Ŷ ...)가
    3개 이상이고 글자 중 15% 이상 ('We reserve ƌŝŐŚƚƐ ĨŽƌ all ƚŚĞ ...', 'ZWd& ; ĂƌďŽŶͬ')."""
    ext = len(re.findall(r"[\u0100-\u024f]", t))
    letters = len(re.findall(r"[A-Za-z\u00c0-\u024f]", t))
    return ext >= 3 and ext >= 0.15 * max(1, letters)


OCR_GE_RE = re.compile(r"(?<![\w.,])2\s(?=\d{1,3}(?:[.,]\d+)?\s?%)")  # OCR 'x 2 85%' → '≥ 85%'

# 데이터시트/사양서 계열로 원문유지된 페이지만 '설명 문장은 번역' 예외 대상.
# (목록·BOM·인증서·보고서·도면 계열은 지금처럼 페이지 통째로 원문 유지)
DS_PROSE_REASON_RE = re.compile(
    r"data\s*sheets?|instrument\s+specification|specification\s+sheet|technical\s+data|performance\s+data|"
    r"design\s+data|catalogu?e|brochure|material\s+specification|fuel\s+specification|표 칸의 대문자 항목|적합성 선언서|"
    r"^그래프|scheme'|도면/다이어그램으로 판단\(선 많고|제외 문서 제목 '(?:wiring|circuit|connection)\s+diagram'", re.I)
# 전부 번역 모드(scope 'all', 기본 - 2026-12-15 사용자 지시)에서도 원문 유지하는 문구 (나머지 원문 유지 판단은 모두 풀어 번역)
#  - 반드시 원문(사용자 지시): 병기(영어 외 언어)·부품목록(BOM) 표·표 Tag/Model/Code/Value/Unit 열·운전 화면
#  - 원본에 이미 있는 한글·검토 의견: 영한 병기·검토 마크업
#  - 레이아웃 안전(다시 그리면 깨지거나 겹침): 글자 인코딩 깨짐·글자깨짐 쪽 번호·OCR 못 읽은 표·세로 글자·
#    사진/무늬 배경 위·로고·그림 속 수치(OCR 오인식)·아주 작은 글자·파일 이름·글머리 기호
ALL_SCOPE_KEEP_RE = re.compile(
    r"^(?:검토 마크업|영한 병기|병기|마크업|글자 인코딩|글자깨짐|표에 글자 인코딩|OCR 로 못 읽은|세로 글자|회전|사진|로고|"
    r"그림 속 수치|그림 속 아주 작은|파일/문서 이름|글머리 기호|부품목록 표|운전 화면|주문 코드표|안전 표지 신호어|배치도 부품 범례|제품 모델명|코드 줄|"
    r"표 '(?!(?i:parameter|signal))[^']*' 열)")
# 전부 번역 모드에서도 쪽 단위로 원문 유지하는 부품목록(BOM) 쪽 ('3.5.3.1 General assembly and parts list type GL':
# 표로 인식되지 않은 '101 Body / 102 End cover' 목록) → 절 제목·그림 제목·설명 문장만 번역
BOM_PAGE_REASON_RE = re.compile(r"제외 문서 제목 '(?:(?:spare\s+)?parts?\s+list|bill\s+of\s+materials?|bom)'", re.I)
# 전부 번역 모드에서도 쪽 단위 판단을 지키는 도면 쪽: 그림 라벨은 원문, 절 제목·설명 문장·Note 만 번역
# (회로도·결선도·P&ID 라벨까지 번역하면 글자가 작아지고 겹쳐 조잡해진다 - STG 0008-0010, 0045_1 93쪽 방식)
DRAWING_PAGE_REASON_RE = re.compile(
    r"^(?:도면 페이지|회로도/도면|도면/리스트 페이지)|"
    r"제외 문서 제목 '(?:p\s*&\s*i\s*d|piping\s+(?:and|&)|process\s+flow|pfd|[\w\s]*diagram|general\s+arrangement|"
    r"ga\s+drawing|arrangement\s+drawing|dimension(?:al)?\s+drawing|hook[\s-]*up|[\w\s|]*scheme)'", re.I)
# 표제란으로 판단한 도면 쪽 ('도면 페이지 (표제란 …)', '회로도/도면 페이지 (표제란 …)', '도면/리스트 페이지 (아래쪽 표제란 …)')
DRAWING_TB_REASON_RE = re.compile(r"^(?:도면 페이지|회로도/도면|도면/리스트 페이지)")
# ('도면/다이어그램으로 판단(선 많고 짧은 라벨 위주)' 은 짐작이라 대부분 그림 많은 매뉴얼·카탈로그 쪽이다
#  (STG 25쪽 중 24쪽, 0045_1 SMC·CMO 데이터시트 212·316·565쪽) → 표제란 낱말이 4가지 이상일 때만 도면으로 본다)
GUESSED_DRAWING_RE = re.compile(r"^도면/다이어그램으로 판단")
# 전부 번역 모드에서도 쪽 통째 원문: A3 이상 표제란 도면(STG 회로도·GA 도면), 운전 화면, 화면 캡처 제목 쪽
WHOLE_KEEP_REASON_RE = re.compile(r"^(?:대형 페이지|운전 화면)|제외 문서 제목 '(?:dcs|plc|hmi)\s+screen'", re.I)
# 주문 코드표 쪽 (AVS 'TILAUSOHJE / ORDERING INFORMATION': 77-40-FB-S1-50-C 코드와 'CODE' 열 표들)
ORDER_CODE_REASON = "주문 코드표 쪽(ORDERING INFORMATION) → 원문 유지"
_ORDER_TITLE_RE = re.compile(r"^(?:ordering\s+information|how\s+to\s+order|ordering\s+code|order\s+code)$", re.I)
_CODE_HDR_RE = re.compile(r"^(?:code|koodi|codice|código|kod|kode|koda)$", re.I)


def ordering_code_page(page, us: list) -> bool:
    """주문 코드표 쪽: 쪽 위쪽 30% 안에 'ORDERING INFORMATION'(How to order) 제목이 따로 있고,
    'CODE' 머리글 칸이 3개 이상인 쪽 (선택 항목마다 코드 열이 붙은 표 묶음).
    항목 이름·코드가 짝을 이룬 약어 표라 번역하면 코드와 뜻이 어긋나 보인다 → 쪽 통째 원문
    (0042_1 AVS 볼밸브 13·25·38쪽, 사용자 지시). SMC 'How to Order' 처럼 CODE 열이 없는 쪽은 해당 없음."""
    H, y0 = page.rect.height, page.rect.y0
    title = any(_ORDER_TITLE_RE.match((u.text or "").strip()) and u.rect.y1 <= y0 + 0.3 * H for u in us)
    if not title:
        return False
    return sum(1 for u in us if _CODE_HDR_RE.match((u.text or "").strip())) >= 3
# 그림·표 제목 ('Fig. 3.5.3.1 GL standard execution.', 'Figure 4 …', 'Table 2 …')
CAPTION_LINE_RE = re.compile(r"^(?:fig(?:ure)?\.?|table|tab\.)\s*\d+(?:\.\d+)*\.?\s+[A-Za-z]", re.I)
# ('도면/다이어그램으로 판단(선 많고 짧은 라벨 위주)': 선이 많아 도면으로 본 매뉴얼·카탈로그 쪽도 절 제목과 설명 문장
#  ('4.1 Type of packaging' / 'Normally, the dust collector is supplied …', 표 아래 각주 'Noise measured at 1 m …')은
#  번역하고 그림 라벨·수치는 원문 - 0045_1 93·97·100·32·33쪽이 통째로 영어로 남던 문제, 사용자 요청)
# 그래프·개략도 쪽: 축 이름·변수 이름('Inlet steam pressure (Nom.)')은 그래프의 일부 → 더 엄격한 '문장'만 번역
GRAPH_PROSE_REASON_RE = re.compile(r"^그래프|scheme'", re.I)
# ('데이터시트/양식 페이지 (표제 'X')' 는 X 가 위 키워드일 때만 해당 — 표제가 'Certificates'·'P&ID' 면 제외)
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'’-]+")
FORM_FIELD_RE = re.compile(r"^[^:]{1,45}:\s*[^:]{0,45}$")  # '칸 이름: 값' (값이 없어도 됨)
# 구분자: '/', 'of', 그리고 '/' 가 'I'·'|'·'l' 로 찍힌 경우 (KSB 0045 데이터시트 'Page: 4 I 6' - 이 쪽만 묶음에서 빠져
# 1~3/6쪽은 원문, 4~6/6쪽은 번역으로 갈렸다)
SUBDOC_PAGE_RE = re.compile(r"\bPage\s*:?\s*(\d{1,3})\s*(?:/|of|[I|l])\s*(\d{1,3})\b", re.I)
# 같은 문서 안에서 '다수결'로 바꿔도 되는 약한 원문유지 판정 (제목·선 개수·이웃 쪽 추정). A3·도면 표제란·그림 조각 등은 제외
SOFT_KEEP_RE = re.compile(r"^(?:제외 문서 제목|데이터시트/양식|도면/다이어그램으로 판단|앞뒤 쪽이 모두 원문 유지)")
# 부품목록(BOM) 쪽 사유: 같은 문서 다수결로 번역 쪽에 맞추지 않는다 (사용자 요청: BOM 은 원문 유지)
_BOM_REASON_RE = re.compile(r"(?i)parts?\s*list|spare\s+parts|bill\s+of\s+materials?|list\s+of\s+(?:components|parts)|"
                            r"parts\s+and\s+materials|부품\s*목록|부품목록")


def unify_keep_tables(units: list) -> int:
    """같은 양식의 표는 문서 전체에서 같게: 어느 쪽에서 '수치 위주 표'로 원문 유지된 표와 행·열 이름이
    대부분(60% 이상) 같은 표는, 행 수가 적어 기준에 못 미쳤어도 같이 원문 유지한다
    (예: 소음 표 3쪽 중 마지막 쪽만 머리글이 번역되던 문제). 반환: 바꾼 문구 수."""
    tables: dict = {}
    for u in units:
        if u.tkey and not u.rotated:
            tables.setdefault((u.page, u.tkey[0]), []).append(u)

    def labels(us):
        # 낱말 이름만 (단위 'bar', 'psi', 'kPa' 같은 짧은 기호는 여러 표에 흔해서 같은 양식의 근거가 못 된다)
        return {re.sub(r"\s+", " ", u.text.strip()).lower() for u in us if re.search(r"[A-Za-z]{4,}", u.text)}

    kept = [labels(us) for us in tables.values()
            if any((u.scope_keep or "").startswith("수치 위주 표") for u in us)]
    kept = [k for k in kept if len(k) >= 3]
    n = 0
    for key, us in (tables.items() if kept else ()):
        if any((u.scope_keep or "").startswith("수치 위주 표") for u in us):
            continue
        lb = labels(us)
        if len(lb) < 3:
            continue
        if any(len(lb & k) >= 0.6 * len(lb) for k in kept):
            for u in us:
                if not u.scope_keep:
                    u.scope_keep = "수치 위주 표 → 원문 유지 (같은 양식의 다른 표와 통일)"
                    n += 1
    # 머리글 행 전체가 같은 표 ('DN | D | b | K | d | L | approx. kg (lbs)'): 짧은 기호 머리글이 대부분이라 위 규칙에
    # 안 걸리는 표도, 앞쪽에서 넘어온 두 줄짜리 표처럼 행 수가 적어 수치표 기준에 못 미친 표를 같게 원문 유지
    def header_sig(us):
        top = min(u.rect.y0 for u in us)
        row = sorted((u for u in us if u.rect.y0 <= top + 0.6 * max(u.size, 1.0)), key=lambda u: u.rect.x0)
        return tuple(re.sub(r"\s+", " ", u.text.strip()).lower() for u in row)

    kept_sigs = {header_sig(us) for us in tables.values()
                 if any((u.scope_keep or "").startswith("수치 위주 표") for u in us)}
    kept_sigs = {sg for sg in kept_sigs if len(sg) >= 4}
    for key, us in tables.items():
        if any((u.scope_keep or "").startswith("수치 위주 표") for u in us):
            continue
        if header_sig(us) in kept_sigs:
            for u in us:
                if not u.scope_keep:
                    u.scope_keep = "수치 위주 표 → 원문 유지 (같은 양식의 다른 표와 통일)"
                    n += 1
    # 표 인식이 안 된 같은 양식의 표(분출 용량 표 3쪽 중 첫 쪽만 괘선 인식 실패 → 'Size'·'Coefficient of discharge'
    # 만 번역됨): 표 밖 짧은 문구 중 원문 유지 표의 행·열 이름과 똑같은 것이 한 쪽에 3개 이상이고
    # 그 표 이름의 60% 이상이면 같이 원문 유지
    by_page: dict = {}
    table_pages = {u.page for u in units if u.tkey}  # 표가 인식된 쪽은 위 규칙으로 충분 (그림 라벨·쪽 제목은 건드리지 않는다)
    for u in units:
        if u.tkey or u.scope_keep or u.rotated or len(u.text.split()) > 5 or u.page in table_pages:
            continue
        lab = re.sub(r"\s+", " ", u.text.strip()).lower()
        if re.search(r"[A-Za-z]{4,}", lab):
            by_page.setdefault(u.page, []).append((lab, u))
    for lst in by_page.values():
        for k in kept:
            hit = [u for lab, u in lst if lab in k]
            if len(hit) >= 3 and len({re.sub(r"\s+", " ", u.text.strip()).lower() for u in hit}) >= 0.6 * len(k):
                for u in hit:
                    u.scope_keep = "수치 위주 표 → 원문 유지 (같은 양식의 다른 표와 통일)"
                    n += 1
                break
    return n


def running_band_ids(pages: list, per_page: dict, scopes: dict, doc) -> set:
    """원문 유지 쪽(도면·데이터시트)에 있는 머리말·바닥글 중, 같은 글이 다른 번역 쪽에서 번역되는 것(id).
    매뉴얼 부록 도면 쪽의 '13 Annex / 13.2 Dimensional drawing', 'Assembly and operating manual …' 이
    앞뒤 쪽에선 한글인데 도면 쪽에서만 영어로 남지 않게 한다."""
    band: dict = {}
    for p in pages:
        H = doc[p].rect.height
        y0 = doc[p].rect.y0
        # 쪽 위에서 시작해 아래로 길게 이어지는 표(앞쪽에서 넘어온 부품 목록의 반복 머리글 'Part No.'/'Description')는
        # 머리말이 아니다 - 머리글만 한글, 행은 영어로 남던 문제 (KSB 0045 부품 목록 표 이어지는 쪽)
        tab_bottom: dict = {}
        for u in per_page.get(p, []):
            if u.tkey:
                k = u.tkey[0]
                tab_bottom[k] = max(tab_bottom.get(k, 0.0), u.rect.y1)
        for u in per_page.get(p, []):
            if u.rotated or not re.search(r"[A-Za-z]{3,}", u.text):
                continue
            if u.tkey and tab_bottom.get(u.tkey[0], 0.0) > y0 + 0.2 * H:
                continue
            # (두 줄 머리말 'INSTALLATION / OPERATION' / '/MAINTENANCE MANUAL' 은 아랫줄이 10% 선을 조금 넘는다)
            if (u.rect.y1 <= y0 + 0.1 * H or (u.rect.y0 <= y0 + 0.08 * H and u.rect.y1 <= y0 + 0.13 * H)
                    or u.rect.y0 >= y0 + 0.9 * H):
                band.setdefault(re.sub(r"\s+", " ", u.text.strip()), []).append((p, u))
    out = set()
    cert = {p for p in pages if (scopes.get(p, (True, ""))[1] or "").startswith("인증서/성적서")}
    for t, lst in band.items():
        lst = [(p, u) for p, u in lst if p not in cert]  # 인증서·성적서 쪽은 머리말·바닥글까지 원문 그대로
        pgs = {p for p, _ in lst}
        if len(pgs) < 3 or not any(scopes.get(p, (True, ""))[0] for p in pgs):
            continue
        out |= {id(u) for p, u in lst if not scopes.get(p, (True, ""))[0]}
    return out


_HARD_KEEP_TITLE_RE = re.compile(r"(?i)'[^']*(?:parts?\s*list|spare\s*parts|bill\s+of\s+material|wiring|diagram|drawing|"
                                 r"p\s*&\s*id|schematic|certificate)[^']*'")


def unify_running_header_scopes(pages: list, per_page: dict, scopes: dict, doc) -> int:
    """머리말(쪽 위 띠의 글, 숫자 제외)이 같은 연속 쪽 묶음(매뉴얼의 한 장)에서 대부분이 번역 쪽이면,
    제목 키워드('Technical data')만으로 원문 유지된 쪽도 같은 장의 다른 쪽처럼 번역한다.
    (예: '3 Technical data' 장의 3.1 쪽만 영어로 남고 3.2·3.3 쪽은 번역되던 문제) 반환: 바꾼 쪽 수."""
    def band(p):
        H, y0 = doc[p].rect.height, doc[p].rect.y0
        ws = {re.sub(r"\d+", "#", u.text.strip().lower()) for u in per_page.get(p, [])
              if not u.rotated and u.rect.y1 <= y0 + 0.08 * H and re.search(r"[A-Za-z]{3,}", u.text)}
        return frozenset(ws)

    groups, cur, cur_b = [], [], None
    for p in sorted(pages):
        b = band(p)
        if b and cur and b == cur_b and p == cur[-1] + 1:
            cur.append(p)
            continue
        if len(cur) >= 3:
            groups.append(cur)
        cur, cur_b = ([p], b) if b else ([], None)
    if len(cur) >= 3:
        groups.append(cur)
    n = 0
    for g in groups:
        ok = [p for p in g if scopes.get(p, (True, ""))[0]]
        if len(ok) <= len(g) / 2:
            continue
        for p in g:
            okp, why = scopes.get(p, (True, ""))
            if (not okp and (why or "").startswith("인증서/성적서") and len(ok) >= 2 * len(g) / 3
                    and len(g) >= 6):
                # 매뉴얼·기술자료의 쪽 안 절 제목·표 제목에 'certificate' 가 든 경우 ('PMP71 … with MID parts certificate',
                # 'Inspection certificate' 주문 선택표, 0009 206·275·278쪽 E+H Cerabar 기술자료): 머리말이 같은 장의
                # 대부분이 번역 쪽이고 인증서 본문 문구('hereby certify', 'certificate no.')가 없으면 같은 장처럼 번역.
                # 진짜 인증서·성적서는 매뉴얼 머리말 띠 없이 따로 붙은 쪽이라 여기에 걸리지 않는다
                txt = " | ".join(u.text for u in per_page.get(p, []))
                if not any(rx.search(txt) for rx in CERT_BODY_RES):
                    scopes[p] = (True, f"같은 장(머리말이 같은 쪽 {len(g)}개)의 기술자료 쪽 ('certificate' 는 절·표 제목) → 번역")
                    n += 1
                continue
            if not okp and (why or "").startswith("제외 문서 제목") and "카탈로그" not in why:
                if _HARD_KEEP_TITLE_RE.search(why):
                    continue  # 부품 목록·도면·배선도는 장의 다른 쪽이 번역이어도 원문 (FHS 0057 p.182 'Spare parts list')
                scopes[p] = (True, f"같은 장(머리말이 같은 쪽 {len(g)}개)의 다른 쪽과 같게 번역")
                n += 1
    return n


# 제조사 제품 카탈로그(형식 책자·브로슈어)의 표시: 바닥글의 '예고 없이 변경' 문구, 형식 책자 이름, 주문 안내
CATALOG_EVIDENCE_RE = re.compile(
    r"(?i)reserves?\s+the\s+right\s+to\s+(?:make\s+)?(?:technical\s+)?(?:changes|alterations|modifications|amend)"
    r"|subject\s+to\s+(?:technical\s+)?(?:changes?|alterations?|modifications?)\s+without"
    r"|(?:may|can)\s+be\s+(?:amended|changed|modified|altered)\s+without\s+(?:prior\s+)?notice"
    r"|type\s+series\s+booklet|on\s+all\s+enquiries|how\s+to\s+order|ordering\s+(?:information|code|data|example|key)"
    r"|product\s+catalogu?e|technical\s+changes\s+reserved"
    # 카탈로그 치수표 머리말의 '구속력 없음' 문구 (FPZ 'Sizes in [mm] - NOT BINDING', 'Dimensions in mm - FOR REFERENCE ONLY')
    r"|(?:sizes|dimensions)\s+in\s+\[?mm\]?\s*[-–]\s*(?:not\s+binding|for\s+reference\s+only)")
# 카탈로그 묶음 안에서 '번역'으로 돌릴 원문유지 사유 (제목·선 개수·이웃 쪽으로 추정한 것만)
CATALOG_SOFT_KEEP_RE = re.compile(
    r"^(?:제외 문서 제목 '(?:data\s*sheets?|technical\s+data|performance\s+data|design\s+data|catalogu?e|brochure|"
    r"ordering\s+information|material\s+specification|"
    r"dimension(?:al)?\s+drawing)'|도면/다이어그램으로 판단|앞뒤 쪽이 모두 원문 유지|.*제조사 카탈로그 데이터시트)", re.I)
# (부품 목록·BOM 쪽 'Parts list'/'Bill of materials' 는 카탈로그 안이어도 원문 유지 - 사용자 요청 2026-12-14 오후:
#  오전 수정 뒤 BOM 일부 칸이 번역되던 문제)
CATALOG_REASON = "제조사 카탈로그 쪽 → 번역 (사용자 요청: 밸브·부품 카탈로그 데이터시트도 번역, 수치·코드·기호는 원문)"


def catalog_pages(pages: list, per_page: dict, appendix: bool = True) -> set:
    """제조사 카탈로그(형식 책자) 묶음의 쪽: 카탈로그 표시 문구가 있는 쪽과 그 사이에 낀 쪽.
    (0043 'Component catalogues and manuals': AVS 볼 밸브·액추에이터 카탈로그, KSB 형식 책자)"""
    ev = sorted(p for p in pages if any(CATALOG_EVIDENCE_RE.search(u.text or "") for u in per_page.get(p, [])))
    # 문구가 있는 쪽 + 문구가 있는 두 쪽 사이(4쪽 이내)에 낀 쪽만. 예전엔 앞뒤 3쪽까지 넓혀서, 카탈로그 뒤에 이어진
    # 다른 제조사의 부품표(0028 28쪽 Starline 볼 밸브 BOM)까지 번역으로 돌아가 '핸들'·'볼' 두 칸만 번역됐다
    out = set(ev)
    for a, b in zip(ev, ev[1:]):
        if b - a <= 4:
            out.update(range(a, b + 1))
    # 매뉴얼 부록 표지가 'Appendix D / Valve Catalogue' 이면 다음 부록 표지 앞까지가 제조사 카탈로그 묶음
    # (0009 92~144·145~561쪽: FLOWBUS Technical Data·HKC 액추에이터처럼 카탈로그 문구가 없는 쪽도 카탈로그)
    from engines.scope_engine import APPENDIX_COVER_RE
    covers = []
    if not appendix:
        return {p for p in pages if p in out}
    for p in sorted(pages):
        us = per_page.get(p, [])
        if len(us) <= 25 and any(APPENDIX_COVER_RE.match((u.text or "").strip()) for u in us):
            covers.append((p, any(re.search(r"(?i)\bcatalogu?es?\b", u.text or "") for u in us)))
    last = max(pages) if pages else -1
    for i, (p, is_cat) in enumerate(covers):
        if is_cat:
            end = covers[i + 1][0] - 1 if i + 1 < len(covers) else last
            out.update(range(p + 1, end + 1))
    return {p for p in pages if p in out}


def _header_band_groups(pages: list, per_page: dict, doc, min_len: int = 2) -> list:
    """머리말(쪽 위 10% 띠의 글, 숫자는 #)이 같은 연속 쪽 묶음 = 합본 안의 한 제조사 문서
    ('Type TKU001 | 6 | 9 | Visit product website', FPZ 'SERIES MD – RANGE MOR')"""
    def band(p):
        H, y0 = doc[p].rect.height, doc[p].rect.y0
        ws = {re.sub(r"\d+", "#", u.text.strip().lower()) for u in per_page.get(p, [])
              if not u.rotated and u.rect.y1 <= y0 + 0.1 * H and re.search(r"[A-Za-z]{3,}", u.text)}
        return frozenset(ws)

    groups, cur, cur_b = [], [], None
    for p in sorted(pages):
        b = band(p)
        if b and cur and b == cur_b and p == cur[-1] + 1:
            cur.append(p)
            continue
        if len(cur) >= min_len:
            groups.append(cur)
        cur, cur_b = ([p], b) if b else ([], None)
    if len(cur) >= min_len:
        groups.append(cur)
    return groups


BANNER_NOTE = "다른 쪽의 같은 자리 큰 제목이 번역됨 → 사진/무늬 배경이어도 같게 번역 (사용자 요청: 통일)"


def trim_ocr_box_bleed(units: list) -> int:
    """스캔 글자 상자(OCR)가 바로 아래 줄 상자와 몇 pt 겹치는 경우(위첨자 '1)'·큰 제목의 내림 획까지 상자에 들어감):
    그대로 두면 번역문이 아래 줄 번역문과 겹친다 (0041 SKF 279쪽 각주 1·2, '4. Technical data' 제목과 4.1 줄).
    겹친 만큼(글자 크기의 45% 이하)만 상자 아래쪽을 아래 줄 위끝까지 줄인다. 반환: 줄인 수"""
    by: dict = {}
    for u in units:
        if (u.source in ("ocr-page", "native-ocr") or u.ocr) and not u.rotated and u.size:
            by.setdefault(u.page, []).append(u)
    n = 0
    for us in by.values():
        for u in us:
            r = fitz.Rect(u.rect)
            below = [v for v in us if v is not u and v.rect.y0 > r.y0 + 0.3 * u.size and v.rect.y0 < r.y1 - 1.0
                     and min(v.rect.x1, r.x1) - max(v.rect.x0, r.x0) > 0.3 * min(v.rect.width, r.width)]
            if not below:
                continue
            ny1 = min(v.rect.y0 for v in below) - 0.5
            if r.y1 - ny1 > 0.45 * u.size or ny1 - r.y0 < 0.8 * u.size:
                continue  # 진짜로 겹쳐 쓴 글이거나 줄일 자리가 없으면 그대로
            u.rect = fitz.Rect(r.x0, r.y0, r.x1, ny1)
            n += 1
    return n


def release_ocr_bg_columns(units: list) -> int:
    """스캔 표의 옅은 색 줄무늬 행(0041 SKF 분배기 기술 데이터 279쪽 'Installation position', 'Inlet thread')이
    '사진/무늬 배경'으로 잡혀 그 행만 영어로 남는 문제: 같은 쪽·같은 열(왼쪽 끝 ±4pt)·비슷한 크기의 스캔 글이
    위아래로 2개 이상 번역되면 이 행도 번역한다 (표 안 통일성). 반환: 바꾼 수"""
    by: dict = {}
    for u in units:
        if u.source in ("ocr-page", "native-ocr") or u.ocr:
            by.setdefault(u.page, []).append(u)
    n = 0
    for us in by.values():
        for u in us:
            if not (u.scope_keep or "").startswith("사진/무늬 배경") or not re.search(r"[A-Za-z]{3,}", u.text) or not u.size:
                continue
            peers = [v for v in us if v is not u and not v.scope_keep and v.size and re.search(r"[A-Za-z]{3,}", v.text)
                     and abs(v.rect.x0 - u.rect.x0) <= 4 and abs(v.size - u.size) <= 0.25 * max(u.size, v.size)
                     and abs(v.rect.y0 - u.rect.y0) <= 8 * max(u.size, 1.0)]
            if len(peers) >= 2:
                u.scope_keep = ""
                n += 1
    return n


def unify_ocr_banner_titles(pages: list, per_page: dict) -> int:
    """스캔 카탈로그의 쪽마다 같은 자리에 있는 큰 제목(제품 이름 띠 'Igniter Exciter' / 'Igniter Cable Lead' /
    'Igniter Spark Plug', 0009 49~51쪽): 어떤 쪽은 사진/무늬 배경이라 원문, 어떤 쪽은 번역되면 통일성이 없다.
    사용자 요청(2026-12-15): '전체 번역 되게 해줘' → 같은 자리 제목 중 하나라도 번역되면 이웃 쪽(3쪽 이내)의
    같은 자리 제목도 무늬 배경 원문 유지를 풀어 번역한다 (띠 배경은 글자 자리만 배경색으로 덮고 다시 쓴다).
    반환: 바꾼 수."""
    titles: dict = {}
    for p in pages:
        us = [u for u in per_page.get(p, []) if u.source == "ocr-page" and u.size and not u.rotated]
        if len(us) < 3:
            continue
        szs = sorted(u.size for u in us)
        med = szs[len(szs) // 2]
        titles[p] = [u for u in us if u.size >= 1.8 * med and re.search(r"[A-Za-z]{3,}", u.text)]

    def same_slot(a, b):
        return (abs(a.rect.x0 - b.rect.x0) <= 12 and abs(a.rect.y0 - b.rect.y0) <= 12
                and abs(a.size - b.size) <= 0.15 * max(a.size, b.size))

    n = 0
    for p, ts in titles.items():
        for u in ts:
            if u.scope_keep:
                continue
            for q in range(p - 3, p + 4):
                for v in titles.get(q, []):
                    if (v is not u and (v.scope_keep or "").startswith("사진/무늬 배경")
                            and same_slot(u, v)):
                        v.scope_keep = ""
                        if BANNER_NOTE not in v.notes:
                            v.notes.append(BANNER_NOTE)
                        n += 1
    return n


def unify_catalog_scopes(pages: list, per_page: dict, scopes: dict, doc=None) -> set:
    """밸브·부품 카탈로그의 데이터시트 쪽(주문 정보·부품표·치수도·기술 데이터)을 번역으로 돌린다.
    사용자 요청(2026-12-14, 0043): 'Valve 구성요소 Datasheet 의 경우, 어떤 건 번역되고 어떤 건 그대로 있는데
    다 번역해도 괜찮을 것 같네' → 같은 카탈로그 안에서 쪽마다 번역/원문이 갈리지 않게 모두 번역한다.
    표의 수치·코드·부품 번호·Tag 는 지금처럼 원문 그대로 (번역할 낱말이 없음 / 열 규칙).
    인증서·적합성 선언서·양식형 데이터시트(프로젝트 계기 사양서 등)·P&ID·배선도·A3 도면은 그대로 원문 유지.
    반환: 카탈로그 묶음의 쪽 집합 (표 규칙 완화에 쓴다)"""
    cat = catalog_pages(pages, per_page, appendix=False)
    same_doc: set = set()
    if doc is not None and cat:
        # 카탈로그 문구가 있는 쪽과 머리말이 같은 연속 쪽(같은 제조사 데이터시트)도 카탈로그 쪽
        # (0045 rev.1 Bürkert TKU001 데이터시트 9쪽: 'Ordering information' 이 있는 2쪽만 카탈로그로 잡혀
        #  같은 양식의 6/9·8/9쪽은 원문으로 남던 문제)
        for g in _header_band_groups(pages, per_page, doc):
            if any(p in cat for p in g):
                same_doc.update(g)
        cat = cat | same_doc
    cat = cat | catalog_pages(pages, per_page)  # 'Appendix D / Valve Catalogue' 부록 안의 쪽
    for p in sorted(cat):
        ok, why = scopes.get(p, (True, ""))
        if not ok and CATALOG_SOFT_KEEP_RE.search(why or ""):
            if (why or "").startswith("도면/다이어그램으로 판단") and p not in same_doc and not any(
                    CATALOG_EVIDENCE_RE.search(u.text or "") for u in per_page.get(p, [])) and sum(
                    1 for u in per_page.get(p, []) if len(re.findall(r"\b[a-z]{2,}\b", u.text or "")) >= 5) < 3:
                # 도면으로 판단한 쪽은 그 쪽 자체에 카탈로그 문구가 있을 때만 (Norgren 치수도 쪽 - 번역,
                # 카탈로그 사이에 낀 다른 제조사 도면 양식 'Magnet System 8' 표제란 도면 - 원문 유지, 0028 26쪽)
                # (설명 문장이 3개 이상인 쪽은 도면이 아니라 카탈로그 특징 소개 쪽 - 0009 501쪽 YTC 감압기 'Design features')
                continue
            scopes[p] = (True, CATALOG_REASON)
    return cat


# 카탈로그 쪽에서 풀어 주는 것은 '수치 위주 표'(치수·무게·토크 표의 머리글·행 이름)뿐.
# 부품목록(BOM) 표는 카탈로그 안이어도 통째 원문 유지 (부품 이름 'Body' → '몸체' 처럼 일부만 한글이 되던 문제)
_CATALOG_RELEASE_RE = re.compile(r"^수치 위주 표")
_BOM_HEAD_RE = re.compile(r"(?i)^(?:pos(?:ition)?\.?|item(?:\s*no\.?)?|it\.?|q\.?\s?['’]?ty\.?|qty\.?|quantity|pcs\.?|pieces|"
                          r"part\s*(?:n[°o]\.?|number|nr\.?|#)|p/n|materials?|mat(?:l|')?\.?|spare\s+parts?|"
                          r"(?:part\s+)?descriptions?|designation|part\s*name|order\s*(?:no\.?|number|code))$")


def _bom_like_tables(units: list) -> set:
    """머리글 행에 부품 목록 머리글(Pos/Item/Qty/Part No./Material/Description …)이 2개 이상인 표 (page, table_id)."""
    heads: dict = {}
    for u in units:
        if u.tkey and u.tkey[1] == 0:
            t = re.sub(r"[:\s]+$", "", (u.text or "").strip())
            if _BOM_HEAD_RE.match(t):
                heads.setdefault((u.page, u.tkey[0]), set()).add(t.lower())
    return {k for k, v in heads.items() if len(v) >= 2}


def release_catalog_table_keeps(units: list) -> int:
    """카탈로그 쪽의 표: 수치 위주 표라서 통째로 원문 유지한 칸 중, 낱말이 있는 칸(머리글·행 이름:
    'Weight (kg)', 'Mounting plate', 'Short')은 번역한다. 부품목록(BOM) 표는 원문 그대로.
    수치·코드·기호만 있는 칸('F07', 'DN 25', 'L', 'CF8M')은 원문 그대로. 반환: 번역으로 돌린 칸 수."""
    n = 0
    # 글자 인코딩이 깨진 칸이 섞인 표(쪽): 읽히는 칸만 번역되면 '핸들'·'볼' 두 칸만 한글이 된다 → 표 전체 원문
    bad = {(u.page, u.tkey[0] if u.tkey else None) for u in units if not u.ocr and is_garbled_text(u.text)}
    bad_pages = {pg for pg, _ in bad}
    bom = _bom_like_tables(units)
    for u in units:
        if not _CATALOG_RELEASE_RE.match(u.scope_keep or ""):
            continue
        if (u.page, u.tkey[0] if u.tkey else None) in bad or (not u.tkey and u.page in bad_pages):
            continue
        if u.tkey and (u.page, u.tkey[0]) in bom:
            continue  # 수치 위주로 잡혔어도 머리글이 부품 목록(Pos·Qty·Part No.·Material)이면 BOM → 원문
        words = [w for w in re.findall(r"[A-Za-z][A-Za-z'’-]*", u.text) if len(w) >= 3]
        # 대문자 약어·재질 기호('PTFE', 'WCB', 'AISI')만 있는 칸은 번역할 말이 없다
        real = [w for w in words if not (w.isupper() and len(w) <= 5)]
        if not real:
            continue
        u.scope_keep = ""
        n += 1
    return n


def keep_garbled_tables(units: list) -> int:
    """글자 인코딩이 깨진 칸('EĂŵĞ WůĂƚĞ' = Name Plate)이 섞인 표: 정상 글꼴인 칸만 번역되면 표 안에서
    'Handle'·'Ball' 두 칸만 한글이 되어 어색하다(0028 28쪽 Starline BOM, 사용자 지적) → 그 표의 모든 칸 원문 유지.
    반환: 원문 유지로 바꾼 칸 수"""
    tabs: dict = {}
    for u in units:
        if u.tkey:
            tabs.setdefault((u.page, u.tkey[0]), []).append(u)
    n = 0
    for cells in tabs.values():
        garb = [u for u in cells if not u.ocr and is_garbled_text(u.text)]
        if len(garb) < 2:
            continue
        for u in cells:
            if not u.scope_keep:
                u.scope_keep = "표에 글자 인코딩 깨진 칸이 섞임 → 표 전체 원문 유지 (일부 칸만 번역되지 않게)"
                n += 1
    return n


_CAPTION_RE = re.compile(r"(?i)\s*(?:fig(?:ure)?\.?|table|tab\.)\s*\d+(?:[.-]\d+)?\s*[:.]")


def unify_manual_figure_pages(pages: list, per_page: dict, scopes: dict, doc) -> int:
    """'선 많고 짧은 라벨 위주'라서 도면으로 본 쪽 중, 실제로는 매뉴얼 본문의 그림 쪽인 것을 번역으로 돌린다.
    배선도 그림 여러 개 + 그림 설명('Head mounted transmitter TMT7x (single input)')·번호 범례
    ('Sensor input 1, RTD: 4- and 3-wire')·문장('Fitted with spring terminals if …')이 있는 쪽이,
    같은 모양의 앞쪽은 번역되고 이 쪽들만 영어로 남던 문제(0042 10~12쪽).
    조건: 머리말·바닥글(쪽번호 뺀 글)이 번역되는 다른 쪽 2곳 이상과 같고(같은 매뉴얼 본문),
    그림 밖 설명 문구(낱말 3개 이상)가 4개 이상이며 그중 낱말 6개 이상인 것이 있다. 반환: 바꾼 쪽 수."""
    def norm(t):
        return re.sub(r"\s+", " ", re.sub(r"\d+", "#", t)).strip().lower()

    bands: dict = {}
    for p in pages:
        H, y0 = doc[p].rect.height, doc[p].rect.y0
        bands[p] = {norm(u.text) for u in per_page.get(p, [])
                    if not u.rotated and re.search(r"[A-Za-z]{3,}", u.text)
                    and (u.rect.y1 <= y0 + 0.1 * H or u.rect.y0 >= y0 + 0.9 * H)}
    n = 0
    for p in pages:
        ok, why = scopes.get(p, (True, ""))
        if ok or not (why or "").startswith("도면/다이어그램으로 판단") or not bands.get(p):
            continue
        same = [q for q in pages if q != p and scopes.get(q, (True, ""))[0] and bands[p] & bands.get(q, set())]
        if len(same) < 2:
            continue
        H, y0 = doc[p].rect.height, doc[p].rect.y0
        # 범례 항목은 'Slanted orientation' 처럼 두 낱말이기도 하다 → 2낱말 이상을 센다.
        # 문단(15낱말 이상의 문장)이 하나라도 있으면 그것만으로 본문 쪽 ('4.1 Installation conditions' 아래 설명)
        desc = [u for u in per_page.get(p, []) if not u.rotated and y0 + 0.1 * H < u.rect.y0 and u.rect.y1 < y0 + 0.9 * H
                and u.cell is None and len(re.findall(r"[A-Za-z]{2,}", u.text)) >= 3]
        nw = [len(re.findall(r"[A-Za-z]{2,}", u.text)) for u in desc]
        nums = sum(1 for u in per_page.get(p, []) if (u.tkey or u.cell is not None)
                   and re.fullmatch(r"[\d\s.,/()+\-–°%x×⌀ØøΦ½¼¾]+", u.text.strip()))
        # 그림·표 제목('Fig. 13: Removing retaining bracket', 'Table 17: Tightening torques [Nm]') + 작업 단계·전제 문장
        # ('The motor has been removed.', '4. Apply thread-locking agent …')이 있으면 매뉴얼 본문 쪽이다
        # (KSB 펌프 0045 p52 분해도 쪽·p61 조임 토크 표 쪽이 통째로 영어로 남던 문제).
        # 부품 목록('Table 19: List of components')이 붙은 조립도 쪽은 원문 유지 그대로
        caps = [u for u in desc if _CAPTION_RE.match(u.text)]
        steps = [u for u in desc if not _CAPTION_RE.match(u.text) and not re.match(r"\s*\d+(?:\.\d+)+\s", u.text)
                 and len(re.findall(r"\b[a-z]{2,}\b", u.text)) >= 3]  # 문장('The motor has been removed.'), 대문자 NOTE 제외
        # 부품 목록이 붙은 조립도 쪽(Fisher 'Key | Description | Part Number', 'PARTS NOT SHOWN: KEY …')은 원문 유지
        plist = any(re.search(r"(?i)list\s+of\s+(?:components|parts)|parts?\s+list|parts\s+not\s+shown", u.text)
                    for u in desc) or any(re.fullmatch(r"(?i)key(?:\s+description)?", u.text.strip())
                                          for u in per_page.get(p, []))
        manual = bool(caps and steps and not plist)
        if nums >= 40 and not manual:
            continue  # 숫자 칸이 빽빽한 데이터시트 쪽(치수·압력표)은 그림 쪽이 아니다
        para = any(n >= 15 and len(re.findall(r"\b[a-z]{2,}\b", u.text)) >= 8 for n, u in zip(nw, desc))
        if para or manual or (len(desc) >= 4 and any(n >= 6 for n in nw)):
            scopes[p] = (True, f"매뉴얼 그림 쪽(그림 설명·범례 {len(desc)}개) → 앞뒤 본문 쪽과 같게 번역")
            n += 1
    return n


def unify_bom_tables(units: list) -> int:
    """부품목록(BOM) 표를 통째로 맞춘다 (SMC VXD 0045_1 565쪽).
    1) 원문으로 둔 BOM 표 칸들의 범위 안에 있는 다른 표 칸(합친 칸 'VXD2A to 2G', 첫 Material 칸)도 원문 - 표 안에서 일부만 번역 방지
    2) 표 밖 문구가 BOM 으로 같이 묶였어도 바로 아래 번역되는 설명 문장의 소제목('Operation', '<Valve closed>')이면 번역
    반환: 바꾼 문구 수"""
    n = 0
    by_tab: dict = {}
    for u in units:
        if (u.scope_keep or "").startswith("부품목록 표") and u.tkey:
            by_tab.setdefault((u.page, u.tkey[0]), []).append(u)
    # 괘선 없이 줄로 찾은 BOM(표 칸 번호 없음): 세로로 이어진 덩어리(줄 사이 3줄 이상 떨어지면 다른 목록)마다
    free_: dict = {}
    for u in units:
        if (u.scope_keep or "").startswith("부품목록 표") and not u.tkey:
            free_.setdefault(u.page, []).append(u)
    for pg, cs in free_.items():
        cs.sort(key=lambda c: c.rect.y0)
        grp = [cs[0]]
        for c in cs[1:] + [None]:
            if c is not None and c.rect.y0 - max(g.rect.y1 for g in grp) <= 3.0 * max(c.size or 8.0, 1.0):
                grp.append(c)
                continue
            by_tab[(pg, ("free", id(grp[0])))] = grp
            if c is not None:
                grp = [c]
    for (pg, _t), cs in by_tab.items():
        if len(cs) < 6:
            continue
        box = fitz.Rect(cs[0].rect)
        for c in cs[1:]:
            box |= fitz.Rect(c.rect)
        cell_only = not (isinstance(_t, tuple) and _t and _t[0] == "free")
        for u in units:
            if u.page != pg or u.scope_keep or u.rotated or (cell_only and not (u.tkey or u.cell is not None)):
                continue
            r = fitz.Rect(u.rect)
            ctr = fitz.Point((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2)
            if box.contains(ctr) and len(re.findall(r"\b[a-z]{2,}\b", u.text)) < 7:
                u.scope_keep = "부품목록 표 → 원문 유지"
                n += 1
    pages: dict = {}
    for u in units:
        pages.setdefault(u.page, []).append(u)
    for us in pages.values():
        freed: set = set()
        for u in us:
            if not (u.scope_keep or "").startswith("부품목록 표") or u.tkey or u.cell is not None:
                continue
            if len(_WORD_RE.findall(u.text)) > 5:
                continue
            sz = max(u.size or 8.0, 1.0)
            for v in us:
                if v is u or v.scope_keep or v.rect.y0 < u.rect.y1 - 1 or v.rect.y0 - u.rect.y1 > 2.5 * sz:
                    continue
                if min(v.rect.x1, u.rect.x1) - max(v.rect.x0, u.rect.x0) <= 0 or abs(v.rect.x0 - u.rect.x0) > 3 * sz:
                    continue
                if len(re.findall(r"\b[a-z]{2,}\b", v.text)) >= 5:  # 아래가 번역되는 설명 문장 → 소제목도 번역
                    u.scope_keep = ""
                    freed.add(id(u))
                    n += 1
                    break
        # (소제목 위 큰 제목 'Operation' 처럼 소제목('<Valve closed>') 위에 붙은 제목: 한 번 더)
        for u in us:
            if not (u.scope_keep or "").startswith("부품목록 표") or u.tkey or u.cell is not None or len(_WORD_RE.findall(u.text)) > 3:
                continue
            sz = max(u.size or 8.0, 1.0)
            if any(id(v) in freed and v is not u
                   and 0 <= v.rect.y0 - u.rect.y1 <= 1.5 * sz and abs(v.rect.x0 - u.rect.x0) <= 2 * sz for v in us):
                u.scope_keep = ""
                n += 1
    return n


def _titleblock_hits(page) -> int:
    """도면 표제란 낱말(DWG NO·SCALE·DRAWN·CHECKED·APPROVED·SHEET·REV…)이 몇 가지 있는가"""
    try:
        from engines.scope_engine import DRAWING_TB_RES
        t = page.get_text()
        return sum(1 for rx in DRAWING_TB_RES if rx.search(t))
    except Exception:  # noqa: BLE001
        return 0


def _large_doc_list(page) -> bool:
    """A3 이상 큰 쪽이지만 도면이 아니라 문서 목록('Table of Contents' 표)인가 (선이 적고 글이 적다)"""
    try:
        from engines.scope_engine import INDEX_PAGE_RE
        if len(page.get_cdrawings()) >= 200:
            return False
        words = page.get_text("words")
        return len(words) <= 300 and bool(INDEX_PAGE_RE.search(" ".join(w[4] for w in words)))
    except Exception:  # noqa: BLE001
        return False


def unify_subdoc_scopes(pages: list, per_page: dict, scopes: dict, doc) -> None:
    """머리말에 'Page: k / N' 이 있고 머리말이 같은 연속 쪽(합본 안의 데이터시트 등)은 한 문서로 본다.
    그중 한 쪽이라도 데이터시트/사양서 계열로 원문유지됐으면 묶음 전체를 같은 사유로 맞춘다
    → 같은 문서 안에서 어떤 쪽은 머리 정보가 번역되고 어떤 쪽은 영어로 남는 일을 막는다
    (같은 문서의 '앞뒤 쪽 원문유지'·'도면' 판정 쪽, 제목 키워드가 없어 통째 번역된 마지막 쪽 포함)."""
    sig: dict = {}
    for p in pages:
        pg = doc[p]
        R = pg.rect
        try:  # 머리말(위 25%)·바닥글(아래 15%)의 'Page k / N', 'Page k of N'
            head = pg.get_text("text", clip=fitz.Rect(R.x0, R.y0, R.x1, R.y0 + 0.25 * R.height))
            foot = pg.get_text("text", clip=fitz.Rect(R.x0, R.y1 - 0.15 * R.height, R.x1, R.y1))
        except Exception:  # noqa: BLE001
            continue
        m = SUBDOC_PAGE_RE.search(head)
        band = head
        if not m:
            m = SUBDOC_PAGE_RE.search(foot)
            band = foot
        if not m:
            continue
        words = set(re.findall(r"[a-z]{3,}", SUBDOC_PAGE_RE.sub("", band).lower()))
        sig[p] = (words, int(m.group(2)), int(m.group(1)))

    def same(a, b):  # 머리말 낱말이 대부분 같다 (쪽 제목 'Data sheet'/'Speed curve' 정도만 달라도 같은 문서)
        wa, wb = sig[a][0], sig[b][0]
        return bool(wa and wb) and len(wa & wb) >= 0.7 * min(len(wa), len(wb)) and sig[a][1] == sig[b][1]

    groups, cur = [], []
    for p in pages:
        if p in sig and cur and same(cur[-1], p) and sig[p][2] == sig[cur[-1]][2] + 1 and p == cur[-1] + 1:
            cur.append(p)
            continue
        if len(cur) >= 2:
            groups.append(cur)
        cur = [p] if p in sig else []
    if len(cur) >= 2:
        groups.append(cur)
    for g in groups:
        n_keep = sum(1 for p in g if not scopes[p][0])
        n_ok = sum(1 for p in g if scopes[p][0])
        title_keep = all((scopes[p][1] or "").startswith("제외 문서 제목") for p in g if not scopes[p][0])
        if n_keep and (n_ok > n_keep or (n_ok == n_keep and len(g) >= 4 and title_keep)):
            # (반반으로 갈린 4쪽 이상 문서도: 제목 'Data sheet' 만으로 원문유지된 쪽이면 번역 쪽에 맞춘다 - KSB 0045
            #  펌프 데이터시트 6쪽 중 1~3쪽은 라벨 몇 개만 한글, 4~6쪽은 번역. 사용자 요청: 제조사 데이터시트도 번역)
            # 대부분이 보통 번역 쪽인 문서: 몇 쪽만 '약한' 판정(제목 'Technical data', 선이 많은 그림 →
            # '도면으로 판단')으로 원문 유지되면 같은 양식의 소제목·표·사양이 쪽마다 다르게 된다 → 다른 쪽처럼 번역
            # (예: 운전 지침 5쪽 중 1쪽, WIKA 데이터시트 19쪽 중 치수 그림이 정밀한 4쪽)
            for p in g:
                if not scopes[p][0] and SOFT_KEEP_RE.search(scopes[p][1] or "") and not _BOM_REASON_RE.search(scopes[p][1] or ""):
                    # (부품목록 쪽 'Parts List' 는 같은 문서라도 원문 유지 - 0041 Mayr EAS-Compact 6/23쪽이 통째 번역되던 문제)
                    scopes[p] = (True, f"같은 문서의 다른 쪽과 같게 번역 ({sig[p][2]}/{sig[p][1]}쪽)")
            continue
        ds = next((scopes[p][1] for p in g if not scopes[p][0] and DS_PROSE_REASON_RE.search(scopes[p][1] or "")), None)
        if not ds:
            continue
        base = re.sub(r"\s*\(같은 문서.*$", "", ds)
        from engines.scope_engine import is_prose_page
        for p in g:
            if scopes[p][0] and is_prose_page(per_page.get(p, [])):
                continue  # 문장 위주 본문 쪽(위험 분석 등)은 바로 뒤가 데이터시트라도 번역 ('Page 95 of 96' / 'Page 96 of 96')
            if scopes[p][0] or not DS_PROSE_REASON_RE.search(scopes[p][1] or ""):
                scopes[p] = (False, f"{base} (같은 문서 {sig[p][2]}/{sig[p][1]}쪽)")


def _is_prose(u) -> bool:
    """'문장': 3낱말 이상이고 소문자로 시작하는 낱말이 2개 이상 (DIN EN 1092-1, Steel, EPDM 같은
    코드·짧은 항목·대문자 라벨은 해당 없음). 표 칸은 다른 표 규칙과 같은 기준(소문자 낱말 4개 이상)일 때만
    ('* Suggested materials after 2 years service' 같은 표 아래 각주, 표 안 설명 칸)."""
    if u.rotated or u.kind != "text":
        return False
    if re.search(r"www\.|https?://|@\w", u.text, re.I):
        return False  # 머리말·바닥글의 URL·이메일 줄
    if u.cell is not None or u.tkey:
        # 표 칸은 문장일 때만 ('… where applicable.' 처럼 마침표로 끝나거나 소문자 낱말 7개 이상).
        # 값 칸의 짧은 설명('-20 °C to +60 °C (with lagging and trace heating)')만 번역되면 표 안에서 한글·영어가 섞인다
        nl = len(re.findall(r"\b[a-z]{2,}\b", u.text))
        return nl >= 4 and (bool(re.search(r"[.!?]\s*$", u.text.strip())) or nl >= 7)
    ws = _WORD_RE.findall(u.text)
    if FORM_FIELD_RE.match(u.text.strip()) and len(ws) <= 6 \
            and len(re.findall(r"\b[a-z]{2,}\b", u.text.split(":", 1)[1])) < 2:
        return False  # 양식 칸 이름('Customer item no.:', 'Communication dated: 12/06/2024'): 문장이 아니다
        #             ('Note: Do not exceed limits.' 처럼 콜론 뒤가 문장이면 문장으로 본다)
    return len(ws) >= 3 and sum(1 for w in ws if w[0].islower()) >= 2


def _graph_sentence(u) -> bool:
    """그래프·개략도 쪽에서 번역할 '설명 문장': 낱말 5개 이상 중 소문자 낱말 3개 이상, 또는 3낱말 이상이고
    문장 끝(. ! ? :)으로 끝남. 축 이름('Inlet steam pressure [bara]')·변수 이름('Minimal exhaust steam flow')은 아니다."""
    if u.rotated or u.kind != "text":
        return False
    ws = _WORD_RE.findall(u.text)
    low = sum(1 for w in ws if w[0].islower())
    if (re.search(r"\d", u.text) and re.search(r"[A-Za-z.]\s*:", u.text)
            and not re.search(r"[.!?]\s*$", u.text.strip())):
        return False  # 값이 섞인 항목 줄 ('more than 14 hours Flange temp.:', 'less than 4 hours Flange temp.: more than 340 °C')
    if len(ws) >= 5 and low >= 3:
        return True
    return len(ws) >= 3 and low >= 1 and bool(re.search(r"[.!?:]\s*$", u.text.strip()))


def keep_drawing_image_labels(doc, img_units: list) -> None:
    """그림으로 넣은 배치도·도면(작은 라벨이 많은 그림)의 OCR 글은 원문 유지한다.
    라벨이 4~5pt 로 작아 OCR 이 자주 틀리고('Bowler origo', 'space Fue showre'), 번역문을 얹으면 그림을 가리거나
    글자가 겹친다 (사용자 원칙: 도면은 번역 제외). 조건: 한 그림에서 읽은 글이 8개 이상이고 글자 크기 중앙값 5pt 이하."""
    by_page: dict = {}
    for u in img_units:
        if u.source == "ocr-image":
            by_page.setdefault(u.page, []).append(u)
    for pno, us in by_page.items():
        try:
            rects = [fitz.Rect(i["bbox"]) for i in doc[pno].get_image_info()]
        except Exception:  # noqa: BLE001
            continue
        for r in rects:
            inside = [u for u in us if fitz.Rect(u.rect).intersects(r) and abs(fitz.Rect(u.rect) & r) >= 0.6 * max(abs(fitz.Rect(u.rect)), 1e-6)]
            if len(inside) < 8:
                continue
            sizes = sorted(u.size for u in inside if u.size)
            if sizes and sizes[len(sizes) // 2] <= 5.0:
                for u in inside:
                    if not u.scope_keep:
                        u.scope_keep = "그림 속 도면 라벨(작은 글자) → 원문 유지"


def _ocr_row_item(u, units: list, words: list | None = None) -> bool:
    # 스캔·윤곽선 쪽(OCR)의 표 행: 그림에서 칸을 못 찾아 '표 밖'으로 나온 행 이름·값
    # ('Possible material versions' | 'Steel, black galvanized' | 'Steel, black galvanized').
    # 같은 높이에 떨어진 다른 칸 글이 있고 문장 끝 부호가 없으면 표 행 → 원문 (같은 표에서 행마다 섞이지 않게)
    if not u.ocr or u.cell is not None or u.tkey or re.search(r"[.!?]\s*$", u.text.strip()):
        return False
    sz = max(u.size or 0.0, 4.0)
    for o in units:
        if o is u or not re.search(r"[A-Za-z0-9]", o.text):
            continue
        yov = min(o.rect.y1, u.rect.y1) - max(o.rect.y0, u.rect.y0)
        if yov < 0.6 * min(o.rect.height, u.rect.height, 1.6 * sz):
            continue
        gap = max(o.rect.x0 - u.rect.x1, u.rect.x0 - o.rect.x1)
        if gap >= 1.5 * sz:
            return True
    # 숫자만 든 값 칸('25 ± 2.5', '350')은 OCR 문구로 남지 않는다 → 쪽의 숨은 글자층 낱말 위치로도 본다
    for w in words or ():
        yov = min(w.y1, u.rect.y1) - max(w.y0, u.rect.y0)
        if yov < 0.6 * min(w.height, u.rect.height, 1.6 * sz):
            continue
        if max(w.x0 - u.rect.x1, u.rect.x0 - w.x1) >= 1.5 * sz:
            return True
    return False


def datasheet_prose_ids(units: list, words: list | None = None) -> set:
    """데이터시트 페이지에서 번역할 문구(id): 설명 문장 + 그 바로 위 짧은 소제목('Technical Specifications')."""
    def form_value(u):
        # 양식 표의 값 칸('Service' | 'Safety valve for air preheater … unit'): 왼쪽 같은 행에 짧은 항목 이름이 있고
        # 문장 끝 부호가 없는 명사구 → 설명 문장이 아니라 데이터시트 값이다 (사용자 요청: 데이터시트는 통째로 원문)
        if (u.cell is None and not u.tkey) or re.search(r"[.!?]\s*$", u.text.strip()):
            return False
        for o in units:
            if o is u or o.rect.x1 > u.rect.x0 + 2 or len(_WORD_RE.findall(o.text)) > 4 or not re.search(r"[A-Za-z]{2,}", o.text):
                continue
            yov = min(o.rect.y1, u.rect.y1) - max(o.rect.y0, u.rect.y0)
            if yov >= 0.6 * min(o.rect.height, u.rect.height):
                return True
        return False

    prose = [u for u in units if _is_prose(u) and not form_value(u) and not _ocr_row_item(u, units, words)]
    ids = {id(u) for u in prose}
    # 매뉴얼 안의 기술 데이터 쪽: 장·절 제목('3.1 Technical data LBx')은 목차·머리말과 같게 번역
    nums = [n for n in units if re.fullmatch(r"\d{1,2}(?:\.\d{1,2}){0,3}\.?", n.text.strip())]
    for h in units:
        if h.cell is not None or h.tkey or h.rotated or not h.bold or len(_WORD_RE.findall(h.text)) > 8:
            continue
        numbered = bool(re.match(r"^\d{1,2}(?:\.\d{1,2}){0,3}\.?\s+[A-Za-z]", h.text)) or any(
            abs(n.rect.y0 - h.rect.y0) < 0.5 * max(h.size, 1.0) and 0 < h.rect.x0 - n.rect.x1 < 8 * max(h.size, 1.0)
            for n in nums)  # (번호 '3.1' 을 따로 뗀 제목)
        if numbered:
            ids.add(id(h))
    for h in units:
        if id(h) in ids or h.cell is not None or h.tkey or h.rotated or not h.size:
            continue
        if not (h.bold and h.text[:1].isupper()):
            continue  # 소제목은 굵고 대문자로 시작 ('weight' 같은 표 머리글, 'Ps (bar)' 같은 축 라벨 제외)
        ws = _WORD_RE.findall(h.text)
        if not (1 <= len(ws) <= 4) or len(h.text) > 40 or re.search(r"\d", h.text):
            continue
        for p in prose:  # 바로 아래(같은 단, 2.5줄 이내)에 설명 문장이 오면 소제목
            gap = p.rect.y0 - h.rect.y1
            xov = min(h.rect.x1, p.rect.x1) - max(h.rect.x0, p.rect.x0)
            if -1 <= gap <= 2.5 * h.size and (xov > 0 or abs(p.rect.x0 - h.rect.x0) < 15):
                ids.add(id(h))
                break
    return expand_footnote_ids(units, ids, words)


_LEGEND_ITEM_RE = re.compile(r"^\s*[^\s:]{1,4}\s*:\s+[A-Za-z]")


def _legend_peer_ids(units: list, ids: set) -> set:
    """기호 범례('N: Installed motor power', 'Q: Flow rate', 'ΔP: Differential pressure'): 하나가 번역되면 같은 범례의
    다른 영어 항목도 번역한다 (한 줄만 한글이고 나머지는 영어로 남던 불일치 - 0045_1 FPZ 32·33쪽). 다른 나라 말 항목은 원문."""
    picked = [u for u in units if id(u) in ids and _LEGEND_ITEM_RE.match(u.text or "")]
    if not picked:
        return set()
    out = set()
    for u in units:
        if id(u) in ids or u.scope_keep or u.cell is not None or u.rotated or not _LEGEND_ITEM_RE.match(u.text or ""):
            continue
        en, fo = line_lang(u.text)[:2]
        if en < 1.0 or fo > en:
            continue
        if any(abs(u.rect.y0 - q.rect.y0) < 6 * max(q.size, 4.0) and abs(u.size - q.size) <= 0.5 for q in picked):
            out.add(id(u))
    return out


def expand_footnote_ids(units: list, ids: set, words: list | None = None) -> set:
    """각주 목록('*2) Required connector, see below' … '*8) Connector not supplied'): 하나라도 번역되면 같은 목록 전부 번역.
    (사용자 요청: 긴 '*6)' 한 줄만 번역되고 나머지는 영어로 남던 불일치 방지) 이웃 각주를 따라 이어서 넓힌다."""
    foot = [u for u in units if u.cell is None and not u.tkey and not u.rotated
            and _FOOTNOTE_RE.match(u.text) and re.search(r"[A-Za-z]{3,}", u.text)
            and not _ocr_row_item(u, units, words)]  # (각주 번호가 붙은 표 행 이름 '4) Ambient temperature …' 은 각주가 아니다)
    picked = [u for u in foot if id(u) in ids]
    ids = set(ids)
    while picked:
        new = [u for u in foot if id(u) not in ids
               and any(abs(u.rect.x0 - q.rect.x0) < 20 and abs(u.rect.y0 - q.rect.y0) < 12 * max(q.size, 4.0) for q in picked)]
        for u in new:
            ids.add(id(u))
        picked = new
    return ids


_FOOTNOTE_RE = re.compile(r"\s*(?:\*{1,3}\s*\d{0,2}\)?|\(?\d{1,2}\)|[¹²³⁴⁵⁶⁷⁸⁹]\)?)\s*\S")


OUTLINE_BOLD_RATIO = 0.115  # 획 두께 ÷ 글자 크기: 보통 글씨 0.07~0.105, 굵은 글씨 0.118~0.146 (Helvetica/Arial 계열)


def _stroke_ratio(page, rects: list, size: float, dpi: int = 600):
    """윤곽선 글자의 획 두께 ÷ 글자 크기. 글자 띠를 고해상도로 그려 획 가운데(거리 변환의 능선) 두께의 중앙값을 잰다."""
    try:
        import numpy as np
        import cv2
    except Exception:  # noqa: BLE001
        return None
    vals = []
    for r in rects:
        try:
            pm = page.get_pixmap(dpi=dpi, clip=fitz.Rect(r) & page.rect, colorspace=fitz.csGRAY)
        except Exception:  # noqa: BLE001
            continue
        if pm.width < 4 or pm.height < 4:
            continue
        g = np.frombuffer(pm.samples, np.uint8).reshape(pm.height, pm.stride)[:, :pm.width]
        # 색 글씨(파란 제목 'myValve® - Your Valve Sizing-Program.', 회색 값 177 언저리)도 재도록 가장 진한 값과 흰색의 중간
        dark = (g < max(128, (int(g.min()) + 255) // 2)).astype(np.uint8)
        if dark.sum() < 20:
            continue
        dt = cv2.distanceTransform(dark, cv2.DIST_L2, 3)
        ridge = (dt >= cv2.dilate(dt, np.ones((3, 3), np.uint8)) - 1e-3) & (dark > 0)
        if ridge.any():
            vals.append(2.0 * float(np.median(dt[ridge])))
    if not vals or not size:
        return None
    vals.sort()
    return vals[len(vals) // 2] / (size * dpi / 72.0)


def mark_outline_bold(page, units: list) -> None:
    """윤곽선 글자(OCR) 문구의 굵기를 원래 도형의 획 두께로 정한다.
    OCR 은 같은 작업 안의 다른 문구와 비교해 굵기를 정하는데, 윤곽선 영역은 줄마다 따로 읽으므로
    비교 대상이 없어 굵은 제목('Contents', 'Attention!', 'Assembly, care and maintenance')이 보통 글씨가 됐다.
    벡터 도형은 번짐이 없으므로 획 두께 ÷ 글자 크기로 바로 판단할 수 있다."""
    for u in units:
        if u.source != "ocr-outline" or not u.size:
            continue
        rects = [l[:4] for l in u.lines] if u.lines else [tuple(u.rect)]
        r = _stroke_ratio(page, rects, u.size)
        if r is not None:
            u.bold = r >= _outline_bold_thr(u.size) and _both_halves_bold(page, rects, u.size)


def unify_row_outline_bold(units: list) -> int:
    """한 줄로 나란한 같은 크기의 그림 설명('closed lifting device' | 'open lifting device' | 'gastight cap')은 굵기를
    다수 쪽으로 맞춘다: 획 두께가 기준 언저리라 가운데 하나만 보통 글씨로 찍혀 들쭉날쭉했다 (ARI-SAFE-TCP 12/21)."""
    us = [u for u in units if u.source == "ocr-outline" and u.size and u.text and not u.rotated
          and u.cell is None and not u.tkey and len(getattr(u, "ocr_lines", None) or [1]) <= 2
          and re.search(r"\b[a-z]{3,}", u.text)]
    n = 0
    seen: set = set()
    for u in us:
        if id(u) in seen:
            continue
        row = [v for v in us if abs(v.rect.y0 - u.rect.y0) <= 1.0 and abs(v.size - u.size) <= 0.3]
        seen.update(id(v) for v in row)
        if len(row) < 3:
            continue
        nb = sum(1 for v in row if v.bold)
        major = nb * 3 >= 2 * len(row)
        if not major and (len(row) - nb) * 3 < 2 * len(row):
            continue
        for v in row:
            if bool(v.bold) != major:
                v.bold = major
                n += 1
    return n


def _both_halves_bold(page, rects: list, size: float) -> bool:
    """줄 일부만 굵은 글('X20Cr13+QT, 1.4021+QT / EPDM', 'SA276 Gr. 440 / FPM Viton (FKM)' - ARI 42쪽 재질 칸)은
    굵은 부분 비율에 따라 어떤 행은 통째 굵게, 어떤 행은 보통으로 번역돼 들쭉날쭉했다 → 긴 줄은 앞·뒤 절반이 모두 굵어야 굵은 글."""
    for q in rects:
        q = fitz.Rect(q[:4])
        if q.width < 6 * max(size, 1.0):
            continue
        mid = (q.x0 + q.x1) / 2
        for half in (fitz.Rect(q.x0, q.y0, mid, q.y1), fitz.Rect(mid, q.y0, q.x1, q.y1)):
            h = _stroke_ratio(page, [tuple(half)], size)
            if h is not None and h < _outline_bold_thr(size):
                return False
    return True


def _outline_bold_thr(size: float) -> float:
    """굵은 글씨 획 두께 기준. 작은 글씨(8pt)는 600dpi 화소 반올림으로 굵은 글씨가 0.115 가 나오고(KR_OM ARI 45쪽
    'Contents:'·'Special features:'), 큰 제목은 좁은 굵은 글꼴(Helvetica Condensed Bold, ARI 데이터시트 제목 0.10~0.11)
    이라 비율이 작다 → 14pt 미만 0.11, 이상 0.097 (보통 글씨는 0.057~0.093)."""
    return 0.11 if (size or 0) < 14 else 0.097


def mark_vector_page_bold(page, units: list) -> int:
    """스캔 쪽으로 처리한 벡터 쪽(글자를 도형으로 그린 쪽 전체를 OCR, KR_OM ARI 'Edition 12/21' 데이터시트)의 OCR 글 굵기도
    윤곽선 글자처럼 획 두께로 정한다. 그림(사진·화면 캡처) 위 글은 건드리지 않는다. 반환: 굵게 바꾼 문구 수."""
    us = [u for u in units if u.source == "ocr-page" and u.size and u.text and not u.rotated]
    if not us:
        return 0
    try:
        imgs = [fitz.Rect(i["bbox"]) for i in page.get_image_info()]
        glyphs = [fitz.Rect(d["rect"]) for d in page.get_drawings()
                  if d.get("fill") is not None and d["rect"].height <= 40 and d["rect"].width <= 40]
    except Exception:  # noqa: BLE001
        return 0
    if len(glyphs) < 100:
        return 0
    n = 0
    big = [im for im in imgs if abs(im) >= 3000 and abs(im) < 0.5 * abs(page.rect)]
    for u in us:
        rects = [fitz.Rect(l[:4]) for l in u.ocr_lines] if u.ocr_lines else [fitz.Rect(u.rect)]
        if any(abs(r & im) > 0.1 * max(abs(r), 1e-6) for r in rects for im in imgs):
            if not u.scope_keep and any(abs(u.rect & im) >= 0.8 * max(abs(u.rect), 1e-6) for im in big):
                # 벡터 쪽 속 사진·프로그램 화면 캡처 그림의 글('of', 'Sat peur' - ARI myValve 화면): 그림 해상도라
                # OCR 이 엉터리이고 4pt 로 덮어써져 화면을 가린다 → 그림 원본 그대로
                u.scope_keep = "사진·화면 캡처 그림 속 글 → 원문 유지"
            continue
        if sum(1 for g in glyphs if g.intersects(u.rect)) < 3:
            continue
        r = _stroke_ratio(page, [tuple(x) for x in rects], u.size)
        if r is None:
            continue
        b = r >= _outline_bold_thr(u.size) and _both_halves_bold(page, [tuple(x) for x in rects], u.size)
        if b != bool(u.bold):
            u.bold = b
            n += b
    return n


_END_SENT_RE = re.compile(r"[.!?:;]\)?[\"']?$")


def mark_outline_bullets(page, units: list) -> int:
    """윤곽선 글자(OCR) 줄 바로 왼쪽에 도형으로 그린 글머리표(줄표 '-'·점 '•')가 있으면 그 문구를 글머리 항목으로 표시한다.
    OCR 이 작은 줄표를 못 읽어 항목끼리 한 문단으로 합쳐지고, 줄표는 원래 자리에 남아 번역문 줄과 어긋났다
    (STG 0008-0010 ARI SAFE 안전밸브 설명서 '- Remove flange covers …' 목록). 반환: 표시한 문구 수."""
    outl = [u for u in units if u.source == "ocr-outline" and not u.bullet]
    if not outl:
        return 0
    try:
        marks = []
        for dr in page.get_drawings():
            r = dr["rect"]
            if dr.get("fill") is not None and 0.3 <= r.height <= 6 and 1.0 <= r.width <= 8:
                marks.append(fitz.Rect(r))
    except Exception:  # noqa: BLE001
        return 0
    n = 0
    for u in outl:
        fb = fitz.Rect((u.ocr_lines or [tuple(u.rect)])[0][:4])
        size = max(u.size or fb.height, 1.0)
        for r in marks:
            dash = r.height <= 0.25 * size and r.width >= 2 * r.height
            dot = 0.2 * size <= r.width <= 0.6 * size and 0.2 * size <= r.height <= 0.6 * size
            if (dash or dot) and fb.x0 - 3.0 * size <= r.x1 <= fb.x0 - 0.3 \
                    and fb.y0 + 0.15 * fb.height <= (r.y0 + r.y1) / 2 <= fb.y1 - 0.1 * fb.height:
                u.bullet = True
                n += 1
                break
    return n


def rule_segments(drawings: list) -> tuple:
    """가는 가로선·세로선 (표 칸 경계·밑줄) 상자 목록 (가로, 세로).
    도형 전체 상자가 가는 것뿐 아니라, 선 여러 개를 한 경로로 그린 표 괘선(KR_OM ARI 'Edition 12/21' 데이터시트 -
    표 전체가 선분 24개짜리 경로 하나)도 선분마다 나눠 본다. 글자 윤곽선(채움만 있는 도형)의 변은 괘선이 아니다."""
    hl, vl = [], []
    for d in drawings:
        r = d.get("rect")
        if r is None:
            continue
        if r.width >= 20 and r.height <= 1.6:
            hl.append(fitz.Rect(r))
            continue
        if r.width <= 1.6 and r.height >= 8:
            vl.append(fitz.Rect(r))
            continue
        items = d.get("items") or []
        if len(items) < 2:
            continue
        stroked = d.get("color") is not None and "s" in (d.get("type") or "")
        w = max(float(d.get("width") or 0.5), 0.3) / 2
        for it in items:
            if it[0] == "l" and stroked:
                a, b = it[1], it[2]
                if abs(a.y - b.y) <= 0.3 and abs(a.x - b.x) >= 20:
                    hl.append(fitz.Rect(min(a.x, b.x), a.y - w, max(a.x, b.x), a.y + w))
                elif abs(a.x - b.x) <= 0.3 and abs(a.y - b.y) >= 8:
                    vl.append(fitz.Rect(a.x - w, min(a.y, b.y), a.x + w, max(a.y, b.y)))
            elif it[0] == "re":
                q = fitz.Rect(it[1])
                if q.width >= 20 and q.height <= 1.6:
                    hl.append(q)
                elif q.width <= 1.6 and q.height >= 8:
                    vl.append(q)
    return hl, vl


def page_vertical_rules(page) -> list:
    """세로 괘선(가는 세로 도형·선) 상자 목록 - 표 칸 경계"""
    try:
        return rule_segments(page.get_drawings())[1]
    except Exception:  # noqa: BLE001
        return []


def merge_outline_paragraphs(units: list, vrules: Optional[list] = None) -> list:
    """윤곽선 글자(OCR) 줄과 텍스트 줄이 섞인 문단을 한 문구로 합친다.
    일부 PDF 는 문단 중간 줄이나 문장 앞부분만 윤곽선(도형)으로 바꿔 넣었다:
      'The minimum test intervals … Tests for other' (텍스트) / 'applications must be determined …' (윤곽선)
      'For the replacement of spare-parts … in an' (윤곽선) + 'authorized workshop.' (텍스트, 같은 줄)
    따로 번역하면 문장이 중간에서 끊겨('…그 밖의' / '용도의 시험 주기는') 뜻이 통하지 않고,
    같은 줄 뒷부분은 원래 자리(오른쪽 끝)에 따로 그려진다. 합친 문구는 텍스트 문구로 다루고,
    윤곽선 줄은 outline_lines 에 적어 번역할 때 그 도형을 지운다."""
    if not any(u.source == "ocr-outline" for u in units):
        return units

    def cand(u):
        return (not u.rotated and not u.tab and u.kind == "text" and not u.scope_keep
                and not u.symbol and not u.leader and u.source in ("native", "ocr-outline")
                and not (u.source == "ocr-outline" and u.uls) and bool(re.search(r"[A-Za-z]{2,}", u.text)))

    def mixed(u):
        return u.source == "ocr-outline" or bool(u.outline_lines)

    def line_boxes(u):
        if u.source == "ocr-outline":
            return [tuple(r[:4]) for r in u.ocr_lines] or [tuple(u.rect)]
        return [tuple(l[:4]) for l in u.lines] or [tuple(u.rect)]

    def absorb(a, b, sep_join=True):
        for u in (a, b):  # 윤곽선 문구 → 텍스트 문구 형태로
            if u.source == "ocr-outline":
                boxes = line_boxes(u)
                u.outline_lines = list(u.outline_lines) + [fitz.Rect(r) for r in boxes]
                u.lines = [(r[0], r[1], r[2], r[3], r[3] - 0.2 * (r[3] - r[1]), u.size) for r in boxes]
                u.ocr, u.source, u.ocr_lines = False, "native", []
        a.text = join_hyphenated([a.text, b.text]) if sep_join else (a.text + " " + b.text)
        a.rect |= b.rect
        a.lines = list(a.lines) + list(b.lines)
        a.outline_lines = list(a.outline_lines) + list(b.outline_lines)
        a.segs = list(a.segs) + list(b.segs)
        a.uls = list(a.uls) + list(b.uls)
        a.icon_map.update(b.icon_map)
        a.icon_img.update(b.icon_img)
        a.obstacles = list(a.obstacles) + list(b.obstacles)
        a.notes = list(a.notes) + [n for n in b.notes if n not in a.notes]
        a.last_x1 = b.rect.x1
        a.align = "left"
        a.bullet = a.bullet or False

    pool = list(units)
    for phase in ("line", "below"):  # 같은 줄 뒷부분을 먼저 붙이고('… in an' + 'authorized workshop.'), 다음에 아랫줄
        changed = True
        while changed:
            changed = False
            pool.sort(key=lambda u: (u.page, round(u.rect.y0, 1), u.rect.x0))
            for a in pool:
                if not cand(a):
                    continue
                for b in pool:
                    if b is a or b.page != a.page or not cand(b) or not (mixed(a) or mixed(b)):
                        continue
                    # 표 칸 안 글은 같은 칸끼리만 ('Pressure less than 85% of set' + 'pressure.')
                    if (a.cell is None) != (b.cell is None):
                        continue
                    if a.cell is not None and max(abs(p_ - q_) for p_, q_ in zip(a.cell, b.cell)) > 1.5:
                        continue
                    if abs(a.size - b.size) > max(0.8, 0.1 * a.size) or bool(a.bold) != bool(b.bold):
                        continue
                    if BULLET_RE.match(b.text) or NUMBERING_RE.match(b.text) or (phase == "below" and b.bullet):
                        continue
                    if len(re.findall(r"\b[a-z]{2,}\b", a.text + " " + b.text)) < 3:
                        continue  # 문장이 아닌 라벨끼리(도면의 'FAN COVER' + 'TOP COVER …')는 잇지 않는다
                    if spec_value_row(a.text) != spec_value_row(b.text):
                        continue  # 설명 줄과 사양값 줄('changeover contact' / 'max. 250 V AC/DC/1 A …')은 따로 (STG 4915쪽)
                    size = max(a.size, b.size, 1.0)
                    la = fitz.Rect(line_boxes(a)[-1])
                    fb = fitz.Rect(line_boxes(b)[0])
                    if phase == "line":
                        yov = min(la.y1, fb.y1) - max(la.y0, fb.y0)
                        ok_ = (yov >= 0.6 * min(la.height, fb.height) and -1.0 * size <= fb.x0 - la.x1 <= 1.5 * size
                               and fb.x1 > la.x1)  # (OCR 줄 상자는 오른쪽 끝을 몇 pt 넓게 잡기도 한다)
                        # 표의 이웃 칸은 잇지 않는다: 사이에 세로 괘선이 있거나, 앞 글이 문장으로 끝나고 뒤 글이 대문자로 시작
                        # ('Back-pressure not taken into account.' | 'Reset (point 7.1) or, …' 가 한 문구로 번역돼
                        #  번역문이 칸 경계를 넘어 옆 칸 위에 써졌다 - ARI 안전밸브 설명서 고장 원인 표)
                        if ok_ and (_END_SENT_RE.search(a.text.strip()) and b.text[:1].isupper()):
                            ok_ = False
                        if ok_ and vrules and any(min(la.x1, fb.x0) - 2 <= (v.x0 + v.x1) / 2 <= max(la.x1, fb.x0) + 2
                                                  and v.y0 <= (fb.y0 + fb.y1) / 2 <= v.y1 for v in vrules):
                            ok_ = False
                    else:
                        gap = fb.y0 - la.y1
                        widths = [r[2] - r[0] for r in line_boxes(a) + line_boxes(b)]
                        # 문장이 이어지는 줄: 윗줄이 문장 끝이 아니고 아랫줄이 소문자로 시작 ('person-' / 'nel only, …').
                        # 여러 단 설명서(Rittal 다국어 쪽)는 옆 단 글이 같은 높이에 있어도 표의 행이 아니다
                        cont = not _END_SENT_RE.search(a.text.strip()) and b.text[:1].islower()
                        ok_ = (-0.3 * size <= gap <= 0.6 * size and abs(fb.x0 - fitz.Rect(line_boxes(a)[0]).x0) <= 2.5
                               and (cont or la.width >= 0.8 * max(widths))
                               and (not _END_SENT_RE.search(a.text.strip()) or b.text[:1].islower()))
                        if ok_ and not cont and any(o is not a and o is not b and o.page == a.page and o.rect.y1 > fb.y0 + 1
                                       and o.rect.y0 < fb.y1 - 1 and (o.rect.x1 < fb.x0 or o.rect.x0 > fb.x1)
                                       and re.search(r"\w{2,}", o.text) for o in pool):
                            ok_ = False  # 같은 높이에 다른 글이 나란히 = 표의 행
                    if not ok_:
                        continue
                    absorb(a, b, sep_join=(phase == "below"))
                    pool.remove(b)
                    changed = True
                    break
                if changed:
                    break
    return pool


def snap_outline_sizes(units: list) -> None:
    """윤곽선 글자(OCR) 줄의 글자 크기를 바로 위/아래 같은 단 본문 크기에 맞춘다.
    원본에서 문단 중간 줄만 윤곽선으로 붙여 넣으면서 크기가 조금 커진 경우(6.4pt 본문 사이 8.2pt 줄)
    번역문 크기가 들쭉날쭉해지는 것을 막는다. 굵기가 같고 크기 차이가 ±30% 안쪽일 때만(제목은 그대로)."""
    nat = [x for x in units if not x.ocr and x.size and not x.rotated]
    for u in units:
        if u.source != "ocr-outline" or not u.size:
            continue
        best = None
        for n in nat:
            if bool(n.bold) != bool(u.bold):
                continue
            xov = min(u.rect.x1, n.rect.x1) - max(u.rect.x0, n.rect.x0)
            if xov < 0.5 * min(u.rect.width, n.rect.width):
                continue
            gap = max(n.rect.y0 - u.rect.y1, u.rect.y0 - n.rect.y1)
            if gap > 2.5 * max(u.size, n.size):
                continue
            if best is None or gap < best[0]:
                best = (gap, n)
        if best and 0.72 <= best[1].size / u.size <= 1.3:
            u.size = best[1].size


def fix_shrunk_ocr_lines(units: list) -> int:
    """OCR 이 줄 앞 기호('E =', 'V =')까지 위아래 두 줄 높이로 묶어 읽어 글자 크기를 작게 잰 한 줄 문구
    ('V = Viton (FPM) -20°C up to 180°C' 6.3pt, 위아래 줄 10.3pt)를 같은 단 이웃 줄 크기로 맞춘다
    (번역문만 눈에 띄게 작아졌다 - ARI 안전밸브 설명서 명판 그림 'Disc design' 목록)."""
    ocr_us = [u for u in units if u.source in ("ocr-page", "ocr-outline") and u.size and u.text]
    n = 0
    for u in ocr_us:
        if len(getattr(u, "ocr_lines", None) or []) > 1:
            continue
        nb = [v.size for v in ocr_us if v is not u and abs(v.rect.x0 - u.rect.x0) <= 25
              and max(v.rect.y0 - u.rect.y1, u.rect.y0 - v.rect.y1) <= 12 and len(getattr(v, "ocr_lines", None) or []) <= 1]
        if len(nb) < 2:
            continue
        m = median(nb)
        if u.size < 0.75 * m and max(nb) <= 1.25 * min(nb) and u.rect.height >= 0.9 * m:
            u.size = m
            nbb = [bool(v.bold) for v in ocr_us if v is not u and abs(v.rect.x0 - u.rect.x0) <= 25
                   and max(v.rect.y0 - u.rect.y1, u.rect.y0 - v.rect.y1) <= 12]
            if nbb and sum(nbb) * 2 < len(nbb):
                u.bold = False  # (앞 기호 'V =' 를 함께 읽어 굵게 잰 것 - 이웃 줄과 같게)
            # 상자도 위·아래 이웃 줄 사이로 줄인다 (덮개가 아래 줄 앞 기호 'N =' 까지 지웠다)
            r = fitz.Rect(u.rect)
            cy = (r.y0 + r.y1) / 2
            for v in ocr_us:
                if v is u or min(v.rect.x1, r.x1) - max(v.rect.x0, r.x0) <= 0:
                    continue
                if v.rect.y1 <= cy and v.rect.y1 > r.y0:
                    r.y0 = v.rect.y1
                elif v.rect.y0 >= cy and v.rect.y0 < r.y1:
                    r.y1 = v.rect.y0
            if r.height >= 0.8 * m:
                u.rect = r
                if getattr(u, "ocr_lines", None):
                    u.ocr_lines = [tuple(r)]
                # 기준선도 새 상자 안으로 (두 줄 높이 때 기준선 509.8 이 남아 번역문이 아래 줄 'N = Neoprene' 로
                # 내려가 부딪혀 5pt 로 줄었다 - KR_OM 18쪽). 이웃 줄의 '기준선 - 상자 밑' 간격을 따른다
                offs = [v.origin_y - v.rect.y1 for v in ocr_us if v is not u and v.origin_y
                        and abs(v.rect.x0 - u.rect.x0) <= 25 and v.size and abs(v.size - m) <= 0.15 * m
                        and max(v.rect.y0 - r.y1, r.y0 - v.rect.y1) <= 12]
                off = median(offs) if offs else -0.22 * m
                u.origin_y = min(max(r.y1 + off, r.y0 + 0.6 * m), r.y1 + 1.0)
            n += 1
    return n


def run_ocr_jobs(doc, jobs: list, ocr, cache: Cache, fhash: str, cfg: Config, label: str = "",
                 erase: Optional[dict] = None) -> dict:
    """jobs: [(pno, mode, clip Rect, exclude rects)] → {job index: [OcrBlock]}
    erase: {job index: [Rect]} - OCR 전에 그림에서 흰색으로 지울 자리(윤곽선 글자 줄의 밑줄)"""
    from engines.ocr_engine import OcrBlock
    erase = erase or {}
    results: dict[int, list] = {}
    pending = []
    for i, (pno, mode, clip, excl) in enumerate(jobs):
        sig = json.dumps([fhash, pno, mode, [round(v, 1) for v in clip],
                          sorted([round(v, 1) for v in r] for r in excl), ocr.signature()]
                         + ([sorted([round(v, 1) for v in r] for r in erase[i])] if erase.get(i) else []))
        key = "ocr|" + hashlib.sha256(sig.encode()).hexdigest()
        hit = cache.get(key)
        if hit is not None:
            results[i] = [OcrBlock.from_json(x) for x in json.loads(hit)]
        else:
            pending.append((i, key))
    if not pending:
        return results
    t0 = time.time()
    n_done = 0
    with ThreadPoolExecutor(max_workers=max(1, cfg.ocr_workers)) as ex:
        live = {}

        def collect(fs):
            nonlocal n_done
            for f in fs:
                i, key = live.pop(f)
                try:
                    blocks = f.result()
                except Exception as e:  # noqa: BLE001
                    print(f"\n  ! OCR 실패 p.{jobs[i][0] + 1} {jobs[i][1]} {tuple(jobs[i][2])}: {e}", file=sys.stderr)
                    blocks = []
                results[i] = blocks
                cache.put(key, json.dumps([b.to_json() for b in blocks], ensure_ascii=False))
                n_done += 1
                print(f"  [{label}] OCR {n_done}/{len(pending)} ({time.time() - t0:.0f}s)",
                      end="\r", flush=True)

        for i, key in pending:
            pno, mode, clip, excl = jobs[i]
            page = doc[pno]
            dpi = ocr.dpi if mode in ("page", "vpage1", "vpage3") else min(600, int(ocr.dpi * 1.25))
            rgb = ocr.render(page, clip=clip, dpi=dpi)  # 렌더링은 메인 스레드에서만
            if mode in ("vpage1", "vpage3"):
                # 세로 글자 줄: 이웃 글자 영역은 지우고, 그림을 90° 돌려 가로 글로 읽는다 (좌표는 돌린 그림 기준 pt 로 돌려줌)
                import numpy as _np
                sc = dpi / 72.0
                rgb = rgb.copy()
                hh, ww = rgb.shape[:2]
                for er in excl:
                    x0 = max(0, int((er[0] - clip.x0) * sc))
                    x1 = min(ww, int((er[2] - clip.x0) * sc) + 1)
                    y0 = max(0, int((er[1] - clip.y0) * sc))
                    y1 = min(hh, int((er[3] - clip.y0) * sc) + 1)
                    if x1 > x0 and y1 > y0:
                        rgb[y0:y1, x0:x1] = 255
                rot = _np.ascontiguousarray(_np.rot90(rgb, 1 if mode == "vpage1" else 3))
                f = ex.submit(ocr.ocr_image, rot, (0.0, 0.0), sc, "page", [])
                live[f] = (i, key)
                del rgb, rot
                while len(live) >= max(2, cfg.ocr_workers * 2):
                    done, _ = wait(list(live), return_when=FIRST_COMPLETED)
                    collect(done)
                continue
            if erase.get(i):
                sc = dpi / 72.0
                rgb = rgb.copy()  # (렌더 결과 배열은 읽기 전용)
                hh, ww = rgb.shape[:2]
                for er in erase[i]:
                    x0 = max(0, int((er[0] - clip.x0) * sc) - 1)
                    x1 = min(ww, int((er[2] - clip.x0) * sc) + 2)
                    y0 = max(0, int((er[1] - clip.y0) * sc) - 1)
                    y1 = min(hh, int((er[3] - clip.y0) * sc) + 2)
                    if x1 > x0 and y1 > y0 and (er[3] - er[1]) > 3 * (er[2] - er[0]):
                        rgb[y0:y1, x0:x1] = 255  # 세로 괘선: 통째로 지운다
                    elif x1 > x0 and y1 > y0:
                        # 밑줄을 뚫고 내려가는 글자 꼬리(g·p·y)는 남긴다: 밑줄 바로 위·아래가 모두 어두운 열은 지우지 않는다
                        # (통째로 지우면 'carrying' 이 'carrvinag' 로 읽혔다)
                        g = rgb[:, x0:x1].mean(axis=2) if rgb.ndim == 3 else rgb[:, x0:x1]
                        above = g[max(0, y0 - 2)] < 128
                        below = g[min(hh - 1, y1 + 1)] < 128
                        cols = [c for c in range(x1 - x0) if not (above[c] and below[c])]
                        if cols:
                            import numpy as _np
                            rgb[y0:y1, _np.array(cols) + x0] = 255
            f = ex.submit(ocr.ocr_image, rgb, (clip.x0, clip.y0), dpi / 72.0, mode,
                          [tuple(r) for r in excl])
            live[f] = (i, key)
            del rgb
            while len(live) >= max(2, cfg.ocr_workers * 2):
                done, _ = wait(list(live), return_when=FIRST_COMPLETED)
                collect(done)
        collect(list(as_completed(list(live))))
    print(" " * 70, end="\r")
    return results


_T3_NUM_RE = re.compile(rb"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_T3_TOK_RE = re.compile(rb"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|[A-Za-z*'\"]+|\[|\]|<<|>>|/[^\s/\[\]<>()]+")


def _type3_glyph_box(stream: bytes) -> Optional[tuple]:
    """Type3 글자 그리기 명령에서 실제로 그린 모양의 상자(글자 공간). 그림(BI/Do)이 들어 있으면 None, 빈 글자는 ()"""
    if b" BI" in stream or b"\nBI" in stream or b" Do" in stream or b"\nDo" in stream:
        return None
    ctm = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
    stack = []
    ops = []
    xs, ys = [], []

    def put(x, y):
        a, b, c, d, e, f = ctm
        xs.append(a * x + c * y + e)
        ys.append(b * x + d * y + f)

    for tok in _T3_TOK_RE.findall(stream):
        if _T3_NUM_RE.fullmatch(tok):
            ops.append(float(tok))
            continue
        op = tok
        if op == b"q":
            stack.append(list(ctm))
        elif op == b"Q":
            if stack:
                ctm = stack.pop()
        elif op == b"cm" and len(ops) >= 6:
            a2, b2, c2, d2, e2, f2 = ops[-6:]
            a, b, c, d, e, f = ctm
            ctm = [a2 * a + b2 * c, a2 * b + b2 * d, c2 * a + d2 * c, c2 * b + d2 * d,
                   e2 * a + f2 * c + e, e2 * b + f2 * d + f]
        elif op in (b"m", b"l") and len(ops) >= 2:
            put(ops[-2], ops[-1])
        elif op == b"c" and len(ops) >= 6:
            for k in range(0, 6, 2):
                put(ops[-6 + k], ops[-5 + k])
        elif op in (b"v", b"y") and len(ops) >= 4:
            for k in range(0, 4, 2):
                put(ops[-4 + k], ops[-3 + k])
        elif op == b"re" and len(ops) >= 4:
            x, y, w, h = ops[-4:]
            put(x, y)
            put(x + w, y + h)
        ops = []
    if not xs:
        return ()  # 그린 것이 없는 글자(빈칸)
    return min(xs), min(ys), max(xs), max(ys)


def fix_type3_font_bbox(doc) -> int:
    """글자 상자(FontBBox·d1)가 실제 글자 모양보다 훨씬 큰 Type3 글꼴을 실제 크기로 바로잡는다. 반환: 고친 글꼴 수.
    FHS 0057 SKF 선언서 쪽의 'T2' 글꼴: FontBBox [-10 -10 10 10] (글자 크기의 20배), 실제 글자는 0~1 안.
    그대로 두면 (1) 줄 상자가 위아래 여러 줄을 덮어 글자깨짐 OCR 낱말이 뒤섞이고 번역문이 겹쳐 쌓이며,
    (2) 한 줄을 지울 때(redaction) MuPDF 가 이 큰 상자로 판단해 위아래 줄의 글자(표준 번호 표, 형식 값)까지 지운다.
    보이는 모양은 그대로다(실제로 그린 모양을 모두 담는 상자 + 여유 10%). 이미 정상인 글꼴은 건드리지 않는다"""
    fixed = 0
    try:
        n = doc.xref_length()
    except Exception:  # noqa: BLE001
        return 0
    for x in range(1, n):
        try:
            if doc.xref_get_key(x, "Subtype") != ("name", "/Type3"):
                continue
            t, bb = doc.xref_get_key(x, "FontBBox")
            if t != "array":
                continue
            fb = [float(v) for v in bb.strip("[]").split()]
            if len(fb) != 4:
                continue
            t, fm = doc.xref_get_key(x, "FontMatrix")
            m = [float(v) for v in fm.strip("[]").split()] if t == "array" else [0.001, 0, 0, 0.001, 0, 0]
            em = abs(m[3]) or 0.001  # 글자 공간 1 단위 = 글자 크기 × em
            if (fb[3] - fb[1]) * em <= 3.0:
                continue  # 정상 (높이가 글자 크기의 3배 이하)
            t, cp = doc.xref_get_key(x, "CharProcs")
            if t == "xref":
                cp_xref = int(cp.split()[0])
                cp_obj = doc.xref_object(cp_xref)
            elif t == "dict":
                cp_obj = cp
            else:
                continue
            procs = [int(v) for v in re.findall(r"(\d+) 0 R", cp_obj)]
            boxes = {}
            ok = bool(procs)
            for px in procs:
                st = doc.xref_stream(px)
                if not st:
                    continue
                gb = _type3_glyph_box(st)
                if gb is None:
                    ok = False
                    break
                boxes[px] = (st, gb)
            drawn = [b[1] for b in boxes.values() if b[1]]
            if not ok or not drawn:
                continue
            x0 = min(b[0] for b in drawn)
            y0 = min(b[1] for b in drawn)
            x1 = max(b[2] for b in drawn)
            y1 = max(b[3] for b in drawn)
            if (y1 - y0) * em > 3.0 or y1 <= y0:
                continue  # 실제 글자도 큼 → 손대지 않음
            mx, my = 0.1 * (x1 - x0), 0.1 * (y1 - y0)
            nb = [x0 - mx, y0 - my, x1 + mx, y1 + my]
            for px, (st, gb) in boxes.items():
                # 'wx 0 llx lly urx ury d1' 의 상자만 실제 상자로 (d0 글자는 그대로)
                new = re.sub(rb"^(\s*[-+\d.]+\s+[-+\d.]+\s+)[-+\d.]+\s+[-+\d.]+\s+[-+\d.]+\s+[-+\d.]+(\s+d1)",
                             lambda mm: mm.group(1) + (" ".join(f"{v:.4f}" for v in nb)).encode() + mm.group(2),
                             st, count=1)
                if new != st:
                    doc.update_stream(px, new)
            doc.xref_set_key(x, "FontBBox", "[" + " ".join(f"{v:.4f}" for v in nb) + "]")
            fixed += 1
        except Exception:  # noqa: BLE001
            continue
    return fixed


def clean_font_rects(page) -> tuple[list, list]:
    """글자깨짐 쪽에서 (멀쩡한 글꼴 글자 상자들, 깨진 Type3 글꼴 글자 상자들). 깨진 쪽 위에 따로 찍힌
    쪽 번호 도장('354/4437', Arial) 같은 멀쩡한 글자는 OCR 로 바꾸지 않고 원래 글자 그대로 둔다"""
    try:
        t3 = {f[3] for f in page.get_fonts() if f[2] == "Type3"}
        tr = page.get_texttrace()
    except Exception:  # noqa: BLE001
        return [], []
    clean, bad = [], []
    for t in tr:
        if not t.get("chars"):
            continue
        r = fitz.Rect(t["bbox"])
        (bad if t.get("font") in t3 else clean).append(r)
    return clean, bad


def clean_char_boxes(page) -> list:
    """글자깨짐 쪽에서 멀쩡한 글꼴(Type3 이 아닌)로 찍힌 글자 하나하나의 상자 (쪽 번호 도장 '352/4437' 등).
    깨진 글꼴 문구를 지울 때 이 글자는 피한다 (머리글 끝 'B' 에 걸친 도장의 '3' 이 같이 지워지지 않게)"""
    try:
        t3 = {f[3] for f in page.get_fonts() if f[2] == "Type3"}
        if not t3:
            return []
        out = []
        for t in page.get_texttrace():
            if t.get("font") in t3:
                continue
            for ch in t.get("chars") or ():
                if len(ch) >= 4 and chr(ch[0]).strip():
                    r = fitz.Rect(ch[3])
                    if not r.is_empty:
                        out.append(r)
        return out
    except Exception:  # noqa: BLE001
        return []


def _split_around(r, lr, keep: list) -> list:
    """지우기 상자 r 을 지키는 글자 상자들(keep)과 겹치지 않게 나눈다. lr = 원문 줄 상자.
    줄 밖(왼쪽·오른쪽)에 중심이 있는 글자 → 그 쪽 끝을 줄인다.
    줄 위·아래로 삐져나온 글자(위첨자처럼 찍힌 도장) → 그 글자 폭만큼은 위·아래를 깎은 조각으로 지운다."""
    pieces = [fitz.Rect(r)]
    for c in keep:
        if not c.intersects(r):
            continue
        cx, cy = (c.x0 + c.x1) / 2, (c.y0 + c.y1) / 2
        out = []
        for p in pieces:
            if not c.intersects(p):
                out.append(p)
                continue
            if cx > lr.x1 - 0.1:
                out.append(fitz.Rect(p.x0, p.y0, min(p.x1, c.x0 - 0.1), p.y1))
            elif cx < lr.x0 + 0.1:
                out.append(fitz.Rect(max(p.x0, c.x1 + 0.1), p.y0, p.x1, p.y1))
            elif cy < lr.y0 + 0.2 * lr.height or cy > lr.y1 - 0.2 * lr.height:
                above = cy < (lr.y0 + lr.y1) / 2
                out.append(fitz.Rect(p.x0, p.y0, min(p.x1, c.x0 - 0.1), p.y1))
                out.append(fitz.Rect(max(p.x0, c.x1 + 0.1), p.y0, p.x1, p.y1))
                mid = (fitz.Rect(max(p.x0, c.x0 - 0.1), max(p.y0, c.y1 + 0.1), min(p.x1, c.x1 + 0.1), p.y1) if above
                       else fitz.Rect(max(p.x0, c.x0 - 0.1), p.y0, min(p.x1, c.x1 + 0.1), min(p.y1, c.y0 - 0.1)))
                out.append(mid)
            else:
                out.append(p)  # 줄 한가운데 있는 멀쩡한 글자는 이 줄의 글자다: 그대로 지운다
        pieces = [p for p in out if not p.is_empty and p.width > 0.05 and p.height > 0.05]
    return pieces


def _ocr_text_ok(t: str) -> bool:
    """글자깨짐 쪽 OCR 글이 읽을 만한가: 3글자 이상 낱말(또는 흔한 2글자 낱말)이 있고, 숫자·기호 조각이 대부분이 아님
    ('ee 1 0) 0 16' 같은 점선 목차 줄 오독은 아님)"""
    t = t or ""
    good = [w for w in re.findall(r"[A-Za-z]{2,}", t)
            if len(w) >= 3 or w.lower() in ("on", "of", "to", "in", "at", "is", "or", "by", "no", "up", "ok")]
    if not good:
        return False
    return not (len(t) >= 8 and sum(len(w) for w in good) < 0.25 * len(re.sub(r"[\s.·…]", "", t)))


_PRE_OCR_TABLE_KEEP_RE = re.compile(r"^(?:수치 위주 표|부품목록 표|표 '[^']*' 열)")


def trim_outline_bullets(page, units: list) -> int:
    """윤곽선 글자(OCR) 줄 상자 맨 앞에 글머리 네모(■)가 들어 있으면 상자에서 뺀다. OCR 이 네모를 글자로 읽지 않아도 줄 상자에는
    들어가서, 번역문 배경에 덮여 네모가 사라지고 글이 네모 자리에서 시작했다 (STG 0008-0010 9781쪽 Rittal 안전 지침).
    네모: 곡선 없이 채운 정사각형, 글자 크기의 0.25~0.75배, 뒤에 빈틈이 있는 것. 반환: 고친 줄 수."""
    cand = [u for u in units if u.source == "ocr-outline" and not u.rotated and u.ocr_lines]
    if not cand:
        return 0
    sq = []
    try:
        for d_ in page.get_cdrawings():
            r = d_["rect"]
            w, h = r[2] - r[0], r[3] - r[1]
            if not (1.5 <= w <= 12 and 0.85 <= w / max(h, 0.01) <= 1.18) or "f" not in (d_.get("type") or ""):
                continue
            its = d_.get("items") or []
            if len(its) <= 5 and its and all(it[0] in ("re", "l", "qu") for it in its):
                sq.append(fitz.Rect(r))
    except Exception:  # noqa: BLE001
        return 0
    n = 0
    for u in cand:
        lines, hit = [], False
        for ln in u.ocr_lines:
            sz = max(u.size or 0.0, 4.0)
            b = next((q for q in sq if abs(q.x0 - ln[0]) <= 0.25 * sz and ln[1] - 1 <= (q.y0 + q.y1) / 2 <= ln[3] + 1
                      and 0.25 * sz <= q.width <= 0.75 * sz and ln[2] - q.x1 > 2 * sz), None)
            if b is not None:
                ln = (b.x1 + 0.3 * sz, *tuple(ln)[1:])
                hit = True
                n += 1
            lines.append(ln)
        if hit:
            u.ocr_lines = lines
            u.rect = fitz.Rect(min(l[0] for l in lines), u.rect.y0, u.rect.x1, u.rect.y1)
    return n


def _separate_items(prev: str, cur: str, a_, b_, sz: float, others: list) -> bool:
    """글자깨짐 쪽의 위·아래 두 줄이 이어지는 문장이 아니라 나란한 항목인가. a_, b_: 줄 상자(x0, y0, x1, y1), others: 다른 문구들"""
    wp, wc = re.findall(r"[A-Za-z]{2,}", prev), re.findall(r"[A-Za-z]{2,}", cur)
    if not wp or not wc or len(wp) > 4 or TERMINAL_RE.search(prev) or re.search(r"[,;:\-]$", prev) or (
            WORD_CONNECTOR_END_RE.search(prev)):
        return False
    if len(wc[0]) >= 4 and len(wc) <= 4 and wc[0].lower() in (wp[0].lower(), wp[-1].lower()):
        return True
    return b_[2] > a_[2] + 3 * sz and any(
        not v.rotated and a_[2] + 0.5 * sz <= v.rect.x0 < b_[2]
        and v.rect.y0 < (a_[1] + a_[3]) / 2 < v.rect.y1 for v in others)


_OCR_IN_UNIT_RE = re.compile(r"\(in(mm|cm|kg|inch|inches)\)")


def _garbled_base_pitch(units: list) -> float:
    """글자깨짐 쪽 본문의 줄 간격(글자 크기 배수): 문구 안 이웃 줄 간격 가운데 좁은 쪽(하위 25%). 모르면 0"""
    ps = []
    for u in units:
        lns = u.lines or []
        if u.source != "native-ocr" or u.rotated or len(lns) < 2:
            continue
        sz = max(u.size or 0.0, 4.0)
        ps += [(b[3] - a[3]) / sz for a, b in zip(lns, lns[1:]) if 0.8 * sz <= b[3] - a[3] <= 3 * sz]
    return sorted(ps)[len(ps) // 4] if len(ps) >= 8 else 0.0


def _spaced_row(prev: str, a_, b_, sz: float, base: float, others: list) -> bool:
    """'항목 이름 | 값' 이 줄마다 짝지은 목록에서 아랫줄이 새 행인가: 본문보다 넓은 줄 간격(1.25배 이상)이고 아랫줄과 같은 높이에
    옆 열의 줄이 있을 때 ('material of case | pressed steel', 'material of window | glass', … 이름들이 한 문구로 묶여
    번역문 줄이 값과 어긋났다 - STG 0008-0010 6632·9659쪽 WEIGEL 계기). 연결어·쉼표로 끝난 줄은 이어지는 문장이다."""
    if not base or (b_[3] - a_[3]) < 1.25 * base * sz or re.search(r"[,\-]$", prev) or WORD_CONNECTOR_END_RE.search(prev):
        return False
    # (윗줄에 제 값이 있어도 새 행: 아랫줄 값이 숫자 '2' 하나뿐이면 문구로 남지 않는다 - 'operating voltage' / 'pollution level')
    return any(abs(l[3] - r[3]) <= 0.35 * sz and (l[0] >= r[2] + 0.3 * sz or l[2] <= r[0] - 0.3 * sz)
               for v in others if not v.rotated for l in (v.lines or [tuple(v.rect)]) for r in (a_, b_))


def split_garbled_title_lines(units: list) -> list:
    """글자깨짐 쪽: OCR 전에는 글자가 엉터리라 줄 잇기가 줄 내용을 못 보고 한 덩어리로 묶는 경우가 있다
    (머리말 'MANUAL' / 'Oil Mist Separator' 가 어떤 쪽은 두 줄, 어떤 쪽은 한 줄 번역 - STG 0008-0010 Franke 설명서,
    통일성). OCR 로 읽은 줄 글을 보고, 짧은 제목 줄(4낱말 이하, 문장부호·연결어로 끝나지 않고 오른쪽이 크게 빈 줄)
    다음에 대문자로 시작하는 줄이 오면 따로 나눈다."""
    out: list = []
    base = _garbled_base_pitch(units)
    for u in units:
        u._base_pitch = base  # (뒤의 merge_garbled_continuations 도 같은 줄 간격으로 본다)
        lt = getattr(u, "_line_texts", None) or {}
        if u.source == "native-ocr" and _OCR_IN_UNIT_RE.search(u.text or ""):
            # 'dimensions (in mm)' 를 '(inmm)' 으로 붙여 읽어 외국어로 잘못 보고 원문으로 남겼다 (9659쪽)
            u.text = _OCR_IN_UNIT_RE.sub(r"(in \1)", u.text)
            for k in list(lt):
                lt[k] = _OCR_IN_UNIT_RE.sub(r"(in \1)", lt[k])
        lns = list(u.lines or [])
        if u.source != "native-ocr" or len(lns) < 2 or len(lt) < len(lns) or u.rotated:
            out.append(u)
            continue
        sz = max(u.size or 0.0, 4.0)
        xmax = max(l[2] for l in lns)
        cuts = []
        for k in range(1, len(lns)):
            prev, cur = lt.get(k - 1, "").strip(), lt.get(k, "").strip()
            # 나란한 항목: 같은 낱말로 시작하는 짧은 줄('ammeters' / 'ammeters 100 A'), 윗줄 끝 낱말로 시작하는 줄, 그리고
            # 짧은 줄 오른쪽에 제 값('measuring unit | DC voltage or current')이 따로 있는데 아랫줄이 그 값 밑까지 뻗은 경우
            # (STG 0008-0010 9659쪽 WEIGEL 계기: 한 문구로 묶여 5.4pt 로 줄고 값과 겹쳤다)
            others = [v for v in units if v is not u]
            if _separate_items(prev, cur, lns[k - 1], lns[k], sz, others) or (
                    prev and cur and _spaced_row(prev, lns[k - 1], lns[k], sz, base, others)):
                cuts.append(k)
                continue
            if u.cell is not None:
                continue
            if (prev and cur and re.match(r"[A-Z0-9]", cur) and len(prev.split()) <= 4
                    and not re.search(r"[.,;:\-]$", prev) and not WORD_CONNECTOR_END_RE.search(prev)
                    and lns[k - 1][2] < xmax - 3 * sz):
                cuts.append(k)
        if not cuts:
            out.append(u)
            continue
        lw = getattr(u, "_line_words", None) or {}
        for a_, b_ in zip([0] + cuts, cuts + [len(lns)]):
            g = list(range(a_, b_))
            v = copy.copy(u)
            _set_toc_lines(v, [lns[k] for k in g])
            v.notes = list(u.notes)
            v._line_texts = {i: lt[k] for i, k in enumerate(g) if k in lt}
            v._line_words = {i: lw[k] for i, k in enumerate(g) if k in lw}
            v.text = clean_text(" ".join(lt.get(k, "") for k in g).strip())
            out.append(v)
    return out


def _marker_glyph_rects(page) -> list:
    """쪽의 글자 조각 상자 중 빈칸이 아닌 것 (글자깨짐 쪽 각주·목록 번호 자리 확인용)."""
    out = []
    try:
        for b in page.get_text("rawdict")["blocks"]:
            for ln in b.get("lines", []):
                for sp in ln["spans"]:
                    t = "".join(c["c"] for c in sp["chars"])
                    if t.strip(" \t\xa0"):
                        out.append(fitz.Rect(sp["bbox"]))
    except Exception:  # noqa: BLE001
        return []
    return out


def merge_garbled_continuations(units: list, page=None) -> list:
    """글자깨짐 쪽: OCR 글로 바꾼 뒤 이어지는 줄을 한 문구로 묶는다.
    줄 잇기(merge_paragraphs)는 OCR 전의 깨진 글자로 하므로 'Make sure that the grease in the SYSTEM 24 is'
    + 'suitable.' 처럼 문장 둘째 줄이 따로 남는다 → 첫 줄 번역이 둘째 줄 자리를 못 써 4pt 로 줄어든다
    (0041 SKF LAGD 윤활기 설치 쪽). 같은 왼쪽 끝·같은 크기·바로 아랫줄이고, 윗줄이 문장 끝이 아니며
    아랫줄이 소문자로 시작(또는 윗줄이 연결어로 끝)할 때만 잇는다."""
    def ok(u):
        return (u.kind == "text" and not u.rotated and not u.scope_keep
                and bool(re.search(r"[A-Za-z]{2,}", u.text or "")))

    def same_cell(a, b):
        # 표 칸 안 문장도 같은 칸이면 잇는다 ('Filtered oil cannot drain' / 'off' → 'off' 만 따로 'OFF' 로 번역되던 문제,
        # STG 0008-0010 Franke 고장진단 표). 칸 밖 글과 칸 안 글, 서로 다른 칸끼리는 잇지 않는다
        if a.tkey != b.tkey:
            return False
        if a.cell is None or b.cell is None:
            return a.cell is None and b.cell is None
        return all(abs(x - y) <= 2 for x, y in zip(tuple(a.cell), tuple(b.cell)))
    for u in units:  # (목차 줄 나누기 뒤에 생긴 엉터리 OCR 조각도 원본 그대로)
        if u.source == "native-ocr" and not u.scope_keep and u.text and not _ocr_text_ok(u.text):
            u.scope_keep = "글자깨짐 쪽의 번호·기호 → 원본 글자 그대로"
    # 번호 '1.' 과 문장 둘째 줄이 한 문구로 묶이고 첫 줄만 따로 남은 경우: 둘째 줄부터를 첫 줄 문구로 옮긴다
    for lab in units:
        lns = list(lab.lines or [])
        if len(lns) < 2 or lab.cell is not None or lab.rotated:
            continue
        sz = max(lab.size or 0.0, 4.0)
        f0 = fitz.Rect(lns[0][:4])
        lt = getattr(lab, "_line_texts", {}) or {}
        if f0.width > 2.5 * sz or re.search(r"[A-Za-z]{2,}", lt.get(0, "")):
            continue
        rest = [fitz.Rect(l[:4]) for l in lns[1:]]
        if min(r.x0 for r in rest) < f0.x1:
            continue
        heads = [t for t in units if t is not lab and t.cell is None and t.rect.x0 >= f0.x1 - 1
                 and abs(t.rect.x0 - rest[0].x0) <= 3 and min(t.rect.y1, f0.y1) - max(t.rect.y0, f0.y0) >= 0.5 * f0.height
                 and not t.scope_keep and _ocr_text_ok(t.text)]
        if len(heads) != 1:
            continue
        t = heads[0]
        more = " ".join(lt[k] for k in sorted(lt) if k >= 1 and lt[k])
        if not more or not _ocr_text_ok(t.text + " " + more):
            continue
        t.text = clean_text(join_hyphenated([t.text.rstrip(), more]))
        t.lines = list(t.lines) + lns[1:]
        for r in rest:
            t.rect |= r
        t.last_x1 = rest[-1].x1
        lab.lines = [lns[0]]
        lab.rect = fitz.Rect(f0)
        lab.text = clean_text(lt.get(0, ""))
        if not re.search(r"[A-Za-z]{2,}", lab.text):
            lab.scope_keep = "글자깨짐 쪽의 번호·기호 → 원본 글자 그대로"
    # 첫 줄 바로 왼쪽(글자 크기 3배 안)에 문구에 들지 않은 번호 글자가 있는 문구 = 새 각주·목록 항목
    # (STG 0008-0010 Franke 정비 주기 표 각주: 제어문자로 깨진 각주 번호 '2' 는 문구로 남지 않아 각주 1 끝
    #  'suction pipe' 에 각주 2 'in places of high air pollution …' 가 붙었다). 뒤의 merge_paragraphs 도 이 표시를 따른다
    if page is not None:
        marks = _marker_glyph_rects(page)
        for u in units:
            if u.source != "native-ocr" or not marks:
                continue
            sz = max(u.size or 0.0, 4.0)
            bl = fitz.Rect((u.lines or [tuple(u.rect)])[0][:4])
            for m in marks:
                if (m.x1 <= bl.x0 + 0.5 and m.x0 >= bl.x0 - 3 * sz
                        and min(m.y1, bl.y1) - max(m.y0, bl.y0) >= 0.3 * min(m.height, bl.height)
                        and not any(v is not u and v.rect.contains(fitz.Point((m.x0 + m.x1) / 2, (m.y0 + m.y1) / 2))
                                    for v in units)):
                    u._item_start = True
                    break
    pool = sorted(units, key=lambda u: (round(u.rect.y0, 1), u.rect.x0))
    gone = set()
    for a in pool:
        if id(a) in gone or not ok(a):
            continue
        while True:
            sz = max(a.size or 0.0, 4.0)
            last = fitz.Rect((a.lines or [tuple(a.rect)])[-1][:4])
            below = [b for b in pool if b is not a and id(b) not in gone and ok(b)
                     and abs(b.rect.x0 - a.rect.x0) <= 3 and -0.3 * sz <= b.rect.y0 - last.y1 <= 0.8 * sz
                     and abs((b.size or 0) - (a.size or 0)) <= 0.1 * sz and same_cell(a, b)]
            if len(below) != 1:
                break
            b = below[0]
            at, bt = a.text.rstrip(), b.text.lstrip()
            if re.search(r"[.!?:;]$", at) or BULLET_RE.match(bt) or NUMBERING_RE.match(bt) or b.bullet:
                break  # (글머리표 항목은 따로 - 깨진 '-' 글머리표 목록 'ambient temperatures' / 'dust' / 'soiling' …)
            if not (bt[:1].islower() or WORD_CONNECTOR_END_RE.search(at)):
                break
            if getattr(b, "_item_start", False):
                break  # 아랫줄 바로 왼쪽에 번호 글자 = 새 각주·목록 항목
            others = [o for o in pool if o is not a and o is not b and id(o) not in gone]
            b0 = tuple((b.lines or [tuple(b.rect)])[0][:4])
            if _separate_items(at, bt, tuple(last), b0, sz, others) or _spaced_row(
                    at, tuple(last), b0, sz, getattr(a, "_base_pitch", 0.0), others):
                break
            # 사이에 다른 문구(옆 열의 글)가 끼어 있으면 잇지 않는다
            span = fitz.Rect(min(a.rect.x0, b.rect.x0), last.y1, max(a.rect.x1, b.rect.x1), b.rect.y0)
            if any(o is not a and o is not b and id(o) not in gone and (o.rect & span).get_area() > 1 for o in pool):
                break
            a.text = join_hyphenated([at, bt])
            a.rect |= b.rect
            a.lines = list(a.lines) + list(b.lines)
            a.segs = list(a.segs) + list(b.segs)
            a.uls = list(a.uls) + list(b.uls)
            a.notes = list(a.notes) + [n for n in b.notes if n not in a.notes]
            a.last_x1 = b.rect.x1
            gone.add(id(b))
    return [u for u in units if id(u) not in gone]


def keep_partly_read_tables(units: list) -> int:
    """글자깨짐 쪽: 표의 한 열에서 OCR 이 못 읽은 행(빈 글)이 2행 이상 섞이면 그 표 범위를 통째 원문 유지한다.
    못 읽은 행은 원본 글자 그대로 남으므로, 읽힌 행만 번역하면 표 안에 영어 행·한글 행이 섞인다
    (0057 SKF 예비품 표 p.421: 6행 중 3행만 읽혀 일부만 번역 - 부품표는 원문 유지 원칙). 반환: 원문 유지한 칸 수."""
    def empty(u):  # OCR 이 한 낱말도 못 읽은 줄 (번호·'YES' 같은 짧은 글은 읽힌 것으로 본다)
        return not (u.text or "").strip()
    cands = [u for u in units if u.source in ("native", "native-ocr") and not u.rotated and u.size]
    cols: dict = {}
    for u in cands:
        cols.setdefault(round(u.rect.x0 / 3), []).append(u)
    n = 0
    for col in cols.values():
        col = sorted(col, key=lambda u: u.rect.y0)
        runs, cur = [], [col[0]] if col else []
        for a, b in zip(col, col[1:]):
            sz = max(a.size, 4.0)
            g = b.rect.y0 - a.rect.y0
            if abs(b.size - a.size) <= 0.15 * sz and 1.1 * sz <= g <= 2.5 * sz and (
                    len(cur) < 2 or abs(g - (cur[-1].rect.y0 - cur[-2].rect.y0)) <= 0.25 * g):
                cur.append(b)
            else:
                runs.append(cur)
                cur = [b]
        if cur:
            runs.append(cur)
        for run in runs:
            if len(run) < 4:
                continue
            ne = sum(1 for u in run if empty(u))
            if ne < 2 or ne == len(run):
                continue
            y0, y1 = run[0].rect.y0 - 1, run[-1].rect.y1 + 1
            xlim = max(u.rect.x1 for u in run) + 160
            x0 = min(u.rect.x0 for u in run) - 80
            for o in units:
                cy = (o.rect.y0 + o.rect.y1) / 2
                if (y0 <= cy <= y1 and x0 <= o.rect.x0 < xlim and (o.text or "").strip() and not o.scope_keep
                        and len(re.findall(r"\b[a-z]{2,}\b", o.text)) < 7):  # (설명 문장은 번역)
                    o.scope_keep = "OCR 로 못 읽은 행이 섞인 표 → 표 전체 원문 유지 (일부 행만 번역되지 않게)"
                    n += 1
    return n


def assign_ocr_words(units: list[Unit], words: list, page=None) -> None:
    """글자깨짐 페이지: OCR 단어를 원본 텍스트 상자(Unit)에 넣어 글자 내용을 교체한다.
    page 를 주면 멀쩡한 글꼴로 적힌 문구(쪽 번호 도장 등)는 원래 글자를 그대로 두고, 그 글자와 붙어 읽힌
    OCR 낱말('notice354/4437')에서는 그 글자를 뺀다"""
    if page is not None:
        good, bad = clean_font_rects(page)
        if good and bad:
            # 멀쩡한 글자(쪽 번호 도장)에 걸친 OCR 낱말은 그 글자 자리만큼 잘라낸다 ('notic@54/4437' → 'notic')
            for w in words:
                wr = fitz.Rect(w.rect)
                for r in good:
                    if not wr.intersects(r) or wr.width <= 0:
                        continue
                    if min(wr.y1, r.y1) - max(wr.y0, r.y0) < 0.4 * min(wr.height, r.height):
                        continue
                    n = len(w.text)
                    if r.x0 <= wr.x0 + 0.5 and r.x1 >= wr.x1 - 0.5:
                        w.text = ""
                    elif r.x0 > wr.x0 + 0.5 and r.x1 >= wr.x1 - 0.5:  # 도장이 낱말 오른쪽을 덮음
                        k = int(round(n * (r.x0 - wr.x0) / wr.width))
                        w.text = w.text[:k].rstrip("@©®")
                        wr.x1 = r.x0
                    elif r.x0 <= wr.x0 + 0.5 and r.x1 < wr.x1 - 0.5:  # 왼쪽을 덮음
                        k = int(round(n * (wr.x1 - r.x1) / wr.width))
                        w.text = w.text[n - k:].lstrip("@©®") if k else ""
                        wr.x0 = r.x1
                    w.rect = tuple(wr) if isinstance(w.rect, tuple) else wr
                    if not w.text:
                        break
            words = [w for w in words if w.text]
            keep = []
            for u in units:
                ur = fitz.Rect(u.rect)
                a = max(abs(ur), 1e-6)
                g = sum(abs(ur & r) for r in good if ur.intersects(r))
                bd = sum(abs(ur & r) for r in bad if ur.intersects(r))
                if g >= 0.5 * a and bd < 0.1 * a and re.search(r"[A-Za-z0-9]{2,}", u.text or ""):
                    keep.append(u)
            if keep:
                kept = [(fitz.Rect(u.rect), u.text.strip()) for u in keep]
                for w in words:
                    wr = fitz.Rect(w.rect)
                    for r, t in kept:
                        if len(t) >= 3 and t in w.text and wr.intersects(r):
                            w.text = w.text.replace(t, " ").strip()
                words = [w for w in words if w.text]
                units = [u for u in units if u not in keep]
    # 낱말 하나는 한 문구에만 넣는다: 낱말 가운데를 품은 원문 줄 가운데 가장 작은 줄의 문구.
    # (목차처럼 번호 열·제목 열이 따로 묶여 문구 상자끼리 겹치면, 상자 기준으로는 같은 낱말이 두 문구에
    #  함께 들어가 번역문이 겹쳐 찍힌다 - FHS 0057 SKF 목차 '4.7 Processing …')
    owned: dict[int, list] = {id(u): [] for u in units}
    for w in words:
        wr = fitz.Rect(w.rect)
        c = fitz.Point((wr.x0 + wr.x1) / 2, (wr.y0 + wr.y1) / 2)
        best = None
        for u in units:
            for k, ln in enumerate(u.lines or [(u.rect.x0, u.rect.y0, u.rect.x1, u.rect.y1)]):
                lr = fitz.Rect(ln[:4]) + (-1.5, -1.5, 1.5, 1.5)
                if not lr.contains(c):
                    continue
                # 위아래 줄 상자가 살짝 겹치면 낱말 높이 가운데가 가장 가까운 줄, 같으면 작은 줄
                key = abs((lr.y0 + lr.y1) / 2 - c.y) + 1e-5 * abs(lr)
                if best is None or key < best[0]:
                    best = (key, u, k)
        if best is None:
            for u in units:
                box = fitz.Rect(u.rect) + (-1.5, -1.5, 1.5, 1.5)
                if box.contains(c) and (best is None or abs(box) < best[0]):
                    lns = u.lines or [(u.rect.x0, u.rect.y0, u.rect.x1, u.rect.y1)]
                    k = min(range(len(lns)), key=lambda i: abs((lns[i][1] + lns[i][3]) / 2 - c.y))
                    best = (abs(box), u, k)
        if best is not None:
            owned[id(best[1])].append((best[2], w))
    for u in units:
        inside = [w for _, w in owned[id(u)]]
        if not inside:
            u.text = ""  # 인식된 글자 없음 → 번역하지 않고 원본 그대로
            continue
        u._line_texts = {}  # 원문 줄 번호 → 그 줄의 OCR 글 (목차 항목 나누기용)
        u._line_words = {}
        for k in sorted({k for k, _ in owned[id(u)]}):
            u._line_words[k] = sorted((w for kk, w in owned[id(u)] if kk == k), key=lambda w: w.rect[0])
            u._line_texts[k] = _join_ocr_rows(u._line_words[k])
        u.text = clean_text(_join_ocr_rows(inside))
        # OCR 이 읽지 못한 줄 앞 글자(굵은 제목 번호 '2.' 등)는 지우지 않고 원본 글자로 남긴다
        # (줄 전체를 지우면 번호가 사라진다 - 0041 SKF LAGD '2. Installation')
        sz_ = max(u.size or 0.0, 4.0)
        new_lines = []
        for k, ln in enumerate(u.lines or []):
            ws_ = u._line_words.get(k)
            if not ws_:
                new_lines.append(ln)
                continue
            x0_ = min(fitz.Rect(w.rect).x0 for w in ws_)
            # 줄 앞의 짧은 조각만 (번호 자리: 글자 크기 1.2~2.2배). 줄 뒤쪽은 낱말이 이웃 줄로 배정된 경우가 있어 줄이지 않는다
            nx0 = x0_ - 0.8 if 1.2 * sz_ < x0_ - ln[0] <= 2.2 * sz_ else ln[0]
            if nx0 != ln[0] and any(ln[0] - 1 <= (fitz.Rect(w.rect).x0 + fitz.Rect(w.rect).x1) / 2 <= nx0
                                    and ln[1] <= (fitz.Rect(w.rect).y0 + fitz.Rect(w.rect).y1) / 2 <= ln[3]
                                    for w in words):
                nx0 = ln[0]  # 그 자리에 OCR 낱말이 있다(이웃 줄로 배정됨) → 읽은 글자이므로 줄 전체를 지운다
            new_lines.append((nx0,) + tuple(ln[1:]))
        if new_lines and new_lines != list(u.lines):
            u.lines = new_lines
            r_ = fitz.Rect(new_lines[0][:4])
            for ln in new_lines[1:]:
                r_ |= fitz.Rect(ln[:4])
            u.rect = r_
        if not _ocr_text_ok(u.text):
            # 번호·기호뿐인 문구: 원래 글자 모양은 멀쩡하다 → OCR 글('4.7' → '4./')로 바꿔 쓰지 않고 원본 그대로
            # (점선 목차 줄을 'ee 1 0) 0 16' 처럼 엉터리로 읽은 경우도 - 0057 SKF 목차 '1.21 Operation')
            u.scope_keep = "글자깨짐 쪽의 번호·기호 → 원본 글자 그대로"
        u.conf = sum(w.conf for w in inside) / len(inside)
        u.source = "native-ocr"
        if u.conf < 80:
            u.notes.append(f"OCR_LOW_CONF({u.conf:.0f}) 원문 확인")


def _join_ocr_rows(ws: list) -> str:
    """OCR 낱말들을 위→아래 행, 행 안에서 왼쪽→오른쪽으로 이어 붙인다 (줄끝 하이픈 낱말은 붙임)."""
    ws = sorted(ws, key=lambda w: ((w.rect[1] + w.rect[3]) / 2, w.rect[0]))
    rows: list[list] = []
    for w in ws:
        cy = (w.rect[1] + w.rect[3]) / 2
        h = max(1.0, w.rect[3] - w.rect[1])
        if rows:  # 작은 기호('- Page 18 -' 의 줄표, 높이 1pt)도 같은 행 글자 높이로 본다 ('18 - Page -' 로 뒤섞이던 문제)
            h = max(h, max(v.rect[3] - v.rect[1] for v in rows[-1]))
        if rows and abs(cy - (rows[-1][-1].rect[1] + rows[-1][-1].rect[3]) / 2) < 0.5 * h:
            rows[-1].append(w)
        else:
            rows.append([w])
    text = ""
    for ln in rows:
        t = " ".join(w.text for w in sorted(ln, key=lambda w: w.rect[0]))
        if text.endswith("-") and len(text) > 2 and text[-2].isalpha() and t[:1].islower():
            text = text[:-1] + t
        else:
            text = (text + " " + t).strip()
    return text


_TOC_NUM_ONLY_RE = re.compile(r"^(?=.*\d)[\d./,:;|]{1,9}$")  # 장 번호만 ('4.7', OCR 이 잘못 읽은 '4./' 포함)
_TOC_START_RE = re.compile(r"^(?=.*\d)[\d./,:;|]{1,9}(?:\s|$)")
_TOC_PAGE_END_RE = re.compile(r"[A-Za-z)\]][^\w\s]{0,3}(?:(?:\s*[.·…,:])+\s*|\s+)(\d{1,3})$")


def _set_toc_lines(v: Unit, lines: list) -> None:
    """나눈·합친 목차 문구의 줄과 그에 딸린 값(상자, 첫 줄 기준선, 마지막 줄 끝)을 다시 맞춘다."""
    v.lines = list(lines)
    r = fitz.Rect(lines[0][:4])
    for ln in lines[1:]:
        r |= fitz.Rect(ln[:4])
    v.rect = r
    if len(lines[0]) >= 5:
        v.origin_y = lines[0][4]
    v.last_x1 = lines[-1][2]
    v.hang, v.first_w, v.segs, v.obstacles = 0.0, 0.0, [], []


def split_garbled_toc(units: list[Unit], page_rect) -> list[Unit]:
    """글자깨짐 쪽의 목차: 원문 글자로는 항목을 못 가르므로(글자가 엉터리) 여러 목차 항목·번호가 한 문구로
    묶인다('4.7 … 33 4.7.1 … 33 4.7.2 … 33') → 한 상자에 작은 글씨로 몰리고 이웃 문구와 겹친다.
    OCR 로 읽은 줄 글을 보고 항목마다 나눈다: 장 번호로 시작하는 줄, 쪽번호로 끝난 줄 다음, 번호만 있는 줄 다음.
    번호 열과 따로 묶인 둘째 줄('and monitoring of the pump …… 33')은 바로 위 제목 줄 문구에 붙인다.
    점선은 OCR 이 몇 개만 읽거나 빼먹는다 → 목차 항목이면 점선 목차 꼴로 맞춰 렌더링이 점선을 다시 채우게 한다."""
    texts = [t for u in units for t in (getattr(u, "_line_texts", None) or {}).values()]
    # (목차 줄 = 제목 낱말 2개 이상 + 쪽번호. 보호등급 표의 'IP 65' 6행을 목차로 보고 부품표 행 3개를
    #  한 문구로 이어 두 행이 비고 번역문이 4pt 로 몰리던 문제 - 0057 SKF 예비품 쪽 p.421)
    if sum(1 for t in texts if _TOC_PAGE_END_RE.search(t) and len(re.findall(r"[A-Za-z]{3,}", t)) >= 2) < 5:
        return units
    out: list[Unit] = []
    for u in units:
        lt = getattr(u, "_line_texts", None) or {}
        lns = u.lines or []
        if len(lns) < 2 or len(lt) < 2:
            out.append(u)
            continue
        groups: list[list[int]] = []
        for k in range(len(lns)):
            t = lt.get(k, "")
            prev = " ".join(lt.get(i, "") for i in groups[-1]).strip() if groups else ""
            if (not groups or (t and _TOC_START_RE.match(t)) or _TOC_PAGE_END_RE.search(prev)
                    or _TOC_NUM_ONLY_RE.match(prev)):
                groups.append([k])
            else:
                groups[-1].append(k)
        if len(groups) < 2:
            out.append(u)
            continue
        lw = getattr(u, "_line_words", None) or {}
        for g in groups:
            v = copy.copy(u)
            _set_toc_lines(v, [lns[k] for k in g])
            v.notes = list(u.notes)
            v._line_texts = {i: lt[k] for i, k in enumerate(g) if k in lt}
            v._line_words = {i: lw[k] for i, k in enumerate(g) if k in lw}
            v.text = clean_text(" ".join(lt.get(k, "") for k in g).strip())
            if not re.search(r"[A-Za-z]{2,}", v.text):
                v.scope_keep = "글자깨짐 쪽의 번호·기호 → 원본 글자 그대로"
            out.append(v)
    # 장 번호와 제목이 한 줄로 묶인 항목('4.7.1   Visualization …'): 번호는 원본 글자 그대로 두고 제목만 번역
    # (번호까지 번역문에 넣으면 제목 열이 번호 폭만큼 어긋나고 번호를 OCR 글로 바꿔 쓰게 된다)
    nums: list[Unit] = []
    for v in out:
        ws = (getattr(v, "_line_words", None) or {}).get(0) or []
        if len(ws) < 2 or not v.lines or not _TOC_NUM_ONLY_RE.match(ws[0].text):
            continue
        size = max(v.size or 0, 1.0)
        nx1, tx0 = ws[0].rect[2], ws[1].rect[0]
        if tx0 - nx1 < 0.8 * size:
            continue
        l0 = v.lines[0]
        n = copy.copy(v)
        _set_toc_lines(n, [(l0[0], l0[1], nx1 + 0.5, l0[3]) + tuple(l0[4:])])
        n.text = ws[0].text
        n.notes = list(v.notes)
        n._line_texts, n._line_words = {0: ws[0].text}, {0: ws[:1]}
        n.scope_keep = "글자깨짐 쪽의 번호·기호 → 원본 글자 그대로"
        nums.append(n)
        _set_toc_lines(v, [(tx0 - 0.5, l0[1], l0[2], l0[3]) + tuple(l0[4:])] + list(v.lines[1:]))
        v._line_words = dict(v._line_words)
        v._line_words[0] = ws[1:]
        v._line_texts = dict(v._line_texts)
        v._line_texts[0] = _join_ocr_rows(ws[1:])
        v.text = clean_text(" ".join(v._line_texts.get(i, "") for i in range(len(v.lines))).strip())
    out += nums
    # 번호 열과 따로 묶인 이어지는 줄 → 바로 위 제목 줄 문구에 붙인다
    merged = set()
    for v in out:
        if id(v) in merged or not v.text or _TOC_START_RE.match(v.text) or len(v.lines or []) != 1:
            continue
        l0 = fitz.Rect(v.lines[0][:4])
        size = max(v.size or 0, 1.0)
        for w in out:
            if w is v or id(w) in merged or not w.text or not w.lines or _TOC_PAGE_END_RE.search(w.text):
                continue
            lw = fitz.Rect(w.lines[-1][:4])
            if abs(lw.x0 - l0.x0) <= 2 and 0 <= l0.y0 - lw.y1 <= 0.6 * size and abs((w.size or 0) - (v.size or 0)) <= 0.15 * size:
                _set_toc_lines(w, list(w.lines) + list(v.lines))
                w.text = clean_text(w.text + " " + v.text)
                merged.add(id(v))
                break
    out = [v for v in out if id(v) not in merged]
    for v in out:  # 점선 목차 꼴로 맞춤 (넓은 줄의 '제목 … 33' 만)
        m = _TOC_PAGE_END_RE.search(v.text)
        if not m or not v.lines:
            continue
        last = fitz.Rect(v.lines[-1][:4])
        if last.width < 15 * max(v.size or 0, 1.0):
            continue
        head = re.sub(r"(?:\s*[.·…,:])+\s*$", "", v.text[:m.start(1)]).rstrip()
        v.text = head + " " + "." * 8 + " " + m.group(1)
    return out


_OCR_LEADER_TAIL_RE = re.compile(r"(?:\s+\d[\d.]{0,3}(?=[.·…]{2}))?\s*(?:[.·…]\s*){2,}[.·…ceosaun\d\s]*(?:\d+-\d+\s*)?$")  # (점선 앞을 숫자로 읽은 찌꺼기 'rails 2.0...' 포함)  # OCR 이 읽은 점선('.....cccceeeess')


def _is_outline_toc(units: list[Unit]) -> bool:
    ol = [u for u in units if u.source == "ocr-outline"]
    if not ol:
        return False
    lt = [t for u in ol for t in (getattr(u, "_ocr_line_texts", None) or [u.text])]
    dots = sum(1 for t in lt if _OCR_LEADER_TAIL_RE.search(t)) + sum(1 for u in units if u.source == "native" and LEADER_RE.match(u.text or ""))
    title = any(re.fullmatch(r"(?i)\s*(?:table\s+of\s+)?contents\s*", u.text or "") for u in units)
    return dots >= 4 or (title and dots >= 2)


def fill_missing_outline_toc_lines(page, units: list[Unit], ocr) -> list[Unit]:
    """윤곽선 목차에서 Tesseract 가 통째로 건너뛴 줄('Target group ……', 'General information ……' - 긴 점선 줄)을
    도형(글자 모양)의 줄 띠로 찾아 한 줄씩(psm 7) 다시 읽는다. 안 읽으면 그 항목만 영어로 남는다 (FHS 0057 p.3805)."""
    if ocr is None or not getattr(ocr, "available", False) or not _is_outline_toc(units):
        return units
    try:
        import cv2
        import numpy as np
        # (흰 글자 - 검정 상자 속 로고 'ARMATUREN' - 는 빼고 본다: 다시 읽어 로고 위에 번역문이 덮였다)
        shapes = [fitz.Rect(d["rect"]) for d in page.get_drawings() if d.get("fill") is not None
                  and len(d["fill"]) >= 3 and 0.299 * d["fill"][0] + 0.587 * d["fill"][1] + 0.114 * d["fill"][2] < 0.6]
    except Exception:  # noqa: BLE001
        return units
    glyph = [r for r in shapes if 2.0 <= r.height <= 16 and 0.4 <= r.width <= 16 and not (r.width < 1.8 and r.height < 1.8)]
    if len(glyph) < 20:
        return units
    segs = _glyph_line_segments(glyph)
    ol = [u for u in units if u.source == "ocr-outline"]
    if not ol:
        return units
    # 왼쪽 단 쪽번호가 오른쪽 단 항목 앞에 붙어 읽힌 줄('2-2 7.1 Setting instructions'): 쪽번호는 떼어 원래 글자로 둔다
    for u in ol:
        m = re.match(r"\s*\d{1,2}-\d{1,2}\s+(?=\d{1,2}(?:\.\d{1,2})*\s+[A-Za-z])", u.text or "")
        if not m or len(getattr(u, "ocr_lines", None) or [1]) != 1:
            continue
        r = fitz.Rect(u.rect)
        gs = sorted((g for g in glyph if r.intersects(g) and g.y0 >= r.y0 - 2 and g.y1 <= r.y1 + 2), key=lambda g: g.x0)
        for a_, b_ in zip(gs, gs[1:]):
            if b_.x0 - a_.x1 >= 0.45 * max(r.height, 1.0) and b_.x0 > r.x0 + 8:
                u.rect = fitz.Rect(b_.x0 - 0.5, r.y0, r.x1, r.y1)
                u.text = u.text[m.end():]
                u.ocr_lines = [tuple(u.rect)]
                u._ocr_line_texts = [u.text]
                break
    have = [fitz.Rect(lb) for u in units for lb in (getattr(u, "ocr_lines", None) or [tuple(u.rect)])]
    have += [fitz.Rect(u.rect) for u in units if not u.ocr]
    xs = sorted(u.rect.x0 for u in ol)
    col_x = xs[len(xs) // 2]  # 목차 제목 열의 왼쪽 끝
    # 2단 목차(ARI 안전밸브 설명서: 왼쪽 1.0~6.0장, 오른쪽 7.0~11.0장): 오른쪽 단의 줄도 다시 읽는다.
    # 줄 시작 위치가 2줄 이상 모인 x 를 단 시작으로 본다 (한 단만 보면 오른쪽 단 항목이 영어로 남았다)
    cols = [col_x]
    for x in xs:
        if all(abs(x - c) > 60 for c in cols) and sum(1 for y in xs if abs(y - x) <= 20) >= 2:
            cols.append(x)
    out = list(units)
    for sg in segs:
        r = fitz.Rect(sg)
        # 왼쪽 단 쪽번호('2-2')와 오른쪽 단 제목('7.1 Setting instructions')이 한 덩어리로 잡힌 줄:
        # 오른쪽 단 시작 가까이의 넓은 글자 틈에서 자른다 ('2-2 7.1 Setting …' 로 읽혀 쪽번호까지 번역되던 문제)
        for c in cols:
            if r.x0 < c - 12 and r.x1 > c + 20:
                gs = sorted((g for g in glyph if r.contains(g)), key=lambda g: g.x0)
                for a_, b_ in zip(gs, gs[1:]):
                    if b_.x0 - a_.x1 >= 0.5 * r.height and c - 25 <= b_.x0 <= c + 8:
                        r = fitz.Rect(b_.x0 - 0.5, r.y0, r.x1, r.y1)
                        break
        if r.height < 4 or r.width < 3 * r.height or min(abs(r.x0 - c) for c in cols) > 40:
            continue  # 제목 열의 글 덩어리만 (장 번호 '2.4', 점선, 쪽번호 제외)
        if any(min(r.y1, hv.y1) - max(r.y0, hv.y0) >= 0.5 * r.height and min(r.x1, hv.x1) - max(r.x0, hv.x0) > 0.3 * r.width
               for hv in have):
            continue  # 이미 읽은 줄
        clip = r + (-2, -2, 2, 2)
        try:
            rgb = ocr.render(page, clip=clip, dpi=ocr.dpi)
            gray = cv2.cvtColor(np.ascontiguousarray(rgb), cv2.COLOR_RGB2GRAY)
            ws = ocr._ocr_crop(gray, 7)
        except Exception:  # noqa: BLE001
            continue
        t = clean_text(" ".join(w.text for w in ws if w.conf >= 40))
        t = _OCR_LEADER_TAIL_RE.sub("", t).strip()
        if len(re.findall(r"[A-Za-z]{2,}", t)) < 1 or len(re.sub(r"[^A-Za-z]", "", t)) < 3:
            continue
        tpl = min(ol, key=lambda u: abs(u.rect.y0 - r.y0))
        v = copy.copy(tpl)
        if not re.match(r"\d", t) and sum(1 for u in out if u.source == "ocr-outline" and abs(u.rect.x0 - r.x0) <= 3
                                          and re.match(r"\d{1,2}\.?\s", u.text or "")) >= 2:
            # 장 번호('12 Input')를 OCR 이 못 읽음: 같은 열의 다른 줄은 번호로 시작 → 앞 글자 덩어리(번호)는
            # 상자에서 빼 원래 번호를 그대로 둔다 (안 빼면 번호까지 덮여 '입력' 만 남았다 - Phoenix QUINT 목차)
            gs = sorted((g for g in glyph if r.contains(g)), key=lambda g: g.x0)
            if gs:
                gx1, k = gs[0].x1, 1
                while k < len(gs) and gs[k].x0 - gx1 <= 0.45 * r.height:
                    gx1, k = max(gx1, gs[k].x1), k + 1
                if k < len(gs) and gx1 - gs[0].x0 <= 2.5 * r.height:
                    r = fitz.Rect(gs[k].x0 - 0.5, r.y0, r.x1, r.y1)
        v.rect, v.ocr_lines, v._ocr_line_texts = fitz.Rect(r), [tuple(r)], [t]
        v.text = t
        v.origin_y = r.y1 - 0.22 * r.height
        v.uls, v.notes = [], ["OCR_LINE_RETRY 목차 줄 다시 읽음 - 원문 확인"]
        v.scope_keep = ""
        v.bold = False
        out.append(v)
        have.append(fitz.Rect(r))
    extend_outline_toc_leaders(shapes, out)
    return out


def unify_outline_toc_sizes(page, units: list[Unit]) -> None:
    """윤곽선 목차 줄의 글자 크기를 OCR 상자 높이 대신 글자 모양 높이로 정한다. 다시 읽은 줄은 가장 가까운 줄
    (쪽 제목 'Table of contents' 등)의 크기를 그대로 써서, 같은 글꼴인 1~4장은 크게·5~9장은 작게·10장부터 더 작게
    찍혔다 (Phoenix QUINT 목차 - STG 0008-0010 p.5522). 글자(높이 위쪽 1/4)의 높이가 비슷한 줄끼리 같은 크기로 맞춘다."""
    if not _is_outline_toc(units):
        return
    for u in units:
        if u.source == "ocr-outline":
            u._toc_page = True
    try:
        glyph = [fitz.Rect(d["rect"]) for d in page.get_drawings() if d.get("fill") is not None]
    except Exception:  # noqa: BLE001
        return
    glyph = [r for r in glyph if 1.5 <= r.height <= 16 and 0.4 <= r.width <= 16]
    rows = []
    ol = [u for u in units if u.source == "ocr-outline" and not u.scope_keep]
    if not ol:
        return
    def right_of(u):  # 같은 단(가로로 겹치는 줄들)의 오른쪽 끝 - 2단 목차는 단마다 다르다 (ARI 안전밸브 설명서)
        # (쪽 폭 절반 넘는 큰 제목 줄은 단에 넣지 않는다)
        # (점선·쪽번호가 있는 목차 줄로만 잰다 - 표지 제목·제품 그림 이름표는 넣지 않는다)
        return max([v.rect.x1 for v in ol if v.rect.x0 < u.rect.x1 and v.rect.x1 > u.rect.x0
                    and v.rect.width <= 0.55 * page.rect.width
                    and re.search(r"\.{3,}|…|\d+-\d+\s*$", v.text or "")] + [u.rect.x1])
    for u in ol:
        # 장 번호까지 읽은 줄('10 Mounting on DIN rails'): 번호는 원래 글자 그대로 두고 제목만 번역한다
        # (1~9장은 번호가 상자 밖이라 원래 번호가 남는데 10장부터는 번호도 한글 글꼴로 다시 찍혀 줄마다 모양이 달랐다)
        m = re.match(r"(\d{1,2}(?:\.\d{1,2})*)\.?\s+(?=[A-Za-z])", u.text or "")
        if not m or u.rect.x1 < right_of(u) - 25 or len(getattr(u, "ocr_lines", None) or []) != 1:
            continue
        r = fitz.Rect(u.rect)
        gs = sorted((g for g in glyph if r.contains(fitz.Point((g.x0 + g.x1) / 2, (g.y0 + g.y1) / 2))), key=lambda g: g.x0)
        if len(gs) < 3:
            continue
        gx1, k = gs[0].x1, 1
        while k < len(gs) and gs[k].x0 - gx1 <= 0.45 * r.height:
            gx1, k = max(gx1, gs[k].x1), k + 1
        if k >= len(gs) or gx1 - gs[0].x0 > 2.5 * r.height or gs[k].x0 - gx1 < 0.6 * r.height:
            continue
        r.x0 = gs[k].x0 - 0.5
        u.rect, u.ocr_lines = r, [tuple(r)]
        u.text = u.text[m.end():]
        if getattr(u, "_ocr_line_texts", None):
            u._ocr_line_texts = [u.text]
    for u in ol:
        if len(getattr(u, "ocr_lines", None) or []) != 1 or u.rect.x1 < right_of(u) - 25:
            continue  # 점선 끝(쪽 번호 앞)까지 넓힌 목차 항목 줄만 (쪽 제목·머리말·꼬리말 제외)
        gs = [g for g in glyph if u.rect.contains(fitz.Point((g.x0 + g.x1) / 2, (g.y0 + g.y1) / 2))]
        if len(gs) < 4:
            continue
        top = min(g.y0 for g in gs)
        hs = sorted(g.height for g in gs if g.y0 <= top + 0.8)  # 위끝이 맞는 글자(대문자·긴 글자)의 높이
        if len(hs) < 2:
            continue
        rows.append((hs[len(hs) // 2], u))
    if len(rows) < 4:
        return
    rows.sort(key=lambda x: x[0])
    groups: list = []
    for a, u in rows:
        if groups and a <= groups[-1][0][0] * 1.08:
            groups[-1].append((a, u))
        else:
            groups.append([(a, u)])
    # 크기는 무리의 글자 높이(대문자·긴 글자 높이 ≈ 글자 크기의 72%)로 정한다. OCR 상자 높이나 다시 읽은 줄이
    # 물려받은 크기는 줄마다 달라 기준으로 쓸 수 없다
    if max(len(g) for g in groups) < 3:
        return
    sizes = {id(g): round(sorted(a for a, _ in g)[len(g) // 2] / 0.72, 1) for g in groups}
    big = [sizes[id(g)] for g in groups if len(g) >= 3]
    for g in groups:
        size = sizes[id(g)]
        if len(g) < 3:  # 대문자가 적은 짧은 줄('Structure', 'Output')은 높이가 덜 나온다 → 가까운 큰 무리 크기로
            near = min(big, key=lambda x: abs(x - size))
            if abs(near - size) <= 0.2 * near:
                size = near
        for _, u in g:
            u.size = size
    # 쪽번호('2-2', '2-11')가 문구 상자 끝에 걸쳤는데 번역할 글에는 없는 줄: 상자를 쪽번호 앞에서 끊는다.
    # (덮개가 쪽번호를 반쯤 지워 '….2', '….1' 만 남았다 - ARI 안전밸브 설명서 목차)
    for u in ol:
        if len(getattr(u, "ocr_lines", None) or []) != 1 or re.search(r"\d\s*$", (u.text or "").rstrip(" .…")):
            continue
        r = fitz.Rect(u.rect)
        gs = sorted((g for g in glyph if g.height >= 2.5 and r.y0 - 1 <= (g.y0 + g.y1) / 2 <= r.y1 + 1
                     and g.x1 > r.x0 and g.x0 < r.x1 + 1.5), key=lambda g: g.x0)
        if len(gs) < 4:
            continue
        h = max(r.height, 4.0)
        k = len(gs) - 1
        while k > 0 and gs[k].x0 - gs[k - 1].x1 <= 0.6 * h:
            k -= 1
        cl = gs[k:]
        if not (1 <= len(cl) <= 6) or k == 0 or gs[k].x0 - gs[k - 1].x1 < 1.0 * h:
            continue
        if cl[0].x0 < r.x1 - 0.5 and cl[0].x0 > r.x0 + 0.4 * r.width:
            r.x1 = cl[0].x0 - 1.0
            u.rect, u.ocr_lines = r, [tuple(r)]
    # 점선 끝까지 가지 않는 목차 줄(두 줄 항목의 첫 줄 '1.0 General information on operating', 점선을 못 읽은
    # '4.4 Technical data - remarks')도 글자 높이가 같은 무리의 크기로 (한 줄만 크게 찍혔다 - ARI 안전밸브 설명서 목차)
    done = {id(u) for _, u in rows}
    top_y = min(u.rect.y0 for _, u in rows) - 2
    for u in ol:
        if id(u) in done or u.rect.y0 < top_y or len(getattr(u, "ocr_lines", None) or []) != 1:
            continue
        gs = [g for g in glyph if u.rect.contains(fitz.Point((g.x0 + g.x1) / 2, (g.y0 + g.y1) / 2))]
        if len(gs) < 4:
            continue
        top = min(g.y0 for g in gs)
        hs = sorted(g.height for g in gs if g.y0 <= top + 0.8)
        a = hs[len(hs) // 2]
        best = min(groups, key=lambda g: abs(sorted(x for x, _ in g)[len(g) // 2] - a))
        ga = sorted(x for x, _ in best)[len(best) // 2]
        if abs(ga - a) <= 0.08 * ga and len(best) >= 3:
            u.size = sizes[id(best)]


def _glyph_line_segments(glyph: list) -> list:
    """글자 모양 상자들 → 줄마다, 가로 간격이 줄 높이의 1.5배 넘는 곳에서 끊은 글 덩어리 [x0, y0, x1, y1]."""
    boxes = sorted(_cluster_boxes([(r.x0, r.y0, r.x1, r.y1) for r in glyph], 0.0), key=lambda b: (b[1] + b[3]) / 2)
    lines: list = []  # [y0, y1, [boxes]]
    for b in boxes:
        h = b[3] - b[1]
        for ln in lines:
            if min(ln[1], b[3]) - max(ln[0], b[1]) >= 0.5 * min(h, ln[1] - ln[0]):
                ln[0], ln[1] = min(ln[0], b[1]), max(ln[1], b[3])
                ln[2].append(b)
                break
        else:
            lines.append([b[1], b[3], [b]])
    segs: list = []
    for y0, y1, bs in lines:
        bs.sort(key=lambda b: b[0])
        h = y1 - y0
        cur = list(bs[0])
        for b in bs[1:]:
            if b[0] - cur[2] > 1.5 * h:
                segs.append(cur)
                cur = list(b)
            else:
                cur = [min(cur[0], b[0]), min(cur[1], b[1]), max(cur[2], b[2]), max(cur[3], b[3])]
        segs.append(cur)
    return segs


def extend_outline_toc_leaders(shapes: list, units: list[Unit]) -> None:
    """윤곽선 목차 한 줄 문구: 원래 점선(작은 점 도형)이 OCR 줄 상자 밖까지 이어진다 → 상자를 점선 끝까지 넓혀
    원래 점선을 덮고, 번역문 뒤를 점선으로 다시 채운다 (안 넓히면 새 점선 뒤에 원래 점선이 남아 두 겹으로 끊겨 보인다)."""
    dots = [r for r in shapes if r.height < 1.8]  # 점 하나씩, 또는 점선 전체가 한 도형
    if not dots:
        return
    for u in units:
        if u.source != "ocr-outline" or len(getattr(u, "ocr_lines", None) or []) != 1:
            continue
        r = fitz.Rect(u.rect)
        row = [d for d in dots if r.y0 - 0.5 <= (d.y0 + d.y1) / 2 <= r.y1 + 0.5 and d.x1 >= r.x0 + 0.3 * r.width
               and d.x0 >= r.x0]
        if len(row) < 4 and sum(d.width for d in row) < 20:
            continue
        # 점선은 글 끝에서 끊김 없이 이어진 한 줄이어야 한다. 다단(Rittal 다국어 쪽) 옆 단 글자 조각(작은 도형)까지
        # 점선으로 보면 상자가 옆 단까지 넓어지고 '........' 가 붙어 번역문이 옆 단을 덮는다 → 이어진 사슬만 쓴다.
        h = max(r.height, 4.0)
        row.sort(key=lambda d: d.x0)
        chain = [d for d in row if d.x0 <= r.x1 + 2 * h][:1] or []
        if not chain:
            continue
        cx1 = max(d.x1 for d in row if d.x0 <= chain[0].x0 + 0.01)
        for d in row:
            if d.x0 <= chain[0].x0:
                continue
            if d.x0 - cx1 > max(4.0, 0.9 * h):
                break
            chain.append(d)
            cx1 = max(cx1, d.x1)
        if len(chain) < 4 and sum(d.width for d in chain) < 20:
            continue
        if any(v is not u and v.rect.x0 < cx1 and v.rect.x1 > r.x1 + 1
               and min(v.rect.y1, r.y1) - max(v.rect.y0, r.y0) > 0.3 * r.height for v in units):
            continue  # 점선 자리에 다른 글 → 점선 아님
        x1 = cx1 + 0.6
        if x1 <= r.x1:
            continue
        r.x1 = x1
        u.rect = r
        u.ocr_lines = [tuple(r)]
        # (OCR 이 점선 끝을 숫자로 읽은 'installation .........008' 도 점선만 남긴다: 진짜 쪽 번호는 넓힌 상자 밖에
        #  원래 글자로 남는다 - 안 그러면 '008 9' 처럼 가짜 번호가 찍혔다, Phoenix QUINT 목차)
        u.text = (_OCR_LEADER_TAIL_RE.sub("", u.text or "").rstrip() + " " + "." * 8)


def merge_dup_outline_units(units: list[Unit]) -> list[Unit]:
    """윤곽선 글자 영역 두 곳을 OCR 할 때 위아래로 넓힌 범위가 겹쳐, 두 영역 사이의 줄을 양쪽에서 한 번씩 읽는다
    ('DB, DR are for screw-in mounting …' + 'are direct operated check valves w-in mounting …') → 같은 줄이 두 문구에
    들어가 번역문이 겹쳐 찍혔다 (atos C400 표지 오른쪽 위 문단 - STG 0008-0010 p.1107).
    같은 줄을 함께 가진 문구는 줄마다 조각을 모아 한 문구로 합친다 (겹친 조각은 넓은 쪽, 이어지는 조각은 이어 붙임)."""
    ol = [u for u in units if u.source == "ocr-outline" and not u.scope_keep
          and len(getattr(u, "ocr_lines", None) or []) == len(getattr(u, "_ocr_line_texts", None) or []) > 0]
    if len(ol) < 2:
        return units

    def same_row(a, b) -> bool:
        return min(a.y1, b.y1) - max(a.y0, b.y0) >= 0.6 * min(a.height, b.height)

    def dup(a, b) -> bool:
        # (줄 높이가 크게 다른 두 줄은 같은 줄이 아니다: 큰 제목 줄 상자가 아래 작은 부제 'Technical data' 위쪽까지
        #  내려와 겹쳐, 부제가 제목에 합쳐져 사라졌다 - ARI 12/21 데이터시트 머리말)
        return (same_row(a, b) and min(a.x1, b.x1) - max(a.x0, b.x0) >= 0.5 * min(a.width, b.width)
                and max(a.height, b.height) <= 1.8 * min(a.height, b.height))

    gone: set = set()
    for i, a in enumerate(ol):
        if id(a) in gone:
            continue
        for b in ol[i + 1:]:
            if id(b) in gone or not a.rect.intersects(b.rect):
                continue
            la, lb = [fitz.Rect(x) for x in a.ocr_lines], [fitz.Rect(x) for x in b.ocr_lines]
            if not any(dup(x, y) for x in la for y in lb):
                continue
            pieces = list(zip(la, a._ocr_line_texts)) + list(zip(lb, b._ocr_line_texts))
            rows: list = []
            for r, t in sorted(pieces, key=lambda p: (p[0].y0, p[0].x0)):
                row = next((rw for rw in rows if same_row(rw[0][0], r)), None)
                if row is None:
                    rows.append([(r, t)])
                else:
                    row.append((r, t))
            boxes, texts = [], []
            for rw in sorted(rows, key=lambda rw: min(p[0].y0 for p in rw)):
                rw.sort(key=lambda p: p[0].x0)
                cur_r, cur_t = fitz.Rect(rw[0][0]), rw[0][1]
                for r, t in rw[1:]:
                    if dup(cur_r, r):
                        if r.width > cur_r.width:
                            cur_t = t
                        cur_r |= r
                        continue
                    wa, wb = cur_t.split(), t.split()
                    if r.x0 < cur_r.x1 and wa and wb and wa[-1].lower() == wb[0].lower():
                        wb = wb[1:]  # 두 조각이 겹쳐 같은 낱말을 둘 다 읽음 ('DB, DR are' + 'are direct …')
                    cur_t = " ".join(wa + wb)
                    cur_r |= r
                boxes.append(cur_r)
                texts.append(cur_t)
            joined = ""
            for t in texts:
                t = t.strip()
                if joined.endswith("-") and re.match(r"[a-z]", t) and re.search(r"[a-z]-$", joined):
                    joined = joined[:-1] + t
                else:
                    joined = (joined + " " + t).strip()
            keep = a if abs(a.rect) >= abs(b.rect) else b
            other = b if keep is a else a
            keep.rect = fitz.Rect(a.rect) | b.rect
            keep.ocr_lines = [tuple(r) for r in boxes]
            keep._ocr_line_texts = texts
            keep.text = clean_text(joined)
            keep.origin_y = boxes[0].y1 - 0.22 * boxes[0].height
            keep.size = max(a.size, b.size)
            keep.bold = a.bold and b.bold
            gone.add(id(other))
            if keep is b:
                break  # a 는 b 에 합쳐졌다
    return [u for u in units if id(u) not in gone]


def split_outline_paragraph_breaks(units: list[Unit], page=None) -> list[Unit]:
    """한 OCR 덩어리에 든 따로 떨어진 줄('Flow up to 95 l/min.' / 'Max pressure: 350 bar')을 나눈다.
    한 문구로 두면 번역문이 한 줄로 이어져 둘째 줄 자리가 비고 줄 구성이 원본과 달라진다 (atos C400 - STG 0008-0010).
    앞 줄이 문장 끝(. : ; ! ?)으로 끝나고, 단 폭보다 짧고(80% 미만), 다음 줄이 대문자·숫자로 시작할 때만."""
    out: list[Unit] = []
    dashes: list = []  # 줄 앞 글머리 '-' 도형 (가는 가로 조각)
    if page is not None and any(u.source == "ocr-outline" and len(getattr(u, "ocr_lines", None) or []) >= 2 for u in units):
        try:
            dashes = [fitz.Rect(d["rect"]) for d in page.get_drawings() if d.get("fill") is not None
                      and d.get("rect") is not None and 1.5 <= d["rect"].width <= 7 and d["rect"].height <= 1.8
                      and d["rect"].width >= 1.8 * max(d["rect"].height, 0.3)]
        except Exception:  # noqa: BLE001
            dashes = []
    for u in units:
        lines = list(getattr(u, "ocr_lines", None) or [])
        texts = list(getattr(u, "_ocr_line_texts", None) or [])
        if u.source != "ocr-outline" or u.scope_keep or len(lines) < 2 or len(texts) != len(lines):
            out.append(u)
            continue
        boxes = [fitz.Rect(b) for b in lines]
        wmax = max(b.width for b in boxes)
        # 단 폭: 같은 단(가로로 겹치는) 이웃 윤곽선 문구 줄 중 가장 넓은 줄 (두 줄 모두 짧은 덩어리도 나누려고)
        col = [fitz.Rect(x).width for o in units if o is not u and o.source == "ocr-outline" and o.page == u.page
               and abs(o.rect.y0 - u.rect.y0) < 200 and min(o.rect.x1, u.rect.x1) - max(o.rect.x0, u.rect.x0) > 0.5 * u.rect.width
               for x in (getattr(o, "ocr_lines", None) or [])]
        wmax = max([wmax] + col)
        cuts = [k for k in range(1, len(boxes))
                if re.search(r"[.:;!?]\s*$", texts[k - 1].strip()) and boxes[k - 1].width < 0.8 * wmax
                and re.match(r"[A-Z0-9]", texts[k].strip()) and boxes[k].y0 >= boxes[k - 1].y1 - 1]
        # 줄 앞에 글머리 '-' 가 있는 줄 = 새 항목 (주의 상자의 '- Residues … leakage.' / '- Touching the valve …' 가
        # 한 문구로 번역돼 글머리가 둘째 줄 옆에 홀로 남았다 - ARI 안전밸브 설명서 6.0)
        sz = max(u.size or 10.0, 4.0)
        for k in range(1, len(boxes)):
            b = boxes[k]
            if k not in cuts and re.match(r"[A-Za-z0-9(\"“]", texts[k].strip()) and any(
                    b.x0 - 3.0 * sz <= d.x1 <= b.x0 - 0.3 and b.y0 + 0.15 * b.height <= (d.y0 + d.y1) / 2 <= b.y1 - 0.1 * b.height
                    for d in dashes):
                cuts.append(k)
        # 표 행: 줄마다 옆 칸에 그 줄과 같은 높이의 한 줄 문구가 따로 있으면 줄마다 다른 행이다 (재질 칸의
        # 'X20Cr13+QT, 1.4021+QT / EPDM' / '… / FPM Viton (FKM)' 이 한 문단으로 번역돼 행이 어긋났다 - ARI 42쪽
        # Soft sealing disc 표: 재질 열에는 행 괘선이 없고 옆 'P min.'·온도 열은 행마다 따로 읽힌다)
        singles = [fitz.Rect(o.rect) for o in units if o is not u and o.source == "ocr-outline" and o.text
                   and len(getattr(o, "ocr_lines", None) or [1]) <= 1]

        def row_mate(b):
            cy = (b.y0 + b.y1) / 2
            return [o for o in singles if (o.x1 <= b.x0 - 2 or o.x0 >= b.x1 + 2)
                    and abs((o.y0 + o.y1) / 2 - cy) <= 0.3 * b.height and abs(o.height - b.height) <= 0.5 * b.height]

        if len(boxes) >= 2 and all(row_mate(b) for b in boxes):
            for k in range(1, len(boxes)):
                if k not in cuts and not texts[k - 1].rstrip().endswith("-"):
                    cuts.append(k)
        cuts.sort()
        if not cuts:
            out.append(u)
            continue
        for a, b in zip([0] + cuts, cuts + [len(boxes)]):
            v = copy.copy(u)
            bs, ts = boxes[a:b], texts[a:b]
            r = fitz.Rect(bs[0])
            for x in bs[1:]:
                r |= x
            joined = ""
            for t in ts:
                t = t.strip()
                if re.search(r"[a-z]-$", joined) and re.match(r"[a-z]", t):
                    joined = joined[:-1] + t
                else:
                    joined = (joined + " " + t).strip()
            v.rect, v.ocr_lines, v._ocr_line_texts = r, [tuple(x) for x in bs], ts
            v.text = clean_text(joined)
            v.origin_y = bs[0].y1 - 0.22 * bs[0].height
            v.uls = [ul for ul in (u.uls or []) if fitz.Rect(ul["rect"]).intersects(r)]
            v.notes = list(u.notes or [])
            out.append(v)
    return out


def split_outline_toc(units: list[Unit]) -> list[Unit]:
    """윤곽선(벡터) 글자로 그린 목차: OCR 이 여러 목차 항목 줄을 한 덩어리로 읽는다
    ('Structure of the safety notes..... Decimal separator in numerical values.. Recycling, …') → 한 상자에 몰려
    항목이 뒤섞이고 줄이 어긋난다 (FHS 0057 p.3805 SEW X..e 감속기 매뉴얼 목차). 목차 쪽이면 OCR 줄마다 나눈다.
    OCR 이 읽은 점선 꼬리는 점선 목차 꼴('제목 ........')로 맞춰 렌더링이 점선을 원래 끝까지 다시 채우게 한다."""
    if not _is_outline_toc(units):
        return units
    hs = sorted(fitz.Rect(b).height for u in units if u.source == "ocr-outline" for b in (getattr(u, "ocr_lines", None) or []))
    med_h = hs[len(hs) // 2] if hs else 0.0
    # 목차가 시작하는 높이: 그 위의 큰 글(표지 제목 'Operating and installation instructions')은 목차 줄이 아니다
    # → 키가 크다고 '두 행을 한 줄로 읽은 줄'로 버리지 않는다 (ARI 안전밸브 설명서 표지 제목이 통째로 빠졌다)
    toc_ys = [u.rect.y0 for u in units if u.source == "ocr-outline" and (
        _OCR_LEADER_TAIL_RE.search(u.text or "") or re.fullmatch(r"(?i)\s*(?:table\s+of\s+)?contents\s*", u.text or ""))]
    toc_top = min(toc_ys) if toc_ys else -1.0
    out: list[Unit] = []
    for u in units:
        lines = list(getattr(u, "ocr_lines", None) or [])
        texts = list(getattr(u, "_ocr_line_texts", None) or [])
        if u.source == "ocr-outline" and u.rect.y1 <= toc_top:
            hs_ = [fitz.Rect(b).height for b in lines]
            if len(lines) >= 2 and len(texts) == len(lines) and max(hs_) > 1.1 * min(hs_):
                # 크기가 다른 제목 두 줄('Operating and installation instructions' 18pt / 'Safety valves SAFE' 굵은 14pt)
                # → 줄마다 따로 (한 상자로 두면 두 줄이 같은 크기로 그려진다)
                for box, t in zip(lines, texts):
                    t = clean_text(t)
                    if not re.search(r"[A-Za-z]{2,}", t):
                        continue
                    v = copy.copy(u)
                    r = fitz.Rect(box)
                    v.rect, v.ocr_lines, v._ocr_line_texts = r, [tuple(box)], [t]
                    v.origin_y = r.y1 - 0.22 * r.height
                    v.uls, v.notes = [], list(u.notes)
                    v.text = t
                    v.size = round(r.height / 1.2, 1)  # (줄 상자 높이 ≈ 글자 크기의 1.2배)
                    out.append(v)
                continue
            out.append(u)
            continue
        if u.source == "ocr-outline" and med_h and (lines and all(fitz.Rect(b).height > 1.6 * med_h for b in lines)
                                                   or not lines and u.rect.height > 1.6 * med_h):
            continue  # 두 행을 한 줄로 읽음('Input and output shafts Sealing system') → 행마다 다시 읽게 버린다
        if u.source != "ocr-outline" or len(lines) < 2 or len(texts) != len(lines):
            out.append(u)
            continue
        for box, t in zip(lines, texts):
            if med_h and fitz.Rect(box).height > 1.6 * med_h:
                continue  # 두 행을 한 줄로 읽은 줄 → 아래에서 행마다 다시 읽는다
            t = clean_text(t)
            if not re.search(r"[A-Za-z]{2,}", t):
                continue
            v = copy.copy(u)
            r = fitz.Rect(box)
            v.rect, v.ocr_lines, v._ocr_line_texts = r, [tuple(box)], [t]
            v.origin_y = r.y1 - 0.22 * r.height
            v.uls, v.notes = [], list(u.notes)
            if _OCR_LEADER_TAIL_RE.search(t):
                t = _OCR_LEADER_TAIL_RE.sub("", t).rstrip() + " " + "." * 8
            v.text = t
            out.append(v)
    return out


# 논리 게이트 블록 글자 (기능 로직도 그림 판단)
LOGIC_GATE_RE = re.compile(r"(?:AND|OR|NOT|XOR|NAND|NOR|Max|Min|&|[≥>] ?1|=1)")
# 프로그램 창 메뉴 줄 낱말 (화면 캡처 그림 판단)
SCREEN_MENU_WORDS = {"File", "Edit", "View", "Insert", "Tools", "Window", "Help", "Action", "Options", "Format"}
# 문장에만 나오는 낱말: 트리/목록 화면의 항목 이름('Device settings', '21 Distance prot. 1')에는 거의 없다
_SENTENCE_WORDS = {"the", "is", "are", "was", "when", "if", "to", "will", "be", "a", "an", "in", "with", "by",
                   "this", "that", "must", "can", "should", "which", "you", "not", "do", "does"}


# Siemens(SIPROTEC) 설명서는 그림마다 바로 아래에 그림 번호를 적는다: '[lo_hotspt, 3, en_US]', '[sclsinta-190214-01, 1, en_US]'.
# 앞 두 글자가 그림 종류: lo = 기능 로직도, sc = 프로그램 화면 캡처, dw = 도면·결선도, fo = 수식, ti·tv = 특성 곡선
FIG_ID_TAG_RE = re.compile(r"\s*\[([a-z]{2})[^,\]\n]{0,60}, \d+, [a-z]{2}_[A-Z]{2}\]\s*")  # ('[lo_start condition and dir. determ, 1, en_US]')
# → 그림 속 작은 라벨만 번역하면 칸 이름이 잘리고('Measuring point V 3-ph 1' → '측정점'), 지운 자리가 회색으로 덧칠돼
#   지저분하다 (사용자 요청: 번역하면 깔끔하지 않은 화면·그림은 번역 제외) → 종류 상관없이 그림 원본 그대로
FIG_TAG_KEEP = {"lo": "기능 로직도", "sc": "프로그램 화면 캡처", "dw": "블록도·결선도", "fo": "수식",
                "ti": "특성 곡선", "tv": "특성 곡선", "cd": "결선도"}  # (그 밖의 종류도 '도식'으로 원본 유지)


def figure_id_tag(page, r) -> str:
    """그림 영역 r 바로 아래(아래 끝 -5 ~ +20pt)에 적힌 Siemens 그림 번호의 종류 글자 ('lo'·'sc'·'dw'…), 없으면 ''"""
    try:
        d = page.get_text("dict", clip=fitz.Rect(r.x0 - 20, r.y1 - 5, r.x1 + 5, r.y1 + 22))
    except Exception:  # noqa: BLE001
        return ""
    for b in d.get("blocks", []):
        for ln in b.get("lines", []):
            m = FIG_ID_TAG_RE.fullmatch("".join(sp["text"] for sp in ln.get("spans", [])))
            if m:
                return m.group(1)
    return ""


def ocr_non_english(text: str) -> bool:
    """그림 OCR 줄이 영어가 아닌가: 3글자 이상 낱말 2개 이상 중 영어 사전 낱말이 3분의 1 미만
    ('Olriicklauf vorn Olnebelabscheider', 'Oleinfiillstutzen zur Erstbefullung vor der Inbetriebnahme')"""
    ws = re.findall(r"[A-Za-zÄÖÜäöüß]{3,}", text or "")
    if len(ws) < 2:
        return False
    try:
        from engines.lang_engine import _load
        d = _load()
    except Exception:  # noqa: BLE001
        d = None
    if not d:
        return False
    en = d["words"]["en"]
    others = [v for k, v in d["words"].items() if k != "en"]

    def is_en(w):  # 영어 빈도가 높고, 다른 나라 말에서 더 흔한 낱말('der', 'zur')은 아닌 것
        f = en.get(w.lower(), 0)
        return f >= 30 and f >= max((o.get(w.lower(), 0) for o in others), default=0)
    n_en = sum(1 for w in ws if is_en(w))
    return n_en < len(ws) / 3.0


# 설비 Tag (KKS: 'MAD10CT010', 'MKA10CE069', '3MAV21AP110') / 운전 화면 단추·메뉴 낱말
KKS_TAG_RE = re.compile(r"\b\d?[A-Z]{3}\d{2}[A-Z]{2}\d{3}\b")
DCS_SCREEN_WORDS = {"ALARM", "ACK", "TREND", "TRENDS", "OVERVIEW", "PROTECTION", "MEASURING", "DIAGNOSTIC",
                    "SELECTION", "FAULT", "TRIP", "RESET", "ACKNOWLEDGE", "FAILURE", "STATUS"}


def dcs_screen_figure(blocks) -> bool:
    """운전 화면(DCS/HMI·WinCC) 캡처 그림인지: 설비 Tag(KKS) 3개 이상, 또는 대문자 라벨 위주에 운전 화면 낱말 3가지 이상"""
    txt = " ".join(b.text for b in blocks or [] if b.text)
    if len(KKS_TAG_RE.findall(txt)) >= 3:
        return True
    # 밑줄 신호 Tag('EG045_YB01', OCR 로 'EGO45_YB01')가 여럿인 화면 시안 (STG 0008-0010 9841쪽 Unitrol 'Operation station
    # screen proposal': 상태 표시 칸 'Channel Alarm' 등만 번역돼 3.8pt 로 칸을 넘었다 - 운전 화면은 원문, 사용자 지시)
    if len(re.findall(r"\b[A-Z]{1,4}[0-9O]{2,4}[_.]\s?[A-Za-z0-9@]{1,6}\b", txt)) >= 5:
        return True
    ws = re.findall(r"[A-Za-z]{3,}", txt)
    caps = sum(1 for w in ws if w.isupper())
    return len(ws) >= 8 and caps >= 0.6 * len(ws) and len(set(w for w in ws if w.isupper()) & DCS_SCREEN_WORDS) >= 3


def tree_view_figure(blocks) -> bool:
    """프로그램 트리/목록 창 화면 캡처 그림 (DIGSI 5 'Project tree', 'Global libraries' - STG 0008-0010 6414·6716·6719쪽):
    짧은 항목 이름이 들여쓰기만 다르게 한 줄에 하나씩 고른 간격으로 늘어서 있다.
    OCR 이 이웃 항목 몇 개를 한 덩어리로 묶어 번역문이 다른 항목 위에 겹치고, 못 읽은 항목은 영어로 남아
    화면이 지저분해진다 → 그림 원본 그대로.
    (대화상자 'Security Options' 처럼 문장형 항목, 위치 번호 범례('1 Valve body'), 라벨이 옆으로 흩어진 도식은 해당 없음)"""
    lines = []
    for b in blocks:
        ls = [tuple(l[:5]) for l in (getattr(b, "lines", None) or []) if len(l) >= 5 and str(l[4]).strip()]
        lines += ls or [(*b.rect, b.text)]
    n = len(lines)
    if n < 12:
        return False
    nwords = [len(re.findall(r"[A-Za-z]{2,}", l[4])) for l in lines]
    if sum(1 for w in nwords if w == 0) > 0.3 * n or sum(1 for w in nwords if w <= 4) < 0.85 * n:
        return False
    fw = sum(1 for l in lines for w in re.findall(r"[A-Za-z]+", l[4])
             if w.lower() in _SENTENCE_WORDS and w != "A")  # ('Overfreq.-A 1' 의 상 기호 A 는 관사가 아님)
    if fw > max(1, 0.05 * n):
        return False
    if sum(1 for l in lines if re.match(r"\s*\(?\d{1,3}[.)]?\s+[A-Za-z]", l[4])) >= 0.4 * n:
        return False  # 위치 번호 범례
    if sum(1 for l in lines if l[4].rstrip().endswith(":")) > 1:
        return False  # 양식·대화상자 칸 이름
    if sum(1 for l in lines if re.match(r"\s*[a-z]", l[4])) >= 0.3 * n:
        return False  # 소문자로 시작하는 줄이 많음 = 설명 상자의 이어진 문구 (Franke 그림 'oil drain from' / 'oil mist separator')
    side = 0  # 같은 높이에 옆으로 나란한 다른 라벨이 있는 줄 (도식·블록도)
    for i, a in enumerate(lines):
        for j, c in enumerate(lines):
            if j != i and (c[0] > a[2] or a[0] > c[2]) and \
                    min(a[3], c[3]) - max(a[1], c[1]) > 0.5 * min(a[3] - a[1], c[3] - c[1]):
                side += 1
                break
    if side > 0.15 * n:
        return False
    ys = sorted((l[1] + l[3]) / 2 for l in lines)
    gaps = [q - p for p, q in zip(ys, ys[1:]) if q - p > 1]
    if len(gaps) < 10:
        return False
    med = sorted(gaps)[len(gaps) // 2]
    return sum(1 for g in gaps if g < 2.6 * med) >= 0.8 * len(gaps)


def _screen_low_prose(units) -> bool:
    """글이 버튼·메뉴·Tag 같은 짧은 라벨뿐인지 (소문자 낱말 5개 이상인 문장이 20% 이하)."""
    us = [u for u in units if u.text and u.text.strip()]
    sent = sum(1 for u in us if len(re.findall(r"\b[a-z]{2,}\b", u.text)) >= 5)
    return sent <= 0.2 * len(us)


def _screen_image_sig(page):
    """쪽을 덮는 그림 배치(위치) 서명 — 같은 화면 캡처 묶음은 그림 자리가 똑같다. 그림이 쪽의 60% 미만이면 None."""
    try:
        if len(page.get_text().strip()) > 30:  # 글자층에 본문이 있는 쪽은 화면 캡처 쪽이 아니다 ('EXAMPLE' 도장 정도만 허용)
            return None
        infos = [i for i in page.get_image_info() if abs(fitz.Rect(i["bbox"]) & page.rect) > 0]
    except Exception:  # noqa: BLE001
        return None
    cov = sum(abs(fitz.Rect(i["bbox"]) & page.rect) for i in infos)
    if not infos or cov < 0.6 * abs(page.rect):
        return None
    return tuple(sorted(tuple(round(v / 4) for v in i["bbox"]) for i in infos))


def scanned_screen_page(page, units) -> bool:
    """스캔(그림) 쪽 전체가 운전 화면(DCS/HMI·WinCC 화면 캡처)인지.

    STG 0008-0010 원본 115~133쪽: 증기터빈 운전 화면을 통째로 캡처한 쪽. OCR 로 읽은 버튼·메뉴·Tag 이름
    ('MEASURING', 'PROTECTION', 'ACK ALARM on ALL OS')을 번역해 얹으면 화면이 지저분해져 원문 그대로 둔다.
    - 쪽의 60% 이상이 그림이고 글자층 글은 거의 없다 (화면 위 'EXAMPLE' 도장 정도)
    - 화면 캡처는 창 바탕이 회색이다: 회색(무채색, 밝기 120~225) 45% 이상, 흰 바탕 40% 이하
      (일반 스캔 문서·데이터시트는 흰 바탕 70% 이상)
    - 회색 표지(무늬 없는 회색 바탕)와 달리 창·표·글자 경계가 많다 (밝기가 크게 바뀌는 점 1.5% 이상)
    - 글은 짧은 라벨뿐이다 (문장 20% 이하)
    """
    if _screen_image_sig(page) is None or not _screen_low_prose(units):
        return False
    try:
        import numpy as np
        pix = page.get_pixmap(dpi=30, colorspace=fitz.csRGB, alpha=False)
        arr = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3).astype(np.int16)
    except Exception:  # noqa: BLE001
        return False
    lo, hi = arr.min(2), arr.max(2)
    white = float((lo > 225).mean())
    grey = float(((lo > 120) & (hi <= 225) & (hi - lo < 25)).mean())
    lum = arr.mean(2)
    edge = (float((np.abs(np.diff(lum, axis=1)) > 40).mean()) + float((np.abs(np.diff(lum, axis=0)) > 40).mean())) / 2
    return grey >= 0.45 and white <= 0.40 and edge >= 0.015


def mark_screen_pages(pages, per_page, scopes, doc, exclude=()) -> set:
    """운전 화면 캡처 쪽을 통째 원문 유지로. 같은 묶음(앞뒤 3쪽 안, 그림 자리가 똑같은 쪽)의
    흰 바탕 알람 목록·추세 화면도 같이 (STG 0008-0010 127쪽 Alarm list)."""
    why = "운전 화면(DCS/HMI 캡처) → 원문 유지"
    found = {}
    for pno in pages:
        if pno not in exclude and scanned_screen_page(doc[pno], per_page.get(pno, [])):
            found[pno] = _screen_image_sig(doc[pno])
    for pno in pages:
        if pno in found or pno in exclude:
            continue
        sig = None
        if any(abs(pno - q) <= 3 for q in found):
            sig = _screen_image_sig(doc[pno])
        # (묶음 앞 제목 쪽 'STEAM TURBINE OPERATION STATION' 은 그림 자리가 같아도 글이 몇 줄뿐이라 번역 → 라벨 10개 이상)
        if sig is not None and any(abs(pno - q) <= 3 and found[q] == sig for q in found) \
                and sum(1 for u in per_page.get(pno, []) if u.text and u.text.strip()) >= 10 \
                and _screen_low_prose(per_page.get(pno, [])):
            found[pno] = sig
    for pno in found:
        scopes[pno] = (False, why)
    return set(found)


def mark_ocr_logos(units: list[Unit], page_rect) -> None:
    """스캔 쪽의 회사 로고 글자와 로고 바로 옆 슬로건은 원문 유지.
    로고: 쪽 위 18% 또는 아래 12% 안, 1~2낱말, 그 쪽 OCR 글자 크기 중앙값의 2배 이상인 블록이
    서로 상자가 겹치게 쌓여 있다 (예: 'Minebea' 와 'intec' 이 한 덩어리 로고) → 번역하면 서로 겹치고 로고가 망가진다.
    큰 쪽 제목('Standard specifications')은 홀로 있으므로 해당하지 않는다."""
    ocr = [u for u in units if u.source in ("ocr-page", "ocr-outline", "ocr-image") and u.size]
    if len(ocr) < 3:
        return
    sizes = sorted(u.size for u in ocr)
    med = sizes[len(sizes) // 2]
    H = page_rect.height
    cand = []
    for u in ocr:
        words = re.findall(r"[A-Za-z]{2,}", u.text)
        edge = u.rect.y1 <= page_rect.y0 + 0.18 * H or u.rect.y0 >= page_rect.y1 - 0.12 * H
        if edge and 1 <= len(words) <= 2 and u.size >= 2.0 * med and len(u.text) <= 24:
            cand.append(u)
    logos = [u for u in cand if any(v is not u and (u.rect & v.rect).height > 0.1 * min(u.size, v.size)
                                    and (u.rect & v.rect).width > 0 for v in cand)]
    # 머리말·바닥글 자리의 대문자 한 낱말 회사 이름('SKF', 'ABB'): 번역할 말이 없고, 다시 쓰면 로고 모양이
    # 보통 글씨로 바뀐다 (0041 SKF 분배기 기술자료 바닥글)
    for u in ocr:
        t = u.text.strip()
        edge = u.rect.y1 <= page_rect.y0 + 0.12 * H or u.rect.y0 >= page_rect.y1 - 0.12 * H
        # (표 칸 속 대문자 머리글 'NPS' 는 로고가 아니다 - ARI 용량표 머리 행이 쪽 위 12% 안에 있어 로고로 잡히고,
        #  옆 칸 'Set pressure' 까지 '로고 옆 슬로건' 으로 원문 유지되던 문제)
        if (edge and u not in logos and re.fullmatch(r"[A-Z]{2,6}", t) and u.cell is None
                and t not in ("NOTE", "NOTES", "INDEX", "PAGE", "DATE", "REV", "ISSUE", "TITLE", "SHEET", "PART")):
            logos.append(u)
    for u in logos:
        u.scope_keep = "로고 글자(스캔) → 원문 유지"
    for u in ocr:  # 로고에 붙은 짧은 슬로건 ('The true measure')
        if u in logos or u.scope_keep or u.cell is not None:
            continue
        for lg in logos:
            near = lg.rect + (-0.5 * lg.size, -0.5 * lg.size, 0.5 * lg.size, 0.5 * lg.size)
            if near.intersects(u.rect) and len(re.findall(r"[A-Za-z]{2,}", u.text)) <= 4:
                u.scope_keep = "로고 옆 슬로건(스캔) → 원문 유지"
                break


_SIGNAL_WORD_RE = re.compile(
    r"(?:\S{1,2}\s+)?(?:DANGER|WARNING|CAUTION|NOTICE|ATTENTION|NOTE|IMPORTANT|"
    r"GEFAHR|WARNUNG|VORSICHT|ACHTUNG|HINWEIS|ATTENZIONE|AVVERTENZA|PERICOLO|AVERTISSEMENT)!?")


# 모델명: 'SAFE-P'·'SAFE-TCP/TCS', 형식 번호가 붙은 'SAFE 900'·'SAFE-TC 940' (ARI 42쪽 그림 밑 이름표)
# (규격·호칭 'DIN 3852'·'ISO 9001'·'DN 100'·'VG 100' 은 모델명이 아니다 - 표 칸에서 번역문 크기로 다시 쓰는 대상)
_MODEL_LABEL_RE = re.compile(r"[A-Z]{2,}(?:[-/][A-Z0-9]{1,6})+(?:\s\d{3,4})?|"
                             r"(?!(?:DIN|ISO|EN|DN|PN|NPS|VG|ISO VG|ASME|API|ANSI|ASTM|IEC|BS|JIS|SAE|UNI|NACE|AISI|SS|IP|NEMA|UL|CSA|GB|KS|AD|TRD|SN|NR|NO)\s)"
                             r"[A-Z]{2,}\s\d{3,4}")


# 데이터시트 머리 제목 = 제품 모델명 + 형식 번호 ('ARI-SAFE-SN ANSI (Semi-Nozzle-TUV) 901 / 902 / 911 / 912',
# 'ARI-SAFE-TCP 961 / 962 / 963'): 쪽마다 번역기가 원문으로 두거나 '(세미 노즐-TUV)' 로 옮겨 같은 제목이 섞였다 → 모두 원문
_MODEL_TITLE_RE = re.compile(r"(?!(?:DIN|ISO|EN|DN|PN|NPS|ASME|API|ANSI|ASTM|IEC|BS|JIS|SAE|UNI|NACE|AISI|TRD|AD)\b)"
                             r"[A-Z]{2,}(?:-[A-Z0-9]{1,6})+(?:\s+[A-Z]{2,6})?(?:\s*\([A-Za-zÄÖÜäöü\- ]{2,30}\))?"
                             r"(?:\s*/?\s*\d{3,4})+")


# 상표(사전에 없는 낱말) + 모델 번호만 있는 문구('SITRANS P320', 'SITRANS P320/P420'; 'PUMP P101' 은 번역): 상표를 번역하면 제품명이 바뀌고
# 좁은 그림 칸에서 4pt 로 줄어 넘쳤다 (STG 0008-0010 2686쪽 Siemens 압력 전송기)
_BRAND_MODEL_RE = re.compile(r"(?!(?:DIN|ISO|EN|DN|PN|NPS|ASME|API|ANSI|ASTM|IEC|BS|JIS|SAE|UNI|NACE|AISI|TRD|AD|IP|NEMA|"
                             r"PAGE|TABLE|FIG|FIGURE|NOTE|SECTION|ITEM|TYPE|SIZE|CLASS|SHEET|REV|STEP|PART|POS|ZONE|"
                             r"SERIES|MODEL|VERSION|CHAPTER|APPENDIX|ANNEX|FORM|GROUP|LEVEL|PHASE|UNIT)\b)"
                             r"[A-Z]{3,}(?:\s[A-Z]{3,})?\s[A-Z]{1,3}\d{2,4}[A-Z]?(?:\s?/\s?[A-Z]{0,3}\d{2,4}[A-Z]?)*")


# 그림 속 장치·신호 표기: 입출력 수('8 AI', '12 DI', '3 DO'), 장치 이름+번호('CCM 1', 'CIO 3', 'CCI 2 - 7'),
# 밑줄 식별자('OM4_V1V2', 'OM6_V1/V2'). 번역하면 구성도 상자 안에서 4pt 로 줄고 겹쳤다 (STG 0008-0010 6154쪽 ABB 여자기 구성도)
_IO_COUNT_RE = re.compile(r"\d{1,3}\s?(?:AI|AO|DI|DO|GI|GO|PI|PO|RTD|TC)s?")
_DEV_NO_RE = re.compile(r"[A-Z]{2,5}\s?\d{1,3}(?:\s?[-–]\s?\d{1,3})?")
_UNDERSCORE_ID_RE = re.compile(r"[A-Z]{1,6}\d*_[A-Z0-9_/]+")
# 신호 목록의 비트 번호('10.bit')와 대소문자 섞어 붙여 쓴 식별자('StatusWorld 1', 'StatusWord 2'): 번역하면 비트 칸이
# '10을.운력' 처럼 바뀌어 칸을 넘었다 (STG 0008-0010 9927·9929·9932·9934쪽 Unitrol 신호 목록)
_BIT_NO_RE = re.compile(r"\d{1,2}\.\s?bit")
# 그림 속 공식 라벨('T ≤ 10 min' - 부등호가 기호 글꼴로 따로 찍혀 글만 번역하면 기호와 겹쳤다, STG 0008-0010 9806쪽)
_FORMULA_LBL_RE = re.compile(r"[A-Z]\s*[<>≤≥=]?\s*\d+(?:[.,]\d+)?\s*(?:ms|s|min|h|°C|bar|V|A|Hz|%)")
# 회사 주소·연락처 줄('Erlenstraße 14 • D-90441 Nürnberg • Fax:', 'P.O.B. 720154 • Telephone: 0911/…'): 번역할 낱말이 없고
# 한글로 다시 쓰면 넓어져 4pt 로 줄었다 (STG 0008-0010 9661쪽 WEIGEL 바닥글, OCR 로 읽은 쪽)
_CONTACT_LBL_RE = re.compile(r"(?i)\b(?:tel(?:ephone)?|phone|fax|telefax|internet|e-?mail|web)\s*[.:]|www\.|https?://|@[\w-]+\.\w")
_POSTCODE_RE = re.compile(r"\b(?:[A-Z]{1,2}-\s?\d{4,5}|P\.\s?O\.\s?(?:B\.?|Box)\s*\d+)\b")


def _contact_line(t: str) -> bool:
    if len(re.findall(r"[A-Za-z]{2,}", t)) > 12:
        return False
    return len(_CONTACT_LBL_RE.findall(t)) >= 2 or (bool(_POSTCODE_RE.search(t)) and bool(_CONTACT_LBL_RE.search(t))) \
        or bool(re.search(r"\b[A-Z]{1,2}-\s?\d{5}\s+[A-ZÄÖÜ][a-zäöüß]+", t) and re.search(r"(?i)stra(?:ß|ss|b)e|str\.|\d+\s*[•·]", t))


_CAMEL_ID_RE = re.compile(r"[A-Z][a-z]+(?:[A-Z][a-z]+)+(?:\s?\d{1,3})?")
# 표제란·개정 이력의 '날짜 + 사람 이름' ('24-05-31 Vitthal Chavan'): 사람 이름은 번역하지 않는다
# (번역되면 옆 'Prepared' 라벨과 겹쳤다 - STG 0008-0010 4440~4442쪽 ABB 부품 목록 표제란)
_DATE_NAME_RE = re.compile(r"(?:\d{2}|\d{4})[-./]\d{2}[-./]\d{2,4}\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2}")


def mark_model_name_labels(units: list[Unit]) -> int:
    """그림 밑 제품 모델 이름표('SAFE-P', 'SAFE-TC', 'SAFE-TCP/TCS', 그리고 같은 쪽의 'SAFE')는 원문 그대로.
    'SAFE' 를 '안전' 으로, 'SAFE-P' 를 '안전-P' 로 옮기면 모델명이 바뀐다 (ARI 안전밸브 설명서 표지)."""
    from engines.lang_engine import _en_known
    n = 0
    cand = [u for u in units if u.text and _MODEL_LABEL_RE.fullmatch(u.text.strip())]
    by_stem: dict = {}
    for u in cand:
        t = u.text.strip()
        by_stem.setdefault(re.split(r"[-/\s]", t)[0], set()).add(t)
    # 같은 줄기에 서로 다른 꼬리가 둘 이상('SAFE-P', 'SAFE-TC')이거나 꼬리에 숫자가 있어야 모델명
    # ('START-UP', 'STAND-BY' 같은 낱말은 번역)
    stems = {k for k, v in by_stem.items() if len(v) >= 2 or any(re.search(r"\d", t[len(k):]) for t in v)}
    # 상표가 앞에 붙은 'ARI-SAFE' (같은 쪽에 모델 줄기 'SAFE' 가 있으면 제목도 모델명)
    models = [u for u in cand if re.split(r"[-/\s]", u.text.strip())[0] in stems
              or any(x in stems for x in re.split(r"[-/\s]", u.text.strip())[1:])]
    for u in units:
        t = (u.text or "").strip()
        if not u.scope_keep and t and _DATE_NAME_RE.fullmatch(t) and not all(
                _en_known(w) for w in re.findall(r"[A-Za-z]{3,}", t)):  # ('2024-05-31 Pump Start' 같은 영어는 번역)
            u.scope_keep = "날짜·사람 이름 → 원문 유지"
            n += 1
            continue
        if not u.scope_keep and t and (_IO_COUNT_RE.fullmatch(t) or _UNDERSCORE_ID_RE.fullmatch(t) or _BIT_NO_RE.fullmatch(t) or _FORMULA_LBL_RE.fullmatch(t)
                                       or _CAMEL_ID_RE.fullmatch(t) or _contact_line(t) or (
                _DEV_NO_RE.fullmatch(t) and not _en_known(re.match(r"[A-Z]+", t).group(0)))):
            u.scope_keep = "코드 줄(약어·번호만) → 원문 유지"
            n += 1
            continue
        if not u.scope_keep and t and (_MODEL_TITLE_RE.fullmatch(t) or (
                _BRAND_MODEL_RE.fullmatch(t) and not any(_en_known(w) for w in re.findall(r"[A-Z]{3,}", t)))):
            u.scope_keep = "제품 모델명 → 원문 유지"
            n += 1
    if not models:
        return n
    for u in units:
        t = (u.text or "").strip()
        if u.scope_keep or not t:
            continue
        if u in models or t in stems:
            u.scope_keep = "제품 모델명 → 원문 유지"
            n += 1
    return n


_OCR_CODE_LINE_RE = re.compile(r"(?=.*\d)(?!.*[a-z]{2})(?!.*[A-Z]{4})[A-Z0-9ÄÖÜ][A-Z0-9ÄÖÜ\s.,:;·/\-+()]{3,40}")


def mark_ocr_code_lines(units: list[Unit]) -> int:
    """OCR 로 읽은 승인·형식 코드 줄('TÜV · SV · . . -663 · D/G' → OCR 'TUV: SV... -663 D/G'): 낱말이 없고 대문자 약어·
    숫자·기호뿐인 줄은 번역할 것이 없는데, 다시 쓰면 OCR 이 틀리게 읽은 기호('·'→':', 'Ü'→'U')로 바뀐다 → 원본 글자 그대로
    (KR_OM ARI 데이터시트 Type-test approval 칸 - 윗줄만 바뀌고 아랫줄은 원본이라 모양도 달랐다)."""
    n = 0
    for u in units:
        if u.scope_keep or not u.ocr or u.source not in ("ocr-outline", "ocr-page") or not u.text:
            continue
        t = u.text.strip()
        # (점·쌍점 섞인 줄만: 'DIN EN 1092-2'·'EN-JS1049' 같은 규격·번호는 원래대로 번호/기호 원문 유지 판단에 맡긴다)
        if _OCR_CODE_LINE_RE.fullmatch(t) and re.search(r"[A-Z]{2}", t) and re.search(r"[·:]|\.\s*\.", t):
            u.scope_keep = "코드 줄(약어·번호만) → 원문 유지"
            n += 1
    return n


def mark_signal_word_labels(page, units: list[Unit]) -> int:
    """안전 표지(ANSI·ISO 경고 표지)의 신호어 'DANGER'·'WARNING'·'CAUTION'·'NOTICE': 색이 칠해진 작은 상자
    (빨강·주황·노랑·파랑) 안에 경고 삼각형 아이콘과 함께 그려진 그림 표지다. 번역하면 '⚠주의' 처럼 아이콘과 겹치고
    표지 모양이 깨진다 → 원문 유지 (STG 0008-0010 Franke 오일 미스트 분리기 설명서 6쪽, 사용자 지시
    '주의 표지판(아이콘) 번역 안되게'). 표지 옆 설명 문장은 그대로 번역한다. 반환: 표시한 수"""
    cands = [u for u in units if not u.scope_keep and u.size and len(u.lines or [1]) <= 1
             and _SIGNAL_WORD_RE.fullmatch(re.sub(r"\b(\w+)(?:\s+\1\b)+", r"\1", (u.text or "").strip()))]
    if not cands:
        return 0
    try:
        boxes = [dr["rect"] for dr in page.get_drawings()
                 if dr.get("fill") and len(dr["fill"]) == 3 and max(dr["fill"]) - min(dr["fill"]) >= 0.3
                 and dr["rect"].width < 0.5 * page.rect.width and dr["rect"].height >= 3]
    except Exception:  # noqa: BLE001
        return 0
    n = 0
    for u in cands:
        c = fitz.Point((u.rect.x0 + u.rect.x1) / 2, (u.rect.y0 + u.rect.y1) / 2)
        for r in boxes:
            if r.contains(c) and r.height <= 4 * max(u.rect.height, u.size) and r.width <= 12 * max(u.rect.width, 1.0):
                u.scope_keep = "안전 표지 신호어(색 상자 속 그림 표지) → 원문 유지"
                n += 1
                break
    return n


def unify_cell_column_align(units: list[Unit]) -> int:
    """표의 한 열에서 칸을 거의 꽉 채운 한 줄 글('Flue gas recirculation fan motor', 칸 양쪽 여백이 같음)만
    가운데 맞춤으로 판단되어, 번역문(더 짧음)이 그 칸만 들여 써져 열 시작 위치가 들쭉날쭉했다
    (0357 보일러 정비 매뉴얼 70쪽 표 10-7, 사용자 지적 '세로 열 시작 위치도 달라서 조잡').
    → 같은 표·같은 열의 다른 칸들이 같은 x 에서 시작하는 왼쪽 맞춤이고, 이 칸도 그 x 에서 시작하면 왼쪽 맞춤으로.
    반환: 바꾼 칸 수."""
    cols: dict = {}
    for u in units:
        if u.tkey and u.kind == "text" and (u.text or "").strip() and not u.rotated:
            cols.setdefault((u.tkey[0], u.tkey[-1]), []).append(u)
    n = 0
    for col in cols.values():
        lefts = [u for u in col if u.align == "left"]
        if len(lefts) < 2 or len(lefts) < 0.6 * len(col):
            continue
        xs = sorted(round(u.rect.x0) for u in lefts)
        x_mode = max(set(xs), key=xs.count)
        if sum(1 for x in xs if abs(x - x_mode) <= 1.5) < max(2, 0.6 * len(lefts)):
            continue
        for u in col:
            if u.align == "center" and abs(u.rect.x0 - x_mode) <= 1.5:
                u.align = "left"
                n += 1
    # 같은 행(머리글 줄): 왼쪽 맞춤 칸들이 칸 왼쪽 선에서 같은 여백(5pt)으로 시작하고, 꽉 찬 한 줄 칸('Revision:',
    # 'Pages:')도 같은 여백이면 왼쪽 맞춤 (0357 3쪽 개정 이력 머리글: 번역문만 칸 가운데로 들여 써지던 문제)
    rows: dict = {}
    for u in units:
        if u.tkey and u.cell is not None and u.kind == "text" and (u.text or "").strip() and not u.rotated:
            rows.setdefault((u.tkey[0], u.tkey[1]), []).append(u)
    for row in rows.values():
        lefts = [u for u in row if u.align == "left" and len(u.lines or [1]) == 1]
        if len(lefts) < 2:
            continue
        ms = [u.rect.x0 - u.cell.x0 for u in lefts]
        if max(ms) - min(ms) > 1.5:
            continue
        m = sum(ms) / len(ms)
        for u in row:
            if u.align == "center" and len(u.lines or [1]) == 1 and abs((u.rect.x0 - u.cell.x0) - m) <= 1.0:
                u.align = "left"
                n += 1
    return n


def align_icon_note_columns(page, units: list[Unit]) -> int:
    """안전 정보 쪽처럼 왼쪽에 아이콘(STOP·느낌표·손가락·i 그림)이 세로로 늘어서고 그 오른쪽에 설명 글이 있는 쪽:
    설명 글 대부분이 같은 세로줄(168.7pt)에서 시작하는데 한두 개만 아이콘 바로 옆(133pt)에서 시작하면
    번역문 왼쪽 끝이 들쭉날쭉해 보인다 (STG 0008-0009 3.4.0 안전 정보 'i' 아이콘 옆 '일반 안전: 1.2 절 참조',
    사용자 지적 '세로 줄 맞춰줄 수 있니'). → 아이콘과 겹치지 않고 오른쪽에 자리가 있으면 그 줄에 맞춘다.
    원문 지우기는 원래 줄 위치(lines)로 하므로 그대로. 반환: 옮긴 수"""
    W = page.rect.width
    try:
        icons = [fitz.Rect(i["bbox"]) for i in page.get_image_info()]
    except Exception:  # noqa: BLE001
        icons = []
    try:
        icons += [fitz.Rect(d["rect"]) for d in page.get_drawings() if d.get("fill") is not None]
    except Exception:  # noqa: BLE001
        pass
    icons = [r for r in icons if 10 <= r.width <= 90 and 10 <= r.height <= 90 and 0.4 <= r.width / r.height <= 2.5
             and r.x1 < 0.45 * W]
    if len(icons) < 2:
        return 0
    cands = []
    for u in units:
        if (u.cell is not None or u.rotated or u.kind != "text" or not u.size or u.align != "left" or u.scope_keep
                or u.ocr or u.tkey):
            continue
        first = fitz.Rect(u.lines[0][:4]) if u.lines else fitz.Rect(u.rect)
        # (글자 크기만 한 글머리 네모·체크 상자는 아이콘이 아니다: 들여쓰기 단계가 다른 목록을 한 줄로 맞추면 안 된다)
        ics = [r for r in icons if r.x1 <= first.x0 + 1.0 and first.x0 - r.x1 <= 70.0
               and (r.height >= 1.8 * u.size or r.width >= 2.5 * u.size)
               and r.y0 - 1.5 * u.size <= (first.y0 + first.y1) / 2 <= r.y1 + 1.5 * u.size]
        if not ics:
            continue
        ir = max(ics, key=lambda r: r.x1)
        # 아이콘과 글 사이에 다른 글이 있으면 아이콘 옆 설명이 아니다
        if any(o is not u and o.rect.x0 >= ir.x1 - 1 and o.rect.x1 <= first.x0 + 1
               and min(o.rect.y1, first.y1) - max(o.rect.y0, first.y0) > 0 for o in units):
            continue
        cands.append((u, ir))
    if len(cands) < 3:
        return 0
    xs = Counter(round(u.rect.x0) for u, _ in cands)
    xk, n = xs.most_common(1)[0]
    members = [u for u, _ in cands if abs(u.rect.x0 - xk) <= 1.5]
    if len(members) < 2:
        return 0
    X = min(u.rect.x0 for u in members)
    right = max(u.rect.x1 for u in members)
    sz = max(u.size for u in members)
    moved = 0
    for u, ir in cands:
        if u in members or not (X - 60.0 <= u.rect.x0 < X - 3.0) or ir.x1 > X - 3.0 or abs(u.size - sz) > 1.0:
            continue
        dx = X - u.rect.x0
        nr = fitz.Rect(X, u.rect.y0, max(min(u.rect.x1 + dx, W - 20.0), right), u.rect.y1)
        if any(o is not u and o.rect.intersects(nr) and not o.rect.intersects(u.rect) for o in units):
            continue  # 옮길 자리에 다른 글
        u.rect = nr
        if hasattr(u, "notes"):
            u.notes.append("아이콘 옆 설명 글 왼쪽 끝을 같은 쪽의 다른 설명 글 세로줄에 맞춤")
        moved += 1
    return moved


_LEGEND_ITEM_RE = re.compile(r"(?:^|[,;]\s*)\(?\d{1,2}[a-z]?\)?\s*[-\u2013\u2014=:]\s*[A-Za-z]")


def _legend_figures(page) -> list:
    """범례가 붙는 그림 영역: 래스터 그림 + 선으로 그린 그림 조각을 가까운 것끼리 합친 상자 (쪽의 4% 이상)"""
    W, H = page.rect.width, page.rect.height
    rects = [fitz.Rect(r) for r in figure_regions(page)]
    vec = _vector_figure_rects(page)
    if len(vec) <= 1500:
        rects += vec
    rects = [r for r in rects if not r.is_empty]
    changed = True
    while changed:
        changed = False
        out: list = []
        for r in rects:
            g = fitz.Rect(r.x0 - 6, r.y0 - 6, r.x1 + 6, r.y1 + 6)
            for k, o in enumerate(out):
                if g.intersects(o):
                    out[k] = o | r
                    changed = True
                    break
            else:
                out.append(fitz.Rect(r))
        rects = out
    return [r for r in rects if r.width >= 0.2 * W and r.get_area() >= 0.04 * W * H]


def mark_drawing_legends(page, units: list[Unit]) -> int:
    """그림 바로 위·아래의 부품 번호 범례('1 - Cooling water outlet, 2 – Blower BL-8202B, …',
    '1 – valve casing, 2 – valve seat, …'): 같은 문서의 A3 배치도·단면도(표제란이 있어 통째 원문)는 범례가 원문인데
    A4 쪽 그림의 범례만 번역되어 통일성이 없었다 (STG 0008-0009 129쪽 가로 배치도, 84·103~124·142쪽 세로 단면도,
    사용자 지시 '원문으로 유지', '세로 범례도 원문'). → 그림 속 번호와 짝을 이루는 범례는 도면의 일부로 보고 원문 유지.
    여러 줄로 나뉜 범례(번호 하나짜리 줄, 앞 줄에서 이어진 줄 포함)는 묶음 전체를 같게. 절 제목·설명 문장은 번역.
    반환: 표시한 수"""
    cands = [u for u in units if not u.scope_keep and not u.rotated and u.text and u.cell is None and not u.tkey]
    seeds = [u for u in cands if _LEGEND_ITEM_RE.match(u.text.strip()) or len(_LEGEND_ITEM_RE.findall(u.text)) >= 2]
    if not seeds:
        return 0
    figs = _legend_figures(page)
    if not figs:
        return 0

    def near_fig(r, sz) -> bool:
        for f in figs:
            if min(r.x1, f.x1) - max(r.x0, f.x0) <= 0:
                continue
            if -2 * sz <= r.y0 - f.y1 <= 4 * sz or -2 * sz <= f.y0 - r.y1 <= 4 * sz:
                return True
        return False

    def legend_line(u) -> bool:
        t = u.text.strip()
        return bool(_LEGEND_ITEM_RE.match(t)) or (len(_LEGEND_ITEM_RE.findall(t)) >= 1 and len(t) <= 160)

    n = 0
    done: set = set()
    for sd in seeds:
        if id(sd) in done or not near_fig(sd.rect, max(sd.size, 1.0)):
            continue
        block = [sd]
        grew = True
        while grew:  # 위아래로 붙은 범례 줄(번호로 시작하거나 앞 줄 끝이 ',' 로 이어짐)을 묶음에 더한다
            grew = False
            box = fitz.Rect(block[0].rect)
            for x in block[1:]:
                box |= x.rect
            for o in cands:
                if any(o is x for x in block):
                    continue
                sz = max(o.size, 1.0)
                if min(o.rect.x1, box.x1) - max(o.rect.x0, box.x0) <= 0:
                    continue
                if not (-0.5 * sz <= o.rect.y0 - box.y1 <= 1.2 * sz or -0.5 * sz <= box.y0 - o.rect.y1 <= 1.2 * sz):
                    continue
                prev_comma = any(x.text.rstrip().endswith(",") for x in block)
                if legend_line(o) or (prev_comma and len(o.text) <= 120 and not TERMINAL_RE.search(o.text.rstrip(",; "))):
                    block.append(o)
                    grew = True
        if sum(len(_LEGEND_ITEM_RE.findall(x.text)) for x in block) < 3:
            continue
        # 부품 이름 나열인지: 항목이 짧은 이름이고 문장(마침표로 끝나는 지시문 '1 - Remove the cover.')이 아니다
        joined = " ".join(x.text.strip() for x in sorted(block, key=lambda q: (q.rect.y0, q.rect.x0)))
        items = [t for t in re.split(r"(?:^|[,;]\s*)\(?\d{1,2}[a-z]?\)?\s*[-\u2013\u2014=:]\s*", joined) if t.strip()]
        if not items or sum(len(re.findall(r"[A-Za-z]{2,}", t)) for t in items) / len(items) > 7 \
                or sum(1 for t in items if re.search(r"[a-z]{2,}\.\s*$", t.strip())) >= 2:
            continue
        for x in block:
            if id(x) not in done:
                x.scope_keep = "배치도 부품 범례(그림의 번호 설명, A3 도면과 통일) → 원문 유지"
                done.add(id(x))
                n += 1
    return n


_DOC_HEADING_WORD_RE = re.compile(r"(?:CAUTION|WARNING|DANGER|NOTICE|NOTE|ATTENTION|IMPORTANT|PREFACE|FOREWORD|CONTENTS|"
                                  r"INTRODUCTION|GENERAL|SAFETY|APPENDIX|INDEX)S?")


def mark_logo_taglines(page, units: list[Unit]) -> int:
    """쪽 위 로고 그림 바로 밑의 대문자 한두 낱말 상표 문구('onnline' 로고 밑 'PROFESSIONAL'):
    다른 쪽에선 같은 자리 글이 도형으로 그려져 원문인데, 글자로 적힌 쪽(0042_1 59·60쪽)만 번역되어 통일성이 없었다.
    → 쪽 위 15% 안, 로고 그림(쪽 위 15% 안의 그림)과 가로로 겹치고 바로 아래(글자 1.5개 안)에 붙은 문구는 원문 유지"""
    H, y0 = page.rect.height, page.rect.y0
    try:
        logos = [r for it in page.get_images(full=True) for r in page.get_image_rects(it[0])
                 if r.y1 <= y0 + 0.15 * H and r.width < 0.6 * page.rect.width]
    except Exception:  # noqa: BLE001
        return 0
    n = 0
    for u in units:
        t = (u.text or "").strip()
        if (u.scope_keep or not u.size or u.rect.y1 > y0 + 0.15 * H
                or not re.fullmatch(r"[A-Z][A-Z&\-]{3,}(?: [A-Z][A-Z&\-]+)?", t)):
            continue
        if u.uls or _DOC_HEADING_WORD_RE.fullmatch(t):
            continue  # 밑줄 친 제목·문서 제목 낱말은 상표 문구가 아니다 (John Crane 로고 밑 'CAUTION' 제목 - STG 0008-0010 1314쪽)
        for r in logos:
            if (min(r.x1, u.rect.x1) - max(r.x0, u.rect.x0) > 0.5 * u.rect.width
                    and -0.5 * u.size <= u.rect.y0 - r.y1 <= 1.5 * u.size):
                u.scope_keep = "로고 밑 상표 문구 → 원문 유지"
                n += 1
                break
    return n


def block_to_unit(pno: int, b) -> Unit:
    u = Unit(page=pno, idx=0, rect=fitz.Rect(b.rect), text=clean_text(b.text), size=b.size,
             color=0, bold=b.bold, origin_y=b.origin_y, align=b.align, ocr=True,
             source=b.source, conf=b.conf, cell=fitz.Rect(b.cell) if b.cell else None,
             fg=tuple(b.fg), bg=tuple(b.bg))
    if getattr(b, "busy", False):
        u.scope_keep = "사진/무늬 배경 위의 글자 → 원문 유지"
    elif len(re.sub(r"\W", "", u.text)) >= 3 and (
            (b.n_lines == 1 and u.rect.height > 1.8 * u.rect.width)
            or (u.rect.height > 3.0 * u.rect.width and all(
                (ln[3] - ln[1]) > 1.8 * (ln[2] - ln[0]) for ln in (getattr(b, "lines", None) or [(0, 0, 1, 0)]) if len(ln) >= 4))):
        # (여러 낱말의 세로 글자 'PRODUCT CATALOG 4-5' 는 낱말마다 한 줄로 읽힌다: 줄마다 세로로 길면 같은 경우.
        #  번역하면 한글이 한 글자씩 세로로 쌓여 페이지 밖으로 나갔다 - 0009 Start-up burner 밸브 카탈로그 p.424)
        # 세로로 쓴 글자(좁은 표 칸의 'Model', 'Springs'): 가로 한글로 바꿔 쓰면 칸이 망가진다 → 원본 그대로
        u.scope_keep = "세로 글자(스캔) → 원문 유지"
    u.ocr_lines = [tuple(ln[:4]) for ln in (getattr(b, "lines", None) or []) if len(ln) >= 4]
    u._ocr_line_texts = [str(ln[4]) if len(ln) >= 5 else "" for ln in (getattr(b, "lines", None) or []) if len(ln) >= 4]
    for ul in getattr(b, "uls", None) or []:  # 스캔 글자의 밑줄 (줄 전체) → 번역문 폭에 맞춰 다시 그림
        r = fitz.Rect(ul)
        u.uls.append({"rect": r, "x0": b.rect[0], "x1": b.rect[2], "oy": b.origin_y, "size": b.size,
                      "color": tuple(b.fg), "ocr_full": True})
    if b.conf < 80:
        u.notes.append(f"OCR_LOW_CONF({b.conf:.0f}) 원문 확인")
    return u


FONT_CANDIDATES = {
    "regular": [
        r"C:\Windows\Fonts\malgun.ttf",
        "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
        "/Library/Fonts/NanumGothic.ttf",
        os.path.expanduser("~/Library/Fonts/NanumGothic.ttf"),
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",
    ],
    "bold": [
        r"C:\Windows\Fonts\malgunbd.ttf",
        "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
        "/Library/Fonts/NanumGothicBold.ttf",
    ],
}


# 한글 글꼴에 없는 기호(−, ≤, ₂, µ, Ω …)를 그릴 때 차례로 찾아보는 글꼴
FALLBACK_FONTS = [
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\seguisym.ttf",
    r"C:\Windows\Fonts\cambria.ttc",
    r"C:\Windows\Fonts\segoeui.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
]


class MixFont:
    """한글 글꼴 + 대체 글꼴 묶음. 한글 글꼴에 없는 글자만 대체 글꼴로 그려 □(깨진 글자)가 생기지 않게 한다.
    fitz.Font 처럼 text_length / has_glyph 를 제공한다."""

    def __init__(self, primary, fallbacks: Optional[list] = None):
        self.primary = primary
        self.fallbacks = fallbacks or []   # [{"name", "font", "buf", "path"}]
        self._where: dict[str, Optional[int]] = {}

    def where(self, ch: str) -> Optional[int]:
        """-1: 한글 글꼴, 0..: 대체 글꼴 번호, None: 어느 글꼴에도 없음"""
        if ch not in self._where:
            idx: Optional[int] = None
            if ch.isspace() or self.primary.has_glyph(ord(ch)):
                idx = -1
            else:
                for k, fb in enumerate(self.fallbacks):
                    if fb["font"].has_glyph(ord(ch)):
                        idx = k
                        break
            self._where[ch] = idx
        return self._where[ch]

    def has_glyph(self, cp: int) -> bool:
        return self.where(chr(cp)) is not None

    def runs(self, text: str) -> list[tuple[int, str]]:
        out: list[tuple[int, str]] = []
        for ch in text:
            k = self.where(ch)
            k = -1 if k is None else k
            if out and out[-1][0] == k:
                out[-1] = (k, out[-1][1] + ch)
            else:
                out.append((k, ch))
        return out

    def font_of(self, k: int):
        return self.primary if k < 0 else self.fallbacks[k]["font"]

    def text_length(self, text: str, fontsize: float = 11) -> float:
        if all(self.where(ch) in (-1, None) for ch in text):
            return self.primary.text_length(text, fontsize=fontsize)
        return sum(self.font_of(k).text_length(part, fontsize=fontsize) for k, part in self.runs(text))


def find_font(explicit: str, kind: str) -> str:
    if explicit:
        if not Path(explicit).exists():
            sys.exit(f"폰트 파일을 찾을 수 없습니다: {explicit}")
        return explicit
    for p in FONT_CANDIDATES[kind]:
        if Path(p).exists():
            return p
    return ""


EXTRA_CHARS = "°²³±×µΩ℃℉–—•·≤≥≈~∅Ø′″“”‘’…→←↑↓"


def _korean_face_index(path: str) -> int:
    """TTC/OTC 안에서 한국어 얼굴(KR)을 찾는다. 없으면 0."""
    try:
        from fontTools.ttLib import TTCollection
        coll = TTCollection(path)
        for i, f in enumerate(coll.fonts):
            nm = " ".join(str(f["name"].getDebugName(k) or "") for k in (1, 4, 16))
            if re.search(r"\bKR\b|Korean|Malgun|Nanum|Gothic Neo", nm, re.I):
                return i
    except Exception:  # noqa: BLE001
        pass
    return 0


def _renders_hangul(data: bytes) -> bool:
    """서브셋 폰트가 실제로 한글을 그리는지 검증."""
    try:
        d = fitz.open()
        pg = d.new_page(width=200, height=50)
        pg.insert_font(fontname="T", fontbuffer=data)
        pg.insert_text((8, 30), "한글가나", fontname="T", fontsize=16)
        s = pg.get_pixmap(dpi=72).samples
        return sum(1 for i in range(0, len(s), 3) if s[i] < 128) > 40
    except Exception:  # noqa: BLE001
        return False


def subset_font_bytes(path: str, chars: set[str], hangul: bool = True) -> Optional[bytes]:
    """사용된 글자만 남긴 폰트 바이트를 만든다(출력 PDF 용량 절감). 실패 시 None."""
    try:
        from fontTools import subset
        import io
    except ImportError:
        print("  ! fonttools 미설치: 폰트 전체가 PDF에 삽입되어 용량이 커집니다 (pip install fonttools)",
              file=sys.stderr)
        return None
    try:
        opts = subset.Options()
        opts.retain_gids = True  # 필수: 없으면 MuPDF에서 글리프가 비어 보임
        opts.hinting = False
        opts.notdef_outline = True
        if path.lower().endswith((".ttc", ".otc")):
            opts.font_number = _korean_face_index(path)
        font = subset.load_font(path, opts, dontLoadGlyphNames=True)
        ss = subset.Subsetter(opts)
        ss.populate(text="".join(sorted(chars)))
        ss.subset(font)
        buf = io.BytesIO()
        subset.save_font(font, buf, opts)
        data = buf.getvalue()
        if not hangul or _renders_hangul(data):
            return data
        print("  ! 폰트 서브셋 검증 실패 → 전체 폰트 삽입", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"  ! 폰트 서브셋 실패({e}) → 전체 폰트 삽입", file=sys.stderr)
    return None


def build_fonts(cfg: Config, units: list[Unit]) -> dict:
    reg = find_font(cfg.font, "regular")
    if not reg:
        sys.exit("한글 폰트를 찾지 못했습니다. --font 로 TTF/TTC 경로를 지정하세요. "
                 "(예: C:\\Windows\\Fonts\\malgun.ttf)")
    bold = find_font(cfg.font_bold, "bold")
    used = set()
    for u in units:
        if u.ko:
            used |= set(u.ko)
    chars = set(EXTRA_CHARS) | {chr(c) for c in range(0x20, 0x7F)} | used
    out = {}
    for key, path in (("regular", reg), ("bold", bold)):
        if not path:
            out[key] = {"font": None, "buf": None, "path": None}
            continue
        data = subset_font_bytes(path, chars)
        raw = fitz.Font(fontbuffer=data) if data else fitz.Font(fontfile=path)
        out[key] = {"font": raw, "buf": data, "path": path}
    # 한글 글꼴에 없는 글자 → 대체 글꼴(필요한 글자만 서브셋)에서 찾는다
    base = out["regular"]["font"]
    missing = {c for c in used if not c.isspace() and not base.has_glyph(ord(c))}
    fallbacks: list[dict] = []
    for path in FALLBACK_FONTS:
        if not missing:
            break
        if not Path(path).exists():
            continue
        try:
            full = fitz.Font(fontfile=path)
        except Exception:  # noqa: BLE001
            continue
        got = {c for c in missing if full.has_glyph(ord(c))}
        if not got:
            continue
        data = subset_font_bytes(path, got | {" "}, hangul=False)
        font = full
        if data:
            try:
                sub = fitz.Font(fontbuffer=data)
                if all(sub.has_glyph(ord(c)) for c in got):
                    font = sub
                else:
                    data = None
            except Exception:  # noqa: BLE001
                data = None
        fallbacks.append({"name": f"OMFB{len(fallbacks)}", "font": font, "buf": data, "path": path})
        missing -= got
    for key in ("regular", "bold"):
        if out[key]["font"] is not None:
            out[key]["font"] = MixFont(out[key]["font"], fallbacks)
    out["fallbacks"] = fallbacks
    return out


def insert_font(page, name: str, spec: dict):
    if spec["buf"]:
        page.insert_font(fontname=name, fontbuffer=spec["buf"])
    else:
        page.insert_font(fontname=name, fontfile=spec["path"])


LINE_H = 1.22


_PAREN_BREAK_RE = re.compile(r"(?<=[가-힣])(?=\([^)]*$)")  # 낱말 안에서 닫히지 않는 괄호 = 여러 낱말짜리 괄호 글


def wrap_text(text: str, font, size: float, width: float, hang: float = 0.0, first_w: float = 0.0,
              line_lim=None) -> list[str]:
    """hang > 0: 둘째 줄부터 줄 폭을 그만큼 줄인다 (내어쓰기 문단), hang < 0: 첫 줄만 줄인다 (첫 줄 들여쓰기)"""
    lines: list[str] = []
    full = width
    for para in text.split("\n"):
        cur = ""
        toks: list[tuple[str, str]] = []
        for wi, w in enumerate(para.split(" ")):
            # 한글 바로 뒤에 붙은 여는 괄호('가산하십시오(밸브 형식과 …)') 앞에서도 줄을 바꿀 수 있게 한다
            # (괄호 안 첫 낱말만 윗줄 끝에 매달려 '…하십시오(밸브' / '형식과 …' 로 어색하게 끊기던 문제 - 0043)
            parts = _PAREN_BREAK_RE.split(w) if "(" in w else [w]
            for pi, pc in enumerate(parts):
                toks.append((pc, "" if pi else " "))
        for ti, (w, sep) in enumerate(toks):
            width = (full - hang if lines else full) if hang >= 0 else (full if lines else full + hang)
            if not lines and first_w > 0:
                width = min(width, first_w)
            if line_lim is not None:  # 이 줄 높이에 아이콘이 있으면 아이콘을 피한 폭만
                for _ in range(20):
                    lim = line_lim(len(lines), size, full)
                    if lim is None or lim[1] >= 1.5 * size or cur:
                        break
                    lines.append("")  # 쓸 자리가 없는 줄: 비우고 다음 줄로
                lim = line_lim(len(lines), size, full)
                if lim is not None:
                    width = min(width, max(lim[1], 1.5 * size))
            cand = w if not cur else cur + sep + w
            if font.text_length(cand, fontsize=size) <= width:
                if (line_lim is None and sep == "" and cur and w.startswith("(") and len(w) <= 6 and ti + 1 < len(toks)
                        and font.text_length(cand + " " + toks[ti + 1][0], fontsize=size) > width
                        and font.text_length(cur, fontsize=size) >= 0.6 * width):
                    # 괄호 안 첫 낱말만 줄 끝에 남는 경우('…가산하십시오(밸브' / '형식과 …'): 괄호 앞에서 줄을 바꾼다
                    lines.append(cur)
                    cur = w
                    continue
                cur = cand
                continue
            if cur:
                lines.append(cur)
                cur = ""
                width = full - hang if hang >= 0 else full
                if line_lim is not None:  # 새 줄도 아이콘 확인 (쓸 자리가 없으면 비우고 다음 줄)
                    for _ in range(20):
                        lim = line_lim(len(lines), size, full)
                        if lim is None or lim[1] >= 1.5 * size:
                            break
                        lines.append("")
                    lim = line_lim(len(lines), size, full)
                    if lim is not None:
                        width = min(width, max(lim[1], 1.5 * size))
            if font.text_length(w, fontsize=size) <= width:
                cur = w
            else:  # 한 단어가 너무 길면 글자 단위로 줄바꿈
                piece = ""
                for ch in w:
                    if font.text_length(piece + ch, fontsize=size) <= width:
                        piece += ch
                    else:
                        if piece:
                            lines.append(piece)
                        piece = ch
                cur = piece
        lines.append(cur)
    return lines


def _shrink_fit(text, font, width, height, start, lo, tol=0.35, hang=0.0, first_w=0.0, line_lim=None):
    size = start
    words = [w for w in text.split() if w]
    while True:
        lines = wrap_text(text, font, size, width, hang, first_w, line_lim)
        ok = len(lines) * size * LINE_H <= height + size * tol
        if ok and words:  # 단어가 글자 단위로 쪼개지면(예: '개/정') 더 줄여 본다
            ok = max(font.text_length(w, fontsize=size) for w in words) <= width - abs(hang) + 0.5
        if ok or size <= lo + 1e-6:
            return size, lines, ok
        size = max(lo, size - 0.25)


def fit_text(text, font, w0, h0, box_w, box_h, orig_size, cfg: Config, hang: float = 0.0, first_w: float = 0.0,
             line_lim=None, fill_w: float = 0.0):
    """원래 박스 → 폭 확장 → 폭+높이 확장(셀 바닥/다음 글자 직전까지) 순서로 92%, 85%까지 축소해 시도,
    그래도 안 되면 확장 박스에서 하한(min_scale/min_size)까지 축소.
    반환: (크기, 줄 목록, 맞음여부, 사용폭)"""
    lo = min(orig_size, max(cfg.min_size, orig_size * cfg.min_scale))
    W, H = max(box_w, w0), max(box_h, h0)
    if fill_w > w0:
        # 일반 본문 문단: 원래 크기 그대로 단 오른쪽 끝까지 채워 원래 높이 안에 들어가면 그대로 쓴다
        # (원문 줄 끝에서 일찍 끊겨 오른쪽이 비거나, 넓히기 전에 먼저 줄이고·아래로 밀리는 것 방지)
        s, ls, ok = _shrink_fit(text, font, fill_w, h0, orig_size, orig_size, hang=hang, first_w=first_w,
                                line_lim=line_lim)
        if ok:
            return s, ls, ok, fill_w
    for tier in (0.92, 0.85):  # 약간 축소 → 폭/높이 확장 → 조금 더 축소 순
        mid = max(lo, orig_size * tier)
        for w, h in ((w0, h0), (W, h0), (W, H)):
            s, ls, ok = _shrink_fit(text, font, w, h, orig_size, mid, hang=hang, first_w=first_w, line_lim=line_lim)
            if ok:
                return s, ls, ok, w
    s, ls, ok = _shrink_fit(text, font, W, H, orig_size, lo, hang=hang, first_w=first_w, line_lim=line_lim)
    if not ok:  # 겹쳐 그리는 것보다 작은 글자가 낫다: 원래 크기의 45%(최소 4pt)까지 더 축소
        s, ls, ok = _shrink_fit(text, font, W, H, s, max(4.0, orig_size * 0.45), hang=hang, first_w=first_w, line_lim=line_lim)
    return s, ls, ok, W


def _fill_seams(drawings: list) -> dict:
    """같은 색 채움 사각형(테두리 없음)끼리 맞닿은 변 = 화면에 안 보이는 이음매. {도형 번호: {"y0","y1","x0","x1"}}
    줄마다 회색 띠를 따로 깐 NOTE! 상자(STG 0008-0010 원본 806쪽 CJC NOTE! 상자)에서 띠 경계를 표의 행 괘선으로 보아
    상자 안 문장이 줄마다 따로 번역됐다 ('… protect against me-' / 'chanical damage.')."""
    fills = []
    for di, d in enumerate(drawings):
        items = d.get("items") or []
        f = d.get("fill")
        if (len(items) != 1 or items[0][0] != "re" or f is None or d.get("type") != "f"
                or (d.get("fill_opacity") is not None and d.get("fill_opacity") < 0.99)):
            continue
        fills.append((di, fitz.Rect(items[0][1]), tuple(round(c, 2) for c in f)))
    if len(fills) < 2 or len(fills) > 3000:
        return {}
    out: dict = {}
    tol = 0.6

    def covered(lo, hi, spans) -> bool:  # 변 [lo, hi] 이 맞닿은 이웃 띠들로 90% 이상 덮이나
        tot = 0.0
        for a, b in sorted(spans):
            a, b = max(a, lo), min(b, hi)
            if b > a:
                tot += b - a
        return tot >= 0.9 * max(hi - lo, 1e-6)

    for di, r, c in fills:
        up, dn, lf, rt = [], [], [], []
        for dj, o, oc in fills:
            if dj == di or oc != c:
                continue
            if abs(o.y1 - r.y0) <= tol and o.x1 > r.x0 and o.x0 < r.x1:
                up.append((o.x0, o.x1))
            if abs(o.y0 - r.y1) <= tol and o.x1 > r.x0 and o.x0 < r.x1:
                dn.append((o.x0, o.x1))
            if abs(o.x1 - r.x0) <= tol and o.y1 > r.y0 and o.y0 < r.y1:
                lf.append((o.y0, o.y1))
            if abs(o.x0 - r.x1) <= tol and o.y1 > r.y0 and o.y0 < r.y1:
                rt.append((o.y0, o.y1))
        sm = set()
        if up and covered(r.x0, r.x1, up):
            sm.add("y0")
        if dn and covered(r.x0, r.x1, dn):
            sm.add("y1")
        if lf and covered(r.y0, r.y1, lf):
            sm.add("x0")
        if rt and covered(r.y0, r.y1, rt):
            sm.add("x1")
        if sm:
            out[di] = sm
    return out


def page_geometry(page) -> tuple[list, list, list]:
    """표 테두리/박스 경계선과 가는 가로선.
    반환: 세로선 [(x, y0, y1)], 가로선 [(y, x0, x1)], 가는 가로선(밑줄 후보) [(Rect, 색)]"""
    vedges: list[tuple[float, float, float]] = []
    hedges: list[tuple[float, float, float]] = []
    thin: list = []
    try:
        drawings = page.get_drawings()
    except Exception:  # noqa: BLE001
        return vedges, hedges, thin
    if len(drawings) > 8000:
        # 매우 복잡한 그림(도형 수천 개)이 든 쪽: 예전에는 괘선 찾기를 통째로 건너뛰어 그림 틀(테두리 선)을 몰라
        # 번역문이 오른쪽 그림 위로 넓혀 쓰였다 (0028 9쪽 '그림 06' 옆 글머리 항목). 도형 1~4개짜리 단순 선·사각형만 본다
        drawings = [d for d in drawings if len(d["items"]) <= 4
                    and (d["rect"].width >= 5 or d["rect"].height >= 5)]
        if len(drawings) > 20000:
            return vedges, hedges, thin
    W, H = page.rect.width, page.rect.height
    invisible = invisible_white_fills(drawings)
    seams = _fill_seams(drawings)
    for di, d in enumerate(drawings):
        items = d["items"]
        dr = d.get("rect")
        if dr is not None and (dr.x0 < -20 or dr.y0 < -20 or dr.x1 > W + 20 or dr.y1 > H + 20):
            continue  # 쪽 밖으로 크게 나간 도형 = 그림 틀로 잘린 그림 속 선 (표 괘선이 아니다)
        if di in invisible:
            # 흰 바탕에 흰 채움 사각형(글 뒤의 보이지 않는 배경)은 괘선이 아니다 (STG 0008-0009 5.6 절 고장 조치표)
            continue
        for it in items:
            if it[0] == "l":
                p1, p2 = it[1], it[2]
                if abs(p1.x - p2.x) < 0.8 and abs(p1.y - p2.y) >= 5:
                    vedges.append((p1.x, min(p1.y, p2.y), max(p1.y, p2.y)))
                elif abs(p1.y - p2.y) < 0.8 and abs(p1.x - p2.x) >= 5:
                    hedges.append((p1.y, min(p1.x, p2.x), max(p1.x, p2.x)))
                    w = d.get("width") or 0.5
                    if len(items) == 1 and w <= 1.6 and d.get("color") is not None:
                        y = (p1.y + p2.y) / 2
                        thin.append((fitz.Rect(min(p1.x, p2.x), y - w / 2, max(p1.x, p2.x), y + w / 2),
                                     tuple(d["color"])))
            elif it[0] == "re":
                r = it[1]
                sm = seams.get(di, ())
                if r.height >= 5:
                    if "x0" not in sm:
                        vedges.append((r.x0, r.y0, r.y1))
                    if "x1" not in sm:
                        vedges.append((r.x1, r.y0, r.y1))
                if r.width >= 5:
                    if "y0" not in sm:
                        hedges.append((r.y0, r.x0, r.x1))
                    if "y1" not in sm:
                        hedges.append((r.y1, r.x0, r.x1))
                if len(items) == 1 and r.height <= 1.6 and r.width >= 4 and d.get("fill") is not None:
                    thin.append((fitz.Rect(r), tuple(d["fill"])))
        # 직선 여러 개로 그린 가는 채움 막대(윤곽선으로 바꾼 문서의 밑줄: 'authorized workshop' 아래 12각형)
        r = d["rect"]
        if (len(items) > 1 and d.get("fill") is not None and d.get("type") == "f" and all(it[0] == "l" for it in items)
                and r.height <= 1.6 and r.width >= 4 and r.width >= 4 * max(r.height, 0.1)):
            thin.append((fitz.Rect(r), tuple(d["fill"])))
    return vedges, hedges, thin


def page_edges(page) -> tuple[list, list]:
    """표 테두리/박스 경계선. 세로선 (x, y0, y1), 가로선 (y, x0, x1)."""
    v, h, _thin = page_geometry(page)
    return v, h


def _vector_figure_rects(page) -> list:
    """선으로 그린 그림(벡터 도면) 조각 상자. 표 괘선·구분선(가늘고 긴 선)·쪽 테두리·아주 작은 점은 뺀다."""
    out = []
    try:
        W = page.rect.width
        for d in page.get_drawings():
            r = fitz.Rect(d["rect"])
            if r.is_empty and r.width < 0.5 and r.height < 0.5:
                continue
            if r.width > 0.6 * W or r.height > 0.6 * page.rect.height:
                continue  # 쪽 테두리·전체 폭 구분선·큰 배경
            if (r.height < 1.5 and r.width > 40) or (r.width < 1.5 and r.height > 40):
                continue  # 표 괘선·밑줄·세로 구분선 (그림 테두리 한 변도 여기서 빠지지만 그림 안쪽 선이 남는다)
            if r.width < 1.0 and r.height < 1.0:
                continue
            out.append(r)
    except Exception:  # noqa: BLE001
        return []
    return out


def _vector_clamp_right(u, right: float, vec_rects: list) -> float:
    """원문 글 오른쪽 끝 뒤에서 시작하는 벡터 그림이 이 글의 줄 높이(+아래 한 줄)에 걸치면 그림 앞까지로 줄인다.
    원문 폭보다 좁게는 줄이지 않는다. 그림 조각이 3개 이상 모인 곳만 그림으로 본다(글머리 기호·밑줄 한 개는 제외)."""
    if not vec_rects or right <= u.rect.x1 + 2:
        return right
    # 그림 안의 지시 라벨(PACKING RING, (KEY 12) 등)·표 머리글은 대상이 아니다: 문장형 글(소문자 낱말 3개 이상)만.
    if len(re.findall(r"\b[a-z]{2,}\b", u.text)) < 3:
        return right
    y0, y1 = u.rect.y0 + 0.5, u.rect.y1 - 0.5  # 이 글 줄 높이만 (아래 표·로고까지 보면 멀쩡한 글을 줄인다)
    # 글 왼쪽에도 그림 조각이 붙어 있으면 그림 속 글(설명선 라벨)로 본다.
    if sum(1 for r in vec_rects if r.x1 <= u.rect.x0 + 1 and r.x1 >= u.rect.x0 - 60
           and r.y1 > y0 and r.y0 < y1) >= 3:
        return right
    # 글 끝에 바로 붙은 선(설명선 지시선)은 그림 시작이 아니다: 글 끝에서 4pt 이상 떨어진 조각만.
    band = [r for r in vec_rects if r.x0 >= u.rect.x1 + 4 and r.x0 < right and r.y1 > y0 and r.y0 < y1]
    # 그림 틀(테두리 상자, 가로·세로 30pt 이상) 하나만으로도 그림 시작으로 본다 ('Fig. 02' 틀 - 0028 13쪽)
    frames = [r for r in band if r.width >= 30 and r.height >= 30 and r.height >= 2.5 * max(u.size, 4.0)]
    if frames:
        return max(u.rect.x1, min(right, min(r.x0 for r in frames) - 3))
    xs = sorted(r.x0 for r in band)
    if len(xs) < 3:
        return right
    x = xs[0]
    if sum(1 for v in xs if v <= x + 40) < 3:  # 홀로 떨어진 조각 하나는 그림이 아니다 → 다음 묶음
        for k in range(1, len(xs)):
            if sum(1 for v in xs[k:] if v <= xs[k] + 40) >= 3:
                x = xs[k]
                break
        else:
            return right
    # 그 묶음이 그림 크기여야 한다: 걸친 조각들을 합친 높이가 글자 2줄 이상 (윤곽선으로 그린 글자·작은 기호 제외)
    grp = [r for r in vec_rects if x - 0.5 <= r.x0 <= x + 40 and r.y1 > y0 and r.y0 < y1]
    if grp and max(r.y1 for r in grp) - min(r.y0 for r in grp) < 2.0 * max(u.size, 4.0):
        return right
    return max(u.rect.x1, min(right, x - 3))


def free_span(u: Unit, units: list[Unit], vedges, page_rect) -> tuple[float, float]:
    """유닛이 가로로 사용할 수 있는 한계 (left, right)."""
    cy = (u.rect.y0 + u.rect.y1) / 2
    left, right = page_rect.x0 + 12, page_rect.x1 - 12
    for x, y0, y1 in vedges:
        if y0 + 0.5 < cy < y1 - 0.5:
            if x >= u.rect.x1 - 0.5:
                right = min(right, x - 2)
            elif x <= u.rect.x0 + 0.5:
                left = max(left, x + 2)
    for o in units:
        if o is u:
            continue
        ov = min(o.rect.y1, u.rect.y1) - max(o.rect.y0, u.rect.y0)
        if ov > 0.3 * min(o.rect.height, u.rect.height):
            if o.rect.x0 >= u.rect.x1 - 0.5:
                right = min(right, o.rect.x0 - 3)
            elif o.rect.x1 <= u.rect.x0 + 0.5:
                left = max(left, o.rect.x1 + 3)
    if u.cell is not None:
        left = max(left, u.cell.x0 + 1.5)
        right = min(right, u.cell.x1 - 1.5)
    return min(left, u.rect.x0), max(right, u.rect.x1)


class InkMap:
    """스캔 페이지의 잉크(글자·그림·로고·선) 지도. 스캔 쪽에는 벡터 도형이 없어서 번역문이 옆의 로고/그림 위로
    번지는지 알 수 없다 → 원본 이미지를 저해상도로 그려 배경과 다른 점이 있는 곳을 '막힌 곳'으로 본다."""
    DPI = 100

    def __init__(self, page):
        pix = page.get_pixmap(dpi=self.DPI, colorspace=fitz.csGRAY, alpha=False)
        self.w, self.h = pix.width, pix.height
        self.buf = pix.samples
        self.k = self.DPI / 72.0
        self.x0, self.y0 = page.rect.x0, page.rect.y0

    def _px(self, x: float, y: float) -> tuple[int, int]:
        return int((x - self.x0) * self.k), int((y - self.y0) * self.k)

    def _dark_cols(self, r: "fitz.Rect", bg: int) -> list[int]:
        a, b = self._px(r.x0, r.y0)
        c, d = self._px(r.x1, r.y1)
        a, b, c, d = max(0, a), max(0, b), min(self.w, c), min(self.h, d)
        cols = []
        for x in range(a, c):
            n = 0
            for y in range(b, d):
                if abs(self.buf[y * self.w + x] - bg) > 70:
                    n += 1
                    if n >= 2:
                        cols.append(x)
                        break
        return cols

    def free_right(self, u: "Unit", right: float, bgv: int) -> float:
        """u 의 오른쪽 끝부터 right 사이에서 처음 잉크가 나오는 x (없으면 right). 글자 끝 1pt 는 자기 글자로 본다."""
        if right <= u.rect.x1 + 1.5:
            return right
        cols = self._dark_cols(fitz.Rect(u.rect.x1 + 1.0, u.rect.y0 + 0.15 * u.size, right, u.rect.y1 - 0.1 * u.size), bgv)
        if not cols:
            return right
        return max(u.rect.x1, self.x0 + cols[0] / self.k - 0.35 * u.size)

    def free_left(self, u: "Unit", left: float, bgv: int) -> float:
        if left >= u.rect.x0 - 1.5:
            return left
        cols = self._dark_cols(fitz.Rect(left, u.rect.y0 + 0.15 * u.size, u.rect.x0 - 1.0, u.rect.y1 - 0.1 * u.size), bgv)
        if not cols:
            return left
        return min(u.rect.x0, self.x0 + (cols[-1] + 1) / self.k + 0.35 * u.size)

    def free_bottom(self, u: "Unit", x0: float, x1: float, bottom: float, bgv: int) -> float:
        """u 아래(x0~x1)에서 처음 잉크가 나오는 y (없으면 bottom)."""
        if bottom <= u.rect.y1 + 1.0:
            return bottom
        a, b = self._px(x0, u.rect.y1 + 1.0)
        c, d = self._px(x1, bottom)
        a, b, c, d = max(0, a), max(0, b), min(self.w, c), min(self.h, d)
        for y in range(b, d):
            row = self.buf[y * self.w + a:y * self.w + c]
            if sum(1 for v in row if abs(v - bgv) > 70) >= 2:
                return max(u.rect.y1, self.y0 + y / self.k - 0.2 * u.size)
        return bottom


def free_bottom(u: Unit, units: list[Unit], hedges, page_rect, left: float, right: float) -> float:
    """유닛이 아래로 늘어날 수 있는 한계 y. 셀 안이면 셀 바닥까지, 아니면 최대 1줄."""
    bottom = page_rect.y1 - 10
    if u.cell is not None:
        bottom = min(bottom, u.cell.y1 - 1.5)
    for o in units:
        if o is u:
            continue
        # 줄 간격이 좁으면 위아래 글자 상자가 1~2pt 겹친다 → 윗변이 내 높이의 절반 아래면 '아래 줄'
        if o.rect.y0 > u.rect.y0 + 0.5 * u.rect.height and o.rect.x1 > left and o.rect.x0 < right:
            bottom = min(bottom, max(o.rect.y0 - 0.5, u.rect.y1))
    for y, xa, xb in hedges:
        if y >= u.rect.y1 - 0.3 and xb > left and xa < right:
            bottom = min(bottom, y - 1.5)
    if u.cell is None:
        bottom = min(bottom, u.rect.y1 + u.size * LINE_H * 1.05)
    return max(bottom, u.rect.y1)


def _tj_arrays(st: bytes) -> list:
    """내용 스트림의 TJ 배열들: [(배열 시작, 끝, 글자 부분들(bytes) 튜플, 숫자 목록)]"""
    out = []
    i, n = 0, len(st)
    while True:
        i = st.find(b"[", i)
        if i < 0:
            break
        j, strs, nums, cur, ok = i + 1, [], [], b"", True
        while j < n:
            c = st[j:j + 1]
            if c == b"(":
                depth, k = 1, j + 1
                while k < n and depth:
                    ch = st[k:k + 1]
                    if ch == b"\\":
                        k += 2
                        continue
                    depth += 1 if ch == b"(" else (-1 if ch == b")" else 0)
                    k += 1
                strs.append(st[j:k])
                j = k
            elif c == b"<":
                k = st.find(b">", j)
                if k < 0:
                    ok = False
                    break
                strs.append(st[j:k + 1])
                j = k + 1
            elif c == b"]":
                break
            elif c in b"+-.0123456789":
                m = re.match(rb"[+-]?(?:\d+\.?\d*|\.\d+)", st[j:])
                if not m:
                    ok = False
                    break
                nums.append((len(strs), float(m.group(0)), j, j + m.end()))
                j += m.end()
            elif c in b" \t\r\n":
                j += 1
            else:
                ok = False
                break
        if ok and j < n and re.match(rb"\]\s*TJ", st[j:j + 8]):
            out.append((i, j + 1, tuple(strs), nums))
            i = j + 1
        else:
            i += 1
    return out


def _page_form_calls(page) -> list:
    """쪽 내용에서 차례로 불러 쓰는 그림 묶음(Form XObject): [(이름, xref)]"""
    doc = page.parent
    try:
        res = dict((n, x) for x, n, inv, _b in page.get_xobjects() if inv == 0)
        st = b"".join(doc.xref_stream(x) or b"" for x in page.get_contents())
    except Exception:  # noqa: BLE001
        return []
    out = []
    for m in re.finditer(rb"/([^\s/<>\[\]()]+)\s+Do\b", st):
        n = m.group(1).decode("latin1")
        if n in res:
            out.append((n, res[n]))
    return out


def _restore_untouched_forms(page, forms0: list, red_rects: list, kw: Optional[dict] = None) -> int:
    """지울 글자가 없던 그림 묶음(Form XObject)은 지우기 전 원래 것으로 되돌린다.
    MuPDF 의 지우기 처리는 쪽 안의 모든 그림 묶음 내용을 다시 쓰면서(sanitize) 일부 채움 도형을 빠뜨린다:
    분해도 일부를 가리던 흰 가림판(짝수-홀수 채움 다각형)이 사라져 숨겨 둔 부품 그림과 겹친 번호가 드러났다
    (STG 0008-0010 Oil cleaning OIC 매뉴얼 12.7.2 'Installing the ball bearing' 그림, 원본 250쪽 등).
    묶음을 하나씩 원래 것으로 바꿔 보고, 지울 자리에 글자가 다시 나타나지 않을 때만 되돌린다. 반환: 되돌린 수"""
    doc = page.parent
    forms1 = _page_form_calls(page)
    if len(forms1) != len(forms0):
        return 0
    kw = kw or {}
    text_on = kw.get("text", 0) != getattr(fitz, "PDF_REDACT_TEXT_NONE", 1)
    gfx_on = kw.get("graphics", 0) != getattr(fitz, "PDF_REDACT_LINE_ART_NONE", 0)
    img_on = kw.get("images", 0) != getattr(fitz, "PDF_REDACT_IMAGE_NONE", 0)

    covered_only = kw.get("graphics", 0) == getattr(fitz, "PDF_REDACT_LINE_ART_REMOVE_IF_COVERED", 1)

    def hits(rects) -> int:
        return sum(1 for b in rects if any(b.intersects(r) for r in red_rects))

    def covered(rects) -> int:
        # '덮이면 지우기': 지울 상자 안에 통째로 든 도형만 지워진다 (분해도를 가리는 큰 흰 가림판은 해당 없음)
        return sum(1 for b in rects if any((r + (-0.5, -0.5, 0.5, 0.5)).contains(b) for r in red_rects))

    def red_words():
        # 지울 자리에 남은 것(글자·도형·그림) 수: 묶음을 되돌렸을 때 늘어나면 그 묶음에 지울 것이 있었다
        # (글자만 지우는 처리뿐 아니라 아이콘·밑줄 도형을 지우는 처리도 - 그때도 MuPDF 가 모든 묶음을 다시 써서
        #  번호 글자 테두리 굵기(2 Tr 의 선 굵기 0.0635)가 빠져 그림 번호가 까만 덩어리가 되고 흰 가림판이 사라졌다,
        #  STG 0008-0010 OIC 매뉴얼 250·253쪽)
        try:
            n = 0
            if text_on or not (gfx_on or img_on):
                n += hits([fitz.Rect(w[:4]) for w in page.get_text("words")])
            if gfx_on:
                drs = [fitz.Rect(d["rect"]) for d in page.get_cdrawings()]
                n += covered(drs) if covered_only else hits(drs)
            if img_on:
                n += hits([fitz.Rect(i["bbox"]) for i in page.get_image_info()])
            return n
        except Exception:  # noqa: BLE001
            return -1
    try:
        kind, res = doc.xref_get_key(page.xref, "Resources")
        holder = int(res.split()[0]) if kind == "xref" else page.xref
        key = "XObject/{}" if kind == "xref" else "Resources/XObject/{}"
    except Exception:  # noqa: BLE001
        return 0
    base = red_words()
    if base < 0:
        return 0
    pairs = []
    done = set()
    for (n0, x0), (n1, x1) in zip(forms0, forms1):
        if x0 == x1 or n1 in done:
            continue
        done.add(n1)
        pairs.append((n1, x0, x1))

    def put(group, old: bool) -> bool:
        try:
            for n1, x0, x1 in group:
                doc.xref_set_key(holder, key.format(n1), f"{x0 if old else x1} 0 R")
            return True
        except Exception:  # noqa: BLE001
            return False

    # 묶음 여럿을 한꺼번에 되돌려 보고, 지울 자리에 무언가 다시 나타날 때만 반으로 나눠 다시 본다
    # (도형이 수천 개인 쪽에서 묶음마다 도형 목록을 다시 읽으면 매우 느리다 - STG 0008-0010 KTR 310쪽)
    def trial(group) -> int:
        if not group:
            return 0
        if not put(group, True):
            put(group, False)
            return 0
        if red_words() <= base:
            return len(group)
        put(group, False)  # 이 묶음들 가운데 지울 것이 있던 묶음이 있다 → 새 것 그대로 두고 나눠서 다시
        if len(group) == 1:
            return 0
        h = len(group) // 2
        return trial(group[:h]) + trial(group[h:])
    return trial(pairs)


def redact_keep_tj(page, **kw):
    """page.apply_redactions + 가로 배율(Tz) 글자 줄의 간격 보정값 되돌리기.
    MuPDF 의 지우기 처리는 '98.1659 Tz' 처럼 가로 배율이 걸린 글자 줄의 TJ 간격 값('[(32)-3738.7(52)…]TJ')을
    배율의 제곱만큼(0.964배) 줄여 다시 쓴다 → 지우지 않은 원문 숫자(표 머리글 '32 52 63 … 270')가 칸마다
    조금씩 왼쪽으로 밀려 마지막 열은 4~8pt 어긋났다 (0043 AVS 'TECHNICAL DATA' 표).
    지우기 전 TJ 배열을 기억해 두고, 글자는 그대로인데 간격 값만 모두 같은 비율로 바뀐 배열은 원래 값으로 되돌린다.
    (MuPDF 판에 따라 이 문제가 없으면 바뀐 배열이 없어 아무것도 하지 않는다)"""
    doc = page.parent
    before = []
    try:
        for x in page.get_contents():
            st = doc.xref_stream(x) or b""
            if re.search(rb"\bTz\b", st):
                before.append(st)
    except Exception:  # noqa: BLE001
        before = []
    forms0 = _page_form_calls(page)
    try:
        red_rects = [fitz.Rect(a.rect) for a in page.annots(types=[fitz.PDF_ANNOT_REDACT])]
    except Exception:  # noqa: BLE001
        red_rects = []
    page.apply_redactions(**kw)
    # (밑줄·아이콘 도형·그림을 지우는 처리도: 되돌린 묶음 때문에 지울 자리의 도형·그림이 늘면 그 묶음은 새 것 그대로)
    if forms0 and red_rects:
        _restore_untouched_forms(page, forms0, red_rects, kw)
    if not before:
        return
    try:
        orig: dict = {}
        for st in before:
            for _a, _b, strs, nums in _tj_arrays(st):
                orig.setdefault(strs, []).append([v for _k, v, _s, _e in nums])
        for x in page.get_contents():
            st = doc.xref_stream(x) or b""
            arrs = _tj_arrays(st)
            if not arrs:
                continue
            edits = []
            for _a, _b, strs, nums in arrs:
                cand = orig.get(strs)
                if not cand or not nums:
                    continue
                cur = [v for _k, v, _s, _e in nums]
                for ov in cand:
                    if len(ov) != len(cur) or all(abs(a - b) < 1e-3 for a, b in zip(ov, cur)):
                        continue
                    rs = [c / o for c, o in zip(cur, ov) if abs(o) > 1.0]
                    if rs and max(rs) - min(rs) < 2e-3 and 0.5 < rs[0] < 2.0 and abs(rs[0] - 1.0) > 1e-3 and all(
                            abs(o) > 1.0 or abs(c - o) < 0.5 for c, o in zip(cur, ov)):
                        edits += [(s0, e0, ov[i]) for i, (_k, _v, s0, e0) in enumerate(nums)]
                        break
            if not edits:
                continue
            parts, last = [], 0
            for s0, e0, v in sorted(edits):
                parts.append(st[last:s0])
                parts.append(_fmt_num(v))
                last = e0
            parts.append(st[last:])
            doc.update_stream(x, b"".join(parts))
    except Exception:  # noqa: BLE001
        pass


def apply_redactions(page, whiteout: bool):
    redact_keep_tj(page, **_redact_kw(page, whiteout))


def detach_annotations(doc) -> dict:
    """모든 페이지의 주석(Bluebeam Markup, 스탬프, 서명, 링크, 양식)을 잠시 떼어 둔다.
    - 리댁션(원문 글자 지우기)은 겹치는 주석을 함께 지워 버린다 → 떼어 두면 지워지지 않는다
    - 주석 안의 글자(스탬프 문구, 글상자)를 본문으로 잘못 읽어 번역하지 않는다
    restore_annotations 로 저장 직전에 그대로 다시 붙인다. 반환: {페이지 번호: 원래 /Annots 값}"""
    stash: dict[int, str] = {}
    for pno in range(len(doc)):
        try:
            xref = doc.page_xref(pno)
            kind, val = doc.xref_get_key(xref, "Annots")
            if kind != "null" and val and val != "null":
                stash[pno] = val
                doc.xref_set_key(xref, "Annots", "null")
        except Exception:  # noqa: BLE001
            continue
    return stash


_KO_FONT_RE = re.compile(r"Nanum|Malgun|Gulim|Batang|Dotum|Gungsuh|맑은|굴림|돋움|바탕|궁서", re.I)


def _saturated(c) -> bool:
    try:
        return c is not None and len(c) >= 3 and (max(c[:3]) - min(c[:3])) >= 0.5
    except TypeError:
        return False


_DOC_BODY_FAMS: dict = {}


def _doc_body_font_families(doc, fam) -> set:
    """문서 전체에서 검정(본문) 글자에 쓰인 한글 글꼴 계열 (문서마다 한 번만 계산)"""
    key = (id(doc), getattr(doc, "name", ""), len(doc))
    if key in _DOC_BODY_FAMS:
        return _DOC_BODY_FAMS[key]
    fams: set = set()
    for pg in doc:
        try:
            for t in pg.get_texttrace():
                f = t.get("font", "")
                if _KO_FONT_RE.search(f) and not _saturated(t.get("color")) and \
                        sum(1 for c in t["chars"] if chr(c[0]).isalnum()) >= 3:
                    fams.add(fam(f))
        except Exception:  # noqa: BLE001
            continue
    if len(_DOC_BODY_FAMS) > 20:
        _DOC_BODY_FAMS.clear()
    _DOC_BODY_FAMS[key] = fams
    return fams


def flattened_markup(page) -> dict:
    """페이지 내용에 '평면화'되어 박힌 검토 마크업 (주석이 아니라 지울 수 없던 것):
    영어 문서에 한글 글꼴(NanumGothic 등)·빨강/파랑 글자로 쓴 검토 의견('Please apply minor comments in rev.0',
    날짜 '2025-07-23')을 기준으로, 그 앞뒤에 이어 그려진 색 상자(노란 바탕·빨간 테두리)·빨간 네모·작은 서명 그림까지.
    (번역문은 한글이 들어 있으므로 기준 글자로 잡히지 않는다 - 다시 번역하는 파일도 안전)
    반환: {"text": [Rect], "fill": [Rect], "stroke": [Rect], "image": [Rect]}"""
    out = {"text": [], "fill": [], "stroke": [], "image": [], "strings": [], "fonts": []}
    try:
        trace = page.get_texttrace()
    except Exception:  # noqa: BLE001
        return out
    def fam(f):  # 글꼴 계열 (굵기 표시 제외): 'MalgunGothicBold' → 'malgungothic'
        return re.sub(r"[-,]?(?:bold|italic|regular|light|medium|semibold)$", "", (f or "").lower())

    # 이 페이지에서 검정(본문) 글자에 쓰인 글꼴 계열: 한국 업체가 만든 영어 문서는 본문도 한글 글꼴(BatangChe,
    # Malgun Gothic)이고 빨간 주의 문구도 같은 글꼴이다 → 그런 글꼴의 색 글자는 검토 의견이 아니라 문서 내용
    body_fams = {fam(t.get("font")) for t in trace if not _saturated(t.get("color"))
                 and any(chr(c[0]).isalnum() for c in t["chars"])}
    cand = {fam(t.get("font")) for t in trace if _KO_FONT_RE.search(t.get("font", "")) and _saturated(t.get("color"))}
    if not cand - body_fams:
        return out
    body_fams |= _doc_body_font_families(page.parent, fam)  # 문서 다른 쪽 본문에 쓰인 글꼴도 문서 글꼴
    anchors = [t for t in trace if _KO_FONT_RE.search(t.get("font", "")) and _saturated(t.get("color"))
               and fam(t.get("font")) not in body_fams
               and not any(0xAC00 <= c[0] <= 0xD7A3 or 0x3130 <= c[0] <= 0x318F for c in t["chars"])
               and any(chr(c[0]).isalnum() for c in t["chars"])]
    if not anchors:
        return out
    fonts = {t.get("font", "") for t in anchors}
    # 그 글꼴이 이 페이지에서 '색 글자 의견'에만 쓰였을 때만 글꼴째 지울 수 있다 (문서 본문에 같은 글꼴이 있으면 안 지움)
    out["fonts"] = sorted(f for f in fonts if all(
        _saturated(t.get("color")) and not any(0xAC00 <= c[0] <= 0xD7A3 for c in t["chars"])
        for t in trace if t.get("font", "") == f))
    out["strings"] = sorted({"".join(chr(c[0]) for c in t["chars"]) for t in trace
                             if t.get("font", "") in fonts and _saturated(t.get("color"))})
    try:
        log = page.get_bboxlog()
        draws = {d_.get("seqno"): d_ for d_ in page.get_drawings()}
    except Exception:  # noqa: BLE001
        return out
    texts = {t.get("seqno"): t for t in trace}
    area = abs(page.rect)

    def markup_like(i: int, back: bool = False) -> bool:
        kind, r = log[i][0], fitz.Rect(log[i][1])
        if back and "image" in kind:
            return False  # 그림은 의견 글 '뒤'에 붙은 것(서명)만 - 앞쪽의 로고·인증 마크는 문서 원래 그림
        if "text" in kind:
            # 검토자 글꼴(한글 글꼴)의 색 글자만: 데이터시트 자체의 빨간 글자(개정 표시 등)는 문서 내용
            t = texts.get(i)
            return t is not None and _saturated(t.get("color")) and bool(_KO_FONT_RE.search(t.get("font", "")))
        if "path" in kind:
            d_ = draws.get(i)
            return d_ is not None and abs(r) < 0.1 * area and (_saturated(d_.get("fill")) or _saturated(d_.get("color")))
        if "image" in kind:
            return r.width <= 120 and r.height <= 60
        return False

    seqs = set()
    for t in anchors:
        i = t.get("seqno")
        if i is None or not (0 <= i < len(log)):
            continue
        seqs.add(i)
        j = i - 1
        while j >= 0 and markup_like(j, back=True):
            seqs.add(j)
            j -= 1
        j = i + 1
        while j < len(log) and markup_like(j):
            seqs.add(j)
            j += 1
    # 도형은 의견 글자에 닿아 있거나(의견 상자·테두리, 거기서 이어진 지시선) 작은 표시(승인 네모)만 -
    # 같은 순서 구간에 있어도 멀리 떨어진 큰 색 도형은 문서 원래 그림으로 본다
    keep_rects = [fitz.Rect(log[i][1]) for i in seqs if "text" in log[i][0]]
    paths = [i for i in sorted(seqs) if "path" in log[i][0]]
    chosen: set = set()
    grown = True
    while grown:
        grown = False
        for i in paths:
            if i in chosen:
                continue
            r = fitz.Rect(log[i][1])
            near = any((r + (-3, -3, 3, 3)).intersects(q) for q in keep_rects)
            if near or (r.width <= 25 and r.height <= 25):
                chosen.add(i)
                keep_rects.append(r)
                grown = True
    for i in sorted(seqs):
        kind, r = log[i][0], fitz.Rect(log[i][1])
        if "text" in kind:
            out["text"].append(r)
        elif "image" in kind:
            out["image"].append(r)
        elif "path" in kind and i in chosen:
            d_ = draws.get(i) or {}
            out["fill" if d_.get("fill") is not None else "stroke"].append(r)
    return out


def _drop_font_text_blocks(page, basefonts: list) -> int:
    """basefonts 글꼴만 쓰는 글자 묶음(BT…ET)을 페이지(와 그 안의 Form XObject) 명령에서 지운다. 반환: 지운 묶음 수"""
    doc = page.parent
    try:
        fl = page.get_fonts(full=True)
    except Exception:  # noqa: BLE001
        return 0
    want = {b for b in basefonts if b}
    names: dict = {}  # 참조 객체 xref(0=페이지) → 그 글꼴의 리소스 이름들
    for f in fl:
        base = re.sub(r"^[A-Z]{6}\+", "", f[3] or "")
        if base in want:
            names.setdefault(f[6] if len(f) > 6 else 0, set()).add(f[4].encode("latin-1", "ignore"))
    if not names:
        return 0
    targets = []
    for ref, nm in names.items():
        xs = page.get_contents() if not ref or ref == page.xref else [ref]
        for x in xs:
            targets.append((x, nm))
    dropped = 0
    for x, nm in targets:
        try:
            st = doc.xref_stream(x) or b""
        except Exception:  # noqa: BLE001
            continue
        if re.search(rb"\bBI\b", st):
            continue
        toks = [(m.group(0), m.start(), m.end()) for m in _CS_TOKEN_RE.finditer(st)]
        out, last, cur, stack, i = [], 0, None, [], 0
        while i < len(toks):
            tok, a0, a1 = toks[i]
            if tok == b"q":
                stack.append(cur)
            elif tok == b"Q":
                cur = stack.pop() if stack else cur
            elif tok == b"Tf" and i >= 2:
                cur = toks[i - 2][0].lstrip(b"/")
            elif tok == b"BT":
                j, used = i + 1, []
                f_ = cur
                while j < len(toks) and toks[j][0] != b"ET":
                    if toks[j][0] == b"Tf" and j >= 2:
                        f_ = toks[j - 2][0].lstrip(b"/")
                        used.append(f_)
                    elif toks[j][0] in (b"Tj", b"TJ", b"'", b'"'):
                        used.append(f_)
                    j += 1
                shows = [u_ for u_ in used if u_ is not None]
                cur = f_
                if shows and all(u_ in nm for u_ in shows) and j < len(toks):
                    out.append(st[last:a0])
                    last = toks[j][2]
                    dropped += 1
                i = j + 1
                continue
            i += 1
        if out:
            out.append(st[last:])
            try:
                doc.update_stream(x, b"".join(out))
            except Exception:  # noqa: BLE001
                pass
    return dropped


def remove_flattened_markup(page, mk: dict) -> int:
    """flattened_markup() 로 찾은 평면화 마크업을 지운다 (글자 → 도형 → 그림 순, 각자 자기 자리만)."""
    if not mk or not any(mk.values()) or not hasattr(fitz, "PDF_REDACT_TEXT_NONE"):
        return 0
    n = 0
    normalize_tiny_text_matrix(page)  # 지우기 처리가 남은 글자 간격을 흐트러뜨리지 않게
    base = _redact_kw(page)
    if mk.get("fonts"):
        # 글자는 영역으로 지우지 않는다(의견 상자가 표 글자 위에 겹쳐 있으면 표 글자까지 지워진다) →
        # 의견에만 쓰인 글꼴로 쓴 글자 묶음(BT…ET)만 페이지 명령에서 뺀다
        n += _drop_font_text_blocks(page, mk["fonts"])
    if mk["fill"] or mk["stroke"]:
        kw = dict(base, text=fitz.PDF_REDACT_TEXT_NONE,
                  graphics=getattr(fitz, "PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED", 2))
        for r in mk["fill"]:  # 채운 도형: 가운데 한 점 (그 점을 지나는 다른 선은 없다)
            c = (r.tl + r.br) / 2
            page.add_redact_annot(fitz.Rect(c.x - 0.15, c.y - 0.15, c.x + 0.15, c.y + 0.15), fill=False)
        for r in mk["stroke"]:  # 테두리: 네 변 위의 점
            cx, cy = (r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2
            for px, py in ((cx, r.y0 + 0.4), (cx, r.y1 - 0.4), (r.x0 + 0.4, cy), (r.x1 - 0.4, cy)):
                page.add_redact_annot(fitz.Rect(px - 0.15, py - 0.15, px + 0.15, py + 0.15), fill=False)
        redact_keep_tj(page, **kw)
        n += len(mk["fill"]) + len(mk["stroke"])
    if mk["image"]:
        kw = dict(base, text=fitz.PDF_REDACT_TEXT_NONE, images=getattr(fitz, "PDF_REDACT_IMAGE_REMOVE", 1))
        for r in mk["image"]:
            c = (r.tl + r.br) / 2
            page.add_redact_annot(fitz.Rect(c.x - 0.5, c.y - 0.5, c.x + 0.5, c.y + 0.5), fill=False)
        redact_keep_tj(page, **kw)
        n += len(mk["image"])
    return n


def strip_markup_annotations(doc) -> int:
    """마크업 주석(Bluebeam 마크업·스탬프·메모·도형·밑줄 등)만 지운다. 링크(목차·상호참조)와 양식 입력란은 남긴다.
    반환: 지운 개수."""
    keep = {getattr(fitz, "PDF_ANNOT_LINK", 1), getattr(fitz, "PDF_ANNOT_WIDGET", 19)}
    n = 0
    for page in doc:
        try:
            for a in list(page.annots() or []):
                if a.type[0] not in keep:
                    page.delete_annot(a)
                    n += 1
        except Exception:  # noqa: BLE001
            continue
    return n


def restore_annotations(doc, stash: dict) -> None:
    for pno, val in stash.items():
        try:
            doc.xref_set_key(doc.page_xref(pno), "Annots", val)
        except Exception as e:  # noqa: BLE001
            print(f"  ! p.{pno + 1} 주석 복원 실패: {e}", file=sys.stderr)


def _obstacle_limit(u: Unit, full: Optional[float] = None):
    """줄 번호·글자 크기 → 그 줄에서 아이콘을 피해 쓸 자리 (시작 오프셋, 폭). 막힌 곳 없으면 None.
    아이콘 앞 공간이 넉넉하면 아이콘 앞까지, 좁으면('Press [아이콘] to select …') 아이콘 뒤에서 시작한다.
    _place_lines 와 같은 줄 위치를 쓴다."""
    def first_base(size: float) -> float:
        asc = (u.origin_y - u.rect.y0) / u.size if u.size else 0.85
        asc = min(max(asc, 0.7), 1.0)
        if u.size and not u.rotated and u.origin_y > u.rect.y0:
            return _ink(u).y0 + 0.78 * size
        return u.rect.y0 + asc * size

    def lim(k: int, size: float, width: Optional[float] = None):
        W = width if width is not None else (full if full is not None else u.rect.width)
        base = first_base(size) + k * size * LINE_H
        h = u.hang
        xs = u.rect.x0 + ((h if k else 0.0) if h >= 0 else (-h if k == 0 else 0.0))
        obs = sorted((r for r in u.obstacles if r.y1 > base - 0.8 * size and r.y0 < base + 0.25 * size
                      and r.x1 > xs and r.x0 < xs + W), key=lambda r: r.x0)
        if not obs:
            return None
        pad = 0.25 * size
        start, end = 0.0, W
        trail = set(getattr(u, "_trail_refs", []))
        for r in obs:
            before = r.x0 - xs - pad - start
            if before >= max(0.35 * W, 4.0 * size) or (tuple(r) in trail and before >= 2.0 * size):
                # (문장 끝 쪽 참조 '[책 아이콘] 21' 은 번역문이 그 앞에서 끝나야 한다 - 뒤로 넘어가 쓰지 않는다)
                end = min(end, r.x0 - xs - pad)
                break
            start = max(start, r.x1 - xs + pad)  # 아이콘 앞이 좁다 → 아이콘 뒤에서 시작
        return (start, max(0.0, end - start))
    return lim


def _place_lines(u: Unit, font, size: float, lines: list[str]):
    """줄별 위치 계산. 반환: (placed[(x, y, 줄)], 차지 영역, 줄 목록)"""
    asc = (u.origin_y - u.rect.y0) / u.size if u.size else 0.85
    asc = min(max(asc, 0.7), 1.0)
    if u.size and not u.rotated and u.origin_y > u.rect.y0:
        y = _ink(u).y0 + 0.78 * size  # 원래 글자 윗선에 맞춤 (원래 크기면 원래 기준선과 같음)
        if len(lines) == 1 and len(u.lines or []) <= 1 and size < u.size and not u.leader:
            # 한 줄 → 한 줄: 작아진 글자를 윗선에 맞추면 같은 줄의 다른 글(표의 값, 원문 유지 글)보다 떠 보인다
            # → 원래 기준선에 맞춘다 (글자가 원래 칸 위로 나가지 않는 범위에서)
            y = max(y, min(u.origin_y, u.rect.y1 - 0.2 * size))
        elif lines and size < u.size - 0.3 and not u.leader and u.cell is None:
            # 여러 줄 문단도 첫 줄은 원래 기준선에 맞춘다: 윗선에 맞추면 작아진 만큼(80% 면 약 1.5~3pt) 떠서
            # 왼쪽에 원문 그대로 남은 글머리 기호(-)와 높이가 어긋났다 (0357 보일러 정비 매뉴얼, 사용자 지적).
            # 마지막 줄이 원래 문단 상자 밑을 넘지 않는 만큼만 내린다
            need = (len(lines) - 1) * size * LINE_H + 0.28 * size
            y = max(y, min(u.origin_y, u.rect.y1 - need))
    else:
        y = u.rect.y0 + asc * size
    placed = []
    area = None
    if (u.leader and lines and u.align == "left" and len(u.lines or []) == 2 and len(lines) == 1
            and getattr(u, "_left_mate", False) and " " in lines[0].strip()):
        # 장 번호가 왼쪽에 있는 두 줄 목차 항목('3  Incoming acceptance and' / 'product identification …… 9'):
        # 번역문도 두 줄로 나눠 둘째 줄 끝 점선이 원래 쪽번호까지 이어지게 한다
        ws = lines[0].split()
        best = min(range(1, len(ws)), key=lambda i: abs(len(" ".join(ws[:i])) - len(" ".join(ws[i:]))))
        lines = [" ".join(ws[:best]), " ".join(ws[best:])]
    if u.leader and lines and u.align == "left":
        # 목차: 한글 제목 뒤를 원래 점선 끝(쪽번호 앞)까지 점으로 채운다
        nr = getattr(u, "_num_rect", None)
        # 쪽번호 원래 글자를 남길 수 있으면 다시 그리지 않고 점선을 그 바로 앞에서 끝낸다
        # (번호가 따로 저장된 줄과 같은 글꼴·크기·위치 → 목차 번호 열이 한 줄로 맞는다)
        num = "" if nr is not None else ((" " + u.leader_num) if u.leader_num else "")
        x_lim = (nr.x0 - 0.3 * size) if nr is not None else u.rect.x1
        x_end = u.rect.x0 + font.text_length(lines[-1], fontsize=size)
        ch = getattr(u, "leader_ch", ".") or "."  # 원문이 줄표 선('-----')이면 줄표로 채운다
        dot = font.text_length(ch, fontsize=size) or 1.0
        n = int((x_lim - x_end - font.text_length(num, fontsize=size) - dot) / dot)
        if n >= 3:
            lines = lines[:-1] + [lines[-1] + " " + ch * (n - 1) + num]
        elif num:
            lines = lines[:-1] + [lines[-1] + num]
        src = u.lines or []
        if len(src) > len(lines) and len(src[-1]) >= 5 and not getattr(u, "_left_mate", False):
            # 두 줄 목차 항목('iTHERM ModuLine - thermometer for general' / 'applications …… 3')이 번역문 한 줄에
            # 들어가면 쪽번호가 남는 원래 마지막 줄에 쓴다 (점선이 번호까지 이어지게)
            y = src[-1][4] - (len(lines) - 1) * size * LINE_H
    for k, ln in enumerate(lines):
        tw = font.text_length(ln, fontsize=size)
        if u.align == "center":
            x = u.rect.x0 + (u.rect.width - tw) / 2
        elif u.align == "right":
            x = u.rect.x1 - tw
        else:
            h = 0.0 if u.leader else u.hang
            x = u.rect.x0 + ((h if k else 0.0) if h >= 0 else (-h if k == 0 else 0.0))
            if u.obstacles and getattr(u, "_lim", None) is not None:
                lim = u._lim(k, size)
                if lim is not None:
                    x += lim[0]  # 아이콘 뒤에서 시작하는 줄
        if ln:
            placed.append((x, y, ln))
            r = fitz.Rect(x, y - asc * size, x + tw, y + 0.28 * size)
            area = r if area is None else (area | r)
        y += size * LINE_H
    return placed, (area if area is not None else fitz.Rect(u.rect)), lines


def _ink(o: Unit) -> "fitz.Rect":
    """글자가 실제로 찍히는 영역 (글꼴 상자는 위아래 여백이 커서 줄 간격이 좁으면 서로 겹친다)"""
    r = o.rect
    if not o.size or o.rotated:
        return fitz.Rect(r)
    top = min(max(r.y0, o.origin_y - 0.78 * o.size), r.y1)
    pad = max(0.0, top - r.y0)
    bot = max(top, r.y1 - 0.5 * pad)
    return fitz.Rect(r.x0, top, r.x1, bot)


def _line_ink(ln: tuple) -> "fitz.Rect":
    """원문 한 줄에서 글자가 실제로 찍힌 영역 (x0, y0, x1, y1, 기준선, 크기)"""
    x0, y0, x1, y1, oy, size = ln
    top = min(max(y0, oy - 0.78 * size), y1)
    pad = max(0.0, top - y0)
    return fitz.Rect(x0, top, x1, max(top, y1 - 0.5 * pad))


def _snap(pos: float, stops: list[float]) -> float:
    return min(stops, key=lambda v: abs(v - pos)) if stops else pos


def _underline_spans(u: Unit, placed: list, size: float, font) -> list:
    """번역문에 다시 그릴 밑줄 [(x0, x1, y, 두께, 색)].
    원문 줄 전체에 밑줄 → 번역문 전체에 밑줄. 일부만 밑줄 → 같은 비율의 위치를 낱말 경계에 맞춰 밑줄."""
    if not u.uls or not placed:
        return []
    if u.outline_lines and not any(x.get("ocr_full") for x in u.uls):
        # 윤곽선 줄과 합친 문단의 부분 밑줄('… in an authorized workshop.'): 원래 줄 기준 비율로는 위치를 맞출 수 없다
        u.notes.append("UNDERLINE_PART(문장 중간의 밑줄 일부 생략 - 필요 시 수동 표시)")
        return []
    ref = u.uls[0]
    k = size / max(ref["size"], 1.0)
    off = (ref["rect"].y0 - ref["oy"]) * k
    th = max(0.35, ref["rect"].height * k)
    if ref.get("ocr_full"):
        # OCR 의 기준선은 디센더('p' '(' ) 때문에 실제보다 아래로 잡힐 수 있다 → 번역문 기준선 바로 아래에 고정
        off, th = 0.12 * size, min(max(0.4, ref["rect"].height), 0.09 * size)
    full = all(sum(x["rect"].width for x in u.uls if abs(x["oy"] - ln[4]) < 0.5) >= 0.85 * (ln[2] - ln[0])
               for ln in u.lines) if u.lines else any(x.get("ocr_full") for x in u.uls)
    out = []
    if full:
        for x, y, ln in placed:
            tw = font.text_length(ln.rstrip(), fontsize=size)
            if tw > 1:
                out.append((x, x + tw, y + off, th, ref["color"]))
        return out
    x, y, ln = placed[0]
    ln = ln.rstrip()
    tw = font.text_length(ln, fontsize=size)
    starts, ends = [0.0], []
    for m in re.finditer(r"\s+", ln):
        ends.append(font.text_length(ln[:m.start()], fontsize=size))
        starts.append(font.text_length(ln[:m.end()], fontsize=size))
    ends.append(tw)
    w0 = max(ref["x1"] - ref["x0"], 1.0)
    dropped = False
    for ul in u.uls:
        if abs(ul["oy"] - u.lines[0][4]) > 0.5:
            dropped = True  # 둘째 줄 이후의 부분 밑줄: 번역문에서 위치를 알 수 없어 생략
            continue
        a = _snap((ul["rect"].x0 - ul["x0"]) / w0 * tw, starts)
        b = _snap((ul["rect"].x1 - ul["x0"]) / w0 * tw, ends)
        if b - a > 1:
            out.append((x + a, x + b, y + off, th, ul["color"]))
        else:
            dropped = True
    if dropped:
        u.notes.append("UNDERLINE_PART(문장 중간의 밑줄 일부 생략 - 필요 시 수동 표시)")
    return out


def _line_boxes(placed: list, size: float, font) -> list:
    return [fitz.Rect(x, y - 0.8 * size, x + font.text_length(ln, fontsize=size), y + 0.18 * size)
            for x, y, ln in placed]


def _conflicts(u: Unit, placed: list, size: float, font, others: list[Unit]) -> bool:
    """번역문이 실제로 찍힐 영역이 다른 문구의 글자 영역을 침범하는지 (원래부터 겹치던 만큼은 허용)."""
    boxes = _line_boxes(placed, size, font)
    if not boxes:
        return False
    mine = _ink(u)
    for o in others:
        oi = _ink(o)
        if o.cell is not None and o.ko and not _same_as_source(o) and (u.cell is None or fitz.Rect(u.cell) != fitz.Rect(o.cell)):
            # 다른 칸의 번역될 문구: 원문 글자가 칸 경계를 조금 넘어도 번역문은 제 칸 안에 그려진다 → 칸 안만 본다
            # (고정폭 글꼴 표에서 'Change the wrapping' 이 옆 칸으로 6pt 넘어가 옆 칸 번역을 4pt 로 줄이던 문제)
            oi = oi & fitz.Rect(o.cell)
            if oi.is_empty:
                continue
        allow = (mine & oi).height if not (mine & oi).is_empty else 0.0
        allow = min(allow, 0.35 * max(min(u.size, o.size), 1.0))
        for bx in boxes:
            it = bx & oi
            if not it.is_empty and it.width > 2.0 and it.height > allow + 0.3:
                return True
    return False


def _same_as_source(u: Unit) -> bool:
    norm = lambda t: re.sub(r"\s+", "", t or "")  # noqa: E731
    return norm(u.ko) == norm(u.text)


_CS_TOKEN_RE = re.compile(rb"%[^\r\n]*|\((?:\\.|[^\\()])*\)|<<|>>|<[0-9A-Fa-f\s]*>|\[|\]|/[^\s/\[\]()<>{}%]*|[^\s/\[\]()<>{}%]+")


def pin_text_linewidth(page) -> int:
    """글자 외곽선 굵기(w)를 글자 묶음(BT…ET)마다 다시 적어 둔다.
    가짜 굵은 글씨(채움+외곽선, '2 Tr')를 쓰는 PDF는 선 굵기 '0.19 w'를 앞쪽 글자 묶음 안에서 한 번만 정하고
    뒤의 글자들이 그 값을 물려 쓴다. 번역하면서 그 앞 묶음이 지워지면 남은 영어(번호·모델명)는 기본값
    1.0 으로 그려져 뭉개진 굵은 글씨가 된다 → 지우기 전에 묶음마다 그때의 굵기를 고정한다.
    반환: 고친 내용 스트림 수 (외곽선 글자가 없는 페이지는 손대지 않음)."""
    try:
        xrefs = page.get_contents()
        doc = page.parent
        streams = [doc.xref_stream(x) or b"" for x in xrefs]
    except Exception:  # noqa: BLE001
        return 0
    if not any(re.search(rb"\b[12567]\s+Tr\b", st) for st in streams):
        return 0
    # (MuPDF 의 지우기 처리는 글자 묶음 '안'의 w 를 모두 버린다 → 묶음 '앞'에 그 묶음이 쓰는 굵기를 적는다)
    num = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)")
    cur, stack, changed = b"1", [], 0
    for x, st in zip(xrefs, streams):
        if re.search(rb"\bBI\b", st):
            return changed  # 인라인 그림이 있는 스트림은 안전하게 건너뛴다
        toks = [(m.group(0), m.start(), m.end()) for m in _CS_TOKEN_RE.finditer(st)]
        out, last, n, i = [], 0, 0, 0
        while i < len(toks):
            tok, a0, _ = toks[i]
            if tok == b"q":
                stack.append(cur)
            elif tok == b"Q":
                cur = stack.pop() if stack else cur
            elif tok == b"w" and i and num.fullmatch(toks[i - 1][0]):
                cur = toks[i - 1][0]
            elif tok == b"BT":
                j, inner = i + 1, None
                while j < len(toks) and toks[j][0] != b"ET":
                    if toks[j][0] == b"w" and num.fullmatch(toks[j - 1][0]):
                        inner = inner or toks[j - 1][0]
                        cur = toks[j - 1][0]
                    j += 1
                out.append(st[last:a0])
                # 지우기 처리는 굵기를 '선을 그을 때'만 다시 적는다 → 쪽 밖의 보이지 않는 짧은 선을 그 굵기로 그어 둔다
                out.append((inner or cur) + b" w -9000 -9000 m -8999 -9000 l S ")
                last = a0
                n += 1
                i = j
                continue
            i += 1
        if n:
            out.append(st[last:])
            try:
                doc.update_stream(x, b"".join(out))
                changed += 1
            except Exception:  # noqa: BLE001
                pass
    return changed


TINY_TM_SCALE = 0.1  # 이보다 작은 글자 행렬(Tm)은 지우기 전에 1 근처로 바꿔 적는다


def _fmt_num(v: float) -> bytes:
    s = f"{v:.6f}".rstrip("0").rstrip(".")
    return (s if s not in ("", "-0") else "0").encode()


# (숫자는 뒤에 숫자·점이 오지 않게 끊어 읽는다 - 안 그러면 맞지 않는 TJ 에서 되짚기가 폭발해 멈춘다)
_OVERPRINT_RE = re.compile(rb"/([A-Za-z0-9_.+-]+)\s+[\d.]+\s+Tf|\[((?:\s*(?:\([^()\\]*\)|-?(?:\d+(?:\.\d*)?|\.\d+)(?![\d.])))+)\s*\]\s*TJ")
_TJ_ITEM_RE = re.compile(rb"\(([^()\\]*)\)|(-?(?:\d+(?:\.\d*)?|\.\d+))")


def collapse_overprint_tj(page) -> int:
    """같은 글을 같은 자리에 두 번 찍은 TJ('[(100)1668 (100)]TJ', '[(90)20 (0)1648 (90)20 (0)]TJ' - 차트 눈금 숫자를
    굵게 보이려고 겹쳐 찍음)를 한 번 찍기로 바꾼다. 보이는 글자 자리는 같다. MuPDF 지우기(redaction)가 글자 명령을
    다시 쓸 때 글자 폭 비율(Tz)이 있으면 두 번째 글자가 2pt 쯤 밀려 숫자가 두 겹으로 번져 보이던 문제
    (0042 AVS 압력-온도 표). 가운데 보정값이 앞 절반의 글자 폭 합과 같을 때(= 정확히 같은 자리)만 바꾼다. 반환: 바꾼 수"""
    try:
        doc = page.parent
        fonts = {f[4]: f[0] for f in page.get_fonts() if f[0]}
        xrefs = page.get_contents()
    except Exception:  # noqa: BLE001
        return 0
    widths: dict = {}

    def font_widths(name: str):
        if name not in widths:
            widths[name] = None
            x = fonts.get(name)
            try:
                if x and doc.xref_get_key(x, "Subtype")[1] in ("/TrueType", "/Type1"):
                    fc = int(doc.xref_get_key(x, "FirstChar")[1])
                    t, v = doc.xref_get_key(x, "Widths")
                    if t == "xref":
                        v = doc.xref_object(int(v.split()[0]))
                    widths[name] = (fc, [float(w) for w in re.findall(r"-?[\d.]+", v)])
            except Exception:  # noqa: BLE001
                widths[name] = None
        return widths[name]

    n = 0
    for x in xrefs:
        try:
            st = doc.xref_stream(x) or b""
        except Exception:  # noqa: BLE001
            continue
        if b"TJ" not in st:
            continue
        font = [None]
        hits = [0]

        def rep(m):
            if m.group(1) is not None:
                font[0] = m.group(1).decode("latin-1")
                return m.group(0)
            items = [(it.group(1), it.group(2)) for it in _TJ_ITEM_RE.finditer(m.group(2))]
            k = len(items)
            if k < 3 or k % 2 == 0 or items[k // 2][1] is None:
                return m.group(0)
            half, rest = items[: k // 2], items[k // 2 + 1:]
            same = all((a[0] == b[0]) if a[0] is not None else (b[0] is None and abs(float(a[1]) - float(b[1])) <= 0.1)
                       for a, b in zip(half, rest))
            if not same or not any(t for t, _ in half if t):
                return m.group(0)
            fw = font_widths(font[0]) if font[0] else None
            if not fw:
                return m.group(0)
            fc, ws = fw
            try:
                adv = sum(ws[c - fc] for t, _ in half if t for c in t) - sum(float(v) for _, v in half if v)
            except IndexError:
                return m.group(0)
            if adv <= 0 or abs(float(items[k // 2][1]) - adv) > 1.5:
                return m.group(0)
            hits[0] += 1
            body = b" ".join(b"(" + t + b")" if t is not None else v for t, v in half)
            return b"[" + body + b"]TJ"

        new = _OVERPRINT_RE.sub(rep, st)
        if hits[0]:
            doc.update_stream(x, new)
            n += hits[0]
    return n


def normalize_tiny_text_matrix(page) -> int:
    """아주 작은 글자 행렬(예: '0.0224 0 0 0.0245 … Tm' + '327.68 Tf')을 같은 모양의 보통 행렬로 바꿔 적는다.
    MuPDF 의 지우기 처리(redaction)는 페이지의 글자 명령을 다시 쓰면서, 행렬 배율이 0.03 쯤보다 작으면
    TJ 안의 글자 간격 보정값('[<0037>12 <0039>6 …]TJ')을 모두 버린다 → 지우지 않은 원문 글자까지 옆으로 밀려
    표 머리글이 'E | SE' → 'ES | E', 'Set pressure Weight' → 'Set pressureWeight' 처럼 겹친다.
    배율을 k 로 키우면서 글꼴 크기·Td·TD·TL·Tc·Tw·Ts 를 1/k 로 줄이면 화면은 그대로이고 보정값도 지켜진다.
    반환: 고친 내용 스트림 수 (해당 행렬이 없거나 안전하게 고칠 수 없으면 0, 손대지 않음)."""
    try:
        xrefs = page.get_contents()
        doc = page.parent
        streams = [doc.xref_stream(x) or b"" for x in xrefs]
    except Exception:  # noqa: BLE001
        return 0
    if not any(re.search(rb"\bTm\b", st) for st in streams):
        return 0
    num = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)")

    def isnum(t):
        return bool(num.fullmatch(t))

    # 글자 상태(원래 값): 글꼴, 크기, Tc, Tw, TL, Ts — q/Q 로 저장·복원된다
    st8 = {"font": None, "size": 0.0, "Tc": 0.0, "Tw": 0.0, "TL": 0.0, "Ts": 0.0}
    stack = []
    new_streams, touched = [], 0
    for st in streams:
        if re.search(rb"\bBI\b", st):
            return 0  # 인라인 그림이 있는 스트림은 건드리지 않는다
        toks = [(m.group(0), m.start(), m.end()) for m in _CS_TOKEN_RE.finditer(st)]
        out, last, k, in_bt, n = [], 0, 1.0, False, 0

        def emit_state(scale):
            s = b""
            if st8["font"] is not None:
                s += st8["font"] + b" " + _fmt_num(st8["size"] / scale) + b" Tf "
            for op in ("Tc", "Tw", "TL", "Ts"):
                s += _fmt_num(st8[op] / scale) + b" " + op.encode() + b" "
            return s

        for i, (tok, a0, a1) in enumerate(toks):
            ops = [toks[j][0] for j in range(max(0, i - 6), i)]
            if tok == b"q":
                stack.append(dict(st8))
            elif tok == b"Q":
                if stack:
                    st8 = stack.pop()
            elif tok == b"BT":
                in_bt, k = True, 1.0
            elif tok == b"ET":
                if k != 1.0:  # 글자 상태는 ET 뒤에도 남는다 → 원래 값으로 되돌린다
                    out.append(st[last:a1])
                    out.append(b" " + emit_state(1.0))
                    last = a1
                    n += 1
                in_bt, k = False, 1.0
            elif tok == b"Tf" and i >= 2 and isnum(toks[i - 1][0]) and toks[i - 2][0].startswith(b"/"):
                st8["font"], st8["size"] = toks[i - 2][0], float(toks[i - 1][0])
                if in_bt and k != 1.0:
                    out.append(st[last:toks[i - 1][1]])
                    out.append(_fmt_num(st8["size"] / k))
                    last = toks[i - 1][2]
                    n += 1
            elif tok in (b"Tc", b"Tw", b"TL", b"Ts") and i >= 1 and isnum(toks[i - 1][0]):
                st8[tok.decode()] = float(toks[i - 1][0])
                if in_bt and k != 1.0:
                    out.append(st[last:toks[i - 1][1]])
                    out.append(_fmt_num(st8[tok.decode()] / k))
                    last = toks[i - 1][2]
                    n += 1
            elif tok in (b"Td", b"TD") and i >= 2 and isnum(toks[i - 1][0]) and isnum(toks[i - 2][0]):
                if tok == b"TD":
                    st8["TL"] = -float(toks[i - 1][0])
                if in_bt and k != 1.0:
                    out.append(st[last:toks[i - 2][1]])
                    out.append(_fmt_num(float(toks[i - 2][0]) / k) + b" " + _fmt_num(float(toks[i - 1][0]) / k))
                    last = toks[i - 1][2]
                    n += 1
            elif tok == b'"' and i >= 3 and isnum(toks[i - 3][0]) and isnum(toks[i - 2][0]):
                st8["Tw"], st8["Tc"] = float(toks[i - 3][0]), float(toks[i - 2][0])
                if in_bt and k != 1.0:
                    out.append(st[last:toks[i - 3][1]])
                    out.append(_fmt_num(st8["Tw"] / k) + b" " + _fmt_num(st8["Tc"] / k) + b" ")
                    last = toks[i - 2][2]
                    n += 1
            elif tok == b"Tm" and in_bt and i >= 6 and all(isnum(t) for t in ops[-6:]):
                a, b, c, d = (float(t) for t in ops[-6:-2])
                sc = abs(a * d - b * c) ** 0.5
                new_k = (1.0 / sc) if 0 < sc < TINY_TM_SCALE else 1.0
                if new_k != 1.0 and st8["font"] is None:
                    return 0  # 글꼴을 모르면 다시 적을 수 없다
                if new_k != 1.0 or k != 1.0:
                    out.append(st[last:toks[i - 6][1]])
                    out.append(b" ".join(_fmt_num(v * new_k) for v in (a, b, c, d)) + b" "
                               + toks[i - 2][0] + b" " + toks[i - 1][0] + b" Tm ")
                    out.append(emit_state(new_k))
                    last = a1
                    n += 1
                    k = new_k
        if n:
            out.append(st[last:])
            new_streams.append(b"".join(out))
            touched += 1
        else:
            new_streams.append(None)
    if not touched:
        return 0
    for x, ns in zip(xrefs, new_streams):
        if ns is not None:
            try:
                doc.update_stream(x, ns)
            except Exception:  # noqa: BLE001
                pass
    return touched


def _redact_kw(page, whiteout: bool = False) -> dict:
    try:
        params = inspect.signature(page.apply_redactions).parameters
    except (TypeError, ValueError):
        params = {}
    kw = {}
    if "images" in params:
        kw["images"] = fitz.PDF_REDACT_IMAGE_PIXELS if whiteout else fitz.PDF_REDACT_IMAGE_NONE
    if "graphics" in params:
        kw["graphics"] = getattr(fitz, "PDF_REDACT_LINE_ART_NONE", 0)
    return kw


def remove_underlines(page, units: list[Unit]) -> set:
    """번역할 문구의 원래 밑줄(가는 선)만 지운다. 글자·다른 선·그림은 건드리지 않는다.
    반환: 실제로 밑줄이 지워진 Unit id (이 문구들만 번역 폭에 맞춰 밑줄을 다시 그린다)."""
    cand = [u for u in units if u.uls]
    if not cand:
        return set()
    kw = _redact_kw(page)
    try:
        params = inspect.signature(page.apply_redactions).parameters
    except (TypeError, ValueError):
        params = {}
    if "graphics" not in kw or "text" not in params or not hasattr(fitz, "PDF_REDACT_TEXT_NONE"):
        return set()  # 구버전 PyMuPDF: 글자를 지키면서 선만 지울 수 없음 → 원래 밑줄 그대로 둠
    kw["graphics"] = getattr(fitz, "PDF_REDACT_LINE_ART_REMOVE_IF_COVERED", 1)
    kw["text"] = fitz.PDF_REDACT_TEXT_NONE
    for u in cand:
        for ul in u.uls:
            page.add_redact_annot(ul["rect"] + (-0.4, -0.4, 0.4, 0.4), fill=False)
    redact_keep_tj(page, **kw)
    left = page_geometry(page)[2]
    done = set()
    for u in cand:
        gone = all(not any(abs(r.y0 - ul["rect"].y0) < 0.3 and r.x0 < ul["rect"].x1 - 1 and r.x1 > ul["rect"].x0 + 1
                           for r, _c in left) for ul in u.uls)
        if gone:
            done.add(id(u))
    return done


NBSP = "\u00a0"
ICON_RUN_TEXT_RE = re.compile(NBSP + "{2,}")


def _prepare_icon_units(page, units: list[Unit], fonts) -> list:
    """문장 속 아이콘 표시 기호('⟦I3⟧')가 든 번역문: 기호를 아이콘 폭만큼의 줄바꿈 없는 공백으로 바꾸고,
    아이콘 도형을 미리 읽어 둔다. 반환: [(유닛, 원래 번역문)] (렌더링 후 번역문을 되돌리기 위해)"""
    todo = [u for u in units if u.icon_map and u.ko and "⟦I" in u.ko]
    if not todo:
        return []
    try:
        drawings = page.get_drawings()
    except Exception:  # noqa: BLE001
        drawings = []
    prim = fonts["regular"]["font"]
    w1 = max(prim.text_length(NBSP, fontsize=1.0), 0.15) if hasattr(prim, "text_length") else 0.28
    saved = []
    for u in todo:
        seq, paths = [], {}
        smin = max(3.5, 0.85 * (u.size or 8.0))

        def sub(m):
            tok = m.group(0)
            r = u.icon_map.get(tok)
            if r is None:
                return " "
            seq.append(tok)
            if tok in u.icon_img:  # 그림 아이콘: 도형 대신 그림을 옮긴다
                paths[tok] = []
            else:
                paths[tok] = [d for d in drawings if (r + (-0.8, -0.8, 0.8, 0.8)).contains(d["rect"])]
            # 기호 바로 뒤에 글자가 붙은 경우('Δp 232 PSI'): 여백을 거의 두지 않는다
            tight = m.end() < len(ko_) and not ko_[m.end()].isspace()
            pad = 0.08 if tight else 0.35
            rw = r.width
            if tok in u.icon_img:  # 그림 아이콘은 글줄 높이에 맞춰 줄여 넣는다 (자리도 줄인 폭만큼)
                rw = r.width * min(1.0, _icon_fit_h(u.size or 8.0) / max(r.height, 1e-6))
            n = max(1 if tight else 2, math.ceil((rw + pad * (u.size or 8.0)) / (w1 * smin)))
            return NBSP * n
        ko_ = u.ko
        saved.append((u, u.ko))
        u.ko = ICON_TOKEN_RE.sub(sub, u.ko)
        u._icon_seq, u._icon_paths = seq, paths
        for tok, r in u.icon_map.items():  # 번역문에서 빠진 아이콘은 옮기지 않고 제자리 장애물로
            if tok not in seq:
                u.obstacles.append(r)
    return saved


def _icon_fit_h(size: float) -> float:
    """번역문 줄 안에 넣는 그림 아이콘의 높이 한도 (글줄 높이)"""
    return max(size, 1.0) * LINE_H * 0.98


def _redraw_icon(page, paths: list, dx: float, dy: float) -> int:
    """아이콘 도형을 (dx, dy) 만큼 옮겨 다시 그린다. 반환: 그린 도형 수
    도형마다 commit 하면 commit 마다 쪽 전체 내용을 다시 훑어(q/Q 짝 세기) 도형 수천 개 아이콘에서
    수 분이 걸렸다 (STG 0008-0010 KTR 기호 아이콘) → 한 Shape 에 finish 로 도형별 모양을 따로 두고 commit 은 한 번만."""
    n = 0
    sh = page.new_shape()
    off = fitz.Point(dx, dy)
    for pth in paths:
        if not pth.get("items"):  # 예전처럼 수만 센다 (빈 도형은 그리지 않음 - finish 가 아무것도 안 함)
            n += 1
            continue
        for it in pth.get("items", []):
            op = it[0]
            if op == "l":
                sh.draw_line(it[1] + off, it[2] + off)
            elif op == "c":
                sh.draw_bezier(it[1] + off, it[2] + off, it[3] + off, it[4] + off)
            elif op == "re":
                sh.draw_rect(fitz.Rect(it[1]) + (dx, dy, dx, dy))
            elif op == "qu":
                q = it[1]
                sh.draw_quad(fitz.Quad(q.ul + off, q.ur + off, q.ll + off, q.lr + off))
        sh.finish(fill=pth.get("fill"), color=pth.get("color"), width=pth.get("width") or 0,
                  closePath=bool(pth.get("closePath")), even_odd=bool(pth.get("even_odd")),
                  fill_opacity=pth.get("fill_opacity") or 1, stroke_opacity=pth.get("stroke_opacity") or 1,
                  lineCap=max(pth.get("lineCap") or (0,)) if isinstance(pth.get("lineCap"), (tuple, list))
                  else (pth.get("lineCap") or 0), lineJoin=pth.get("lineJoin") or 0)
        n += 1
    if n:
        sh.commit(overlay=True)
    return n


def render_page(page, units: list[Unit], fonts, cfg: Config) -> dict:
    """반환: {"ul_removed": 지운 밑줄 수, "drawn": 새로 그린 도형 수(밑줄 + OCR 배경 패치)} → 최종 검사(선/도형 보존)에 사용"""
    saved = _prepare_icon_units(page, units, fonts)
    try:
        return _render_page(page, units, fonts, cfg)
    finally:
        for u, ko in saved:  # 번역 로그에는 아이콘 표시 기호가 든 원래 번역문을 남긴다
            u.ko = ko


def _leader_num_rect(page, u: Unit):
    """목차 줄 끝 쪽번호 글자들의 상자 (원래 글자를 지우지 않고 남기기 위해). 못 찾으면 None."""
    try:
        ln = (u.lines or [(u.rect.x0, u.rect.y0, u.rect.x1, u.rect.y1)])[-1]
        raw = page.get_text("rawdict", clip=fitz.Rect(ln[:4]) + (-0.5, -0.5, 0.5, 0.5))
        chars = [c for b in raw.get("blocks", []) for l in b.get("lines", []) for s in l.get("spans", [])
                 for c in s.get("chars", []) if c["c"].strip()]
    except Exception:  # noqa: BLE001
        return None
    chars.sort(key=lambda c: c["bbox"][0])
    num = re.sub(r"\s+", "", u.leader_num)  # ('pag. 3' 처럼 쪽 표시 낱말이 붙은 번호도)
    tail = chars[-len(num):] if len(chars) >= len(num) else []
    if not tail or "".join(c["c"] for c in tail) != num:
        return None
    r = fitz.Rect(tail[0]["bbox"])
    for c in tail[1:]:
        r |= fitz.Rect(c["bbox"])
    return r


_LIST_MARK_RE = re.compile(r"[-–—•·o*▪■●○◦]|\(?\d{1,2}[.)]|\(?[a-z][.)]")
_B14 = {}


def _b14_font(name: str):
    if name not in _B14:
        _B14[name] = fitz.Font(name)
    return _B14[name]


def _list_mark_glyph(page, b: Unit) -> Optional[dict]:
    """글머리 기호 단위의 원래 글자 조각(글꼴·크기·색·기준점). 기본 글꼴(Helvetica/Courier/Times)로 같은 모양을
    다시 그릴 수 있을 때만 반환 (Symbol/Wingdings 사용자 정의 글자는 None)."""
    ch = (b.text or "").strip()
    if not _LIST_MARK_RE.fullmatch(ch):
        return None
    try:
        d = page.get_text("dict", clip=fitz.Rect(b.rect) + (-0.5, -0.5, 0.5, 0.5), flags=TEXT_FLAGS)
    except Exception:  # noqa: BLE001
        return None
    sps = [sp for bl in d.get("blocks", []) for ln in bl.get("lines", []) for sp in ln.get("spans", [])
           if sp["text"].strip() == ch and abs(sp["size"] - b.size) < 0.6]
    if len(sps) != 1:
        return None
    sp = sps[0]
    fn = (sp.get("font") or "").lower().split("+")[-1]
    if any(k in fn for k in ("symbol", "wingding", "dingbat")):
        return None
    bold = "bold" in fn or bool(sp.get("flags", 0) & 16)
    if "courier" in fn or "mono" in fn:
        b14 = "cobo" if bold else "cour"
    elif "times" in fn or "serif" in fn and "sans" not in fn:
        b14 = "tibo" if bold else "tiro"
    else:
        b14 = "hebo" if bold else "helv"
    if not all(_b14_font(b14).has_glyph(ord(c)) for c in ch):
        return None
    col = sp.get("color", 0)
    color = fitz.sRGB_to_pdf(col) if hasattr(fitz, "sRGB_to_pdf") else (0, 0, 0)
    ox, oy = sp["origin"]
    return {"text": ch, "font": b14, "size": sp["size"], "color": color, "x": ox, "y": oy,
            "bbox": fitz.Rect(sp["bbox"])}


def compact_list_gaps(page, units: list, plans: list) -> list:
    """글머리 목록에서 영어로 두세 줄이던 항목이 번역문으로 한 줄이 되면, 다음 항목은 원래 자리에 남아 중간에
    빈 줄이 생겨 줄 간격이 들쭉날쭉해 보였다 (0357 보일러 정비 매뉴얼 55·68쪽 '- 제어 밸브와 액추에이터는 …' 다음,
    사용자 지적 '줄 간격 다르고 조잡'). → 빈 줄 없이 이어지는 목록 묶음 안에서는 앞 항목이 줄어든 만큼 다음 항목을
    (글머리 기호와 함께) 위로 당겨 원래 항목 간격을 유지한다. 남는 빈자리는 목록 끝(다음 문단 앞)으로 모인다.
    옮길 수 없는 것(원문 그대로 남는 같은 줄의 다른 글, 기본 글꼴로 다시 그릴 수 없는 기호, 표 칸·아이콘·밑줄 문구)이
    있는 항목은 옮기지 않는다. plans 의 줄 위치를 고치고, 옮긴 글머리 기호 목록 [(Unit, 글자 정보, dy)] 를 반환."""
    pidx = {id(pl[0]): i for i, pl in enumerate(plans)}
    marks = [b for b in units if (b.scope_keep or "").startswith("글머리") and not b.rotated and b.size
             and _LIST_MARK_RE.fullmatch((b.text or "").strip())]
    if not marks:
        return []
    items = []
    for i, pl in enumerate(plans):
        u, placed = pl[0], pl[3]
        if (u.ocr or u.rotated or u.cell is not None or u.tkey or u.align != "left" or u.obstacles or u.icon_map
                or u.uls or u.leader or not placed or not u.lines or not u.size or u.source != "native"):
            continue
        l0 = u.lines[0]
        bs = [b for b in marks if b.rect.x1 <= l0[0] + 1.0 and l0[0] - b.rect.x0 <= 6 * u.size
              and abs(b.origin_y - l0[4]) <= 0.3 * u.size]
        if bs:
            items.append((u, max(bs, key=lambda b: b.rect.x1)))
    if len(items) < 2:
        return []
    items.sort(key=lambda t: t[0].lines[0][4])
    used = {id(x) for t in items for x in t}
    moved = []
    for (a, ba), (c, bc) in zip(items, items[1:]):
        sz = a.size
        s = c.lines[0][4] - a.lines[-1][4]  # 원래 항목 사이 기준선 간격
        if not (0.5 * sz < s <= 1.6 * sz) or abs(c.size - sz) > 0.6 or abs(c.rect.x0 - a.rect.x0) > 6 * sz:
            continue
        lo_x = min(ba.rect.x0, bc.rect.x0)
        y_a, y_c = a.lines[-1][4], c.lines[0][4]
        if any(id(o) not in used and (o.text or "").strip() and y_a + 0.3 * sz < o.origin_y < y_c - 0.3 * sz
               and o.rect.x1 > lo_x for o in units):
            continue  # 사이에 다른 글
        pa, pc = plans[pidx[id(a)]][3], plans[pidx[id(c)]][3]
        new_last_a = pa[-1][1]  # (앞 항목을 이미 옮겼으면 plans 에 옮긴 자리가 들어 있다)
        dy = min(0.0, new_last_a + s - pc[0][1])
        if dy > -0.5:
            continue
        # 같은 줄의 다른 글(오른쪽 열의 문서 번호 등): 다시 쓰는 글이면 함께 옮기고, 원문 그대로 남는 글이면 옮기지 않는다
        y0c, y1c = c.lines[0][1], c.lines[-1][3]
        mates = [o for o in units if o is not c and o is not bc and (o.text or "").strip()
                 and min(o.rect.y1, y1c) - max(o.rect.y0, y0c) > 0.5 * min(o.rect.height, max(y1c - y0c, 1.0))]
        if any(id(o) not in pidx or o.rect.y0 < y0c - 1.0 or o.rect.y1 > y1c + 1.0 for o in mates):
            continue
        g = _list_mark_glyph(page, bc)
        if g is None:
            continue
        moved.append((bc, g, dy))
        for o in [c] + mates:
            k = pidx[id(o)]
            uu, fname, size, placed, area, color = plans[k]
            plans[k] = (uu, fname, size, [(x, y + dy, t) for x, y, t in placed], fitz.Rect(area) + (0, dy, 0, dy), color)
        c.notes.append(f"목록 줄 간격 맞춤 (앞 항목 번역문이 줄어 {-dy:.1f}pt 위로)")
    return moved


def cover_text_shadow_images(page, plans: list) -> int:
    """번역한 글 줄 바로 뒤에 깔린 작은 그림(글자 그림자)을 그림 바탕색으로 덮는다. 반환: 그린 상자 수.
    그림이 글 상자를 조금만 넘는(글자 크기 1.5배 안) 크기이고, 대부분이 한 가지 바탕색인 그림만 본다
    (사진·색 띠·도면 그림은 건드리지 않는다)."""
    try:
        infos = [i for i in page.get_image_info() if i.get("bbox")]
    except Exception:  # noqa: BLE001
        return 0
    if not infos:
        return 0
    n = 0
    for pl in plans:
        u = pl[0]
        if not u.ko or u.rotated or not u.size:
            continue
        ur = fitz.Rect(u.rect)
        sz = max(u.size, 1.0)
        for info in infos:
            ir = fitz.Rect(info["bbox"])
            if ir.is_empty or not ir.contains(ur + (0.5 * sz, 0.3 * sz, -0.5 * sz, -0.3 * sz)):
                continue
            if ir.x0 < ur.x0 - 1.5 * sz or ir.x1 > ur.x1 + 1.5 * sz or \
                    ir.y0 < ur.y0 - 1.5 * sz or ir.y1 > ur.y1 + 1.5 * sz:
                continue
            try:
                pm = page.get_pixmap(clip=ir, dpi=72, colorspace=fitz.csRGB, alpha=False)
            except Exception:  # noqa: BLE001
                continue
            w, h = pm.width, pm.height
            if w < 4 or h < 4:
                continue
            px = pm.samples
            border = [tuple(px[(y * w + x) * 3:(y * w + x) * 3 + 3]) for x in range(w) for y in (0, h - 1)] + \
                     [tuple(px[(y * w + x) * 3:(y * w + x) * 3 + 3]) for y in range(h) for x in (0, w - 1)]
            bg = tuple(sorted(c[k] for c in border)[len(border) // 2] for k in range(3))
            flat = sum(1 for i in range(0, len(px), 3)
                       if max(abs(px[i + k] - bg[k]) for k in range(3)) <= 24) / (w * h)
            dark = sum(1 for i in range(0, len(px), 3)
                       if max(abs(px[i + k] - bg[k]) for k in range(3)) > 24) / (w * h)
            if flat < 0.6 or dark < 0.02:
                continue  # 바탕이 고르지 않은 그림(사진·무늬) 또는 글자 그림자가 없는 그림
            fill = tuple(c / 255.0 for c in bg)
            # 글 줄 둘레만 덮는다 (그림 상자 전체를 칠하면 그 안을 지나는 제목 상자 테두리 선까지 지워진다)
            patch = (ur + (-0.25 * sz, -0.12 * sz, 0.25 * sz, 0.12 * sz)) & ir
            try:
                for dr in page.get_drawings():
                    lr = dr["rect"]
                    if lr.height <= 1.5 and lr.width > 3 and lr.x0 < patch.x1 and lr.x1 > patch.x0:
                        if patch.y0 <= lr.y1 <= (ur.y0 + ur.y1) / 2:
                            patch.y0 = lr.y1 + 0.2
                        elif (ur.y0 + ur.y1) / 2 <= lr.y0 <= patch.y1:
                            patch.y1 = lr.y0 - 0.2
                    elif lr.width <= 1.5 and lr.height > 3 and lr.y0 < patch.y1 and lr.y1 > patch.y0:
                        if patch.x0 <= lr.x1 <= ur.x0 + 0.5 * sz:
                            patch.x0 = lr.x1 + 0.2
                        elif ur.x1 - 0.5 * sz <= lr.x0 <= patch.x1:
                            patch.x1 = lr.x0 - 0.2
            except Exception:  # noqa: BLE001
                pass
            if patch.is_empty:
                continue
            page.draw_rect(patch, color=None, fill=fill, width=0, overlay=True)
            n += 1
    return n


def _render_page(page, units: list[Unit], fonts, cfg: Config) -> dict:
    stats = {"ul_removed": 0, "drawn": 0}
    # 지우기(redaction) 전에: 아주 작은 글자 행렬을 보통 행렬로 (남는 원문 글자의 간격 보정이 사라져 밀리는 것 방지)
    normalize_tiny_text_matrix(page)
    collapse_overprint_tj(page)  # 겹쳐 찍은 같은 글('[(100)1668 (100)]TJ')이 지우기 뒤 두 겹으로 밀리지 않게
    # 번역해도 원문과 같은 문구(사람 이름·날짜·코드 등)는 지우고 다시 쓰지 않고 원본 글꼴 그대로 둔다
    todo = [u for u in units if u.ko and (not _same_as_source(u) or getattr(u, "_restyle", False))]
    for u in list(todo):
        font = fonts["bold" if (u.bold and fonts["bold"]["font"]) else "regular"]["font"]
        miss = {c for c in u.ko if not c.isspace() and not font.has_glyph(ord(c))}
        if miss:  # 어느 글꼴에도 없는 글자: 같은 뜻의 기본 글자로 바꿔 본다 (− → -, ₂ → 2 …)
            u.ko = "".join(DENORM.get(c, c) if c in miss else c for c in u.ko)
            miss = sorted({c for c in u.ko if not c.isspace() and not font.has_glyph(ord(c))})
        if miss and all(0xE000 <= ord(c) <= 0xF8FF for c in miss):
            # 문장 중간의 글꼴 전용 아이콘: 아이콘만 빼고 번역문을 넣는다 (문구 전체를 영어로 남기지 않음)
            u.ko = re.sub(r"[ ]{2,}", " ", "".join("" if c in miss else c for c in u.ko)).strip()
            u.notes.append("ICON_DROPPED(글꼴 전용 아이콘 " + str(len(miss)) + "종 생략 - 원본 확인)")
            miss = []
            if not u.ko:
                todo.remove(u)
                continue
        if miss:  # 그래도 없으면 그리면 □□□ 로 깨짐 → 원문 유지
            todo.remove(u)
            u.notes.append("GLYPH_MISSING(글꼴에 없는 글자 " + "".join(miss[:8]) + " → 원문 유지)")
    if not todo:
        return stats
    vedges, hedges = page_edges(page)  # 리댁션 전에 계산(원본 도형 기준)
    has_text_layer = bool(page.get_text("text").strip())
    for u in todo:  # 목차 줄 끝의 쪽번호: 원래 글자 그대로 둔다 (점선은 번호 바로 앞까지)
        if u.leader and u.leader_num and not u.ocr and not u.rotated:
            u._num_rect = _leader_num_rect(page, u)
        if u.leader and len(u.lines or []) > 1:
            # 두 줄 목차 항목의 첫 줄 왼쪽에 장 번호('3')가 있으면 번역문을 첫 줄에 둔다 (번호와 떨어지지 않게)
            l0 = fitz.Rect(u.lines[0][:4])
            u._left_mate = any(o is not u and o.rect.x1 <= l0.x0 + 1 and l0.x0 - o.rect.x1 < 6 * max(u.size, 1.0)
                               and min(o.rect.y1, l0.y1) - max(o.rect.y0, l0.y0) > 0.5 * l0.height for o in units)

    # 1) 배치 계산 (원본 위치/폭/높이 기준)
    plans = []
    try:
        img_rects = [fitz.Rect(i["bbox"]) for i in page.get_image_info()]
    except Exception:  # noqa: BLE001
        img_rects = []
    vec_rects = _vector_figure_rects(page)
    ink = None
    if any(u.source in ("ocr-page", "ocr-outline", "ocr-image") for u in todo):
        try:
            ink = InkMap(page)  # 리댁션/패치 전 원본 이미지 기준
        except Exception:  # noqa: BLE001
            ink = None
    rot_plans = []
    for u in todo:
        if u.rotated:  # 90° 회전 글자: 같은 방향으로, 원래 띠 안에 맞춰 쓴다
            use_bold = bool(u.bold and fonts["bold"]["font"])
            font = fonts["bold"]["font"] if use_bold else fonts["regular"]["font"]
            L, T = u.rect.height, u.rect.width
            base = max(3.5, u.size * getattr(cfg, "text_scale", 1.0))
            size, lines, ok, _w = fit_text(u.ko, font, L, T, L * 1.05, T, base, cfg)
            if not ok:
                u.notes.append("OVERFLOW(회전 글자 칸 초과, 글자 축소 한계)")
            u.used_size = size
            rot_plans.append((u, "OMKOB" if use_bold else "OMKO", size, lines))
            continue
        use_bold = bool(u.bold and fonts["bold"]["font"])
        font = fonts["bold"]["font"] if use_bold else fonts["regular"]["font"]
        fname = "OMKOB" if use_bold else "OMKO"
        left, right = free_span(u, units, vedges, page.rect)
        if (u.cell is None and not u.ocr and u.align in ("left", "justify") and u.source != "ocr-figure"):
            # 오른쪽에 선으로 그린 그림(벡터 도면)이 있으면 그 앞에서 줄을 바꿔 아래로 내린다
            # (사용자 요청: 0028 Air Torque 'B) 스톱 캡 스크류 분리' 글이 '그림 02' 위로 겹치던 문제)
            right = _vector_clamp_right(u, right, vec_rects)
            # 오른쪽 사진(래스터 그림)이 이 글 줄 높이에 걸치면 사진 앞까지만 넓힌다. 사진 틀이 글 상자 오른쪽 끝보다
            # 왼쪽에서 시작해도(흰 여백이 있는 제품 사진) 원문 폭까지는 쓴다. 글 전체를 덮는 배경 사진은 제외.
            # (0009 95~100쪽 FLOWBUS 카탈로그 펼침면: 좁은 단의 설명 문단이 옆의 액추에이터 사진 위로 번지던 문제)
            for im in img_rects:
                if (im.y1 > u.rect.y0 + 0.5 and im.y0 < u.rect.y1 - 0.5 and im.x1 > u.rect.x1 + 2
                        and im.x0 > u.rect.x0 + 0.5 * u.rect.width and not im.contains(u.rect)):
                    right = max(u.rect.x1, min(right, im.x0 - 4))
        bgv = None
        if ink is not None and u.source in ("ocr-page", "ocr-outline", "ocr-image") and u.cell is None:
            # 스캔 쪽: 옆의 로고/그림/선 위로 번역문이 번지지 않게 빈 배경까지만 넓힌다
            bg = tuple(u.bg) if u.bg else (1, 1, 1)
            bgv = int(round(255 * (0.299 * bg[0] + 0.587 * bg[1] + 0.114 * bg[2])))
            right = ink.free_right(u, right, bgv)
            left = ink.free_left(u, left, bgv)
        if u.align == "center":
            cx = (u.rect.x0 + u.rect.x1) / 2
            box_w = 2 * min(cx - left, right - cx)
        elif u.align == "right":
            box_w = u.rect.x1 - left
        else:
            box_w = right - u.rect.x0
        bottom = free_bottom(u, units, hedges, page.rect, left, right)
        if bgv is not None:
            bottom = ink.free_bottom(u, u.rect.x0, u.rect.x0 + box_w, bottom, bgv)
        if u.source == "ocr-figure":
            # 그림 속 라벨: 래스터 그림의 선/기호를 덮지 않도록 원래 자리에서 거의 넓히지 않고 축소로 맞춘다
            box_w = min(box_w, u.rect.width * 1.12 + 2)
            bottom = u.rect.y1 + 0.15 * u.size
        # 번역 글자 크기: 원문 크기 × 설정 비율(기본 92%)에서 시작해 필요하면 더 줄인다
        base = max(3.5, u.size * getattr(cfg, "text_scale", 1.0))
        if u.obstacles:  # 아이콘이 박힌 문단: 아이콘 위치가 의미를 가지므로 원래 단 폭을 넘기지 않는다
            box_w = min(box_w, u.rect.width + 0.5)
        lim_fn = _obstacle_limit(u, box_w) if u.obstacles else None
        hang = u.hang if u.align == "left" and not u.leader else 0.0
        fill_w = 0.0
        if (not u.ocr and u.cell is None and u.align == "left" and not u.rotated and not u.obstacles
                and not u.leader and not hang and not u.first_w and not u.tab):
            cap = column_right(u, units, page.rect, hedges)
            for im in img_rects:  # 오른쪽 그림 앞에서 멈춘다 (그림 위로 번지지 않게)
                if im.x0 >= u.rect.x1 - 1 and min(im.y1, u.rect.y1 + u.size) - max(im.y0, u.rect.y0) > 0:
                    cap = min(cap, im.x0 - 4)
            fill_w = min(box_w, cap - u.rect.x0)
            if fill_w <= u.rect.width + 2:
                fill_w = 0.0
        elif (u.cell is not None and len(u.lines or []) <= 1 and u.align == "left" and not u.rotated
              and not u.obstacles and not u.leader and box_w > u.rect.width + 2):
            # 표 칸의 한 줄 글('Union nut', 'Bimetal coil'): 칸 안 빈자리까지 한 줄로 먼저 써 본다
            # (원래 글자 폭 안에서 두 줄로 접혀 '유니언 / 너트'처럼 세로로 쌓이던 문제)
            fill_w = box_w
        size, lines, ok, _w = fit_text(u.ko, font, u.rect.width, u.rect.height, box_w,
                                       bottom - u.rect.y0, base, cfg, hang, u.first_w, lim_fn, fill_w)
        # 배치도 줄바꿈 때와 같은 폭으로 아이콘 앞/뒤를 판단한다
        u._lim = (lambda k, sz, _f=lim_fn, _ww=_w: _f(k, sz, _ww)) if lim_fn else None
        u.used_size = size
        if not ok:
            u.notes.append("OVERFLOW(박스 초과, 글자 축소 한계)")
        placed, area, lines = _place_lines(u, font, size, lines)
        # 겹침 방지: 번역문이 다른 문구 자리(아래 줄 등)를 침범하면 원래 칸 안으로 다시 맞춘다
        # (공백만 있는 조각 - 문단 끝 빈칸 등 - 은 장애물이 아니다: 0041 p.13 문단이 그것을 피하느라 4pt 로 줄던 문제)
        others = [o for o in units if o is not u and o.text and o.text.strip()]
        if _conflicts(u, placed, size, font, others):
            fixed = False
            sz = size
            if (box_w > u.rect.width + 2 and not u.obstacles and u.cell is None and not u.rotated
                    and u.align == "left" and fill_w):
                # 옆 단 빈자리까지 넓혀 쓰다 옆 단 글과 부딪힌 경우: 먼저 원래 문단 폭으로 다시 맞춰 본다
                # (0041 p.13 'Therefore, for the operation …' 이 오른쪽 단 끝줄을 피하느라 4pt 한 줄로 줄던 문제)
                s2, ls2, ok2, _w2 = fit_text(u.ko, font, u.rect.width, u.rect.height, u.rect.width + 1.0,
                                             bottom - u.rect.y0, base, cfg, hang, u.first_w, None, 0.0)
                pl2, ar2, ls2 = _place_lines(u, font, s2, ls2)
                if not _conflicts(u, pl2, s2, font, others) and s2 >= min(size, 0.8 * base):
                    size, lines, placed, area, fixed = s2, ls2, pl2, ar2, True
                    box_w = u.rect.width + 1.0
                    sz = 4.0  # 아래 축소 반복은 건너뛴다
                    if not ok2:
                        u.notes.append("OVERFLOW(박스 초과, 글자 축소 한계)")
            if (not fixed and u.ocr and u.cell is None and len(u.lines or []) <= 1 and u.align == "left"
                    and not u.rotated and not u.obstacles and not u.leader and not hang):
                # OCR 한 줄 라벨(KR_OM 18쪽 명판 그림 'V = Viton (FPM) -20°C up to 180°C'): 원래 글자 폭에서 두 줄로
                # 접혀 아래 줄과 부딪히면 5pt 까지 줄었다 → 오른쪽이 정말 비어 있으면(다른 문구 없고 그림 화소도 흰색)
                # 원래 폭의 40% 까지 넓혀 한 줄로 쓴다
                rx = min([o.rect.x0 for o in others if o.rect.x0 >= u.rect.x1 - 1
                          and min(o.rect.y1, u.rect.y1) - max(o.rect.y0, u.rect.y0) > 0.3 * u.rect.height]
                         + [page.rect.x1 - 15])
                wide = min(rx - 3, u.rect.x1 + 0.4 * u.rect.width) - u.rect.x0
                if wide > max(box_w, u.rect.width) + 2:
                    s3, ls3, ok3, _w3 = fit_text(u.ko, font, u.rect.width, u.rect.height, wide, u.rect.height,
                                                 base, cfg, 0.0, u.first_w, None, wide)
                    if ok3 and len(ls3) == 1 and s3 >= 0.85 * base:
                        need = min(wide, font.text_length(ls3[0], fontsize=s3) + 1.0)
                        zone = fitz.Rect(u.rect.x1 + 0.5, u.rect.y0 + 0.5, u.rect.x0 + need + 1.0, u.rect.y1 - 0.5)
                        blank = zone.width <= 0.5
                        if not blank:
                            try:
                                pz = page.get_pixmap(clip=zone, dpi=96, colorspace=fitz.csGRAY)
                                dark = sum(1 for v in pz.samples if v < 170)
                                blank = dark <= 0.01 * max(1, pz.width * pz.height)
                            except Exception:
                                blank = False
                        if blank:
                            pl3, ar3, ls3 = _place_lines(u, font, s3, ls3)
                            if not _conflicts(u, pl3, s3, font, others):
                                size, lines, placed, area, fixed = s3, ls3, pl3, ar3, True
                                box_w = wide
                                sz = 4.0  # 아래 축소 반복은 건너뛴다
            # 크기를 0.25pt씩 줄이며(최소 4pt) 다른 문구를 침범하지 않는 첫 크기를 찾는다
            while sz > 4.0 + 1e-6:
                sz = max(4.0, sz - 0.25)
                ls = wrap_text(u.ko, font, sz, box_w, hang, u.first_w, lim_fn)
                if lim_fn:
                    u._lim = (lambda k, s2, _f=lim_fn, _ww=box_w: _f(k, s2, _ww))
                pl, ar, ls = _place_lines(u, font, sz, ls)
                if not _conflicts(u, pl, sz, font, others):
                    size, lines, placed, area, fixed = sz, ls, pl, ar, True
                    break
            u.used_size = size
            if fixed:
                if size < base - 0.6:
                    u.notes.append(f"FIT_SMALLER(겹침 방지로 {size:.1f}pt 축소)")
            else:
                u.notes.append("TEXT_OVERLAP(공간 부족 - 확인 필요)")
        if u.ocr:
            color = tuple(u.fg) if u.fg else (0, 0, 0)
        else:
            color = fitz.sRGB_to_pdf(u.color) if hasattr(fitz, "sRGB_to_pdf") else (0, 0, 0)
        plans.append((u, fname, size, placed, area, color))

    # 1-0) 목록 항목이 번역으로 줄어 생긴 빈 줄: 다음 항목을 글머리 기호와 함께 위로 당긴다
    moved_marks = compact_list_gaps(page, units, plans) if getattr(cfg, "compact_lists", True) else []

    # 1-1) 겹침/페이지 밖 검사 (최종 검사용)
    fonts_obj = {"OMKO": fonts["regular"]["font"], "OMKOB": fonts["bold"]["font"]}
    for i in range(len(plans)):
        ui, ai = plans[i][0], plans[i][4]
        if not page.rect.contains(ai):
            ui.notes.append("PAGE_OVER(페이지 밖으로 나감)")
        bi = _line_boxes(plans[i][3], plans[i][2], fonts_obj[plans[i][1]])
        for j in range(i + 1, len(plans)):
            uj, aj = plans[j][0], plans[j][4]
            if (ai & aj).is_empty:
                continue
            bj = _line_boxes(plans[j][3], plans[j][2], fonts_obj[plans[j][1]])
            if any((a & b).width > 1.5 and (a & b).height > 0.5 for a in bi for b in bj
                   if not (a & b).is_empty):
                ui.notes.append(f"TEXT_OVERLAP(다른 문구와 겹침: {uj.text[:20]})")

    # 2) 원문 제거. 주석(스탬프/Markup/링크)은 main 에서 미리 떼어 두었다가 저장 직전에 그대로 다시 붙인다
    #    (리댁션은 겹치는 주석을 지워 버리므로)
    #  2-1) 번역할 문구의 밑줄만 먼저 제거 (번역문 폭에 맞춰 4단계에서 다시 그림)
    try:
        ul_done = remove_underlines(page, [u for u in todo if not u.ocr and not u.leader])
    except Exception:  # noqa: BLE001
        ul_done = set()
    stats["ul_removed"] = sum(len(u.uls) for u in todo if id(u) in ul_done)
    #  2-2) 글자 제거: 네이티브 텍스트는 리댁션(그림/선은 보존), OCR 영역의 숨은/깨진 텍스트층도 제거
    n_redact = 0
    any_ocr = any(u.ocr for u in todo)
    try:
        page_words = [fitz.Rect(w[:4]) for w in page.get_text("words")] if any(not u.ocr for u in todo) else []
    except Exception:  # noqa: BLE001
        page_words = []
    vclips: dict[int, list] = {}  # 문구별 줄마다 (위 한계, 아래 한계): 2차 지우기도 같은 한계를 지킨다
    page_chars = None  # 글자 단위 상자 (필요할 때만 읽음)
    clean_chars = None  # 글자깨짐 쪽의 멀쩡한 글꼴 글자 상자 (필요할 때만 읽음)
    for u in todo:
        if not u.ocr:
            # 문구 전체 상자가 아니라 '원문 줄마다, 글자가 실제로 찍힌 영역'만 지운다
            # → 상자 안에 걸친 다른 글자(번호 '2.', 수식 기호, 이웃 줄)를 지우지 않음
            src_lines = u.lines or [(u.rect.x0, u.rect.y0, u.rect.x1, u.rect.y1, u.origin_y, u.size)]
            own = [fitz.Rect(l[:4]) for l in src_lines]
            vc = vclips.setdefault(id(u), [])
            nr = getattr(u, "_num_rect", None)
            for ln in src_lines:
                ink = _line_ink(ln) if (u.size and not u.rotated) else fitz.Rect(ln[:4])
                r = fitz.Rect(ink.x0 + 0.3, ink.y0 + 0.2, ink.x1 - 0.3, max(ink.y1 - 0.2, ink.y0 + 0.6))
                if nr is not None and ln is src_lines[-1]:
                    r.x1 = min(r.x1, nr.x0 - 0.3)  # 목차 쪽번호는 원래 글자 그대로 남긴다
                top, bot = -1e9, 1e9
                if not u.rotated and u.source != "native-ocr":
                    top, bot = _spare_rows(r, fitz.Rect(ln[:4]), own, page_words)
                    r.y0, r.y1 = max(r.y0, top), min(r.y1, bot)
                vc.append((top, bot))
                if not u.rotated and u.source != "native-ocr":  # 글자깨짐 쪽은 글자 상자를 믿을 수 없음
                    # 줄 끝에 살짝 걸친 이웃 글자(세로 분수 '1/10', 기호)는 피한다: 폭의 절반 이상이 이 줄 밖에 있는 낱말
                    lr = fitz.Rect(ln[:4])
                    for wr in page_words:
                        if not wr.intersects(r) or wr.width <= 0:
                            continue
                        if min(wr.y1, lr.y1) - max(wr.y0, lr.y0) < 0.5 * min(wr.height, lr.height):
                            continue  # 위·아래 줄의 낱말이 살짝 걸친 것: 같은 줄의 이웃 글자가 아니다
                        inside = max(0.0, min(wr.x1, lr.x1) - max(wr.x0, lr.x0))
                        if inside >= 0.5 * wr.width:
                            continue
                        right = (wr.x0 + wr.x1) / 2 > (r.x0 + r.x1) / 2
                        # 띄어쓰기 없이 붙은 '⑥If' 처럼 낱말 하나가 줄 밖 기호와 이 줄 첫 글자를 함께 품으면,
                        # 낱말 전체를 피하면 이 줄의 'If' 가 안 지워져 한글과 겹친다 → 글자 단위로 줄 밖 글자만 피한다
                        if page_chars is None:
                            page_chars = _page_char_boxes(page)
                        chs = [c for c in page_chars if c.intersects(wr)
                               and min(c.y1, lr.y1) - max(c.y0, lr.y0) > 0.3 * min(c.height, lr.height)]
                        if chs:
                            if right:
                                out = [c for c in chs if (c.x0 + c.x1) / 2 > lr.x1 - 0.1]
                                if out:
                                    r.x1 = min(r.x1, min(c.x0 for c in out) - 0.1)
                            else:
                                out = [c for c in chs if (c.x0 + c.x1) / 2 < lr.x0 + 0.1]
                                if out:
                                    r.x0 = max(r.x0, max(c.x1 for c in out) + 0.1)
                        elif right:
                            r.x1 = min(r.x1, wr.x0 - 0.1)
                        else:
                            r.x0 = max(r.x0, wr.x1 + 0.1)
                pieces = [r]
                if u.source == "native-ocr" and not u.rotated:
                    # 글자깨짐 쪽: 깨진 글꼴 줄에 걸친 멀쩡한 글꼴 글자(머리글 끝 'B' 위에 걸친 쪽 번호 도장의 '3')는
                    # 지우지 않는다. 지우기는 글자 상자가 조금만 겹쳐도 지우므로, 그 글자 자리만 비켜서 나눠 지운다
                    if clean_chars is None:
                        clean_chars = clean_char_boxes(page)
                    pieces = _split_around(r, fitz.Rect(ln[:4]), clean_chars)
                for pr in pieces:
                    if pr.is_empty:
                        continue
                    page.add_redact_annot(pr, fill=(1, 1, 1) if cfg.whiteout else False)
                    n_redact += 1
        elif has_text_layer and u.source == "ocr-page":
            page.add_redact_annot(fitz.Rect(u.rect) + (-1, -1, 1, 1), fill=False)
            n_redact += 1
    for b, g, dy in moved_marks:  # 옮길 글머리 기호의 원래 글자 (기호 글자 칸 안만)
        bb = g["bbox"]
        page.add_redact_annot(fitz.Rect(bb.x0 + 0.2, g["y"] - 0.7 * g["size"], bb.x1 - 0.2, g["y"] + 0.15 * g["size"]),
                              fill=False)
        n_redact += 1
    if n_redact:
        pin_text_linewidth(page)  # 지우는 글자 묶음에 든 외곽선 굵기를 남은 글자가 잃지 않게
        apply_redactions(page, cfg.whiteout and not any_ocr)
        # 확인: 잉크 영역만 좁게 지우면, 글꼴 상자가 큰 글자(차트 라벨 등)는 MuPDF 가 '덜 덮였다'고 보고 남겨 둔다
        # → 원문 낱말이 아직 남은 문구는 줄 상자 전체로 한 번 더 지운다 (안 그러면 영어 위에 한글이 겹쳐 찍힘)
        again = 0
        for u in todo:
            if u.ocr:
                continue
            want = {w for w in re.findall(r"[A-Za-z]{3,}", u.text)}
            if not want:
                continue
            src_lines = u.lines or [(u.rect.x0, u.rect.y0, u.rect.x1, u.rect.y1, u.origin_y, u.size)]
            own = [fitz.Rect(l[:4]) for l in src_lines]
            # 이 문구의 줄 위에 있는 낱말만 본다: 상자가 겹친 이웃 줄('DVC6200: +/- 1%')의 낱말을
            # '덜 지워진 원문'으로 잘못 보고 줄 상자 전체를 지우면 이웃 줄이 사라진다
            left = {x for w in page.get_text("words", clip=u.rect + (-0.5, -0.5, 0.5, 0.5))
                    if _on_own_line(fitz.Rect(w[:4]), own)
                    for x in re.findall(r"[A-Za-z]{3,}", w[4])}
            if want & left:
                vc = vclips.get(id(u), [])
                for k, ln in enumerate(src_lines):
                    r = fitz.Rect(ln[:4])
                    if k < len(vc):  # 1차 때 피한 위·아래 행 글자는 2차에도 피한다
                        r.y0, r.y1 = max(r.y0, vc[k][0]), min(r.y1, vc[k][1])
                    if not u.rotated and u.source != "native-ocr":  # 줄 상자 전체로 넓혔으니 다시 확인
                        t2, b2 = _spare_rows(r, fitz.Rect(ln[:4]), own, page_words)
                        r.y0, r.y1 = max(r.y0, t2), min(r.y1, b2)
                    if r.is_empty:
                        continue
                    page.add_redact_annot(r, fill=False)
                    again += 1
        if again:
            apply_redactions(page, False)
            stats["redact_retry"] = again
    #  2-2b) 텍스트 줄과 한 문단으로 합친 윤곽선 글자 줄: 그 줄 안에 '완전히 들어간' 글자 도형만 지운다
    #        (줄에 걸친 괘선·밑줄 밖의 선은 그대로. 글자 하나 = 도형 하나라 줄 상자로 정확히 지워진다)
    ol_units = [u for u in todo if u.outline_lines]
    if ol_units and hasattr(fitz, "PDF_REDACT_TEXT_NONE"):
        kw = _redact_kw(page)
        kw["graphics"] = getattr(fitz, "PDF_REDACT_LINE_ART_REMOVE_IF_COVERED", 1)
        kw["text"] = fitz.PDF_REDACT_TEXT_NONE
        # 지운 수는 최종검사와 같은 기준(선·도형 상자별)으로 센다: 여러 글자를 한 경로로 그린 윤곽선 글자는 일부만 지워져
        # 개수는 그대로인데 상자가 바뀌어 '원본 선/도형이 빠진 쪽'으로 잘못 표시됐다 (STG 0008-0010 9772·9781쪽 다국어 설명서)
        def _dsig():
            c_ = Counter()
            for d_ in page.get_cdrawings():
                r_ = fitz.Rect(d_["rect"]) * page.rotation_matrix
                c_[(round(r_.x0), round(r_.y0), round(r_.x1), round(r_.y1), d_.get("type"))] += 1
            return c_
        try:
            s0 = _dsig()
        except Exception:  # noqa: BLE001
            s0 = None
        for u in ol_units:
            for r in u.outline_lines:
                page.add_redact_annot(fitz.Rect(r) + (-0.8, -0.8, 0.8, 0.8), fill=False)
        redact_keep_tj(page, **kw)
        if s0 is not None:
            try:
                stats["ul_removed"] += sum((s0 - _dsig()).values())
            except Exception:  # noqa: BLE001
                pass
    #  2-3) 옮겨 그릴 아이콘의 원래 도형만 지운다 (글자·그림·다른 선은 그대로)
    icon_units = [u for u in todo if getattr(u, "_icon_seq", None)]
    if icon_units and hasattr(fitz, "PDF_REDACT_TEXT_NONE"):
        kw = _redact_kw(page)
        kw["graphics"] = getattr(fitz, "PDF_REDACT_LINE_ART_REMOVE_IF_COVERED", 1)
        kw["text"] = fitz.PDF_REDACT_TEXT_NONE
        for u in icon_units:
            for tok in u._icon_seq:
                if tok in u.icon_img:
                    continue
                page.add_redact_annot(u.icon_map[tok] + (-0.6, -0.6, 0.6, 0.6), fill=False)
                stats["ul_removed"] += len(u._icon_paths.get(tok, []))
        redact_keep_tj(page, **kw)
        # 그림 아이콘: 그 그림만 지운다 (안쪽으로 조금 줄인 상자: 붙어 있는 다른 그림은 건드리지 않는다)
        img_toks = [(u, t) for u in icon_units for t in u._icon_seq if t in u.icon_img]
        if img_toks and hasattr(fitz, "PDF_REDACT_IMAGE_REMOVE"):
            kw = _redact_kw(page)
            kw["images"] = fitz.PDF_REDACT_IMAGE_REMOVE
            kw["text"] = fitz.PDF_REDACT_TEXT_NONE
            for u, t in img_toks:
                r = u.icon_map[t]
                page.add_redact_annot(fitz.Rect(r.x0 + 1, r.y0 + 1, r.x1 - 1, r.y1 - 1), fill=False)
            redact_keep_tj(page, **kw)
        elif img_toks:
            for u in icon_units:
                keep = [t for t in u._icon_seq if t in u.icon_img]
                u.obstacles += [u.icon_map[t] for t in keep]
                u._icon_seq = [t for t in u._icon_seq if t not in keep]
    elif icon_units:  # 구버전 PyMuPDF: 도형만 지울 수 없음 → 아이콘은 제자리 장애물로
        for u in icon_units:
            u.obstacles += [u.icon_map[t] for t in u._icon_seq]
            u._icon_seq = []
    #  2-4) 문장 속 네모 번호의 빈 테두리 지우기 (번호는 ①② 로 번역문 안에 들어감)
    co_units = [u for u in todo if u.callouts]
    if co_units and hasattr(fitz, "PDF_REDACT_TEXT_NONE"):
        kw = _redact_kw(page)
        # (테두리 선은 'REMOVE_IF_COVERED' 로는 지워지지 않는다 → 네 변 위의 작은 점만 '닿으면 지우기'로:
        #  점이 테두리 선 위에만 있으므로 다른 선·밑줄은 건드리지 않는다)
        kw["graphics"] = getattr(fitz, "PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED", 2)
        kw["text"] = fitz.PDF_REDACT_TEXT_NONE
        try:
            n0 = len(page.get_cdrawings())
        except Exception:  # noqa: BLE001
            n0 = None
        for u in co_units:
            for c in u.callouts:
                x0, y0, x1, y1 = c
                cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
                for px, py in ((cx, y0 + 0.8), (cx, y1 - 0.8), (x0 + 0.8, cy), (x1 - 0.8, cy)):
                    page.add_redact_annot(fitz.Rect(px - 0.15, py - 0.15, px + 0.15, py + 0.15), fill=False)
        redact_keep_tj(page, **kw)
        if n0 is not None:
            try:
                stats["ul_removed"] += max(0, n0 - len(page.get_cdrawings()))
            except Exception:  # noqa: BLE001
                pass

    # 3) OCR 영역: 원본 배경색으로 영어를 덮는 패치 (표 셀이면 괘선을 침범하지 않게 셀 안쪽으로 제한)
    for u, _fn, _sz, _ls in rot_plans:  # 세로 윤곽선 글자(눕힌 도면 쪽 머리말): 원문 글자 줄마다 덮는다
        if not u.ocr:
            continue
        for r in [fitz.Rect(r) + (-1.2, -1.2, 1.2, 1.2) for r in u.ocr_lines] or [fitz.Rect(u.rect)]:
            page.draw_rect(r, color=None, fill=tuple(u.bg) if u.bg else (1, 1, 1), width=0, overlay=True)
            stats["drawn"] += 1
    # 원문으로 남는 OCR 줄 (줄 간격이 좁은 3개 언어 제목 '3. Safety instructions' / '3. Consignes de sécurité': 영어 줄을 덮는
    # 배경이 아래 프랑스어 줄 윗부분을 가려 'é'·'C' 가 잘렸다 - STG 0008-0010 9781쪽)
    kept_lines = [fitz.Rect(tuple(r)[:4]) for v in units if v.ocr and not v.ko and not v.rotated and v.text
                  for r in (v.ocr_lines or [tuple(v.rect)])]

    def _spare_kept(patch, u):
        ys = [tuple(r)[:4] for r in (u.ocr_lines or [tuple(u.rect)])]
        top, bot = min(r[1] for r in ys), max(r[3] for r in ys)
        lim = 0.4 * max(u.size or 0.0, 4.0)
        p_ = fitz.Rect(patch)
        for w in kept_lines:
            if min(p_.x1, w.x1) - max(p_.x0, w.x0) <= 1:
                continue
            if w.y0 >= bot - lim:
                p_.y1 = min(p_.y1, max(bot + 0.2, w.y0 - 0.3))
            elif w.y1 <= top + lim:
                p_.y0 = max(p_.y0, min(top - 0.2, w.y1 + 0.3))
        return p_
    for u, fname, size, placed, area, color in plans:
        if not u.ocr:
            continue
        # 원문 글자 줄마다 덮는다 (문구 상자 전체를 칠하면, 상자가 그림까지 넓게 잡힌 경우 그림이 지워진다)
        src = [fitz.Rect(r) + (-1.2, -1.2, 1.2, 1.2) for r in u.ocr_lines] or [fitz.Rect(u.rect) + (-1.2, -1.2, 1.2, 1.2)]
        patches = src + [area + (-0.6, -0.6, 0.6, 0.6)] + [ul["rect"] + (-0.6, -0.6, 0.6, 0.6) for ul in u.uls]
        if u.source == "ocr-image" and u.cell is not None:
            # 표 그림 칸: OCR 줄 상자가 첫 글자를 덜 잡으면('during' 의 d) 글자 조각이 남는다 → 칸 안쪽 전체를 덮는다.
            # 같은 칸에 번역 안 하는 다른 글이 있으면(원문 유지 칸) 덮지 않는다
            inner = u.cell + (1.5, 1.5, -1.5, -1.5)
            if not inner.is_empty and not any(v is not u and not v.ko and (v.rect & inner).get_area() > 0
                                              for v in units):
                patches.append(inner)
        for patch in patches:  # 원본 밑줄도 덮는다 (번역문 폭에 맞춰 4단계에서 다시 그림)
            if u.cell is not None:
                patch &= (u.cell + (1.5, 1.5, -1.5, -1.5))
            elif kept_lines:
                patch = _spare_kept(patch, u)
            if patch.is_empty:
                continue
            page.draw_rect(patch, color=None, fill=tuple(u.bg) if u.bg else (1, 1, 1), width=0, overlay=True)
            stats["drawn"] += 1

    # 3-1) 글자 뒤 그림자 그림: 제목 글자 바로 뒤에 같은 글자 모양의 회색 그림자가 '그림'으로 따로 깔린 경우
    #      (Sferaco 볼밸브 데이터시트 제목 '3 PIECES BALL VALVES' 상자) 글자를 지워도 그림자 영어가 남아
    #      번역문이 그 위에 덮어 찍혔다 → 그 그림의 바탕색으로 번역문 자리를 덮는다
    stats["drawn"] += cover_text_shadow_images(page, [pl for pl in plans if not pl[0].ocr])

    # 4) 한글 쓰기 (한글 글꼴에 없는 기호는 대체 글꼴로) + 밑줄 다시 그리기
    insert_font(page, "OMKO", fonts["regular"])
    if fonts["bold"]["font"]:
        insert_font(page, "OMKOB", fonts["bold"])
    fb_used: set = set()
    for u, fname, size, placed, area, color in plans:
        mix = fonts_obj[fname]
        seq = list(getattr(u, "_icon_seq", None) or [])
        for x, y, ln in placed:
            for m in ICON_RUN_TEXT_RE.finditer(ln):  # 아이콘 자리: 원래 아이콘 도형을 이 자리로 옮겨 그린다
                if not seq:
                    break
                tok = seq.pop(0)
                r = u.icon_map[tok]
                xr = x + mix.text_length(ln[:m.start()], fontsize=size)
                wr = mix.text_length(m.group(0), fontsize=size)
                cy = (r.y0 + r.y1) / 2
                oy = next((l[4] for l in u.lines if l[1] - 1 <= cy <= l[3] + 1), u.origin_y)
                dx = xr + (wr - r.width) / 2 - r.x0
                dy = (y + (cy - oy)) - cy
                if tok in u.icon_img:  # 그림 아이콘: 같은 그림을 새 자리에, 글줄 높이에 맞춰 줄여서
                    # (원본은 아이콘 줄만 줄 간격이 넓다. 번역문은 줄 간격이 고르므로 원래 크기면 위아래 줄을 덮는다)
                    k = min(1.0, _icon_fit_h(size) / max(r.height, 1e-6))
                    iw, ih = r.width * k, r.height * k
                    ix = xr + (wr - iw) / 2
                    icy = y - 0.36 * size  # 글줄 가운데
                    try:
                        page.insert_image(fitz.Rect(ix, icy - ih / 2, ix + iw, icy + ih / 2), xref=u.icon_img[tok],
                                          keep_proportion=False)
                    except Exception:  # noqa: BLE001
                        pass
                else:
                    stats["drawn"] += _redraw_icon(page, u._icon_paths.get(tok, []), dx, dy)
            # 아이콘 자리의 공백(NBSP)은 그리지 않고 자리만 건너뛴다 (줄인 한글 글꼴에 없는 글자라 □로 찍힘)
            for k, part in [(kk, pp) for kk, pp0 in mix.runs(ln) for pp in re.split("(" + NBSP + "+)", pp0) if pp]:
                if part[0] == NBSP:
                    x += mix.text_length(part, fontsize=size)
                    continue
                fn = fname
                if k >= 0:
                    fb = mix.fallbacks[k]
                    fn = fb["name"]
                    if fn not in fb_used:
                        insert_font(page, fn, fb)
                        fb_used.add(fn)
                page.insert_text(fitz.Point(x, y), part, fontname=fn, fontsize=size, color=color)
                x += mix.font_of(k).text_length(part, fontsize=size)
        if id(u) in ul_done or (u.ocr and u.uls):  # OCR: 원본 밑줄은 3단계 패치로 덮였다
            for x0, x1, y, th, col in _underline_spans(u, placed, size, mix):
                page.draw_rect(fitz.Rect(x0, y, x1, y + th), color=None, fill=col, width=0, overlay=True)
                stats["drawn"] += 1
    for b, g, dy in moved_marks:  # 위로 옮긴 글머리 기호: 원래와 같은 기본 글꼴·크기·색으로
        # (insert_text 의 기본 글꼴은 Latin-1 밖 글자('–' en dash)를 '·' 로 찍는다 → 유니코드 글자 그대로 쓰는 TextWriter)
        tw = fitz.TextWriter(page.rect, color=g["color"])
        tw.append(fitz.Point(g["x"], g["y"] + dy), g["text"], font=_b14_font(g["font"]), fontsize=g["size"])
        tw.write_text(page)
        stats["drawn"] += 1
    for u, fname, size, lines in rot_plans:  # 회전 글자
        mix = fonts_obj[fname]
        color = fitz.sRGB_to_pdf(u.color) if hasattr(fitz, "sRGB_to_pdf") else (0, 0, 0)
        up = u.dirn[1] < 0  # 위로 읽는 글자(rotate=90): 글자 윗부분이 왼쪽, 다음 줄은 오른쪽
        L = u.rect.height
        for k, ln in enumerate(lines):
            tw = mix.text_length(ln, fontsize=size) if hasattr(mix, "text_length") else 0.0
            off = (L - tw) / 2 if u.align == "center" and tw < L else 0.0
            if u.align == "right" and tw < L:
                off = L - tw  # (오른쪽 맞춤 세로 머리말: 줄 끝을 원문 줄 끝에)
            if up:
                x, y, rot = u.rect.x0 + 0.8 * size + k * size * LINE_H, u.rect.y1 - off, 90
            else:
                x, y, rot = u.rect.x1 - 0.8 * size - k * size * LINE_H, u.rect.y0 + off, 270
            for kk, part in mix.runs(ln):
                fn = fname
                if kk >= 0:
                    fb = mix.fallbacks[kk]
                    fn = fb["name"]
                    if fn not in fb_used:
                        insert_font(page, fn, fb)
                        fb_used.add(fn)
                page.insert_text(fitz.Point(x, y), part, fontname=fn, fontsize=size, color=color, rotate=rot)
                adv = mix.font_of(kk).text_length(part, fontsize=size)
                y = y - adv if up else y + adv
    return stats


def draw_layout_debug(src: str, units: list[Unit], pages: list[int], dst: str, scopes: Optional[dict] = None) -> int:
    """레이아웃 점검용 PDF: 인식한 문구 상자를 원본 위에 번호와 함께 표시 (API 사용 안 함).
    빨강=번역 대상, 회색=원문 유지, 초록=표 칸. 상자끼리 겹치거나 한 문장이 여러 상자로 쪼개졌는지 확인."""
    doc = fitz.open(src)
    by_page: dict[int, list[Unit]] = {}
    for u in units:
        by_page.setdefault(u.page, []).append(u)
    for pno in pages:
        page = doc[pno]
        normalize_rotation(page)
        for k, u in enumerate(by_page.get(pno, []), 1):
            col = (0.85, 0.1, 0.1) if u.status == "PENDING" else (0.55, 0.55, 0.55)
            if u.cell is not None:
                page.draw_rect(u.cell, color=(0.1, 0.6, 0.2), width=0.4, overlay=True)
            page.draw_rect(u.rect, color=col, width=0.6, overlay=True)
            page.insert_text(fitz.Point(u.rect.x0, max(u.rect.y0 - 0.8, 5)), f"{k}",
                             fontsize=5, color=(0, 0, 0.9), overlay=True)
        ok, why = (scopes or {}).get(pno, (True, ""))
        n_tr = sum(1 for u in by_page.get(pno, []) if u.status == "PENDING")
        head = (f"p.{pno + 1}  {'번역' if ok else '원문 유지'}" + (f" - {why}" if why else "")
                + f"   |  번역할 문구 {n_tr}개 / 전체 {len(by_page.get(pno, []))}개"
                + "   |  빨강=번역  회색=원문 유지  초록=표 칸")
        try:  # 한글 안내 (PyMuPDF 내장 한글 글꼴)
            page.insert_text(fitz.Point(4, 9), head, fontname="korea", fontsize=7,
                             color=(0.8, 0, 0) if ok else (0.35, 0.35, 0.35))
        except Exception:  # noqa: BLE001
            page.insert_text(fitz.Point(4, 8), f"p.{pno + 1} {'TRANSLATE' if ok else 'KEEP'}  red=translate "
                             "grey=keep green=table-cell", fontsize=6, color=(0, 0, 0.9))
    select_pages_safe(doc, pages)
    save_pdf_safe(doc, Path(dst))
    doc.close()
    return len(pages)


def parse_pages(spec: str, n: int) -> list[int]:
    out: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            a = int(a) if a else 1
            b = int(b) if b else n
            out += list(range(a - 1, min(b, n)))
        else:
            out.append(int(part) - 1)
    return sorted({p for p in out if 0 <= p < n})


# ─── 페이지 분석 결과 캐시 ────────────────────────────────────────────────
# "페이지 분석"(prepare_units)은 매 실행 재계산되어 대형 문서에서 가장 오래 걸린다.
# 그 결과는 '파일 내용 + 설정'만으로 결정되므로, 보호 토큰화(classify_unit) 직전 상태를
# 캐시해 두고 같은 파일·설정을 다시 돌릴 때 분석을 통째로 건너뛴다.
# classify_unit/fix_ocr_tokens(용어집·수정번역 반영)은 매번 다시 실행하므로, 용어집이나
# 수정 번역을 바꿔도 즉시 반영된다(→ 그래서 그 둘은 캐시 키에 넣지 않는다).
# 안전 원칙: 키/스키마가 조금이라도 안 맞거나 역직렬화가 실패하면 그냥 다시 계산한다
# (느려질 뿐, 결과는 절대 달라지지 않는다).
UNITS_CACHE_SCHEMA = 145  # 145: 외국어 단의 짧은 제목·홀로 남은 OCR 낱말 원문(9781·9787), 글자깨짐 쪽 나란한 항목 줄 나누기(9659)·윤곽선 글머리 네모(9781), 옆 단과 섞여 읽힌 병기 덩어리·쓰레기 글자 줄 원문(9793·9787), 밑줄 신호 Tag 화면 시안 원문(9841), 주소·연락처 줄 원문(9661), 작은 표 행은 양쪽 정렬로 잇지 않음(9688), 공식 라벨 원문(9806)·코드 머리글 행은 양쪽 정렬 아님(10019), 'a/' 항목 기호(10040), 낱말마다 따로 저장된 양쪽 정렬 줄 잇기(9864), 신호 목록 비트 번호·붙여 쓴 식별자 원문, 영어 열의 약한 외국어 칸은 영어, 1씩 늘어나는 주소 열·머리글이 품번이 아닌 번호 열은 부품 목록 아님(STG 9929·9930). 143: 부품 목록 머리글이 위쪽 행·한 칸에 붙은 표, 빈칸 든 품번(4440 ABB), 설명 줄과 사양값 줄 따로(4915). 142: 그림 속 입출력 수·장치 번호·밑줄 식별자 원문(STG 6154 '8 AI'·'CCM 1'·'OM4_V1V2'), ZapfDingbats ✱ 글머리표(4116), 표제란 날짜+사람 이름 원문(4440), 1pt Type3 글자로 그린 세로 괘선 빼기(4440~4442 ABB 부품 목록). 141: 표 행 되풀이 묶지 않기(STG 2415), 코드 범례 행 다음 설명 줄(2426), 상표+모델 번호 원문(2686 SITRANS P320). 140: 빈 줄 사이 묶음의 이어지는 줄 간격(STG 1748), 영어 + 괄호 속 외국어 원어(2418), U+2010 줄끝 하이픈 조각 잇기·표 칸 안 하이픈 뒷조각(2524·2554·2597), 29칸 밀린 GID 글꼴 풀기(2573·2707·2708), 깨진 'Page $ of' 바닥글 원문(2173), 글머리 기호 아래로 돌아가는 둘째 줄·사이 줄 건너뛰어 합치지 않기·Impact 굵게(2082), 'GENERAL NOTES' 많은 P&ID 도면 판정(1828), vibration/sine/formula 영어. 139: 독·영 '|' 나란한 칸의 영어 쪽 번역(STG 1537·1538), timer 영어(1562), Wingdings ● 글머리표 'y'(1533·1554), 윤곽선 두 줄 제목 줄 상자 넓히기(1624). 138: 영어 항목 이름 + 외국 회사명('Supplier: BOLL & KIRCH FILTERBAU')은 섞인 문구, primer 는 영어(STG 1365·1371). 137: 방폭 표시 코드(II 2G·Ex h·IIC·Gb) 원문(STG 955), 하이픈으로 나뉜 영어 낱말은 언어 전환 아님(1150), 다국어 깃발 칸 쪽의 영어 제목·머리말·바닥글 번역(1314), 로고 밑 문서 제목 낱말은 상표 문구 아님. 136: 설명서 쪽의 운전 화면(DCS/HMI) 캡처 그림 원본(STG 719·720), 그림자처럼 겹쳐 그린 중복 글 쪽 전체에서 빼기(709·708), 이음 글자 Ɵ·Ʃ → ti·tt(3쪽), 영어로도 쓰는 낱말·줄바꿈 하이픈 낱말 언어 판정(19·864). 135: 가로 영역 안 세로 라벨 찾기(STG 1662), 세로 라벨 오른쪽 괘선이 넓힌 상자 안(1646), 색 띠 경계 줄 나누기 허용 폭(1644), 부품 표 범위는 각주·DN 표 머리줄에서 끝(1644). 134: 색 띠 위·아래 변에서 OCR 줄 나누기(표 머리줄과 첫 행 붙음), 값 열 옆 세로 라벨 원문, 규격 번호 뒤 Part N 보호 (STG 1644·1646). 133: 세로 윤곽선 글자는 가로 OCR 에서 지우기(표 첫 열 세로 라벨), Sp.p.·Fig. 열 부품 표 BOM (STG 1644). 132: 세로 윤곽선 OCR 오검출 거르기(도면 치수·날짜·문서번호·잘못 읽은 한 낱말, STG 2398·2641·4914). 131: 세로 윤곽선 글자 OCR(눕힌 도면 쪽 머리말)·스캔 쪽 그림 위 윤곽선 설명·양식 점선 지우고 읽기·하늘색 칸 이름·큰 제목 줄 상자 겹침·표 칸 NPS 로고 오판·모델 제목 원문. 130: 윤곽선 쪽 OCR 표 칸 붙이기(선분 경로 괘선 포함)·세로 괘선에서 줄 나누기·옆 칸 행 맞춰 나누기·벡터 쪽 OCR 굵기·코드 줄 원문·괘선 지우고 읽기·밑줄 다시 그리기·제목 크기 문서 통일·목차 열 맞춤·모델명 원문·외국어 쪽 짧은 라벨 원문 (KR_OM Sferaco·ARI) / 129: 코드표(ToUnicode) 없는 Type0 글꼴 글자를 같은 글꼴 모양으로 풀기(WIKA 압력계 데이터시트 이어진 줄·엉터리 글자, Elmo Rietschle 글머리표 ƒ), 글자깨짐 쪽 그림 속 설명 상자 OCR(영어 줄 번역·독일어 줄 원문, Franke 사이펀 그림), 트리 창 오판(소문자 줄), 괘선 없는 2열 표에서 빈칸 하나로 붙은 두 칸 나누기(Elmo 6쪽 문서 표), 표로 못 바꾼 Wingdings 줄 앞 글자는 글머리 기호(Elmo 체크표시 '9') / 128: 글자깨짐 쪽 공백 코드로 깨진 줄 앞 번호 살리기(Franke 목차 2·4장 번호만 크게 남음), 본문 단 가운데 맞춘 한 줄 글 가운데 정렬(Franke 11쪽 강조 문장), 표 항목 번호 열·';'·빈칸으로 나뉜 Tag 칸·머리 칸 문서 번호·날짜·표 행의 원문 유지 이름도 번역문 크기로 (STG 0008-0010 문서 목록) / 127: 같은 색 띠가 맞닿은 이음매는 괘선 아님(줄마다 회색 띠 NOTE! 상자 문장 잇기), 숫자 없는 대문자 낱말('NOTE!')은 줄 끝 '-' 번호의 이어짐 아님, 여러 조각으로 그린 가려진 줄·가려진 글과 같은 자리의 보이는 같은 글 (STG 0008-0010 원본 806쪽 CJC NOTE! 상자·1056쪽 운반 경고 상자 겹침) / 126: 글자깨짐 쪽 OCR 이 건너뛴 줄을 원본 줄 상자로 다시 읽기·같은 칸 줄 잇기·깨진 각주 번호 뒤 줄 따로·쪽 번호 낱말 순서 (STG 0008-0010 Franke 18·19쪽), 줄 속 아이콘 양옆 공백 허용해 문장 잇기(KTR 기호 문장), 칸 안 세로 괘선 나누기는 표 칸 경계와 맞을 때만(OIC 505 'of' 갈림), 아이콘 자체 테두리는 괘선 아님 / 125: 빈칸으로 열 맞춘 문서 번호 줄 나누기·문서 목록 행 묶지 않기·남은 원문 낱말 크기 통일 (0357 55쪽) / 124: 세로 쪽 그림의 부품 번호 범례도 원문(여러 줄 범례 묶음) (STG 0008-0009 84·103~124·142) / 123: 칸 안 세로 괘선으로 번역 단위 나누기, 값 옆 항목 이름(KKS:·Note:)이 아래 줄을 묶지 않음, 같은 열 줄 먼저 잇기, 내어쓰기 문단 가운데 정렬 오판, 아이콘 옆 설명 글 세로줄 맞춤, 가로 배치도 부품 범례 원문 (STG 0008-0009) / 122: 글자깨짐 쪽 제어문자 줄·글머리표 살려 OCR 글 넣기, OCR 뒤 표 판단 다시, 제목 줄 나누기, 안전 표지 신호어 원문, 병기 데이터 표 그림 원문 (STG 0008-0010 Franke·AEL) / 121: 주문 코드표 쪽 통째 원문(0042_1 13·25·38), 나란히 쓴 영어 조각·쌓인 언어별 머리글의 영어 낱말·깃발 칸 제목·로고 밑 상표 문구 (0042_1 55~60) / 120: 앞 공백 자리 체크박스 도형과 번역문 겹침 (0045_1 55) / 119: 스캔 표 줄무늬 행 번역 통일·OCR 상자 아래 줄 겹침 자르기 (0041 SKF 279) / 118: 제목 낱말 도면은 표제란 있을 때만, 문서 번호 표는 BOM 아님, BOM 표 통째 원문·옆 소제목 번역 (STG 5708·2307, 0045_1 565) / 117: 전부 번역 모드 보완(표제란 A3 도면 통째 원문, A4 도면은 제목·문장·Note 만, 짐작 도면 쪽은 번역, 도면 쪽 머리말 번역, 표 기호 머리글 원문 - STG 사전 점검) / 116: 전부 번역 모드 기본(데이터시트·도면·A3·인증서도 번역, 병기·BOM·Tag 열·운전 화면·안전 사유만 원문, 사용자 지시) / 115: 0045_1 누락 검토(도면 판단 쪽도 절 제목·설명 문장 번역, 문구 속 'certificates' 는 인증서 아님, 기호 범례 통일) / 114: STG 0008-0010 전 쪽 검토(Siemens 그림 번호 그림 원본, 트리 창 화면, 극소 글자, 목차 점선 �, 성적서·부품목록 제목, 데이터시트 가운데 쪽, 윤곽선 글머리표, 줄끝 하이픈 아이콘, 윤곽선 다국어 쪽 언어 판단·목차 오판·줄 잇기, 옆 단 점선 오판, 돌린 결선도 표제란, OCR 중복 줄 합치기, 작은 윤곽선 글씨 영역) / 113: 운전 화면(DCS/HMI) 캡처 쪽 원문 유지, 그림 아이콘을 문장 속으로 옮김, 프로그램 화면·기능 로직도 그림 원본, 그림에 가려진 글자 제외, Wingdings ✧ 글머리표 (STG 0008-0010) / 111: 0009 전체 검토(A3 카탈로그 펼침면·부록 표지·부록 카탈로그 묶음·기술자료 certificate 절·병기 오경보) / 110: 스캔 카탈로그 같은 자리 큰 제목을 모두 번역으로 통일 (0009 49~51, 사용자 요청) / 109: A3 카탈로그 펼침면 번역, 스캔 카탈로그 같은 자리 큰 제목 통일 (0009) / 108: 큰 문서 목록 쪽(Document List) 번역, 카탈로그 문구 쪽과 머리말이 같은 쪽·치수표 구속력 없음 문구도 카탈로그 (0045 rev.1) / 107: 한글 줄 잇기 보완(줄바꿈된 체크리스트 문장), 한글로만 된 쪽은 다듬지 않음 / 106: 영·한 병기 문서의 영어 섞인 제조사 한글 문단을 합쳐 다듬기, 짝 영어 문단은 번역 (0009) / 105: 누리집 주소 규칙 보정 / 104: 글자깨짐 쪽 목차 오판('IP 65' 행) 수정, OCR 못 읽은 행이 섞인 표 원문, 누리집 주소 원문 (0057) / 103: 2단 머리글 부품표·스캔 쪽 부품표 원문, 스캔 표 줄을 문장으로 세지 않음, 유니코드 분수 나사 규격 (0009) / 102: 감춰진 Wingdings 'Ø' 글머리표, 나사 규격 칸·큰 코드 글자·겹친 괄호 조각·스캔 세로 글자 원문 (0009) / 101: 부품목록(Parts List) 쪽은 같은 문서 다수결로 번역하지 않음 (0041 Mayr) / 100: 글자깨짐 쪽 OCR 뒤 줄 다시 잇기·번호 줄 바로잡기, TrueType 깨진 글꼴 사설 영역 글자는 아이콘 아님, 못 읽은 줄 앞 번호 남기기, 엉터리 OCR 조각 원문 (0041 SKF LAGD, 0057 SKF 목차) / 99: 숨은 OCR 글자층 + 윤곽선·조각 그림 쪽을 스캔 쪽으로(겹침 방지), 1비트 그림은 사진 아님, OCR 표 행·단위 칸·바닥글 로고 원문, 흰 상자에 가려진 줄, 흐름도 상자 문장 잇기 (0041) / 98: 카탈로그 쪽 BOM(부품목록 표)은 원문 유지, 표 밖 머리글 줄(Nº|Part|Material) 부품·재질 목록 원문, 영·한 병기 문서(원문 한글·짝 영어) 원문 유지 / 97: 쪽 위에서 아래로 이어지는 표의 반복 머리글은 머리말로 보지 않음(부품 목록 머리글만 한글) / 96: 용어집 쪽 인증서 오판 수정, 명판 그림 원문 유지, 겹쳐 그린 중복 글 제거, 거꾸로 그린 줄 순서 바로잡기, 색인 항목 줄마다 분리, 반반 갈린 데이터시트 묶음 번역(Page 4 I 6) (KSB 0045) / 95: 빼기 기호(−) 글머리표 인식 (항목 첫 줄만 따로 떨어져 4pt 로 줄던 문제), 괘선 없는 고장 조치표(보이지 않는 흰 상자·글 밑줄을 괘선으로 보지 않음, 칸 폭은 글 폭, 가짜 열 조각 제거, 약어·절 번호 참조 잇기) / 94: 카탈로그 범위는 문구 쪽과 그 사이만, 깨진 글꼴 칸이 섞인 표는 표 전체 원문 / 93: 제조사 카탈로그 쪽 번역(밸브·부품 데이터시트), 기호 글꼴 글자 모양으로 바로잡기(≤ ≥ < > ° • ■ –), 문장 속 도형 기호(Δ), 붙은 글머리표, 굵은 머리글 아래 값 칸 분리 / 92: 윤곽선 글자 목차를 줄마다 나누고 빠진 줄 다시 읽기 / 91: 같은 장 다수결로 부품목록·도면 쪽을 번역하지 않음 / 90: 점선 없이 'Page NN' 로 쪽 번호를 적은 목차도 목차 쪽, 괘선 없는 표의 외국어 열 / 89: 병기 판단을 낱말 빈도 사전으로(핀란드어·스웨덴어 등), 언어가 바뀌는 줄은 문구를 끊음 / 88: Fahrenheit 는 독일어 근거 아님 / 87: 글자 상자가 엉터리인 Type3 글꼴 바로잡기, 글자깨짐 쪽 줄 조각 잇기 / 86: 병기 문서는 영어만 번역(독일어·북유럽어·동유럽어·키릴 문자 판단, 외국어 전용 쪽도 원문 유지) / 85: 양쪽 정렬 3낱말 가운데 줄 / 84: 각주 번호(*2)) 줄은 글머리 항목 / 83: 본문이 통째로 그림인 쪽은 그림 OCR 글도 쪽 범위 판단에 포함 / 82: 목차 밑줄 제목 번역, 각주 목록 통일 / 81: 그림·표 제목+작업 단계가 있는 도면 판정 쪽은 매뉴얼 본문으로 번역 / 80: 쪼개진 외국어 낱말은 이웃 문구를 따름 / 79: 표 그림 칸 다시 읽기 결과 검증(엉터리면 칸 원문 유지) / 78: 영어/이탈리아어 병기 매뉴얼의 외국어 원문 유지, 엉터리 OCR 표 그림 원본 유지, 오인식 수치 문장 원문 / 77: 위치 번호 열 부품 목록, 카탈로그 데이터시트 설명문 기준 / 76: 보일러 정비 매뉴얼(그림 OCR 라벨 제외 판단, 도면 그림 라벨 원문, 문서 번호 줄, 오른쪽 정렬 오판) / 75·74·73: 0009 검토(품번 열 목록, 표의 새 행, 같은 값 반복, 쉼표 줄) / 72·71·70: 최종 검토(2줄 간격 문단, 약어 줄끝, 윤곽선 전용 쪽, 괘선 없는 부품목록, 가운데 상자 글) / 69~64: 그래프 쪽·CAD 표제란 쪽 원문(설명 문장만 번역), 리스트 키워드, 괘선 기반 표 찾기 / 63: 화면 캡처 판단을 문서 낱말 기준으로 / 62: 프로그램 화면 캡처 OCR 제외 / 61: 같은 머리말 장 다수결, 기술 데이터 쪽 절 제목·표 칸 문장 기준 / 60·59: 글자별 줄 잇기 조건 보완 / 59: 글자별 줄 잇기 조건 보완 / 58: a- 목록 기호, 카탈로그 데이터시트, 표 옆 그림 선, 번호 뒤 내어쓰기 / 57: 글자별 줄 잇기, 수량+품번 부품목록 원문, Medium 굵기, 대문자 제목 분리 / 56: 오른쪽 정렬 덩어리, 목차 pag., 크기는 글자로 / 55: about·every 로 끝난 줄 잇기 / 54: 텍스트층과 같은 그림 OCR 글 제외, 줄표 목차 / 53: 그림 속 문단은 숫자 조각으로 쪼개지 않음 / 52: 여러 표가 한 표로 잡힌 경우 반복 머리글 번역, 두 줄 머리말 띠, 위치 번호 / 51: 가운데 맞춘 상자 글 잇기, 긴 빈칸 나누기, 장 항목 목록 쪽, 양식 데이터시트 칸 / 50: 매뉴얼 그림 쪽 범례·문단 기준, 하위 문서 표지 / 49: 적합성 선언서 제목·문장 번역, 데이터시트 값 칸, 쉼표로 끝난 줄 / 48: 윤곽선 글자 굵기(획 두께) / 47·46: RKSJ 단위 기호 / 45·44: 가려진 글자 제외 / 43·42: 본문 글꼴과 같은 색 글자는 검토 의견 아님 / 41: 굵기는 글자·숫자로 / 40·39: 어긋난 행 경계·짧은 범례 기호 / 38: 가로선 표 마지막 열 넓히기 / 37: 인증서·성적서 통째 제외 / 36: 칸 안 문장 많은 매뉴얼 쪽 / 35·34·33·32: 연결어로 끝난 범례 줄 잇기 / 31: 'Page k of N' 하위 문서 다수결 / 30: 검토 마크업 글자 일치로만 제외 / 29·28·27: 하위 문서 다수결·값 줄 분리·연결어 이어짐 / 26: 평면화 검토 마크업 번역 제외 / 25: 번호 항목은 오른쪽/가운데 정렬로 보지 않음 / 24: 줄표는 글머리표 붙이기 제외 / 23·22: 같은 양식 수치표 통일 / 22: 같은 양식 수치표 통일 / 21: 독일식 도면 표제란 / 20: 장 번호·그림/표 번호 줄 / 19: 부록 표지·그림 배선도 쪽, A3 문서 목록 / 18: 문장 속 네모 번호 → ①② / 17: 외곽선 굵은 글씨 / 16: U+2010 줄끝 하이픈·글머리 항목 대문자 이어짐 / 15: 따로 저장된 글머리표 줄 붙이기 / 14·13: 3줄 번호 항목·앞머리만 굵은 문장 / 12: 여백 항목 이름 분리·기호 라벨 / 11·10: 양식 칸 이름·하위 문서 통일 / 9: Wingdings 라틴 코드 변환 / 8: 그림 숫자 칸 글자만 번역 / 7: 그림 칸 합치기·한 낱말 / 6: 표·문서 그림 OCR / 2: 윤곽선 OCR / 3: 인코딩 깨짐·데이터시트 보정·수치표 70% / 4: 로고 제외 / 5: 데이터시트 표 안 설명문


def _units_cache_key(cfg: Config, fhash: str, ocr, ocr_ok: bool, skip_pages=None):
    """분석 결과 캐시 키. 출력에 영향을 주는 입력을 모두 포함한다(빠지면 '낡은 캐시' 버그)."""
    if not fhash:
        return None
    try:
        import pymupdf as _fz  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        import fitz as _fz  # type: ignore # noqa: PLC0415
    unit_fieldsig = ",".join(f.name for f in dataclass_fields(Unit))  # Unit 구조가 바뀌면 자동 무효화
    try:  # scope 판단에 쓰는 사용자 편집 파일(제목 키워드)이 바뀌면 scopes 가 달라진다 → 키에 포함
        kw = config.SCOPE_KEYWORDS_FILE.read_bytes() if config.SCOPE_KEYWORDS_FILE.exists() else b""
    except Exception:  # noqa: BLE001
        kw = b""
    ocr_sig = ocr.signature() if (ocr_ok and ocr is not None) else "off"
    pages_sig = "all" if cfg.pages is None else \
        hashlib.sha256(",".join(map(str, sorted(cfg.pages))).encode()).hexdigest()[:16]
    raw = "|".join([
        f"schema={UNITS_CACHE_SCHEMA}",
        f"pymupdf={getattr(_fz, 'VersionBind', '?')}",
        f"mupdf={getattr(_fz, 'VersionFitz', '?')}",
        f"fields={unit_fieldsig}",
        f"file={fhash}",
        f"scope={cfg.scope}",
        f"ocrmode={cfg.ocr_mode}",
        f"ocrfig={int(cfg.ocr_figures)}",
        f"ocr={ocr_sig}",
        f"pages={pages_sig}",
        f"kw={hashlib.sha256(kw).hexdigest()[:16]}",
        f"skip={','.join(map(str, sorted(skip_pages))) if skip_pages else '-'}",
    ])
    return "units|" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _units_cache_load(cache: Cache, key: str):
    """캐시에서 (all_units, classes, n_fig, scopes) 복원. 실패하면 None(→ 재계산)."""
    try:
        blob = cache.get_blob(key)
        if not blob:
            return None
        obj = pickle.loads(gzip.decompress(blob))
        if (isinstance(obj, tuple) and len(obj) == 4
                and isinstance(obj[0], list) and isinstance(obj[1], dict) and isinstance(obj[3], dict)):
            return obj
    except Exception as e:  # noqa: BLE001
        print(f"  (분석 캐시 무시 - 다시 분석: {type(e).__name__})", file=sys.stderr)
    return None


def _units_cache_store(cache: Cache, key: str, obj) -> None:
    """(all_units, classes, n_fig, scopes) 압축 저장. 실패해도 조용히 넘어간다."""
    try:
        cache.put_blob(key, gzip.compress(pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL), compresslevel=6))
    except Exception as e:  # noqa: BLE001
        print(f"  (분석 캐시 저장 생략: {type(e).__name__})", file=sys.stderr)


def _finalize_units(all_units: list, classes: dict, n_fig: int, scopes: dict,
                    doc, protector: Protector, overrides: dict):
    """보호 토큰화 단계. 분석 캐시 사용/미사용 양쪽이 반드시 이 한 경로를 거치게 해
    결과가 갈라지지 않도록 한다(용어집/수정번역은 여기서 매번 새로 반영된다)."""
    extra = ""
    if any(u.ocr for u in all_units):
        # OCR 안 한 쪽 글자층을 철자 참고로 쓴다(원래 per_page 기준과 동일: OCR 단위가 있는 쪽만 제외)
        ocr_pages = {u.page for u in all_units if u.ocr}
        try:
            extra = " ".join(doc[i].get_text()[:30000] for i in range(len(doc)) if i not in ocr_pages)
        except Exception:  # noqa: BLE001
            extra = ""
    fix_ocr_tokens(all_units, extra)
    for u in all_units:
        classify_unit(u, protector, overrides)
    restyle_kept_codes(all_units, scopes)
    restyle_kept_values(all_units, scopes)
    return all_units, classes, n_fig, scopes


# 문서 번호·Tag 처럼 번역할 낱말이 없는 줄 ('VP-220202-16-101-0007-0006', 'PUB002-041')
_DATE_LINE_RE = re.compile(r"\d{1,2}[./]\d{1,2}[./]\d{2,4}|\d{1,2}[./]\d{4}")
_CODE_LINE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9./_\-]*\d[A-Za-z0-9./_\-]*")


_VALUE_UNIT_WORDS = {"rpm", "min", "max", "bar", "mbar", "psi", "kpa", "mpa", "sec", "kwh", "mwh", "nm3", "ppm", "kgf"}
_VALUE_ONLY_RE = re.compile(r"[<>\u2264\u2265\u00b1~+\-\u2013]?\s*\d[\d.,]*(?:\s*[-\u2013+x\u00d7/]\s*\d[\d.,]*)*\s*"
                            r"[A-Za-z\u00b0%/\u00b2\u00b3()\u00b5.\s]*|[A-Za-z\u00b0%/\u00b2\u00b3()\u00b5.]{1,12}")


def _value_text(t: str) -> bool:
    t = (t or "").strip()
    if not t or len(t) > 32 or not _VALUE_ONLY_RE.fullmatch(t):
        return False
    if re.fullmatch(r"\d{1,4}\s*[./]\s*\d{1,4}(?:\s*[./]\s*\d{2,4})?\.?", t):
        return False  # 날짜·개정 번호('05/2025', '2.3.1')는 머리말·바닥글 양식 글이다
    words = re.findall(r"[A-Za-z]{3,}", t)
    if any(w.lower() not in _VALUE_UNIT_WORDS for w in words):
        return False
    return bool(re.search(r"\d", t)) or bool(re.fullmatch(r"(?:[a-zA-Z]{1,3}/)?[a-zA-Z\u00b0]{1,3}(?:\u00b2|\u00b3|2|3)?(?:\([a-z]\))?(?:/[a-zA-Z]{1,3})?", t))


def restyle_kept_values(all_units: list, scopes: dict) -> int:
    """항목 이름 | 값 목록('- max.   26,80 MW', 'Number of control valves   3'): 이름은 번역되어 설정 비율(80% → 8.8pt)
    한글로, 값·단위는 원문 유지라 원래 11pt Arial 로 남아 값만 크게 보였다 (STG 0008-0009 4.0 한계값·2.3.2 제어 밸브,
    사용자 지적 '글자크기 이쁘게 맞춰줄 수 있나'). → 같은 줄 왼쪽에 번역할 이름이 있는 값 줄은 글자는 그대로 두고
    번역문과 같은 방법(한글 글꼴·같은 비율)으로 다시 쓴다 (0357 VP 번호와 같은 방식). 값 열이 오른쪽 끝으로
    맞춰져 있으면(소수점 탭) 다시 쓸 때도 오른쪽 끝을 맞춘다. 괘선 표 칸·그림·도면 쪽은 해당 없음."""
    by_page: dict = {}
    for u in all_units:
        by_page.setdefault(u.page, []).append(u)
    n = 0
    for pno, us in by_page.items():
        sc = scopes.get(pno)
        if sc is not None and not sc[0]:
            continue
        labels = [o for o in us if o.status == "PENDING" and o.cell is None and not o.tkey and not o.ocr
                  and not o.rotated and o.size and re.search(r"[A-Za-z]{2,}", o.text or "")]
        if not labels:
            continue
        cand = [u for u in us if u.status == "KEEP" and not u.scope_keep and u.cell is None and not u.tkey
                and not u.ocr and not u.rotated and not u.symbol and not u.leader and u.kind == "text" and u.size
                and len(u.lines or [1]) <= 1 and _value_text(u.text)]
        done = []
        for u in cand:
            sz = u.size
            if any(o.rect.x1 <= u.rect.x0 + 1.0 and abs(o.origin_y - u.origin_y) <= 0.35 * sz
                   and abs(o.size - sz) <= 0.6 and len(o.lines or [1]) <= 2 for o in labels):
                done.append(u)
        if not done:
            continue
        # 같은 줄에 바로 붙은 다른 원문 조각(따로 저장된 위첨자 '2', '(a)')이 있으면 그 값은 다시 쓰지 않는다
        bad = {id(u) for u in done if any(
            o is not u and o.text and abs(o.origin_y - u.origin_y) <= 0.6 * u.size
            and max(o.rect.x0 - u.rect.x1, u.rect.x0 - o.rect.x1) < 1.0 * u.size for o in us)}
        # 값 열(시작이나 끝이 맞고 가까운 줄)은 통째로: 하나라도 못 바꾸면 열 전체를 그대로 둔다 (한 열 안에서 크기가 섞이지 않게)
        parent = {id(u): id(u) for u in done}

        def _f(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        for i, a in enumerate(done):
            for b in done[i + 1:]:
                if ((abs(a.rect.x0 - b.rect.x0) <= 1.0 or abs(a.rect.x1 - b.rect.x1) <= 1.0)
                        and abs(a.rect.y0 - b.rect.y0) <= 8 * max(a.size, 1.0)):
                    parent[_f(id(a))] = _f(id(b))
        bad_roots = {_f(i) for i in bad}
        done = [u for u in done if _f(id(u)) not in bad_roots]
        for u in done:
            col = [o for o in done if _f(id(o)) == _f(id(u))]
            n_x1 = sum(1 for o in col if abs(o.rect.x1 - u.rect.x1) <= 1.0)
            n_x0 = sum(1 for o in col if abs(o.rect.x0 - u.rect.x0) <= 1.0)
            if n_x1 >= 2 and n_x1 > n_x0:
                u.align = "right"  # 오른쪽 끝을 맞춘 값 열(소수점 탭): 다시 쓸 때도 오른쪽 끝을 맞춘다
            u.ko, u.status = u.text, "TRANSLATED"
            u._restyle = True
            u.notes.append("옆 항목 이름 번역문과 글자 크기 통일 (값은 원문 그대로 다시 씀)")
            n += 1
    return n


def restyle_kept_codes(all_units: list, scopes: dict) -> int:
    """본문 문단 사이에 따로 놓인 문서 번호 줄은 '원문 유지'(KEEP)라 원래 글꼴·크기(10pt Arial)로 남고,
    바로 옆 번역문은 설정 비율(예: 80% → 8pt)로 다시 쓰여 크기가 들쭉날쭉했다. 같은 문장 속 번호는
    번역문과 같은 크기로 찍혀 더 어색했다 (0357 보일러 정비 매뉴얼 4.8·4.9절 VP 번호, 사용자 지적).
    → 이웃(같은 단 위아래 한 줄 안, 또는 같은 줄)에 번역할 문구가 있는 번호 줄은 글자는 그대로 두고
       번역문과 같은 방법(한글 글꼴·같은 비율)으로 다시 쓴다. 번호만 줄줄이 적은 목록은 같은 열 전체,
       쪽 맨 위로 이어진 목록은 앞뒤 쪽과 같게. 괘선 표 칸·그림·도면 쪽·글머리 기호는 해당 없음."""
    by_page: dict = {}
    for u in all_units:
        by_page.setdefault(u.page, []).append(u)
    n = 0
    left: dict = {}
    done_all: list = []

    def _near(u, o, same_col: bool) -> bool:
        sz = u.size
        if abs(o.size - sz) > 0.6 or bool(o.bold) != bool(u.bold):
            return False
        gap = max(o.rect.y0 - u.rect.y1, u.rect.y0 - o.rect.y1)
        if same_col:  # 번호 목록의 다음 줄 (같은 열)
            return abs(o.rect.x0 - u.rect.x0) <= 3.0 and gap <= 1.5 * sz
        same_line = abs(o.origin_y - u.origin_y) <= 0.3 * sz
        xo = min(o.rect.x1, u.rect.x1) - max(o.rect.x0, u.rect.x0) > 0
        return same_line or (xo and gap <= 1.5 * sz)

    for pno, us in by_page.items():
        sc = scopes.get(pno)
        if sc is not None and not sc[0]:
            continue
        pend = [o for o in us if o.status == "PENDING" and o.cell is None and not o.ocr and not o.rotated]
        def _code(u) -> bool:
            t = (u.text or "").strip()
            if (u.status != "KEEP" or u.scope_keep or u.symbol or u.ocr
                    or u.rotated or u.leader or u.kind != "text" or not u.size):
                return False
            if _DATE_LINE_RE.fullmatch(t):
                return True  # 양식 칸의 날짜('03/2025', '02.04.2025') - 옆 칸 번호와 같은 크기로 (STG 0008-0010 문서 목록 머리 칸)
            # 빈칸·';'·','로 나뉜 번호 묶음('DO/6317 200/25', 'HE-8201A ; HE-8201B', 여러 줄 Tag 칸)도 번호 줄
            parts = [c for c in re.split(r"\s*[;,]\s*|\s+", t) if c]
            return not (len(t) < 6 or not parts or not all(_CODE_LINE_RE.fullmatch(c) for c in parts)
                        or not re.search(r"[A-Za-z-]", t) or re.fullmatch(r"[\d.]+", t))

        cand = []
        cols: dict = {}
        for u in us:
            if u.cell is not None or u.tkey:
                if u.tkey and (u.text or "").strip():
                    cols.setdefault((u.tkey[0], u.tkey[-1]), []).append(u)
                continue
            if not _code(u):
                continue
            if any((o.rect & u.rect).get_area() > 0.2 * max(u.rect.get_area(), 1.0) for o in pend):
                continue  # 다른 번역 문구 상자 안에 든 번호(두 줄이 한 문구로 묶인 'Valve list / Equipment List …')는 그대로
            cand.append(u)
        tab_done = []
        for col in cols.values():
            # 표: 같은 열이 전부 번호이고, 같은 행 옆 칸이 번역될 때만 열 전체를 같게 (한 열 안에서 글꼴이 섞이지 않게)
            # (0357 81쪽 'Closed Cooling Water System Description | VP-…0383')
            # 맨 위 칸이 번역할 열 머리글('KKS Code')이면 머리글은 빼고 본다 (STG 0008-0010 문서 목록)
            col = sorted(col, key=lambda u: (u.rect.y0, u.rect.x0))
            if len(col) >= 3 and col[0].status == "PENDING" and not _code(col[0]):
                col = col[1:]
            if all(_code(u) for u in col) and any(
                    abs(o.origin_y - u.origin_y) <= 0.3 * u.size and abs(o.size - u.size) <= 0.6
                    for u in col for o in us if o.status == "PENDING" and o.tkey and o.tkey[0] == u.tkey[0]):
                tab_done += col
        # 표 행 맨 왼쪽의 항목 번호 칸('1', '1.1', '3.15' - 글머리 번호로 떼어 원문 유지): 같은 행 오른쪽 칸이 번역되면
        # 번호만 원래 크기로 남아 커 보였다 (STG 0008-0010 문서 목록 File No. 열) → 같은 열 번호 전체를 번역문 크기로
        # (표 칸으로 잡힌 번호 '5.8' 도: 두 줄 설명 행이라 표 칸으로 잡힌 행)
        nums_all = [u for u in us if u.size and re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){0,3}\.?", (u.text or "").strip())
                    and ((u.status == "SCOPE_KEEP" and u.scope_keep.startswith("글머리") and not u.tkey and u.cell is None)
                         or (u.status == "KEEP" and u.tkey and not u.scope_keep))]

        def _row_mate(u, o) -> bool:
            if not (o.status == "PENDING" and o.tkey and abs(o.size - u.size) <= 0.6 and o.rect.x0 >= u.rect.x1):
                return False
            if u.tkey and o.tkey[:2] == u.tkey[:2]:
                return True  # 같은 표의 같은 행
            return (o.rect.y0 - 0.3 * u.size <= (u.rect.y0 + u.rect.y1) / 2 <= o.rect.y1 + 0.3 * u.size
                    and o.rect.x0 - u.rect.x1 <= 8 * u.size)
        nums = [u for u in nums_all if any(_row_mate(u, o) for o in us)]
        num_done = []

        def _same_col(a, b) -> bool:
            return (abs((a.rect.x0 + a.rect.x1) / 2 - (b.rect.x0 + b.rect.x1) / 2) <= 1.5
                    or abs(a.rect.x0 - b.rect.x0) <= 1.0)
        for u in nums_all:
            # 같은 열 번호 중 3개 이상이 번역되는 행에 있으면 열 전체 (두 줄 설명 행의 가운데 번호 '5.8' 도 같이)
            if sum(1 for o in nums if _same_col(o, u)) < 3:
                continue
            col = [o for o in nums_all if _same_col(o, u)]
            cx = (u.rect.x0 + u.rect.x1) / 2
            if len({round(o.rect.x0) for o in col}) > 1 and all(
                    abs((o.rect.x0 + o.rect.x1) / 2 - cx) <= 1.5 for o in col):
                u.align = "center"  # 가운데 맞춘 번호 열 ('1' / '1.1' / '3.15')
            num_done.append(u)
        for u in num_done:
            u.scope_keep = ""
            u.status = "KEEP"
            if not u.lines:
                u.lines = [(u.rect.x0, u.rect.y0, u.rect.x1, u.rect.y1, u.origin_y, u.size)]
        tab_done += num_done
        if not cand and not tab_done:
            continue
        top = min((o.rect.y0 for o in us if o.text and o.text.strip() and not o.scope_keep.startswith("글머리")
                   and o.size >= 0.9 * max((c.size for c in cand), default=0.0)), default=0.0)
        prev_pend = [o for o in by_page.get(pno - 1, []) if o.status == "PENDING" and o.cell is None]
        done = [u for u in cand if any(_near(u, o, False) for o in pend)
                # 앞 쪽 마지막 문장에서 이어진 쪽 맨 위 번호 ('… system descriptions: Flue Gas System Description' / '- VP-…0376')
                or (u.rect.y0 <= top + 0.5 and any(  # (글머리 기호가 붙은 목록 항목만 - 머리말 문서 번호 제외)
                    b.scope_keep.startswith("글머리") and b.rect.x1 <= u.rect.x0 + 1
                    and abs(b.origin_y - u.origin_y) <= 0.3 * u.size for b in us) and any(abs(o.size - u.size) <= 0.6 and bool(o.bold) == bool(u.bold)
                                                    for o in prev_pend))]
        rest = [u for u in cand if u not in done]
        grew = True
        while grew and rest:  # 번호만 줄줄이 적은 목록: 첫 줄만 바뀌고 나머지는 원래 크기로 남지 않게 (0357 37쪽)
            grew = False
            for u in list(rest):
                if any(_near(u, o, True) for o in done):
                    done.append(u)
                    rest.remove(u)
                    grew = True
        done_all += done + tab_done
        if rest:
            left[pno] = rest
    # 앞 쪽에서 이어진 번호 목록(쪽 맨 위 '- VP-…0376', 0357 70쪽): 이웃 쪽의 같은 열 번호가 바뀌었으면 같게
    for pno, rest in left.items():
        mates = [o for o in done_all if abs(o.page - pno) == 1]
        for u in rest:
            if any(abs(o.rect.x0 - u.rect.x0) <= 3.0 and abs(o.size - u.size) <= 0.6 and bool(o.bold) == bool(u.bold)
                   for o in mates):
                done_all.append(u)
    for u in done_all:
        u.ko, u.status = u.text, "TRANSLATED"
        u._restyle = True
        u.notes.append("주변 번역문과 글자 크기 통일 (번호는 원문 그대로 다시 씀)")
        n += 1
    return n


_KO_FONT_OBJ: dict = {}


def _ko_text_width(text: str, size: float, bold: bool = False) -> float:
    """한글 글꼴(번역문 글꼴)로 쓴 글 폭 어림 (글꼴을 못 열면 Helvetica 폭의 1.1배)."""
    kind = "bold" if bold else "regular"
    if kind not in _KO_FONT_OBJ:
        f = None
        try:
            path = find_font("", kind) or find_font("", "regular")
            f = fitz.Font(fontfile=path) if path else None
        except Exception:  # noqa: BLE001
            f = None
        _KO_FONT_OBJ[kind] = f
    f = _KO_FONT_OBJ[kind]
    try:
        if f is not None:
            return f.text_length(text, fontsize=size)
        return 1.1 * fitz.get_text_length(text, fontname="helv", fontsize=size)
    except Exception:  # noqa: BLE001
        return 0.0


def restyle_unchanged(all_units: list, scale: float = 1.0) -> int:
    """번역기가 원문 그대로 돌려준 짧은 낱말('HVAC', 'Tanks' 옆의 약어 항목)은 '원문과 동일'로 원래 글꼴·크기
    (10pt Arial)로 남아, 같은 목록의 번역문(80% → 8pt 한글)보다 커 보였다 (0357 보일러 정비 매뉴얼 34쪽 목록,
    사용자 지적 '글자 크기도 다르고 조잡'). → 같은 열(시작 위치가 같은 위아래 줄) 또는 같은 줄에 같은 크기의
    번역문이 있으면 글자는 그대로 두고 번역문과 같은 방법(한글 글꼴·같은 비율)으로 다시 쓴다.
    문장(소문자 낱말 3개 이상)·원문 유지 범위·그림 OCR·세로 글자는 해당 없음. 번역이 끝난 뒤(main) 부른다."""
    by_page: dict = {}
    for u in all_units:
        by_page.setdefault(u.page, []).append(u)
    n = 0
    for pno, us in by_page.items():
        # (표 행의 원문 유지 이름 'ABB AB' 도 - 같은 열 다른 회사 이름은 번역되어 작아짐, STG 0008-0010 문서 목록)
        cand = [u for u in us if (u.status == "UNCHANGED" or (u.status == "KEEP" and u.tkey and not u.symbol))
                and not u.scope_keep and u.kind == "text" and u.size
                and not u.ocr and not u.rotated and not u.symbol and not u.leader and (u.text or "").strip()
                and len(u.lines or [1]) <= 2 and len(re.findall(r"\b[a-z]{3,}\b", u.text)) < 3
                and re.search(r"[A-Za-z]{2,}", u.text) and not re.search(r"[가-힣]", u.text)]
        if not cand:
            continue
        tr = [o for o in us if o.status in ("TRANSLATED", "OVERRIDE", "FROM_TM") and o.ko and not getattr(o, "_restyle", False)
              and o.kind == "text" and o.size and not o.ocr and not o.rotated]
        for u in cand:
            sz = u.size
            ok = False
            for o in tr:
                if abs(o.size - sz) > 0.6 or bool(o.bold) != bool(u.bold) or (o.cell is None) != (u.cell is None):
                    continue
                gap = max(o.rect.y0 - u.rect.y1, u.rect.y0 - o.rect.y1)
                same_line = abs(o.origin_y - u.origin_y) <= 0.35 * sz
                same_col = abs(o.rect.x0 - u.rect.x0) <= 3.0 and gap <= 2.5 * sz
                same_row = bool(u.tkey and o.tkey and o.tkey[:2] == u.tkey[:2])  # 키 큰 표 행 가운데의 이름 ('BENTLY NEVADA')
                if same_line or same_col or same_row:
                    ok = True
                    break
            if not ok:
                continue
            # 다시 쓴 글이 원래 자리보다 넓어지면(좁은 글꼴 'AkzidenzGrotesk' 주소 'Fax: +49-7451-82-21' 을 한글 글꼴로)
            # 줄이거나 옆 글과 겹친다 → 원문 그대로 둔다 (STG 0008-0010 Rexroth 주소란 겹침)
            need = _ko_text_width(u.text.strip(), sz * scale, bool(u.bold))
            room = u.rect.width
            if u.cell is not None and u.align not in ("center", "right"):
                room = max(room, fitz.Rect(u.cell).x1 - u.rect.x0 - 1.5)  # 표 칸: 칸 오른쪽 끝까지 쓸 수 있다
            if need > 0.98 * room:
                continue
            u.ko, u.status = u.text, "TRANSLATED"
            u._restyle = True
            u.notes.append("주변 번역문과 글자 크기 통일 (번역해도 원문과 같은 낱말 - 원문 그대로 다시 씀)")
            n += 1
    return n


# ─── 분석 중 '조용히 죽는' 페이지 자동 건너뛰기 ──────────────────────────────
# 일부 PDF 페이지(예: 특정 수식 폰트)는 PyMuPDF 텍스트 추출에서 파이썬이 못 잡는
# 네이티브 크래시를 낸다 → 프로세스가 통째로 죽어 배치가 멈춘다. 그래서 각 페이지를
# 분석하기 직전에 "지금 이 페이지 분석 중"을 파일별 기록에 적어 두고, 분석이 끝나면
# 지운다. 분석 도중 죽으면 그 기록이 남으므로, 다음 실행에서 그 페이지를 '건너뛸
# 페이지'로 등록하고 원문(영어) 그대로 둔 채 계속 진행한다. (파일마다 독립 → 배치 안전)
def _analyze_inflight_path(fhash: str):
    return config.CACHE_DIR / f"analyze_inflight_{fhash}.json"


def _analyze_skip_path():
    return config.CACHE_DIR / "analyze_skip.json"


def _analyze_skip_read() -> dict:
    try:
        return json.loads(_analyze_skip_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _analyze_skip_write(d: dict) -> None:
    try:
        p = _analyze_skip_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(d), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _analyze_skip_entry(d: dict, fhash: str) -> dict:
    """{"v": 분석 버전, "crash": {쪽: 연속으로 멈춘 횟수}, "skip": [건너뛸 쪽]}.
    예전 형식(쪽 목록)이나 분석 버전이 바뀐 기록은 버린다 → 코드가 바뀌면 건너뛰던 쪽도 다시 분석해 본다."""
    e = d.get(fhash)
    if not isinstance(e, dict) or e.get("v") != UNITS_CACHE_SCHEMA:
        e = {"v": UNITS_CACHE_SCHEMA, "crash": {}, "skip": []}
    return e


def _analyze_skip_load(fhash: str) -> set:
    return {int(x) for x in _analyze_skip_entry(_analyze_skip_read(), fhash).get("skip", [])}


def _analyze_crash_note(fhash: str, pno: int) -> bool:
    """분석 도중 프로그램이 멈춘 쪽을 기록. 같은 쪽에서 연속 2번 멈췄을 때만 True(건너뛰기).
    (중지 버튼·창 닫기·절전으로 끊긴 것도 '멈춤'으로 남으므로, 한 번만으로는 건너뛰지 않는다)"""
    d = _analyze_skip_read()
    e = _analyze_skip_entry(d, fhash)
    n = int(e["crash"].get(str(pno), 0)) + 1
    e["crash"] = {str(pno): n}  # 연속 기록만: 다른 쪽에서 멈추면 이전 쪽 횟수는 초기화
    skip = n >= 2
    if skip:
        e["skip"] = sorted(set(e.get("skip", [])) | {int(pno)})
    d[fhash] = e
    _analyze_skip_write(d)
    return skip


def _analyze_crash_reset(fhash: str) -> None:
    """분석이 끝까지 정상으로 끝나면 '연속 멈춤' 횟수를 지운다 (건너뛰기로 확정된 쪽은 유지)."""
    d = _analyze_skip_read()
    e = d.get(fhash)
    if isinstance(e, dict) and e.get("crash"):
        e["crash"] = {}
        d[fhash] = e
        _analyze_skip_write(d)


def _analyze_inflight_write(fhash: str, pno: int) -> None:
    try:
        p = _analyze_inflight_path(fhash)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"page": int(pno)}), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _analyze_inflight_clear(fhash: str) -> None:
    try:
        _analyze_inflight_path(fhash).unlink()
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001
        pass


def _analyze_inflight_take_crashed(fhash: str):
    """이전 실행이 이 파일 분석 도중 죽었으면 그 페이지 번호를 돌려주고 기록을 지운다."""
    try:
        p = _analyze_inflight_path(fhash)
        if not p.exists():
            return None
        d = json.loads(p.read_text(encoding="utf-8"))
        p.unlink()
        return int(d["page"])
    except Exception:  # noqa: BLE001
        return None


def prepare_units(doc, cfg: Config, protector: Protector, overrides: dict[str, str],
                  ocr=None, cache: Optional[Cache] = None, fhash: str = "", label: str = ""):
    """페이지 진단 → 네이티브 추출 + (필요 시) OCR → 번역 단위 목록.
    반환: (units, {pno: page_class}, n_figure_regions, {pno: (번역여부, 사유)})"""
    pages = cfg.pages if cfg.pages is not None else list(range(len(doc)))
    load_scope_keywords()
    n_t3 = fix_type3_font_bbox(doc)  # 엉터리 글자 상자 글꼴 바로잡기 (추출·지우기 모두에 영향 → 캐시 사용 전에)
    if n_t3:
        print(f"  [{label}] 글자 상자가 엉터리인 글꼴 {n_t3}개 바로잡음 (글자깨짐 쪽 줄 구분·지우기용, 보이는 모양은 그대로)")
    # 병기 문서: 이 문서에 나오는 외국어를 먼저 찾는다 (줄 잇기·원문 유지·번역 결과 검사가 모두 이 언어만 비교)
    set_doc_languages(_doc_languages(doc, label))
    ocr_ok = bool(ocr is not None and ocr.available and cfg.ocr_mode != "off" and cache is not None)
    # 분석 도중 네이티브 크래시로 죽었던 페이지는 건너뛴다(원문 유지). 지난 실행이 특정
    # 페이지 분석 중에 죽었으면, 그 페이지를 '건너뛸 페이지'로 등록한다 → 재실행이 또
    # 같은 데서 죽는 무한 반복을 막는다.
    skip_pages: set = set()
    if fhash:
        skip_pages = _analyze_skip_load(fhash)
        crashed = _analyze_inflight_take_crashed(fhash)
        if crashed is not None and crashed not in skip_pages:
            if _analyze_crash_note(fhash, crashed):
                skip_pages.add(crashed)
                print(f"  [{label}] ! p.{crashed + 1} 분석 중 프로그램이 연속 2번 멈췄습니다 → 이 페이지는 "
                      f"원문(영어) 그대로 두고 건너뜁니다 (최종검사 시트에 표시)")
            else:
                print(f"  [{label}] 지난 실행이 p.{crashed + 1} 분석 중 끊겼습니다(중지·창 닫기 등) → 다시 분석합니다")
    # 같은 파일·설정을 이미 분석한 적이 있으면 분석을 건너뛰고 캐시 결과를 쓴다
    units_cache_key = _units_cache_key(cfg, fhash, ocr, ocr_ok, skip_pages) if cache is not None else None
    if units_cache_key is not None:
        cached = _units_cache_load(cache, units_cache_key)
        if cached is not None:
            print(f"  [{label}] 페이지 분석 결과 캐시 사용 (다시 분석하지 않음)      ")
            return _finalize_units(cached[0], cached[1], cached[2], cached[3], doc, protector, overrides)
    if not (cfg.ocr_mode == "force" and ocr_ok) and layout_available():
        # 표 찾기용 AI 배치 분석을 별도 프로세스에서 미리 계산 (일부 쪽에서 이 분석이 프로그램째 죽는 문제 대비).
        # 이웃 쪽 참고(smooth_scopes)에도 표 찾기를 하므로 앞뒤 쪽도 포함
        want = sorted({q for p_ in pages for q in (p_ - 1, p_, p_ + 1) if 0 <= q < len(doc)} - set(skip_pages))
        try:
            want = [q for q in want if classify_page(doc[q]) in ("native", "garbled")]
            if want:
                print(f"  [{label}] 표 배치 분석 준비 ({len(want)}쪽)      ", end="\r", flush=True)
                precompute_layouts(doc, want, label)
        except Exception as e:  # noqa: BLE001
            print(f"  ! 표 배치 분석 준비 실패(같은 프로세스에서 진행): {e}", file=sys.stderr)
    scopes: dict[int, tuple[bool, str]] = {}
    drawing_counts: dict[int, int] = {}
    per_page: dict[int, list[Unit]] = {}
    classes: dict[int, str] = {}
    jobs = []
    outline_jobs: set = set()  # 윤곽선 글자 영역 OCR 작업 번호
    outline_regs: dict = {}  # 윤곽선 작업 번호 → 넓히기 전 글자 영역
    vert_jobs: dict = {}  # 세로 윤곽선 글자 작업 번호 → (글자 영역, 돌린 방향 k)
    outline_leader_set: dict = {}  # 작업 번호 → OCR 전에 지운 점선 상자 (밑줄로 다시 붙이지 않는다)
    outline_erase: dict = {}  # 윤곽선 작업 번호 → OCR 전에 지울 밑줄
    outline_hl: dict = {}  # 쪽 번호 → 가는 가로선 (표 칸 경계)
    outline_vl: dict = {}  # 쪽 번호 → 가는 세로선 (표 칸 경계)
    textimg_jobs: set = set()  # 표·문서 그림 OCR 작업 번호
    tag_kept: list = []  # Siemens 그림 번호로 원본 유지한 그림 (쪽, 종류)
    img_units: list = []  # 표·문서 그림에서 읽은 문구
    t_start = time.time()
    for k, pno in enumerate(pages, 1):
        page = doc[pno]
        if k == 1 or k == len(pages) or k % 5 == 0:  # 진행 표시 (멈춘 것처럼 보이지 않도록)
            print(f"  [{label}] 페이지 분석 {k}/{len(pages)} ({int(time.time() - t_start)}초)      ",
                  end="\r", flush=True)
        if pno in skip_pages:  # 분석 중 죽었던 페이지: 건드리지 않고 원문 유지
            classes[pno] = "native"
            scopes[pno] = (False, "분석 중 반복 오류로 건너뜀 → 원문 유지")
            continue
        if fhash:  # "이 페이지 분석 중" 기록 (여기서 죽으면 다음 실행이 이 페이지를 건너뛴다)
            _analyze_inflight_write(fhash, pno)
        cls = "forced" if (cfg.ocr_mode == "force" and ocr_ok) else classify_page(page)
        classes[pno] = cls
        if cls == "empty":
            scopes[pno] = (False, "빈 페이지")
            continue
        if large_drawing_page(page) and not _large_doc_list(page):
            # (전부 번역 모드도 같다: 표제란이 있는 A3 이상 도면은 라벨까지 번역하면 조잡 → 도면 통째 원문)
            # (A4 두 쪽을 붙인 카탈로그 펼침면·브로슈어는 보통 쪽처럼 판단 - 0009 94~103·118~121·134·558~561쪽)
            scopes[pno] = (False, "대형 페이지(A3 이상) → 도면으로 판단")
            continue
        try:  # 그림 조각이 수천 개인 페이지(곡선·도면을 잘게 나눠 저장): 글자 지우기가 매우 느리고 위험 → 원본 그대로
            n_img = len(page.get_image_info())
        except Exception:  # noqa: BLE001
            n_img = 0
        if n_img > MAX_PAGE_IMAGES:
            scopes[pno] = (False, f"그림 조각 {n_img}개로 이루어진 페이지(곡선/도면) → 원문 유지")
            continue
        if cls == "garbled":
            # 글자깨짐 페이지: 글자 위치/크기/굵기는 PDF 원본 그대로, 글자 내용만 OCR로 읽는다
            # 깨진 글꼴은 글자 높이(ascender/descender)도 엉터리인 경우가 많다(FHS 0057 SKF 선언서 'T2' 글꼴:
            # ±10 = 글자 크기의 20배) → 줄 상자가 위아래 여러 줄을 덮어 OCR 낱말이 뒤섞이고 번역문이 겹친다
            # (그런 글꼴의 글자 상자는 prepare_units 첫머리의 fix_type3_font_bbox 가 실제 글자 모양 크기로 바로잡는다)
            try:
                units = extract_units(page, garbled=True)
            except Exception as e:  # noqa: BLE001
                print(f"  ! p.{pno + 1} 추출 실패: {e}", file=sys.stderr)
                units = []
            per_page[pno] = units
            if ocr_ok:
                # 원본 줄 상자를 함께 넘긴다: 쪽 전체 OCR 이 건너뛴 표 칸 줄만 잘라 다시 읽는다 (STG 0008-0010 Franke)
                hint_lines = [tuple(ln[:4]) for u in units for ln in (u.lines or [tuple(u.rect)])]
                jobs.append((pno, "words", fitz.Rect(page.rect), hint_lines))
                # 글 상자가 든 그림(Franke 사이펀 그림의 설명 상자 'oil drain from oil mist separator /
                # Ölrücklauf vom Ölnebelabscheider'): 쪽 OCR 은 PDF 글줄에 속하지 않는 그림 속 낱말을 버린다
                # → 보통 쪽처럼 흰 배경 그림만 따로 OCR 해 영어 줄은 번역, 독일어 줄은 병기 규칙으로 원문 (사용자 지시)
                try:
                    gwords = [fitz.Rect(w[:4]) for w in page.get_text("words")]
                    for r in text_image_regions(page):
                        if figure_id_tag(page, r):
                            continue
                        textimg_jobs.add(len(jobs))
                        jobs.append((pno, "page", r, [tuple(w) for w in gwords if w.intersects(r)]))
                except Exception as e:  # noqa: BLE001
                    print(f"  ! p.{pno + 1} 표 그림 검출 실패: {e}", file=sys.stderr)
            else:
                for u in units:
                    u.scope_keep = "글자깨짐 페이지 - OCR(Tesseract) 필요"
                    if not re.sub(r"[x\s]", "", u.text or ""):
                        u.text = ""  # 제어문자 자리 글자('xxxx')뿐인 줄 → 예전처럼 빈 줄 (로그에 엉터리 글을 적지 않게)
            continue
        if cls in ("scanned", "invisible", "forced"):
            if ocr_ok:
                # 글자는 도형(윤곽선)으로, 사진은 그림으로 들어 있는 페이지(카탈로그): 사진 속 간판·명판 글자는 읽지 않는다
                # (사진 위에 번역문을 덧씌우면 그림이 망가진다). 페이지 대부분을 덮는 그림(스캔본)은 제외하지 않는다
                photos = [] if cfg.ocr_figures else photo_regions(page)
                jobs.append((pno, "page", fitz.Rect(page.rect), photos))
                # 그림 위에 윤곽선 글자로 얹은 그림 설명('Fig. … .961 / closed lifting device'): 쪽 OCR 은 그림 자리를
                # 통째로 빼고 읽어 설명 줄이 빠졌다 (ARI-SAFE-TCP 12/21 데이터시트 - 같은 꼴의 다른 쪽은 번역됨)
                # → 그림 자리 안의 윤곽선 글자 줄만 보통 쪽처럼 따로 읽는다
                try:
                    if photos:
                        oregs = [r for r in outlined_text_regions(page, []) if any(
                            (r & fitz.Rect(ph)).get_area() >= 0.5 * r.get_area() for ph in photos)]
                        if oregs:
                            hl_, vl_ = rule_segments(page.get_drawings())
                            outline_hl[pno] = hl_
                            outline_vl[pno] = vl_
                        for r in oregs:
                            padv = max(6.0, (max(70.0, min(5.0 * r.height, 160.0)) - r.height) / 2)
                            clip = (r + (-6, -padv, 6, padv)) & page.rect
                            outline_jobs.add(len(jobs))
                            outline_regs[len(jobs)] = fitz.Rect(r)
                            jobs.append((pno, "page", clip, [tuple(o) for o in oregs if o is not r and o.intersects(clip)]))
                except Exception as e:  # noqa: BLE001
                    print(f"  ! p.{pno + 1} 그림 속 윤곽선 글자 검출 실패: {e}", file=sys.stderr)
            continue
        try:
            units = extract_units(page)
        except Exception as e:  # noqa: BLE001
            print(f"  ! p.{pno + 1} 추출 실패: {e}", file=sys.stderr)
            units = []
        per_page[pno] = units
        try:
            drawing_counts[pno] = len(page.get_cdrawings()) if hasattr(page, "get_cdrawings") else 0
        except Exception:  # noqa: BLE001
            drawing_counts[pno] = 0
        if ocr_ok and cfg.ocr_figures:
            for r in figure_regions(page):
                excl = [tuple(u.rect) for u in units if u.rect.intersects(r)]
                jobs.append((pno, "figure", r, excl))
        if ocr_ok:
            # 윤곽선(벡터 도형)으로 그려진 글자: 텍스트 추출에 안 잡혀 번역이 빠지므로 그 영역만 OCR 한다.
            # 제외 영역은 문구 상자가 아니라 '낱말' 상자로 준다 (문단 상자가 중간의 윤곽선 줄까지 덮는 경우가 있음)
            pwords: list = []
            try:
                pwords = [fitz.Rect(w[:4]) for w in page.get_text("words")]
                logos: list = []
                regs = outlined_text_regions(page, pwords, logos=logos)
                hlines: list = []  # 가는 가로선(밑줄 후보)
                vlines: list = []  # 가는 세로선(표 칸 경계)
                leaders: list = []
                if regs:
                    hlines, vlines = rule_segments(page.get_drawings())
                    # 색 띠(표 머리줄 파란 바탕)의 위·아래 변도 줄 나눔 경계: 머리줄 'Spring ranges: Standard design' 과
                    # 바로 아래 행 '(barü) 0,2 - 0,45' 를 한 덩어리로 읽어 아래 행 칸 값이 머리줄 번역문에 섞이고
                    # 원래 칸은 지워졌다 (STG p.1644 ARI 스프링 범위 표)
                    band_hl = []
                    for d_ in page.get_drawings():
                        q_ = d_.get("rect")
                        if d_.get("fill") is not None and q_ is not None and q_.width >= 40 and 6 <= q_.height <= 200 \
                                and max(d_["fill"][:3]) < 0.98:
                            band_hl.append(fitz.Rect(q_.x0, q_.y0 - 0.1, q_.x1, q_.y0 + 0.1))
                            band_hl.append(fitz.Rect(q_.x0, q_.y1 - 0.1, q_.x1, q_.y1 + 0.1))
                    outline_hl[pno] = hlines + band_hl
                    outline_vl[pno] = vlines
                    leaders = dot_leader_rects(page.get_drawings())
                # 90° 돌려 쓴 윤곽선 글자 줄은 가로 OCR 에서 지운다: 표 첫 열의 세로 라벨
                # ('Full lift safety valve Fig. 901/902/911/912')을 가로로 읽어 옆 칸 값('> 20 - 25,9')과
                # 한 줄 엉터리 글로 붙고, 그 칸 값이 지워졌다 (STG 0008-0010 p.1644 ARI 스프링 범위 표)
                vregs = outlined_vertical_lines(page, pwords, regs) if regs else []
                for r in regs:
                    # OCR 엔진은 '이미지 높이의 20% 넘는 글자'를 잡음으로 버린다(전체 페이지용 규칙)
                    # → 한 줄짜리 영역은 위아래로 넉넉히(최소 70pt) 넓혀 넘기고, 넓힌 범위에 들어온
                    #   진짜 텍스트 낱말과 다른 윤곽선 영역은 제외해 중복으로 읽지 않게 한다
                    # (큰 제목 두 줄 영역은 더 넓힌다: 18pt 제목 'Operating and installation instructions' 가
                    #  70pt 높이 그림의 20% 를 넘어 잡음으로 버려져 번역되지 않았다 - ARI 안전밸브 설명서 표지)
                    padv = max(6.0, (max(70.0, min(5.0 * r.height, 160.0)) - r.height) / 2)
                    clip = (r + (-6, -padv, 6, padv)) & page.rect
                    # 바로 옆 표 칸 괘선 너머는 읽지 않는다 (이웃 칸 글과 한 줄로 이어 읽힘)
                    for v in vlines:
                        if v.y0 <= (r.y0 + r.y1) / 2 <= v.y1:
                            if r.x0 - 6 <= v.x1 <= r.x0 + 0.5:
                                clip.x0 = max(clip.x0, v.x0 - 0.5)
                            elif r.x1 - 0.5 <= v.x0 <= r.x1 + 6:
                                clip.x1 = min(clip.x1, v.x1 + 0.5)
                    excl = [tuple(w) for w in pwords if w.intersects(clip)]
                    excl += [tuple(o) for o in regs if o is not r and o.intersects(clip)]
                    excl += [tuple(o + (-1, -1, 1, 1)) for o in logos if o.intersects(clip)]
                    excl += [tuple(o + (-0.5, -0.5, 0.5, 0.5)) for o in vregs if o.intersects(clip)]
                    outline_jobs.add(len(jobs))
                    outline_regs[len(jobs)] = fitz.Rect(r)
                    # 밑줄 친 줄('- Spindle (pos. 14) must be held fast by all alterations.'): 밑줄이 글자 아래에 붙어
                    # OCR 이 'Spil Spindle its (pos. 14)' 처럼 엉터리로 읽고, 번역문 앞에 'Sp' 가 남았다 → 밑줄을 지우고 읽는다
                    ul = [h for h in hlines if r.x0 - 15 <= h.x0 and h.x1 <= r.x1 + 40 and r.y0 + 0.4 * r.height <= h.y0
                          and h.y1 <= r.y1 + 3]
                    # 영역 바깥(가장자리)의 세로 괘선도 지운다: 좁은 칸 글('Fault')을 괘선과 함께 읽다 통째로 못 읽었다.
                    # 영역 안(두 칸 글 사이)의 괘선은 남긴다 - 지우면 이웃 칸 글이 한 줄로 이어 읽힌다
                    ul += [v for v in vlines if v.intersects(clip) and (v.x1 <= r.x0 + 1 or v.x0 >= r.x1 - 1)]
                    lds = [ld for ld in leaders if ld.intersects(clip)]  # 양식 점선(……): OCR 할 때만 지운다
                    ul += lds
                    # 세로 윤곽선 글자 줄도 지우고 읽는다 (제외 목록만으로는 OCR 이 그 글자를 그대로 읽는다)
                    ul += [o + (-0.5, -0.5, 0.5, 0.5) for o in vregs if o.intersects(clip)]
                    if lds:
                        outline_leader_set[len(jobs)] = {tuple(round(v, 2) for v in ld) for ld in lds}
                    if ul:
                        outline_erase[len(jobs)] = [tuple(h) for h in ul]
                    jobs.append((pno, "page", clip, excl))
                # 90° 돌려 쓴 윤곽선 글자 줄(눕힌 도면 쪽의 머리말·바닥글): 그림을 돌려 가로로 읽는다.
                # 읽는 방향(위→아래 / 아래→위)을 모르므로 두 방향 모두 읽고 나중에 잘 읽힌 쪽을 쓴다
                for vr in vregs:
                    vclip = (vr + (-30, -6, 30, 6)) & page.rect
                    vexcl = [tuple(o) for o in vregs if o is not vr and o.intersects(vclip)]
                    vexcl += [tuple(o) for o in regs if o.intersects(vclip)]
                    for k in (1, 3):
                        vert_jobs[len(jobs)] = (fitz.Rect(vr), k)
                        jobs.append((pno, f"vpage{k}", vclip, vexcl))
            except Exception as e:  # noqa: BLE001
                print(f"  ! p.{pno + 1} 윤곽선 글자 검출 실패: {e}", file=sys.stderr)
            # 표·문서를 통째로 찍어 붙인 그림(점검표 스크린샷 등): 흰 배경 위주인 큰 그림만 OCR 한다.
            # 사진(흰 배경 적음)은 건드리지 않고, 글자가 적은 도식은 OCR 뒤 낱말 수로 다시 거른다.
            try:
                fig_rects = [fitz.Rect(j[2]) for j in jobs if j[0] == pno and j[1] == "figure"]
                for r in text_image_regions(page):
                    if any((r & f).get_area() > 0.8 * r.get_area() for f in fig_rects):
                        continue  # '그림 속 글자 번역' 옵션으로 이미 OCR 하는 그림
                    tag = figure_id_tag(page, r)
                    if tag:
                        # Siemens 설명서 그림 번호 '[lo_hotspt, 3, en_US]'(로직도)·'[sc…]'(화면 캡처):
                        # 그림 원본 그대로 (OCR 이 '_:13531:151' 을 '_113531:151' 로 읽어 로직도 판정을 빠져나가던 문제)
                        tag_kept.append((pno, tag))
                        continue
                    textimg_jobs.add(len(jobs))
                    jobs.append((pno, "page", r, [tuple(w) for w in pwords if w.intersects(r)]))
            except Exception as e:  # noqa: BLE001
                print(f"  ! p.{pno + 1} 표 그림 검출 실패: {e}", file=sys.stderr)
    if tag_kept:
        kinds = {}
        for pno, tag in tag_kept:
            kinds.setdefault(tag, []).append(pno + 1)
        for tag, ps in kinds.items():
            print(f"\n  · {FIG_TAG_KEEP.get(tag, '도식')} 그림 {len(ps)}개(그림 번호 '[{tag}…]', "
                  f"p.{', '.join(map(str, sorted(set(ps))[:8]))}{' …' if len(set(ps)) > 8 else ''}) → 그림 원본 유지", flush=True)
    if fhash:  # 페이지별 분석을 모두 통과 → "분석 중" 기록 해제 (크래시 아님)
        _analyze_inflight_clear(fhash)
        _analyze_crash_reset(fhash)
    n_fig = sum(1 for j in jobs if j[1] == "figure")
    if jobs:
        res = run_ocr_jobs(doc, jobs, ocr, cache, fhash, cfg, label=label, erase=outline_erase)
        doc_vocab = None
        # 운전 화면 캡처 그림 묶음: Tag 가 보이는 화면 그림과 앞뒤 3쪽 안의 같은 크기 그림도 운전 화면 (쪽마다 자리는 다르다)
        # (STG 0008-0010 720쪽 WinCC 사용자 트렌드 화면 - Tag 가 안 보여 'Y value'·'Trend' 만 번역돼 화면 위에 덮였다)
        dcs_figs = [(jobs[i][0], fitz.Rect(jobs[i][2])) for i in textimg_jobs if dcs_screen_figure(res.get(i, []))]
        for i in textimg_jobs:  # 글자가 적은 그림(도식·사진 라벨)은 버린다 → 원본 그림 그대로
            nw = sum(len([w for w in re.findall(r"[A-Za-z]{3,}", b.text) if re.search(r"[aeiouyAEIOUY]", w)])
                     for b in res.get(i, []) if b.conf >= 75)
            if nw < 15:
                res[i] = []
                continue
            # OCR 결과 대부분이 엉터리(저해상도 압력-온도 표: 'Fess !ihe, DUL NOL PeCormTHANenNded', 'oe', 'TG'):
            # 읽힌 몇 줄만 번역하면 표 안에 한글·영어·엉터리가 섞이고, 오인식 수치('$38 °C')가 번역문에 들어간다
            # → 그림 전체를 원본 그대로 둔다
            ratio, nbad = ocr_garbage_ratio([b.text for b in res.get(i, [])])
            if nbad >= 8 and ratio >= 0.25:
                print(f"\n  · p.{jobs[i][0] + 1} 표 그림 글자 인식 불량({nbad}곳, {ratio:.0%}) → 그림 원본 유지", flush=True)
                res[i] = []
                continue
            # 칸마다 독일어·영어를 나란히 쓴 데이터 표 그림('Berechnungsdruck design pressure', 'Raum chamber'):
            # 영어 낱말만 그림 위에 번역해 덮으면 독일어·한글·영어가 뒤섞이고 OCR 오타('Betnebsdruck')까지 섞여 조잡하다
            # → 그림 원본 그대로 (데이터시트 표로 보고 원문 유지 - STG 0008-0010 AEL 열교환기 '3 Operational and Thermal
            #  Design Data' 표, 사용자 지시. 표 밖의 절 제목·Remarks 문장은 번역)
            lets = [b for b in res.get(i, []) if re.search(r"[A-Za-z]{3,}", b.text)]
            mixed = [b for b in lets if (lambda ll: ll[2] >= 1 and ll[3] >= 1)(line_lang(b.text))]
            if len(mixed) >= 4 and len(mixed) >= 0.2 * len(lets):
                print(f"\n  · p.{jobs[i][0] + 1} 병기(영어+다른 나라 말) 데이터 표 그림({len(mixed)}칸) → 그림 원본 유지", flush=True)
                res[i] = []
                continue
            # 프로그램 창 화면 캡처: 메뉴 줄('Project Edit View Insert Online Options Tools Window Help',
            # 'File Action View Help') 또는 대화상자 단추('OK'·'Apply' + 'Cancel')가 보이는 그림 → 그림 원본 그대로
            # (STG 0008-0010 DIGSI 5 화면 'Hardware and protocols', 'Measuring-points routing' 이 그림 위에 번역돼 지저분하던 문제)
            ui_ws = {w for b in res.get(i, []) for w in re.findall(r"[A-Z][a-z]+|OK", b.text)}
            if len(ui_ws & SCREEN_MENU_WORDS) >= 3 or ("Cancel" in ui_ws and ui_ws & {"OK", "Apply", "Help"}):
                print(f"\n  · p.{jobs[i][0] + 1} 프로그램 화면 캡처 그림(메뉴·단추) → 그림 원본 유지", flush=True)
                res[i] = []
                continue
            if tree_view_figure(res.get(i, [])):
                print(f"\n  · p.{jobs[i][0] + 1} 프로그램 트리·목록 창 화면 캡처 그림 → 그림 원본 유지", flush=True)
                res[i] = []
                continue
            # 운전 화면(DCS/HMI·WinCC) 캡처 그림: 설비 Tag(KKS 'MAD10CT010')·경보/트렌드 단추가 보인다. 트렌드 범례
            # 'TURBINE SPEED', 'GENERATOR POWER OUTPUT' 가 번역돼 화면 위에 엉망으로 겹쳐 써졌다 (STG 0008-0010 719·720쪽
            # WinCC 'Trends Archive' 화면 - 쪽 전체 화면 캡처는 이미 원문, 설명서 쪽에 끼운 화면 그림도 같게 원문)
            if any(abs(q - jobs[i][0]) <= 3 and abs(fr.width - jobs[i][2].width) <= 15
                   and abs(fr.height - jobs[i][2].height) <= 15 for q, fr in dcs_figs):
                print(f"\n  · p.{jobs[i][0] + 1} 운전 화면(DCS/HMI) 캡처 그림 → 그림 원본 유지", flush=True)
                res[i] = []
                continue
            # 기능 로직도·신호 흐름도(SIPROTEC '기능 로직': 파라미터 번호 '_:13531:151', 논리 게이트 'AND'·'Max'):
            # 작은 라벨 일부만 번역돼 그림 위에 한글·영어가 섞이고 겹쳐 지저분하다 → 그림 원본 그대로 (사용자 요청)
            n_addr = sum(len(re.findall(r"_:\d{2,}", b.text)) for b in res.get(i, []))
            n_gate = sum(1 for b in res.get(i, []) if LOGIC_GATE_RE.fullmatch(b.text.strip()))
            if n_addr >= 3 or n_gate >= 2:
                print(f"\n  · p.{jobs[i][0] + 1} 기능 로직도 그림(신호·파라미터 번호 {n_addr}, 게이트 {n_gate}) → 그림 원본 유지", flush=True)
                res[i] = []
                continue
            # 프로그램 화면 캡처(버튼·창 이름만 있는 그림: 'Detector Service Program', 'Read Sensitivity', 'Poti Position'):
            # 문장이 없어 소문자로 시작하는 낱말이 거의 없다. 몇 개 라벨만 번역돼 화면 위에 엉뚱하게 덮이고
            # (빨간 동그라미 '7' → '@'), 본문이 가리키는 버튼 이름과도 달라지므로 그림 전체를 원본 그대로 둔다
            if doc_vocab is None:  # 문서 텍스트층 낱말 (OCR 이 지어낸 엉터리 낱말 'Priweeitigui', 'sarap' 을 거르는 기준)
                doc_vocab = set()
                for pg in doc:
                    try:
                        doc_vocab.update(w.lower() for w in re.findall(r"[A-Za-z]{3,}", pg.get_text("text")))
                    except Exception:  # noqa: BLE001
                        pass
            raw_ws = [w for b in res.get(i, []) if b.conf >= 60 for w in re.findall(r"[A-Za-z]{3,}", b.text)]
            if len(doc_vocab) >= 300:  # (Tesseract 판에 따라 엉터리 소문자 낱말이 섞여 나온다 → 문서에 있는 낱말만 센다)
                raw_ws = [w for w in raw_ws if w.lower() in doc_vocab]
            low = sum(1 for w in raw_ws if w[0].islower())
            title = sum(1 for w in raw_ws if w[0].isupper() and any(c.islower() for c in w[1:]))
            caps = sum(1 for w in raw_ws if w.isupper())
            # (도면 그림의 대문자 부품 라벨 'BEARING SEAL', 'SHAFT' 는 화면 캡처가 아니다 → 첫 글자만 대문자인 낱말이 대부분일 때만)
            # (화면 캡처: 버튼·창 이름처럼 첫 글자만 대문자인 낱말이 55% 이상, 소문자 시작 낱말 45% 미만.
            #  문서 그림 - 점검표 0.43/0.57, 진동 기준 문단 0.12~0.27/0.73~0.88 - 은 해당 없음)
            # (양식 그림 - 윤활 기준표 'SHELL', 'TO REPLACE THE ENTIRE OIL …' - 은 대문자 낱말이 30% 넘게 섞여 해당 없음)
            if (len(raw_ws) >= 10 and low < 0.45 * len(raw_ws) and title >= 0.55 * len(raw_ws)
                    and caps < 0.2 * len(raw_ws)):
                res[i] = []
        for i, (pno, mode, clip, excl) in enumerate(jobs):
            if i in vert_jobs:
                continue  # 세로 윤곽선 글자: 아래에서 따로 (가로 줄 정리 단계를 거치지 않게)
            if mode == "words":
                assign_ocr_words(per_page.get(pno, []), res.get(i, []), doc[pno])
                per_page[pno] = split_garbled_toc(per_page.get(pno, []), doc[pno].rect)
                per_page[pno] = split_garbled_title_lines(per_page[pno])
                per_page[pno] = merge_garbled_continuations(per_page.get(pno, []), doc[pno])
                # 표 판단(BOM·수치표·Tag 열)은 OCR 전의 엉터리 글로 했으므로 OCR 글로 다시 한다
                # (Franke 설명서 'Spare parts | Order no. | Pos. | Quantity' 예비품 표가 번역되고, 목차가 '수치 위주 표'로
                #  통째 원문이 되던 문제 - STG 0008-0010)
                us_ = per_page[pno]
                for u in us_:
                    if u.source == "native-ocr" and _PRE_OCR_TABLE_KEEP_RE.match(u.scope_keep or ""):
                        u.scope_keep = ""
                mark_keep_columns(us_)
                mark_keep_tables(us_)
                mark_free_parts_lists(us_)
                mark_header_parts_lists(us_)
                keep_partly_read_tables(per_page[pno])
                continue
            if i in outline_regs:
                res[i] = _ocr_blocks_in_region(res.get(i, []), outline_regs[i])
                res[i] = split_ocr_blocks_at_rules(res[i], outline_hl.get(pno, []))
                res[i] = strip_rule_as_letter(res[i], outline_vl.get(pno, []))
                res[i] = split_ocr_lines_at_vrules(res[i], outline_vl.get(pno, []), doc[pno])
                if outline_erase.get(i):
                    # OCR 전에 지운 밑줄은 OCR 이 못 보므로 여기서 다시 붙인다 (번역문 폭에 맞춰 밑줄을 다시 그리게)
                    hs_ = [fitz.Rect(e) for e in outline_erase[i] if (e[2] - e[0]) > 3 * max(e[3] - e[1], 0.1)
                           and tuple(round(v, 2) for v in e) not in outline_leader_set.get(i, set())]
                    nb_ = []
                    for b in res[i]:
                        lns = [ln[:4] for ln in (getattr(b, "lines", None) or [])] or [tuple(b.rect)]
                        found = []
                        for ln in lns:
                            w_ = max(ln[2] - ln[0], 1.0)
                            hgt_ = max(ln[3] - ln[1], 4.0)
                            # (밑줄은 글 줄 폭 안팎 - 상자 아래 테두리처럼 훨씬 긴 선은 밑줄이 아니다)
                            m_ = [h for h in hs_ if ln[3] - 2.5 <= h.y0 <= ln[3] + 3
                                  and min(h.x1, ln[2]) - max(h.x0, ln[0]) >= 0.6 * w_
                                  and h.x0 >= ln[0] - 1.5 * hgt_ and h.x1 <= ln[2] + 1.5 * hgt_]
                            if m_:
                                found.append(m_[0])
                        if found and len(found) == len(lns) and not getattr(b, "uls", None):
                            b = copy.copy(b)
                            b.uls = [tuple(h) for h in found]
                        nb_.append(b)
                    res[i] = nb_
            for b in res.get(i, []):
                # 신뢰도가 낮은 짧은 조각(그림·로고·괘선을 글자로 잘못 읽은 것)은 버린다
                # (모음이 든 3글자 이상 낱말이 2개 미만이면서 신뢰도 78 미만 → 원본 그림 그대로 둔다)
                good = [w for w in re.findall(r"[A-Za-z]{3,}", b.text) if re.search(r"[aeiouyAEIOUY]", w)]
                if b.conf < 78 and len(good) < 2:
                    # 표 그림의 칸 안 한 낱말('Required', 신뢰도 66)은 잡음이 아니다 → 60 이상이면 살린다
                    if not (i in textimg_jobs and b.cell is not None and good and b.conf >= 60):
                        continue
                if b.cell is None and b.conf < 90 and len(re.sub(r"[^A-Za-z]", "", b.text)) < 3:
                    continue  # 표 밖에 홀로 있는 한두 글자 조각
                u = block_to_unit(pno, b)
                u.text = OCR_GE_RE.sub("≥ ", u.text)  # Tesseract 가 '≥ 85%' 의 ≥ 를 '2' 로 읽는 경우
                if i in outline_jobs:
                    if not re.search(r"[A-Za-z]{2,}", b.text):
                        continue  # 윤곽선 영역에서 낱말이 안 나옴(숫자/그림 조각) → 원본 그대로
                    u.text = fix_ocr_paren_initial(u.text)
                    if getattr(u, "_ocr_line_texts", None):
                        u._ocr_line_texts = [fix_ocr_paren_initial(t) for t in u._ocr_line_texts]
                    u.source = "ocr-outline"  # 텍스트층이 없는 자리 → 리댁션 없이 패치로만 덮는다
                elif i in textimg_jobs:
                    u.source = "ocr-image"  # 표·문서 그림: 그림 위에 패치로 덮는다
                    u.text = clean_ocr_image_text(u.text)
                    if not u.text:
                        continue
                    if ocr_non_english(u.text):
                        # 그림 속 독일어 줄: OCR 이 움라우트를 못 읽어('Ölrücklauf vom' → 'Olriicklauf vorn') 언어 판단을
                        # 빠져나간다 → 영어 사전 낱말이 거의 없는 줄은 병기 외국어로 보고 원문 (Franke 사이펀 그림 설명 상자)
                        u.scope_keep = "병기: 영어 외 언어(그림 속 글) → 원문 유지"
                    img_units.append(u)
                per_page.setdefault(pno, []).append(u)
        for pno in {j[0] for j in (jobs[k] for k in outline_jobs)}:
            per_page[pno] = merge_dup_outline_units(per_page.get(pno, []))
            for u in per_page[pno]:
                if u.source == "ocr-outline" and u.text:
                    u.text = drop_repeated_tail(u.text)
            per_page[pno] = split_outline_paragraph_breaks(per_page.get(pno, []), doc[pno])
            per_page[pno] = split_outline_toc(per_page.get(pno, []))
            per_page[pno] = fill_missing_outline_toc_lines(doc[pno], per_page[pno], ocr)
            trim_outline_bullets(doc[pno], per_page.get(pno, []))
            tighten_overlapping_outline_boxes(doc[pno], per_page.get(pno, []))
            mark_outline_bold(doc[pno], per_page.get(pno, []))
            snap_outline_sizes(per_page.get(pno, []))
            extend_outline_unit_edges(doc[pno], per_page.get(pno, []))
            assign_outline_table_cells(doc[pno], per_page.get(pno, []))
            unify_row_outline_bold(per_page.get(pno, []))  # (표 칸이 정해진 뒤: 표 행은 칸마다 굵기가 다르다)
            outline_glyph_colors(doc[pno], per_page.get(pno, []))
            outline_cap_heights(doc[pno], per_page.get(pno, []))
            unify_outline_toc_sizes(doc[pno], per_page.get(pno, []))
        for u in merge_image_cells(img_units):  # 같은 칸에서 따로 읽힌 조각 → 하나로 (줄 어긋남 방지)
            if u in per_page.get(u.page, []):
                per_page[u.page].remove(u)
            if u in img_units:
                img_units.remove(u)
        # 숫자가 든 칸: 저해상도 그림의 부호(<, ≤, ≥)는 OCR 로 믿을 수 없다 → 글자 부분만 번역하고
        # 부호·숫자 부분은 원본 그림 픽셀 그대로 둔다 ('Width < 10 mm' → '폭' + 원본 '< 10 mm')
        # (표 칸의 짧은 글만: 문단 줄을 쪼개면 'Group 1: Large machines with rated power above 300 kW …' 가
        #  낱말 조각마다 따로 번역·덮어쓰기되어 원문 조각과 섞인다)
        for u in [x for x in img_units if re.search(r"\d", x.text)
                  and (x.cell is not None or len(re.findall(r"[A-Za-z]{2,}", x.text)) <= 8)]:
            segs = split_numeric_image_unit(doc[u.page], u, ocr)
            if segs:
                per_page[u.page].remove(u)
                img_units.remove(u)
                per_page[u.page].extend(segs)
                img_units.extend(segs)
        # 쪽 배경 그림이 같은 쪽을 찍은 스캔인 경우: 그림 속 글자를 OCR 로 다시 읽으면 텍스트층 문구와 같은 글이
        # 두 번 번역돼 서로 겹친다(표 윗줄이 4pt 글씨로 두 겹) → 근처 텍스트층 낱말과 대부분 같은 OCR 문구는 버린다
        for u in list(img_units):
            ws = [w.lower() for w in re.findall(r"[A-Za-z]{2,}", u.text)]
            if not ws:
                continue
            near = " ".join(v.text for v in per_page.get(u.page, []) if not v.ocr
                            and v.rect.intersects(u.rect + (-2 * u.size, -1.5 * u.size, 2 * u.size, 1.5 * u.size))).lower()
            near_ws = set(re.findall(r"[a-z]{2,}", near))
            if near_ws and sum(1 for w in ws if w in near_ws) >= 0.6 * len(ws):
                img_units.remove(u)
                if u in per_page.get(u.page, []):
                    per_page[u.page].remove(u)
        keep_image_numeric_cells(img_units)
        keep_suspect_image_numbers(img_units, [jobs[k][:3] for k in textimg_jobs])
        keep_drawing_image_labels(doc, img_units)
    for pno in pages:
        mark_vector_page_bold(doc[pno], per_page.get(pno, []))
        fix_shrunk_ocr_lines(per_page.get(pno, []))
        mark_ocr_logos(per_page.get(pno, []), doc[pno].rect)
        mark_logo_taglines(doc[pno], per_page.get(pno, []))
        mark_signal_word_labels(doc[pno], per_page.get(pno, []))
        mark_model_name_labels(per_page.get(pno, []))
        mark_ocr_code_lines(per_page.get(pno, []))
        mark_drawing_legends(doc[pno], per_page.get(pno, []))
    harmonize_outline_sizes([u for pno in pages for u in per_page.get(pno, [])])
    all_units: list[Unit] = []
    for pno in pages:
        us = [u for u in per_page.get(pno, []) if u.text]
        mark_outline_bullets(doc[pno], us)
        us = merge_outline_paragraphs(us, page_vertical_rules(doc[pno]) if any(u.source == "ocr-outline" for u in us) else None)
        per_page[pno] = merge_paragraphs(us, page_edges(doc[pno])[1])
        per_page[pno] = merge_korean_lines(per_page[pno])  # 영·한 병기 문서의 제조사 한글 문단 (0009)
        align_icon_note_columns(doc[pno], per_page[pno])  # 아이콘 옆 설명 글 세로줄 맞춤 (STG 0008-0009 안전 정보)
        unify_cell_column_align(per_page[pno])  # 표 열 안에서 꽉 찬 칸만 가운데 맞춤으로 들여 써지지 않게 (0357 70쪽)
        if any(u.source in ("ocr-page", "ocr-outline") for u in per_page[pno]):
            # 스캔 쪽의 부품·재질 표('No. | Description | Material'): 글자층 쪽에서만 하던 BOM 판단을 OCR 글에도
            # (0009 Start-up burner 밸브 카탈로그 p.430 패킹 부품표가 통째 번역되던 문제)
            # 윤곽선 글자 표도 (STG 0008-0010 p.1644 ARI 'Pos. | Sp.p. | Description | Fig. …' 부품 표가 번역되던 문제)
            mark_header_parts_lists(per_page[pno])
    if vert_jobs:
        vl_cache: dict = {}
        for u in vertical_ocr_units(jobs, vert_jobs, res):
            if u.page in per_page:
                # 표 칸 안의 세로 라벨(양옆이 표 세로 괘선 - 'Full lift safety valve Fig. 901/902/911/912'): 좁은 칸에
                # 돌린 번역문이 다 안 들어가 원문 글자 위에 겹쳐 보였다(STG p.1644) → 원문 그대로 둔다.
                # (가로 OCR 에서는 지우고 읽으므로 이웃 칸 값과 엉터리로 붙지 않는다)
                if u.page not in vl_cache:
                    try:
                        vl_cache[u.page] = rule_segments(doc[u.page].get_drawings())[1]
                    except Exception:  # noqa: BLE001
                        vl_cache[u.page] = []
                r_ = u.rect

                def _cover(vs, r_=r_):  # 표 괘선은 행마다 짧은 토막으로 그려진다 → 토막 길이를 합쳐 본다
                    return sum(max(0.0, min(v.y1, r_.y1) - max(v.y0, r_.y0)) for v in vs) >= 0.8 * r_.height

                vls = vl_cache[u.page]
                # (오른쪽 괘선 대신 바로 옆에 행 값이 줄지어 있는 표 첫 열 라벨도: 'max. set pressure stainless steel
                #  version - Spring …' 이 돌린 번역문으로 옆 칸 설정 압력 값(20~33)을 덮었다 - STG p.1646 ARI 용량 표)
                beside = sum(1 for o in per_page[u.page] if not o.rotated and r_.x1 - 2 <= o.rect.x0 <= r_.x1 + 25
                             and r_.y0 <= (o.rect.y0 + o.rect.y1) / 2 <= r_.y1)
                # (오른쪽 괘선이 번역문 자리로 넓힌 상자 안쪽에 있을 수 있다 - STG p.1646 라벨 칸 57~71, 상자 61~81)
                if (_cover([v for v in vls if r_.x0 - 14 <= v.x1 <= r_.x0 + 4])
                        and (_cover([v for v in vls if r_.x0 + 6 <= v.x0 <= r_.x1 + 14]) or beside >= 4)):
                    continue
                # 굵기: 가로 윤곽선 글자처럼 획 두께로 (세로 머리말·절 제목은 굵은 글씨)
                sr = _stroke_ratio(doc[u.page], list(u.ocr_lines) or [tuple(u.rect)], u.size)
                if sr is not None:
                    u.bold = sr >= _outline_bold_thr(u.size)
                per_page[u.page].append(u)
    # 병기 문서 판단: 영어 본문이 있는 쪽이 2쪽 이상이면 영어가 아닌 글은 어느 쪽에 있든 번역하지 않는다
    # (영어 쪽·독일어 쪽이 번갈아 나오는 매뉴얼에서 독일어 쪽까지 번역되던 문제). 영어가 거의 없는 외국어 전용 문서는 그대로 번역
    en_pages = sum(1 for pno in pages if english_prose_units(per_page[pno]) >= 3)
    bilingual_doc = en_pages >= 2
    # 제조사 카탈로그 묶음: 표의 낱말 칸(머리글·부품 이름)은 번역 대상으로 먼저 풀어 둔다
    # (병기 판단보다 먼저 풀어야 핀란드어 칸 'TYYPPI' 는 병기 규칙으로 원문 유지된다)
    catalog_early = catalog_pages(pages, per_page) if cfg.scope == "om" else set()
    for pno in catalog_early:
        release_catalog_table_keeps(per_page[pno])
    for pno in pages:
        us = per_page[pno]
        mark_foreign_language(doc[pno], us, force=bilingual_doc)
        if pno not in scopes:
            if cfg.scope == "om":
                scopes[pno] = page_scope(doc[pno], us, drawing_counts.get(pno, 0))
            else:
                # 전부 번역: 데이터시트·도면·인증서·A3 쪽도 번역. 부품목록(BOM) 쪽만 원문 (제목·문장은 번역)
                sc = page_scope(doc[pno], us, drawing_counts.get(pno, 0))
                why_ = sc[1] or ""
                keep_pg = not sc[0] and (BOM_PAGE_REASON_RE.search(why_) or WHOLE_KEEP_REASON_RE.search(why_)
                                         or DRAWING_TB_REASON_RE.search(why_))
                if (not sc[0] and not keep_pg and (GUESSED_DRAWING_RE.search(why_) or DRAWING_PAGE_REASON_RE.search(why_))
                        and _titleblock_hits(doc[pno]) >= 4):
                    # 제목 낱말('Circuit diagram')이나 선 개수로 짐작한 도면은 표제란 낱말이 4가지 이상일 때만 도면
                    # (Phoenix Contact 제품 쪽의 'Circuit diagram' 소제목 - STG 5708쪽: 제목만 번역되고 소제목은 영어로 남던 문제)
                    keep_pg, sc = True, (False, f"{why_} + 도면 표제란")
                scopes[pno] = sc if keep_pg else (True, "")
    if cfg.scope == "om":
        # 앞뒤가 모두 데이터시트/도면인데 혼자 번역되는 쪽 바로잡기.
        # 일부 페이지만 처리할 때도 전체 번역과 판단이 같도록, 범위 바로 바깥 쪽(글자층 있는 쪽만)도 판단에 참고한다
        sel = set(pages)
        nb_pages, nb_scopes, nb_units = list(pages), dict(scopes), dict(per_page)
        for q in sorted({x for p_ in pages for x in (p_ - 1, p_ + 1)} - sel):
            if not (0 <= q < len(doc)):
                continue
            if q in skip_pages:  # 분석 중 죽었던 페이지는 이웃 참고에서도 건드리지 않는다
                continue
            try:
                pg = doc[q]
                if classify_page(pg) != "native":
                    continue
                if large_drawing_page(pg) and not _large_doc_list(pg):
                    nb_scopes[q] = (False, "대형 페이지(A3 이상) → 도면으로 판단")
                    us_q = []
                else:
                    us_q = merge_paragraphs([u for u in extract_units(pg) if u.text], page_edges(pg)[1])
                    nb_scopes[q] = page_scope(pg, us_q, len(pg.get_cdrawings()) if hasattr(pg, "get_cdrawings") else 0)
                nb_units[q] = us_q
                nb_pages.append(q)
            except Exception:  # noqa: BLE001
                continue
        smooth_scopes(sorted(nb_pages), nb_scopes, nb_units)
        for p_ in pages:
            scopes[p_] = nb_scopes[p_]
    if cfg.scope == "om":
        unify_subdoc_scopes(pages, per_page, scopes, doc)
        unify_manual_figure_pages(pages, per_page, scopes, doc)
        unify_running_header_scopes(pages, per_page, scopes, doc)
        catalog = unify_catalog_scopes(pages, per_page, scopes, doc)
        unify_ocr_banner_titles(pages, per_page)  # 스캔 카탈로그 쪽마다 같은 자리 큰 제목 통일 (0009 49~51쪽)
        # 운전 화면(DCS/HMI) 캡처 스캔 쪽은 통째 원문 유지 (STG 0008-0010 115~133쪽, 사용자 요청)
        mark_screen_pages(pages, per_page, scopes, doc, exclude=catalog)
    else:
        catalog = set()
        # 운전 화면(DCS/HMI 캡처) 쪽은 전부 번역 모드에서도 원문 유지 (사용자 지시)
        mark_screen_pages(pages, per_page, scopes, doc)
    for pno in pages:  # 주문 코드표 쪽은 두 방식 모두 통째 원문 (0042_1 13·25·38쪽, 사용자 지시)
        if ordering_code_page(doc[pno], per_page[pno]):
            scopes[pno] = (False, ORDER_CODE_REASON)
    # (전부 번역 모드에서도: 원문으로 둔 도면·BOM 쪽의 머리말·바닥글은 다른 쪽과 같게 번역)
    running = running_band_ids(pages, per_page, scopes, doc)
    for pno in pages:
        us = per_page[pno]
        ok, why = scopes[pno]
        # 데이터시트/사양서 페이지라도 표 밖의 설명 문장(Technical Specifications·Utilisation 아래 글 등)은 번역
        pwords = None
        if not ok and ((cfg.scope == "om" and DS_PROSE_REASON_RE.search(why or ""))
                       or (cfg.scope != "om" and (DRAWING_PAGE_REASON_RE.search(why or "")
                                                  or GUESSED_DRAWING_RE.search(why or "")))):
            if any(u.ocr for u in us):  # 스캔+숨은 글자층 쪽: 숫자 값 칸 위치는 숨은 글자층 낱말로 안다
                try:
                    pwords = [fitz.Rect(w[:4]) for w in doc[pno].get_text("words")]
                except Exception:  # noqa: BLE001
                    pwords = None
            prose = datasheet_prose_ids(us, pwords)
            prose |= _legend_peer_ids(us, prose)
        else:
            prose = set()
        if not ok and BOM_PAGE_REASON_RE.search(why or ""):
            # 부품목록(BOM) 쪽: 목록은 원문, 절 제목('3.5.3.1 General assembly and parts list type GL')·
            # 그림 제목('Fig. 3.5.3.1 GL standard execution.')·설명 문장은 번역 (0045_1 498~525쪽)
            def _bom_sentence(u) -> bool:
                # 목록 안 부품 이름이 두세 행 붙어 읽힌 것('Lift limitation ring Spindle ring' - 윤곽선 글자 OCR)은
                # 문장이 아니다 → 문장 끝 부호가 있거나 문장에만 나오는 낱말(the/to/for…)이 든 글만 (ARI 부품 목록 2-5쪽)
                t = u.text.strip()
                ph = doc[pno].rect.height
                if u.rect.y1 <= 0.08 * ph or u.rect.y0 >= 0.92 * ph:
                    return True  # 머리말·바닥글: 다른 쪽과 같게 번역
                return bool(re.search(r"[.!?:]$", t)) or bool(
                    {w.lower() for w in _WORD_RE.findall(t)} & (_SENTENCE_WORDS | {"for", "of", "about", "see", "refer"}))
            prose = {i for i in prose | datasheet_prose_ids(us, None)
                     if _bom_sentence(next(u for u in us if id(u) == i))} | {
                id(u) for u in us if u.cell is None and not u.tkey and not u.rotated
                and (CAPTION_LINE_RE.match(u.text.strip())
                     or re.match(r"^\d{1,2}(?:\.\d{1,2}){1,4}\.?\s+[A-Z][A-Za-z]+(?:[ -][A-Za-z][\w/-]*){0,10}$", u.text.strip()))}
        graphs = graph_regions(doc[pno]) if cfg.scope == "om" else []
        if not ok and cfg.scope == "om" and GRAPH_PROSE_REASON_RE.search(why or ""):
            # 그래프·개략도 쪽: 그래프 영역 밖의 설명 문장('Notes: Area A for continuous operation',
            # 'Performance test according to:')만. 표 칸·축 이름·변수 이름('Inlet steam pressure (Nom.)')은 원문
            # (쪽 테두리 선을 표로 읽어 문장도 표 칸 안으로 잡히는 경우가 있어 칸 여부는 보지 않는다)
            def _form_label(u):
                # 'Number of load changes:  2 500  load changes' 같은 항목 이름: 같은 줄 오른쪽에 값이 있다 → 원문
                if not u.text.rstrip().endswith(":"):
                    return False
                return any(o is not u and o.rect.x0 >= u.rect.x1 - 2 and o.rect.x0 - u.rect.x1 < 200
                           and min(o.rect.y1, u.rect.y1) - max(o.rect.y0, u.rect.y0) >= 0.5 * min(o.rect.height, u.rect.height)
                           for o in us)
            def _legend_item(u):
                # 그래프 아래 기호 설명 'v   Flow velocity' (왼쪽에 짧은 기호가 있는 줄): 옆 줄
                # 'L  Unsupported immersion length …' 처럼 번역 (같은 범례 안에서 한글·영어가 섞이지 않게)
                if u.cell is not None or u.rotated or len(_WORD_RE.findall(u.text)) < 2 or re.search(r"\d", u.text):
                    return False
                if not any(0 <= u.rect.y0 - (g.y1 - 2) < 80 for g in graphs):
                    return False  # 범례는 그래프 바로 아래에 있다 (제목 줄 'B  Backpressure type' 제외)
                return any(o is not u and len(o.text.strip()) <= 2 and 0 <= u.rect.x0 - o.rect.x1 < 40
                           and min(o.rect.y1, u.rect.y1) - max(o.rect.y0, u.rect.y0) >= 0.5 * min(o.rect.height, u.rect.height)
                           for o in us)
            prose = {id(u) for u in us if (_graph_sentence(u) or _legend_item(u)) and not _form_label(u)
                     and not any(abs(fitz.Rect(u.rect) & g) >= 0.5 * max(abs(fitz.Rect(u.rect)), 1e-6) for g in graphs)}
        elif ok and graphs and cfg.scope == "om":
            # 설명 쪽 안의 그래프: 그래프 자체(축 눈금·축 이름·곡선 라벨)는 원문 유지, 주변 문장은 그대로 번역
            for u in us:
                r = fitz.Rect(u.rect)
                if not u.scope_keep and any(abs(r & g) >= 0.6 * max(abs(r), 1e-6) for g in graphs) and not _graph_sentence(u):
                    u.scope_keep = "그래프 (원문 유지)"
        if ok:
            # 명판(Name plate) 예시 그림: 실물 명판에 새겨진 글자 그대로 원문 유지
            # (KSB 0045 20쪽: 'Frame 200 (28.55kW) 50Hz', 'Seal' 만 번역되고 ID·SN·PO·rpm 등은 원문으로 섞이던 문제)
            for plate in (nameplate_regions(doc[pno], us) if cfg.scope == "om" else []):
                for u in us:
                    if not u.scope_keep and plate.contains(fitz.Rect(u.rect)):
                        u.scope_keep = "명판 그림 안의 글 (원문 유지)"
            # 제품 사진 위에 얹은 아주 작은 글자(3.5pt 미만: 사진 속 명판 'Valve Position Indicator / TYPE MECHANICAL
            # SWITCH …', 0009 120·560쪽 HKC APL): 번역하면 최소 글자 크기 때문에 커져 명판 글과 겹친다 → 원문
            small = [u for u in us if not u.scope_keep and not u.ocr and u.size and u.size < 3.5]
            if small:
                try:  # (사진이 작은 그림 조각 수백 개로 나뉘어 들어 있을 수 있다 → 글자 밑을 덮는 조각 넓이로 판단)
                    photos = [fitz.Rect(im["bbox"]) for im in doc[pno].get_image_info()]
                except Exception:  # noqa: BLE001
                    photos = []
                for u in small:
                    r = fitz.Rect(u.rect)
                    if abs(r) > 0 and sum(abs(r & ph) for ph in photos if ph.intersects(r)) >= 0.6 * abs(r):
                        u.scope_keep = f"사진 위 작은 글자({u.size:.1f}pt, 명판) → 원문 유지"
        # 영·한 병기(원문에 한글 번역이 이미 있음): 한글 줄과 그 짝 영어 문구는 원문 유지 (Zeeco 버너 매뉴얼 0009)
        mark_korean_bilingual(us, doc[pno].rect)
        if prose and "카탈로그 데이터시트" in (why or ""):
            # 제조사 카탈로그 데이터시트: 진짜 설명 문장만 (마침표로 끝난 4낱말 이상, 또는 8낱말 이상 중 소문자 5개 이상).
            # 제목('COM-Module with two micro switches …')·값 칸('Aluminium with high vision beacon')·
            # 부품 이름('Cover with hinge')·양식 바닥글('checked: … status: …')은 원문 (사용자 요청: 데이터시트 통째 원문)
            szs = sorted(u.size for u in us if u.size)
            med_ = szs[len(szs) // 2] if szs else 10.0

            def _cat_sentence(u):
                if u.rotated or (u.size and u.size > 1.15 * med_) or u.cell is not None or u.tkey:
                    return False
                ws = _WORD_RE.findall(u.text)
                low = sum(1 for w in ws if w[0].islower())
                return ((len(ws) >= 4 and low >= 2 and bool(re.search(r"[.!?]\s*$", u.text.strip())))
                        or (len(ws) >= 8 and low >= 5))
            prose = {id(u) for u in us if id(u) in prose and _cat_sentence(u)}
        if prose and (why or "").startswith("데이터시트/양식 페이지"):
            # 양식형 데이터시트('INSTRUMENT SPECIFICATION', 'SPECIFICATION SHEET'): 표 칸은 값까지 모두 원문
            # (사용자 요청: 데이터시트는 통째 원문. 표 밖의 각주·설명 문단만 번역)
            prose = {id(u) for u in us if id(u) in prose and u.cell is None and not u.tkey}
        if prose is not None and not ok and (why or "").startswith("적합성 선언서"):
            # 적합성 선언서: 맨 위 큰 제목('Declaration of Conformity')도 번역 (인증 번호 표는 원문)
            top = [u for u in us if u.cell is None and not u.tkey and not u.rotated and u.size
                   and u.rect.y1 <= doc[pno].rect.y0 + 0.15 * doc[pno].rect.height and re.search(r"[A-Za-z]{3,}", u.text)]
            if top:
                big = max(u.size for u in top)
                prose = prose | {id(u) for u in top if u.size >= 0.95 * big}
        if prose:
            prose = expand_footnote_ids(us, prose, pwords)  # 카탈로그 문장 거르기 뒤에도 같은 각주 목록은 전부 번역
        # (주문 코드표 쪽은 머리말·바닥글까지 통째 원문 - 사용자 지시 '이 Page 전체 번역 안되게')
        run_ids = {id(u) for u in us if id(u) in running} if not ok and why != ORDER_CODE_REASON else set()
        if prose:
            scopes[pno] = (False, f"{why} → 표 밖 설명 문장 {len(prose)}개는 번역")
        if run_ids - prose:
            scopes[pno] = (False, f"{scopes[pno][1]} → 머리말·바닥글 {len(run_ids - prose)}개는 다른 쪽과 같게 번역")
        prose = prose | run_ids
        for i, u in enumerate(us):
            u.idx = i
            if (u.scope_keep or "").startswith(("검토 마크업", "영한 병기")):
                pass  # 페이지에 박힌 검토 의견·원문에 이미 있는 한글은 범위 설정과 상관없이 번역하지 않는다
            elif not ok and id(u) not in prose:
                u.scope_keep = why
            elif cfg.scope != "om" and not ALL_SCOPE_KEEP_RE.match(u.scope_keep or ""):
                u.scope_keep = ""  # 전부 번역: 내용 판단 원문 유지(도면 라벨·수치표·그래프 등)는 풀고, 병기·BOM·Tag 열·안전 사유만 남긴다
            if not u.scope_keep and not u.ocr and (is_garbled_text(u.text) or _BROKEN_PAGE_NO_RE.match(u.text or "") or any(
                    sp.get("_cid_undecoded") for ln in (u.segs or []) for sp in ln.get("spans", []))):
                # 글자 코드표가 깨진 글꼴: 화면엔 정상이지만 추출하면 'ĂƌďŽŶ' 같은 문자 → 다시 그리면 깨진 글자가
                # 그대로 찍힌다. 손대지 않으면 원본 글꼴로 정상 표시되므로 원문 유지
                u.scope_keep = "글자 인코딩 깨짐(원본 글꼴) → 원문 유지"
            if not u.scope_keep and u.ocr and interleaved_languages(u.text):
                # 언어별 단이 바짝 붙은 스캔 쪽: 옆 단 줄이 번갈아 섞인 덩어리를 번역하면 독일어·프랑스어 원문까지 덮는다
                # (STG 0008-0010 9793쪽 Rittal 3개 언어 설명서) → 그 덩어리는 원본 그대로
                u.scope_keep = "병기: 영어 외 언어(옆 단과 섞여 읽힘) → 원문 유지"
            if not u.scope_keep and u.ocr and _ocr_junk_head(u.text):
                # 그림 조각을 글자로 잘못 읽은 토막이 앞에 붙은 줄('Q 50) E 2 re) 2 4 a Ss rte 3 ra S WLE D system light …' - 9787쪽)
                u.scope_keep = "OCR 로 못 읽은 글자가 섞인 줄 → 원문 유지"
            all_units.append(u)
        for u in _stray_ocr_words(us):
            u.scope_keep = "OCR 로 못 읽은 글자가 섞인 줄 → 원문 유지"
    unify_keep_tables(all_units)
    keep_garbled_tables(all_units)
    if cfg.scope != "om":
        for u in all_units:  # (같은 양식 표 통일로 다시 붙은 '수치 위주 표' 등도 풀기)
            if u.scope_keep and scopes.get(u.page, (True, ""))[0] and not ALL_SCOPE_KEEP_RE.match(u.scope_keep):
                u.scope_keep = ""
    if catalog:
        # 같은 양식 통일(unify_keep_tables)로 다시 묶인 낱말 칸도 풀되, 외국어 칸은 병기 규칙대로 원문
        for u in all_units:
            if u.page in catalog and _CATALOG_RELEASE_RE.match(u.scope_keep or "") and _is_foreign(u.text):
                u.scope_keep = f"병기: 영어 외 언어({foreign_lang_name(u.text)}) → 원문 유지"
        release_catalog_table_keeps([u for u in all_units if u.page in catalog])
    unify_bom_tables(all_units)
    release_ocr_bg_columns(all_units)
    trim_ocr_box_bleed(all_units)
    # 보호 토큰화 직전 상태(파일·설정만으로 결정됨)를 캐시에 저장 → 다음 실행에서 분석을 건너뛴다.
    # (classify_unit/fix_ocr_tokens 는 _finalize_units 에서 매번 새로 실행 → 용어집·수정번역 즉시 반영)
    if units_cache_key is not None:
        _units_cache_store(cache, units_cache_key, (all_units, classes, n_fig, scopes))
    return _finalize_units(all_units, classes, n_fig, scopes, doc, protector, overrides)


TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-_/.]*[A-Za-z0-9]")
LEAD_DIGIT_RE = re.compile(r"^([10])([A-Z]{1,4}\d[\w.\-]*)$")           # 1Q3, 1QT3 (모델명이 숫자로 시작)
ZERO_O_RE = re.compile(r"^([A-Z]{2,4}?)(O{1,3})(\d{1,4})((?:-[\w.]+)*)$")  # PUBOO2-137, PUBO02-040
BAR_I_RE = re.compile(r"(?<![\w|])\|(?=[A-Z])")  # '|Q3' '|P68' '|SO': 대문자 앞의 '|' 는 I
# 위첨자 ²/³ 를 ’ ' / ` 로 읽은 단위 ('10kgf/cm’', '16kgf/cm/', '5 mm'') → ²
SUP2_RE = re.compile(r"(?<=\d)(\s?(?:[Kk][Gg][Ff]?/[Cc][Mm]|N/mm|mm|cm))[’'‘`/](?=[\s),.;:]|$)")


def fix_ocr_tokens(units: list[Unit], extra_text: str = "") -> int:
    """OCR 이 잘못 읽은 식별자(모델명·문서번호)를 바로잡는다. '철자가 많이 나오는 쪽'이 아니라 식별자의 모양으로 판단한다
    (스캔 쪽에서는 오독된 철자가 더 많이 나올 수 있다) - 정상 철자는 절대 바꾸지 않는다.
      1) 숫자로 시작하는 모델명 '1Q3' → 'IQ3' (같은 문서 어딘가에 'IQ3' 가 이미 있을 때)
      2) 글자 뒤의 'O' 가 0 인 번호 'PUBOO2-137' → 'PUB002-137' (같은 문서에 'PUB002-…' 형태가 있을 때)"""
    cnt: Counter = Counter()
    fam: Counter = Counter()
    alpha: Counter = Counter()  # 모델 계열 머리글자: 'IQT125' → 'IQT', 'IQ3' → 'IQ'
    for text in [u.text for u in units] + ([extra_text] if extra_text else []):
        for t in TOKEN_RE.findall(text):
            if re.search(r"\d", t) and re.search(r"[A-Za-z]", t):
                cnt[t] += 1
                fam[re.split(r"[-.]", t)[0]] += 1  # 'PUB002-041' → 'PUB002'
                m = re.match(r"([A-Z]{2,5})\d", t)
                if m:
                    alpha[m.group(1)] += 1

    def fix(tok: str) -> str:
        m = LEAD_DIGIT_RE.match(tok)
        if m:
            cand = ("I" if m.group(1) == "1" else "O") + m.group(2)
            base = re.sub(r"[A-Z]+$", "", re.split(r"[-.]", cand)[0])  # 'IQ3M' → 'IQ3'
            head = re.match(r"[A-Z]+", cand).group(0)
            if (cnt[cand] >= 1 or fam[re.split(r"[-.]", cand)[0]] >= 1 or (len(base) >= 3 and fam[base] >= 1)
                    or (len(head) >= 2 and alpha[head] >= 2)):  # '1QT100' → 'IQT100' (IQT125, IQT3 … 가 문서에 있음)
                return cand
        m = ZERO_O_RE.match(tok)
        if m:
            head = m.group(1) + "0" * len(m.group(2)) + m.group(3)
            if fam[head] >= 1:  # 'PUB002' 계열이 문서에 있음
                return head + m.group(4)
        return tok

    n = 0
    for u in units:
        if not (u.ocr or u.source in ("native-ocr", "ocr-page", "ocr-figure", "ocr-outline", "ocr-image")):
            continue
        changes = []

        def rep(m):
            new = fix(m.group(0))
            if new != m.group(0):
                changes.append(f"{m.group(0)}→{new}")
            return new

        txt = BAR_I_RE.sub("I", u.text)
        if txt != u.text:
            changes.append("|→I")
        t2 = SUP2_RE.sub(lambda m: m.group(1) + "²", txt)
        if t2 != txt:
            changes.append("위첨자²")
        txt = TOKEN_RE.sub(rep, t2)
        if changes:
            u.text = txt
            u.notes.append("OCR_FIXED(" + ", ".join(changes[:4]) + ")")
            n += len(changes)
    return n


# 밑줄 사이에 띄어쓰기가 낀 파일 이름('contents_Check valve_CSD'). 띄어쓰기 없는 'bk212_steamtrap_manual' 은
# 보호 토큰으로 충분하므로(문장은 번역) 여기서는 보지 않는다
FILE_NAME_LINE_RE = re.compile(r"[A-Za-z0-9]_[A-Za-z0-9][^_\n]* [^_\n]*_[A-Za-z0-9]")
# 띄어쓰기 없이 밑줄 2개 이상으로 이은 이름 한 덩어리 ('100023-A1HLC++++-MDA3353_Cust_Cover')
FILE_NAME_TOKEN_RE = re.compile(r"\S*[A-Za-z0-9]_[A-Za-z0-9]\S*_[A-Za-z0-9]\S*")


def _looks_file_name(text: str) -> bool:
    """줄 대부분이 밑줄로 이은 이름인가. 'Wait until Read_Value_Selected in byte 4 of the read window'
    처럼 문장 속에 밑줄 변수 이름이 든 경우는 아니다(밑줄 수가 낱말 수의 절반 이상이어야 이름으로 본다)."""
    t = text.strip()
    if t.endswith("."):
        return False
    words = t.split()
    unders = t.count("_")
    return unders >= 2 and unders * 2 >= len(words) - 1


BARE_PAGE_OF_RE = re.compile(r"(\d{1,4})\s+(?:of|OF|Of)\s+(\d{1,4})")
PAGE_OF_RE = re.compile(r"(?:Page|Seite|Sheet|Blatt)\s*:?\s*(\d{1,4})\s+(?:of|von)\s+(\d{1,4})", re.I)


# 그림 속 힘·모멘트 기호 라벨만 있는 줄 ('My Mx', '[+] Fz', 'Fres d', 'Fx s'): 'My'가 영어 낱말처럼 보여도 기호
_EN_SHORT = {"no", "to", "of", "in", "on", "at", "by", "up", "is", "or", "if", "as", "it", "be", "do", "an", "off", "yes", "and", "for", "the", "see", "all", "per", "not", "out"}
_SYM_WORDS = {"max", "min", "nom", "typ", "abs", "eff", "tot", "zul", "perm", "ref"}


def _symbol_cell(text: str) -> bool:
    """표 칸의 변수·기호 머리글('αw max.', 'p max', 'Tmax [°C]', 'Kv [m3/h]', 'DN', 'PN', 'n x d'): 번역할 낱말이 없다.
    전부 번역 모드에서 수치표를 번역할 때 'αw max.' → '최대 w' 처럼 기호가 망가지지 않게 원문 (Siemens·Pekos 수치표)"""
    chk = re.sub(r"\[[^\]]*\]|\((?![^)]*[a-z]{4,})[^)]*\)", " ", text)  # 단위 괄호 '[bar]', '(°C)', '(bar)'
    chk = re.sub(r"(?i)\b[a-z]?(?:max|min|nom|typ|abs|eff|tot|zul|perm|ref)\b\.?", " ", chk)  # 'Tmax', 'p max'
    if re.search(r"[a-z]{3,}", chk):
        return False  # 괄호 안이라도 영어 낱말('PHF-14 (low viscosity)', 'p (service pressure) [bar]')이 있으면 번역
    t = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text.strip())
    if len(t) > 24 or not re.search(r"[A-Za-zα-ωΑ-Ω]", t):
        return False
    words = re.findall(r"[A-Za-z]+", t)
    if len(words) > 3:
        return False
    for w in words:
        if w.lower() in _EN_SHORT:
            return False  # 'No.', 'A to B', 'ON': 영어 낱말
        if len(w) <= 2 or w.lower() in _SYM_WORDS or (w.isupper() and len(w) <= 3):
            continue
        if re.fullmatch(r"[A-Z][a-z]?(?:max|min|nom)", w):  # 'Tmax', 'Pmin'
            continue
        return False
    return True


SYMBOL_LABEL_RE = re.compile(r"(?:\[[+\-]\]\s*)?[A-Z](?:[xyz]|res|[0-9])\s?[sd]?(?:\s+[A-Z](?:[xyz]|res|[0-9])\s?[sd]?)*")
# 로마 숫자 칸('II', 'III', 'I / II') · 전원 표기('Vdc', 'VAC'): 번역할 말이 없다 (0041 Mayr 부하 등급표)
ROMAN_OR_SUPPLY_RE = re.compile(r"(?:[IVX]{1,5}(?:\s*[,/]\s*[IVX]{1,5})*|(?i:v\s?[ad]c|[ad]c|vdc|vac))")
# 단위만 있는 칸('bar', '[mm]', '[°C]', 'l/min', 'mm²/s', '[% of Sr]'): 번역하면 'bar' → '바' 처럼 망가진다
# (0041 SKF 분배기 기술자료 표의 단위 열)
_UNIT_WORD = (r"(?:m?bar|[kM]?Pa|psi[ag]?|[µu]?m|mm|cm|km|kg|g|t|[kM]?N|[kN]?Nm|[kM]?W|kVA|[mk]?V|[mµu]?A|[kM]?Hz|rpm|"
              r"min|s|h|°\s?[CF]|K|%(?:\s+of\s+Sr)?|[lL]|ml|dB(?:\(?A\)?)?|[mc]?m[²³23]|inch(?:es)?|in|ft|lbs?|cSt|Ω|ohm|"
              r"IP|pcs?)")
UNIT_ONLY_RE = re.compile(r"[\[(]?\s*%s(?:\s*[/·]\s*%s)*\s*[\])]?" % (_UNIT_WORD, _UNIT_WORD))

# 관용 나사 규격 ('1/4"NPT', '3/4 -14 NPT', 'Rc 1/2', 'G(PF) 1/2'): 'NPT' 가 영어 낱말로 보여 번역에 보내져
# 치수표 칸이 '1/4" 자가…' 처럼 바뀌던 문제 (0009 Start-up burner FLOWBUS 액추에이터 치수표 p.109)
# 바닥글의 회사 누리집 주소만 있는 문구('bmh.fi', 'www.skf.com', 'sensing.honeywell.com')는 원문
# (주소는 소문자로 쓴다: 'Doc.No'·'Rev.No' 같은 머리글은 해당 없음. www/http 가 없으면 소문자만)
DOMAIN_ONLY_RE = re.compile(r"(?:(?i:https?://|www\.)[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*|[a-z0-9-]+(?:\.[a-z0-9-]+)*)"
                            r"\.(?:com|net|org|fi|de|fr|se|dk|nl|ch|uk|eu|cn|jp|kr|co\.kr|co\.uk|com\.cn|info|biz)(?:/\S*)?")
_THREAD_CODE_RE = re.compile(r"(?<![A-Za-z])(?:NPTF?|NPSM?|NPSC|BSPP|BSPT|BSP|PT|PF|PS|Rc|Rp|UNC|UNF|UNEF)(?![A-Za-z])")


def _is_thread_spec(t: str) -> bool:
    t = t.strip()
    if not t or len(t) > 40 or not _THREAD_CODE_RE.search(t):
        return False
    rest = _THREAD_CODE_RE.sub(" ", t)
    rest = re.sub(r"[\d¼½¾⅛⅜⅝⅞]+(?:[.,]\d+)?(?:/\d+)?", " ", rest)
    rest = re.sub(r"[\s\"″'\-–×x()/,]+", " ", rest)
    rest = re.sub(r"(?<![A-Za-z])[GRMF](?![A-Za-z])", " ", rest)
    return not rest.strip()



_FORMULA_TERM_RE = re.compile(r"^[A-Za-z][A-Za-z ()/.%-]{0,40}\([A-Za-z/%°]{1,6}\)\s*[+×÷*]\s*\d[\d.,]*$")


def _is_formula(text: str) -> bool:
    """계산식 줄('TKN ≥ 9550 × P × fB × ft', 'Q = 0.5 × A'): 연산 기호가 있고 낱말이 모두 3글자 이하 변수 이름.
    번역하면 변수 이름이 바뀌거나 글자가 깨진다 (0041 Mayr 341쪽) → 원문 유지"""
    t = text.strip()
    if _FORMULA_TERM_RE.match(t) and len(re.findall(r"[A-Za-z]{2,}", t)) <= 4:
        return True  # 분수 계산식의 분자 'Air Supply (Kpa) + 101.3' (0009 FLOWBUS 공기 소비량 식): 식의 칸이 좁다
    if not re.search(r"[≥≤×÷=·±√∑]", t) or len(t) > 80:
        return False
    words = re.findall(r"[A-Za-z]{2,}", t)
    return all(len(w) <= 3 for w in words) and bool(re.search(r"\d|[A-Za-z]", t))


# 도면의 세로 치수 'Max. 190 (7.48)' (mm 와 괄호 안 inch): 좁은 치수선 사이라 '최대' 를 붙이면 넘친다 (0009 501쪽)
_ROT_DIM_RE = re.compile(r"(?i)(?:max|min)\.?\s*\d[\d.,]*\s*(?:\(\s*\d[\d.,]*\s*\))?")


def classify_unit(u: Unit, protector: Protector, overrides: dict[str, str]):
    m = LEADER_RE.match(u.text)
    if m and u.kind == "text":
        # 점선(과 쪽번호)은 번역에서 빼고 렌더링 때 다시 채움
        u.text, u.leader, u.leader_num = m.group(1).strip(), True, (m.group(2) or "")
        u.align = "left"
        tail = re.search(r"([.·…\-–_])\s*\1?\s*\1?\s*\1\s*\d{0,4}\s*$", m.group(0))
        u.leader_ch = tail.group(1) if tail and tail.group(1) in "-–_" else "."
    if u.text in overrides:
        u.ko, u.status = overrides[u.text], "OVERRIDE"
        return
    m = PAGE_OF_RE.fullmatch(u.text.strip())
    if m and not u.scope_keep:
        # 쪽 번호 'Page 17 of 19': 번역하면 '19 페이지 중 17 페이지'로 길어져 두 줄로 넘어간다 → 짧게 고정
        u.ko, u.status = f"{m.group(1)}/{m.group(2)} 페이지", "TRANSLATED"
        return
    m = BARE_PAGE_OF_RE.fullmatch(u.text.strip())
    if m and not u.scope_keep:
        # 머리말 쪽 칸의 '10 OF 60' (위 칸에 'PAGE'): 쪽마다 따로 번역되면 '10 / 60' · '60 중 12' 로 섞인다 → 고정
        u.ko, u.status = f"{m.group(1)}/{m.group(2)}", "TRANSLATED"
        return
    # 목차 항목(점선+쪽번호)은 밑줄로 이은 문서 제목이라도 낱말 부분은 번역 (사용자 요청: 목차는 모두 번역)
    ptxt, tokens = protector.protect(u.text, tokenize_numbers=len(u.text) <= 80, split_underscore=bool(u.leader))
    u.ptxt, u.tokens = ptxt, tokens
    if (not u.scope_keep and not u.leader and ((FILE_NAME_LINE_RE.search(u.text) and not re.search(r"[.!?:]\s+[A-Za-z]", u.text)
                               and _looks_file_name(u.text)) or FILE_NAME_TOKEN_RE.fullmatch(u.text.strip()))):
        # 밑줄로 이어 쓴 파일/문서 이름('Table of contents_Check valve_CSD_Chemvalve_14628'):
        # 일부만 번역하면 '목차 contents_Check valve…' 처럼 깨지고 원래 이름으로 찾을 수도 없다 → 줄 전체 원문 유지
        u.scope_keep = "파일/문서 이름(밑줄 연결) → 원문 유지"
    if not u.scope_keep and u.size and u.size < 3.0 and not u.ocr:
        # 그림 속 아주 작은 글자(명판·키 라벨, 0.9~2pt): 번역하면 최소 글자 크기 때문에 원본보다 커져 그림을 덮는다
        u.scope_keep = f"그림 속 아주 작은 글자({u.size:.1f}pt) → 원문 유지"
    if u.scope_keep:
        u.status = "SCOPE_KEEP"
    elif (u.symbol or not needs_translation(ptxt) or SYMBOL_LABEL_RE.fullmatch(u.text.strip())
          or ROMAN_OR_SUPPLY_RE.fullmatch(u.text.strip()) or UNIT_ONLY_RE.fullmatch(u.text.strip())
          or _is_thread_spec(u.text) or DOMAIN_ONLY_RE.fullmatch(u.text.strip())
          or _is_formula(u.text) or ((u.tkey or u.cell is not None) and _symbol_cell(u.text))
          or (u.rotated and _ROT_DIM_RE.fullmatch(u.text.strip()))):
        u.status = "KEEP"
    elif u.rotated and not (abs(u.dirn[0]) < 0.01 and abs(abs(u.dirn[1]) - 1.0) < 0.01):
        u.status = "ROTATED_SKIPPED"  # 90° 가 아닌 비스듬한 글자: 원본 그대로
        u.notes.append("비스듬한 회전 텍스트: 번역하지 않음(수동 처리 필요)")
    else:
        u.status = "PENDING"


def describe_classes(classes: dict[int, str]) -> str:
    c = Counter(classes.values())
    return ", ".join(f"{PAGE_CLASS_KO.get(k, k)} {v}p" for k, v in c.most_common())


def remap_toc(toc: list, pages: list[int]) -> list:
    """북마크 [[수준, 제목, 원본 쪽번호(1부터)], …] 를 '지정 페이지만 남긴 문서'의 쪽번호로 바꾼다.
    남기지 않은 쪽의 북마크는 버리고, 수준이 갑자기 깊어지지 않게(set_toc 조건) 정리한다."""
    pos = {p: i + 1 for i, p in enumerate(pages)}
    out = []
    prev = 0
    for lvl, title, pg in toc:
        if (pg - 1) not in pos:
            continue
        lvl = 1 if not out else min(max(1, lvl), prev + 1)
        out.append([lvl, title, pos[pg - 1]])
        prev = lvl
    return out


def select_pages_safe(doc, pages: list[int]):
    """지정 페이지만 남긴다. 구조(태그/StructTree)가 비정상인 PDF에서 select()가 실패하면
    새 문서에 페이지를 복사하는 방식으로 대체한다."""
    try:
        doc.select(pages)
        return doc
    except Exception as e:  # noqa: BLE001
        print(f"  (페이지 선택 대체 방식 사용: {type(e).__name__})", file=sys.stderr)
    new = fitz.open()
    for p in pages:
        new.insert_pdf(doc, from_page=p, to_page=p, links=True, annots=True)
    return new


def save_pdf_safe(doc, dst: Path):
    """저장 최적화(garbage/deflate)가 비정상 PDF에서 실패하면 단계적으로 옵션을 낮춰 저장."""
    attempts = [dict(garbage=3, deflate=True), dict(garbage=1, deflate=True), dict()]
    last = None
    for kw in attempts:
        try:
            doc.save(str(dst), **kw)
            return
        except Exception as e:  # noqa: BLE001
            last = e
            print(f"  (저장 옵션 {kw or '기본'} 실패 → 재시도: {type(e).__name__})", file=sys.stderr)
    # 마지막 수단: 새 문서로 페이지 복사 후 저장
    new = fitz.open()
    new.insert_pdf(doc)
    try:
        new.save(str(dst), garbage=3, deflate=True)
    except Exception:  # noqa: BLE001
        raise RuntimeError(f"PDF 저장 실패: {last}")
    finally:
        new.close()
