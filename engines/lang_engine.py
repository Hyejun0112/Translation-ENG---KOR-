"""
lang_engine.py - 영어가 아닌 글 판단 (병기 매뉴얼에서 영어만 번역하기)

여러 나라 말이 나란히 적힌 매뉴얼(영어 | 이탈리아어 단, 영어 쪽 / 독일어 쪽 번갈아, 'Ventil / Valve' 같은 표 머리글)에서
영어가 아닌 글까지 번역하면 같은 내용이 두 번 나오고(사업주 제출본에 중복), 외국어 낱말이 쪼개져 엉뚱하게 번역된다.
→ 영어 글만 번역하고 다른 나라 말은 원문 그대로 둔다 (사용자 지시 2026-12-11).

판단 근거
  - 영어 근거: 자주 쓰는 영어 낱말 + 자음으로 끝나는 4글자 이상 낱말(이탈리아어·스페인어는 낱말이 거의 모음으로 끝남)
  - 외국어 근거: 언어별 기능어 목록(관사·전치사·접속사), 이탈리아어 어미(-zione 등), 축약(l'acqua),
    영어에 없는 글자(ä ö ü ß å ø æ ą ę ł ś ż č ř š ž ő ű ı ş ğ …)가 든 낱말, 키릴·그리스 문자 낱말
pdf_engine(번역 단위 판단)과 translation_engine(번역 요청 결과 검사)이 같은 기준을 쓴다.

2026-12-11 보강 (0042·0043 AVS 볼밸브 카탈로그: 핀란드어/영어 병기인데 'Maadoitettu karan rakenne' 처럼
ä·ö 가 없는 핀란드어 줄이 영어로 판정돼 어떤 줄은 번역되고 어떤 줄은 원문으로 남던 문제):
  - 낱말 빈도 사전(data/lang_words.json.gz: 영어 11만 낱말 + 핀란드어·스웨덴어·독일어·이탈리아어·프랑스어·
    스페인어·네덜란드어·덴마크어·노르웨이어·폴란드어·포르투갈어·체코어)으로 낱말마다 영어/외국어를 가린다.
  - 사전에 없는 낱말(핀란드어·독일어 합성어 'lasikuituvahvistettu', 'Wartungsanleitung')은
    언어별 세 글자 묶음(trigram) 빈도로 가린다.
  - 문서에 실제로 나오는 외국어만 비교한다(set_doc_languages): 영어 'stem' 이 네덜란드어 'stem'(목소리) 때문에
    외국어로 오판되지 않게.
  - 사전 파일이 없으면 예전 방식(기능어 목록·어미·글자)으로 판단한다.
  사전 자료: wordfreq (Robyn Speer, CC BY-SA 4.0) 의 낱말 빈도에서 뽑음 - data/README_lang_words.txt
"""
from __future__ import annotations

import functools
import gzip
import json
import os
import re
from typing import Iterable, Optional

# 라틴 낱말(영어 + 서유럽·북유럽·동유럽 글자). × ÷ (U+00D7, U+00F7) 는 글자가 아니므로 뺀다
_W = "A-Za-zÀ-ÖØ-öø-ÿĀ-ſ"
WORD_RE = re.compile(rf"[{_W}]+")
_WORD2_RE = re.compile(rf"[{_W}]{{2,}}")
# 영어에 없는 글자가 든 낱말 = 외국어 낱말 (독일어 Prüfung, 스웨덴어 underhåll, 폴란드어 ciśnienie)
_DIACRITIC_RE = re.compile(r"[äöüßåøæąęłśżźćńčřšžěůťďňőűışğÄÖÜÅØÆĄĘŁŚŻŹĆŃČŘŠŽĚŮŤĎŇŐŰİŞĞ]")
# 인코딩이 깨진 글('Ã¤', 'â€™')은 외국어가 아니다
_MOJIBAKE_RE = re.compile(r"[ÃÂ]|â[€\x80-\x9f]")
# 키릴·그리스 문자 낱말(3글자 이상). 'Δp', 'μm' 같은 기호는 짧아서 해당 없음
_NONLATIN_RE = re.compile(r"[Ѐ-ӿͰ-Ͽ]{3,}")

