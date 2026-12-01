"""한 페이지에서 '어떤 텍스트 추출/렌더 방식이 살아남는지' 확인한다.
get_text("dict") 가 특정 페이지(수식 폰트 등)에서 네이티브 크래시로 죽을 때,
본문을 읽을 '대체 방법'을 찾기 위한 도구. 각 방식 직전에 찍고 flush 하므로,
프로세스가 죽으면 마지막으로 찍힌 방식이 범인이고, 그 위까지는 안전한 방식이다.

사용법:
    python tools/diag_extract.py "문제의.pdf" 페이지번호
예:
    python tools/diag_extract.py "C:\\...\\STG_VP-...-0009_A.pdf" 333
출력을 그대로 복사해 주세요. (글자 내용은 안 찍고 개수/성공여부만)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import pymupdf as fitz
except ImportError:
    import fitz  # type: ignore

from engines.pdf_engine import TEXT_FLAGS  # noqa: E402


def trial(name, fn):
    sys.stdout.write(f"  {name} ... ")
    sys.stdout.flush()
    try:
        r = fn()
        print(f"OK  ({r})")
    except Exception as e:  # noqa: BLE001  (파이썬 예외는 잡아서 표시; 네이티브 크래시는 여기서 프로세스가 죽음)
        print(f"[파이썬 예외: {type(e).__name__}: {e}]")


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    doc = fitz.open(sys.argv[1])
    pno = int(sys.argv[2]) - 1
    page = doc[pno]
    print(f"page {pno + 1} / {len(doc)}  각 추출 방식 시도 (죽으면 그 줄이 범인):")

    trial('get_text("text")', lambda: f"{len(page.get_text('text'))} chars")
    trial('get_text("words")', lambda: f"{len(page.get_text('words'))} words")
    trial('get_text("blocks")', lambda: f"{len(page.get_text('blocks'))} blocks")
    trial('get_text("dict", flags=0)', lambda: f"{len(page.get_text('dict', flags=0).get('blocks', []))} blocks")
    trial('get_text("dict") 기본flags', lambda: f"{len(page.get_text('dict').get('blocks', []))} blocks")
    trial('get_text("dict", flags=TEXT_FLAGS)  ← 현재 방식',
          lambda: f"{len(page.get_text('dict', flags=TEXT_FLAGS).get('blocks', []))} blocks")
    trial('get_text("rawdict", flags=TEXT_FLAGS)',
          lambda: f"{len(page.get_text('rawdict', flags=TEXT_FLAGS).get('blocks', []))} blocks")
    trial('get_texttrace()', lambda: f"{len(page.get_texttrace())} spans")
    trial('render get_pixmap(dpi=150)', lambda: f"{page.get_pixmap(dpi=150).width}x{page.get_pixmap(dpi=150).height}")

    print("\n끝까지 왔으면 전부 안전(그럼 다른 원인). 중간에 죽었으면 그 방식이 범인이고,")
    print("그 위의 'OK' 방식들로 본문을 읽어 번역하도록 고칠 수 있습니다.")


if __name__ == "__main__":
    main()
