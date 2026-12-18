"""AgriGap Gerçek Sorunlar taraması.

Amaç: her ürün için tarımdaki GERÇEK sorunları yalnızca makalelerden değil, haberlerden, kurum açıklamalarından ve
ulusal bildirilerden de çıkarmak. Sorunlar kaynaklı olmak zorundadır; kaynağı olmayan sorun yayınlanmaz.

Akış (ürün başına):
  1. Kaynak toplama (yapay zekâsız, ücretsiz, anahtarsız):
     - Google News RSS: Türkçe, İspanyolca, İngilizce haber başlıkları (son `since_years` yıl)
     - GDELT DOC API: Türkiye ve İspanya kaynaklı son 3 ayın haberleri
     - OpenAlex: Türkçe ve İspanyolca ulusal yayın/bildiriler + TR/ES yazarlı İngilizce "sorun/kısıt" yayınları
  2. Gemini (ücretsiz katman, GEMINI_API_KEY) YALNIZCA bu kaynakları okur ve sorun listesi çıkarır. Çözüm önermez.
  3. Otomatik kontroller (yapay zekâsız): her sorunun en az bir kaynağı olmalı, kaynak kimlikleri pakette olmalı,
     yazılan her sayı (%, ton, TL, kg/da…) atıf yapılan kaynağın metninde geçmeli. Geçmeyen sorun reddedilir ve
     gerekçesiyle kayıtta kalır.
  4. Kanıt gücü kural tabanlıdır: kaynak sayısı ve kaynak türü çeşitliliği (haber + yayın).

Çıktı: problems/<ürün>.json, problems/index.json, problems/last_run.json
GEMINI_API_KEY yoksa yalnızca kaynaklar kaydedilir (durum: sources_only).

Kullanım:
    python scripts/problem_scan.py                 # sıradaki ürünler (config.per_run)
    python scripts/problem_scan.py --crops c40,c43 # belirli ürünler
    python scripts/problem_scan.py --crops c40 --fixture tests/fixture.json --mock   # çevrimdışı deneme
"""

import argparse
import email.utils
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hub_engine as hub  # noqa: E402
import idea_cards as ic  # noqa: E402  (Gemini istek ve model seçimi ortak)
import source_scan as ss  # noqa: E402  (OpenAlex istek ve özet çözme ortak)

ROOT = hub.ROOT
PDIR = ROOT / "problems"
CFG = json.loads((PDIR / "config.json").read_text(encoding="utf-8"))
MCFG = json.loads((ROOT / "core" / "matrix_config.json").read_text(encoding="utf-8"))
CROPS = {c["key"]: c for c in MCFG["crops"]}
UA = ss.UA

CATEGORIES = ["harvest_mech", "labour", "pest_disease", "water_climate", "input_cost", "postharvest_storage",
              "market_price", "regulation", "quality_safety", "soil", "other"]
VOICES = ["farmer", "federation", "researcher", "government", "industry", "media"]
REGIONS = ["TR", "ES", "EU", "global"]

NUM_RX = re.compile(r"(\d+[.,]?\d*)\s?(%|‰|tl|try|€|eur|usd|\$|ton|t/ha|kg/ha|kg/da|kg|da|ha|kwh)\b", re.IGNORECASE)
PCT_RX = re.compile(r"%\s?(\d+[.,]?\d*)")


def now():
    return datetime.now(timezone.utc)


def load(p, default=None):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def save(p, data):
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def http_get(url, timeout=40):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "tr,es,en"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def clean(s, n=700):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = re.sub(r"\s+", " ", s).strip()
    return s[:n]


def names(key):
    c = CROPS[key]
    tr = [c["tr"].split(" & ")[0].lower()] + [w for w in c.get("tr_words", []) if w.lower() != c["tr"].lower()]
    en = c["label_en"].split(" & ")[0].lower()
    es = CFG["es_names"].get(key, en)
    return {"tr": tr[:2], "en": en, "es": es}


def or_terms(words):
    return " OR ".join(words)


# ---------- 1. kaynak toplama ----------