_EN_WORDS = {
    "the", "and", "of", "to", "is", "are", "be", "must", "with", "for", "this", "that", "from", "by", "all",
    "before", "after", "should", "will", "can", "not", "it", "its", "which", "when", "into", "been", "has", "have",
    "at", "as", "or", "on", "any", "such", "these", "those", "during", "between", "valve", "valves", "pressure",
    "installation", "maintenance", "operation", "instructions", "manual", "directive", "user", "if", "may",
    "only", "where", "each", "other", "than", "also", "their", "they", "you", "your", "do", "does", "out",
    "up", "off", "over", "under", "about", "use", "used", "see", "page", "set",
}
_FOREIGN_WORDS = {
    "it": {"il", "lo", "gli", "di", "del", "della", "delle", "dei", "degli", "dello", "che", "sono", "è", "essere",
           "deve", "devono", "una", "uno", "nel", "nella", "nelle", "negli", "alla", "alle", "ai", "agli", "dal",
           "dalla", "dalle", "sul", "sulla", "sulle", "prima", "dopo", "tutte", "tutti", "tutto", "questo", "questa",
           "quando", "ed", "anche", "sia", "ogni", "valvola", "valvole", "installazione", "manutenzione",
           "istruzioni", "funzionamento", "direttiva", "pressione", "più", "possono", "viene", "vengono", "tra",
           "oppure", "ovvero", "eventuali", "ecc", "utilizzatore", "impianto", "esplosioni", "protezione",
           "prevenzione", "manuale", "uso", "garanzia", "avvertenze", "attenzione", "pericolo", "tenuta"},
    "de": {"der", "das", "und", "ist", "mit", "für", "von", "zu", "den", "dem", "des", "nicht", "auf", "werden",
           "wird", "eine", "einer", "ein", "sind", "bei", "oder", "aus", "nach", "durch", "müssen", "muss", "können",
           "sowie", "über", "unter", "zwischen", "betriebsanleitung", "ventil", "armatur", "druck",
           "sich", "auch", "nur", "wenn", "kann", "beim", "vom", "zur", "zum", "einem", "einen", "eines", "dieser",
           "diese", "dieses", "keine", "werden", "wartung", "betrieb", "sicherheit", "hinweis", "achtung", "gefahr",
           "warnung", "vorsicht", "dichtung", "schrauben", "anlage", "bedienungsanleitung", "inbetriebnahme",
           "benennung", "stück", "menge", "zeichnung", "werkstoff", "gewicht", "die", "sie", "darf", "dürfen", "soll",
           "sollen", "kein", "ob", "ist", "werden", "pumpe", "prüfen", "vor", "verwenden", "beachten", "entfernen",
           "einbauen", "ausbauen", "reinigen", "ersetzen", "austauschen", "überprüfen", "kontrollieren", "montieren",
           "demontieren", "anziehen", "lösen", "öffnen", "schließen", "ersatzteile", "teile", "gehäuse", "laufrad"},
    "fr": {"les", "des", "du", "et", "est", "une", "avec", "dans", "sont", "être", "doit", "doivent", "cette",
           "aux", "ne", "pas", "qui", "que", "lors", "vanne", "vannes", "sécurité", "entretien",
           "pour", "sur", "par", "peut", "selon", "utilisation"},
    "es": {"el", "los", "las", "del", "es", "con", "para", "una", "por", "que", "debe", "deben", "se", "como",
           "válvula", "válvulas", "instalación", "mantenimiento", "presión"},
    "nl": {"het", "een", "van", "voor", "zijn", "wordt", "worden", "niet", "bij", "naar", "deze", "moet", "moeten",
           "kunnen", "ook", "geen", "onderhoud", "klep", "gebruik", "handleiding", "veiligheid", "dat", "te", "controleren",
           "beschadigd", "wordt", "het"},
    "sv": {"och", "att", "för", "som", "är", "på", "eller", "inte", "ska", "skall", "vid", "från", "denna",
           "detta", "ventilen", "underhåll", "säkerhet", "bruksanvisning", "skötsel"},
    "fi": {"ja", "tai", "ei", "että", "ovat", "kun", "jos", "sekä", "tämä", "nämä", "venttiili", "huolto",
           "käyttö", "turvallisuus", "ohje", "asennus"},
    "pl": {"nie", "się", "jest", "oraz", "lub", "dla", "przez", "przed", "należy", "zawór", "ciśnienie", "są",
           "instrukcja", "obsługi", "konserwacja", "bezpieczeństwo"},
}
LANG_KO = {"it": "이탈리아어", "de": "독일어", "fr": "프랑스어", "es": "스페인어", "nl": "네덜란드어",
           "sv": "스웨덴어", "fi": "핀란드어", "pl": "폴란드어", "cyr": "러시아어 등(키릴 문자)",
           "el": "그리스어", "da": "덴마크어", "nb": "노르웨이어", "pt": "포르투갈어", "cs": "체코어", "etc": "영어 외 언어"}
_ALLFO = set().union(*_FOREIGN_WORDS.values())
_FOREIGN_APOS_RE = re.compile(r"(?i)\b(?:l|dell|all|dall|nell|sull|un|quest|d|qu|n|c|j|s)['’][a-zà-ü]")
# 독일어 낱말 끝(합성어): Wartungsanleitung, Gleitringdichtung, Sicherheit, Genauigkeit, Gesellschaft
# 영어에도 쓰는 낱말(Fahrenheit 등)은 제외: 끝이 -heit 라도 독일어 근거가 아니다
_DE_SUFFIX_RE = re.compile(r"(?i)^(?!fahrenheit$)[a-zäöüß]{4,}(?:ung|ungen|heit|keit|schaft)$")
_IT_SUFFIX_RE = re.compile(r"(?i)^[a-zà-ü]{2,}(?:zione|zioni|mento|menti|ità|ibile|abile|issimo)$")
# 영어 매뉴얼에 흔한 명사(끝소리가 a/i/o 인 것 포함): 외국어 판단에서 영어 쪽 근거로 센다
_EN_WORDS |= {
    "spare", "parts", "part", "general", "operating", "rules", "practices", "gate", "check", "swing", "globe",
    "piston", "ratings", "rating", "temperature", "drawing", "section", "list", "components", "assembly",
    "disassembly", "procedure", "warning", "note", "notes", "safety", "explosion", "prevention", "protection",
    "data", "table", "figure", "type", "size", "class", "body", "bonnet", "stem", "wedge", "seat", "gasket",
    "packing", "bolts", "nuts", "zero", "auto", "radio", "ratio", "info", "piano", "also", "into", "onto",
    "via", "per", "pro", "studio", "video", "audio", "portfolio", "scenario", "manifold", "turbo", "logo",
    "bara", "barg", "psia", "psig", "china", "india", "korea", "italia", "nema", "sigma", "delta", "alpha",
    "area", "media", "formula", "criteria", "camera", "extra", "agenda", "silo", "silos", "lasso", "cargo",
    "ammonia", "soda", "lava", "gamma", "beta", "omega", "kilo", "mega", "macro", "micro", "nano", "duo",
}


def _diacritic_words(raw: list[str]) -> int:
    return sum(1 for r in raw if _DIACRITIC_RE.search(r) and not _MOJIBAKE_RE.search(r))


