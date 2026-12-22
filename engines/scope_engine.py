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
    # 제어 설정값·계측점·전기 부하 목록 (Siemens 'SETTING LIST', 'MEASURING POINTS LIST', 'LIST OF ELECTRICAL CONSUMERS')
    r"setting\s+list", r"measuring\s+points?\s+list", r"list\s+of\s+measuring\s+points", r"list\s+of\s+(?:electrical\s+)?consumers",
    r"consumers?\s+list",
    # 계통 개략도 ('GUARANTEE TEST SCHEME'): 그림 라벨은 원문, 위·아래 설명 문장만 번역 (DS_PROSE_REASON_RE)
    r"(?:test|flow|piping|steam|oil|control|measuring)(?:\s|\s\|\s)+scheme\b",  # (두 줄 제목 'GUARANTEE TEST | SCHEME')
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


def _small_cell(u, page) -> bool:
    """표 칸 안의 글인가. 쪽 전체를 두른 큰 틀(쪽의 25% 이상)은 표 칸으로 보지 않는다
    (스캔 부품 목록 'Parts List: Lever Hoist K-V Type' 제목이 쪽 테두리 칸 안에 있다고 제목에서 빠져
    부품 목록이 번역되던 문제 - STG 0008-0010)"""
    c = getattr(u, "cell", None)
    if c is None:
        return False
    try:
        import pymupdf as fitz
        return abs(fitz.Rect(c)) < 0.25 * abs(page.rect)
    except Exception:  # noqa: BLE001
        return True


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
             and not re.match(r"^\s*[•●▪■◦○‣·*\-–—]\s", u.text) and not _small_cell(u, page)]
    return " | ".join(u.text for u in cands)


# "P&ID No. 0061", "Drawing No. xxx", "refer to Datasheet ..." 같은 참조 표현은 제목 판단에서 제외
REFERENCE_RE = re.compile(
    r"(?:P\s*&\s*I\s*D|PFD|drawing|document|doc\.?|data\s*sheet|datasheet|diagram)\s*(?:no\.?|number|nr\.?|#)\s*[:\w./-]*"
    r"|(?:refer(?:red)?\s+to|see|according\s+to|as\s+per|per)\s+(?:the\s+)?[^|]{0,60}",
    re.I)


def _sentence_like(u) -> bool:
    """8낱말 이상 문장. 스캔(OCR) 글은 표의 여러 칸이 한 줄로 읽혀('1/4 NPT 2/2 NC 0 ... 12 Without Ex II 2 GD')
    낱말 수만 많은 경우가 있다 → 글자 낱말이 60% 이상일 때만 문장으로 센다
    (0009 Start-up burner IMI 솔레노이드 밸브 스캔 기술자료표 p.111 이 '문장 위주 쪽'으로 오판돼 칸이 들쭉날쭉 번역되던 문제)"""
    toks = u.text.split()
    if len(toks) < 8 or u.rotated:
        return False
    if not getattr(u, "ocr", False):
        return True
    return sum(1 for t in toks if re.fullmatch(r"\(?[A-Za-z][A-Za-z'’-]*[,.;:)]?", t)) >= 0.6 * len(toks)


def is_prose_page(units: list[Unit]) -> bool:
    """문장(8단어 이상) 위주의 페이지 = O&M 설명/절차 페이지."""
    body = [u for u in units if u.kind == "text" and u.cell is None]
    if len(body) < 3:
        return False
    prose = [u for u in body if _sentence_like(u)]
    # 표 칸이 대부분인 페이지(데이터시트)는 표 밖의 몇 문장만으로 '문장 위주'라고 보지 않는다
    if len(prose) >= 3 and len(prose) / len(body) >= 0.3 and len(prose) >= 0.1 * len(units):
        return True
    # '항목 이름 | 설명' 두 칸 배치의 매뉴얼 쪽('CE mark | The device meets …'): 설명 문장이 표 칸 안에 있다 →
    # 칸 안 문장까지 세어 문장이 많으면 매뉴얼 본문 (데이터시트·인증서 양식은 13% 이하, 이런 쪽은 20% 이상)
    prose_all = [u for u in units if u.kind == "text" and _sentence_like(u)]
    return len(prose_all) >= 8 and len(prose_all) >= 0.2 * len(units)


TOC_LINE_RE = re.compile(r"(?:[.·…]\s*){4,}\s*\d*\s*$")


