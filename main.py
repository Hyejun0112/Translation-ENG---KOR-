#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
main.py - Plant O&M Translator v2.0 번역 파이프라인
==================================================
일반 사용자는 OM_Translator.pyw(프로그램 창)를 더블클릭해서 사용합니다.
이 파일은 프로그램 창이 내부적으로 실행하며, 명령줄에서 직접 실행할 수도 있습니다.

결과물 (output 폴더)
  원본파일명_KR_O&M.pdf              한국어 O&M 문서 (원본 레이아웃 그대로)
  원본파일명_Translation_Log.xlsx    번역로그 / 페이지별 번역범위 / 최종검사
  Plant_O&M_Glossary.xlsx            적용된 용어집 + 미등록 용어 후보 (누적)

명령줄 옵션 (고급)
  python main.py                    input\\pdf 일괄 처리 후 폴더 감시 (새 PDF 자동 번역)
  python main.py a.pdf b.pdf        파일을 input\\pdf 로 복사 후 처리 (드래그 앤 드롭과 동일)
  python main.py --once             일괄 처리만 하고 종료
  python main.py --force            이미 번역된 파일도 다시 생성
  python main.py --pages 1-5        각 PDF의 일부 페이지만 (샘플 확인용, 결과는 해당 페이지만)
  python main.py --mock             API 없이 레이아웃만 테스트 (글자 앞에 [번역])
  python main.py --check            설치 상태 점검
  python main.py --set-key          Claude API 키 다시 입력
  python main.py --estimate         번역 분량/토큰 추정만
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001
    pass


# ============================================================================
# 0. 필요한 패키지 자동 설치 (표준 라이브러리만 사용하는 단계)
# ============================================================================
REQUIRED_MODULES = {
    "pymupdf": "pymupdf", "anthropic": "anthropic", "pytesseract": "pytesseract",
    "cv2": "opencv-python-headless", "numpy": "numpy", "PIL": "Pillow",
    "fontTools": "fonttools", "openpyxl": "openpyxl",
}


def _missing_packages(python: str | None = None) -> list[str]:
    """지금 실행 중인 python(또는 지정한 python)에 없는 필수 패키지 목록."""
    if python is None:
        return [pip for mod, pip in REQUIRED_MODULES.items() if importlib.util.find_spec(mod) is None]
    code = ("import importlib.util,sys;"
            "print(' '.join(p for m,p in %r if importlib.util.find_spec(m) is None))" % list(REQUIRED_MODULES.items()))
    try:
        r = subprocess.run([python, "-c", code], capture_output=True, text=True, timeout=60,
                           creationflags=0x08000000 if os.name == "nt" else 0)
        return r.stdout.split() if r.returncode == 0 else list(REQUIRED_MODULES.values())
    except Exception:  # noqa: BLE001
        return list(REQUIRED_MODULES.values())


def ensure_packages() -> None:
    missing = _missing_packages()
    if not missing:
        return
    # 필요한 패키지는 프로젝트 전용 .venv 에 설치되어 있다. 다른 Python(시스템 Python, VS Code F5, python main.py)으로
    # 실행되었으면 .venv 의 python 으로 다시 실행한다 (프로그램 창의 출력 파이프는 그대로 이어진다)
    venv_py = os.environ.get("OM_VENV_PYTHON") or _venv_python()
    here = os.path.normcase(os.path.abspath(sys.executable))
    if venv_py and os.path.normcase(os.path.abspath(venv_py)) != here and not os.environ.get("OM_REEXEC"):
        if not _missing_packages(venv_py):
            env = dict(os.environ, OM_REEXEC="1")
            sys.exit(subprocess.call([venv_py, *sys.argv], env=env))
    if os.environ.get("OM_PACKAGES_INSTALLED"):
        sys.exit("필요한 패키지가 없는 Python 으로 실행되었습니다: " + sys.executable +
                 "\n  없는 패키지: " + ", ".join(missing) +
                 ("\n  → 프로그램 전용 환경(.venv)이 아직 없습니다. 탐색기에서 OM_Translator.pyw 를 더블클릭해서 실행하면"
                  " 자동으로 만들어집니다." if not venv_py else
                  "\n  → .venv 가 손상된 것 같습니다. .venv 폴더를 지우고 OM_Translator.pyw 를 다시 더블클릭하세요.") +
                 f"\n  (직접 설치: \"{sys.executable}\" -m pip install -r requirements.txt)")
    print(f"[준비] 필요한 패키지 설치 중 (처음 한 번, 1~3분): {', '.join(missing)}", flush=True)
    subprocess.call([sys.executable, "-m", "pip", "install", "--upgrade", "pip", "-q"])
    rc = subprocess.call([sys.executable, "-m", "pip", "install", "-r", str(BASE_DIR / "requirements.txt")])
    if rc != 0:
        sys.exit("패키지 설치 실패. 인터넷/회사 프록시 설정을 확인하세요.")
    env = dict(os.environ, OM_PACKAGES_INSTALLED="1")
    sys.exit(subprocess.call([sys.executable, *sys.argv], env=env))


def _venv_python() -> str | None:
    """프로젝트 .venv 의 python (표준 라이브러리만으로 찾는다 - config 는 아직 import 하지 않음)"""
    cands = ([BASE_DIR / ".venv" / "Scripts" / "python.exe"] if os.name == "nt"
             else [BASE_DIR / ".venv" / "bin" / "python"])
    for c in cands:
        if c.exists():
            return str(c)
    return None


if __name__ == "__main__":
    ensure_packages()

# ============================================================================
# 1. 엔진 import
# ============================================================================
import argparse  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import traceback  # noqa: E402
from collections import Counter  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from typing import Optional  # noqa: E402

# Bluebeam 마크업 요약 북마크 제목 (예: "User:홍길동[Power] Commented Page : 81")
MARKUP_BOOKMARK_RE = re.compile(r"\bCommented\s+Page\s*:\s*\d+", re.I)


import config  # noqa: E402
from config import Config  # noqa: E402
from engines.glossary_engine import (  # noqa: E402
    fix_punct_artifacts,
    fix_wire_terms,
    Glossary, Protector, fix_particles, fix_xrefs, load_keep_patterns, missing_protected, restore_tokens,
)
from engines.pdf_engine import (  # noqa: E402
    normalize_rotation,
    Unit, build_fonts, build_ocr_engine, classify_unit, clean_text, describe_classes, detach_annotations, fitz,
    draw_layout_debug, parse_pages, prepare_units, remap_toc, render_page, restore_annotations, select_pages_safe,
    save_pdf_safe, strip_markup_annotations, flattened_markup, remove_flattened_markup, UNITS_CACHE_SCHEMA, restyle_unchanged,
)
from engines.lang_engine import foreign_dropped, line_lang  # noqa: E402
from engines.qa_engine import bilingual_rows, form_consistency, form_signatures, load_overrides, verify_output, write_glossary_xlsx, write_log_xlsx  # noqa: E402
from engines.translation_engine import (  # noqa: E402
    MODEL_PRICES, AnthropicBackend, Cache, FatalAPIError, MockBackend, SavedOnlyBackend, build_doc_terms, file_sha, make_client, tm_get,
    untranslated_sentence, has_stray_hanja, korean_mixed_words,
    tm_put, translate_texts,
)

logging.getLogger("fontTools").setLevel(logging.ERROR)  # 폰트 서브셋 시 무해한 경고 숨김


# ============================================================================
# 2. 콘솔 + 로그 파일 동시 출력
# ============================================================================
class Tee:
    """print 출력을 콘솔과 logs\\run_날짜.log 에 함께 기록."""

    def __init__(self, stream, logfile):
        self.stream = stream
        self.logfile = logfile

    def write(self, data):
        try:
            self.stream.write(data)
        except Exception:  # noqa: BLE001
            pass
        try:
            if "\r" in data and "\n" not in data:
                return  # 진행률(같은 줄 덮어쓰기)은 로그 파일에 남기지 않음
            self.logfile.write(data.replace("\r", ""))
            self.logfile.flush()
        except Exception:  # noqa: BLE001
            pass

    def flush(self):
        try:
            self.stream.flush()
        except Exception:  # noqa: BLE001
            pass

    def reconfigure(self, **kw):
        pass


def setup_logging() -> Path:
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = config.LOG_DIR / time.strftime("run_%Y%m%d.log")
    f = open(path, "a", encoding="utf-8")
    f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')}  {config.APP_TITLE}  python={sys.executable}\n")
    sys.stdout = Tee(sys.stdout, f)  # type: ignore[assignment]
    sys.stderr = Tee(sys.stderr, f)  # type: ignore[assignment]
    return path