def _old_lang_score(text: str) -> tuple[int, int, int]:
    """(영어 근거, 외국어 낱말 수(낱말 목록·어미·축약 l'·영어에 없는 글자·키릴 문자), 외국어식 끝소리 낱말 수(a/i/o 로 끝나는 4글자 이상))
    영어 근거 = 영어 낱말 목록 + 자음으로 끝나는 4글자 이상 낱말(이탈리아어는 낱말이 거의 모음으로 끝난다:
    'Recommended Tightening Torques', 'USAGE PRECAUTIONS'). 대문자 약어(ANSI, ASME)는 세지 않는다."""
    text = text or ""
    raw = WORD_RE.findall(text)
    ws = [w.lower() for w in raw]
    dia = [bool(_DIACRITIC_RE.search(r)) and not _MOJIBAKE_RE.search(r) for r in raw]
    en = sum(1 for w in ws if w in _EN_WORDS)
    en += sum(1 for r, w, d in zip(raw, ws, dia) if len(w) >= 4 and not d and w not in _EN_WORDS and w not in _ALLFO
              and not _DE_SUFFIX_RE.match(w) and not (r.isupper() and len(r) <= 5) and w[-1] not in "aeiouàèéìòùy")
    best, best_lang = 0, ""
    for lang, vocab in _FOREIGN_WORDS.items():
        n = sum(1 for w in ws if w in vocab)
        if lang == "it":
            n += sum(1 for w in ws if w not in vocab and w not in _EN_WORDS and _IT_SUFFIX_RE.match(w))
        if lang in ("it", "fr"):
            n += len(_FOREIGN_APOS_RE.findall(text))
        if lang == "de":
            n += sum(1 for w in ws if w not in vocab and _DE_SUFFIX_RE.match(w))
        if n > best:
            best, best_lang = n, lang
    # 독일어·네덜란드어·북유럽어·폴란드어는 낱말이 자음으로 끝나는 게 보통이라 '자음 끝 = 영어' 근거를 쓰지 않는다
    # ('Hinweis: Die Pumpe darf nicht trocken laufen.')
    if best >= 2 and best_lang in ("de", "nl", "sv", "fi", "pl"):
        en = sum(1 for w in ws if w in _EN_WORDS)
    # 낱말 목록에 없는 '영어에 없는 글자' 낱말·키릴/그리스 문자 낱말
    best += sum(1 for w, d in zip(ws, dia) if d and w not in _ALLFO) + len(_NONLATIN_RE.findall(text))
    morph = sum(1 for r, w, d in zip(raw, ws, dia) if len(w) >= 4 and not d and w not in _EN_WORDS
                and w[-1] in "aioàìò" and w not in _ALLFO and not _IT_SUFFIX_RE.match(w)
                and not (r.isupper() and len(r) <= 5))
    return en, best, morph


def _old_is_foreign(text: str) -> Optional[bool]:
    """(사전 파일이 없을 때) True: 영어가 아닌 글 / False: 영어(또는 판단 근거 부족) / None: 판단할 낱말이 없음"""
    en, fo, morph = _old_lang_score(text)
    if en == 0 and fo == 0 and morph == 0:
        return None
    nw = len(_WORD2_RE.findall(text or "")) + len(_NONLATIN_RE.findall(text or ""))
    tot = fo + morph
    if tot >= 2 and tot > 2 * en and (fo >= 1 or morph >= 3):
        return True  # 'Disegno in sezione con lista componenti', 'Controllare mensilmente il pacco baderna'
    # 짧은 글은 4글자 이상 외국어 낱말이 있어야 한다 (영어 문서의 Tag 'SA-8182-HCD (ET)', 약어 'ES' 는 해당 없음)
    raw = WORD_RE.findall(text or "")
    fo_long = sum(1 for w in raw if len(w) >= 4 and (w.lower() in _ALLFO or _IT_SUFFIX_RE.match(w)
                                                     or _DE_SUFFIX_RE.match(w)
                                                     or (_DIACRITIC_RE.search(w) and not _MOJIBAKE_RE.search(w))))
    fo_long += len(_NONLATIN_RE.findall(text or ""))
    if en == 0 and (morph >= 2 or (fo_long >= 1 and nw <= 4)):
        return True  # 짧은 제목·부품 이름 'INSTALLAZIONE', 'DIRETTIVA ATEX', 'Flangia premistoppa', 'Prüfdruck'
    return False


def _old_foreign_lang_name(text: str) -> str:
    """(사전 파일이 없을 때) 영어가 아닌 글의 언어 이름(한글)"""
    text = text or ""
    if re.search(r"[Ѐ-ӿ]{3,}", text):
        return LANG_KO["cyr"]
    if re.search(r"[Ͱ-Ͽ]{3,}", text):
        return LANG_KO["el"]
    ws = [w.lower() for w in WORD_RE.findall(text)]
    sc = {lang: sum(1 for w in ws if w in vocab) for lang, vocab in _FOREIGN_WORDS.items()}
    sc["it"] += sum(1 for w in ws if _IT_SUFFIX_RE.match(w)) + len(_FOREIGN_APOS_RE.findall(text))
    low = text.lower()
    sc["de"] += (2 * low.count("ß") + low.count("ü") + low.count("ä") + low.count("ö")
                 + sum(1 for w in ws if _DE_SUFFIX_RE.match(w)))
    sc["sv"] += 2 * low.count("å")
    sc["fi"] += low.count("ää") + low.count("yy")
    sc["pl"] += 2 * sum(low.count(c) for c in "ąęłśżź")
    lang, n = max(sc.items(), key=lambda x: x[1])
    return LANG_KO[lang] if n > 0 else LANG_KO["etc"]


def _en_known(w: str) -> bool:
    """영어로 흔히 쓰는 낱말인가 (영어 사전 빈도 3.0 이상: 'lever', 'gear')."""
    d = _load()
    return bool(d) and d["words"]["en"].get(w.lower(), 0) >= 30


def _en_compound(w: str) -> bool:
    """영어 낱말 둘을 붙여 쓴 낱말 ('Flangeholes' = flange + holes, KR_OM ARI 데이터시트 표 머리글): 두 조각 모두
    4글자 이상의 흔한 영어 낱말이고 다른 나라 말보다 영어로 더 흔할 때 ('Kegelstange' 는 독일어 쪽이 흔해 아님)."""
    d = _load()
    low = w.lower()
    if not d or len(low) < 8 or not low.isalpha():
        return False

    def en_part(x: str) -> bool:
        en = d["words"]["en"].get(x, 0)
        fo = max((d["words"][l].get(x, 0) for l in d["words"] if l != "en"), default=0)
        return en >= 25 and en >= fo

    return any(en_part(low[:k]) and en_part(low[k:]) for k in range(4, len(low) - 3))


def _all_en_known(seg: str) -> bool:
    ws = [w for w in WORD_RE.findall(seg) if len(w) >= 3]
    return bool(ws) and all(_en_known(w) or _en_compound(w) for w in ws)


def _en_piece(seg: str) -> bool:
    """나란히 쓴 조각 하나가 영어인가 ('Valve', 'Opening angle'): 영어 근거만 있고 다른 나라 말 근거는 없다."""
    en, fo, n_en, n_fo, _ = line_lang(seg)
    return n_en > 0 and n_fo == 0 and en >= 1.0