def is_toc_page(units: list[Unit]) -> bool:
    """점선(......) 줄이 여러 개 = 목차 페이지 (목차 안의 'DATA', 'DRAWING' 같은 제목으로 제외하지 않도록)."""
    ms = [m for m in (TOC_LINE_RE.search(u.text) for u in units) if m]
    n = len(ms)
    n_num = sum(1 for m in ms if re.search(r"\d", m.group(0)))
    # 글이 많은 쪽인데 점선 줄 끝에 쪽 번호가 거의 없으면 목차가 아니다 (Rittal 다국어 설명서 윤곽선 쪽:
    # OCR 이 단 사이 빈칸을 '........' 로 읽어 목차로 오판 → 줄마다 따로 번역되던 문제 - STG 0008-0010)
    if len(units) > 80 and n_num < 0.3 * n:
        n = 0
    if n >= 4 or (units and n >= 0.3 * len(units) and n >= 2):
        return True
    # 점선 없이 'Page 37' 로 쪽 번호를 적은 목차 (FHS 0057 p.2633 기어 감속기 매뉴얼: '2.2. TECHNICAL DATA … Page 25'
    # 의 'TECHNICAL DATA' 때문에 데이터시트로 오판해 목차 한 쪽이 통째로 번역되지 않았다)
    pg = sum(1 for u in units if TOC_PAGE_REF_RE.search(u.text))
    num = sum(1 for u in units if re.match(r"^\s*\d{1,2}(?:\.\d{1,2})*\.?\s+[A-Za-z]", u.text))
    return bool(units) and pg >= 6 and num >= 4 and pg + num >= 0.5 * len(units)


TOC_PAGE_REF_RE = re.compile(r"(?i)(?:^|\s)(?:page|pag\.|p\.)\s*\d{1,3}\s*$")


# 표지 / 문서 송부 양식 / 문서 목록에 나오는 항목 이름 (데이터시트 양식에는 잘 나오지 않는 것들)
COVER_MARKERS = [re.compile(p, re.I) for p in (
    r"job\s*title", r"job\s*no", r"p\.?\s*o\.?\s*no", r"doc(?:ument)?\.?\s*no", r"item\s*no", r"\bvendor\b", r"\bowner\b",
    r"document\s+(?:code|type|status|title)", r"customer\s+code", r"\bsubject\s*:", r"\bproject\s*:", r"\bcustomer\s*:",
    r"revision\s+remarks", r"checked\s+by", r"approved\s+by", r"vendor'?s\s+document", r"transmittal",
    r"approved\s+as\s+noted|returned\s+for\s+correction", r"contractor\s+job\s+no",
)]
INDEX_PAGE_RE = re.compile(
    r"table\s+of\s+contents|document\s+list|list\s+of\s+documents|description\s+of\s+document|index\s+of\s+documents", re.I)


