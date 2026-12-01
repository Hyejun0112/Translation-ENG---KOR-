"""특정 PDF의 특정 페이지를 '분석 건너뛸 페이지'로 미리 등록한다.
분석 중 네이티브 크래시(파이썬이 못 잡는 죽음)를 내는 페이지를 이미 알고 있을 때,
한 번 죽이지 않고도 바로 건너뛰게 하려는 용도. 등록된 페이지는 번역 시 원문(영어)
그대로 유지되고, 나머지 페이지는 정상 번역된다.

사용법:
    python tools/skip_page.py "문제의.pdf" 페이지번호 [페이지번호 ...]
예:
    python tools/skip_page.py "C:\\...\\STG_VP-...-0009_A.pdf" 333

해제하려면 cache\\analyze_skip.json 파일에서 해당 항목을 지우면 된다.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from engines.translation_engine import file_sha  # noqa: E402


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    pdf = Path(sys.argv[1])
    if not pdf.exists():
        print(f"없는 파일: {pdf}")
        sys.exit(1)
    try:
        pages1 = [int(x) for x in sys.argv[2:]]
    except ValueError:
        print("페이지 번호는 숫자여야 합니다.")
        sys.exit(1)
    idxs = sorted({p - 1 for p in pages1 if p >= 1})  # 0-기준

    h = file_sha(pdf)
    p = config.CACHE_DIR / "analyze_skip.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:  # noqa: BLE001
        d = {}
    cur = {int(x) for x in d.get(h, [])}
    cur.update(idxs)
    d[h] = sorted(cur)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

    print(f"파일: {pdf.name}")
    print(f"파일 해시: {h}")
    print(f"건너뛸 페이지(1-기준): {[i + 1 for i in d[h]]}")
    print("→ 다음 번역부터 이 페이지들은 분석을 건너뛰고 원문(영어) 그대로 둡니다.")
    print(f"  (해제: {p} 에서 해당 항목 삭제)")


if __name__ == "__main__":
    main()