def google_news(key, log):
    nm, cut = names(key), now() - timedelta(days=365 * CFG["since_years"])
    locales = {"tr": ("tr", "TR", "TR:tr"), "es": ("es", "ES", "ES:es"), "en": ("en-GB", "GB", "GB:en")}
    out = []
    for lang, (hl, gl, ceid) in locales.items():
        crop = " OR ".join(f'"{w}"' for w in (nm["tr"] if lang == "tr" else [nm[lang]]))
        q = f"({crop}) ({or_terms(CFG['news_terms'][lang])})"
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": q, "hl": hl, "gl": gl, "ceid": ceid})
        try:
            root = ET.fromstring(http_get(url))
        except Exception as e:  # tek kaynak düşerse diğerleri devam eder
            log.append(f"google_news/{lang}: {type(e).__name__}")
            continue
        n = 0
        for it in root.iter("item"):
            try:
                d = email.utils.parsedate_to_datetime(it.findtext("pubDate"))
            except Exception:
                d = None
            if d and d < cut:
                continue
            title = clean(it.findtext("title"), 300)
            src = it.find("source")
            outlet = src.text if src is not None else ""
            if outlet and title.endswith(" - " + outlet):
                title = title[: -len(outlet) - 3]
            out.append({"type": "news", "lang": lang, "title": title, "text": "", "outlet": outlet,
                        "date": d.strftime("%Y-%m-%d") if d else "", "url": it.findtext("link") or "", "via": "Google News"})
            n += 1
            if n >= 30:
                break
        log.append(f"google_news/{lang}: {n}")
        time.sleep(1)
    return out


def gdelt_search(names, log, maxrecords=40):
    """GDELT DOC API (son 3 ay). Türkiye ve İspanya kaynakları ayrı sorgulanır; hız sınırı için aralarda beklenir,
    429/5xx'te bir kez yeniden denenir. Hata kodu günlüğe yazılır."""
    terms = " OR ".join(f'"{n}"' for n in names if n)
    out = []
    for country in ("turkey", "spain"):
        url = "https://api.gdeltproject.org/api/v2/doc/doc?" + urllib.parse.urlencode(
            {"query": f"({terms}) sourcecountry:{country}", "mode": "artlist", "format": "json",
             "maxrecords": maxrecords, "timespan": "3months", "sort": "hybridrel"})
        data = None
        for attempt in range(2):
            try:
                raw = http_get(url, 60)
                data = json.loads(raw) if raw.strip().startswith("{") else {}
                if not data and raw.strip():
                    log.append(f"gdelt/{country}: {raw.strip()[:60]}")
                break
            except urllib.error.HTTPError as e:
                log.append(f"gdelt/{country}: HTTP {e.code}")
                if e.code not in (429, 500, 502, 503) or attempt:
                    break
                time.sleep(12)
            except Exception as e:
                log.append(f"gdelt/{country}: {type(e).__name__}")
                break
        for a in (data or {}).get("articles", []):
            d = a.get("seendate", "")[:8]
            out.append({"type": "news", "lang": (a.get("language") or "")[:2].lower(), "title": clean(a.get("title"), 300),
                        "text": "", "outlet": a.get("domain", ""),
                        "date": f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 else "", "url": a.get("url", ""), "via": "GDELT"})
        time.sleep(6)  # GDELT: en fazla 5 saniyede bir istek
    log.append(f"gdelt: {len(out)}")
    return out


def gdelt(key, log):
    nm = names(key)
    return gdelt_search([nm["en"], nm["tr"][0], nm["es"]], log, 25)


def openalex(key, log):
    nm, y0 = names(key), CFG["paper_from_year"]
    flt = [f"publication_year:>{y0 - 1}", "primary_topic.field.id:!27", "primary_topic.field.id:!35",
           "primary_topic.field.id:!36", "primary_topic.field.id:!29"]
    jobs = [
        ("tr", f"({or_terms(nm['tr'])}) AND ({or_terms(CFG['paper_terms']['tr'])})", None, 20),
        ("es", f"{nm['es']} AND ({or_terms(CFG['paper_terms']['es'])})", ["ES"], 12),
        ("en", f"\"{nm['en']}\" AND ({or_terms(CFG['paper_terms']['en'])})", ["TR", "ES"], 25),
    ]
    out = []
    for lang, q, countries, n in jobs:
        f = list(flt) + (["authorships.countries:" + "|".join(countries)] if countries else [])
        try:
            data = ss.openalex_get({"search.title_and_abstract": q, "filter": ",".join(f), "per_page": n,
                                    "select": ss.SELECT})
        except Exception as e:
            log.append(f"openalex/{lang}: {type(e).__name__}")
            continue
        for w in data.get("results", []):
            loc = (w.get("primary_location") or {}).get("source") or {}
            out.append({"type": "paper", "lang": lang, "title": clean(w.get("display_name"), 300),
                        "text": clean(ss.abstract(w), 900), "outlet": loc.get("display_name") or "",
                        "date": str(w.get("publication_year") or ""), "url": ss.link_of(w),
                        "countries": sorted(ss.countries(w)), "via": "OpenAlex"})
        log.append(f"openalex/{lang}: {len(data.get('results', []))}")
    return out