_PAR_SPLIT_RE = re.compile(r"\s*\|\s*|\s+/\s*|\s*/\s+")  # 언어별로 나란히 쓴 글의 구분 (' | ', ' / ')


def _par_en_pieces(segs: list[str]) -> set[int]:
    """나란히 쓴 글('Mitat | Dimensioner | Dimensions (mm)')에서 영어 조각의 번호.
    영어 근거만 있는 조각 + (세 나라 말 이상일 때) 낱말이 모두 흔한 영어 낱말인 조각
    ('Dimensions' 는 프랑스어와 철자가 같아 영어 점수가 0 → 줄 전체가 핀란드어로 원문 유지되고,
     같은 문서의 'Kv arvot | Kv Värden | Kv Value' 는 영어 조각만 번역되어 통일성이 없었다 - 0042_1 57·60쪽)"""
    idx = {i for i, x in enumerate(segs) if _en_piece(x)}
    if not idx and len(segs) >= 3:
        # (낱말 4글자 이상이 있는 조각만: 'Tel. +358 …', 'ISO 4126 - 1' 같은 약어·번호 조각은 영어 근거가 아니다
        #  - 0042_1 바닥글 'ECONOSTO OY | Lukkosalmentie 1, … | Tel. …', 독일 규격 목록 'AD-Merkblatt … / ISO 4126 - 1')
        known = [i for i, x in enumerate(segs) if _all_en_known(x) and re.search(r"[A-Za-z]{4,}", x)]
        if known and len(known) < len(segs):
            idx = set(known)
    if not idx and len(segs) == 2:
        # 두 나라 말을 나란히 쓴 칸('Toleranz | Tolerance ± 0,2 bar', 'Verstellbarkeit | Adjustability' - LAYHER 압력
        # 스위치 독·영 데이터시트): 한쪽이 뚜렷한 외국어(영어 근거 없음)이고 다른 쪽에 외국어 근거가 없으면 그쪽이 영어.
        # 'tolerance'·'cone' 은 다른 나라 말과 철자가 같아 영어 점수가 약해 칸 전체가 독일어로 원문 유지됐다 (STG 0008-0010 1537·1538쪽)
        st = [line_lang(x) for x in segs]
        for i in (0, 1):
            j = 1 - i
            ws_i = re.findall(r"[A-Za-z]{4,}", segs[i])
            if (st[j][2] == 0 and st[j][1] >= 0.75 and st[i][3] == 0 and ws_i
                    and (st[i][0] > 0 or all(word_lang(w.lower())[0] > 0 for w in ws_i))):  # ('Adjustability': 사전에 없음)
                idx = {i}
    return idx
_SEG_SPLIT_RE = re.compile(r"\s+[/|]\s+|\s*;\s*|(?<=[.!?:])\s+")


def _old_foreign_words(src: str) -> list[str]:
    """원문 속 외국어 낱말(4글자 이상): 낱말 목록·독일어 낱말 끝·영어에 없는 글자가 든 낱말, 그리고
    ' / ' · 문장 단위로 나눈 조각이 통째로 외국어면 그 조각의 낱말('Use only original spare parts. Nur
    Originalersatzteile verwenden.'). 'para'(=paragraph)처럼 영어로도 쓰는 낱말은 뺀다"""
    src = src or ""
    seg_fo: set[str] = set()
    segs = [x for x in _SEG_SPLIT_RE.split(src) if x.strip()]
    if len(segs) >= 2:
        for seg in segs:
            if _old_is_foreign(seg):
                seg_fo.update(w for w in WORD_RE.findall(seg) if len(w) >= 3)
    return [w for w in WORD_RE.findall(src) if (len(w) >= 4 or w in seg_fo) and w.lower() not in _EN_WORDS
            and w.lower() not in ("para",)
            and (w in seg_fo or w.lower() in _ALLFO or _DE_SUFFIX_RE.match(w)
                 or (_DIACRITIC_RE.search(w) and not _MOJIBAKE_RE.search(w)))]


def foreign_dropped(src: str, ko: str) -> bool:
    """영어+다른 나라 말이 한 문구에 섞인 원문('Ventil / Valve')의 번역문에서 외국어 부분이 원문 그대로 남지 않았는가
    (= 외국어까지 번역해 버림 → 다시 요청). 외국어 낱말이 없는 보통 영어 문구는 False"""
    if not ko:
        return False
    fo = foreign_words(src)
    return bool(fo) and not all(w in ko for w in fo)


# ─── 낱말 빈도 사전 판단 (2026-12-11) ────────────────────────────────────────────────────────────────
_DATA_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "lang_words.json.gz")
_DICT: Optional[dict] = None
_DICT_TRIED = False
_DOC_LANGS: Optional[frozenset] = None  # 이 문서에 나오는 외국어 (None = 모든 언어와 비교)


def _load() -> Optional[dict]:
    global _DICT, _DICT_TRIED
    if not _DICT_TRIED:
        _DICT_TRIED = True
        try:
            with gzip.open(_DATA_PATH, "rt", encoding="utf-8") as f:
                _DICT = json.load(f)
        except Exception:  # noqa: BLE001 - 사전이 없으면 예전 방식
            _DICT = None
    return _DICT


def set_doc_languages(langs: Optional[Iterable[str]]) -> None:
    """지금 처리하는 문서에 나오는 외국어(detect_doc_languages 결과). None 이면 모든 언어와 비교."""
    global _DOC_LANGS
    new = frozenset(langs) if langs is not None else None
    if new != _DOC_LANGS:
        _DOC_LANGS = new
        _line_cached.cache_clear()
        _word_cached.cache_clear()


def _foreign_langs() -> list[str]:
    d = _load()
    if not d:
        return []
    allfo = [k for k in d["words"] if k != "en"]
    if _DOC_LANGS is None:
        return allfo
    return [k for k in allfo if k in _DOC_LANGS]


def _tri(w: str, lang: str) -> float:
    t = _DICT["tri"][lang]
    fl = t["_floor"]
    s = "^" + w + "$"
    n = len(s) - 2
    return sum(t.get(s[i:i + 3], fl) for i in range(n)) / (100.0 * n)