def banner():
    print("=" * 72)
    print(f"  {config.APP_TITLE}  -  발전플랜트 O&M Manual 영→한 자동 번역")
    print("=" * 72)
    print(f"  입력 폴더 : {config.INPUT_DIR}")
    print(f"  결과 폴더 : {config.OUTPUT_DIR}")
    print("-" * 72)


def is_interactive() -> bool:
    """사람이 키보드로 답할 수 있는 창(명령 프롬프트)에서 실행 중인가.
    프로그램 창(GUI)은 입력을 NUL 로 연결하는데, Windows 에선 NUL 도 isatty()=True 라서
    출력이 창으로 가는지(stdout)도 같이 본다 (안 그러면 질문을 띄웠다가 EOFError 로 멈춘다)."""
    try:
        return (sys.stdin is not None and sys.stdin.isatty()
                and sys.stdout is not None and sys.stdout.isatty())
    except Exception:  # noqa: BLE001
        return False


def ask(prompt: str) -> Optional[str]:
    """질문에 대한 답. 답할 수 없는 환경이면 None (멈추지 않고 기본 동작으로 계속)"""
    try:
        return input(prompt)
    except (EOFError, OSError, UnicodeDecodeError):
        print()
        return None


# ============================================================================
# 3. 첫 실행 설정: API 키 / Tesseract
# ============================================================================
def validate_api_key(key: str) -> tuple[bool, str]:
    """API 키 확인 (모델 목록 조회 - 번역 비용 없음)."""
    try:
        client = make_client(key, max_retries=1)  # 회사망 인증서(truststore) 적용
        client.models.list(limit=1)
        return True, ""
    except Exception as e:  # noqa: BLE001
        code = getattr(e, "status_code", None)
        if code in (401, 403):
            return False, "API 키가 올바르지 않거나 권한이 없습니다."
        # 네트워크/프록시 문제 등은 키 자체의 문제로 단정하지 않음
        return True, f"(키 확인 생략: {type(e).__name__})"


def ensure_api_key(force_ask: bool = False) -> str:
    key = "" if force_ask else config.get_api_key()
    if key:
        return key
    if not is_interactive():
        sys.exit("Claude API 키가 없습니다. 프로그램 창의 [API 키] 칸에 키를 넣고 [저장]을 누르세요.")
    print("\n[첫 실행 설정] Claude API 키가 필요합니다.")
    print("  발급: https://console.anthropic.com  →  API Keys  →  Create Key  (sk-ant- 로 시작)")
    print("  키는 이 PC의 프로젝트 폴더 .env 파일에만 저장됩니다.\n")
    for _ in range(3):
        key = (ask("  API 키를 붙여넣고 Enter: ") or "").strip().strip('"').strip("'")
        if not key:
            continue
        if not key.startswith("sk-"):
            print("  ! 'sk-' 로 시작하는 키를 넣어 주세요.")
            continue
        ok, msg = validate_api_key(key)
        if not ok:
            print(f"  ! {msg}")
            continue
        config.save_env("ANTHROPIC_API_KEY", key)
        print(f"  ✔ 저장했습니다. {msg}\n")
        return key
    sys.exit("API 키 입력을 취소했습니다.")


def ensure_tesseract(cfg: Config, ocr) -> object:
    """OCR 엔진 확인. 없으면 자동 설치를 제안(대화형일 때)."""
    if ocr is None or ocr.available:
        return ocr
    print(f"\n! Tesseract OCR 사용 불가: {ocr.reason}")
    print("  스캔 페이지 / 글자가 깨진 페이지(목차 등)는 번역되지 않고 영어로 남습니다.")
    if is_interactive():
        ans = (ask("  지금 자동 설치할까요? (Y/n): ") or "n").strip().lower()
        if ans in ("", "y", "yes", "예", "ㅛ"):
            subprocess.call([sys.executable, str(config.TOOLS_DIR / "install_tesseract.py")])
            ocr = build_ocr_engine(cfg)
            if ocr is not None and ocr.available:
                print("  ✔ Tesseract 사용 가능\n")
            else:
                print("  ! 아직 사용할 수 없습니다. OCR 없이 계속합니다.\n")
    return ocr


def check_env() -> int:
    ok_all = True

    def line(ok, name, msg=""):
        nonlocal ok_all
        ok_all &= bool(ok)
        print(f"[{'OK' if ok else '!!'}] {name:<20} {msg}")

    print(f"Python {sys.version.split()[0]}  ({sys.executable})")
    if sys.version_info < (3, 10):
        line(False, "Python 버전", "3.12 권장")
    for mod, pip in REQUIRED_MODULES.items():
        line(importlib.util.find_spec(mod) is not None, pip)
    ocr = build_ocr_engine(Config())
    if ocr is not None and ocr.available:
        import pytesseract
        line(True, "Tesseract", f"{pytesseract.get_tesseract_version()} ({ocr.cmd})")
    else:
        line(False, "Tesseract", (ocr.reason if ocr else "OCR 꺼짐") + "  → 프로그램 창의 [Tesseract(OCR) 설치]")
    from engines.pdf_engine import find_font
    reg = find_font("", "regular")
    line(bool(reg), "한글 폰트", reg or "없음 (C:\\Windows\\Fonts\\malgun.ttf 필요)")
    key = config.get_api_key()
    line(bool(key), "Claude API 키", "설정됨 (.env)" if key else "미설정 → 프로그램 창에서 입력 후 [저장]")
    gp = config.glossary_path()
    line(gp is not None, "용어집", str(gp) if gp else "data\\glossary.csv 없음")
    print("\n모두 정상입니다." if ok_all else "\n'!!' 항목을 확인하세요.")
    return 0 if ok_all else 1


# ============================================================================
# 4. 한 파일 처리
# ============================================================================
def output_paths(src: Path, partial: bool = False) -> tuple[Path, Path]:
    tag = config.PARTIAL_TAG if partial else ""  # 중간본은 완성본과 다른 이름으로 (완성본을 덮어쓰지 않게)
    dst = config.OUTPUT_DIR / f"{src.stem}{tag}{config.OUTPUT_SUFFIX}.pdf"
    log = config.OUTPUT_DIR / f"{src.stem}{tag}{config.LOG_SUFFIX}.xlsx"
    return dst, log


# 레이아웃 코드가 바뀌면 이 값을 올린다 → 예전에 만든 결과도 자동으로 다시 만든다
LAYOUT_VERSION = "2026-12-29b"

def _glossary_in_compound(text: str, en: str) -> bool:
    """용어가 모두 복합어 안에만 쓰였으면 용어집 번역이 안 들어간 게 맞다 → GLOSSARY_MISS 경고하지 않는다.
    'Ground-Fault Protection' → '지락 보호', 'earth fault' → '지락', 'Circuit-breaker failure' → '차단기 부동작'
    (STG 0008-0010 SIPROTEC 매뉴얼: fault→고장 경고 800건 가까이가 이런 오경보였다)"""
    hits = list(re.finditer(r"(?<![A-Za-z])" + re.escape(en) + r"(?![A-Za-z])", text, re.I))
    if not hits:
        return False
    for m in hits:
        before, after = text[:m.start()], text[m.end():]
        if before.endswith("-") or after.startswith("-"):
            continue
        if re.search(r"(?:ground|earth|gnd)[\s-]*$", before, re.I):
            continue
        return False
    return True
STAMP_FILE = ".om_stamps.json"
_sha_memo: dict = {}


def _src_sha(src: Path) -> str:
    st = src.stat()
    k = (str(src), st.st_size, st.st_mtime)
    if k not in _sha_memo:
        _sha_memo[k] = file_sha(src)
    return _sha_memo[k]


def make_stamp(src: Path, cfg: Optional[Config]) -> str:
    """원본 내용 + 결과에 영향을 주는 설정 → 이 값이 같아야 '이미 번역됨'으로 본다"""
    # 분석 버전(UNITS_CACHE_SCHEMA)도 넣는다: 코드가 바뀌면 '다시 만들기'를 안 눌러도 새 코드로 다시 만든다
    # (예전엔 같은 원본·설정이면 건너뛰어, 코드를 받아도 결과 폴더에 예전 번역본이 그대로 남았다.
    #  번역문은 번역 메모리에서 다시 쓰므로 비용은 거의 들지 않는다)
    parts = [_src_sha(src), LAYOUT_VERSION, f"analysis={UNITS_CACHE_SCHEMA}"]
    if cfg is not None:
        parts += [f"scale={getattr(cfg, 'text_scale', 1.0):.2f}", f"scope={cfg.scope}", f"ocr={cfg.ocr_mode}",
                  f"model={cfg.model}", f"strip_annots={int(getattr(cfg, 'strip_annots', False))}"]
    return "|".join(parts)


