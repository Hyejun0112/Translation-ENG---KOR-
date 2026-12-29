# -*- coding: utf-8 -*-
"""
table_engine.py - 표 인식 / 셀 단위 번역 단위 구성
=================================================
- find_table_cells : 괘선 표(2x2 이상)의 셀 경계 (PyMuPDF find_tables)
- cell_merge       : 셀 안의 여러 줄을 한 번역 단위로 묶기
- column_merge     : 괘선 없는 표에서 같은 열의 이어지는 줄 묶기
- mark_keep_columns: 머리글이 Tag/Model/Parameter/Code/Value/Unit 등인 열은 원문 유지
"""
from __future__ import annotations

import re

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24.3
except ImportError:  # pragma: no cover
    import fitz  # type: ignore

from engines.glossary_engine import BULLET_RE
from engines.lang_engine import language_switch

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # 타입 표시 전용 (순환 import 방지)
    from engines.pdf_engine import Unit

def is_tabular(lines: list[dict]) -> bool:
    """같은 행(세로 겹침)에 가로로 떨어진 줄이 있으면 표/다단 블록으로 판단."""
    for i in range(len(lines)):
        a = lines[i]["bbox"]
        ha = a[3] - a[1]
        for j in range(i + 1, len(lines)):
            b = lines[j]["bbox"]
            ov = min(a[3], b[3]) - max(a[1], b[1])
            if ov < 0.5 * min(ha, b[3] - b[1]):
                continue
            gap = max(a[0], b[0]) - min(a[2], b[2])
            size = lines[i]["spans"][0]["size"]
            if gap > max(6.0, 0.8 * max(size, 1.0)):
                return True
    return False


def _hrule_between(lb, sb, hedges) -> bool:
    lo, hi = min(lb[3], sb[1]) - 1.0, max(lb[3], sb[1]) + 1.0
    x0, x1 = min(lb[0], sb[0]), max(lb[2], sb[2])
    return any(lo <= y <= hi and xa < x1 and xb > x0 for y, xa, xb in hedges or [])


# ----------------------------------------------------------------------------
# 줄 이어 붙이기 규칙 (본문 문단 / 괘선 없는 표 / 표 셀 공통)
# ----------------------------------------------------------------------------
class _TerminalRe:
    """줄 끝이 문장 끝 부호인가 (re 객체처럼 .search 로 쓴다).
    줄 끝의 약어('… use galvanised steel pipe i.a.w.' / 'DIN 2440, …', 'e.g.', 'approx.')는 문장 끝이 아니다."""
    _re = re.compile(r"[.:;!?]['\")\]]?\s*$")
    _abbr = re.compile(r"(?:(?<![A-Za-z])(?:[A-Za-z]\.){2,}|\b(?:acc|approx|incl|resp|cf|vs|ca|corr|min|max)\.)\s*$")

    def search(self, s):
        m = self._re.search(s)
        if m and self._abbr.search(s) and not re.search(r"\b(?:[A-Z]\.){2,}\s*$", s):
            return None  # (대문자 약어 'U.S.A.' 는 문장 끝일 수 있어 그대로)
        return m


TERMINAL_RE = _TerminalRe()
CONT_WORDS = {"of", "and", "or", "to", "in", "on", "for", "with", "by", "from", "at", "as", "the", "than",
              "that", "which", "nor", "but", "under", "over", "into", "per"}


def _starts_like_continuation(text: str) -> bool:
    """앞 줄에서 이어지는 문장처럼 시작하는가 (소문자 시작, 또는 대문자 전용 문장의 OR/AND/OF …)"""
    m = re.match(r"[\"'“‘(\[]*([A-Za-z][A-Za-z'\-]*)", text)
    if not m:
        return False
    w = m.group(1)
    if w[0].islower() or (len(w) > 1 and w.isupper() and w.lower() in CONT_WORDS):
        return True
    # 화학식·첨자 기호(P₂O₅, SiO₂, NH₃, O₂, CO₂): 문장 중간에서도 대문자로 시작한다
    # (Tag 'PS1' 처럼 숫자가 붙은 대문자 낱말과 헷갈리지 않게: 아래 첨자 숫자가 있거나 흔한 화학식만)
    return bool(re.match(r"[\"'“‘(\[]*(?:(?:[A-Z][a-z]?[₀-₉]*)*[₀-₉](?:[A-Z][a-z]?[₀-₉]*)*"
                         r"|CO2|SO2|SO3|NOx|NO2|NH3|H2O|H2S|O2|N2|HCl|CaO|MgO|SiO2|Fe2O3|Al2O3|Na2O|K2O|P2O5|PO4|pH)\b",
                         text))


TOC_LINE_RE = re.compile(r"(?:(?:[.·…]\s*){4,}|(?:[\-–_]\s*){5,})(?:(?:pag|page|pg|p|s|seite)\.?\s*)?\d{0,4}\s*$|(?:[.·…]\s*){4,}(?:pag|page|pg|seite)\.?\s*$", re.I)


def same_row(a: dict, b: dict) -> bool:
    return abs(a["_oy"] - b["_oy"]) < 0.35 * max(a["_size"], b["_size"], 1.0)


# 대문자 명령형 동사로 시작하는 줄 = 새 지시문 ('Increase phosphate dosing' / 'Investigate condensate …').
# 문장 중간에 줄이 바뀌어 대문자 동사로 시작하는 일은 드물다 (중간의 대문자 낱말은 보통 고유명사·약어)
IMPERATIVE_START_RE = re.compile(
    r"^(?:Check|Verify|Ensure|Make|Open|Close|Start|Stop|Increase|Decrease|Reduce|Investigate|Adjust|Keep|Inspect|"
    r"Clean|Replace|Repair|Remove|Install|Set|Use|Do|Never|Always|Monitor|Measure|Record|Report|Contact|Refer|"
    r"Wait|Turn|Switch|Press|Select|Lower|Raise|Drain|Fill|Flush|Isolate|Confirm|Test|Restart|Reset|Tighten|"
    r"Loosen|Lubricate|Calibrate|Follow|Avoid|Apply|Operate|Run|Shut|Vent|Purge|Disconnect|Connect|Release|"
    r"Lock|Unlock|Warm|Cool|Heat|Limit|Maintain|Observe|Take|Put|Place|Move|Push|Pull|Rotate|Insert|Retighten|"
    r"Determine|Compare|Correct|Analy[sz]e|Sample|Collect|Notify|Inform)\s")
CONNECTOR_END_RE = re.compile(r"(?:\b(?:and|or|of|the|a|an|to|with|for|in|on|by|from|at|as|into|is|are|be|"
                              r"that|which|then|if|when|not|nor|than|see)|[,;:(/&+=\-–—])\s*$", re.I)


LEGEND_ENTRY_RE = re.compile(r"^\s*[A-Za-zØø∅ΔΦφ][A-Za-z0-9₀-₉]{0,3}\s*=\s*\S")
LABEL_NUM_RE = re.compile(r"^\s*(?:Fig(?:ure)?|Tab(?:le)?|Abb|Bild|Pos|Item)\.?\s*\d+[a-z]?\b", re.I)


WORD_CONNECTOR_END_RE = re.compile(r"\b(?:and|or|of|the|a|an|to|with|for|in|on|by|from|at|as|into|than|per|via|too|about|approx\.?|approximately|every|within|between|least|after|before|during)\s*$", re.I)
# 표 칸 안의 값 줄('-50 up to 130°C', '15-25', '≥ 10 bar'): 줄마다 다른 행의 값
VALUE_LINE_RE = re.compile(r"^\s*[-+–−±≤≥<>~]?\s*\d[\d.,]*\s*(?:[^\s\d][^\d]{0,12})?(?:\s*(?:up\s+to|to|bis|-|–|~)\s*[-+–−]?\d[\d.,]*\s*\S{0,6})?\s*$", re.I)


_ROW_CODE_RE = re.compile(r"(?=[A-Z0-9./_-]*\d)(?=[A-Z0-9./_-]*[A-Z])[A-Z0-9][A-Z0-9./_-]{3,}")


def _parallel_rows(a: dict, b: dict, size: float) -> bool:
    """옆 열이 있는 표의 행이 줄마다 같은 모양으로 되풀이: 한 문단으로 묶지 않는다.
    ('A5S0DD3' / 'A5S0DD4', '(1x speed / 1x direction,' / '(2x speed, phase shifted, …)',
     'signal range 0 Hz…25 kHz)' / 'signal range 0 Hz…12 kHz)' 가 묶여 번역문이 칸을 넘어 겹쳤다
     - STG 0008-0010 2415쪽 Baumer 속도 센서 주문 코드)"""
    if not (a.get("_rowmate") or b.get("_rowmate")):
        return False
    fa, fb = a["_text"].strip(), b["_text"].strip()
    if not fa or not fb or WORD_CONNECTOR_END_RE.search(fa):
        return False
    wa, wb = fa.split(), fb.split()
    if (len(wb) >= 3 and fa.endswith(")") and fb.endswith(")") and re.search(r"[A-Za-z]{3,}", wb[0])
            and " ".join(wb[:2]).lower() in fa.lower() and abs(a["bbox"][2] - b["bbox"][2]) <= 0.6 * size):
        return True  # 오른쪽 끝이 같고 같은 말('signal range …)')이 되풀이: 긴 행 아래 다음 행의 오른쪽 칸
    if abs(a["bbox"][0] - b["bbox"][0]) > 0.6 * size:
        return False
    if fa[0] == "(" and fb[0] == "(":
        return True
    if (LEGEND_ENTRY_RE.match(fa) and not LEGEND_ENTRY_RE.match(fb) and not re.search(r"[,;]\s*$", fa)
            and not re.match(r"[a-z]", fa.split("=", 1)[1].strip()[:1] or "x")):
        return True  # 코드 범례 행('e = 5818 : 5/8“-18' | '(inch)') 다음의 설명 줄('other threads … on request')은 다른 행 (2426쪽)
    if _ROW_CODE_RE.fullmatch(wa[0]) and _ROW_CODE_RE.fullmatch(wb[0]):
        return True
    return len(wa) >= 3 and len(wb) >= 3 and [w.lower() for w in wa[:2]] == [w.lower() for w in wb[:2]] \
        and re.search(r"[A-Za-z]{3,}", wa[0]) is not None and fa.endswith(")") and fb.endswith(")")


def spec_value_row(t: str) -> bool:
    """사양값 줄('max. 250 V AC/DC / 1 A / 30 W / 60 VA'): 'max.'·'min.' 이나 숫자로 시작, 숫자 3개 이상,
    단위·약어 말고 낱말은 (대문자로 시작하는) 하나까지 (OCR 이 아래첨자 'AC/DC' 를 'Vacipo' 로 읽기도 한다)"""
    t = t.strip()
    if not re.match(r"(?i)(?:max|min|typ|approx|ca)\.?\s|\d", t) or re.search(r"[^\W\d_A-Za-zµΩ]", t):
        return False  # (키릴 문자 등 다른 글자가 있으면 문장 - STG 2062쪽 러시아어 각주)
    # 숫자가 든 낱말(빈칸·'/' 로 나뉜)이 3개 이상: 'IEC' / '60034-2-1.' 같은 규격 번호 하나는 해당 없음 (1495쪽)
    if sum(1 for w in re.split(r"[\s/,;]+", t) if re.search(r"\d", w)) < 3:
        return False
    ws = [w for w in re.findall(r"[A-Za-z]{3,}", t) if w.lower() not in ("max", "min", "typ", "approx", "abs", "nom")]
    return len(ws) <= 1 and not any(w.islower() for w in ws)