# 언어와 상관없는 단위·약어 (어느 나라 말에도 쓰인다: 'mm', 'kg', 'min', 'no.', 'info', 'byte')
_NEUTRAL = {
    "mm", "cm", "dm", "km", "kg", "mg", "kn", "kw", "kva", "kwh", "mw", "nm", "min", "max", "sek", "sec", "std",
    "nr", "no", "nro", "pos", "ref", "typ", "info", "byte", "bytes", "bit", "bits", "www", "com", "http", "https",
    "pdf", "ok", "ex", "led", "pc", "pcs", "st", "ca", "approx", "aisi", "din", "iso", "en",
    "atex", "ip", "pn", "dn", "psi", "kv", "cv", "bar", "rpm", "hz", "vac", "vdc", "ac", "dc", "lcd", "plc", "usb",
    "tel", "fax", "resp", "techn", "usgph", "gph", "gpm", "rev", "ed", "art", "mod",
    # 압력 단위·재료 등급·원소 기호·줄임말: 'Air in Nm³/h (0°C; 1,013 bara)' 의 'bara'(절대압)가 스웨덴어 'bara'(오직)로,
    # 재료 코드 'SA479 Gr.316 Ti' 가 이탈리아어로 읽혀 표 머리·재료 칸이 원문으로 남던 문제 (ARI 안전밸브 기술자료)
    "bara", "barg", "psia", "psig", "gr", "ti", "incl", "fig", "figs", "sp",
}
# 플랜트·밸브 영어 기술 낱말: 철자가 같은 외국어 낱말('lever' 스웨덴어 '산다', 'vent' 프랑스어 '바람',
# 'positioner' 스웨덴어 복수형)보다 영어로 본다 → 영어 매뉴얼 표의 'Lever, open' 이 외국어로 원문 유지되던 문제
_EN_TECH = {
    "lever", "levers", "vent", "vents", "bonnet", "bonnets", "positioner", "positioners", "gland", "glands",
    "stem", "stems", "stud", "studs", "nut", "nuts", "piston", "pistons", "rotor", "rotors", "stator", "stators",
    "damper", "dampers", "orifice", "orifices", "graphite", "gastight", "handwheel", "disk", "disks", "fan", "fans",
    # 커플링 'DKM spacer' 의 spacer(폴란드어 '산책')가 외국어로 보여 원문 유지됐다 (STG 0008-0010 938쪽)
    "spacer", "spacers", "hose", "hoses", "skid", "skids", "vane", "vanes", "adapter", "adapters",
    # 도장 사양 '30-40 um primer' 의 primer(스페인어 '첫째')가 외국어로 보여 원문 유지 (STG 0008-0010 1365쪽)
    "primer", "primers",
    # Danfoss 'Interval timer' 의 timer(덴마크어·노르웨이어 '시간')가 외국어로 보여 원문 유지 (STG 0008-0010 1562쪽)
    "timer", "timers", "vibration", "vibrations", "sine", "formula", "formulas",
}
_LETTERS_RE = re.compile(rf"(?<![0-9{_W}])[{_W}]+(?![0-9{_W}])")  # 숫자에 붙은 글자('0xE8', 'H2O')는 빼고
_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)\S+|\S+@\S+\.\w+|\b\S+\.(?:com|fi|se|de|it|fr|es|net|org)\b")


@functools.lru_cache(maxsize=200000)
def _word_cached(w: str, cap: bool) -> tuple[float, str, bool]:
    """(영어 쪽 점수 - 외국어 쪽 점수, 가장 가까운 외국어, 사전에 있는 낱말인가). 양수 = 영어.
    w 는 소문자, cap = 원문이 대문자로 시작(고유명사일 수 있음)"""
    d = _DICT["words"]
    langs = _foreign_langs()
    e = d["en"].get(w, 0) / 10.0
    fl, f = "", 0.0
    for lg in langs:
        z = d[lg].get(w, 0) / 10.0
        if z > f:
            fl, f = lg, z
    if w in _NEUTRAL:
        return 0.0, "", True
    if w in _EN_TECH:
        return 1.5, "", True
    if e or f:
        diff = e - f
        if e >= 3.8:
            # 영어 매뉴얼이 기본: 영어로 흔히 쓰는 낱말은 다른 나라 말과 겹쳐도 영어 쪽 ('type', 'cause', 'lever')
            # → 영어 사전에 흔한 낱말은 외국어 근거가 되더라도 약하게만 ('die' 독일어 관사 정도)
            diff = max(diff + (1.0 if e >= 4.2 else 0.5), -1.0)
        else:
            # 영어로 드문 낱말(인명·지명이 섞임: 핀란드어 'kara', 'karan' 이 영어 사전엔 이름으로 있다)은 영어 근거가 약하다
            diff = min(diff, 0.5)
            if cap and f < 3.0:
                diff *= 0.4  # 드문 대문자 낱말은 상표·이름일 수 있다 ('Viton', 'Onninen')
        if not f and e:
            diff = max(diff, 1.0)  # 영어 사전에만 있는 낱말 (드문 낱말이라도 영어)
        if not e and f:
            diff = min(diff, -1.0)
        if abs(diff) < 0.5 or (e >= 3.0 and -0.6 < diff < 0):
            # (영어로도 꽤 쓰는 낱말이 외국어 쪽으로 조금만 앞서면 판단 근거가 못 된다: 절 제목 '2.1.7. Fixation'
            #  - 영어 3.3 / 프랑스어 3.8 - 이 프랑스어로 보여 번역되지 않았다, STG 0008-0010 19·28쪽)
            return 0.0, fl, True
        return max(-3.0, min(3.0, diff)), fl, True
    if len(w) < 4 or not langs:
        return 0.0, "", False
    if _DIACRITIC_RE.search(w):
        best = max(langs, key=lambda lg: _tri(w, lg))
        return -1.5, best, False
    te = _tri(w, "en")
    best = max(langs, key=lambda lg: _tri(w, lg))
    diff = (te - _tri(w, best)) * 3.0
    if cap:
        diff *= 0.5  # 사전에 없는 대문자 낱말은 상표·이름일 수 있다 ('Ecostar', 'Valbia')
    if abs(diff) < 0.5:
        return 0.0, best, False
    return max(-2.0, min(2.0, diff)), best, False


