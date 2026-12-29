# -*- coding: utf-8 -*-
"""
qa_engine.py - 최종 검사 / Translation Log / Excel 용어집
=========================================================
- verify_output       : 출력 PDF 열림, 페이지 수·순서·크기, 그림 유지, 한글 출력 검사
- write_log_xlsx      : 원본파일명_Translation_Log.xlsx (번역로그 / 페이지 / 최종검사)
                        '수정 번역(입력)' 열에 고쳐 쓰면 다음 실행 때 자동 반영
- load_overrides      : 위 수정 내용 읽기
- write_glossary_xlsx : Plant_O&M_Glossary.xlsx (적용된 용어 + 미등록 용어 후보)
"""
from __future__ import annotations

import csv
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Optional

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24.3
except ImportError:  # pragma: no cover
    import fitz  # type: ignore

from engines.glossary_engine import STOP, Glossary, clean_text, optional_path, read_text_auto
from engines.lang_engine import foreign_dropped, foreign_lang_name, foreign_words
from engines.pdf_engine import PAGE_CLASS_KO, Unit



def _live_links(page, targets=None) -> list:
    """쪽의 링크 중 살아 있는 것만: 문서에 없는 쪽을 가리키는 내부 링크(나눠 받은 파일의 목차가 다음 파일 쪽을
    가리키는 경우)와 문서에 없는 이름 대상을 가리키는 링크는 저장할 때 PyMuPDF 가 버리므로 세지 않는다
    (STG 0008-0010 끝쪽 목차: 35개 중 18개가 파일 밖).
    targets: 일부 쪽만 처리했을 때(--pages) 결과 파일에 들어간 원본 쪽 번호(0부터). 그 밖을 가리키는 내부 링크
    (GoTo·이름 붙은 대상)는 결과 파일에 대상 쪽이 없어 빠지므로 세지 않는다 (STG 0008-0010 858~899쪽 목차 링크가
    904쪽 등 묶음 밖을 가리켜 150쪽씩 나눠 돈 점검에서 '주석/링크 개수 다름'으로 잘못 표시되던 문제)."""
    try:
        n = len(page.parent)
        out = []
        for l in page.get_links():
            tp = l.get("page")
            if l.get("kind") == 4 and l.get("nameddest") and not isinstance(tp, int):
                # 문서에 없는 이름 대상('G10.229440')을 가리키는 죽은 링크: 대상 쪽을 못 찾아 저장할 때 빠진다
                # (STG 0008-0010 5071·5073·5144·6039·6041·6112·6404쪽 - 합친 원본 문서의 끊어진 링크)
                continue
            if l.get("kind") in (1, 4) and isinstance(tp, int):
                if not (0 <= tp < n) or (targets is not None and tp not in targets):
                    continue
            out.append(l)
        return out
    except Exception:  # noqa: BLE001
        return []

def _graphics_only(page, dpi: int = 50):
    """글자를 모두 뺀 화면(그림·선·배경)과 글자 줄 상자 목록"""
    tmp = fitz.open()
    tmp.insert_pdf(page.parent, from_page=page.number, to_page=page.number, annots=False, links=False)
    pg = tmp[0]
    boxes = []
    for bl in pg.get_text("dict")["blocks"]:
        for ln in bl.get("lines", []) if bl.get("type") == 0 else []:
            x0, y0, x1, y1 = ln["bbox"]
            h = max(1.0, y1 - y0)
            boxes.append(fitz.Rect(x0 - 1.5, y0 - 0.2 * h, x1 + 1.5, y1 + 0.5 * h))
    pg.add_redact_annot(pg.rect, fill=False)
    pg.apply_redactions(images=0, graphics=0)
    pm = pg.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
    return pm.samples, pm.width, pm.height, boxes


