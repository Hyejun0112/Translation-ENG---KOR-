"""extract_units 내부를 단계별로 실행해, 어느 내부 호출에서 네이티브 크래시가
나는지 콕 집는다. (diag_extract.py 로 텍스트 추출은 안 죽는 걸 확인한 뒤 쓰는 2단계)
각 단계 직전에 찍고 flush → 죽으면 마지막으로 찍힌 단계가 범인.

사용법:
    python tools/diag_extract2.py "문제의.pdf" 페이지번호
예:
    python tools/diag_extract2.py "C:\\...\\STG_VP-...-0009_A.pdf" 333
출력을 그대로 복사해 주세요.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import pymupdf as fitz
except ImportError:
    import fitz  # type: ignore

from engines import pdf_engine as pe  # noqa: E402


def trial(name, fn):
    sys.stdout.write(f"  {name} ... ")
    sys.stdout.flush()
    try:
        r = fn()
        print(f"OK  ({r})")
        return r
    except Exception as e:  # noqa: BLE001
        print(f"[파이썬 예외: {type(e).__name__}: {e}]")
        return None


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    doc = fitz.open(sys.argv[1])
    pno = int(sys.argv[2]) - 1
    page = doc[pno]
    print(f"page {pno + 1} / {len(doc)}  extract_units 내부 단계별 (죽으면 그 줄이 범인):")

    d = trial('1) get_text("dict", TEXT_FLAGS)',
              lambda: f"{len(page.get_text('dict', flags=pe.TEXT_FLAGS).get('blocks', []))} blocks")
    # split_icon_spans 는 dict 를 받으므로 실제 dict 를 다시 만들어 넘긴다
    dd = page.get_text("dict", flags=pe.TEXT_FLAGS)
    trial('2) split_icon_spans(page, d)', lambda: (pe.split_icon_spans(page, dd), "done")[1])
    trial('3) page_geometry(page)  [내부 get_drawings]',
          lambda: f"{sum(len(x) for x in pe.page_geometry(page))} edges")
    trial('4) find_table_cells(page)', lambda: f"{len(pe.find_table_cells(page))} cells")
    trial('5) inline_icons(page)  [내부 get_drawings/get_image_info]',
          lambda: f"{len(pe.inline_icons(page))} icons")
    trial('6) page.get_drawings()  직접', lambda: f"{len(page.get_drawings())} drawings")
    trial('7) page.get_cdrawings() 직접',
          lambda: f"{len(page.get_cdrawings()) if hasattr(page, 'get_cdrawings') else 'N/A'} cdrawings")
    # 마지막: extract_units 통째로 (여기서 죽으면 위 단계 조합/후처리 문제)
    trial('8) extract_units(page) 통째로', lambda: f"{len(pe.extract_units(page))} units")

    print("\n죽은 단계가 범인. 그 단계만 그 페이지에서 건너뛰거나 가드하면,")
    print("나머지(본문 텍스트)는 정상 추출·번역할 수 있습니다.")


if __name__ == "__main__":
    main()
