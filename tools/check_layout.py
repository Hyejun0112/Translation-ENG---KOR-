#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
check_layout.py - 원본 PDF와 번역본 PDF를 페이지별로 자동 대조 (API 사용 안 함)
=============================================================================
사용:  python tools\\check_layout.py 원본.pdf 번역본.pdf [--png 폴더]

페이지마다 아래를 검사해 이상이 있는 페이지만 출력합니다.
  - 페이지 크기                     : 원본과 다르면 표시
  - 그림/선(표 괘선, 도면, 로고)    : 글자를 뺀 화면을 서로 비교. 글자 줄 주변(밑줄을 다시 그린 자리)과
                                      스캔 쪽의 덧씌운 패치 자리는 빼고, 그 밖에서 그림이 바뀐 곳만 표시
  - 주석(Markup·스탬프)/링크 개수   : 원본과 다르면 표시
  - 깨진 글자                       : 번역본에만 있는 � / 사용자 정의 영역 글자
  - 글자 겹침                       : 원본보다 겹친 줄이 늘었으면 표시
  - 번역 누락                       : 영어 단어가 절반 넘게 그대로 남은 페이지
--png 폴더 를 주면 이상이 있는 페이지의 원본/번역본을 나란히 붙인 그림을 저장합니다.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

try:
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz  # type: ignore


def _text_mask(pa, pb, dpi: int = 60) -> set:
    """비교에서 뺄 화소: 원본/번역본 글자 줄 주변(밑줄 포함)과, 번역본에 새로 생긴 채움 도형(스캔 쪽 패치, 다시 그린 밑줄)."""
    k = dpi / 72.0
    rects = []
    for page in (pa, pb):
        boxes = []
        for bl in page.get_text("dict")["blocks"]:
            for ln in bl.get("lines", []) if bl.get("type") == 0 else []:
                boxes.append(list(ln["bbox"]))
        # 같은 행에서 가까운(간격 ≤ 3×줄 높이) 글자 조각은 하나로 본다:
        # 줄 속 아이콘(⟦I⟧)은 번역문 안의 빈칸으로 자리를 옮겨 다시 그리므로, 원본·번역본 모두
        # 글자 사이 틈의 그림 차이는 아이콘 이동이지 그림 손상이 아니다
        boxes.sort(key=lambda b: (round((b[1] + b[3]) / 2), b[0]))
        merged: list[list[float]] = []
        for b in boxes:
            h = max(1.0, b[3] - b[1])
            for m in merged:
                mh = max(1.0, m[3] - m[1])
                ov = min(m[3], b[3]) - max(m[1], b[1])
                if ov >= 0.5 * min(h, mh) and -3 * max(h, mh) <= b[0] - m[2] <= 3 * max(h, mh) and b[0] >= m[0]:
                    m[2] = max(m[2], b[2]); m[1] = min(m[1], b[1]); m[3] = max(m[3], b[3])
                    break
            else:
                merged.append(list(b))
        for x0, y0, x1, y1 in merged:
            h = max(1.0, y1 - y0)
            rects.append((x0 - 1.5, y0 - 0.2 * h, x1 + 1.5, y1 + 0.5 * h))
    try:
        old = {tuple(round(v) for v in d["rect"]) for d in pa.get_drawings()}
        for d in pb.get_drawings():
            r = d["rect"]
            if d.get("fill") is not None and tuple(round(v) for v in r) not in old:
                rects.append((r.x0 - 1.5, r.y0 - 1.5, r.x1 + 1.5, r.y1 + 1.5))
    except Exception:  # noqa: BLE001
        pass
    W, H = int(pa.rect.width * k) + 2, int(pa.rect.height * k) + 2
    out = set()
    for x0, y0, x1, y1 in rects:
        for yy in range(max(0, int(y0 * k)), min(H, int(y1 * k) + 1)):
            for xx in range(max(0, int(x0 * k)), min(W, int(x1 * k) + 1)):
                out.add(yy * 100000 + xx)
    return out


def _no_text_pixels(doc, pno: int, dpi: int = 60) -> bytes:
    """글자를 모두 뺀 페이지 화면 (그림·선·배경만)"""
    d = fitz.open()
    d.insert_pdf(doc, from_page=pno, to_page=pno, annots=False, links=False)
    p = d[0]
    p.add_redact_annot(p.rect, fill=False)
    p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=0)
    pm = p.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
    return pm.samples, pm.width, pm.height


def _lines(page) -> list:
    out = []
    for bl in page.get_text("dict")["blocks"]:
        if bl["type"]:
            continue
        for ln in bl["lines"]:
            t = re.sub(r"[\x00-\x1f]", "", "".join(s["text"] for s in ln["spans"])).strip()  # 보이지 않는 제어 문자 제외
            if not t or abs(ln["dir"][0]) < 0.99:
                continue
            sz = max(s["size"] for s in ln["spans"])
            oy = ln["spans"][0]["origin"][1]
            out.append((fitz.Rect(ln["bbox"][0], oy - 0.7 * sz, ln["bbox"][2], oy + 0.1 * sz), t))
    return out