def word_lang(raw: str) -> tuple[float, str, bool]:
    """낱말 하나의 언어 점수 (양수 = 영어, 음수 = 외국어). 사전이 없거나 짧은 대문자 약어는 0"""
    if not _load():
        return 0.0, "", False
    if len(raw) < 2 or _MOJIBAKE_RE.search(raw):
        return 0.0, "", False
    w = raw.lower()
    if raw.isupper() and len(raw) <= 4 and _DICT["words"]["en"].get(w, 0) < 45:
        # 대문자 약어 ('PTFE', 'WCB')는 세지 않는다 - 'THE', 'AND' 같은 흔한 영어 낱말과
        # 영어엔 없고 외국어로 흔한 낱말('NIMI', 'KPL', 'OSA')은 센다
        if _DICT["words"]["en"].get(w, 0) >= 25 or not any(
                _DICT["words"][lg].get(w, 0) >= 40 for lg in _foreign_langs()):
            return 0.0, "", False
    cap = raw[:1].isupper() and not raw.isupper()
    return _word_cached(w, cap)


def sc_abbr_ok(text: str, m) -> bool:
    """대문자로 시작하는 짧은 낱말 뒤의 '.' 이 문장 끝 마침표가 아니라 줄임말 점인가:
    뒤에 글이 더 없거나(줄 끝 'Ind.') 소문자·숫자·기호가 이어지면 줄임말로 본다"""
    rest = text[m.end() + 1:].lstrip()
    return not rest or not rest[:1].isupper() or m.start() > 0


_HYPHEN_JOIN_RE = re.compile(r"\b([A-Za-z]{2,})[-\u2010\u00ad]\s*([a-z]{2,})\b")


@functools.lru_cache(maxsize=100000)
def _line_cached(text: str) -> tuple[float, float, int, int, str]:
    en = fo = 0.0
    n_en = n_fo = 0
    votes: dict = {}
    text = _URL_RE.sub(" ", text)
    t2 = re.sub(r"[A-Za-z]+-\s*$", " ", text)  # 줄끝 하이픈 조각('Num-')은 빼고
    # 줄바꿈 하이픈이 남은 낱말('tem-perature')은 이어 붙인 낱말이 사전에 있으면 붙여서 본다
    # ('tem' 이 포르투갈어로 세져 'Min. – max. ambient tem-perature' 가 외국어로 원문 유지됐다 - STG 0008-0010 864쪽)
    d = _load()
    if d:
        t2 = _HYPHEN_JOIN_RE.sub(
                    lambda m: (m.group(1) + m.group(2)) if any(
                        v.get((m.group(1) + m.group(2)).lower(), 0) for v in d["words"].values()) else m.group(0), t2)
    for mm in _LETTERS_RE.finditer(t2):
        r = mm.group(0)
        if len(r) <= 4 and r[:1].isupper() and t2[mm.end():mm.end() + 1] == "." and sc_abbr_ok(t2, mm):
            continue  # 줄임말 'Ind.'(Indicator), 'Ext.' - 덴마크어 'ind' 등으로 세지 않는다 (0041 문서 목록 4쪽)
        sc, lg, _ = word_lang(r)
        if sc > 0:
            en += sc
            n_en += 1
        elif sc < 0:
            fo -= sc
            n_fo += 1
            votes[lg] = votes.get(lg, 0.0) - sc
    nl = len(_NONLATIN_RE.findall(text))
    if nl:
        fo += 2.0 * nl
        n_fo += nl
        votes["cyr" if re.search(r"[Ѐ-ӿ]{3,}", text) else "el"] = 2.0 * nl
    lang = max(votes.items(), key=lambda x: x[1])[0] if votes else ""
    return en, fo, n_en, n_fo, lang


def line_lang(text: str) -> tuple[float, float, int, int, str]:
    """글 한 줄(문구)의 (영어 점수 합, 외국어 점수 합, 영어 낱말 수, 외국어 낱말 수, 외국어 이름 코드)"""
    return _line_cached(text or "")


def detect_doc_languages(texts: Iterable[str]) -> Optional[frozenset]:
    """문서 글에서 실제로 쓰인 외국어를 찾는다: 사전에서 영어보다 그 언어 쪽이 뚜렷한 낱말(점수 -1.5 이하)을
    언어별로 세어, 가장 많은 언어의 5% 이상이고 8낱말 이상인 언어. 사전이 없으면 None."""
    if not _load():
        return None
    old = _DOC_LANGS
    set_doc_languages(None)
    cnt: dict = {}
    seen: set = set()
    for t in texts:
        for r in WORD_RE.findall(t or ""):
            if len(r) < 3 or r.lower() in seen:
                continue
            seen.add(r.lower())
            sc, lg, known = word_lang(r)
            if sc <= -1.5 and known and lg:
                cnt[lg] = cnt.get(lg, 0) + 1
    set_doc_languages(old)
    if not cnt:
        return frozenset()
    top = max(cnt.values())
    return frozenset(lg for lg, n in cnt.items() if n >= 8 and n >= 0.05 * top)


def _lang_score(text: str) -> tuple[int, int, int]:
    """(영어 낱말 수, 외국어 낱말 수, 0) - 사전이 없으면 예전 방식 (영어 근거, 외국어 근거, 외국어식 끝소리)"""
    if not _load():
        return _old_lang_score(text)
    _, _, n_en, n_fo, _ = line_lang(text)
    return n_en, n_fo, 0


_EN_LABEL_RE = re.compile(r"\s*([A-Za-z][A-Za-z.]*(?: [A-Za-z.]+){0,2})\s*:\s+\S")


_PAREN_QUOTE_RE = re.compile(r"\([^()]*\)|[\"“„][^\"“”„]*[\"”]")