def continues(a: dict, b: dict, hedges=None, imperative: bool = True) -> bool:
    """b(아래 줄)가 a(윗줄)에서 이어지는 같은 문단/같은 칸의 글인가.
    아래 중 하나라도 해당하면 '새 항목'으로 본다 (잘못 합쳐지면 번역이 섞이고 자리가 틀어진다):
      - b가 글머리표/번호로 시작
      - 글자 크기가 다름, 한쪽만 밑줄(밑줄 제목)
      - 줄 간격이 그 문단의 줄 간격보다 넓음 (문단 사이 간격)
      - 사이에 가로 괘선이 있음 (표의 행 경계)
      - b의 첫 단어가 a의 줄 끝 빈자리에 들어갈 수 있었음 (= a에서 줄을 일부러 바꾼 것: 목록/표의 행)
    단, a의 문장이 끝나지 않았고 b가 소문자로 시작하면(이어지는 문장) 줄 간격이 조금 넓거나
    빈자리가 조금 남았어도 이어진 것으로 본다."""
    size = max(a["_size"], 1.0)
    if language_switch(a["_text"], b["_text"]):
        # 병기 문서: 핀란드어 줄 다음 영어 줄('Karan tiivisteet/…' / 'Gland packing/…')은 다른 문구
        # (한 문구로 묶이면 외국어 줄까지 번역된다)
        return False
    if (spec_value_row(a["_text"]) != spec_value_row(b["_text"]) and not WORD_CONNECTOR_END_RE.search(a["_text"])
            and not re.search(r"[,(/-]\s*$", a["_text"])):
        # 설명 줄('changeover contact')과 사양값 줄('max. 250 V AC/DC/1 A/30 W/60 VA')은 따로: 한 문구로 묶이면
        # 사양값까지 번역 대상이 되어 OCR 오독('Vacipo', '380W')이 찍혔다 (STG 0008-0010 4915쪽 릴레이 접점 사양)
        return False
    part_ref = (bool(re.match(r"\s*\(\d{1,3}(?:\.\d{1,2})?\)\s+[a-z]", b["_text"])) and not TERMINAL_RE.search(a["_text"])
                and not re.search(r"[:;]\s*$", a["_text"]) and bool(re.search(r"[a-z]{2,}\s*$", a["_text"]))
                and not b.get("_marker"))  # ('… bottom (20) and top' / '(21) pinion o-rings' - 0028 9쪽)  # '… together with nut' / '(04) and washer (03).' 의 부품 번호는 목록 번호가 아니다
    # 연결어로 끝난 미완 문장 다음 줄이 '2.5 mm (0.1 in.) …', 'L/S cable.' 처럼 번호·기호처럼 보이는 낱말로 시작:
    # 목록 번호가 아니라 이어지는 문장 ('The gap is set at approximately' / '2.5 mm …')
    conn_cont = (bool(WORD_CONNECTOR_END_RE.search(a["_text"])) and not TERMINAL_RE.search(a["_text"])
                 and bool(re.match(r"\d+(?:[.,]\d+)?\s*(?:mm|cm|m|in|ft|°|bar|psi|kg|g|%|nm|kw|w|v|a|hz|rpm|l|ml|s|min|h)\b"
                                   r"|[A-Z]{1,3}/[A-Z]{1,3}\b", b["_text"].strip(), re.I)))
    # 'See section' / '5.1.2 and 5.3.1.3 too.': 참조어(section, chapter, Fig. …)로 끝난 줄 다음의 번호는 목록 번호가 아니라
    # 참조 번호 (STG 0008-0009 고장 조치표)
    ref_cont = (
        bool(re.search(r"(?i)\b(?:see|refer\s+to|acc(?:ording)?\.?\s+to|in|of)?\s*(?:sections?|chapters?|clauses?|paragraphs?|"
                       r"items?|pages?|figures?|figs?\.|tables?|tab\.|pos\.|points?)\s*$", a["_text"]))
        and not TERMINAL_RE.search(a["_text"]) and len(re.findall(r"[A-Za-z]{2,}", a["_text"])) >= 3  # ('Section' 머리글 한 낱말은 제외)
        and bool(re.match(r"\d+(?:\.\d+)*\.?\s", b["_text"].strip() + " ")))
    conn_cont = conn_cont or ref_cont
    if (b.get("_marker") or BULLET_RE.match(b["_text"])) and not part_ref and not conn_cont:
        return False
    if (re.search(r"(?<![A-Za-z])(?:[a-z]\.){2,}\s*$|\b(?:acc\.\s*to|approx\.|incl\.|cf\.|ca\.)\s*$", a["_text"])
            and len(re.findall(r"[A-Za-z]{2,}", a["_text"])) >= 5  # (주소 줄 'Bickel & Wolf s.r.o.' / 'Na Okraji 335/42' 은 따로)
            and abs(a["_size"] - b["_size"]) <= 0.6 and abs(b["bbox"][0] - a["bbox"][0]) <= 2 * size
            and -0.3 * size <= b["bbox"][1] - a["bbox"][3] <= 0.8 * size):
        return True  # 줄 끝이 문장 중간 약어('… galvanised steel pipe i.a.w.' / 'DIN 2440, …', 'e.g.'): 이어지는 문장
    if (re.match(r"[A-Z][A-Za-z.'’ /-]{1,30}?\s*:\s*[\w./-]*\d", b["_text"].strip()) and ":" not in a["_text"]
            and len(re.findall(r"[A-Za-z]{2,}", a["_text"])) <= 8 and not re.search(r"[,;]\s*$", a["_text"])
            and not WORD_CONNECTOR_END_RE.search(a["_text"])):
        return False  # 제목 줄 아래의 '항목 이름 : 값' 줄('TW Biomass Cogeneration Plant' / 'Contractor Job No : 220202')
    if a["_text"].strip() == b["_text"].strip() and len(a["_text"].strip()) > 3 and (a.get("_rowmate") or b.get("_rowmate")):
        return False  # 표의 같은 값이 행마다 ('switched off (…)' ×3): 한 문장이 아니다
    if (re.fullmatch(r"[A-Z]{1,4}[-\d][\w.]*(?:-[\w.]+){2,}", b["_text"].strip())
            and not WORD_CONNECTOR_END_RE.search(a["_text"]) and not re.search(r"[-:]\s*$", a["_text"])):
        return False  # 문서 번호만 있는 줄('VP-220202-16-101-0007-0007')은 윗줄 제목에 붙지 않는다 (다음 항목의 번호)
    if (re.search(r"\b[A-Z]{1,4}-[\w.]*(?:-[\w.]+){2,}\s*$", a["_text"]) and re.match(r"[A-Z]", b["_text"].strip())
            and not WORD_CONNECTOR_END_RE.search(a["_text"])):
        return False  # 문서 번호로 끝난 줄 다음의 대문자 줄은 다음 문서 ('… Metal bellows VP-…-0005' / 'Operation & …')
    # 같은 낱말로 시작하는 짧은 줄이 이어지거나('ammeters ≤ 60 A' / 'ammeters 100 A'), 윗줄 끝 낱말로 아랫줄이 시작하면
    # ('voltmeters and ammeters' / 'ammeters ≤ 60 A') 나란한 목록 항목이다 - 한 문구로 묶여 'voltmeters and ammeters ammeters
    # ammeters 100 A' 가 되고 5pt 로 줄었다 (STG 0008-0010 9659쪽 WEIGEL 계기 단자, 글자깨짐→OCR 쪽)
    wa_, wb_ = re.findall(r"[A-Za-z]{2,}", a["_text"]), re.findall(r"[A-Za-z]{2,}", b["_text"])
    if (wa_ and wb_ and len(wb_[0]) >= 4 and len(wa_) <= 4 and len(wb_) <= 4 and not TERMINAL_RE.search(a["_text"])
            and not WORD_CONNECTOR_END_RE.search(a["_text"]) and (
            wb_[0].lower() == wa_[0].lower() or (wb_[0].lower() == wa_[-1].lower() and re.search(r"[A-Za-z]\s*$", a["_text"])))):
        return False
    lab = re.compile(r"[A-Z][a-z]+(?: [a-z]+)?:\s+\S")
    if lab.match(b["_text"].strip()) and lab.match(a["_text"].strip()):
        return False  # 'Green: spark detector is …' / 'Yellow: spark detector has …' 처럼 항목 이름이 줄마다
    m_code = re.match(r"[A-Z0-9][A-Z0-9+\-]{3,}", b["_text"].strip())
    if re.search(r"[A-Za-z0-9]-\s*$", a["_text"]) and m_code and re.search(r"\d", m_code.group()) \
            and abs(a["_size"] - b["_size"]) <= 0.6 and -0.3 * size <= b["bbox"][1] - a["bbox"][3] <= 0.8 * size:
        # 줄 끝에서 나뉜 문서·부품 번호('… document 100023-' / 'A1HHE++++-MDC3751'): 번호엔 숫자가 있고 바로 아래 줄.
        # (숫자 없는 대문자 낱말 'NOTE!' 를 번호로 보아 'protect against me-' 가 두 줄 아래 다음 상자의 'NOTE!' 와 묶이고,
        #  가운데 'chanical damage.' 는 따로 번역돼 겹쳤다 - STG 0008-0010 원본 806쪽 CJC NOTE! 상자)
        return True
    if re.match(r"\*{1,3}\d{0,2}\)?\s*\S", b["_text"].strip()) and re.match(r"\*{1,3}", a["_text"].strip()):
        return False  # 별표 각주가 줄마다 ('* Suggested … after 2 years service' / '** Suggested … after 5 years')
    if re.fullmatch(r"\(?\d{1,3}\)?", a["_text"].strip()) and re.match(r"[A-Z]", b["_text"].strip()):
        return False  # 그림·표의 위치 번호('15') 아래의 이름('Blind flange above DN 32')은 번호와 따로
    if LABEL_NUM_RE.match(b["_text"]) and LABEL_NUM_RE.match(a["_text"]):
        return False  # 그림·표 목록의 번호 칸('Fig. 1' / 'Fig. 2'): 줄마다 새 항목
    if LEGEND_ENTRY_RE.match(b["_text"]) and not WORD_CONNECTOR_END_RE.search(a["_text"]):
        return False  # 범례 항목('U = min. 200 mm', 'Ø D = …'): 줄마다 새 항목 (윗줄이 '… valid for a' 처럼 미완이면 제외)
    if (VALUE_LINE_RE.match(a["_text"]) and VALUE_LINE_RE.match(b["_text"])
            and not re.search(r"[,;/+&\-–]\s*$", a["_text"])):  # '960 rpm,' / '760 rpm' 은 한 목록
        return False  # 값만 있는 줄이 이어짐('-50 up to 130°C' / '-30 up to 120°C'): 표의 다른 행
    aw = re.findall(r"[A-Za-z]{2,}", a["_text"])
    bw = re.findall(r"[A-Za-z]{2,}", b["_text"])
    if (1 <= len(aw) <= 6 and all(w.isupper() for w in aw) and len(bw) >= 3
            and sum(1 for w in bw if w.islower()) >= 2 and not WORD_CONNECTOR_END_RE.search(a["_text"])):
        return False  # 대문자 제목('6) MAINTENANCE INSTRUCTION') 다음의 보통 문장은 새 문단
    if (re.search(r":\s*$", a["_text"]) and a.get("_rowmate") and 1 <= len(aw) <= 4
            and not re.match(r"[a-z]", b["_text"].strip())):
        # 같은 줄 오른쪽에 값이 있는 항목 이름('KKS:' | 'FCV-8266A, …', 'Note:' | '- If the negative …'): 아래 줄은
        # 이 이름의 둘째 줄이 아니라 다음 항목('Manufacturer' | 'Siemens …') 또는 오른쪽 글의 둘째 줄이다.
        # 묶이면 이름 칸 상자가 오른쪽 값 자리까지 덮어, 값 번역문이 남은 틈에 4pt 로 찍혔다 (STG 0008-0009 2.3.2 KKS)
        return False
    if ((a.get("_rowcode") and 1 <= len(aw) <= 5 and re.match(r"[A-Z]", b["_text"].strip()))
            or (b.get("_rowcode") and 1 <= len(bw) <= 5 and not WORD_CONNECTOR_END_RE.search(a["_text"]))) \
            and not re.search(r"[,;]\s*$", a["_text"]):
        # 문서 목록 표: 줄마다 '항목 이름 | 문서 번호' ('Valve list | VP-…0031' / 'Equipment List | VP-…0007' /
        # 'Operation & Maintenance Manual …'). 이름끼리 또는 아랫줄 문장과 한 문구로 묶이면 번호 열이 흐트러졌다 (0357 55쪽)
        return False
    if (re.search(r":\s*$", a["_text"]) and re.search(r":\s*$", b["_text"])
            and len(re.findall(r"[A-Za-z]{2,}", b["_text"])) <= 5 and len(re.findall(r"[A-Za-z]{2,}", a["_text"])) <= 6):
        return False  # 양식 항목 이름이 줄마다 ('SMF manufacturing number:' / 'Equipment:'): 각각 다른 항목
    if (re.search(r"[A-Za-z)]\s+\d{1,3}(?:\s*[,–-]\s*\d{1,3})*\s*$", a["_text"]) and 1 <= len(aw) <= 5
            and not WORD_CONNECTOR_END_RE.search(re.sub(r"[\d,\s–-]+$", "", a["_text"]))
            and re.match(r"[A-Z][a-z]{2,}", b["_text"].strip()) and len(bw) <= 6 and not TERMINAL_RE.search(b["_text"])):
        return False  # 색인(Index) 항목: 쪽 번호로 끝난 줄 다음의 대문자 낱말은 다음 항목 ('Grease quality 44' / 'Intervals 43' - KSB 0045)
    if TOC_LINE_RE.search(a["_text"]) or TOC_LINE_RE.search(b["_text"]):
        # 목차 줄('Title . . . . 11')은 한 줄이 한 항목. 단 두 줄로 나뉜 목차 항목
        # ('iTHERM ModuLine - thermometer for general' / 'applications . . . . 3')은 한 항목
        if not (not TOC_LINE_RE.search(a["_text"]) and TOC_LINE_RE.search(b["_text"])
                and re.match(r"[a-z]", b["_text"].lstrip()) and not TERMINAL_RE.search(a["_text"])
                and abs(b["bbox"][0] - a["bbox"][0]) <= 0.6 * max(a["_size"], 1.0) and abs(a["_size"] - b["_size"]) <= 0.6):
            return False
        return True
    if abs(a["_size"] - b["_size"]) > 0.6:
        return False
    if _parallel_rows(a, b, size):
        return False
    sa, sb = _line_style(a), _line_style(b)
    if sa and sb and sa[0] != sb[0] and sa[1] != sb[1]:
        # 글자색과 기울임이 함께 바뀐 줄 = 다른 문구 (병기 표지 제목: 회색 'Sarja Ecostar 77' / 파란 기울임 'BALL VALVE')
        return False
    if a["_size"] >= 14 and _line_bold(a) != _line_bold(b):
        return False  # 큰 제목 두 줄의 굵기가 다름 ('Technical Information' / 'iTHERM TM131'): 제목 + 제품명
    if (_line_bold(a) is True and _line_bold(b) is False and len(re.findall(r"[A-Za-z]{2,}", a["_text"])) <= 8
            and (a["bbox"][2] - a["bbox"][0]) < 0.8 * max(a.get("_limit", a["bbox"][2]) - a.get("_left", a["bbox"][0]), 1.0)):
        return False  # 짧은 굵은 소제목 다음의 보통 글씨 본문 ('Degree of protection' / 'max. IP68, type 4X, …')
    if (_line_bold(a) is True and _line_bold(b) is False and len(b["_text"].strip()) <= 12
            and not re.search(r"[a-z]{2,}", b["_text"]) and re.search(r"[A-Za-z]{2,}", a["_text"])
            and not WORD_CONNECTOR_END_RE.search(a["_text"])):
        return False  # 굵은 열 머리글 아래의 값·코드 칸 ('CODE' / '77', 'KOODI' / '77' - 0043 AVS 주문 정보 9쪽)
    if (a.get("_ul", 0.0) >= 0.85) != (b.get("_ul", 0.0) >= 0.85):
        return False
    pitch = b["_oy"] - a["_oy"]
    if pitch < 0.5 * size:
        return False
    left, limit = a.get("_left", a["bbox"][0]), a.get("_limit", a["bbox"][2])
    width = a["bbox"][2] - a["bbox"][0]
    avail = (limit - left) - width
    filled = width >= 0.6 * max(limit - left, 1.0)
    # 윗줄이 연결어(according to / of / and …)로 끝나면 아랫줄이 대문자·규격 번호로 시작해도 이어지는 문장
    # ('Installation with sealing between flanges according to' / 'DIN EN 1092-1 Form B1, …')
    soft = strong_continuation(a, b) or bool(WORD_CONNECTOR_END_RE.search(a["_text"])) or ref_cont
    if not soft and not TERMINAL_RE.search(a["_text"]):
        # 대문자로만 쓴 문단('… AFTER VALVE INLET PRESSURE' / 'LOSSES.'): 대문자 낱말로 시작해도 이어지는 문장
        aw_, bw_ = re.findall(r"[A-Za-z]{2,}", a["_text"]), re.findall(r"[A-Za-z]{2,}", b["_text"])
        soft = (len(aw_) >= 5 and all(w.isupper() for w in aw_) and bool(bw_) and all(w.isupper() for w in bw_)
                and not b.get("_marker"))
    # 표 칸(옆 열이 있는 줄)이나 덜 찬 줄 다음의 대문자 명령형 줄은 새 지시문. 꽉 찬 본문 줄 다음은 같은 문단의 다음 문장
    if (imperative and IMPERATIVE_START_RE.match(b["_text"]) and not CONNECTOR_END_RE.search(a["_text"])
            and _lower_word(re.split(r"[.,;:!?]", b["_text"])[0], True)  # '… to select' / 'Open or Close.' 은 낱말 나열
            and not re.search(r"\b[A-Z][a-z]+\s*$", a["_text"])  # '… select Closing Torque' / 'Switch Bypass …' 이름이 이어짐
            and (a.get("_rowmate") or b.get("_rowmate") or width < 0.85 * max(limit - left, 1.0))):
        return False
    if pitch > a.get("_pitch", 1.35 * size) + max(1.2, 0.15 * size):
        # 줄 간격이 넓은 문단(1.5줄 간격)만 예외. 옆에 다른 열이 있는 줄(표의 행)은 예외 없음
        # 단, 쪽 전체가 2줄 간격으로 쓰인 문서(_wpitch: 분명히 이어지는 줄들의 간격)는 그 간격까지 같은 문단
        wp = a.get("_wpitch")
        if not (soft and filled and pitch <= 2.0 * size and not a.get("_rowmate") and not b.get("_rowmate")) and \
                not (wp and soft and abs(pitch - wp) <= max(1.0, 0.1 * size)):
            return False
    if _hrule_between(a["bbox"], b["bbox"], hedges):
        return False
    fw = b.get("_fw", 0.0)
    if fw * 1.15 + 0.1 * size <= avail:
        # 문장 중간 아이콘('Press [아이콘] to select …')이 있는 줄은 아이콘 자리 때문에 빈자리 판단이 맞지 않는다
        if "⟦I" in a["_text"] and not TERMINAL_RE.search(a["_text"]):
            return True
        # 쉼표로 끝난 꽉 찬 본문 줄('… DIN EN ISO 4126-1, DIN EN 12266,' / 'DIN EN 12516, …')도 문장이 끝나지 않았다
        comma = ((bool(re.search(r",\s*$", a["_text"])) and width >= 0.85 * max(limit - left, 1.0)
                  and not a.get("_rowmate") and not b.get("_rowmate"))
                 # 쉼표로 끝난 줄 + 소문자로 시작하는 줄('… KELEX 1/8,' / 'sensor channels 1 and 2 …'): 문장 중간
                 or (bool(re.search(r",\s*$", a["_text"])) and bool(re.match(r"[a-z]{2,}", b["_text"].lstrip()))
                     and len(re.findall(r"[A-Za-z]{2,}", a["_text"])) >= 3 and not a.get("_rowmate") and not b.get("_rowmate")))
        if not (soft and (filled or avail < 2.0 * fw)) and not WORD_CONNECTOR_END_RE.search(a["_text"]) and not comma:
            return False  # (연결어로 끝난 줄은 빈자리가 남아도 문장이 끝나지 않았다)
    return True


