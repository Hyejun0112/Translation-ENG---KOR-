"""분석 중 '조용히' 죽는(네이티브 크래시/메모리 부족) 페이지를 콕 집어낸다.
prepare_units 가 페이지마다 하는 무거운 PyMuPDF 호출을 같은 순서로 하나씩 실행하며
각 단계 직전에 화면에 찍고 flush 한다. 프로세스가 죽으면 '마지막으로 찍힌 줄'이
바로 그 페이지와 그 다음 단계가 범인이다.

사용법:
    python tools/diag_crash.py "문제의.pdf"              # 전체
    python tools/diag_crash.py "문제의.pdf" 320 345       # 320~345쪽만(빠름, 권장)
본문 글자 내용은 찍지 않는다(좌표/개수만). 결과를 그대로 복사해 공유하면 된다.
"""
import os
import sys

# tools/ 에서 실행해도 engines 를 찾도록 저장소 루트를 경로에 추가
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import pymupdf as fitz
except ImportError:
    import fitz  # type: ignore

from engines.pdf_engine import (classify_page, extract_units, figure_regions,  # noqa: E402
                                 photo_regions, MAX_PAGE_IMAGES, A4_AREA)


def step(msg):
    sys.stdout.write(msg)
    sys.stdout.flush()


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    path = sys.argv[1]
    doc = fitz.open(path)
    n = len(doc)
    lo = int(sys.argv[2]) - 1 if len(sys.argv) > 2 else 0
    hi = int(sys.argv[3]) if len(sys.argv) > 3 else n
    lo, hi = max(0, lo), min(n, hi)
    print(f"file pages={n}, 검사 범위 {lo + 1}~{hi}")
    kept = []  # 실제 실행처럼 메모리를 쌓아 OOM 도 재현되게 한다
    for pno in range(lo, hi):
        page = doc[pno]
        step(f"\np{pno + 1}: ")
        cls = classify_page(page)
        step(f"classify={cls} ")
        if cls == "empty":
            step("skip(empty)"); continue
        if abs(page.rect) > A4_AREA * 1.6:
            step("skip(A3+)"); continue
        try:
            n_img = len(page.get_image_info())
        except Exception as e:  # noqa: BLE001
            step(f"[get_image_info 예외: {type(e).__name__}] "); n_img = 0
        step(f"imgs={n_img} ")
        if n_img > MAX_PAGE_IMAGES:
            step("skip(이미지많음)"); continue
        step("extract... ")
        try:
            us = extract_units(page)
        except Exception as e:  # noqa: BLE001
            step(f"[extract_units 예외: {type(e).__name__}] "); us = []
        kept.append(us)
        step(f"units={len(us)} ")
        step("cdrawings... ")
        try:
            nd = len(page.get_cdrawings()) if hasattr(page, "get_cdrawings") else 0
        except Exception as e:  # noqa: BLE001
            step(f"[get_cdrawings 예외: {type(e).__name__}] "); nd = 0
        step(f"draws={nd} ")
        step("photo... ")
        try:
            photo_regions(page)
        except Exception as e:  # noqa: BLE001
            step(f"[photo_regions 예외: {type(e).__name__}] ")
        step("figure... ")
        try:
            figure_regions(page)
        except Exception as e:  # noqa: BLE001
            step(f"[figure_regions 예외: {type(e).__name__}] ")
        step("OK")
    print("\n\n검사 끝 — 끝까지 OK 면 이 범위에선 안 죽는 것(다른 범위/누적 메모리 문제).")
    print("중간에 뚝 끊겼으면, 마지막 'pN: ... ' 의 N 페이지와 그 다음 단계가 범인.")


if __name__ == "__main__":
    main()