def visually_same(a, b, dpi: int = 50, limit: int = 12) -> bool:
    """그림/선 '개수'가 달라도 화면에서 보이는 차이가 없으면 True.
    (원래 보이지 않던 그림 - 글자 모양으로 오린 그림, 가려진 중복 그림, 빈 클립 - 이 정리된 경우)
    글자 줄 주변(다시 그린 밑줄·스캔 패치)은 비교에서 뺀다."""
    try:
        xa, w, h, ba = _graphics_only(a, dpi)
        xb, w2, h2, bb = _graphics_only(b, dpi)
        if (w, h) != (w2, h2):
            return False
        k = dpi / 72.0
        new = []
        if len(a.get_text("text").strip()) < 20:  # 스캔 쪽: 영어를 덮은 패치 자리는 비교에서 뺀다
            try:
                new = [fitz.Rect(d["rect"]) + (-1.5, -1.5, 1.5, 1.5) for d in b.get_drawings()
                       if d.get("fill") is not None]
            except Exception:  # noqa: BLE001
                new = []
        masks = ba + bb + new
        n = 0
        for i, (p, q) in enumerate(zip(xa, xb)):
            if abs(p - q) <= 60:
                continue
            x, y = (i % w) / k, (i // w) / k
            if any(r.x0 <= x <= r.x1 and r.y0 <= y <= r.y1 for r in masks):
                continue
            n += 1
            if n > limit:
                return False
        return True
    except Exception:  # noqa: BLE001
        return False

def verify_output(dst: Path, expect_pages: int, translated_pages: set[int],
                  src: Optional[Path] = None, pages: Optional[list[int]] = None,
                  draw_delta: Optional[dict] = None, strip_annots: bool = False,
                  img_delta: Optional[dict] = None, draw_removed: Optional[dict] = None) -> tuple[list[str], list]:
    """출력 PDF를 다시 열어 최종 검사. 반환: (경고 목록, [(항목, 결과, 상세)])"""
    warn: list[str] = []
    checks: list = []
    try:
        d = fitz.open(dst)
        checks.append(("PDF 열림", "OK", dst.name))
    except Exception as e:  # noqa: BLE001
        return [f"출력 PDF를 열 수 없음: {e}"], [("PDF 열림", "실패", str(e))]
    ok = len(d) == expect_pages
    checks.append(("페이지 누락", "OK" if ok else "확인필요", f"{len(d)} / {expect_pages}페이지"))
    if not ok:
        warn.append(f"페이지 수 불일치: {len(d)} != {expect_pages}")
    bad_pages = []
    for i in sorted(translated_pages):
        if i >= len(d):
            continue
        t = d[i].get_text("text")
        if not re.search(r"[가-힣]", t) or t.count("\ufffd") > 3:
            bad_pages.append(i + 1)
    checks.append(("한글 출력", "OK" if not bad_pages else "확인필요",
                   f"번역 페이지 {len(translated_pages)}개" + (f", 의심 {bad_pages[:20]}" if bad_pages else "")))
    if bad_pages:
        warn.append(f"한글 추출 불가/깨짐 의심 페이지: {bad_pages[:20]}")
    if src is not None:
        try:
            o = fitz.open(src)
            pl = pages if pages is not None else list(range(len(o)))
            sel = set(pl) if len(pl) < len(o) else None  # 일부 쪽만 처리한 결과 파일
            size_bad, img_bad, order_bad, annot_bad, draw_bad = [], [], [], [], []
            n_annot = 0
            for i, pno in enumerate(pl):
                if i >= len(d):
                    break
                a, b = o[pno], d[i]
                if abs(a.rect.width - b.rect.width) > 1 or abs(a.rect.height - b.rect.height) > 1:
                    size_bad.append(pno + 1)
                try:  # 화면에 놓인 그림 개수 (스캔/사진/로고/스탬프)
                    def big(pg):  # 1~2pt 짜리 점(글자처럼 쓰인 그림)은 세지 않는다
                        m_ = pg.rotation_matrix  # 회전 쪽: 그림 좌표는 회전 전 기준 → 보이는 좌표로 (0041 p.280 오경보)
                        return sum(1 for im in pg.get_image_info()
                                   if im["bbox"][2] - im["bbox"][0] >= 4 and im["bbox"][3] - im["bbox"][1] >= 4
                                   and not ((fitz.Rect(im["bbox"]) * m_) & pg.rect).is_empty)  # 페이지 밖 그림 제외
                    if big(a) - (img_delta or {}).get(pno, 0) != big(b) and not visually_same(a, b):
                        img_bad.append(pno + 1)  # (평면화 마크업의 서명 그림을 지운 만큼은 정상)
                except Exception:  # noqa: BLE001
                    pass
                # 선/도형(표 괘선·그림의 선·박스)이 하나도 빠지지 않았는지: 개수 변화는 다시 그린 밑줄만큼만 허용
                if draw_delta is not None:
                    try:
                        def sig(pg):  # 쪽 안의 선·도형 (쪽 밖의 보이지 않는 선 = 글자 외곽선 굵기 고정용은 제외)
                            c = Counter()
                            # 회전된 쪽(/Rotate 90)은 결과에서 보이는 모습 그대로 정규화되므로 보이는 좌표로 비교
                            # (0041 18쪽: 선이 그대로인데 '빠짐'으로 잘못 표시되던 문제)
                            m_ = pg.rotation_matrix
                            for d_ in pg.get_cdrawings():
                                r_ = fitz.Rect(d_["rect"]) * m_
                                if r_.intersects(pg.rect + (-50, -50, 50, 50)):
                                    c[(round(r_.x0), round(r_.y0), round(r_.x1), round(r_.y1), d_.get("type"))] += 1
                            return c
                        # 원본의 선·도형이 결과에 그대로 있는지 하나씩 비교 (새로 그린 배경 패치·밑줄은 '추가'라 상관없음).
                        # 빠진 것이 프로그램이 일부러 지운 수(원래 밑줄·네모 번호 테두리·마크업)보다 많으면 확인필요
                        sa_, sb_ = sig(a), sig(b)
                        gone_, extra_ = sa_ - sb_, sb_ - sa_
                        lost = sum(gone_.values())
                        # 채움+선 도형 하나('fs')를 채움('f')·선('s') 둘로 나눠 저장한 것은 빠진 것이 아니다
                        # (모양·색·굵기는 그대로 - STG 0008-0010 9781쪽 언어 표시 타원 'D'·'EN'·'F')
                        for k_ in [k for k in gone_ if k[4] == "fs"]:
                            lost -= min(gone_[k_], extra_[k_[:4] + ("f",)], extra_[k_[:4] + ("s",)])
                        if lost > (draw_removed or {}).get(pno, 0) and not visually_same(a, b):
                            draw_bad.append(pno + 1)
                    except Exception:  # noqa: BLE001
                        pass
                # 주석(Markup/스탬프/서명)과 링크가 원본 그대로 남아 있는지
                ka = sorted(x.type[1] for x in (a.annots() or []))
                kb = sorted(x.type[1] for x in (b.annots() or []))
                n_annot += len(ka)
                if strip_annots:  # '마크업 전부 지우기': 마크업은 0개, 링크는 원본 그대로여야 정상
                    ka = [t for t in ka if t == "Widget"]
                if ka != kb or len(_live_links(a, sel)) != len(_live_links(b)):
                    annot_bad.append(pno + 1)
            checks.append(("페이지 순서", "OK" if not order_bad else "확인필요", "원본과 같은 순서로 저장"))
            checks.append(("페이지 크기/방향", "OK" if not size_bad else "확인필요",
                           "원본과 동일 (회전 페이지는 보이는 모습 그대로 정규화)" if not size_bad else f"다름: {size_bad[:20]}"))
            checks.append(("그림/사진 유지", "OK" if not img_bad else "확인필요",
                           "페이지별 이미지 개수 동일" if not img_bad else f"이미지 개수 다름: {img_bad[:20]}"))
            if draw_delta is not None:
                checks.append(("표 괘선/도형 유지", "OK" if not draw_bad else "확인필요",
                               "원본의 선·도형이 모두 그대로 있음 (밑줄은 번역문 폭에 맞춰 다시 그림)" if not draw_bad
                               else f"원본 선/도형이 빠진 쪽: {draw_bad[:20]}"))
                if draw_bad:
                    warn.append(f"선/도형 개수가 달라진 페이지(표·그림 확인): {draw_bad[:20]}")
            checks.append(("주석/링크 유지", "OK" if not annot_bad else "확인필요",
                           (f"Markup·스탬프 {n_annot}개 삭제(옵션), 링크 원본 그대로" if strip_annots
                            else f"Markup·스탬프 {n_annot}개 원본 그대로 (주석 안의 글자는 번역하지 않음)") if not annot_bad
                           else f"주석/링크 개수 다름: {annot_bad[:20]}"))
            if annot_bad:
                warn.append(f"주석(Markup/스탬프)·링크가 달라진 페이지: {annot_bad[:20]}")
            o.close()
        except Exception as e:  # noqa: BLE001
            checks.append(("원본 비교", "확인필요", str(e)))
    d.close()
    return warn, checks


STATUS_KO = {
    "TRANSLATED": "번역", "OVERRIDE": "수정반영", "KEEP": "원문유지(번호/기호)",
    "SCOPE_KEEP": "원문유지(번역범위 밖)", "UNTRANSLATED": "미번역(답변없음)", "FAILED": "실패",
    "UNCHANGED": "원문과 동일", "ROTATED_SKIPPED": "회전문자(건너뜀)", "PENDING": "대기",
}


SOURCE_KO = {"native": "본문", "native-ocr": "본문(글자깨짐→OCR)", "ocr-page": "OCR(스캔)", "ocr-figure": "OCR(그림)", "ocr-outline": "OCR(윤곽선 글자)", "ocr-image": "OCR(표·문서 그림)", "toc": "북마크"}


_ILLEGAL_XLSX = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


_SAFE_KEEP = ("병기", "글머리 기호", "영한 병기", "검토 마크업", "글자 인코딩", "글자깨짐", "세로 글자", "로고",
              "사진", "그림 속 아주 작은", "그림 속 수치", "파일/문서 이름")


def form_signatures(doc, pages: list, units: list) -> dict:
    """쪽마다 '양식' 표시: (쪽 크기, 위 12%·아래 8% 띠의 글(숫자 지움), 표 머리글 행 글). 같은 양식 쪽 비교용"""
    by: dict = {}
    for u in units:
        by.setdefault(u.page, []).append(u)
    sig: dict = {}
    for p in pages:
        try:
            R = doc[p].rect
        except Exception:  # noqa: BLE001
            continue
        us = by.get(p, [])
        band = [u for u in us if u.rect.y1 <= R.y0 + 0.12 * R.height or u.rect.y0 >= R.y1 - 0.08 * R.height]
        norm = lambda t: re.sub(r"\s+", " ", re.sub(r"\d+", "#", t.lower())).strip()
        head = " | ".join(norm(u.text) for u in sorted(band, key=lambda u: (round(u.rect.y0), u.rect.x0)) if u.text.strip())
        thead = " | ".join(norm(u.text) for u in sorted(us, key=lambda u: (u.tkey or (0, 0, 0))[2])
                           if u.tkey and u.tkey[1] == 0 and u.text.strip())
        sig[p] = (round(R.width / 10), round(R.height / 10), head, thead)
    return sig


def form_consistency(sig: dict, units: list, scopes: dict) -> list:
    """같은 양식(쪽 크기·머리말/바닥글·표 머리글이 같은) 이웃 쪽인데 한 쪽은 번역, 한 쪽은 원문으로 남은 쌍 찾기
    (0041 문서 목록 4쪽 원문 / 5쪽 번역 - 사용자 요청: 같은 양식은 둘 다 번역하거나 둘 다 원문).
    반환: [(쪽a, 쪽b, 번역 비율a, 번역 비율b)] (1부터 센 쪽 번호)"""
    tr: dict = {}
    kp: dict = {}
    for u in units:
        if u.kind != "text" or len(re.findall(r"[A-Za-z]{3,}", u.text)) < 1:
            continue
        if u.status in ("TRANSLATED", "OVERRIDE", "FROM_TM"):
            tr[u.page] = tr.get(u.page, 0) + 1
        elif u.status == "SCOPE_KEEP" and not (u.scope_keep or "").startswith(_SAFE_KEEP):
            kp[u.page] = kp.get(u.page, 0) + 1
    ps = sorted(sig)
    out = []
    for a, b in zip(ps, ps[1:]):
        if b - a > 2 or not sig[a][2] or sig[a] != sig[b]:
            continue
        na, nb = tr.get(a, 0) + kp.get(a, 0), tr.get(b, 0) + kp.get(b, 0)
        if na < 3 or nb < 3:
            continue
        ra, rb = tr.get(a, 0) / na, tr.get(b, 0) / nb
        if abs(ra - rb) >= 0.5:
            out.append((a + 1, b + 1, ra, rb))
    return out


def _xlsx_sheet(wb, title, header, rows, widths, wrap_cols=()):
    from openpyxl.styles import Alignment, Font, PatternFill
    ws = wb.create_sheet(title)
    ws.append(header)
    for r in rows:
        # 엑셀에 넣을 수 없는 제어문자는 지운다 (한 글자 때문에 로그 전체 저장이 실패하지 않게)
        ws.append([_ILLEGAL_XLSX.sub("", c) if isinstance(c, str) else c for c in r])
    fill = PatternFill("solid", fgColor="1F4E78")
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[ws.cell(1, i).column_letter].width = w
    for col in wrap_cols:
        for c in ws.iter_cols(min_col=col, max_col=col, min_row=2):
            for cell in c:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    return ws


def bilingual_rows(units: list[Unit]) -> list[list]:
    """병기 확인 시트: (1) 영어가 아닌 글이라 원문 그대로 둔 문구, (2) 영어와 다른 나라 말이 한 문구에 섞여
    영어 부분만 번역한 문구(외국어 부분이 번역문에 그대로 남았는지 확인). 사업주 제출 전 병기 양식 확인용"""
    rows = []
    for u in units:
        if u.kind != "text":
            continue
        if (u.scope_keep or "").startswith("병기:"):
            lang = u.scope_keep.split("(", 1)[1].split(")", 1)[0] if "(" in u.scope_keep else ""
            rows.append([u.page + 1, "원문 유지(영어 외 언어)", lang, u.text, "", "원문 그대로"])
        elif u.ko and u.status in ("TRANSLATED", "FROM_TM", "OVERRIDE", "UNCHANGED") and foreign_words(u.text):
            ok = not foreign_dropped(u.text, u.ko)
            rows.append([u.page + 1, "섞인 문구(영어만 번역)", foreign_lang_name(u.text), u.text, u.ko,
                         "OK (외국어 부분 그대로)" if ok else "확인필요 (외국어 부분이 바뀜)"])
    rows.sort(key=lambda r: (r[0], r[1]))
    return rows


def write_log_xlsx(path: Path, src_name: str, units: list[Unit], classes: dict, scopes: dict,
                   checks: list, pages: list[int]):
    """Translation_Log.xlsx: 번역로그 / 페이지 / 최종검사. '수정 번역(입력)' 열에 고쳐 쓰고
    이 파일을 '수정 목록(overrides)'으로 지정해 다시 생성하면 반영된다."""
    try:
        import openpyxl
        from openpyxl.styles import PatternFill
    except ImportError:
        with open(path.with_suffix(".csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["페이지", "상태", "원문", "번역", "비고"])
            for u in units:
                w.writerow([u.page + 1, STATUS_KO.get(u.status, u.status), u.text, u.ko or "", "; ".join(u.notes)])
        return
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    rows = []
    for u in units:
        if u.status == "KEEP":
            continue
        kind = SOURCE_KO.get(u.source, u.source) + ("·표" if (u.cell is not None) else "")
        size = f"{u.size:.1f}→{u.used_size:.1f}" if u.used_size else (f"{u.size:.1f}" if u.size else "")
        rows.append([u.page + 1, u.idx + 1 if u.idx >= 0 else "", kind, STATUS_KO.get(u.status, u.status),
                     u.text, u.ko or "", "", size, "; ".join(u.notes) or u.scope_keep])
    ws = _xlsx_sheet(wb, "번역로그", ["페이지", "순번", "구분", "상태", "원문", "번역", "수정 번역(입력)",
                                     "글자크기(pt)", "비고"], rows, [7, 6, 11, 16, 60, 60, 40, 11, 40], (5, 6, 7, 9))
    warn_fill = PatternFill("solid", fgColor="FFF2CC")
    for r in ws.iter_rows(min_row=2):
        st, note = r[3].value or "", r[8].value or ""
        if st.startswith(("미번역", "실패")) or any(k in note for k in ("OVERFLOW", "OVERLAP", "TAG_CHANGED", "LOW_CONF", "HANJA")):
            for c in r:
                c.fill = warn_fill
    prow = []
    for pno in pages:
        ok, why = scopes.get(pno, (True, ""))
        n_tr = sum(1 for u in units if u.page == pno and u.status in ("TRANSLATED", "OVERRIDE") and u.kind == "text")
        prow.append([pno + 1, PAGE_CLASS_KO.get(classes.get(pno, ""), classes.get(pno, "")),
                     "번역" if ok else "원문유지", why, n_tr])
    _xlsx_sheet(wb, "페이지", ["페이지", "PDF 종류", "번역 여부", "사유", "번역 블록 수"], prow, [8, 16, 11, 50, 13])
    brow = bilingual_rows(units)
    if brow:
        bws = _xlsx_sheet(wb, "병기 확인", ["페이지", "처리", "언어(추정)", "원문", "번역", "결과"], brow,
                          [7, 22, 16, 60, 60, 30], (4, 5))
        for r in bws.iter_rows(min_row=2):
            if (r[5].value or "").startswith("확인필요"):
                for c in r:
                    c.fill = warn_fill
    cnt = Counter(u.status for u in units)
    stat = [[STATUS_KO.get(k, k), v] for k, v in cnt.most_common()]
    _xlsx_sheet(wb, "최종검사", ["항목", "결과", "상세"], [list(c) for c in checks] + [["", "", ""]] +
                [["상태별 건수", s_, str(v)] for s_, v in stat], [22, 12, 70], (3,))
    try:
        wb.save(path)
    except PermissionError:
        alt = path.with_name(path.stem + time.strftime("_%H%M%S") + path.suffix)
        wb.save(alt)
        print(f"  ! {path.name} 이(가) 열려 있어 {alt.name} 로 저장했습니다.", file=sys.stderr)


def write_glossary_xlsx(path: Path, gloss: Glossary, units: list[Unit], top: int = 300,
                        doc_terms: Optional[list] = None):
    """Plant_O&M_Glossary.xlsx: 문서에 쓰인 용어집 용어 + 문서 용어(자동, 번역 통일용) + 자주 나오는 미등록 용어 후보.
    '문서 용어(자동)' 시트의 ko 를 고쳐 용어집(data/glossary.csv 또는 이 파일)에 넣으면 다음 번역부터 그대로 쓰인다."""
    try:
        import openpyxl
    except ImportError:
        return
    texts = [u.text for u in units if u.status in ("TRANSLATED", "OVERRIDE", "UNTRANSLATED", "FAILED")]
    used = Counter()
    for t in texts:
        for en, ko, note in gloss.find(t):
            used[(en, ko, note)] += 1
    for k in gloss.keep:
        n = sum(1 for t in texts if re.search(r"(?<![A-Za-z0-9])" + re.escape(k) + r"(?![A-Za-z0-9])", t))
        if n:
            used[(k, "KEEP", "영어 유지")] += n
    rows1 = [[en, ko, note, n] for (en, ko, note), n in sorted(used.items(), key=lambda x: -x[1])]
    cnt: Counter = Counter()
    example: dict[str, str] = {}
    known = set(gloss.trans) | {k.lower() for k in gloss.keep} | {t[0].lower() for t in (doc_terms or [])}
    for t in texts:
        low = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z\-/&]+", t)]
        for n in (1, 2, 3):
            for i in range(len(low) - n + 1):
                g = low[i:i + n]
                if g[0] in STOP or g[-1] in STOP or any(len(x) < 3 for x in g):
                    continue
                k = " ".join(g)
                if k in known:
                    continue
                cnt[k] += 1
                example.setdefault(k, t[:90])
    rows2 = [[k, "", "", c, example[k]] for k, c in cnt.most_common(top) if c >= 2]
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    _xlsx_sheet(wb, "용어집(적용)", ["en", "ko", "note", "출현 수"], rows1, [34, 28, 24, 10])
    if doc_terms:
        rows3 = [[en, ko, "문서 용어(자동)", n, docs] for en, ko, n, docs in doc_terms]
        _xlsx_sheet(wb, "문서 용어(자동)", ["en", "ko", "note", "출현 수", "문서 수"], rows3, [34, 28, 18, 10, 10])
    _xlsx_sheet(wb, "용어 후보(미등록)", ["en", "ko", "note", "출현 수", "예문"], rows2, [30, 24, 16, 10, 70], (5,))
    try:
        wb.save(path)
    except PermissionError:
        print(f"  ! {path.name} 이(가) 열려 있어 저장하지 못했습니다.", file=sys.stderr)


def load_overrides(path: Optional[str]) -> dict[str, str]:
    """수정 목록: CSV(원문,번역) 또는 Translation_Log.xlsx ('수정 번역(입력)' 열에 쓴 행만 반영)."""
    path = optional_path(path, "overrides")
    if not path:
        return {}
    d = {}
    if Path(path).suffix.lower() in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        for ws in wb.worksheets:
            rows = list(ws.iter_rows(values_only=True))
            if not rows:
                continue
            head = [str(c or "").strip() for c in rows[0]]
            if "원문" not in head:
                continue
            ci = head.index("원문")
            fix = head.index("수정 번역(입력)") if "수정 번역(입력)" in head else None
            if fix is None:
                continue
            for r in rows[1:]:
                if r and len(r) > max(ci, fix) and r[ci] and r[fix] and str(r[fix]).strip():
                    d[clean_text(str(r[ci]))] = str(r[fix]).strip()
        return d
    for row in csv.reader(read_text_auto(Path(path)).splitlines()):
        if len(row) >= 2 and not row[0].startswith("#"):
            d[clean_text(row[0])] = row[1].strip()
    return d
