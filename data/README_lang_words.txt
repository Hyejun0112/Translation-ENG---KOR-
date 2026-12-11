lang_words.json.gz - 병기(여러 나라 말) 판단용 낱말 빈도 사전

내용
  words : 언어별 낱말 → 빈도(zipf × 10). 영어(en), 핀란드어(fi), 스웨덴어(sv), 독일어(de), 이탈리아어(it),
          프랑스어(fr), 스페인어(es), 네덜란드어(nl), 덴마크어(da), 노르웨이어(nb), 폴란드어(pl),
          포르투갈어(pt), 체코어(cs)
  tri   : 언어별 글자 3개 묶음 빈도(log10 × 100) - 사전에 없는 낱말(합성어)의 언어 추정용

출처 / 라이선스
  낱말 빈도는 wordfreq (Robyn Speer, https://github.com/rspeer/wordfreq) 의 자료로 만들었다.
  wordfreq 자료는 Creative Commons Attribution-ShareAlike 4.0 (CC BY-SA 4.0) 라이선스이며,
  이 파일도 같은 라이선스를 따른다. https://creativecommons.org/licenses/by-sa/4.0/

이 파일이 없으면 engines/lang_engine.py 는 예전 방식(낱말 목록 + 글자 모양)으로 판단한다.
