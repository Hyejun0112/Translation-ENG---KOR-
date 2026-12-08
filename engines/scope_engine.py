# -*- coding: utf-8 -*-
"""
scope_engine.py - 번역 범위 판단 (Drawing / Datasheet 제외)
==========================================================
O&M 대상(운전/정비/점검/절차/고장진단/안전 등)만 번역하고 아래는 페이지 전체 원문 유지:
  Datasheet, Technical/Performance/Design Data, Equipment/Valve/Line/Instrument/Cable/I/O List,
  (Spare) Parts List, Bill of Material, Catalog, Brochure, Ordering Information,
  Material/Fuel Specification, Certificate, Inspection/Test Report, Packing/Shipping List,
  P&ID, PFD, Logic/Wiring/Single Line/Loop Diagram, GA/Arrangement/Dimensional Drawing,
  Hook-up, DCS/PLC/HMI Screen, A3 이상 대형 도면 페이지, 선이 많고 짧은 라벨 위주의 도면 페이지.
본문 속 'P&ID No. 0061' 같은 참조 표현은 판단에서 제외하고, 문장 위주 페이지는 번역한다.
표지·문서 송부 양식·문서 목록 페이지는 제목에 위 키워드가 있어도 번역한다 (cover_page_reason).
추가 키워드: data/scope_keywords.txt (한 줄에 하나, 정규식 가능)
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

import config
from engines.glossary_engine import read_text_auto

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # 타입 표시 전용 (순환 import 방지)
    from engines.pdf_engine import Unit

EXCLUDE_TITLE_KW = [
    r"data\s*sheets?", r"instrument\s+specification", r"specification\s+sheet", r"technical\s+data", r"performance\s+data", r"design\s+data",
    r"equipment\s+list", r"valve\s+list", r"line\s+list", r"instrument\s+list", r"cable\s+list",
    r"i\s*/\s*o\s+list", r"(?:spare\s+)?parts?\s+list", r"bill\s+of\s+materials?", r"\bBOM\b",
    r"catalogu?e", r"brochure", r"ordering\s+information", r"material\s+specification",
    r"fuel\s+specification", r"certificates?", r"inspection\s+report", r"test\s+report",
    r"packing\s+list", r"shipping\s+list", r"P\s*&\s*I\s*D", r"piping\s+(?:and|&)\s+instrument(?:ation)?\s+diagram",
    r"process\s+flow\s+diagram", r"\bPFD\b", r"logic\s+diagram", r"wiring\s+diagram",
    r"circuit\s+diagram", r"basic\s+diagram", r"connection\s+diagram", r"schematic\s+diagram",
    r"terminal\s+(?:connection\s+)?diagram", r"block\s+diagram",
    r"single\s+line\s+diagram", r"loop\s+diagram", r"general\s+arrangement", r"\bGA\s+drawing",
    r"arrangement\s+drawing", r"dimension(?:al)?\s+drawing", r"hook[\s-]*up", r"DCS\s+screen",
    r"PLC\s+screen", r"HMI\s+screen",
]


EXCLUDE_TITLE_RE = re.compile("|".join(f"(?:{k})" for k in EXCLUDE_TITLE_KW), re.I)


A4_AREA = 595 * 842


def load_scope_keywords(path: Optional[str] = None):
    """scope_keywords.txt(한 줄에 하나, 정규식 가능)가 있으면 제외 키워드에 추가."""
    global EXCLUDE_TITLE_RE
    p = Path(path) if path else config.SCOPE_KEYWORDS_FILE
    if not p.exists():
        return
    extra = [ln.strip() for ln in read_text_auto(p).splitlines() if ln.strip() and not ln.startswith("#")]
    if extra:
        EXCLUDE_TITLE_RE = re.compile("|".join(f"(?:{k})" for k in EXCLUDE_TITLE_KW + extra), re.I)


def page_title_text(page, units: list[Unit]) -> str:
    """페이지 제목 후보: 위쪽 35% 영역의 '제목처럼 보이는' 글자(본문보다 크거나 굵고 짧은 줄)만.
    제목이 없으면 빈 문자열 (본문 첫 줄을 제목으로 쓰지 않는다)."""
    if not units:
        return ""
    sizes = sorted(u.size for u in units if u.size)
    med = sizes[len(sizes) // 2] if sizes else 10
    top = page.rect.y0 + page.rect.height * 0.35
    cands = [u for u in units
             if u.rect.y0 < top and (u.size >= med * 1.12 or u.bold) and len(u.text) <= 90
             and not re.match(r"^\s*[•●▪■◦○‣·*\-–—]\s", u.text) and u.cell is None]
    return " | ".join(u.text for u in cands)


# "P&ID No. 0061", "Drawing No. xxx", "refer to Datasheet ..." 같은 참조 표현은 제목 판단에서 제외
REFERENCE_RE = re.compile(
    r"(?:P\s*&\s*I\s*D|PFD|drawing|document|doc\.?|data\s*sheet|datasheet|diagram)\s*(?:no\.?|number|nr\.?|#)\s*[:\w./-]*"
    r"|(?:refer(?:red)?\s+to|see|according\s+to|as\s+per|per)\s+(?:the\s+)?[^|]{0,60}",
    re.I)


def is_prose_page(units: list[Unit]) -> bool:
    """문장(8단어 이상) 위주의 페이지 = O&M 설명/절차 페이지."""
    body = [u for u in units if u.kind == "text" and u.cell is None]
    if len(body) < 3:
        return False
    prose = [u for u in body if len(u.text.split()) >= 8 and not u.rotated]
    # 표 칸이 대부분인 페이지(데이터시트)는 표 밖의 몇 문장만으로 '문장 위주'라고 보지 않는다
    if len(prose) >= 3 and len(prose) / len(body) >= 0.3 and len(prose) >= 0.1 * len(units):
        return True
    # '항목 이름 | 설명' 두 칸 배치의 매뉴얼 쪽('CE mark | The device meets …'): 설명 문장이 표 칸 안에 있다 →
    # 칸 안 문장까지 세어 문장이 많으면 매뉴얼 본문 (데이터시트·인증서 양식은 13% 이하, 이런 쪽은 20% 이상)
    prose_all = [u for u in units if u.kind == "text" and len(u.text.split()) >= 8 and not u.rotated]
    return len(prose_all) >= 8 and len(prose_all) >= 0.2 * len(units)


TOC_LINE_RE = re.compile(r"(?:[.·…]\s*){4,}\s*\d*\s*$")


def is_toc_page(units: list[Unit]) -> bool:
    """점선(......) 줄이 여러 개 = 목차 페이지 (목차 안의 'DATA', 'DRAWING' 같은 제목으로 제외하지 않도록)."""
    n = sum(1 for u in units if TOC_LINE_RE.search(u.text))
    return n >= 4 or (units and n >= 0.3 * len(units) and n >= 2)


# 표지 / 문서 송부 양식 / 문서 목록에 나오는 항목 이름 (데이터시트 양식에는 잘 나오지 않는 것들)
COVER_MARKERS = [re.compile(p, re.I) for p in (
    r"job\s*title", r"job\s*no", r"p\.?\s*o\.?\s*no", r"doc(?:ument)?\.?\s*no", r"item\s*no", r"\bvendor\b", r"\bowner\b",
    r"document\s+(?:code|type|status|title)", r"customer\s+code", r"\bsubject\s*:", r"\bproject\s*:", r"\bcustomer\s*:",
    r"revision\s+remarks", r"checked\s+by", r"approved\s+by", r"vendor'?s\s+document", r"transmittal",
    r"approved\s+as\s+noted|returned\s+for\s+correction", r"contractor\s+job\s+no",
)]
INDEX_PAGE_RE = re.compile(
    r"table\s+of\s+contents|document\s+list|list\s+of\s+documents|description\s+of\s+document|index\s+of\s+documents", re.I)


def cover_page_reason(page, units: list[Unit]) -> str:
    """표지·문서 송부 양식·문서 목록 페이지이면 사유를, 아니면 빈 문자열.
    문서 제목에 'Data sheets', 'Catalogue', 'P&ID' 같은 말이 들어 있어도 표지는 번역한다.
    - 문서 앞쪽 3쪽: 표지 항목(JOB TITLE, DOC NO., VENDOR, Subject:, Checked by …)이 3가지 이상
    - 그 뒤쪽(합본 안의 하위 문서 표지): 5가지 이상이고 글이 많지 않은 페이지 (칸이 빽빽한 데이터시트 양식과 구분)
    - 문서 목록: 'Table of Contents' / 'Document List' 가 있고 글이 많지 않은 페이지"""
    if not units:
        return ""
    text = " | ".join(u.text for u in units)
    n = sum(1 for rx in COVER_MARKERS if rx.search(text))
    front = getattr(page, "number", 99) < 3
    if (front and n >= 3 and len(units) <= 120) or (n >= 5 and len(units) <= 90):
        return "표지/문서 송부 양식 페이지"
    if len(units) <= 40 and any(len(u.text) <= 60 and INDEX_PAGE_RE.search(u.text) for u in units):
        return "문서 목록 페이지"
    return ""


# 합본 안 하위 매뉴얼의 표지 제목 (큰 글씨): 'Operating Instructions / Modular thermometers', 'Technical Information'
SUBDOC_COVER_RE = re.compile(
    r"^(?:brief\s+)?operating\s+instructions\b|^technical\s+information\b|^operating\s+manual\b|^user\s+manual\b|"
    r"^instruction\s+manual\b|^maintenance\s+manual\b|^installation\s+(?:and|&)\s+operating\s+(?:manual|instructions)\b|"
    r"^assembly\s+and\s+operating\s+manual\b|^betriebsanleitung\b|^bedienungsanleitung\b", re.I)


def subdoc_cover_reason(page, units: list[Unit]) -> str:
    """합본 안 하위 매뉴얼의 표지(제조사 표지 그림 + 큰 제목 'Operating Instructions …', 글은 몇 줄뿐)이면 사유.
    선·그림이 많아 도면으로 보여도 앞의 다른 표지('Technical Information' 표지)처럼 번역한다."""
    if not units or len(units) > 30 or getattr(page, "number", 0) == 0:
        return ""
    sizes = sorted(u.size for u in units if u.size)
    if not sizes:
        return ""
    med = sizes[len(sizes) // 2]
    H, y0 = page.rect.height, page.rect.y0
    for u in units:
        # 표지 제목: 큰 글씨이고 쪽 맨 위 머리말 띠(위 8%) 밖 - 쪽마다 찍히는 큰 머리말 'USER MANUAL' 은 표지가 아니다
        if (u.size and u.size >= max(1.4 * med, 12.0) and u.rect.y0 > y0 + 0.08 * H
                and SUBDOC_COVER_RE.search(u.text.strip())):
            return f"하위 문서 표지 ('{u.text.strip()[:40]}')"
    return ""


# 도면 표제란의 항목 이름 ('Circuit Diagram Number 100B0010'): 회로도 쪽은 어디에 있든 이 글이 있다
DIAGRAM_NO_RE = re.compile(r"circuit\s+diagram\s+(?:number|no\b)", re.I)

# 도면 표제란 항목 (독일식 CAD 양식: 배선도 쪽마다 있음)
DRAWING_BLOCK_RE = [re.compile(p) for p in (
    r"\bBearbeiter\b", r"\bGepr(?:ü|ue)ft\b", r"\bErsatz\s+(?:für|fuer|durch)\b", r"\bUrsprung\b",
    r"\bAnlagenkennzeichen\b", r"\bOrtskennzeichen\b", r"\bÄnderung\b", r"\bGezeichnet\b",
    r"\bZeichnungstyp\b", r"\bDokument-Nr\.", r"\bGez\.", r"\bFreigeg(?:\.|eben\b)", r"\bErstellt\s+mit\b",
    r"\bBaugruppe\b", r"Die\s+Zeichnung\s+bleibt\s+unser",
)]

# 인증서·성적서 문서의 제목 (매뉴얼 안의 'Certificates and approvals' 절 제목은 제외)
CERT_DOC_RE = re.compile(
    r"\b(?:certificate|bescheinigung|zertifikat|zeugnis|werkszeugnis|abnahmepr[üu]fzeugnis|pr[üu]fbericht|"
    r"test\s+report|inspection\s+report|"
    r"inspection\s+certificate|mill\s+certificate|material\s+certificate|type\s+examination)\b|성적서|인증서", re.I)
# 인증서 본문에 흔한 문구 (스캔 쪽은 큰 제목 'Bescheinigung'을 OCR 이 로고로 버리거나 다르게 읽을 수 있다 →
# 제목이 아니라 본문 문구 2가지 이상으로도 인증서로 본다)
CERT_BODY_RES = [re.compile(r, re.I) for r in (
    r"granted\s+the\s+type[\s-]*test\s+approval", r"Zuerkennung\s+eines\s+Bauteil", r"Bauteil\s*kennzeichen",
    r"hereby\s+certif(?:y|ies)", r"this\s+is\s+to\s+certify", r"hiermit\s+wird\s+bescheinigt",
    r"EG[\s-]*Baumusterpr[üu]fung", r"EC[\s-]*type[\s-]*examination\s+certificate", r"Zertifikat[\s-]*Nr",
    r"certificate\s+(?:no|number)\b",
    r"in\s+virtue\s+of\s+a\s+(?:type[\s-]*)?test\s+report", r"the\s+certificate\s+dated",
    r"(?:is|are)\s+revocable", r"notified\s+body", r"Benannte\s+Stelle", r"Pr[üu]fbericht")]
# (적합성 선언서 'Declaration of Conformity' 는 인증서·성적서가 아니다: 사용자 요청으로 제목·설명 문장은 번역하고
#  인증 번호 표는 다른 표 규칙대로 원문 유지)
DOC_CONF_RE = re.compile(r"\b(?:declaration\s+of\s+conformity|konformit[äa]tserkl[äa]rung|declaration\s+of\s+incorporation|"
                         r"einbauerkl[äa]rung)\b", re.I)
CERT_SECTION_RE = re.compile(r"certificates?\s+(?:and|&)\s+approvals|approvals\s+and\s+certificates", re.I)

KEPT_TITLE_REASONS = ("제외 문서 제목", "데이터시트/양식", "도면", "인증서/성적서", "적합성 선언서")


def smooth_scopes(pages: list[int], scopes: dict, units_by_page: dict) -> None:
    """같은 문서(데이터시트·회로도)의 쪽인데 제목이 없어서 혼자 번역 대상이 된 쪽을 바로잡는다.
    바로 앞 쪽과 바로 뒤 쪽이 모두 '제목 때문에' 원문 유지이고, 이 쪽은 문장 위주도 목차도 아니면 원문 유지.
    (예: 제작사 데이터시트 6쪽 중 가운데 한 쪽만 제목 머리글이 없어 번역되던 문제)"""
    before = dict(scopes)
    have = set(pages)
    for p in pages:
        if (p - 1) not in have or (p + 1) not in have:
            continue
        ok, why = before.get(p, (True, ""))
        if not ok or why:
            continue
        (oa, wa), (ob, wb) = before.get(p - 1, (True, "")), before.get(p + 1, (True, ""))
        if oa or ob or not (wa.startswith(KEPT_TITLE_REASONS) and wb.startswith(KEPT_TITLE_REASONS)):
            continue
        us = [u for u in units_by_page.get(p, []) if not (u.scope_keep or "").startswith("글머리 기호")]
        if not us or is_prose_page(us) or is_toc_page(us):
            continue
        scopes[p] = (False, "앞뒤 쪽이 모두 원문 유지(데이터시트/도면) → 같은 문서의 쪽으로 보고 원문 유지")


def page_scope(page, units: list[Unit], drawings_count: int) -> tuple[bool, str]:
    """(번역 여부, 사유)"""
    # 떼어 낸 글머리 기호/번호(원문 유지 문구로만 남긴 것)는 쪽 판단에 넣지 않는다 (짧은 라벨로 세면 도면으로 오판)
    units = [u for u in units if not (u.scope_keep or "").startswith("글머리 기호")]
    area = abs(page.rect)
    if area > A4_AREA * 1.6:
        if not (drawings_count < 200 and len(units) <= 40
                and any(len(u.text) <= 60 and INDEX_PAGE_RE.search(u.text) for u in units)):
            return False, "대형 페이지(A3 이상) → 도면으로 판단"
        return True, "문서 목록 페이지 (A3)"  # 큰 종이에 만든 문서 목록('Table of Contents' 표) - 같은 양식의 A4 쪽처럼 번역
    text_all = " | ".join(u.text for u in units)
    if sum(1 for rx in DRAWING_BLOCK_RE if rx.search(text_all)) >= 4:
        # 독일식 도면 표제란(Bearbeiter / Geprüft / Ersatz für / Ursprung …): 배선도·도면 쪽
        return False, "도면 페이지 (표제란 'Bearbeiter/Geprüft…')"
    if is_toc_page(units):
        return True, "목차 페이지"
    why = cover_page_reason(page, units) or subdoc_cover_reason(page, units)
    if why:
        return True, why
    title = REFERENCE_RE.sub(" ", page_title_text(page, units))
    head_title = " | ".join(title.split(" | ")[:3])  # 맨 위 제목 몇 줄만 ('Glossary' 쪽의 용어 'Certificate of …' 제외)
    dm = DOC_CONF_RE.search(head_title)
    if dm:
        # 적합성 선언서: 인증서·성적서처럼 통째 원문이 아니라, 제목·설명 문장만 번역하고 인증 번호 표는 원문 (사용자 요청)
        return False, f"적합성 선언서 '{dm.group(0)}' → 제목·설명 문장만 번역"
    cm = CERT_DOC_RE.search(head_title)
    if cm and not CERT_SECTION_RE.search(head_title):
        # 인증서·성적서·적합성 선언서: 문장이 많아도 번역하지 않는다 (사용자 요청: 성적서는 통째로 원문 유지)
        return False, f"인증서/성적서 '{cm.group(0)}' → 번역 제외(원문 유지)"
    body_hits = [m.group(0) for m in (rx.search(text_all) for rx in CERT_BODY_RES) if m]
    if len(body_hits) >= 2 and not is_toc_page(units):
        return False, f"인증서/성적서 '{body_hits[0]}' → 번역 제외(원문 유지)"
    # 제조사 카탈로그 데이터시트(제목에 키워드가 없음): 'Technical data' 표 제목과 다른 데이터시트 절 제목
    # ('Technical features', 'Accessories', 'Solenoid operators', 'Dimensions')이 함께 있고 문장 위주가 아닌 쪽
    heads = [u.text.strip().rstrip(":").lower() for u in units if len(u.text) <= 40 and u.cell is None]
    cat_heads = {h for h in heads if re.fullmatch(r"technical data|technical features|accessories|dimensions(?: in mm)?|"
                                                    r"ordering (?:data|information)|solenoid operators|options|materials?", h)}
    # (매뉴얼 쪽의 'Options' + 'Material' 같은 조합은 해당 없음: 'Technical data' 또는 'Solenoid operators'+'Accessories')
    if ((("technical data" in cat_heads and len(cat_heads) >= 2)
         or {"solenoid operators", "accessories"} <= cat_heads) and not is_prose_page(units)):
        return False, f"제외 문서 제목 '{sorted(cat_heads)[0]}' (제조사 카탈로그 데이터시트: technical data)"
    m = EXCLUDE_TITLE_RE.search(title)
    if m and not re.search(r"contents|목차", title, re.I):
        numbered = [u for u in units if re.match(r"^\s*\d{1,2}(?:\.\d{1,2})+\.?\s+[A-Za-z]", u.text) or
                    re.match(r"^\s*\d{1,2}\.?\s+[A-Z][A-Za-z]", u.text)]
        body = [u for u in units if not re.fullmatch(r"[\W\d]*(?:page\s*\d+\s*of\s*\d+|rev\.?\s*[\d.]+)?[\W\d]*", u.text, re.I)]
        if (3 <= len(numbered) and len(numbered) >= 0.6 * len(body) and len(body) <= 25
                and all(u.cell is None for u in units) and drawings_count < 80):
            # 장 첫 쪽의 하위 항목 목록('12. TECHNICAL DATA SHEETS' / '12.1 Steam Data Chart' / '12.2 Layout Sheets' …):
            # 데이터시트 자체가 아니라 매뉴얼의 장 제목 쪽 → 다른 장 제목처럼 번역
            return True, f"장 제목·항목 목록 쪽 (제목에 '{m.group(0)}')"
        if is_prose_page(units):
            return True, f"제목에 '{m.group(0)}'가 있으나 문장 위주 페이지라 번역"
        if (units and len(units) <= 45 and drawings_count < 80
                and re.search(r"drawing|diagram|P\s*&\s*I|schematic|plan\b", m.group(0), re.I)
                and sum(1 for u in units if u.cell is not None) < 0.3 * len(units)):
            # 매뉴얼 부록의 표지 쪽('13.2 Dimensional drawing' 제목만 있는 쪽), 그림(사진)으로 넣은 배선도와
            # 설명·범례가 있는 쪽: 선으로 그린 도면이 아니다 → 다른 매뉴얼 쪽처럼 번역 (그림 속 글자는 그대로)
            return True, f"제목에 '{m.group(0)}'가 있으나 선 도면이 아닌 설명/표지 쪽이라 번역"
        return False, f"제외 문서 제목 '{m.group(0)}'"
    if units and not is_prose_page(units):
        # 양식형 데이터시트: 글이 거의 다 표 칸 안에 있고, 제목 칸(페이지 아래 표제란 포함)에 제외 키워드가 있음
        in_cells = sum(1 for u in units if u.cell is not None)
        # 표 밖에 설명 문장(8낱말 이상)이 있으면 매뉴얼 쪽의 작은 사양표다 ('Technical data' 표 + Note 문단) → 번역
        prose_out = any(u.cell is None and len(re.findall(r"[A-Za-z]{2,}", u.text)) >= 8 for u in units)
        if len(units) >= 30 and in_cells >= 0.7 * len(units):
            sizes = sorted(u.size for u in units if u.size)
            med = sizes[len(sizes) // 2] if sizes else 10
            for u in units:
                if len(u.text) <= 60:
                    m = EXCLUDE_TITLE_RE.search(REFERENCE_RE.sub(" ", u.text))
                    # 표제처럼 보이는 글만 (대문자/굵게/큰 글자). 표의 한 행 이름('Wiring Diagram | 도면번호')은 제외
                    caps = bool(m) and m.group(0).isupper()  # 'INSTRUMENT SPECIFICATION' (뒤에 부제가 붙어도 인정)
                    if m and (caps or u.bold or u.size >= med * 1.12) and len(m.group(0)) >= 0.35 * len(u.text.strip()):
                        # 매뉴얼 쪽 안의 작은 사양표('Technical data' 표 + 설명 Note 문단)는 번역한다.
                        # 인증서·부품 목록·데이터시트 양식은 설명문이 있어도 원문 유지
                        if prose_out and re.fullmatch(r"(?i)technical\s+data|specifications?|technical\s+specifications?",
                                                      m.group(0).strip()):
                            continue
                        return False, f"데이터시트/양식 페이지 (표제 '{m.group(0)}')"
        # 표제가 글자로 남아 있지 않은 양식(제목이 그림/윤곽선): 표 칸 안의 항목 이름이 거의 다 대문자 낱말이면
        # 데이터시트 양식으로 본다 (예: 전동기 DATA SHEET 의 'ENCLOSURE', 'COOLING METHOD' …)
        if len(units) >= 30 and in_cells >= 0.7 * len(units):
            labels = [u.text for u in units if re.search(r"[A-Za-z]{3,}", u.text) and not re.search(r"\d", u.text)]
            if len(labels) >= 25 and sum(1 for t in labels if t.isupper()) >= 0.85 * len(labels):
                return False, "데이터시트/양식 페이지 (표 칸의 대문자 항목 위주)"
        for u in units:
            if len(u.text) <= 40 and DIAGRAM_NO_RE.search(u.text):
                return False, "회로도/도면 페이지 (표제란 'Circuit Diagram Number')"
        # 도면/데이터시트의 표제란: 페이지 어디에 있든, 짧은 글이 거의 제외 키워드로만 이루어져 있으면 제목으로 본다
        # (예: 오른쪽 아래 표제란의 'DIMENSIONAL DRAWING FOR …'). 그림 설명문('Figure 3: Wiring diagram for …')은 제외
        for u in units:
            if len(u.text) <= 60 and not re.match(r"\s*(?:fig(?:ure)?\.?|table|see|refer)\b", u.text, re.I):
                t = REFERENCE_RE.sub(" ", u.text)
                m = EXCLUDE_TITLE_RE.search(t)
                # 표제란 글은 보통 대문자. 표의 한 행 이름('Wiring Diagram | 도면번호')은 제목이 아니다
                if m and m.group(0).isupper() and len(m.group(0)) >= 0.35 * len(u.text.strip()) and re.search(
                        r"drawing|diagram|arrangement|P\s*&\s*I\s*D|PFD|hook", m.group(0), re.I):
                    return False, f"도면 페이지 (표제 '{m.group(0)}')"
        if drawings_count > 1500:
            avg = sum(len(u.text) for u in units) / len(units)
            short = sum(1 for u in units if len(u.text.split()) <= 4)
            # 영어 문장(8단어 이상)이 3개 이상이면 그림이 많은 설명 페이지 → 번역
            prose = sum(1 for u in units if len(re.findall(r"[A-Za-z]{2,}", u.text)) >= 8)
            if avg < 14 or (short >= 0.5 * len(units) and prose < 3):
                return False, "도면/다이어그램으로 판단(선 많고 짧은 라벨 위주)"
    return True, ""