_BOLD_NAME_RE = re.compile(r"bold|demi|heavy|black|[-,](?:bd|hv)\b", re.I)


def _line_bold(ln: dict):
    """줄의 글자·숫자가 모두 굵은 글씨인가 (조각 정보가 없으면 None)"""
    sp = [s for s in ln.get("spans", []) if re.search(r"\w", s.get("text", ""))]
    if not sp:
        return None
    return all(bool(s.get("flags", 0) & 16) or bool(_BOLD_NAME_RE.search(s.get("font", ""))) for s in sp)


def _line_style(ln: dict):
    """줄 전체가 한 가지 글자색·기울임이면 (색, 기울임), 섞였거나 정보가 없으면 None"""
    sp = [s for s in ln.get("spans", []) if re.search(r"\w", s.get("text", ""))]
    if not sp:
        return None
    st = {(s.get("color"), bool(s.get("flags", 0) & 2) or bool(re.search(r"(?i)italic|oblique", s.get("font", ""))))
          for s in sp}
    return st.pop() if len(st) == 1 else None


def strong_continuation(a: dict, b: dict) -> bool:
    """글 내용으로 볼 때 이어지는 문장인가 (앞 줄이 문장 끝이 아니고, 다음 줄이 소문자로 시작)
    낱말 수는 지금까지 모인 문단 전체(_grp_text)로 센다: 좁은 표 칸에서 'Normally no serious' / 'consequences' /
    'but boiler water' 처럼 한 낱말짜리 줄이 끼어 있어도 문장이 이어지는 중이면 끊지 않는다."""
    same_cell = a.get("_cell") is not None and a.get("_cell") == b.get("_cell")
    if len(re.findall(r"[A-Za-z]{2,}", a.get("_grp_text") or a["_text"])) < 2 and not (
            same_cell and re.fullmatch(r"[A-Za-z]{2,}", (a.get("_grp_text") or a["_text"]).strip())):
        return False  # 기호/한 낱말(⌀D, c₄, 3)은 문장이 아니다 (좁은 표 칸에서 한 낱말씩 꺾인 'Bad' / 'connection' 은 예외)
    if TERMINAL_RE.search(a["_text"]):
        return False
    if (a.get("_item") and not b.get("_marker") and re.search(r"[a-z]{3,}\W*$", a["_text"])
            and re.match(r"[A-Z]{2,}\b", b["_text"].lstrip("\"'“‘(")) and abs(b["bbox"][0] - a["bbox"][0]) <= 1.5):
        # 글머리표 항목 안에서 문장 중간에 줄이 바뀌고 다음 줄이 대문자 이름으로 시작
        # ('➤ Have the overall technical condition checked by an authorised' / 'KAESER SERVICE technician.')
        return True
    m = re.match(r"\s*\(([A-Z]{2,6})\)", b["_text"])
    if m:
        # 윗줄 끝 낱말들의 머리글자가 아랫줄 첫 괄호 약어와 같음: 이름 뒤 약어로 이어지는 문장
        # ('Emergency stop valve' / '(ESV) does not operate properly, …' - STG 0008-0009 고장 조치표)
        ab = m.group(1)
        ws = re.findall(r"[A-Za-z]+", a["_text"])
        if len(ws) >= len(ab) and "".join(w[0] for w in ws[-len(ab):]).upper() == ab:
            return True
    return _starts_like_continuation(b["_text"])


def _ink_x0(seg: dict) -> float:
    """줄 왼쪽 끝에서 앞 공백을 뺀 위치"""
    x0 = seg["bbox"][0]
    sp = [s for s in seg.get("spans", []) if s.get("text")]
    if sp:
        first = sp[0]
        t = first["text"]
        n = len(t) - len(t.lstrip())
        if n and len(t) > 0:
            w = first["bbox"][2] - first["bbox"][0]
            x0 = max(x0, first["bbox"][0] + min(w, n * w / len(t)))  # (이미 잘라 낸 상자면 그대로)
    return x0


def _ink_x1(seg: dict) -> float:
    """줄 오른쪽 끝에서 끝 공백을 뺀 위치 (PDF 의 줄 상자는 끝 공백까지 포함해 가운데가 몇 pt 어긋난다)"""
    x1 = seg["bbox"][2]
    sp = [s for s in seg.get("spans", []) if s.get("text")]
    if sp:
        last = sp[-1]
        t = last["text"]
        n = len(t) - len(t.rstrip())
        if n and len(t) > 0:
            w = last["bbox"][2] - last["bbox"][0]
            x1 = min(x1, last["bbox"][2] - min(w, n * w / len(t)))
    return x1