def _stamps() -> dict:
    f = config.OUTPUT_DIR / STAMP_FILE
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def save_stamp(src: Path, cfg: Config) -> None:
    d = _stamps()
    d[src.name] = make_stamp(src, cfg)
    try:
        (config.OUTPUT_DIR / STAMP_FILE).write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def needs_processing(src: Path, force: bool, cfg: Optional[Config] = None) -> bool:
    dst, log = output_paths(src)
    if force or not dst.exists():
        return True
    if src.stat().st_mtime > dst.stat().st_mtime:
        return True  # 원본이 더 새로움
    # 같은 이름의 다른 파일로 바꿨거나(날짜가 예전이어도), 글자 크기 등 설정이 바뀌었으면 다시 만든다
    try:
        if _stamps().get(src.name) != make_stamp(src, cfg):
            return True
    except OSError:
        return True
    if log.exists() and log.stat().st_mtime > dst.stat().st_mtime + 5:
        return True  # 번역 로그에 수정 번역을 입력함
    return False


def process_pdf(src: Path, cfg: Config, backend, gloss: Glossary, protector: Protector,
                cache: Cache, ocr) -> dict:
    t0 = time.time()
    dst, log_path = output_paths(src, cfg.saved_only)
    # 번역 로그의 '수정 번역(입력)' 열 → 이번 실행에 반영
    fix_log = output_paths(src)[1]
    overrides = load_overrides(str(fix_log)) if fix_log.exists() else {}
    if cfg.saved_only and log_path.exists():
        overrides.update(load_overrides(str(log_path)))
    if overrides:
        print(f"  수정 번역 {len(overrides)}건 반영 (번역 로그 엑셀)")

    doc = fitz.open(src)
    if doc.needs_pass:
        raise RuntimeError("암호가 걸린 PDF입니다. 암호를 해제한 뒤 다시 넣으세요.")
    n_pages = len(doc)
    pages = cfg.pages if cfg.pages is not None else list(range(n_pages))
    for pno in pages:  # 회전 페이지: 보이는 모습 그대로 회전값 정규화 (한글이 똑바로 들어가도록)
        pg = doc[pno]
        normalize_rotation(pg)  # 잘라내기 상자(CropBox)도 지킨다 (SIRIUS 카탈로그 재단 표시가 드러나던 문제)
        del pg
    # 주석(Bluebeam Markup·스탬프·서명·링크)은 떼어 두었다가 저장 직전에 원본 그대로 다시 붙인다
    # → 번역 과정에서 지워지거나 스탬프 글자가 번역되지 않는다
    annot_stash = detach_annotations(doc)

    units, classes, n_fig, scopes = prepare_units(doc, cfg, protector, overrides, ocr, cache,
                                                  file_sha(src), label=src.stem[:20])
    print(" " * 100, end="\r")  # 진행 표시 줄 지우기
    need_ocr = [p for p, c in classes.items() if c in ("scanned", "garbled", "invisible")]
    if need_ocr and not (ocr is not None and ocr.available):
        print(f"  ! OCR이 필요한 페이지 {len(need_ocr)}개는 영어로 남습니다 "
              f"(p.{', '.join(str(p + 1) for p in need_ocr[:10])}) → Tesseract 설치 필요")

    # 북마크(목차) 번역 - 전체 페이지 처리 시
    # 북마크(목차): 전체 번역이면 모두, 일부 페이지만 번역하면 그 페이지의 북마크만 (새 쪽 번호로 다시 연결)
    sel = set(pages)
    toc = [t for t in doc.get_toc(simple=True) if cfg.pages is None or (t[2] - 1) in sel]
    n_toc_dropped = 0
    if cfg.strip_annots:
        # Bluebeam 이 마크업마다 만든 북마크('User:홍길동[Power] Commented Page : 81')는 마크업과 함께 지운다
        n_toc_dropped = sum(1 for t in toc if MARKUP_BOOKMARK_RE.search(t[1]))
        toc = [t for t in toc if not MARKUP_BOOKMARK_RE.search(t[1])]
        prev = 0
        for t in toc:  # 지운 자리 때문에 수준이 갑자기 깊어지지 않게 (set_toc 조건)
            t[0] = 1 if prev == 0 else min(max(1, t[0]), prev + 1)
            prev = t[0]
    toc_units = []
    for lvl, title, pg in toc:
        tu = Unit(page=pg - 1, idx=-1, rect=fitz.Rect(), text=clean_text(title), size=0, color=0,
                  bold=False, origin_y=0, kind="toc", source="toc")
        if MARKUP_BOOKMARK_RE.search(title):
            tu.scope_keep = "마크업(코멘트) 북마크 → 원문 유지"  # 사람 이름·쪽 번호뿐, 번역할 내용 없음
        classify_unit(tu, protector, overrides)
        toc_units.append(tu)
    all_units = units + toc_units

    # 문서 용어 통일: 자주 나오는 전문 용어를 먼저 번역해 이 문서의 모든 묶음에 같은 용어로 적용
    # ('bottom ash' 가 '바닥재'/'바텀 애시' 로 섞이지 않게). 사용자 용어집이 있으면 그쪽이 이긴다.
    doc_terms: list = []
    tgloss = gloss
    if getattr(cfg, "doc_terms", True) and backend.name != "mock":
        pend_texts = list(dict.fromkeys(u.text for u in all_units if u.status == "PENDING"))
        doc_terms = build_doc_terms(pend_texts, backend, gloss, cache, cfg, context=doc_context(doc, src))
        if doc_terms:
            tgloss = gloss.with_terms([(en, ko, "문서 용어(자동)") for en, ko, _ in doc_terms])
            print(f"  문서 용어 통일: {len(doc_terms)}개 (Plant_O&M_Glossary.xlsx '문서 용어(자동)' 시트에서 확인·수정)")

    # 번역 메모리 먼저 (같은 문구는 다시 API 호출하지 않음)
    use_tm = backend.name != "mock"
    from_tm = 0
    older: dict[int, str] = {}  # 용어가 바뀌어 다시 번역할 문구의 예전 번역 (중간본에서만 쓴다)
    if use_tm:
        for u in all_units:
            if u.status == "PENDING":
                if re.search(r"\b\d{1,2}[.)][A-Z]{3,}", u.text):
                    continue  # '1.FUSES:' 처럼 번호+대문자 제목: 예전 보호 규칙으로 저장된 번역은 다시 번역
                hit = tm_get(cache, u.text)
                if hit is not None and (untranslated_sentence(u.text, hit) or foreign_dropped(u.text, hit)
                                        or has_stray_hanja(u.text, hit)):
                    hit = None  # 예전에 영어 문장 그대로 저장된 번역, 병기 문구의 외국어까지 번역된 예전 번역,
                    #             한자가 섞인 예전 번역('상부 및 通電 시' - 0028 9쪽) → 다시 번역
                if hit is not None and any(ko not in hit for en, ko, note in tgloss.find(u.text)
                                           if note in ("문서 용어(자동)", "장비 용어", "문서 구성") and ko != "KEEP"):
                    older[id(u)] = hit
                    hit = None  # 예전 번역이 문서 용어·장비 용어와 다르게 옮겨졌다 → 다시 번역해 용어를 맞춘다
                    #             ('문서 구성': 목차의 'Appendix A – …' 가 'Appendix A' 로 남고 표지는 '부록 A' - 0009)
                # (예전엔 아래 두 줄이 위 if 안에 들어가 있어, 다시 번역해야 할 문구가 '번역 없음'인 채
                #  FROM_TM 으로 표시돼 API 번역에서 빠지고 영어로 남았다 — 배치 실행에서 누락의 주원인)
                if hit is not None:
                    u.ko, u.status = hit, "FROM_TM"
                    from_tm += 1
    pending = list(dict.fromkeys(u.ptxt for u in all_units if u.status == "PENDING"))
    n_scope = sum(1 for ok, _ in scopes.values() if not ok)
    chars = sum(len(t) for t in pending)
    print(f"  페이지 {n_pages} ({describe_classes(classes)}) | 원문유지 페이지 {n_scope} | 텍스트블록 {len(units)}"
          f" | 번역메모리 재사용 {from_tm} | API 번역 {len(pending)}문구 ({chars:,}자)")
    res = translate_texts(pending, backend, tgloss, cache, cfg, label=src.stem[:20],
                          context=doc_context(doc, src)) if pending else {}

    for u in all_units:
        if u.status == "PENDING":
            ko = res.get(u.ptxt)
            if not ko and cfg.saved_only:
                if id(u) in older:
                    u.ko, u.status = older[id(u)], "FROM_TM"
                    u.notes.append("예전 번역 사용(문서 용어가 바뀌어 다음 번역 때 다시 번역)")
                else:
                    u.status = "FAILED"
                    u.notes.append("아직 번역 안 됨(저장된 번역만으로 만든 중간본) → 원문 영어 유지")
                    continue
            elif not ko:
                u.status = "FAILED"
                u.notes.append("번역 실패/보호 토큰 불일치 → 원문 영어 유지")
                continue
            if ko:
                u.ko = fix_particles(restore_tokens(ko, u.tokens))  # 'PUB002-041을(를)' → 'PUB002-041을'
                if use_tm:
                    tm_put(cache, u.text, u.ko)
        elif u.status == "OVERRIDE":
            tm_put(cache, u.text, u.ko)
        if u.status in ("PENDING", "FROM_TM", "OVERRIDE") and u.ko is not None:
            if u.status == "FROM_TM":
                u.ko = fix_particles(u.ko)  # 예전에 저장된 번역 메모리 항목도 조사 보정
            if u.status != "OVERRIDE":
                u.ko = fix_wire_terms(u.text, u.ko)  # '3-wire' → '3선' 처럼 짧게 옮긴 것을 '3선식'으로 통일
                u.ko = fix_punct_artifacts(u.text, u.ko)  # '10216-5.에' → '10216-5에', '((m))' → '(m)'
                u.ko = fix_xrefs(u.text, u.ko)  # '(⇨ 7.4.3장, 46쪽)' → '(⇨ 7.4.3절, 46페이지)'
            if clean_text(u.ko) == u.text:
                u.ko, u.status = None, "UNCHANGED"
                continue
            if u.status != "OVERRIDE":
                u.status = "TRANSLATED"
            for en, kor, _ in gloss.find(u.text):
                if kor not in u.ko and not _glossary_in_compound(u.text, en):
                    u.notes.append(f"GLOSSARY_MISS: {en}→{kor}")
            if re.search(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]", u.ko) and not re.search(
                    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]", u.text):
                u.notes.append("HANJA(번역문에 한자 섞임 - '수정 번역(입력)' 열에 한글로 입력)")
            miss = missing_protected(protector, u.text, u.ko)
            if miss:
                u.notes.append("TAG_CHANGED(원문 Tag/숫자/단위 확인: " + ", ".join(miss[:5]) + ")")

    # 번역해도 원문과 같은 짧은 낱말('HVAC')이 원래 크기로 남아 옆 번역문보다 커 보이지 않게 (0357 34쪽)
    restyle_unchanged(all_units, getattr(cfg, "text_scale", 1.0))

    # 렌더링
    translated_pages: set[int] = set()
    draw_delta: dict[int, int] = {}  # 페이지별 선/도형 개수 변화 예상값 (밑줄 다시 그리기 등)
    img_delta: dict[int, int] = {}   # 페이지별 그림 개수 변화 예상값 (평면화 마크업의 서명 그림 삭제)
    draw_removed: dict[int, int] = {}  # 페이지별 일부러 지운 선·도형 수 (원래 밑줄·네모 번호 테두리·마크업)
    # 페이지에 평면화돼 박힌 검토 마크업(의견 상자·서명·날짜): 렌더링 전에 위치를 찾아 둔다 (옵션일 때 삭제)
    flat_mk = {}
    if cfg.strip_annots:
        for pno in pages:
            try:
                mk = flattened_markup(doc[pno])
                if any(mk.values()):
                    flat_mk[pno] = mk
            except Exception:  # noqa: BLE001
                pass
    if any(u.ko for u in units):
        fonts = build_fonts(cfg, units)
        by_page: dict[int, list[Unit]] = {}
        for u in units:
            by_page.setdefault(u.page, []).append(u)
        for pno, us in by_page.items():
            try:
                st = render_page(doc[pno], us, fonts, cfg) or {}
                draw_delta[pno] = st.get("drawn", 0) - st.get("ul_removed", 0)
                draw_removed[pno] = st.get("ul_removed", 0)
                if any(u.ko for u in us):
                    translated_pages.add(pno)
            except Exception as e:  # noqa: BLE001
                print(f"  ! p.{pno + 1} 렌더링 실패(원본 유지): {e}", file=sys.stderr)
                for u in us:
                    if u.ko:
                        u.notes.append(f"RENDER_FAILED: {e}")
    restore_annotations(doc, annot_stash)  # 주석·링크 원본 그대로 복원

    def _counts(pg):  # 최종 검사와 같은 기준(쪽 안의 선·도형, 4pt 이상 그림)
        nd = sum(1 for d_ in pg.get_cdrawings() if fitz.Rect(d_["rect"]).intersects(pg.rect + (-50, -50, 50, 50)))
        ni = sum(1 for im in pg.get_image_info() if im["bbox"][2] - im["bbox"][0] >= 4
                 and im["bbox"][3] - im["bbox"][1] >= 4 and not (fitz.Rect(im["bbox"]) & pg.rect).is_empty)
        return nd, ni
    before_strip = {}
    if cfg.strip_annots:
        for pno in pages:
            try:
                before_strip[pno] = _counts(doc[pno])
            except Exception:  # noqa: BLE001
                pass
    n_stripped = strip_markup_annotations(doc) if cfg.strip_annots else 0  # 옵션: 마크업만 삭제(링크·양식 유지)
    if n_stripped:
        print(f"  마크업 주석 {n_stripped}개 삭제 (링크·양식 입력란은 유지)")
    n_flat = 0
    for pno, mk in flat_mk.items():
        try:
            n_flat += remove_flattened_markup(doc[pno], mk)
        except Exception as e:  # noqa: BLE001
            print(f"  ! p.{pno + 1} 평면화 마크업 삭제 실패(그대로 둠): {e}", file=sys.stderr)
    for pno, (nd0, ni0) in before_strip.items():  # 마크업(주석 모양·평면화)을 지워 줄어든 선·그림 수는 정상
        try:
            nd1, ni1 = _counts(doc[pno])
            if nd0 != nd1:
                draw_delta[pno] = draw_delta.get(pno, 0) - (nd0 - nd1)
                draw_removed[pno] = draw_removed.get(pno, 0) + max(0, nd0 - nd1)
            if ni0 != ni1:
                img_delta[pno] = ni0 - ni1
        except Exception:  # noqa: BLE001
            pass
    if n_flat:
        print(f"  페이지에 박힌(평면화) 검토 마크업 {n_flat}개 삭제 ({len(flat_mk)}쪽: 의견 상자·서명·날짜 등)")
    toc_new = [[lvl, (tu.ko or title), pg] for (lvl, title, pg), tu in zip(toc, toc_units)]
    if n_toc_dropped:
        print(f"  마크업 북마크 {n_toc_dropped}개 삭제")
    if cfg.pages is None and (n_toc_dropped or (toc_units and any(t.ko for t in toc_units))):
        try:
            doc.set_toc(toc_new)
        except Exception as e:  # noqa: BLE001
            print(f"  ! 북마크 번역 반영 실패: {e}", file=sys.stderr)

    try:  # 같은 양식 쪽 비교용 표시 (쪽 크기·머리말/바닥글·표 머리글) - 문서를 닫기 전에
        form_sig = form_signatures(doc, pages, all_units)
    except Exception:  # noqa: BLE001
        form_sig = {}
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    if cfg.pages is not None:
        src_meta = dict(doc.metadata or {})
        out_doc = select_pages_safe(doc, cfg.pages)
        translated_pages = {pages.index(p) for p in translated_pages}
        try:  # 문서 정보(제목/작성 프로그램 …)와 북마크를 새 문서에 이어 준다
            out_doc.set_metadata({k: v for k, v in src_meta.items()
                                  if k in ("title", "author", "subject", "keywords", "creator", "producer",
                                           "creationDate", "modDate", "trapped") and v})
            out_doc.set_toc(remap_toc(toc_new, cfg.pages))
        except Exception as e:  # noqa: BLE001
            print(f"  ! 문서 정보/북마크 복원 실패: {e}", file=sys.stderr)
    else:
        out_doc = doc
    try:
        save_pdf_safe(out_doc, dst)
    except PermissionError:
        alt = dst.with_name(dst.stem + time.strftime("_%H%M%S") + dst.suffix)
        print(f"  ! {dst.name} 이(가) 다른 프로그램(Bluebeam 등)에서 열려 있어 {alt.name} 로 저장합니다.")
        save_pdf_safe(out_doc, alt)
        dst = alt
    if out_doc is not doc:
        out_doc.close()
    doc.close()

    # 최종 검사 + 로그
    warns, checks = verify_output(dst, len(pages), translated_pages, src, pages, draw_delta,
                                  strip_annots=cfg.strip_annots, img_delta=img_delta, draw_removed=draw_removed)
    for w in warns:
        print(f"  ! 검사: {w}", file=sys.stderr)
    cnt = Counter(u.status for u in all_units)
    n_overlap = sum(1 for u in units if any(n.startswith(("TEXT_OVERLAP", "PAGE_OVER")) for n in u.notes))
    n_overflow = sum(1 for u in units if any(n.startswith("OVERFLOW") for n in u.notes))
    n_tag = sum(1 for u in units if any(n.startswith("TAG_CHANGED") for n in u.notes))
    n_glyph = sum(1 for u in units if any(n.startswith("GLYPH_MISSING") for n in u.notes))
    checks.append(("텍스트 겹침", "OK" if not n_overlap else "확인필요", f"{n_overlap}건"))
    checks.append(("셀/박스 초과", "OK" if not n_overflow else "확인필요", f"{n_overflow}건 (글자 축소 한계)"))
    checks.append(("Tag/숫자/단위 유지", "OK" if not n_tag else "확인필요", f"변경 의심 {n_tag}건"))
    checks.append(("글꼴에 없는 글자", "OK" if not n_glyph else "확인필요", f"{n_glyph}건 (깨짐 방지를 위해 원문 유지)"))
    checks.append(("번역 실패", "OK" if not cnt["FAILED"] else "확인필요", f"{cnt['FAILED']}건 (원문 유지)"))
    # 번역 누락 의심: 번역 대상인데 영어로 남은 문장 (실패·응답 누락·영어 그대로 돌아옴·그리기 실패)
    miss = []
    for u in units:
        if u.scope_keep or u.kind != "text":
            continue
        # 원문에 이미 한글이 있는 줄(한·영 병기 목차 '1. 개요 (Overview) --- 3')은 번역이 원문과 같아도 누락이 아니다
        # 이메일·웹 주소('mailto: recepce.brno.cz@siemens-energy.com')의 낱말은 문장 낱말로 세지 않는다 (STG 0008-0009 p.4 오탐)
        bare = re.sub(r"(?i)\b(?:mailto:|https?://|www\.)\S*|\S+@\S+|\b[\w-]+(?:\.[\w-]+)+\.(?:com|net|org|cz|de|fi|kr|eu)\b\S*",
                      " ", u.text)
        sentence = len(re.findall(r"\b[a-z]{3,}\b", bare)) >= 3 and not re.search(r"[가-힣]", u.text)
        if sentence and u.status == "UNCHANGED":
            # 영어보다 다른 나라 말 근거가 많은 문장(다국어 설명서의 프랑스어·루마니아어·몰타어 문단)은
            # 번역기가 원문 그대로 돌려준 것이 맞다 → 누락 아님 (STG 0008-0010 Rittal 조명 설명서 363건 오경보)
            _en, _fo = line_lang(u.text)[:2]
            sentence = _fo <= _en
        # 영어 낱말이 섞인 제조사 한글 문장('Burner 를 설치하기 전, …')이 다듬어지지 않고 그대로 남은 것도 누락 의심 (0009)
        sentence = sentence or bool(korean_mixed_words(u.text))
        render_failed = any(n.startswith("RENDER_FAILED") for n in u.notes)
        if ((u.status in ("FAILED", "PENDING", "FROM_TM") and not u.ko) or (u.status == "UNCHANGED" and sentence)
                or render_failed):
            miss.append(u)
            u.notes.append("번역 누락 의심(영어로 남음) - 수정 번역 칸에 입력하거나 다시 실행")
    pg_miss = sorted({u.page + 1 for u in miss})
    checks.append(("번역 누락 의심", "OK" if not miss else "확인필요",
                   f"{len(miss)}건" + (f" (p.{', '.join(map(str, pg_miss[:30]))}{' …' if len(pg_miss) > 30 else ''})"
                                      if miss else " (번역 대상 문장은 모두 한글)")))
    if miss:
        print(f"  ! 번역 누락 의심 {len(miss)}건 (p.{', '.join(map(str, pg_miss[:15]))}) → 로그 '비고'에 표시", file=sys.stderr)
    # 병기(영어 + 다른 나라 말): 영어만 번역했는지. 상세는 로그 '병기 확인' 시트
    brows = bilingual_rows(units)
    if brows:
        n_keep = sum(1 for r in brows if r[1].startswith("원문 유지"))
        n_mix = len(brows) - n_keep
        n_bad = sum(1 for r in brows if r[5].startswith("확인필요"))
        langs = Counter(r[2] for r in brows if r[1].startswith("원문 유지"))
        pg_b = sorted({r[0] for r in brows})
        checks.append(("병기(영어만 번역)", "OK" if not n_bad else "확인필요",
                       f"영어 외 언어 원문 유지 {n_keep}곳" + (f" ({', '.join(f'{k} {v}' for k, v in langs.most_common())})"
                                                         if langs else "")
                       + f", 섞인 문구 {n_mix}건" + (f" 중 외국어까지 번역 {n_bad}건" if n_bad else "")
                       + f" | p.{', '.join(map(str, pg_b[:30]))}{' …' if len(pg_b) > 30 else ''} → '병기 확인' 시트"))
        print(f"  병기 문서: 영어만 번역 - 영어 외 언어 {n_keep}곳 원문 유지, 섞인 문구 {n_mix}건"
              + (f" (외국어까지 번역 {n_bad}건 확인필요)" if n_bad else "") + " → 로그 '병기 확인' 시트")
    # 같은 양식 쪽 번역 통일: 이웃한 같은 양식 쪽인데 한 쪽은 번역되고 한 쪽은 원문으로 남은 쌍 (사용자 요청)
    try:
        pairs = form_consistency(form_sig, all_units, scopes)
    except Exception:  # noqa: BLE001
        pairs = []
    checks.append(("같은 양식 쪽 번역 통일", "OK" if not pairs else "확인필요",
                   "같은 양식 이웃 쪽의 번역 여부가 모두 같음" if not pairs else
                   f"{len(pairs)}쌍: " + ", ".join(f"p.{a}({ra:.0%})↔p.{b}({rb:.0%})" for a, b, ra, rb in pairs[:20])
                   + (" …" if len(pairs) > 20 else "") + " (괄호 = 번역된 문구 비율)"))
    if pairs:
        print(f"  ! 같은 양식인데 번역 여부가 다른 쪽 {len(pairs)}쌍 → 최종검사 시트", file=sys.stderr)
    skipped = sorted(p + 1 for p, (ok_, why_) in scopes.items() if (why_ or "").startswith("분석 중 반복 오류"))
    checks.append(("분석 건너뛴 페이지", "OK" if not skipped else "확인필요",
                   "없음" if not skipped else f"p.{', '.join(map(str, skipped))} (분석 중 프로그램이 연속으로 멈춰 원문 유지)"))
    # 번역 범위: '데이터시트·도면은 문장만'(om)으로 돌리면 데이터시트 표·도면 쪽이 영어로 남는다 → 로그에서 바로 보이게
    # (STG 0008-0010: 예전에 켠 GUI 체크가 저장돼 몰래 적용되면서 '누락'처럼 보였다)
    checks.append(("번역 범위", "OK" if cfg.scope != "om" else "확인필요",
                   "전부 번역 (병기·BOM·Tag 열·운전 화면·도면 표제란 등만 원문)" if cfg.scope != "om" else
                   "데이터시트·도면은 문장만 번역 (--scope om / GUI 체크) → 데이터시트 표·도면 쪽 글은 영어로 남음. "
                   "전부 번역하려면 체크를 끄고 '다시 만들기'로 다시 돌리세요"))
    write_log_xlsx(log_path, src.name, all_units, classes, scopes, checks, pages)
    save_doc_terms(src, all_units)
    if doc_terms:
        save_doc_glossary(src, doc_terms)

    # (글자 크기만 맞춘 안내 비고 '… 글자 크기 통일 (… 원문 그대로 다시 씀)' 은 검토할 일이 아니라 세지 않는다)
    flagged = sum(1 for u in units if u.status != "SCOPE_KEEP"
                  and any("글자 크기 통일" not in n for n in u.notes))
    print(f"  ✔ 완료 {time.time() - t0:.0f}초 | 번역 {cnt['TRANSLATED'] + cnt['OVERRIDE']} | "
          f"원문유지 {cnt['KEEP'] + cnt['SCOPE_KEEP']} | 실패 {cnt['FAILED']} | 검토필요 {flagged}")
    print(f"    → {dst.name}")
    print(f"    → {log_path.name}")
    return {"file": src.name, "output": str(dst), "failed": cnt["FAILED"], "flagged": flagged}