def _is_foreign(text: str) -> Optional[bool]:
    """True: 영어가 아닌 글 / False: 영어(또는 영어가 섞인 글, 판단 근거 부족) / None: 판단할 낱말이 없음"""
    if not _load():
        return _old_is_foreign(text)
    en, fo, n_en, n_fo, _ = line_lang(text)
    if not n_en and not n_fo:
        return None
    segs = [x for x in _PAR_SPLIT_RE.split(text or "") if x.strip()]
    if len(segs) >= 2 and _par_en_pieces(segs):
        return False  # 'Kv arvot | Kv Värden | Kv Value': 영어 조각이 있는 나란히 쓰기 → 영어 조각만 번역 (섞인 문구)
    core = _PAREN_QUOTE_RE.sub(" ", text or "")
    if core != text and n_fo:
        c_en, c_fo, c_ne, _, _ = line_lang(core)
        if c_ne >= 2 and c_fo <= 0.3 * c_en:
            return False  # 영어 글 + 괄호·따옴표 속 외국어 원어('German Institute for Standardisation (Deutsches Institut für
            #               Normung)' - STG 0008-0010 2418쪽 약어표): 영어를 번역하고 원어는 그대로 두는 섞인 문구
    m_lab = _EN_LABEL_RE.match(text or "")
    if m_lab and line_lang(m_lab.group(1))[0] > 0 and line_lang(m_lab.group(1))[1] == 0:
        return False  # 영어 항목 이름 + 외국 회사명('Supplier: BOLL & KIRCH FILTERBAU'): 이름만 번역하는 섞인 문구
        #               ('Supplier: VESCONTROL' 은 섞인 문구인데 독일어 회사명만 통째 원문 - STG 0008-0010 1371쪽)
    if fo >= 0.9 and fo > 1.5 * en:
        return True
    if en == 0 and fo >= 0.5:
        return True  # 사전에 없는 외국어 합성어 하나뿐인 칸 ('Lautasjouset', 'Lukituslevy')
    return False


def is_english(text: str) -> bool:
    """뚜렷한 영어 글 (줄 잇기에서 언어가 바뀌는 곳 판단용)"""
    if not _load():
        return False
    en, fo, _, _, _ = line_lang(text)
    return en >= 1.5 and fo <= 0.3 * en


def language_switch(a: str, b: str) -> bool:
    """윗줄과 아랫줄이 서로 다른 언어인가 (한쪽은 뚜렷한 영어, 다른 쪽은 뚜렷한 외국어).
    병기 문서에서 핀란드어 줄과 영어 줄이 한 문단으로 묶이면 외국어까지 함께 번역된다 → 문단을 끊는다."""
    if not _load():
        return False
    # (줄 끝 하이픈은 '-' 말고 U+2010 '‐'·U+00AD 도 있다: 'Factory set‐' / 'ting:', 'potentiome‐' / 'ter' - STG 2524·2554·2597)
    ma, mb = re.search(r"([A-Za-z]{2,})[-\u2010\u00ad]\s*$", a or ""), re.match(r"\s*([a-z]{2,})", b or "")
    if ma and mb and (_en_known(ma.group(1) + mb.group(1))
                      # 사전에 없는 긴 영어 낱말('potentiome‐' / 'ter'): 윗줄이 영어이고 아랫줄은 그 낱말 끝 조각뿐
                      or (len(WORD_RE.findall(b)) == 1 and line_lang(a)[0] > 0 and line_lang(a)[1] <= 0.3 * line_lang(a)[0])):
        return False  # 줄 끝 하이픈으로 나뉜 영어 낱말('… clean it if neces-' / 'sary.' 의 'sary' 가 폴란드어로 보여
        #               목록 항목 끝 조각이 따로 떨어졌다 - STG 0008-0010 1150쪽)
    ea, fa, _, _, _ = line_lang(a)
    eb, fb, _, _, _ = line_lang(b)
    a_fo = fa >= 0.9 and ea <= 0.3 * fa
    b_fo = fb >= 0.9 and eb <= 0.3 * fb

    def plain_en(t: str, f: float) -> bool:
        # 외국어 근거가 전혀 없고 흔한 영어 낱말(4글자 이상)이 있는 짧은 줄 ('Torque lbft at Δp 232 PSI':
        # 'torque' 는 프랑스어에도 있어 영어 점수가 0 이다 → is_english 로는 못 잡는다)
        return f == 0 and any(len(w) >= 4 and _en_known(w) for w in WORD_RE.findall(t))
    return ((a_fo and (is_english(b) or plain_en(b, fb))) or (b_fo and (is_english(a) or plain_en(a, fa))))


def foreign_lang_name(text: str) -> str:
    """영어가 아닌 글의 언어 이름(한글). 로그의 '병기 확인' 시트용 - 대략적인 추정"""
    if not _load():
        return _old_foreign_lang_name(text)
    lang = line_lang(text)[4]
    return LANG_KO.get(lang, LANG_KO["etc"])


_SYMBOL_ABBR = ("max", "min", "int", "ext", "nom", "in", "out", "a", "i", "d", "o")


@functools.lru_cache(maxsize=4096)
def _en_abbr_of(low: str) -> bool:
    """'oper' 처럼 마침표를 찍어 줄여 쓴 낱말이 흔한 영어 낱말('operating')의 앞부분인가"""
    d = _load()
    if not d or len(low) < 3:
        return False
    return any(w.startswith(low) and len(w) >= len(low) + 2 and f >= 40 for w, f in d["words"]["en"].items())


def _en_loan(w: str) -> bool:
    """영어 낱말로도 흔히 쓰고 다른 나라 말 빈도와 비슷한 낱말 ('Headquarter' 영 25 / 독 24).
    'Lager'(영 32 / 독 46)·'Bild'(26 / 54) 처럼 다른 나라 말 쪽이 뚜렷이 흔하면 아니다"""
    d = _load()
    if not d:
        return False
    low = w.lower()
    en = d["words"]["en"].get(low, 0)
    fo = max((d["words"][l].get(low, 0) for l in d["words"] if l != "en"), default=0)
    return en >= 20 and en >= fo - 5


def interleaved_languages(text: str) -> bool:
    """나란한 언어별 단이 줄마다 번갈아 섞여 읽힌 글인가 ('Nur fur statische Einsatzbedin- | Suitable for static operating |
    gungen geeignet. …' - STG 0008-0010 9793쪽 Rittal 3개 언어 설명서). 영어 → 외국어 → 다시 영어로
    되돌아오면 섞인 것이다. 언어별로 한 번씩 이어 쓴 병기('Montage … Assembly … Notice …')와 빗금으로 나눈 병기
    ('Schutzart/Protection category/Indice')는 해당 없음 (영어 조각만 번역한다)."""
    if not _load():
        return False
    ws = [w for w in WORD_RE.findall(text or "") if len(w) >= 2]
    if len(ws) < 10 or (text or "").count("/") >= 2:
        return False
    runs: list = []  # [언어(True=영어), 점수 합, 낱말 수]
    for w in ws:
        sc = word_lang(w)[0]
        if abs(sc) < 1.0:
            continue  # 여러 언어에 다 있는 낱말
        if runs and runs[-1][0] == (sc > 0):
            runs[-1][1] += abs(sc)
            runs[-1][2] += 1
        else:
            runs.append([sc > 0, abs(sc), 1])
    strong = [r[0] for r in runs if r[1] >= 3.0 and r[2] >= 2]
    seq = [x for i, x in enumerate(strong) if i == 0 or strong[i - 1] != x]
    return seq.count(True) >= 2  # (독일어 → 영어 → 프랑스어로 한 번씩 이어 쓴 병기는 영어가 한 번뿐)