def _centered(a: dict, b: dict) -> bool:
    ab, bb = a["bbox"], b["bbox"]
    tol = max(1.5, 0.25 * max(a.get("_size", 0.0), b.get("_size", 0.0)))  # 줄 끝 공백만큼의 어긋남 허용
    if abs((ab[0] + ab[2]) / 2 - (bb[0] + bb[2]) / 2) < tol and abs(ab[0] - bb[0]) > 2.0:
        return True
    return abs((_ink_x0(a) + _ink_x1(a)) / 2 - (_ink_x0(b) + _ink_x1(b)) / 2) < tol and abs(ab[0] - bb[0]) > 2.0


def x_ok(group: list[dict], b: dict) -> bool:
    """문단의 다음 줄로 볼 수 있는 왼쪽 시작 위치인가 (같은 시작점 / 내어쓰기 / 첫 줄 들여쓰기 / 가운데 정렬)"""
    a = group[-1]
    size = max(a["_size"], 1.0)
    dx = b["bbox"][0] - a["bbox"][0]
    if abs(dx) <= 0.4 * size or _centered(a, b):
        return True
    if len(group) >= 2:
        return False
    if re.fullmatch(r"\(?\d{1,4}\)?\s?[*†‡]?", a["_text"].strip()):
        return False  # 부품 번호('70*', '239')만 있는 조각: 아래 줄은 옆 칸(부품명)의 둘째 줄이다
    if dx > 0:
        at = a["_text"].strip()
        short_label = bool(re.fullmatch(r"[A-Za-z0-9]{1,3}[.)]?", at))  # 범례 기호 'U', 'E', '8a', '1)'
        if (a["bbox"][2] < b["bbox"][0] - 0.5 * size and (re.search(r"[A-Za-z]{3,}", at) or short_label)
                and not at.endswith(":") and not a.get("_marker") and (short_label or not BULLET_RE.match(at))):
            # 왼쪽 여백의 항목 이름('Motor', 'Shaft coupling')만 있는 줄: 오른쪽 아래 줄은 옆 문단의 다음 줄이다
            return False
        return dx <= 4.0 * size  # 글머리표/번호/'NOTE:' 뒤 내어쓰기
    first_bullet = bool(group[0].get("_marker") or BULLET_RE.match(group[0]["_text"]))
    mx = group[0].get("_marker_x0")
    if first_bullet and mx is not None and abs(b["bbox"][0] - mx) <= 0.6 * size:
        return True  # '7   Fig. 22 shows …' 다음 줄이 번호 아래(왼쪽)로 돌아가는 단계 문단
    return (not first_bullet) and -dx <= 4.5 * size  # 첫 줄 들여쓰기 문단 (탭 들여쓰기 포함)


def line_merge(segs: list[dict], hedges: list | None = None) -> list[list[dict]]:
    """본문 블록: 위에서 아래로 읽으면서 이어지는 줄만 한 문단으로 묶는다."""
    groups: list[list[dict]] = []
    for s in segs:
        if groups:
            last = groups[-1][-1]
            if same_row(last, s) and s["bbox"][0] >= last["bbox"][0] and not s.get("_marker"):
                groups[-1].append(s)  # 같은 줄의 이어지는 조각
                continue
            last["_grp_text"] = " ".join(x["_text"] for x in groups[-1])
            last["_item"] = bool(groups[-1][0].get("_marker"))
            if x_ok(groups[-1], s) and continues(last, s, hedges):
                groups[-1].append(s)
                continue
        groups.append([s])
    return groups


def _same_col(lb, sb) -> bool:
    return (abs(lb[0] - sb[0]) < 2.0 or abs(lb[2] - sb[2]) < 2.0
            or abs((lb[0] + lb[2]) / 2 - (sb[0] + sb[2]) / 2) < 1.5)


def _beside(a: dict, b: dict) -> bool:
    """b 가 a 의 아랫줄이 아니라 옆(가로로 안 겹침)에 반 줄쯤 어긋나 놓인 조각인가 (색 띠 머리글의 2줄 'Thickness / (mm)'
    옆 '120ZK': 이어지는 문장으로 붙이면 '120ZK (mm)' 이 되어 'Thickness' 와 겹쳤다 - STG 0008-0010 10019쪽)"""
    sz = max(a["_size"], b["_size"], 1.0)
    return (not same_row(a, b) and (b["bbox"][0] >= a["bbox"][2] or b["bbox"][2] <= a["bbox"][0])
            and min(a["bbox"][3], b["bbox"][3]) - max(a["bbox"][1], b["bbox"][1]) > 0.25 * sz)


def column_merge(segs: list[dict], hedges: list | None = None) -> list[list[dict]]:
    """괘선 없는 표(세로선 없이 열이 나뉜 칸 포함): '행' 단위로 판단한다.
    - 맨 왼쪽 열(표의 첫 열)이 새 항목이면 → 행 전체가 새 행 (기호 | 설명 목록이 한 문단으로 합쳐지지 않게)
    - 행의 모든 칸이 바로 윗행 같은 열의 글에서 이어지면 → 윗행의 줄바꿈
    - 그 밖에는 열마다 따로: 글 내용이 이어지는 문장(소문자 시작)일 때만 윗줄에 붙인다
      (애매하면 나눈다 - 잘못 합치면 아래 행의 글이 위 행으로 올라가 표가 틀어진다)"""
    segs = sorted(segs, key=lambda s: (s["_oy"], s["bbox"][0]))
    rows: list[list[dict]] = []
    for s in segs:
        if rows and same_row(rows[-1][0], s):
            rows[-1].append(s)
        else:
            rows.append([s])
    groups: list[list[dict]] = []
    prev: list[list[dict]] = []
    first_x = min((s["bbox"][0] for s in segs), default=0.0)
    for ri_, row in enumerate(rows):
        last_row = rows[ri_ - 1] if ri_ else None
        row.sort(key=lambda s: s["bbox"][0])
        match = []
        for s in row:
            hit = None
            # 같은 열(시작 위치가 같은 윗줄)을 먼저 찾고, 없을 때만 내어쓰기 줄('NOTE:' 뒤 둘째 줄)로 본다.
            # 순서대로 하나만 보면 'Note:' | '- If the negative …' 다음 줄 '(-100mbar(g)) the filter …' 가
            # 왼쪽의 'Note:' 에 붙어 '- If …' 문장이 둘로 갈라졌다 (STG 0008-0009 Franke 필터 참고)
            for pass_ in (0, 1):
                for g in prev:
                    if any(g is m for m in match):
                        continue
                    g[-1]["_grp_text"] = " ".join(x["_text"] for x in g)
                    g[-1]["_item"] = bool(g[0].get("_marker"))
                    ok = _same_col(g[-1]["bbox"], s["bbox"]) if pass_ == 0 else (len(row) == 1 and x_ok(g, s)
                                                                               and not _beside(g[-1], s))
                    if ok and continues(g[-1], s, hedges):
                        hit = g
                        break
                if hit is not None:
                    break
            match.append(hit)
        # 표의 첫 열이 새 항목으로 시작하면(이어지는 문장이 아니면) 그 행은 통째로 새 행
        # (가운데 맞춘 여러 줄 행 이름 '2x TMT 4 to 20' / 'mA or HART® in' / 'the terminal' / … / 'cover' 는
        #  줄마다 같은 가운데 - 윗줄이 끝나지 않았고 빈자리 판단(continues)도 이어진다고 보면 같은 칸의 줄바꿈)
        centered_cont = (match[0] is not None and _centered(match[0][-1], row[0])
                         and not TERMINAL_RE.search(match[0][-1]["_text"]))
        # 칸이 좁아 첫 열 글이 넘어간 줄('Start permissive' / 'FG'): 첫 낱말이 윗줄 끝 빈자리에 들어갈 수 없었고,
        # 같은 행의 다른 칸도 모두 윗줄에서 이어지면 새 행이 아니라 같은 칸의 줄바꿈이다
        # (나뉘면 'FG' 만 원문 크기로 남아 번역문 '기동 허용' 보다 커 보였다 - STG 0008-0009 인터록 표)
        wrapped = False
        if match[0] is not None and all(m is not None for m in match) and \
                not any(_col_new_item(g[-1], s, len(g)) for s, g in zip(row, match)):
            a0 = match[0][-1]
            avail0 = (a0.get("_limit", a0["bbox"][2]) - a0.get("_left", a0["bbox"][0])) - (a0["bbox"][2] - a0["bbox"][0])
            wrapped = (row[0].get("_fw", 0.0) > avail0 + 0.5 and not TERMINAL_RE.search(a0["_text"])
                       and abs(a0["_size"] - row[0]["_size"]) <= 0.6)
        lead_new = (len(row) > 1 and row[0]["bbox"][0] <= first_x + 3.0
                    and not (match[0] is not None and strong_continuation(match[0][-1], row[0]))
                    and not centered_cont and not wrapped)
        if lead_new:
            # 첫 열이 새 항목이어도, 멀리 떨어진 다른 열의 글은 제 열의 윗줄에서 이어질 수 있다
            # (왼쪽 주소 칸 옆의 가운데 맞춘 경고 상자 'CONTAINED WITHIN THIS' / 'DOCUMENT MAY COMPROMISE')
            new = []
            for s, g in zip(row, match):
                if (s is not row[0] and g is not None and s["bbox"][0] > row[0]["bbox"][2] + 20
                        and (_centered(g[-1], s) or strong_continuation(g[-1], s)
                             or WORD_CONNECTOR_END_RE.search(g[-1]["_text"]))
                        and not TERMINAL_RE.search(g[-1]["_text"])):
                    g.append(s)
                    new.append(g)
                else:
                    groups.append([s])
                    new.append(groups[-1])
            prev = _carry(prev, row, new)
            continue
        # 모든 칸이 윗행에서 이어지면 윗행의 줄바꿈 (그림 설명 'BUSHING' / '(KEY 207)', 제목 'Fisher™' / 'CL125 through
        # CL600'). 단, 어느 칸이든 글 내용으로 새 항목이 분명하면('Leak into condensate' / 'Make-up water quality') 나눈다
        if all(m is not None for m in match) and not any(_col_new_item(g[-1], s, len(g)) for s, g in zip(row, match)):
            for s, g in zip(row, match):
                g.append(s)
            prev = _carry(prev, row, list(match))
            continue
        # (칸 너비가 좁아 줄마다 꽉 찬 목록은 빈자리로 구분이 안 된다: 대문자로 시작하는 칸은 윗줄이 연결어로
        #  끝날 때만 이어 붙이고, 그 밖에는 새 항목 - 'Leak into condensate' / 'Make-up water quality')
        cur = []
        # 바로 오른쪽 칸이 새 값('-40 °C to +70 °C')이고, 윗줄도 바로 오른쪽에 제 값('-25 °C to +70 °C')이 있으면
        # 표의 새 행: 소문자로 시작해도 윗줄에 붙이지 않는다 ('with VdS recognition' / 'without VdS recognition')
        def _right_value(cells, seg):
            right = [x for x in cells if x is not seg and x["bbox"][0] >= seg["bbox"][2] - 1]
            if not right:
                return None
            nxt = min(right, key=lambda x: x["bbox"][0])
            return nxt if VALUE_LINE_RE.match(nxt["_text"]) else None
        for i_, (s, g) in enumerate(zip(row, match)):
            if g is not None and not WORD_CONNECTOR_END_RE.search(g[-1]["_text"]) \
                    and not re.search(r"[,;/\-–]\s*$", g[-1]["_text"]):
                rv = _right_value(row, s)
                pv = _right_value(last_row, g[-1]) if last_row else None
                if rv is not None and pv is not None and match[row.index(rv)] is None:
                    groups.append([s])
                    cur.append(groups[-1])
                    continue
            if g is not None and _col_continues(g[-1], s) and not _col_new_item(g[-1], s, len(g)):
                g.append(s)
                cur.append(g)
            else:
                groups.append([s])
                cur.append(groups[-1])
        prev = _carry(prev, row, cur)
    return groups


def _carry(prev: list, row: list, cur: list) -> list:
    """다음 행이 이어 붙을 후보: 이번 행의 묶음 + 이번 행이 쓰지 않은 열의 예전 묶음.
    ('1x TMT 4 to 20' 과 'mA or HART®' 사이에 다른 열만 있는 행('+ i - …')이 끼어도 같은 칸의 줄바꿈을 찾는다)"""
    def overlaps(a, b):
        return min(a[2], b[2]) - max(a[0], b[0]) > 0
    keep = [g for g in prev if not any(g is c for c in cur)
            and not any(_same_col(g[-1]["bbox"], s["bbox"]) or overlaps(g[-1]["bbox"], s["bbox"]) for s in row)]
    return list(cur) + keep


