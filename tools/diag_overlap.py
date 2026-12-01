"""겹침 진단: 번역문이 버튼/아이콘 위로 지나가는 페이지에서, 그 그래픽이 어떻게
들어 있는지(벡터 도형인지 이미지인지, 위치·크기)를 좌표만 출력한다.
본문 글자 내용은 출력하지 않으므로 기밀 걱정 없이 결과를 공유할 수 있다.

사용법:
    python tools/diag_overlap.py "원본영어.pdf" 페이지번호
    (페이지번호는 PDF 뷰어에 보이는 1부터 시작하는 번호)
예:
    python tools/diag_overlap.py "C:\\...\\STG_VP-....pdf" 37
"""
import sys

try:
    import pymupdf as fitz
except ImportError:
    import fitz  # type: ignore


def main() -> None:
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    path, pstr = sys.argv[1], sys.argv[2]
    try:
        pno = int(pstr) - 1
    except ValueError:
        print(f"페이지번호가 숫자가 아닙니다: {pstr!r}")
        sys.exit(1)

    doc = fitz.open(path)
    if not (0 <= pno < len(doc)):
        print(f"페이지 범위 벗어남: {pno + 1} (문서 페이지 수 {len(doc)})")
        sys.exit(1)
    pg = doc[pno]
    print(f"page {pno + 1} / {len(doc)}   size = {pg.rect.width:.0f} x {pg.rect.height:.0f} pt")

    print("\n-- 큰 그래픽 (현재 무시되는 30pt 초과: 버튼 후보) --")
    found = 0
    try:
        for d in pg.get_drawings():
            r = d["rect"]
            # 얇은 선/괘선(한쪽이 4pt 미만)은 제외 — 버튼은 가로·세로 둘 다 두껍다
            if (r.width > 30 or r.height > 30) and min(r.width, r.height) >= 4 \
                    and r.width < 400 and r.height < 120:
                fill = d.get("fill")
                print(f"  DRAW  x0={r.x0:.0f} y0={r.y0:.0f}  w={r.width:.0f} h={r.height:.0f}"
                      f"  fill={'Y' if fill else '-'}")
                found += 1
    except Exception as e:  # noqa: BLE001
        print(f"  (도형 읽기 실패: {type(e).__name__})")
    try:
        for i in pg.get_image_info():
            b = i["bbox"]
            w, h = b[2] - b[0], b[3] - b[1]
            if (w > 30 or h > 30) and w < 400 and h < 120:
                print(f"  IMG   x0={b[0]:.0f} y0={b[1]:.0f}  w={w:.0f} h={h:.0f}")
                found += 1
    except Exception as e:  # noqa: BLE001
        print(f"  (이미지 읽기 실패: {type(e).__name__})")
    if not found:
        print("  (없음 — 버튼이 더 작거나, 아래 '작은 아이콘'에 섞여 있을 수 있음)")

    print("\n-- 작은 아이콘 후보 (2~30pt: ↑화살표 등 확인용) --")
    small = 0
    try:
        for d in pg.get_drawings():
            r = d["rect"]
            if 2 <= r.width <= 30 and 2 <= r.height <= 30:
                print(f"  small-DRAW x0={r.x0:.0f} y0={r.y0:.0f}  w={r.width:.0f} h={r.height:.0f}")
                small += 1
                if small >= 60:
                    print("  ... (60개 초과 생략)")
                    break
    except Exception as e:  # noqa: BLE001
        print(f"  (도형 읽기 실패: {type(e).__name__})")
    if small == 0:
        print("  (없음)")

    doc.close()
    print("\n위 출력을 그대로 복사해 주세요. (좌표/크기뿐이라 기밀 아님)")


if __name__ == "__main__":
    main()