def foreign_words(src: str) -> list[str]:
    """원문 속 외국어 낱말(번역문에 원문 그대로 남아야 하는 낱말): 사전·글자 묶음으로 외국어인 낱말,
    그리고 ' / ' · 문장 단위로 나눈 조각이 통째로 외국어면 그 조각의 3글자 이상 낱말."""
    if not _load():
        return _old_foreign_words(src)
    src = src or ""
    seg_fo: set[str] = set()
    l_en, l_fo, l_nen, _, _ = line_lang(src)
    en_line = l_en >= 2.0 and l_en >= 2.5 * l_fo  # 영어 근거가 훨씬 많은 줄: 약한 외국어 판정은 믿지 않는다
    segs = [x for x in _SEG_SPLIT_RE.split(src) if x.strip()]
    if len(segs) >= 2:
        for seg in segs:
            if _is_foreign(seg):
                if en_line and _all_en_known(seg):
                    continue  # 'Lever / Gear unit' 의 Lever (스웨덴어 낱말과 철자만 같은 영어 낱말)
                sw = WORD_RE.findall(seg)
                if (len(sw) == 1 and l_nen >= 1 and seg.strip().lstrip("*").startswith(sw[0])
                        and re.search(r"\b" + re.escape(sw[0]) + r"\.", seg) and _en_abbr_of(sw[0].lower())
                        and _load()["words"]["en"].get(sw[0].lower(), 0) >= 20):
                    continue  # 영어 줄의 줄임말 조각 'Oper.'(=Operating, 0009 523~528쪽)
                seg_fo.update(w for w in WORD_RE.findall(seg) if len(w) >= 3)
    # 나란히 쓰기('Backslagsventil 2026 | Check valve 2026 | Takaiskuventtiili 2026'): 영어 조각이 따로 있으면
    # 영어 근거가 없는 다른 조각은 다른 나라 말이다 (사전에 없는 낱말이라도)
    par = [x for x in _PAR_SPLIT_RE.split(src) if x.strip()]
    par_en = _par_en_pieces(par) if len(par) >= 2 else set()
    if par_en:
        for k, seg in enumerate(par):
            if k in par_en:
                continue  # 영어 조각 (번역할 부분)
            s_ne, s_nf = line_lang(seg)[2:4]
            seg_ws = [w for w in WORD_RE.findall(seg) if len(w) >= 3]
            if (s_ne == 0 and not ((en_line or not s_nf) and _all_en_known(seg))
                    and not (len(seg_ws) == 1 and s_nf <= 1 and _en_loan(seg_ws[0]))):  # 'Headquarter / Factory' (0009)
                seg_fo.update(w for w in WORD_RE.findall(seg) if len(w) >= 2)  # 'Lkm St | Qty' 의 St 까지
    # 줄바꿈 하이픈으로 잘린 영어 낱말의 조각('Identifica-tion' 의 'Identifica' 가 스페인어로 보임 - STG 0008-0010 905쪽)
    hy_en: set = set()
    d0 = _load()
    for m in _HYPHEN_JOIN_RE.finditer(src):
        j = (m.group(1) + m.group(2)).lower()
        if d0["words"]["en"].get(j, 0) >= 20 and word_lang(j)[0] >= 0:
            hy_en.update((m.group(1), m.group(2)))
    out = []
    for w in WORD_RE.findall(src):
        if w in hy_en:
            continue
        if w in seg_fo:
            out.append(w)
            continue
        if len(w) < 4 or w.lower() in ("para",):
            continue
        if w[0] in "Øø" and (w[1:].lower() in _SYMBOL_ABBR or _en_known(w[1:])):
            continue  # 지름 기호를 붙여 쓴 영어 줄임말 ('Ømax. 11 mm', 0009 509쪽)
        sc, _, _ = word_lang(w)
        if sc <= (-2.0 if en_line and _en_known(w) else -1.0):
            d = _load()
            en_f = d["words"]["en"].get(w.lower(), 0) if d else 0
            l_nfo = line_lang(src)[3]
            if (l_nen >= 1 and l_nfo <= 1 and en_f >= 20 and re.search(r"\b" + re.escape(w) + r"\.", src)
                    and _en_abbr_of(w.lower())):
                continue  # 영어 줄 속 줄임말 'Oper.'(=Operating) 이 독일어 'Oper' 와 철자만 같음 (0009 523~528쪽)
            if l_nen == 0 and l_nfo <= 1 and en_f >= 30 and len(WORD_RE.findall(src)) == 1:
                continue  # 홀로 쓴 영어 낱말 'Homepage :' (0009 499쪽)
            if (l_en >= l_fo or l_nen >= 1) and d and d["words"]["en"].get(w.lower(), 0) >= 15:
                continue  # 영어 줄 속의 영어 낱말이 프랑스어 낱말과 철자만 같음 ('NEXT DISPOSITION', 'PRESSURE LIMITER',
                #           'GENERATOR EXCITER', 'oil absorber' - STG 0008-0009 병기 확인 58건 오탐)
            out.append(w)
    if ((en_line or (l_nen >= 4 and line_lang(src)[3] <= 1)) and not seg_fo and len(out) == 1
            and not _DIACRITIC_RE.search(out[0])):
        return []  # 영어 문장 속 낱말 하나만 외국어처럼 보임('See accordant protocol.'): 영어 문장의 드문 낱말
        #            ('Volatile solvents such as benzine, …' 의 benzine 은 네덜란드어 사전에만 있다 - STG 0008-0010 1279쪽)
    return out