_MINOR = {"a", "an", "the", "of", "to", "and", "or", "for", "in", "on", "at", "by", "with", "from", "via", "per", "&",
          "through", "thru", "into", "onto", "over", "under", "up", "down", "between", "within", "without", "after",
          "before", "about", "as", "vs", "upon", "during", "including", "only", "type", "size", "sizes"}


def _title_case(t: str) -> bool:
    """제목식 대문자 줄('Poppet Valve to Air Relief', 'Mounting', 'Valve Pipework')"""
    ws = re.findall(r"[A-Za-z][A-Za-z'\-]*", t)
    big = [w for w in ws if w.lower() not in _MINOR]
    return bool(big) and all(w[0].isupper() for w in big) and not all(w.isupper() and len(w) > 1 for w in big)


_START_WORD_RE = re.compile(r"^[\"'“‘•\-–]*\s*([A-Za-z][A-Za-z'\-]*)")


def _lower_word(t: str, skip_first: bool) -> bool:
    """제목에 쓰지 않는 소문자 낱말(3글자 이상, 'water', 'furnished', 'address')이 있는가"""
    ws = re.findall(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z'\-]*", t)
    if skip_first:
        ws = ws[1:]
    return any(len(w) >= 3 and w.islower() and w not in _MINOR for w in ws)


_DET_START_RE = re.compile(r"^[\"'“‘•\-–]*\s*(?:The|A|An|This|These|Those|It|Its|If|When|Where|While|Each|Do|Please|"
                           r"There|They|You|Your|We|Our)\s+[a-z]")


def _col_new_item(a: dict, b: dict, nlines: int = 1) -> bool:
    """표 열에서 b 가 글 내용으로 볼 때 분명히 새 항목인가 (nlines: a 가 속한 묶음의 줄 수)
    - 윗줄이 문장으로 끝났고(. ! ? ;) 아랫줄이 대문자로 시작 ('Adjust the packing gland.' / 'Inspect the rack …')
    - 아랫줄이 대문자 관사·대명사로 시작 ('… connected device' / 'The xBPI address …'): 문장 중간이면 소문자다
    - 한 줄짜리 항목 다음의 문장식 줄 ('Leak into condensate' / 'Make-up water quality',
      'Lubricant, Lithium Grease (not furnished …)' / 'Sealant, Thread‐Locking (not furnished …)')
    아닌 것: 제목식('Up Travel' / 'Stop for Sizes …'), 대문자 그림 설명('BUSHING' / '(KEY 207)'), 괄호·숫자·약어로
    시작하는 줄('MULTIS MS2, use …'), 이름이 이어지는 줄('… to the Main' / 'Menu screen.'),
    여러 줄로 이어지던 본문 문단 ('… for that particular' / 'Hazardous Area certification.')"""
    if strong_continuation(a, b) or _starts_like_continuation(b["_text"]) or CONNECTOR_END_RE.search(a["_text"]):
        return False
    m = _START_WORD_RE.match(b["_text"])
    if not m or not m.group(1)[0].isupper() or (len(m.group(1)) > 1 and m.group(1).isupper()):
        return False
    if re.search(r"[.!?;]['\")\]]?\s*$", a["_text"]):
        return True
    if re.match(r"[A-Z][A-Za-z\-/ ]{0,24}?\s?:\s", b["_text"]):
        return True  # 'Body : Carbon Steel …' / 'Trim : Stainless Steel' - 이름표:값 항목
    if _DET_START_RE.match(b["_text"]):
        return True
    if nlines > 1:
        return False
    last = re.findall(r"[A-Za-z][A-Za-z'\-]*", a["_text"])
    if last and re.fullmatch(r"[A-Z][a-z]+", last[-1]):
        return False  # 'The screen will change to the Main' / 'Menu screen.'
    return _lower_word(b["_text"], True) and _lower_word(a["_text"], False)


def _col_continues(a: dict, b: dict) -> bool:
    """표 열에서 b 가 a(같은 열 윗줄)의 줄바꿈인가 - 글 내용으로 판단 (빈자리 판단은 continues 가 이미 함)
    - 이어지는 문장(윗줄 미완 + 소문자/화학식 시작), 윗줄이 연결어(and, of, to, ',')로 끝남
    - 넓은 열(150pt 이상)을 꽉 채운 미완 문장 줄 다음 ('… Pumping and Mixing' / 'Module Unit Skid …')
    - 위아래 모두 제목식 대문자 ('Poppet Valve to Air Relief' / 'Valve Pipework', 'Mounting' / 'Bracket')
    좁은 열에서 칸을 꽉 채운 목록 항목('Leak into condensate' / 'Make-up water quality')은 새 항목으로 본다."""
    if LABEL_NUM_RE.match(b["_text"]) and LABEL_NUM_RE.match(a["_text"]):
        return False  # 'Fig. 1' / 'Fig. 2' 번호 칸은 줄마다 새 항목
    if language_switch(a["_text"], b["_text"]):
        return False  # 병기: 핀란드어 줄 아래 영어 줄('Vääntömomentti Nm kun Δp …' / 'Torque lbft at Δp …')은 다른 문구
    if strong_continuation(a, b) or _starts_like_continuation(b["_text"]) or CONNECTOR_END_RE.search(a["_text"]):
        return True
    left, limit = a.get("_left", a["bbox"][0]), a.get("_limit", a["bbox"][2])
    colw = max(limit - left, 1.0)
    if (colw >= 150 and (a["bbox"][2] - a["bbox"][0]) >= 0.85 * colw and not TERMINAL_RE.search(a["_text"])
            and not a["_text"].rstrip().endswith(")")):  # '… (not furnished with valve)' / 'ENVIRO‐SEAL …' 은 새 부품
        return True
    return _title_case(a["_text"]) and _title_case(b["_text"]) and not TERMINAL_RE.search(a["_text"])


def cell_merge(segs: list[dict], hedges: list | None = None) -> list[list[dict]]:
    """표 셀 안의 줄: 같은 행의 조각은 한 그룹, 아래 줄은 이어지는 문장일 때만 붙인다
    (행 구분선이 없는 표에서 'Less than 30 mm / Less than 20 mm …' 가 한 문장으로 합쳐지지 않게).
    셀 안에 세로선 없이 여러 열이 있으면(같은 줄에 멀리 떨어진 글) 열별로 나눈다."""
    xs0, xs1 = min(s["bbox"][0] for s in segs), max(s["bbox"][2] for s in segs)
    narrow_just = (xs1 - xs0 < 120 and all(re.fullmatch(r"(?:[A-Za-z][A-Za-z.,()/-]*\s*)+", s["_text"] + " ") for s in segs)
                   # 같은 줄의 오른쪽 조각이 모두 소문자 낱말로 시작해야 한 문구('between      shaft'). 'Dimensions | SW' 는 열
                   and all(re.match(r"[a-z]{2,}", b_["_text"].strip())
                           for a_ in segs for b_ in segs if a_ is not b_ and same_row(a_, b_) and b_["bbox"][0] > a_["bbox"][2]))
    # 좁은 칸에 한두 낱말씩 양쪽 정렬로 꺾인 글('Bad connection' / 'between      shaft' / 'and bearing'):
    # 같은 줄의 넓은 낱말 사이를 열로 보지 않는다
    if is_tabular(segs) and not narrow_just:
        return column_merge(segs, hedges)
    segs = sorted(segs, key=lambda s: (round(s["_oy"], 1), s["bbox"][0]))
    groups: list[list[dict]] = []
    for s in segs:
        if groups:
            last = groups[-1][-1]
            last["_grp_text"] = " ".join(x["_text"] for x in groups[-1])
            last["_item"] = bool(groups[-1][0].get("_marker"))
            # 아래 줄이 아니라 옆 열에 반 줄 어긋나 놓인 조각(색 띠 머리글의 2줄 'Thickness / (mm)' 옆 '120ZK')은
            # 문장 이어짐으로 붙이지 않는다 (STG 0008-0010 10019쪽: '120ZK (mm)' 로 묶여 'Thickness' 와 겹쳤다)
            far = same_row(last, s) and s["bbox"][0] - last["bbox"][2] > 4.0 * max(last["_size"], s["_size"], 1.0)
            if far:
                # 같은 줄이지만 멀리 떨어진 조각('Type' ……… 'to'): 바로 위에 같은 가로 자리의 조각('Flanged')이 있으면
                # 그 아랫줄이다 (나눠 쓴 머리글 칸 'Flanged / to' 옆의 'Type' - STG 0008-0010 2368쪽 증기 트랩 치수표)
                up = [g for g in groups[:-1] if not _beside(g[-1], s) and g[-1]["bbox"][0] < s["bbox"][2]
                      and s["bbox"][0] < g[-1]["bbox"][2] and g[-1]["_oy"] < s["_oy"]]
                if up:
                    up[-1].append(s)
                    continue
            if same_row(last, s) or (not _beside(last, s) and continues(last, s, None)):
                groups[-1].append(s)
                continue
        groups.append([s])
    return groups


def _hcover(hedges, y: float, x0: float, x1: float) -> float:
    """높이 y 의 가로선 조각들이 [x0, x1] 를 덮는 길이 (겹치는 조각은 한 번만)"""
    segs = sorted((max(xa, x0), min(xb, x1)) for yy, xa, xb in hedges or [] if abs(yy - y) < 2.0 and xb > x0 and xa < x1)
    total, cur_a, cur_b = 0.0, None, None
    for a, b in segs:
        if cur_b is None or a > cur_b + 1.5:  # 1.5pt 이하 틈은 같은 선으로
            if cur_b is not None:
                total += cur_b - cur_a
            cur_a, cur_b = a, b
        else:
            cur_b = max(cur_b, b)
    if cur_b is not None:
        total += cur_b - cur_a
    return total


def merge_unruled_cells(cells: list[tuple], hedges: list) -> list[tuple]:
    """표 인식이 만든 행 경계 중 실제로 그려진 가로선이 없는 것은 없앤다 (위아래 칸을 하나로).
    선 없이 여백으로만 행을 나눈 표에서 한 문장이 두 칸으로 갈라지는 것을 막는다."""
    out = [[fitz.Rect(c[0]), c[1], c[2], c[3], 1] for c in cells]
    out.sort(key=lambda c: (c[1], round(c[0].x0), c[0].y0))
    merged: list[list] = []
    for c in out:
        if merged:
            p = merged[-1]
            pr, r = p[0], c[0]
            # 같은 열: 오른쪽 끝이 같거나, 표 인식이 칸을 글 길이에 맞춰 잡아 오른쪽 끝이 줄마다 다른 경우(같은 열 번호)
            # (STG 0008-0009 고장 조치표: 'Otherwise contact the' / 'manufacturer.' 가 다른 칸이 되어 줄마다 따로
            #  번역 → '그렇지 않으면 문의하십시오.' / '사용하십시오.'). 합친 칸 안의 줄은 cell_merge 가 문장 이어짐으로 나눈다
            same_col = abs(pr.x1 - r.x1) < 1.5 or (p[3] == c[3] and c[3] >= 0)
            if (p[1] == c[1] and abs(pr.x0 - r.x0) < 1.5 and same_col and abs(pr.y1 - r.y0) < 1.5):
                # 가로선이 열마다 조각으로 그려진 표(196–286, 287–394, 395–573)도 있으므로 조각들의 합으로 본다
                # 표 인식의 행 경계가 실제 가로선과 몇 pt 어긋나기도 한다(경계 300pt, 선 305.5pt) → 두 칸 높이에 맞춰
                # 경계 근처(최대 6pt)의 가로선도 찾는다. 못 찾으면 두 행이 한 칸으로 합쳐져 칸 이름이 둘로 갈라진다
                tol = min(6.0, 0.45 * min(pr.height, r.height))
                ys = {round(y, 1) for y, xa, xb in hedges if abs(y - r.y0) <= tol} | {r.y0}
                ruled = any(_hcover(hedges, y, r.x0, r.x1) > 0.5 * r.width for y in ys)
                if not ruled:
                    p[0] = pr | r
                    p[4] += 1  # 합쳐진 칸 수 (2 이상 = 가로선 없이 여러 행이 들어 있는 칸)
                    continue
        merged.append(c)
    # 합친 칸 안에 통째로 들어간 다른 칸(괘선 없는 표에서 표 인식이 줄 끝 위치마다 만든 가짜 열의 조각)은 없앤다.
    # 남겨 두면 같은 칸의 줄이 이 조각들로 흩어져 'Loosen gland packing slightly' / 'if too tight' 처럼
    # 한 문장이 따로 번역된다 (STG 0008-0009 고장 조치표)
    big = [c for c in merged if c[4] >= 2]
    if big:
        merged = [c for c in merged
                  if not any(o is not c and o[1] == c[1] and abs(o[0]) > abs(c[0])
                             and fitz.Rect(o[0].x0 - 1, o[0].y0 - 1, o[0].x1 + 1, o[0].y1 + 1).contains(c[0])
                             for o in big)]
    return [tuple(c) for c in merged]


def extend_last_column(cells: list[tuple], hedges: list, page_w: float) -> list[tuple]:
    """세로선 없이 가로선만 있는 표: 마지막(오른쪽) 열 칸의 오른쪽 끝이 그 열의 가장 긴 영어 글 끝으로 잡힌다
    ('Bimetal coil' 칸이 340pt 에서 끝나는데 표의 가로선은 546pt 까지) → 번역문이 좁은 칸에서 세로로 접힌다.
    그 칸의 위·아래 가로선이 더 오른쪽까지 그어져 있으면 칸을 가로선 끝까지 넓힌다."""
    if not cells or not hedges:
        return cells
    by_t: dict = {}
    for c in cells:
        by_t.setdefault(c[1], []).append(c)
    out = []
    for c in cells:
        r = fitz.Rect(c[0])
        tmax = max(fitz.Rect(x[0]).x1 for x in by_t[c[1]])
        tmin = min(fitz.Rect(x[0]).x0 for x in by_t[c[1]])
        if abs(r.x1 - tmax) < 1.5:
            # 표의 가로선 = 표 왼쪽 끝 근처에서 시작하는 선 (옆 그림의 선·멀리서 시작한 선은 제외:
            #  표 옆 그림의 선 때문에 마지막 열이 오른쪽 단 글 위까지 넓어져 그 글과 한 칸으로 합쳐지던 문제)
            ends = [xb for y, xa, xb in hedges
                    if (abs(y - r.y0) < 4.0 or abs(y - r.y1) < 4.0) and tmin - 6.0 <= xa <= r.x0 + 3.0
                    and xb > r.x1 + 8.0 and xa >= 0]
            if ends:
                r.x1 = min(max(ends), page_w)
                c = (r,) + tuple(c[1:])
        out.append(c)
    return out


# ── AI 배치 분석(get_layout) 미리 계산 ─────────────────────────────────────────────
# PyMuPDF(1.27+)는 pymupdf.layout(onnxruntime)이 깔려 있으면 find_tables 전에 AI 배치 분석을 돌려
# 괘선 없는 표까지 찾는다. 그런데 이 분석이 일부 쪽(STG 매뉴얼 333쪽)에서 파이썬째 죽는다(segfault, try 로 못 막음).
# → 배치 분석만 별도 프로세스에서 미리 돌려 결과를 받아 두고, 표 찾기는 그 결과로 한다.
#   별도 프로세스가 어떤 쪽에서 죽으면 그 쪽만 '배치 분석 없음'(괘선 기반 표 찾기)으로 하고 다음 쪽부터 이어서 돌린다.
_LAYOUT_PRE: dict = {}  # (문서 경로, 쪽 번호) → layout_information (None = 배치 분석 실패 → 괘선 기반)

_LAYOUT_CHILD = r"""
import sys, json
import pymupdf
src, out, pages = sys.argv[1], sys.argv[2], [int(x) for x in sys.argv[3].split(",") if x]
doc = pymupdf.open(src)
with open(out, "a", encoding="utf-8") as f:
    for p in pages:
        f.write(json.dumps({"start": p}) + "\n"); f.flush()
        page = doc[p]
        pymupdf.TOOLS.unset_quad_corrections(True)
        page.get_layout()
        info = page.layout_information
        if info is not None:
            info = [[float(v) if not isinstance(v, str) else v for v in b] for b in info]
        f.write(json.dumps({"p": p, "info": info}) + "\n"); f.flush()
"""


def layout_available() -> bool:
    try:
        return bool(getattr(fitz, "_layout_enabled", False)) and bool(fitz._layout_available())
    except Exception:  # noqa: BLE001
        return False


def precompute_layouts(doc, pages, label: str = "") -> list:
    """doc 의 pages 에 대해 AI 배치 분석을 별도 프로세스에서 미리 계산해 둔다. 배치 분석이 죽은 쪽 번호 목록을 돌려준다."""
    import json
    import os
    import subprocess
    import sys
    import tempfile
    if not layout_available() or getattr(sys, "frozen", False):
        return []
    name = getattr(doc, "name", "") or ""
    todo = [p for p in pages if (name, p) not in _LAYOUT_PRE]
    if not todo:
        return []
    tmpdir = tempfile.mkdtemp(prefix="omlayout_")
    src = name
    if not (name and os.path.isfile(name)) or getattr(doc, "is_dirty", False):
        src = os.path.join(tmpdir, "doc.pdf")
        with open(src, "wb") as f:
            f.write(doc.tobytes())
    out = os.path.join(tmpdir, "layout.jsonl")
    crashed = []
    done: dict = {}
    remaining = list(todo)
    try:
        while remaining:
            open(out, "w").close()
            try:
                r = subprocess.run([sys.executable, "-c", _LAYOUT_CHILD, src, out, ",".join(map(str, remaining))],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=max(600, 30 * len(remaining)))
                rc = r.returncode
            except Exception:  # noqa: BLE001  (시간 초과 등)
                rc = -1
            started = None
            with open(out, encoding="utf-8") as f:
                for ln in f:
                    try:
                        d = json.loads(ln)
                    except Exception:  # noqa: BLE001
                        continue
                    if "start" in d:
                        started = d["start"]
                    elif "p" in d:
                        done[d["p"]] = d["info"]
                        started = None
            if rc == 0 and started is None:
                break
            if started is None:
                break  # 시작도 못 함(배치 분석 모듈 오류 등): 남은 쪽은 보통 방식(같은 프로세스)으로
            crashed.append(started)
            done[started] = None  # 이 쪽은 배치 분석 없이
            remaining = [p for p in remaining if p not in done]
    finally:
        try:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass
    for p, info in done.items():
        _LAYOUT_PRE[(name, p)] = info
    if crashed and label:
        print(f"  [{label}] ! p.{', p.'.join(str(c + 1) for c in crashed)} AI 배치 분석 중 오류 → 이 쪽은 괘선 기반으로만 표를 찾습니다")
    return crashed


def _is_white(c) -> bool:
    return c is not None and len(c) >= 3 and min(c[:3]) >= 0.95


def invisible_white_fills(drawings: list) -> set:
    """흰 바탕 위의 흰 채움 사각형(테두리 없음) = 눈에 안 보이는 배경 상자의 번호.
    그 테두리는 괘선이 아니다. 한 줄씩 깔린 흰 상자의 위·아래·오른쪽 끝을 표 인식이 행·열 경계로 잡아
    괘선 없는 고장 조치표(STG 0008-0009 5.6 절)의 칸이 줄마다·글 길이마다 쪼개지고 줄마다 따로 번역되던 문제.
    색 있는 바탕(회색 칸, 검은 테두리 상자 등) 안의 흰 칸은 보이는 경계이므로 그대로 둔다."""
    whites = [i for i, d in enumerate(drawings)
              if d.get("type") == "f" and _is_white(d.get("fill")) and d.get("rect") is not None]
    if not whites:
        return set()
    tinted = [fitz.Rect(d["rect"]) for d in drawings
              if d.get("fill") is not None and not _is_white(d.get("fill"))
              and d["rect"].width >= 20 and d["rect"].height >= 8]
    if len(whites) * max(len(tinted), 1) > 2_000_000:
        return set()  # 도형이 매우 많은 쪽(도면 등): 예전처럼 둔다
    out = set()
    for i in whites:
        r = fitz.Rect(drawings[i]["rect"])
        if not any(t.contains(r) for t in tinted):
            out.add(i)
    return out


def _table_paths(page):
    """표 찾기에 넘길 도형 목록 (보이지 않는 흰 상자 제외). 뺄 것이 없으면 None (find_tables 기본 동작)."""
    try:
        drawings = page.get_drawings()
    except Exception:  # noqa: BLE001
        return None
    drop = invisible_white_fills(drawings)
    if not drop:
        return None
    return [d for i, d in enumerate(drawings) if i not in drop]


def _find_tables(page):
    """find_tables (미리 계산한 배치 분석이 있으면 그것으로). 반환: (TableFinder, 배치 분석 사용 여부)"""
    paths = _table_paths(page)
    kw = {"paths": paths} if paths is not None else {}
    key = (getattr(page.parent, "name", "") or "", page.number)
    if key in _LAYOUT_PRE:
        info = _LAYOUT_PRE[key]
        # 이 쪽 객체만 get_layout() 을 다시 돌리지 않고 넣어 둔 결과를 쓰게 한다
        # (전역 스위치 _layout_enabled 를 끄면 표 찾기의 글자 상자 방식까지 바뀐다)
        page.layout_information = info
        page.get_layout = lambda *a, **k: None
        try:
            return page.find_tables(**kw), info is not None
        finally:
            try:
                del page.get_layout
            except Exception:  # noqa: BLE001
                pass
    return page.find_tables(**kw), layout_available()


def find_table_cells(page) -> list[tuple]:
    """괘선 표(2x2 이상)의 셀 목록 [(Rect, table_id, row, col)] (PyMuPDF find_tables)."""
    if not hasattr(page, "find_tables"):
        return []
    try:
        tf, used_layout = _find_tables(page)
    except Exception:  # noqa: BLE001
        return []
    cells = []
    parea = max(abs(page.rect), 1.0)
    for ti, t in enumerate(getattr(tf, "tables", [])):
        if t.row_count < 2 or t.col_count < 2:
            continue
        try:
            # 배치 분석 없이 찾은 경우: 쪽 테두리·도면 틀(쪽 거의 전체를 두르고, 쪽의 40% 이상을 덮는 칸이 있는 '표')은
            # 표가 아니라 틀이다 (배치 분석이 있을 때처럼 제외. 경고 상자처럼 쪽 일부만 두른 2칸 표는 그대로)
            tb = fitz.Rect(t.bbox)
            if (not used_layout and tb.width >= 0.85 * page.rect.width and tb.height >= 0.85 * page.rect.height
                    and any(c and abs(fitz.Rect(c)) >= 0.4 * parea for c in t.cells)):
                continue
        except Exception:  # noqa: BLE001
            pass
        try:
            rows = t.rows
        except Exception:  # noqa: BLE001
            rows = []
        if rows:
            for ri, row in enumerate(rows):
                for ci, c in enumerate(row.cells):
                    if c:
                        r = fitz.Rect(c)
                        if r.width > 3 and r.height > 3:
                            cells.append((r, ti, ri, ci))
        else:
            for c in t.cells:
                if c:
                    r = fitz.Rect(c)
                    if r.width > 3 and r.height > 3:
                        cells.append((r, ti, -1, -1))
    return cells


# 표에서 원문 유지할 열 (머리글 기준): Tag / Model / Parameter / Code / Value / Unit 등
KEEP_COL_RE = re.compile(
    r"^(?:tag(?:\s*no\.?|\s*number)?|item\s*tag|model(?:\s*no\.?)?|parameter(?:\s*name)?|"
    r"(?:alarm\s*|error\s*|fault\s*)?code|value|values|unit|units|signal(?:\s*name)?|"
    r"part\s*(?:no\.?|number)|drawing\s*no\.?|doc(?:ument)?\s*no\.?|serial\s*no\.?|loop\s*no\.?)$",
    re.I)


def mark_keep_columns(units: list[Unit]):
    """표 머리글(첫 행)이 Tag/Value/Unit 등이면 그 열의 본문 셀은 원문 유지."""
    headers: dict[tuple, str] = {}
    for u in units:
        if u.tkey and u.tkey[1] == 0:
            headers[(u.tkey[0], u.tkey[2])] = re.sub(r"[:\s]+$", "", u.text.strip())
    keep_cols = {k for k, t in headers.items() if KEEP_COL_RE.match(t)}
    for u in units:
        if u.tkey and u.tkey[1] > 0 and (u.tkey[0], u.tkey[2]) in keep_cols:
            # 값/번호 열이라도 칸 안에 설명 문장이 있으면(합친 칸의 주석 등) 번역한다
            # 예) 'The Remote Mount Feedback Unit kit (kit 10) is not orderable by part number …'
            if len(re.findall(r"\b[a-z]{2,}\b", u.text)) >= 4:
                continue
            if re.sub(r"[:\s]+$", "", u.text.strip()).lower() == headers[(u.tkey[0], u.tkey[2])].lower():
                continue  # 한 표로 인식된 여러 표의 머리글이 다시 나온 행('Part Number'): 머리글은 첫 표처럼 번역
            # 코드 열 안의 묶음 이름 행('Mechanical seal design', 'Drive', 'Motor size' - 오른쪽 설명 칸이 빈 행):
            # 코드 값이 아니라 항목 제목이다 → 번역 (KSB 펌프 0045 형식 기호 설명표)
            if (re.fullmatch(r"[A-Z][a-z]{2,}(?:[ -][a-z]{2,}){0,4}", u.text.strip())
                    and not any(o is not u and o.tkey and o.tkey[0] == u.tkey[0] and o.tkey[1] == u.tkey[1]
                                and o.tkey[2] > u.tkey[2] and o.text.strip() for o in units)):
                continue
            u.scope_keep = f"표 '{headers[(u.tkey[0], u.tkey[2])]}' 열 원문유지"


# 표 통째 원문 유지: 부품목록(BOM) 머리글
QTY_HDR_RE = re.compile(r"^(?:(?:unit\s+)?q\.?\s?['’]?ty\.?|qty\.?|quantity|pcs\.?|pieces|nos\.?)$", re.I)
# (주문 번호·품번 열: 'Order no.' - OCR 이 'Orderno.' 로 붙여 읽기도 한다, Franke 예비품 표 - STG 0008-0010)
PARTNO_HDR_RE = re.compile(r"^(?:part\s*(?:n[°o]\.?|number|nr\.?|#)|p/n|item\s*(?:no\.?|number)|"
                           r"order\s*(?:no\.?|number|code)|article\s*(?:no\.?|number))$", re.I)
MAT_HDR_RE = re.compile(r"^(?:materials?|mat(?:l|')?\.?)$", re.I)
POS_HDR_RE = re.compile(r"^(?:pos(?:ition)?\.?|item|it|no\.?|nr\.?)$", re.I)


# (빈칸으로 나뉜 품번 '3BSM 059474-BC'·'2219 300-3'·'XYK 210 605-LHA' 도 - ABB 부품 목록, STG 0008-0010 4440쪽)
PARTNO_VAL_RE = re.compile(r"^[A-Z0-9]{2,}(?:[-./][A-Z0-9]{1,}){1,}$|^\d{5,}$|"
                           r"^(?=[A-Z0-9 ]*\d)[A-Z0-9]{2,}(?: [A-Z0-9]{2,}){1,2}(?:[-./][A-Z0-9]{1,}){1,}$")


def mark_free_parts_lists(units: list[Unit]):
    """괘선이 없어 표로 인식되지 않은 부품 목록('Item | Description | Qty | Part Number' 머리글 줄 + 품번이 있는 행):
    머리글 줄과 품번(398870-0013 등)이 있는 행을 통째로 원문 유지한다 (BOM 원문 유지 원칙)."""
    free = [u for u in units if u.kind == "text" and not u.tkey and not u.rotated and u.text.strip()]
    # 머리글 없는 주문 번호 목록('Cover screws KELEX 9 | 5815884EX', 'Signal distributor SVT 1/9 | 513550'):
    # 같은 x 에 맞춰 세로로 늘어선 품번 5개 이상 → 그 왼쪽 이름까지 부품 목록으로 원문 유지
    alltext = [u for u in units if u.kind == "text" and not u.rotated and u.text.strip()]
    nums = [u for u in alltext if re.fullmatch(r"\d{5,8}[A-Z]{0,3}", u.text.strip())]
    cols: dict = {}
    for n_ in nums:
        cols.setdefault(round(n_.rect.x0 / 6), []).append(n_)
    for k_, col in list(cols.items()):
        col = col + cols.get(k_ + 1, []) if k_ + 1 in cols else col
        if len(col) < 5:
            continue
        tks = {n_.tkey[0] for n_ in col if n_.tkey}
        if len(tks) == 1 and all(n_.tkey for n_ in col):
            # 표로 인식된 번호 열: 그 열 머리글이 품번·주문 번호가 아니면('Datasheet', 'User Guide' 문서 번호) 부품 목록이 아니다
            # (Bently Nevada 3500 문서 번호 표 - STG 2307쪽: 행이 5개 이상인 표만 원문으로 남고 같은 모양의 다음 표는 번역되던 문제)
            t0_, c0_ = col[0].tkey[0], col[0].tkey[2]
            hdr_ = [u for u in units if u.tkey and u.tkey[0] == t0_ and u.tkey[1] == 0 and u.tkey[2] == c0_ and u.text.strip()]
            if hdr_ and not re.search(r"(?i)part|order|article|\bart\.?|item|code|ident|p/n|\bno\.?\b|number|\bnr\.?|n[°º]|bestell|sach",
                                      hdr_[0].text):
                continue
        # 1씩 늘어나는 번호(통신 주소 '40853, 40854, …')는 품번이 아니다 (STG 0008-0010 9930쪽 신호 목록 MODBUS ADDRESS 열)
        vals_ = sorted(int(re.match(r"\d+", n_.text.strip()).group(0)) for n_ in col)
        if sum(1 for a_, b_ in zip(vals_, vals_[1:]) if 0 < b_ - a_ <= 2) >= 0.6 * max(len(vals_) - 1, 1):
            continue
        if not any(n_.tkey for n_ in col):
            # 표로 못 잡은 번호 열: 바로 위 머리글이 품번·주문 번호가 아니면('MODBUS ADDRESS') 부품 목록이 아니다
            top_ = min(col, key=lambda o: o.rect.y0)
            cx0_, cx1_ = min(o.rect.x0 for o in col), max(o.rect.x1 for o in col)
            hs_ = [u for u in alltext if u.rect.y1 <= top_.rect.y0 + 1 and u.rect.y1 >= top_.rect.y0 - 6 * max(top_.size or 8.0, 1.0)
                   and u.rect.x1 > cx0_ - 2 and u.rect.x0 < cx1_ + 2 and re.search(r"[A-Za-z]{3,}", u.text)]
            if hs_:
                h_ = max(hs_, key=lambda o: o.rect.y1)
                if not re.search(r"(?i)part|order|article|\bart\.?|item|code|ident|p/n|\bno\.?\b|number|\bnr\.?|n[°º]|bestell|sach",
                                 h_.text):
                    continue
        ys = sorted((n_.rect.y0 + n_.rect.y1) / 2 for n_ in col)
        gaps = sorted(b_ - a_ for a_, b_ in zip(ys, ys[1:]))
        sz_ = max(col[0].size or 10.0, 1.0)
        if gaps and gaps[len(gaps) // 2] > 3.0 * sz_:
            continue  # 품번이 드문드문(설명 문단 사이) = 목록 표가 아니라 설명 쪽의 '항목 이름: 값'
        cx0 = min(n_.rect.x0 for n_ in col)
        y0_, y1_ = min(n_.rect.y0 for n_ in col), max(n_.rect.y1 for n_ in col)
        lefts = [n_ for n_ in alltext if (n_.rect.x1 <= cx0 + 2 or re.search(r"\s\d{5,8}[A-Za-z]{0,3}$", n_.text.strip())) and n_.rect.x1 >= cx0 - 300
                 and n_.rect.y1 >= y0_ - 25 and n_.rect.y0 <= y1_ + 2]
        lx0 = min((o.rect.x0 for o in lefts if any(abs((o.rect.y0 + o.rect.y1) / 2 - (n_.rect.y0 + n_.rect.y1) / 2) < 5 for n_ in col)),
                  default=cx0)
        if any(re.fullmatch(r"(?i)\s*(?:part\s*(?:number|no\.?)|order\s*(?:number|no\.?)|quantity|qty\.?)\s*:?\s*", o.text)
               for o in lefts):
            continue  # 'Quantity: 1' / 'Part number: 509928' 처럼 항목 이름이 붙은 설명 쪽
        for o in col + [o for o in lefts if o.rect.x0 >= lx0 - 2]:
            if len(re.findall(r"\b[a-z]{2,}\b", o.text)) < 7:
                o.scope_keep = o.scope_keep or "부품목록 표 → 원문 유지"
    for h in free:
        if not (QTY_HDR_RE.match(re.sub(r"[:\s]+$", "", h.text.strip()))):
            # 머리글 칸이 빈칸으로만 띄워져 한 덩어리로 읽힌 경우('Item Name' | 'Article no' | 'Qty Location' - 고정폭
            # Courier 글꼴 ABB 부품 목록): 칸 안 낱말 중 하나가 수량 머리글이고 같은 줄에 품번 머리글이 따로 있으면 인정
            ws_ = h.text.split()
            if not (2 <= len(ws_) <= 4 and any(QTY_HDR_RE.match(w) for w in ws_)):
                continue
        row = [o for o in free if abs((o.rect.y0 + o.rect.y1) / 2 - (h.rect.y0 + h.rect.y1) / 2) < 0.5 * max(h.size, 1.0)]
        heads = [re.sub(r"[:\s]+$", "", o.text.strip()) for o in row]
        if len(row) < 3 or not any(PARTNO_HDR_RE.match(t) or POS_HDR_RE.match(t) for t in heads):
            continue
        x0, x1 = min(o.rect.x0 for o in row) - 15, max(o.rect.x1 for o in row) + 15
        for o in row:
            o.scope_keep = o.scope_keep or "부품목록 표 → 원문 유지"
        # 머리글 아래로 이어지는 행: 같은 줄에 품번 값이 있는 행만 (행 사이 설명 문단은 그대로 번역)
        y = h.rect.y1
        for _ in range(60):
            nxt = [o for o in free if o.rect.y0 >= y - 1 and o.rect.y0 <= y + 3.0 * max(h.size, 1.0)
                   and o.rect.x0 >= x0 and o.rect.x1 <= x1]
            if not nxt:
                break
            top = min(o.rect.y0 for o in nxt)
            line = [o for o in nxt if o.rect.y0 < top + 0.6 * max(h.size, 1.0)]
            # 행 판단: 품번 값이 있거나, 위치 번호 열('Pos.')에 작은 번호(1, 2, … 11)가 있는 행
            pos_h = [o for o in row if POS_HDR_RE.match(re.sub(r"[:\s]+$", "", o.text.strip()))]
            pos_row = any(re.fullmatch(r"\d{1,3}", o.text.strip()) and any(
                o.rect.x0 < ph.rect.x1 + 8 and o.rect.x1 > ph.rect.x0 - 8 for ph in pos_h) for o in line)
            if not any(PARTNO_VAL_RE.match(o.text.strip()) for o in line) and not pos_row:
                # 칸 안에서 줄바꿈된 행의 뒷줄('Between cooler element' / 'and connection/return' / 'header'): 바로 아래
                # 두 줄 안에 품번 행이 다시 나오면 목록이 이어지는 것으로 본다 (끊기면 아래 행들만 번역돼 표가 반반 갈렸다)
                yb = max(o.rect.y1 for o in line)
                more = [o for o in free if yb - 1 <= o.rect.y0 <= yb + 2.6 * max(h.size, 1.0)
                        and o.rect.x0 >= x0 and o.rect.x1 <= x1 and PARTNO_VAL_RE.match(o.text.strip())]
                if not more or any(len(re.findall(r"\b[a-z]{2,}\b", o.text)) >= 7 for o in line):
                    break
            for o in line:
                if len(re.findall(r"\b[a-z]{2,}\b", o.text)) < 7:
                    o.scope_keep = o.scope_keep or "부품목록 표 → 원문 유지"
            y = max(o.rect.y1 for o in line)


PART_HDR_RE = re.compile(r"(?i)^(?:parts?|part\s*name|components?|descriptions?|designation|denomination|"
                         r"(?:part\s+)?description|name|item\s+description)$")
NUM_HDR_RE = re.compile(r"(?i)^(?:n[º°o]\.?|pos(?:ition)?\.?|item|it\.?|nr\.?|ref\.?|#)$")


PARTS_NO_HDR_RE = re.compile(r"(?i)^(?:parts?\s*(?:n[°o]\.?|number|nr\.?|#)|p/n)$")
# 재질 열 대신 쓰는 머리글: 예비품 표시 열('Sp.p.')·형식별 재질 열('Fig. 12.901/902/911/912')
# (STG 0008-0010 p.1644 ARI 'Parts' 표 'Pos. | Sp.p. | Description | Fig. …' - 윤곽선 표라 재질 머리글이 없어 번역됐다)
SPARE_HDR_RE = re.compile(r"(?i)^(?:sp\.?\s?p\.?|spare\s*parts?|wear(?:ing)?\s*parts?|fig\.?\s*\d[\d.,/ ]*)$")


def _is_hdr_word(t: str) -> bool:
    t = re.sub(r"[:\s]+$", "", (t or "").strip())
    return any(R.match(t) for R in (NUM_HDR_RE, QTY_HDR_RE, PARTNO_HDR_RE, PART_HDR_RE, MAT_HDR_RE, PARTS_NO_HDR_RE,
                                     SPARE_HDR_RE))


def mark_header_parts_lists(units: list[Unit]) -> int:
    """머리글 줄이 표 밖에 따로 있는 부품·재질 목록('Nº | Part | Material' + 'BODY | Cast Iron EN-JL1040' 행)을
    통째로 원문 유지한다 (0041 Comeval 볼 밸브 'Parts and Materials': 머리글은 표로 안 잡혀 BOM 판단이 안 되고
    부품 이름·재질만 번역되던 문제). 머리글: 재질 열 + (번호 열 또는 수량 열) + 부품 이름 열.
    행: 머리글 아래 같은 가로 범위에서 줄 간격이 일정하게 이어지는 줄 (설명 문장 줄에서 멈춘다). 반환: 원문 유지한 칸 수."""
    txt = [u for u in units if u.kind == "text" and not u.rotated and (u.text or "").strip()]
    n = 0
    done: set = set()
    for h in txt:
        ht = re.sub(r"[:\s]+$", "", h.text.strip())
        if id(h) in done or not (MAT_HDR_RE.match(ht) or PART_HDR_RE.match(ht)):
            continue
        sz = max(h.size or 10.0, 1.0)
        cy = (h.rect.y0 + h.rect.y1) / 2
        row = [o for o in txt if abs((o.rect.y0 + o.rect.y1) / 2 - cy) < 0.5 * sz]
        # 2단 머리글('Material' 아래 'Type 1-T | Type 1-G', 'Parts no.' 아래 'AS2000 | AS3000'):
        # 두 줄에 걸쳐 가운데 놓인 'No.'·'Description' 과 윗줄 머리글은 기준선이 어긋난다 → 세로로 겹치면 같은 머리글 줄
        # (0009 SMC AS 시리즈 p.131 첫 부품표, 스캔 밸브 카탈로그 p.430 패킹 부품표)
        # (세로로 겹치지 않고 여유 범위에만 걸친 조각은 머리글 낱말일 때만: 행 간격이 좁은 표에서 첫 행
        #  'Body | EN-GJL-250 …' 까지 머리글 줄로 들어가 칸 수 8개를 넘겨 BOM 판단이 빠졌다 - STG p.1644 ARI 부품 표)
        row += [o for o in txt if o not in row and o.rect.y0 < h.rect.y1 + 0.3 * sz and o.rect.y1 > h.rect.y0 - 0.3 * sz
                and abs(o.rect.height - h.rect.height) < 0.8 * sz
                and (min(o.rect.y1, h.rect.y1) - max(o.rect.y0, h.rect.y0) > 0.25 * min(o.rect.height, h.rect.height)
                     or _is_hdr_word(o.text))]
        heads = [re.sub(r"[:\s]+$", "", o.text.strip()) for o in row]
        if not (any(NUM_HDR_RE.match(t) or QTY_HDR_RE.match(t) or PARTNO_HDR_RE.match(t) for t in heads)
                and any(PART_HDR_RE.match(t) for t in heads)
                and any(MAT_HDR_RE.match(t) or PARTS_NO_HDR_RE.match(t) or SPARE_HDR_RE.match(t) for t in heads)) \
                or len(row) > 8:
            continue
        if h.ocr:  # 스캔 글자 크기는 칸마다 들쭉날쭉(6~10pt) → 머리글 줄에서 가장 큰 크기 기준으로 행을 찾는다
            sz = max([sz] + [o.size or 0.0 for o in row])
        x0 = min(o.rect.x0 for o in row) - 3 * sz
        x1 = max(o.rect.x1 for o in row) + 6 * sz
        # 마지막 열 머리글이 짧으면('Material') 칸 안 긴 값 줄('SA240 / SA479 TP 316 Ti (ANSI equiv.)')이 범위를
        # 넘어 그 줄만 번역됐다 → 머리글 칸(표 칸)의 오른쪽 끝까지 (ARI 데이터시트)
        x1 = max([x1] + [o.cell.x1 + 1 for o in row if getattr(o, "cell", None) is not None])
        hit = list(row)
        y = max(o.rect.y1 for o in row)
        pitch = None
        for _ in range(80):
            nxt = [o for o in txt if o.rect.y0 >= y - 0.3 * sz and o.rect.y0 <= y + 2.5 * sz
                   and o.rect.x0 >= x0 and o.rect.x1 <= x1 and o not in hit]
            if not nxt:
                break
            top = min(o.rect.y0 for o in nxt)
            line = [o for o in nxt if o.rect.y0 < top + 0.6 * sz]
            if any(len(re.findall(r"\b[a-z]{2,}\b", o.text)) >= 5 for o in line):
                break  # 표 아래 설명 문장
            if any(not o.ocr and (o.size or 0) > 1.15 * sz for o in line):
                break  # 다음 표의 제목('Replacement Parts', 표 글자보다 큼) → 제목은 번역, 다음 표는 따로 판단
            if any(PART_HDR_RE.match(re.sub(r"[:\s]+$", "", o.text.strip())) for o in line) and \
                    any(NUM_HDR_RE.match(re.sub(r"[:\s]+$", "", o.text.strip())) for o in line):
                break  # 다음 표의 머리글 줄 → 그 머리글 기준으로 따로 (머리글 칸이 가로 범위 밖으로 빠지지 않게)
            if any(re.match(r"^(?:\d\)|\*{1,3})\s*[A-Za-z]", o.text.strip())
                   or re.match(r"(?i)^(?:special[\s-]*)?(?:DN|NPS)\s*(?:\d|/|$)", o.text.strip()) for o in line):
                # 표 아래 각주('2) Special coating')·다음 치수 표 머리줄('DN1 / DN2', 'Special-DN') → 부품 표 끝.
                # 범위가 아래 스프링 범위 표 머리줄('Spring ranges: Standard design')까지 번져 원문으로 남았다 (STG p.1644)
                break
            gap = top - y
            if pitch is not None and gap > pitch + 1.2 * sz:
                break
            pitch = gap if pitch is None else max(pitch, gap)
            hit += line
            # (스캔 쪽: 두 행의 번호 '2 3' 이 한 조각으로 읽혀 세로로 긴 조각은 행 끝 계산에서 뺀다 - 사이 행을 건너뛰던 문제)
            y = max((o.rect.y1 for o in line if o.rect.height <= 1.8 * sz), default=max(o.rect.y1 for o in line))
        # 행이 거의 없으면 목록이 아님 (본문의 '재질' 문장 등). 단 번호·이름·재질 머리글이 다 있으면 한두 행짜리 표도
        # 부품 표 (같은 쪽 큰 부품 표는 원문인데 'Pos. | Description | Material' 1~2행 표만 번역돼 통일성이 깨졌다 - ARI)
        strong = (any(NUM_HDR_RE.match(t) for t in heads) and any(PART_HDR_RE.match(t) for t in heads)
                  and any(MAT_HDR_RE.match(t) for t in heads))
        if len(hit) - len(row) < (1 if strong else 4):
            continue
        for o in hit:
            done.add(id(o))
            if not o.scope_keep:
                o.scope_keep = "부품목록 표 → 원문 유지"
                n += 1
    return n


def mark_keep_tables(units: list[Unit]):
    """표 전체를 원문 유지한다.
    (1) 숫자 칸이 70% 이상인 수치표(계수·용량·치수·압력-온도 표): 머리글만 번역되면 'αw max.' → '최대 w' 처럼 깨진다
    (2) 머리글에 재질(Material) + 수량(Qty)/품번(Pos·Item·IT) 이 있는 부품목록(BOM):
        일부 칸만 번역되면 'Handle' → '핸들' 처럼 영어·한글이 뒤섞여 보인다
    칸 안에 설명 문장(소문자 낱말 4개 이상)이 있으면 그 칸만은 번역한다."""
    tabs: dict = {}
    for u in units:
        if u.tkey and u.text.strip():
            tabs.setdefault(u.tkey[0], []).append(u)
    for cs in tabs.values():
        reason = ""
        if len(cs) >= 10:
            num = sum(1 for c in cs if re.search(r"\d", c.text) and len(re.sub(r"[\W\d_]", "", c.text)) <= 2)
            if num >= 0.7 * len(cs):
                reason = "수치 위주 표 → 원문 유지"
        if not reason:
            heads = [re.sub(r"[:\s]+$", "", c.text.strip()) for c in cs if c.tkey[1] == 0]
            if any(MAT_HDR_RE.match(h) for h in heads) and any(QTY_HDR_RE.match(h) or POS_HDR_RE.match(h) for h in heads):
                reason = "부품목록 표 → 원문 유지"
            elif (any(QTY_HDR_RE.match(h) for h in heads) and any(POS_HDR_RE.match(h) for h in heads)
                  and any(re.match(r"(?i)^(?:descriptions?|designation|part\s*name|name)$", h) for h in heads)):
                # 위치 번호 + 수량 + 이름 열의 부품 목록('Pos. | Pcs. | Description', 'No | Descriptions | Qty')
                reason = "부품목록 표 → 원문 유지"
            elif any(QTY_HDR_RE.match(h) for h in heads) and any(PARTNO_HDR_RE.match(h) for h in heads):
                # 수량 + 부품 번호 열이 있는 예비품·부품 목록('PART N° | UNIT Q.TY | NOTE | PART DESCRIPTION'):
                # 부품 이름 일부만 번역되면 '스프링 (AT045U용) + AT051U)' 처럼 섞인다 → 통째 원문 (BOM 원문 유지 원칙)
                reason = "부품목록 표 → 원문 유지"
        if not reason:
            # 쪽 전체 틀이 한 표로 잡혀 머리글이 위쪽 몇 번째 행에 있고, 빈칸으로만 띄운 머리글이 한 칸에 붙은 경우
            # ('Pcl 808314' 행들 아래 'Item Name' | 'Article no' | 'Qty Location' - ABB 부품 목록, STG 0008-0010 4440쪽)
            for r_ in sorted({c.tkey[1] for c in cs})[:6]:
                rc = [re.sub(r"[:\s]+$", "", c.text.strip()) for c in cs if c.tkey[1] == r_]
                if (len(rc) >= 3 and any(PARTNO_HDR_RE.match(t) for t in rc)
                        and any(len(t.split()) <= 3 and any(QTY_HDR_RE.match(w) for w in t.split()) for t in rc)):
                    reason = "부품목록 표 → 원문 유지"
                    break
        if not reason:
            continue
        need = 7 if reason.startswith("부품목록") else 4  # 부품 목록의 짧은 비고('only for protec. level "E" and "F"')도 원문
        for c in cs:
            if c.scope_keep or len(re.findall(r"\b[a-z]{2,}\b", c.text)) >= need:
                continue
            c.scope_keep = reason