def _overlaps(ls: list) -> int:
    n = 0
    for i in range(len(ls)):
        for j in range(i + 1, len(ls)):
            r = ls[i][0] & ls[j][0]
            if not r.is_empty and r.width > 2 and r.height > 1.2:
                n += 1
    return n


def _bad_chars(t: str) -> int:
    return sum(1 for c in t if c == "�" or 0xE000 <= ord(c) <= 0xF8FF)


def compare(src: str, dst: str, png_dir: str = "") -> int:
    a, b = fitz.open(src), fitz.open(dst)
    if len(a) != len(b):
        print(f"! 페이지 수가 다릅니다: 원본 {len(a)} / 번역본 {len(b)}")
    flagged = 0
    for i in range(min(len(a), len(b))):
        pa, pb = a[i], b[i]
        msg = []
        if abs(pa.rect.width - pb.rect.width) > 1 or abs(pa.rect.height - pb.rect.height) > 1:
            msg.append("페이지 크기 다름")
        try:
            (xa, w, h), (xb, w2, h2) = _no_text_pixels(a, i), _no_text_pixels(b, i)
            if (w, h) == (w2, h2):
                idx = [n for n, (p, q) in enumerate(zip(xa, xb)) if abs(p - q) > 60]
                if len(idx) > 15:
                    mask = _text_mask(pa, pb)
                    out = [n for n in idx if (n // w) * 100000 + (n % w) not in mask]
                    if len(out) > 15:
                        ys = sorted({int((n // w) * 72 / 60) for n in out})
                        msg.append(f"그림/선 차이 {len(out)}px (글자 주변 제외, y≈{ys[0]}~{ys[-1]}pt)")
        except Exception as e:  # noqa: BLE001
            msg.append(f"그림 비교 실패({type(e).__name__})")
        ka = sorted(x.type[1] for x in (pa.annots() or []))
        kb = sorted(x.type[1] for x in (pb.annots() or []))
        if ka != kb:
            msg.append(f"주석 {len(ka)}→{len(kb)}개")
        if len(pa.get_links()) != len(pb.get_links()):
            msg.append("링크 개수 다름")
        ta, tb = pa.get_text(), pb.get_text()
        if _bad_chars(tb) > _bad_chars(ta):
            msg.append(f"깨진 글자 {_bad_chars(tb) - _bad_chars(ta)}개")
        pa_n = pa
        if pa.rotation and hasattr(pa, "remove_rotation"):
            # 번역기는 회전된 쪽(가로 도면 등)을 보이는 모습 그대로 정규화한다 → 원본도 같게 맞춰 비교
            tmp = fitz.open()
            tmp.insert_pdf(a, from_page=i, to_page=i, annots=False, links=False)
            pa_n = tmp[0]
            if pa_n.cropbox != pa_n.mediabox:  # 번역기와 같게 잘라내기 상자를 지켜 회전을 푼다
                pa_n.set_mediabox(pa_n.cropbox)
            pa_n.remove_rotation()
        oa, ob = _overlaps(_lines(pa_n)), _overlaps(_lines(pb))
        if ob > oa:
            msg.append(f"글자 겹침 {oa}→{ob}")
        en0, en1 = len(re.findall(r"[A-Za-z]{4,}", ta)), len(re.findall(r"[A-Za-z]{4,}", tb))
        if en0 > 30 and en1 > 0.5 * en0:
            msg.append(f"영어 남음 {en1}/{en0} 단어 (원문 유지 페이지면 정상)")
        if msg:
            flagged += 1
            print(f"p.{i + 1}: " + " | ".join(msg))
            if png_dir:
                Path(png_dir).mkdir(parents=True, exist_ok=True)
                m = fitz.Matrix(1.2, 1.2)
                p1, p2 = pa.get_pixmap(matrix=m), pb.get_pixmap(matrix=m)
                out = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, p1.width + p2.width, max(p1.height, p2.height)))
                out.clear_with(255)
                p1.set_origin(0, 0)
                p2.set_origin(p1.width, 0)
                out.copy(p1, p1.irect)
                out.copy(p2, p2.irect)
                out.save(str(Path(png_dir) / f"p{i + 1:04d}.png"))
    print(f"\n검사 {min(len(a), len(b))}쪽 / 확인 필요 {flagged}쪽")
    return flagged


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    png = sys.argv[sys.argv.index("--png") + 1] if "--png" in sys.argv else ""
    compare(sys.argv[1], sys.argv[2], png)
