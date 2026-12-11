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
"""
from __future__ import annotations

import re
from typing import Optional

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
           "el": "그리스어", "etc": "영어 외 언어"}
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


def _lang_score(text: str) -> tuple[int, int, int]:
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


def _is_foreign(text: str) -> Optional[bool]:
    """True: 영어가 아닌 글 / False: 영어(또는 판단 근거 부족) / None: 판단할 낱말이 없음"""
    en, fo, morph = _lang_score(text)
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


def foreign_lang_name(text: str) -> str:
    """영어가 아닌 글의 언어 이름(한글). 로그의 '병기 확인' 시트용 - 대략적인 추정"""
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


_SEG_SPLIT_RE = re.compile(r"\s+[/|]\s+|\s*;\s*|(?<=[.!?:])\s+")


def foreign_words(src: str) -> list[str]:
    """원문 속 외국어 낱말(4글자 이상): 낱말 목록·독일어 낱말 끝·영어에 없는 글자가 든 낱말, 그리고
    ' / ' · 문장 단위로 나눈 조각이 통째로 외국어면 그 조각의 낱말('Use only original spare parts. Nur
    Originalersatzteile verwenden.'). 'para'(=paragraph)처럼 영어로도 쓰는 낱말은 뺀다"""
    src = src or ""
    seg_fo: set[str] = set()
    segs = [x for x in _SEG_SPLIT_RE.split(src) if x.strip()]
    if len(segs) >= 2:
        for seg in segs:
            if _is_foreign(seg):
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