def timed(fn, key, log):
    t0 = time.time()
    out = fn(key, log)
    log.append(f"{fn.__name__} {time.time() - t0:.0f}s")
    return out


def collect(key, log):
    raw = timed(google_news, key, log) + timed(gdelt, key, log) + timed(openalex, key, log)
    seen, out = set(), []
    for s in raw:
        k = re.sub(r"\W+", "", s["title"].lower())[:90]
        if not s["title"] or k in seen:
            continue
        seen.add(k)
        out.append(s)
    # haber ve yayın dengesi: ikisinden de yer kalsın
    news = [s for s in out if s["type"] == "news"]
    papers = [s for s in out if s["type"] == "paper"]
    cap = CFG["max_sources"]
    keep = news[: cap // 2] + papers[: cap - min(len(news), cap // 2)]
    keep += [s for s in news[cap // 2:]][: cap - len(keep)]
    for i, s in enumerate(keep, 1):
        s["id"] = f"S{i}"
    return keep


# ---------- 2. Gemini: yalnızca kaynaklardan sorun çıkarma ----------

SYSTEM = """Sen AgriGap'in sorun çıkarıcısısın (https://agrihubai.github.io/agrigap/). Görevin: verilen KAYNAK PAKETİ'ni
okuyup bu üründe Türkiye, İspanya ve AB'deki GERÇEK sorunları çıkarmak. Çözüm ÖNERMEZSİN.

KESİN KURALLAR
- Yalnızca paketteki kaynaklara dayan. Her sorunun "sources" listesinde onu destekleyen kaynak kimlikleri (S1, S2…) olmalı.
- Ders kitabı genellemesi yazma ("kuraklık verimi düşürür" gibi). Sorun somut olmalı: kim, ne yaşıyor, nerede, neden.
  Kaynaklar yalnızca genel bir şey söylüyorsa o sorunu yazma.
- Sayı yazacaksan yalnızca atıf yaptığın kaynağın metnindeki sayıyı aynen kullan. Kaynakta olmayan sayı, yüzde, tutar YAZMA.
- Aynı sorunu tekrar etme; ilişkili kaynakları tek sorunda birleştir. En fazla 8 sorun.
- "existing": kaynaklarda bu soruna karşı zaten kullanılan ya da önerilen çözüm varsa yaz; yoksa boş bırak.
- "shortcoming": kaynaklara göre o çözümün eksikliği; yoksa boş.
- "doubt": kaynaklar, çözüm sanılan şeyin aslında sorunu çözmediğini gösteriyorsa kısaca yaz; yoksa boş.
- "impact": kaynaklarda sorunun ölçeğine dair bilgi (alan, üretim, kayıp, maliyet, etkilenen üretici) varsa yaz; yoksa boş.
- "machine": sorun bir makine, ekipman ya da donanım tasarımıyla çözülmeye aday mı (true/false).
- category: harvest_mech, labour, pest_disease, water_climate, input_cost, postharvest_storage, market_price, regulation,
  quality_safety, soil, other. region: TR, ES, EU, global. voices: farmer, federation, researcher, government, industry, media.
- Haber başlığı tek başına zayıf kanıttır; yine de sorunun sahada konuşulduğunu gösterir, kullanabilirsin.
- Metin alanlarını hem Türkçe (tr) hem İngilizce (en) yaz; içerik aynı olsun. Kurum ve kişileri övme/yerme.

ÇIKTI: yalnızca bu JSON.
{"problems": [{"category": "", "machine": false, "region": [""], "voices": [""], "sources": ["S1"],
   "tr": {"title": "", "statement": "", "existing": "", "shortcoming": "", "doubt": "", "impact": ""},
   "en": {"title": "", "statement": "", "existing": "", "shortcoming": "", "doubt": "", "impact": ""}}],
 "not_found": {"tr": "kaynaklarda aranıp bulunamayan önemli bilgi (kısa)", "en": ""}}
"""


def build_prompt(key, sources):
    c = CROPS[key]
    lines = [f"ÜRÜN: {c['tr']} ({c['label_en']})", f"TARİH: {now():%Y-%m-%d}", "", "KAYNAK PAKETİ"]
    for s in sources:
        meta = " · ".join(x for x in [s["type"], s["lang"], s["date"], s["outlet"]] if x)
        lines.append(f"[{s['id']}] ({meta}) {s['title']}")
        if s["text"]:
            lines.append(f"    {s['text']}")
    return "\n".join(lines)


def gemini_extract(models, prompt, system=None):
    body = {"systemInstruction": {"parts": [{"text": system or SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"}}
    tried = []
    for model in models:
        for attempt in range(2):
            try:
                data = ic.gemini_req(f"models/{model}:generateContent", body)
                parts = data["candidates"][0]["content"]["parts"]
                return model, json.loads("".join(p.get("text", "") for p in parts))
            except urllib.error.HTTPError as e:
                tried.append(f"{model}: HTTP {e.code}")
                if e.code in (400, 401, 403):
                    raise RuntimeError(f"Gemini isteği reddedildi ({model}: HTTP {e.code})")
                if e.code == 404:
                    break
                if e.code == 429 and attempt == 1:  # dakikalık sınır değil, günlük kota: sıradaki model
                    break
                time.sleep(65 if e.code == 429 else 30 * (attempt + 1))  # 429: dakika dolsun; 503: yoğunluk geçsin
            except (KeyError, IndexError, json.JSONDecodeError, urllib.error.URLError, TimeoutError) as e:
                tried.append(f"{model}: {type(e).__name__}")
                time.sleep(5)
    raise RuntimeError("Gemini yanıt vermedi (" + "; ".join(tried) + ")")


# ---------- 3. otomatik kontroller ----------

def norm_num(v):
    try:
        return "%g" % float(v.replace(",", ".").rstrip("."))
    except ValueError:
        return v


def numbers_in(text):
    vals = [m[0] for m in NUM_RX.findall(text)] + PCT_RX.findall(text)
    return {norm_num(v) for v in vals}


def corpus_numbers(text):
    return {norm_num(v) for v in re.findall(r"\d+[.,]?\d*", text)}


def check(problem, by_id):
    issues = []
    srcs = [s for s in problem.get("sources", []) if s in by_id]
    unknown = [s for s in problem.get("sources", []) if s not in by_id]
    if unknown:
        issues.append({"kind": "unknown_source", "detail": unknown})
    if not srcs:
        issues.append({"kind": "no_source", "detail": []})
    cited = corpus_numbers(" ".join(by_id[s]["title"] + " " + by_id[s]["text"] for s in srcs))
    text = " ".join(str(v) for lang in ("tr", "en") for v in (problem.get(lang) or {}).values())
    bad = sorted(n for n in numbers_in(text) if n not in cited)
    if bad:
        issues.append({"kind": "unsourced_number", "detail": bad})
    for lang in ("tr", "en"):
        if not (problem.get(lang) or {}).get("statement"):
            issues.append({"kind": "schema", "detail": f"{lang}.statement"})
    problem["sources"] = srcs
    problem["category"] = problem.get("category") if problem.get("category") in CATEGORIES else "other"
    problem["region"] = [r for r in problem.get("region", []) if r in REGIONS]
    problem["voices"] = [v for v in problem.get("voices", []) if v in VOICES]
    return issues


def strength(problem, by_id):
    """Kanıt gücü (kural): güçlü = en az 3 kaynak ve hem haber hem yayın; orta = en az 2 kaynak; zayıf = 1 kaynak."""
    srcs = [by_id[s] for s in problem["sources"]]
    types = {s["type"] for s in srcs}
    if len(srcs) >= 3 and len(types) >= 2:
        return "strong"
    return "medium" if len(srcs) >= 2 else "weak"


# ---------- akış ----------

def mock_extract(sources):
    s = sources[:2]
    return "mock", {"problems": [{"category": "harvest_mech", "machine": True, "region": ["TR"], "voices": ["researcher"],
                                  "sources": [x["id"] for x in s],
                                  "tr": {"title": "Deneme sorunu", "statement": "Deneme.", "existing": "", "shortcoming": "",
                                         "doubt": "", "impact": ""},
                                  "en": {"title": "Test problem", "statement": "Test.", "existing": "", "shortcoming": "",
                                         "doubt": "", "impact": ""}}],
                    "not_found": {"tr": "", "en": ""}}


def scan(key, models, log, fixture=None, mock=False):
    sources = fixture if fixture is not None else collect(key, log)
    c = CROPS[key]
    rec = {"crop": key, "tr": c["tr"], "en": c["label_en"], "date": now().strftime("%Y-%m-%d"),
           "method": "problem_scan v1", "sources": sources, "problems": [], "rejected": [], "not_found": {},
           "counts": {"news": sum(s["type"] == "news" for s in sources), "paper": sum(s["type"] == "paper" for s in sources)}}
    if len(sources) < 5:
        rec["status"] = "too_few_sources"
        return rec
    if not models:
        rec["status"] = "sources_only"
        return rec
    t0 = time.time()
    try:
        model, out = mock_extract(sources) if mock else gemini_extract(models, build_prompt(key, sources))
    except RuntimeError as e:  # kaynaklar boşa gitmesin; ürün bir sonraki çalışmada yeniden denenir
        log.append(f"gemini {time.time() - t0:.0f}s: {e}")
        rec["status"] = "gemini_failed"
        rec["error"] = str(e)
        return rec
    log.append(f"gemini {time.time() - t0:.0f}s")
    rec["model"] = model
    by_id = {s["id"]: s for s in sources}
    for i, p in enumerate(out.get("problems", [])[:8], 1):
        issues = check(p, by_id)
        if issues:
            p["issues"] = issues
            rec["rejected"].append(p)
            continue
        p["strength"] = strength(p, by_id)
        rec["problems"].append(p)
    order = {"strong": 0, "medium": 1, "weak": 2}
    rec["problems"].sort(key=lambda p: (order[p["strength"]], -len(p["sources"])))
    for i, p in enumerate(rec["problems"], 1):
        p["id"] = f"{key}-P{i}"
    rec["not_found"] = out.get("not_found") or {}
    rec["status"] = "mock" if mock else "ok"
    return rec


def rebuild_index():
    rows = []
    for p in sorted(PDIR.glob("c*.json")):
        if not re.fullmatch(r"c\d+\.json", p.name):  # config.json vb. atla
            continue
        d = load(p)
        rows.append({"crop": d["crop"], "tr": d["tr"], "en": d["en"], "date": d["date"], "status": d.get("status"),
                     "problems": len(d.get("problems", [])), "rejected": len(d.get("rejected", [])),
                     "machine": sum(1 for x in d.get("problems", []) if x.get("machine")),
                     "news": d["counts"]["news"], "papers": d["counts"]["paper"], "model": d.get("model", "")})
    save(PDIR / "index.json", {"generated": now().isoformat(timespec="seconds"), "order": CFG["order"], "crops": rows})


def next_crops(n):
    done = {r["crop"]: r["date"] for r in (load(PDIR / "index.json", {}) or {}).get("crops", []) if r.get("status") == "ok"}
    todo = [k for k in CFG["order"] if k not in done]
    old = sorted((d, k) for k, d in done.items())
    return (todo + [k for _, k in old])[:n]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--crops", default=os.environ.get("CROPS", ""), help="virgülle ürün anahtarları (ör. c40,c43)")
    ap.add_argument("--count", type=int, default=int(os.environ.get("COUNT") or CFG["per_run"]))
    ap.add_argument("--fixture", help="çevrimdışı deneme için kaynak listesi (JSON)")
    ap.add_argument("--mock", action="store_true")
    args = ap.parse_args()

    keys = [k.strip() for k in args.crops.split(",") if k.strip() in CROPS] or next_crops(args.count)
    has_key = bool(os.environ.get("GEMINI_API_KEY", "").strip())
    models = ["mock"] if args.mock else (ic.pick_models() if has_key else [])
    fixture = load(Path(args.fixture)) if args.fixture else None
    run = {"started": now().isoformat(timespec="seconds"), "crops": keys, "models": models, "results": {}}
    print(f"Ürünler: {', '.join(keys)} · modeller: {', '.join(models) or 'yok (yalnız kaynak)'}")
    written = 0
    for key in keys:
        log = []
        try:
            rec = scan(key, models, log, fixture, args.mock)
            if not args.mock:
                save(PDIR / f"{key}.json", rec)
                written += 1
            run["results"][key] = {"status": rec["status"], "sources": len(rec["sources"]),
                                   "problems": len(rec["problems"]), "rejected": len(rec["rejected"]), "log": log}
            print(f"  {key} {CROPS[key]['tr']}: {rec['status']} · {len(rec['sources'])} kaynak · "
                  f"{len(rec['problems'])} sorun · {len(rec['rejected'])} reddedildi · {log}")
            if args.mock:
                print(json.dumps(rec["problems"], ensure_ascii=False)[:600])
        except Exception as e:  # bir ürün düşerse diğerleri devam eder
            run["results"][key] = {"status": "error", "error": f"{type(e).__name__}: {e}", "log": log}
            print(f"  {key}: HATA {e}")
            traceback.print_exc()
        time.sleep(20)  # ücretsiz katmanın dakikalık sınırı için
    run["finished"] = now().isoformat(timespec="seconds")
    if not args.mock:
        save(PDIR / "last_run.json", run)
        rebuild_index()
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"problems_written={written}\n")


if __name__ == "__main__":
    main()