APPENDIX_COVER_RE = re.compile(r"(?i)(?:appendix|annex|attachment|anhang)\s+[A-Z0-9]{1,3}\.?$")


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
    # 부록 표지('Appendix D' + 'Valve Catalogue' 두 줄뿐인 간지): 제목의 'Catalogue' 때문에 카탈로그로 보면 부록 A~C
    # 표지는 '부록 A' 로 번역되고 D·E 표지만 영어로 남는다 (0009 92·145쪽)
    if (len(units) <= 25 and any(APPENDIX_COVER_RE.match(u.text.strip()) for u in units)
            and not any(len(re.findall(r"\b[a-z]{2,}\b", u.text)) >= 6 for u in units)):
        return "부록 표지 페이지"
    # 문서 목록 제목('Document List')이 쪽 위쪽에 있고 아래에 'Page | Description of Document' 목록이 이어지는 쪽:
    # 문서마다 Tag 번호가 줄줄이 달려 글 조각이 많아도 문서 목록이다 (0045 rev.1 5~6쪽 - 문서 제목의 'data sheets'
    # 때문에 데이터시트로 보아 목록 전체가 영어로 남던 문제)
    H = page.rect.height
    heads = [u for u in units if len(u.text) <= 60 and INDEX_PAGE_RE.search(u.text) and u.rect.y0 <= page.rect.y0 + 0.3 * H]
    if heads and len(units) <= 200:
        sizes = sorted(u.size for u in units if u.size)
        med = sizes[len(sizes) // 2] if sizes else 10.0
        if any(u.size >= med - 0.3 for u in heads) and not any(
                len(re.findall(r"\b[a-z]{3,}\b", u.text)) >= 8 for u in units):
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
    r"test\s+report|inspection\s+report|inspection\s+and\s+test\s+record|test\s+record|"  # (ABB 'INSPECTION AND TEST RECORD' 스캔 성적서 - STG 0008-0010)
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
# 용어집·약어표 쪽 제목 (용어 이름 'Certificate of …' 이 제목 근처에 있어도 인증서로 보지 않는다)
GLOSSARY_TITLE_RE = re.compile(r"\b(?:glossary|terms\s+and\s+definitions|definitions|(?:list\s+of\s+)?abbreviations|"
                               r"begriffe|glossar)\b", re.I)
CERT_SECTION_RE = re.compile(r"certificates?\s+(?:and|&)\s+approvals|approvals\s+and\s+certificates", re.I)

KEPT_TITLE_REASONS = ("제외 문서 제목", "데이터시트/양식", "도면", "인증서/성적서", "적합성 선언서", "그래프")

# CAD 도면·리스트 양식의 아래쪽 표제란 항목 ('Document title / Doc. number / Sheet / Worked by / Checked by …'):
# P&ID·Setting list·Measuring points list·제어 구성도 같은 쪽은 표제란에만 문서 이름이 있어 제목 키워드로 못 잡는다
TITLE_BLOCK_RES = [re.compile(p, re.I) for p in (
    r"document\s+title", r"\bdoc(?:ument)?\.?\s*(?:no\b|number)|sheet\s+no\b", r"\bsheets\b|next\s+(?:sheet|page)",
    r"worked\s+by|\bdrawn\b|created\s+by", r"checked\s+by|\bapproved\b", r"machine\s+(?:no\b|type)", r"\bformat\b",
    r"\brev\.")]
# ('Created By / Next Page / Machine type': C.C. Jensen 결선도 표제란 - STG 0008-0010 845~862쪽)

_NUM_RE = re.compile(r"[-+]?\d+(?:[.,]\d+)?")


def _num(s: str):
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return None


def _axis_runs(ticks: list, pos) -> list:
    """같은 줄(세로축은 같은 x, 가로축은 같은 y)의 숫자 눈금 중 '값이 일정하게 늘거나 줄고, 간격도 일정한'
    연속 5개 이상 묶음들. ticks: (값, 좌표, 단어 사각형)"""
    ticks = sorted(ticks, key=lambda t: pos(t))
    runs, cur = [], ticks[:1]
    for t in ticks[1:]:
        if len(cur) >= 2:
            dv0, dp0 = cur[-1][0] - cur[-2][0], pos(cur[-1]) - pos(cur[-2])
            dv, dp = t[0] - cur[-1][0], pos(t) - pos(cur[-1])
            if dv0 != 0 and abs(dv - dv0) <= 0.01 * abs(dv0) and dp0 > 0 and abs(dp - dp0) <= 0.12 * dp0:
                cur.append(t)
                continue
            if len(cur) >= 5:
                runs.append(cur)
            cur = [cur[-1], t]
        else:
            dv, dp = (t[0] - cur[-1][0], pos(t) - pos(cur[-1])) if cur else (0, 0)
            cur = cur + [t] if (cur and dv != 0 and dp > 2) else [t]
    if len(cur) >= 5:
        runs.append(cur)
    return runs


def graph_regions(page) -> list:
    """그래프(축 눈금이 있는 선 그래프·곡선도)의 영역 목록 [fitz.Rect].
    세로축 눈금(같은 x 에 등간격 등차 숫자 5개 이상)과 가로축 눈금(같은 y 에 등간격 등차 숫자 5개 이상)이
    축 모서리에서 만나면 그래프로 본다. 영역은 축 이름(세로로 쓴 축 제목, 가로축 아래 축 제목)까지 넓힌다."""
    import pymupdf as fitz
    try:
        words = page.get_text("words")
    except Exception:  # noqa: BLE001
        return []
    ticks = []
    for w in words:
        t = w[4].strip()
        if len(t) <= 8 and _NUM_RE.fullmatch(t):
            v = _num(t)
            if v is not None and (w[3] - w[1]) < 20 and (w[2] - w[0]) < 60:
                ticks.append((v, fitz.Rect(w[:4])))
    if len(ticks) < 10:
        return []
    lines: dict = {}  # (블록, 줄) → [사각형, 영문 낱말 수, 글]
    for w in words:
        k = (w[5], w[6])
        if k not in lines:
            lines[k] = [fitz.Rect(w[:4]), 0, ""]
        else:
            lines[k][0] |= fitz.Rect(w[:4])
        lines[k][1] += 1 if re.search(r"[A-Za-z]{2,}", w[4]) else 0
        lines[k][2] += " " + w[4]
    vruns, hruns = [], []
    def _clusters(items, key, tol):
        # 좌표가 조금씩 다른 눈금(오른쪽 맞춤이 1~4pt 어긋남)도 한 줄로: 가까운 값끼리 이어 묶는다
        items = sorted(items, key=key)
        out, cur = [], []
        for it in items:
            if cur and key(it) - key(cur[-1]) > tol:
                out.append(cur)
                cur = []
            cur.append(it)
        if cur:
            out.append(cur)
        return out
    for g in _clusters(ticks, lambda t: t[1].x1, 2.5):
        vruns.extend(_axis_runs(g, lambda t: (t[1].y0 + t[1].y1) / 2))
    for g in _clusters(ticks, lambda t: t[1].y1, 2.0):
        hruns.extend(_axis_runs(g, lambda t: (t[1].x0 + t[1].x1) / 2))
    regs = []
    for vr in vruns:
        vx0 = min(t[1].x0 for t in vr)
        vx1 = max(t[1].x1 for t in vr)
        vy0 = min(t[1].y0 for t in vr)
        vy1 = max(t[1].y1 for t in vr)
        step = (vy1 - vy0) / max(len(vr) - 1, 1)
        for hr in hruns:
            hx0 = min(t[1].x0 for t in hr)
            hx1 = max(t[1].x1 for t in hr)
            hy0 = min(t[1].y0 for t in hr)
            hy1 = max(t[1].y1 for t in hr)
            # 축 모서리: 가로축 눈금은 세로축 눈금 맨 아래 근처(아래쪽), 세로축 눈금 오른쪽에서 시작
            if not (vy1 - 4 <= hy0 <= vy1 + 2 * step + 10 and vx1 - 15 <= hx0 <= vx1 + 3 * step + 40):
                continue
            sz = max(hy1 - hy0, 8.0)
            base = fitz.Rect(vx0, vy0, hx1, hy1)
            ticks_box = fitz.Rect(base.x0 - 3.5 * sz, base.y0 - 0.6 * sz, base.x1 + 1.5 * sz, base.y1 + 2.6 * sz)
            # 눈금 바로 위·아래의 짧은 줄(낱말 4개 이하, 문장 끝 부호 없음)은 축 이름·단위·둘째 축 눈금이다:
            # 세로축 위 '∆T in K', 가로축 아래 '3 4 5 … 10 in' 다음 'Extension neck / lagging length'.
            # 'Notes: Area A for continuous operation' 같은 문장은 들어오지 않는다
            for ln in sorted(lines.values(), key=lambda q: q[0].y0):
                r, n_alpha, txt = ln
                short = n_alpha <= 4 and not re.search(r"[.!?]\s*$", txt)
                if not short or r.height > 3 * sz:
                    continue
                if (r.y1 <= ticks_box.y0 + 0.5 * sz and ticks_box.y0 - r.y1 <= 2.5 * sz
                        and vx0 - 4 * sz <= r.x0 <= vx1 + 8 * sz):
                    ticks_box.y0 = r.y0 - 0.3 * sz
            for ln in sorted(lines.values(), key=lambda q: q[0].y0):
                r, n_alpha, txt = ln
                short = n_alpha <= 4 and not re.search(r"[.!?]\s*$", txt)
                if not short or r.height > 3 * sz:
                    continue
                if (r.y0 >= ticks_box.y1 - 0.5 * sz and r.y0 - ticks_box.y1 <= 1.0 * sz
                        and r.x0 < hx1 and r.x1 > hx0):
                    ticks_box.y1 = r.y1 + 0.3 * sz
            lim = base + (-0.2 * base.width - 20, -0.2 * base.height - 20, 0.2 * base.width + 20, 0.2 * base.height + 20)
            # 그래프 틀·격자·곡선·범례 선(그림 선)까지 넓힌다: 축 눈금 밖의 범례('Process temperature')·
            # 단위 이름('∆T in K')·둘째 가로축('3 4 5 … 10 in')도 그래프의 일부. 쪽 테두리처럼 훨씬 큰 선은 제외
            try:
                for d in page.get_drawings():
                    r = fitz.Rect(d.get("rect") or (0, 0, 0, 0))
                    if r.is_empty and r.width == 0 and r.height == 0:
                        continue
                    if r in lim and r.intersects(base + (-sz, -sz, sz, sz)):
                        base |= r
            except Exception:  # noqa: BLE001
                pass
            # (축 이름 여백은 눈금 상자에만. 선 상자는 조금만 넓혀 그래프 바로 아래 'Notes:' 문장이 들어오지 않게)
            regs.append((ticks_box | (base + (-0.5 * sz, -0.5 * sz, 0.5 * sz, 0.5 * sz))) & page.rect)
            break
    return regs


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
        # 앞 쪽 사유('제외 문서 제목 'Data Sheet'')를 함께 적는다: 데이터시트 묶음이면 앞뒤 쪽처럼 표 밖 설명 문장은
        # 번역된다 (Weigel 계기 데이터시트 3쪽 중 설명이 가장 많은 가운데 쪽만 통째 영어로 남던 문제 - STG 0008-0010)
        tail = wa.split(" → ")[0]
        scopes[p] = (False, f"앞뒤 쪽이 모두 원문 유지(데이터시트/도면: {tail}) → 같은 문서의 쪽으로 보고 원문 유지")
    # 양식형 데이터시트의 다음 쪽(제목 없이 표 칸만 이어지는 2쪽: 전동기 SPECIFICATION SHEET 2/2):
    # 바로 앞 쪽이 양식형 데이터시트이고 이 쪽도 글 대부분이 표 칸 안이면 같은 데이터시트 (설명 문장만 번역)
    for p in pages:
        ok, why = before.get(p, (True, ""))
        if not ok or why or (p - 1) not in have:
            continue
        oa, wa = before.get(p - 1, (True, ""))
        if oa or not wa.startswith("데이터시트/양식 페이지") or re.search(r"(?i)certificat|인증|성적", wa):
            continue  # (인증서 양식 다음의 치수 쪽은 같은 데이터시트가 아니다)
        us = [u for u in units_by_page.get(p, []) if not (u.scope_keep or "").startswith("글머리 기호")]
        if len(us) < 20 or is_toc_page(us):
            continue
        # (아래쪽 각주 설명 '*1 For argument's sake …' 이 길어 문장 위주로 보여도: 문장은 데이터시트 설명문 규칙으로 번역)
        cells = sum(1 for u in us if u.cell is not None)
        if cells >= 0.6 * len(us) or (cells >= 15 and min((u.rect.y0 for u in us if u.cell is not None), default=1e9)
                                       <= min(u.rect.y0 for u in us) + 30):
            scopes[p] = (False, re.sub(r"\s*→.*$", "", wa) + " (다음 쪽, 같은 양식)")
    # 그래프 문서 사이의 쪽들 (최대 4쪽): 그림으로 넣은 그래프('START UP CURVES' 기동 곡선 이미지)와
    # 설명 쪽('General notes')은 글자 눈금이 없어 그래프로 못 잡는다 → 앞뒤가 모두 그래프 쪽이면 같은 그래프 문서
    i = 0
    while i < len(pages):
        p = pages[i]
        j = i
        while j < len(pages) and pages[j] == p + (j - i) and before.get(pages[j], (True, "")) == (True, ""):
            j += 1
        run = pages[i:j]
        if run and len(run) <= 4 and (p - 1) in have and (run[-1] + 1) in have:
            (oa, wa), (ob, wb) = before.get(p - 1, (True, "")), before.get(run[-1] + 1, (True, ""))
            if not oa and not ob and wa.startswith("그래프") and wb.startswith("그래프"):
                for q in run:
                    us = [u for u in units_by_page.get(q, []) if not (u.scope_keep or "").startswith("글머리 기호")]
                    if us and (is_prose_page(us) or is_toc_page(us)):
                        break
                else:
                    for q in run:
                        scopes[q] = (False, "그래프 문서의 쪽 (앞뒤 쪽이 그래프) → 설명 문장만 번역")
        i = max(j, i + 1)


def large_brochure_page(page) -> bool:
    """A3 이상 큰 쪽이지만 도면이 아니라 A4 두 쪽을 펼쳐 붙인 제조사 카탈로그·브로슈어
    (0009 95~100쪽 FLOWBUS EPR 액추에이터, 119·559쪽 HKC APL 리밋 스위치 박스: 설명 문단이 많다).
    설명 문장 줄(소문자 낱말 6개 이상)이 10줄 이상이면 브로슈어. 도면·P&ID 는 이런 줄이 거의 없다."""
    try:
        n = 0
        for b in page.get_text("dict")["blocks"]:
            for ln in b.get("lines", []):
                t = " ".join(sp["text"] for sp in ln["spans"])
                if len(re.findall(r"\b[a-z]{2,}\b", t)) >= 6:
                    n += 1
        if n < 10:
            return False
        # 도면 표제란 낱말(DWG NO·SCALE·DRAWN·CHECKED·APPROVED…)이 5가지 이상이면 설명 문단('GENERAL NOTES')이 많아도
        # 도면이다 (STG 0008-0010 1828쪽 A1 P&ID 가 브로슈어로 보여 배관 라벨 하나하나가 번역되던 문제)
        # (표제란 글이 그림·깨진 글꼴이라 낱말이 적은 P&ID 는 'P&ID' 글자와 3가지 이상으로)
        t = page.get_text()
        tb = sum(1 for rx in DRAWING_TB_RES if rx.search(t))
        return not (tb >= 5 or (tb >= 3 and re.search(r"\bP\s?&\s?I\s?D\b|\bP&I\s+diagram", t)))
    except Exception:  # noqa: BLE001
        return False


# 도면 표제란 낱말 (A1·A2 GA 도면·P&ID 의 표제란에는 거의 다 있다)
# (이름을 따로 둔다: 같은 이름이면 위 쪽 아래 표제란 낱말 목록을 덮어써 page_scope 판단이 바뀐다)
DRAWING_TB_RES = [re.compile(r) for r in (
    r"\bDWG\.?\s*NO\b|\bDRAWING\s+(?:NO|NUMBER)\b|\bDRAWING\s+TITLE\b", r"\bSCALE\b", r"\bDRAWN\b",
    r"\bCHECKED\b", r"\bAPPROVED\b", r"\bSHEET\b", r"\bREV(?:ISION)?\b", r"\bPROJECT\b",
    r"\b(?:Drawn|Checked|Approved|Scale|Sheet)\b", r"\bBearbeiter\b|\bGepr[üu]ft\b|\bMa[ßs]stab\b")]


def catalog_spread_page(page) -> bool:
    """A3(A4 두 쪽) 크기이고 도면 표제란이 전혀 없는 쪽 = 제조사 카탈로그 펼침면 (0009 94·101~103쪽 FLOWBUS
    Technical Data, 118~121·558~561쪽 HKC APL, 134쪽 DKM 밸브). 실제 GA 도면(0009 39~57쪽, A1)은 표제란 낱말이
    10가지 모두 있다. 펼침면은 보통 쪽처럼 판단한다 (치수도·수치표는 그 판단대로 원문, 카탈로그면 제목·설명 번역)."""
    try:
        if abs(page.rect) > A4_AREA * 2.4:
            return False
        t = page.get_text()
        if len(re.findall(r"[A-Za-z]{3,}", t)) < 15:
            return False
        return sum(1 for rx in DRAWING_TB_RES if rx.search(t)) == 0
    except Exception:  # noqa: BLE001
        return False


def large_drawing_page(page) -> bool:
    """A3 이상 큰 쪽을 도면으로 볼 것인가 (브로슈어·카탈로그 펼침면은 아니다)"""
    return abs(page.rect) > A4_AREA * 1.6 and not large_brochure_page(page) and not catalog_spread_page(page)


def _kw_in_phrase(title: str, m) -> bool:
    """'certificate' 가 문구 끝에 붙은 절 제목·문장('Non-hazardous area and Ex d + DIP certificates',
    'Length and version depend on temperature and certificate:')이면 인증서 문서 제목이 아니다
    (Endress+Hauser 기술 자료 쪽이 통째로 원문으로 남던 문제 - 0045_1 332·338쪽). 앞에 낱말이 3개 이상이거나 그 줄 낱말이 6개 이상이면 문구 속 낱말."""
    if not re.search(r"(?i)certific|zertifikat|zeugnis", m.group(0)):
        return False
    seg_start = title.rfind(" | ", 0, m.start())
    seg_end = title.find(" | ", m.end())
    seg = title[seg_start + 3 if seg_start >= 0 else 0:seg_end if seg_end >= 0 else len(title)]
    prefix = title[seg_start + 3 if seg_start >= 0 else 0:m.start()]
    # ('(Ex ia certificates see Seite 30, "Certificates")' 처럼 낱말이 많은 줄도 문구 속)
    return (len(re.findall(r"[A-Za-z]{2,}", prefix)) >= 3 or len(re.findall(r"[A-Za-z]{2,}", seg)) >= 6
            or seg.lstrip().startswith("("))  # 괄호 안 참조 '(Ex ia certificates see …)'



def page_scope(page, units: list[Unit], drawings_count: int) -> tuple[bool, str]:
    """(번역 여부, 사유)"""
    # 떼어 낸 글머리 기호/번호(원문 유지 문구로만 남긴 것)는 쪽 판단에 넣지 않는다 (짧은 라벨로 세면 도면으로 오판)
    units = [u for u in units if not (u.scope_keep or "").startswith("글머리 기호")]
    area = abs(page.rect)
    if large_drawing_page(page):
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
    # 그림을 OCR 한 작은 라벨(도면 그림 속 글자)은 제목·문장 위주 판단에서 뺀다: 수가 많으면 글자 크기 중앙값이
    # 작아져 본문 줄('Refractory - General Arrangement VP-…')이 제목으로 잡히고 문장 비율도 낮아진다
    units_t = [u for u in units if getattr(u, "source", "") != "ocr-image"] or units
    # 단, 쪽 본문이 통째로 그림(스캔한 도면·안전 지침 시트)이고 텍스트층은 머리말·꼬리말뿐이면 그림 글을 빼지 않는다
    # (빼면 머리말만 보고 '번역' 으로 판단해 도면 시트의 회전 글·작은 라벨까지 번역되어 겹침 - Minebea PR 6130 EN-48~50)
    if units_t is not units:
        _H = page.rect.height
        _body = [u for u in units_t if page.rect.y0 + 0.08 * _H < u.rect.y0 and u.rect.y1 < page.rect.y1 - 0.08 * _H]
        if len(_body) < 2:
            units_t = units
    title = REFERENCE_RE.sub(" ", page_title_text(page, units_t))
    head_title = " | ".join(title.split(" | ")[:3])  # 맨 위 제목 몇 줄만 ('Glossary' 쪽의 용어 'Certificate of …' 제외)
    dm = DOC_CONF_RE.search(head_title)
    if dm:
        # 적합성 선언서: 인증서·성적서처럼 통째 원문이 아니라, 제목·설명 문장만 번역하고 인증 번호 표는 원문 (사용자 요청)
        return False, f"적합성 선언서 '{dm.group(0)}' → 제목·설명 문장만 번역"
    cm = next((x for x in CERT_DOC_RE.finditer(head_title) if not _kw_in_phrase(head_title, x)), None)
    if not cm:
        # 맨 위 띠의 대문자 양식 제목('INSPECTION AND TEST RECORD'): 성적서 양식은 제목이 본문 글자와 같은 크기라
        # 위 제목 후보에 들지 않는다 (ABB 발전기 시험 성적서 스캔 쪽이 번역돼 칸·서명란이 깨지던 문제 - STG 0008-0010)
        band = page.rect.y0 + 0.1 * page.rect.height
        for u in units:
            t = (u.text or "").strip()
            if u.rect.y1 <= band and 8 <= len(t) <= 60 and t.upper() == t and re.search(r"[A-Z]{4}", t):
                cm = CERT_DOC_RE.search(t)
                if cm:
                    break
    if cm and not CERT_SECTION_RE.search(head_title) and not GLOSSARY_TITLE_RE.search(head_title):
        # (용어집 쪽: 제목 'Glossary' 아래 첫 용어가 'Certificate of decontamination' 이어도 인증서가 아니다 - KSB 0045 9쪽)
        # 인증서·성적서·적합성 선언서: 문장이 많아도 번역하지 않는다 (사용자 요청: 성적서는 통째로 원문 유지)
        return False, f"인증서/성적서 '{cm.group(0)}' → 번역 제외(원문 유지)"
    body_hits = [m.group(0) for m in (rx.search(text_all) for rx in CERT_BODY_RES) if m]
    if len(body_hits) >= 2 and not is_toc_page(units):
        return False, f"인증서/성적서 '{body_hits[0]}' → 번역 제외(원문 유지)"
    prose_page = is_prose_page(units_t)
    if not prose_page and sum(abs(r) for r in graph_regions(page)) >= 0.3 * abs(page.rect):
        # 그래프 쪽(운전 범위·기동 곡선·압력 선도 - 그래프가 쪽의 30% 이상): 그래프 자체(제목·축·곡선 라벨)는 원문,
        # 아래 Notes 설명 문장만 번역. (매뉴얼 쪽 안의 작은 그래프는 쪽 판단은 그대로 두고 그래프 영역만 원문 유지)
        return False, "그래프 페이지 (축 눈금) → 설명 문장만 번역"
    H = page.rect.height
    # 돌린 쪽(Rotate 90°: C.C. Jensen 결선도)은 글 상자가 돌리기 전 좌표라 보이는 쪽 기준으로 바꿔 아래쪽을 본다
    rm = page.rotation_matrix if page.rotation else None
    foot = " | ".join(u.text for u in units
                      if (u.rect * rm if rm is not None else u.rect).y0 >= page.rect.y0 + 0.78 * H)
    tb = [rx.pattern for rx in TITLE_BLOCK_RES if rx.search(foot)]
    if len(tb) >= 5 and not prose_page:
        # CAD 도면·리스트 표제란(Document title / Doc. number / Sheet / Worked by / Checked by / Machine No.)
        return False, "도면/리스트 페이지 (아래쪽 표제란 'Document title / Sheet …')"
    # 제조사 카탈로그 데이터시트(제목에 키워드가 없음): 'Technical data' 표 제목과 다른 데이터시트 절 제목
    # ('Technical features', 'Accessories', 'Solenoid operators', 'Dimensions')이 함께 있고 문장 위주가 아닌 쪽
    heads = [u.text.strip().rstrip(":").lower() for u in units if len(u.text) <= 40 and u.cell is None]
    cat_heads = {h for h in heads if re.fullmatch(r"technical data|technical features|accessories|dimensions(?: in mm)?|"
                                                    r"ordering (?:data|information)|solenoid operators|options|materials?", h)}
    # (매뉴얼 쪽의 'Options' + 'Material' 같은 조합은 해당 없음: 'Technical data' 또는 'Solenoid operators'+'Accessories')
    if ((("technical data" in cat_heads and len(cat_heads) >= 2)
         or {"solenoid operators", "accessories"} <= cat_heads) and not is_prose_page(units_t)):
        return False, f"제외 문서 제목 '{sorted(cat_heads)[0]}' (제조사 카탈로그 데이터시트: technical data)"
    ms = [x for x in EXCLUDE_TITLE_RE.finditer(title) if not _kw_in_phrase(title, x)]
    # 여러 키워드가 있으면 개략도('… SCHEME')보다 목록·데이터시트 쪽 키워드를 사유로 (설명 문장 번역 여부가 갈린다)
    m = next((x for x in ms if not re.search(r"scheme", x.group(0), re.I)), ms[0] if ms else None)
    if m and not re.search(r"contents|목차", title, re.I):
        numbered = [u for u in units if re.match(r"^\s*\d{1,2}(?:\.\d{1,2})+\.?\s+[A-Za-z]", u.text) or
                    re.match(r"^\s*\d{1,2}\.?\s+[A-Z][A-Za-z]", u.text)]
        body = [u for u in units if not re.fullmatch(r"[\W\d]*(?:page\s*\d+\s*of\s*\d+|rev\.?\s*[\d.]+)?[\W\d]*", u.text, re.I)]
        if (3 <= len(numbered) and len(numbered) >= 0.6 * len(body) and len(body) <= 25
                and all(u.cell is None for u in units) and drawings_count < 80):
            # 장 첫 쪽의 하위 항목 목록('12. TECHNICAL DATA SHEETS' / '12.1 Steam Data Chart' / '12.2 Layout Sheets' …):
            # 데이터시트 자체가 아니라 매뉴얼의 장 제목 쪽 → 다른 장 제목처럼 번역
            return True, f"장 제목·항목 목록 쪽 (제목에 '{m.group(0)}')"
        if is_prose_page(units_t):
            return True, f"제목에 '{m.group(0)}'가 있으나 문장 위주 페이지라 번역"
        if (units and len(units) <= 45 and drawings_count < 80
                and re.search(r"drawing|diagram|P\s*&\s*I|schematic|plan\b", m.group(0), re.I)
                and sum(1 for u in units if u.cell is not None) < 0.3 * len(units)):
            # 매뉴얼 부록의 표지 쪽('13.2 Dimensional drawing' 제목만 있는 쪽), 그림(사진)으로 넣은 배선도와
            # 설명·범례가 있는 쪽: 선으로 그린 도면이 아니다 → 다른 매뉴얼 쪽처럼 번역 (그림 속 글자는 그대로)
            return True, f"제목에 '{m.group(0)}'가 있으나 선 도면이 아닌 설명/표지 쪽이라 번역"
        return False, f"제외 문서 제목 '{m.group(0)}'"
    if units and not is_prose_page(units_t):
        # 매뉴얼 안의 도면·문서 목록 표('Name | Document No. Customer | Document No. Siemens' + 'P&ID STEAM SYSTEM',
        # 'INSTRUMENT LIST' …): 행 이름에 제외 키워드가 있어도 데이터시트가 아니라 문서 목록 → 번역
        doc_hdr = any(re.fullmatch(r"(?i)(?:doc(?:ument)?|drawing|dwg)\.?\s*(?:no\.?|number)\b.{0,20}", u.text.strip())
                      for u in units)
        doc_nos = sum(1 for u in units if re.fullmatch(r"[\dA-Z]{2,}(?:\s?[-./]\s?[\dA-Z]{1,}){2,}", u.text.strip()))
        if doc_hdr and doc_nos >= 8:
            return True, "문서 목록 페이지 (도면·문서 번호 표)"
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