def save_doc_terms(src: Path, units: list[Unit]):
    """누적 용어집(Plant_O&M_Glossary.xlsx) 생성을 위해 문서별 원문 목록을 저장."""
    d = config.CACHE_DIR / "doc_texts"
    d.mkdir(parents=True, exist_ok=True)
    data = [[u.text, u.status] for u in units if u.status not in ("KEEP",)]
    (d / f"{src.stem}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def save_doc_glossary(src: Path, doc_terms: list):
    """문서 용어(자동)를 문서별로 저장 → 누적 용어집 엑셀의 '문서 용어(자동)' 시트"""
    d = config.CACHE_DIR / "doc_terms"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{src.stem}.json").write_text(json.dumps(doc_terms, ensure_ascii=False), encoding="utf-8")


def load_doc_glossaries() -> list:
    """[(영어, 한국어, 출현 수 합계, 문서 수)] - 여러 문서에서 모은 문서 용어"""
    d = config.CACHE_DIR / "doc_terms"
    agg: dict = {}
    for f in sorted(d.glob("*.json")) if d.exists() else []:
        try:
            for en, ko, n in json.loads(f.read_text(encoding="utf-8")):
                a = agg.setdefault(en.lower(), [en, ko, 0, 0])
                a[2] += n
                a[3] += 1
        except Exception:  # noqa: BLE001
            continue
    return sorted((tuple(v) for v in agg.values()), key=lambda x: -x[2])


def update_glossary_xlsx(gloss: Glossary):
    d = config.CACHE_DIR / "doc_texts"
    items = []
    for f in sorted(d.glob("*.json")) if d.exists() else []:
        try:
            for text, status in json.loads(f.read_text(encoding="utf-8")):
                items.append(SimpleNamespace(text=text, status=status))
        except Exception:  # noqa: BLE001
            continue
    if items:
        path = config.OUTPUT_DIR / config.GLOSSARY_XLSX_NAME
        write_glossary_xlsx(path, gloss, items, doc_terms=load_doc_glossaries())
        print(f"  용어집 갱신: {path.name}")


# ============================================================================
# 5. 일괄 처리 / 폴더 감시 / 드래그 앤 드롭
# ============================================================================
def list_input_pdfs() -> list[Path]:
    out = []
    for p in sorted(config.INPUT_DIR.rglob("*")):
        if p.suffix.lower() != ".pdf" or not p.is_file():
            continue
        if config.PROCESSED_DIRNAME in p.parts:
            continue
        if p.stem.endswith(config.OUTPUT_SUFFIX):
            continue
        out.append(p)
    return out


def collect_pdfs(paths: list[str]) -> list[Path]:
    """명령줄로 받은 PDF/폴더(하위 폴더 포함)의 PDF 목록 (복사하지 않음). 번역 결과물(_KR_O&M)은 뺀다."""
    out: list[Path] = []
    for a in paths:
        p = Path(a.strip('"'))
        if not p.exists():
            print(f"! 없는 경로: {p}")
            continue
        for f in [p] if p.is_file() else sorted(x for x in p.rglob("*") if x.is_file()):
            if f.suffix.lower() == ".pdf" and not f.stem.endswith(config.OUTPUT_SUFFIX) and f not in out:
                out.append(f)
    return out


def import_dropped(paths: list[str]) -> list[Path]:
    """명령줄로 받은 PDF/폴더를 input\\pdf 로 복사."""
    copied = []
    for a in paths:
        p = Path(a.strip('"'))
        if not p.exists():
            print(f"! 없는 경로: {p}")
            continue
        files = [p] if p.is_file() else sorted(x for x in p.rglob("*") if x.suffix.lower() == ".pdf")
        for f in files:
            if f.suffix.lower() != ".pdf":
                print(f"! PDF가 아니라 건너뜀: {f.name}")
                continue
            dst = config.INPUT_DIR / f.name
            try:
                if f.resolve() != dst.resolve():
                    same = (dst.exists() and dst.stat().st_size == f.stat().st_size
                            and file_sha(dst) == file_sha(f))
                    if not same:  # 내용이 다를 때만 복사 (수정 날짜 '지금' → 새 파일로 인식)
                        shutil.copyfile(f, dst)
                copied.append(dst)
                print(f"  추가: {f.name}")
            except Exception as e:  # noqa: BLE001
                print(f"! 복사 실패 {f.name}: {e}")
    return copied


def file_is_ready(p: Path) -> bool:
    """복사 중인 파일은 건너뛰기: 크기가 일정 시간 변하지 않고 열 수 있어야 함."""
    try:
        s1 = p.stat().st_size
        if time.time() - p.stat().st_mtime < config.FILE_STABLE_SEC:
            time.sleep(config.FILE_STABLE_SEC)
        s2 = p.stat().st_size
        if s1 != s2 or s2 == 0:
            return False
        with open(p, "rb"):
            pass
        return True
    except OSError:
        return False


class Runner:
    def __init__(self, args):
        self.args = args
        self.cfg = Config()
        if args.mock:
            self.cfg.backend = "mock"
            self.cfg.model = "mock"
        if args.model:
            self.cfg.model = args.model
        if args.no_ocr:
            self.cfg.ocr_mode = "off"
        if args.scope:
            self.cfg.scope = args.scope
        if args.text_scale:
            self.cfg.text_scale = min(100, max(60, args.text_scale)) / 100.0
        self.cfg.force = args.force
        self.cfg.saved_only = bool(getattr(args, "saved_only", False))
        self.cfg.strip_annots = bool(getattr(args, "strip_annots", False))
        self.gloss = Glossary.load(str(config.glossary_path()) if config.glossary_path() else None)
        self.protector = Protector(load_keep_patterns(str(config.KEEP_PATTERNS_FILE)
                                                      if config.KEEP_PATTERNS_FILE.exists() else None), self.gloss)
        self.cache = Cache(config.CACHE_FILE)
        self.backend = None
        self.ocr = None
        self.failed: dict[str, float] = {}
        self.fatal = False  # 키/잔액/네트워크 문제로 번역을 멈춤  # 실패한 파일(수정 시각) - 감시 모드에서 무한 재시도 방지

    def prepare(self):
        if self.cfg.backend == "mock":
            self.backend = MockBackend()
        elif self.cfg.saved_only:
            self.backend = SavedOnlyBackend()  # API 키·크레딧 필요 없음
        else:
            os.environ["ANTHROPIC_API_KEY"] = ensure_api_key()
            self.backend = AnthropicBackend(self.cfg.model, effort=config.TRANSLATION_EFFORT,
                                            max_tokens=config.MAX_OUTPUT_TOKENS)
        self.ocr = ensure_tesseract(self.cfg, build_ocr_engine(self.cfg))
        if self.cfg.saved_only:
            print("  ※ 저장된 번역만으로 중간본을 만듭니다 (API 사용 없음, 비용 0원). 아직 번역 안 된 문구는 영어로 남습니다.")
        ocr_desc = ("꺼짐" if self.ocr is None else
                    (f"사용 ({self.ocr.dpi}dpi)" if self.ocr.available else "사용 불가"))
        print(f"  번역: {'레이아웃 테스트(mock)' if self.cfg.backend == 'mock' else '저장된 번역만' if self.cfg.saved_only else 'Claude API ' + self.cfg.model}"
              f" | 용어집 {len(self.gloss.trans)}개(영어유지 {len(self.gloss.keep)}) | OCR {ocr_desc}"
              f" | 범위 {'데이터시트·도면은 문장만' if self.cfg.scope == 'om' else '전부 번역(병기·BOM·Tag·운전화면 원문)'}")
        print("-" * 72)

    def run_batch(self, files: list[Path]) -> int:
        todo = []
        for f in files:
            # 페이지를 지정한 실행은 항상 새로 만든다 (확인용)
            if not needs_processing(f, self.cfg.force or self.cfg.saved_only or bool(self.args.pages), self.cfg):
                continue
            if self.failed.get(str(f)) == f.stat().st_mtime:
                continue
            todo.append(f)
        if not todo:
            return 0
        n_ok = 0
        for i, src in enumerate(todo, 1):
            if not file_is_ready(src):
                print(f"[{i}/{len(todo)}] {src.name}: 복사 중인 파일 → 다음 확인 때 처리")
                continue
            print(f"[{i}/{len(todo)}] {src.name}")
            try:
                doc = fitz.open(src)
                n = len(doc)
                doc.close()
                self.cfg.pages = parse_pages(self.args.pages, n) if self.args.pages else None
                process_pdf(src, self.cfg, self.backend, self.gloss, self.protector, self.cache, self.ocr)
                if not self.cfg.pages and not self.cfg.saved_only:  # 일부 페이지만 만든 결과는 '완료'로 기록하지 않음
                    save_stamp(src, self.cfg)
                n_ok += 1
                self.failed.pop(str(src), None)
                if config.MOVE_DONE_INPUTS and not self.cfg.saved_only:
                    done = config.INPUT_DIR / config.PROCESSED_DIRNAME
                    done.mkdir(exist_ok=True)
                    shutil.move(str(src), str(done / src.name))
            except KeyboardInterrupt:
                raise
            except FatalAPIError as e:
                # 키/잔액/모델/네트워크 문제: 다음 파일도 똑같이 실패하므로 여기서 멈춘다 (번역된 문구는 저장되어 이어서 진행 가능)
                print(f"  ✘ 번역 중지: {e}", file=sys.stderr)
                print("    (지금까지 번역된 문구는 저장되어 있어, 문제를 해결하고 다시 시작하면 이어서 진행합니다)")
                self.fatal = True
                break
            except Exception as e:  # noqa: BLE001
                self.failed[str(src)] = src.stat().st_mtime if src.exists() else 0
                print(f"  ✘ 실패: {type(e).__name__}: {e}", file=sys.stderr)
                traceback.print_exc()
                print("    (원본 파일을 다시 저장하거나 교체하면 다시 시도합니다)")
        if n_ok:
            update_glossary_xlsx(self.gloss)
        b = self.backend
        if b is not None and (getattr(b, "in_tokens", 0) or getattr(b, "cache_read", 0)):
            cost = b.cost_usd() if hasattr(b, "cost_usd") else None
            print(f"  API 사용량 누적: 입력 {b.in_tokens + b.cache_read + b.cache_write:,} / 출력 {b.out_tokens:,} 토큰"
                  f" (호출 {b.calls}회, 캐시 재사용 {b.cache_read:,})"
                  + (f" · 예상 비용 약 ${cost:.2f}" if cost is not None else "")
                  + (f" · 번역 거절 {b.refusals}건" if b.refusals else ""))
        return n_ok

    def debug_layout(self, files: Optional[list[Path]] = None):
        """번역 없이 문구 인식 상자만 그려서 확인 (글자 겹침 원인 찾기용)"""
        ocr = build_ocr_engine(self.cfg) if self.cfg.ocr_mode != "off" else None
        for src in files or list_input_pdfs():
            doc = fitz.open(src)
            for pg in doc:
                normalize_rotation(pg)
            self.cfg.pages = parse_pages(self.args.pages, len(doc)) if self.args.pages else None
            detach_annotations(doc)  # 주석 속 글자는 번역 대상이 아님 (저장하지 않으므로 복원 불필요)
            units, classes, _, scopes = prepare_units(doc, self.cfg, self.protector, {}, ocr, self.cache,
                                                      file_sha(src), label=src.stem[:20])
            pages = self.cfg.pages if self.cfg.pages is not None else list(range(len(doc)))
            doc.close()
            print(" " * 100, end="\r")
            dst = config.LOG_DIR / f"{src.stem}_LAYOUT_CHECK.pdf"
            draw_layout_debug(str(src), units, pages, str(dst), scopes)
            print(f"{src.name}: 레이아웃 점검 PDF → {dst}")
            for pno in pages[:30]:
                pu = [u for u in units if u.page == pno]
                n_ov = sum(1 for i, a in enumerate(pu) for b in pu[i + 1:]
                           if not (a.rect & b.rect).is_empty and (a.rect & b.rect).height > 1.0)
                ok, why = scopes.get(pno, (True, ""))
                print(f"  p.{pno + 1}: {classes.get(pno, '?')}, 문구 {len(pu)}개, 상자 겹침 {n_ov}쌍, "
                      f"{'번역' if ok else '원문유지'}" + (f" ({why})" if why else ""))
            if os.name == "nt":
                open_folder(dst)

    def estimate(self, files: Optional[list[Path]] = None):
        """번역 없이 비용만 추정 (API 사용 안 함). 파일별 예상 비용과 전체 합계(파일끼리 겹치는 문구는 한 번만)를
        보여 주고, logs 폴더에 CSV 로도 남긴다 (여러 문서 비용을 한 번에 정리·보고할 때)."""
        files = files or list_input_pdfs()
        model = self.cfg.model
        pin, pout = MODEL_PRICES.get(model, next(iter(MODEL_PRICES.values())))

        def tokens(chars: int, n: int) -> tuple[int, int]:
            if not n:
                return 0, 0
            return int(chars / 3.5 + n * 12 + 1100 * max(1, n // 40)), int(chars / 2.2)

        def cost(chars: int, n: int, prices=(pin, pout)) -> float:
            i, o = tokens(chars, n)
            return (i * prices[0] + o * prices[1]) / 1e6

        uniq: dict[str, None] = {}
        rows = []
        tot_items = tot_pages = tot_text_pages = tot_scan = 0
        for k, src in enumerate(files, 1):
            print(f"[{k}/{len(files)}] {src.name} 분석 중…", flush=True)
            try:
                doc = fitz.open(src)
            except Exception as e:  # noqa: BLE001
                print(f"  ! 열 수 없음: {e}")
                rows.append([src.name, 0, 0, 0, 0, 0, 0.0, 0.0, f"열 수 없음: {e}"])
                continue
            self.cfg.pages = parse_pages(self.args.pages, len(doc)) if self.args.pages else None
            self.cfg.ocr_mode = "off"
            detach_annotations(doc)
            units, classes, _, scopes = prepare_units(doc, self.cfg, self.protector, {}, None, None, "")
            pend = [u for u in units if u.status == "PENDING" and tm_get(self.cache, u.text) is None]
            mine = {u.ptxt: None for u in pend}
            new = [t for t in mine if t not in uniq]
            for t in new:
                uniq[t] = None
            n_pages = len(self.cfg.pages) if self.cfg.pages else len(doc)
            n_scope = sum(1 for ok, _ in scopes.values() if not ok)
            n_scan = sum(1 for c in classes.values() if c in ("scanned", "garbled", "forced"))
            text_pages = len({u.page for u in pend})
            c_alone = cost(sum(len(t) for t in mine), len(mine))
            c_add = cost(sum(len(t) for t in new), len(new))
            print(f"  {n_pages}p [{describe_classes(classes)}], 원문유지 페이지 {n_scope}, 번역 필요 {len(pend)}블록 "
                  f"→ 단독 약 ${c_alone:,.2f} (앞 파일과 겹치는 문구 빼면 ${c_add:,.2f})"
                  + (f", 스캔 {n_scan}쪽은 추정 제외" if n_scan else ""))
            rows.append([src.name, n_pages, n_scope, n_scan, len(pend), sum(len(t) for t in mine),
                         round(c_alone, 2), round(c_add, 2), ""])
            tot_items += len(pend)
            tot_pages += n_pages
            tot_text_pages += text_pages
            tot_scan += n_scan
            doc.close()

        tot_chars = sum(len(t) for t in uniq)
        in_tok, out_tok = tokens(tot_chars, len(uniq))
        print(f"\n파일 {len(rows)}개, {tot_pages:,}쪽 | 번역 문구 {tot_items:,}개 (중복 제거 {len(uniq):,}개, {tot_chars:,}자)")
        print(f"예상 API 사용량: 입력 약 {in_tok:,} 토큰 / 출력 약 {out_tok:,} 토큰 (스캔 페이지 OCR 분량은 제외)")
        for m, pr in MODEL_PRICES.items():  # 시스템 프롬프트는 캐시되므로 입력 비용은 이보다 적게 나온다
            print(f"  {m:<20} 예상 비용 약 ${cost(tot_chars, len(uniq), pr):,.2f}" + ("  ← 현재 선택" if m == model else ""))
        scan_extra = 0.0
        if tot_scan:
            # 스캔 쪽은 OCR 전에는 글자 수를 알 수 없다 → 글자층 있는 번역 쪽의 쪽당 평균 글자 수로 대략 환산
            per_page = tot_chars / tot_text_pages if tot_text_pages else 1200.0
            n_scan_txt = max(1, int(len(uniq) / max(1, tot_text_pages) * tot_scan)) if tot_text_pages else tot_scan * 15
            scan_extra = cost(int(per_page * tot_scan), n_scan_txt)
            print(f"  ※ 스캔 페이지 {tot_scan:,}쪽: OCR 후 번역하면 대략 +${scan_extra:,.2f} ({model} 기준, "
                  f"쪽당 {per_page:,.0f}자로 가정 · 도면/데이터시트 스캔이면 원문 유지되어 이보다 적음)")
        try:
            import csv
            out = config.LOG_DIR / f"비용추정_{time.strftime('%Y%m%d_%H%M%S')}.csv"
            with open(out, "w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig: Excel 에서 한글 바로 보임
                w = csv.writer(f)
                w.writerow(["파일", "쪽수", "원문유지 쪽", "스캔 쪽(추정 제외)", "번역 블록", "번역 글자 수",
                            f"단독 예상 비용 USD ({model})", "겹침 제외 추가 비용 USD", "비고"])
                w.writerows(rows)
                w.writerow([])
                w.writerow(["합계 (겹치는 문구는 한 번만)", tot_pages, "", tot_scan, tot_items, tot_chars,
                            round(cost(tot_chars, len(uniq)), 2), "", "스캔 쪽 제외"])
                if tot_scan:
                    w.writerow(["스캔 쪽 OCR 번역 시 대략 추가", "", "", tot_scan, "", "", round(scan_extra, 2), "", "대략값"])
            print(f"\n파일별 비용표 저장: {out}")
        except Exception as e:  # noqa: BLE001
            print(f"! 비용표 저장 실패: {e}")


def doc_context(doc, src: Path) -> str:
    """번역 요청에 붙일 문서 설명: 파일 이름 + PDF 제목 + 첫 쪽의 가장 큰 글자(표지 제목). 짧은 표 머리글·범례의
    뜻(예: 'Standard', 'Seat', 'Max')을 문서 종류에 맞게 고르도록 돕는다. 실패하면 파일 이름만."""
    parts = [src.stem]
    try:
        title = (doc.metadata or {}).get("title") or ""
        if title and title.lower() not in src.stem.lower():
            parts.append(title)
        best = []
        for pno in range(min(2, len(doc))):
            for b in doc[pno].get_text("dict")["blocks"]:
                for ln in b.get("lines", []) if b.get("type") == 0 else []:
                    t = "".join(s["text"] for s in ln["spans"]).strip()
                    sz = max((s["size"] for s in ln["spans"]), default=0)
                    if len(re.findall(r"[A-Za-z]{3,}", t)) >= 1 and len(t) >= 4:
                        best.append((sz, t))
        best.sort(key=lambda x: -x[0])
        for _, t in best[:3]:
            if t not in parts:
                parts.append(t)
    except Exception:  # noqa: BLE001
        pass
    ctx = " | ".join(parts)
    return re.sub(r"[<>]", " ", ctx)[:200]


def open_folder(p: Path):
    try:
        if os.name == "nt":
            os.startfile(str(p))  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=f"{config.APP_TITLE} - O&M Manual 영→한 PDF 번역")
    ap.add_argument("paths", nargs="*", help="번역할 PDF 파일/폴더 (input\\pdf 로 복사 후 처리)")
    ap.add_argument("--once", action="store_true", help="일괄 처리 후 종료 (폴더 감시 안 함)")
    ap.add_argument("--watch", action="store_true", help="일괄 처리 후 input\\pdf 폴더 감시 (기본 동작)")
    ap.add_argument("--force", action="store_true", help="이미 번역된 파일도 다시 생성")
    ap.add_argument("--saved-only", action="store_true",
                    help="API 를 쓰지 않고 이미 저장된 번역만으로 중간본 PDF 만들기 (크레딧 부족으로 멈췄을 때)")
    ap.add_argument("--pages", help="일부 페이지만 처리 (예: 1-5,12)")
    ap.add_argument("--mock", action="store_true", help="API 없이 레이아웃 테스트")
    ap.add_argument("--model", help="Claude 모델 (기본: config.DEFAULT_MODEL)")
    ap.add_argument("--scope", choices=["om", "all"], help="all: 전부 번역(기본, 병기·BOM·Tag 열·운전 화면은 원문) | om: 데이터시트·도면은 문장만 번역")
    ap.add_argument("--strip-annots", action="store_true", help="PDF 마크업(주석)을 결과에서 전부 지움")
    ap.add_argument("--no-ocr", action="store_true", help="OCR 사용 안 함")
    ap.add_argument("--text-scale", type=int, help="번역 글자 크기 %% (원문 대비, 60~100, 기본 92)")
    ap.add_argument("--check", action="store_true", help="설치 상태 점검")
    ap.add_argument("--set-key", action="store_true", help="Claude API 키 다시 입력")
    ap.add_argument("--estimate", action="store_true", help="비용 추정만 (번역할 문구 수·토큰·모델별 예상 비용, API 사용 안 함)")
    ap.add_argument("--debug-layout", action="store_true",
                    help="레이아웃 점검 PDF만 만들기 (API 사용 안 함, logs 폴더에 *_LAYOUT_CHECK.pdf)")
    ap.add_argument("--no-open", action="store_true", help="완료 후 결과 폴더 열지 않기")
    args = ap.parse_args(argv)

    config.ensure_dirs()
    config.load_env()
    setup_logging()
    banner()

    if args.check:
        return check_env()
    if args.set_key:
        ensure_api_key(force_ask=True)
        return 0

    runner = Runner(args)
    if args.estimate:  # 비용 추정은 원본을 input\\pdf 로 복사하지 않고 그 자리에서 읽는다 (대용량 여러 개도 디스크 부담 없음)
        runner.estimate(collect_pdfs(args.paths) if args.paths else None)
        return 0
    dropped = import_dropped(args.paths) if args.paths else []
    if args.debug_layout:
        runner.debug_layout(dropped or None)
        return 0

    runner.prepare()

    files = dropped or list_input_pdfs()
    if not files:
        print(f"input\\pdf 폴더에 PDF가 없습니다. → {config.INPUT_DIR}")
        if os.name == "nt" and not args.once:
            open_folder(config.INPUT_DIR)
    n = runner.run_batch(files) if files else 0
    if n and not args.no_open:
        open_folder(config.OUTPUT_DIR)
    skipped = [f for f in files if not needs_processing(f, False, runner.cfg)] if files and not args.force else []
    if files and n == 0 and skipped:
        print(f"이미 같은 원본·같은 설정으로 번역된 파일 {len(skipped)}개는 건너뛰었습니다. "
              "(다시 만들려면 '이미 번역된 파일도 다시 만들기' 체크)")

    if runner.fatal:
        return 1
    if args.once or args.pages or args.saved_only:
        return 0

    print("\n" + "=" * 72)
    print("  폴더 감시 중: input\\pdf 에 PDF를 넣으면 자동으로 번역합니다.")
    print("  종료하려면 이 창을 닫거나 Ctrl+C 를 누르세요.")
    print("=" * 72)
    runner.cfg.force = False
    try:
        while True:
            time.sleep(config.WATCH_INTERVAL_SEC)
            pending = [f for f in list_input_pdfs() if needs_processing(f, False, runner.cfg)]
            if pending:
                print(f"\n[{time.strftime('%H:%M:%S')}] 새 PDF {len(pending)}개 감지")
                if runner.run_batch(pending) and not args.no_open:
                    open_folder(config.OUTPUT_DIR)
                print("\n  폴더 감시 중... (종료: 창 닫기 또는 Ctrl+C)")
    except KeyboardInterrupt:
        print("\n종료합니다.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n종료합니다.")
        sys.exit(0)
