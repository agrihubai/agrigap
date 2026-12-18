"""AgriGap Makine taraması.

Bir zamanın sorunlarını çözmek için doğan tarım makinelerinin (pulluk, gübre dağıtıcı, kepçe…) bugün nerede yetersiz
kaldığını, daha iyisinin nerede mümkün olduğunu ve hangi yeni sorunların yeni alet/makine/ekipman gerektirdiğini bulur.

Akış (makine başına), ürün taramasıyla (problem_scan.py) aynı altyapı:
  1. Kaynak toplama (yapay zekâsız, ücretsiz): Google News RSS (TR/ES/EN), GDELT (TR+ES, son 3 ay), OpenAlex (TR, ES, EN).
  2. Gemini (ücretsiz katman) YALNIZCA bu kaynakları okur ve ihtiyaçları üç türe ayırır:
       inadequate     — ihtiyaç aynı ama koşullar değişti, mevcut makine yetmiyor
       better_exists  — daha iyi çözüm var ama yaygınlaşmamış (neden?)
       new_need       — yeni bir sorun ortaya çıkmış, uygun alet yok
     Çözüm/icat ÖNERMEZ; yalnızca kaynaklara göre yeni bir tasarımın karşılaması gereken şartı ("requirement") yazar.
  3. Otomatik kontroller (problem_scan.check ile aynı mantık): kaynaksız ihtiyaç ve kaynakta geçmeyen sayı reddedilir.
  4. Ürün taramasındaki sorunlar makinenin 'link' kelimeleriyle kural tabanlı olarak bu makineye bağlanır.

Çıktı: machines/<makine>.json, machines/index.json, machines/last_run.json

Kullanım:
    python scripts/machine_scan.py                    # sıradaki makineler
    python scripts/machine_scan.py --machines m11,m31 # belirli makineler
    python scripts/machine_scan.py --machines m11 --fixture f.json --mock
"""

import argparse
import json
import os
import re
import sys
import time
import traceback
import urllib.parse
import xml.etree.ElementTree as ET
import email.utils
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import problem_scan as ps  # noqa: E402  (kaynak, Gemini ve kontrol yardımcıları ortak)

ROOT = ps.ROOT
MDIR = ROOT / "machines"
CFG = json.loads((MDIR / "config.json").read_text(encoding="utf-8"))
MACH = {m["key"]: m for m in CFG["machines"]}
NEED_TYPES = ["inadequate", "better_exists", "new_need"]
DRIVERS = ["regulation", "labour", "energy_cost", "input_cost", "soil", "climate_water", "small_farm_slope", "safety",
           "precision_data", "environment", "crop_quality", "other"]


def q_or(words, quote=True):
    return " OR ".join(f'"{w}"' if quote and not w.startswith('"') else w for w in words)


# ---------- 1. kaynak toplama ----------

def google_news(key, log):
    m, cut = MACH[key], ps.now() - timedelta(days=365 * CFG["since_years"])
    locales = {"tr": ("tr", "TR", "TR:tr"), "es": ("es", "ES", "ES:es"), "en": ("en-GB", "GB", "GB:en")}
    out = []
    for lang, (hl, gl, ceid) in locales.items():
        q = f"({q_or(m[lang])}) ({q_or(CFG['news_terms'][lang], quote=False)})"
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": q, "hl": hl, "gl": gl, "ceid": ceid})
        try:
            root = ET.fromstring(ps.http_get(url))
        except Exception as e:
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
            title = ps.clean(it.findtext("title"), 300)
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


def gdelt(key, log):
    m = MACH[key]
    names = [m["en"][0], m["tr"][0], m["es"][0]]
    q = f'({q_or(names)}) (sourcecountry:turkey OR sourcecountry:spain)'
    url = "https://api.gdeltproject.org/api/v2/doc/doc?" + urllib.parse.urlencode(
        {"query": q, "mode": "artlist", "format": "json", "maxrecords": 40, "timespan": "3months", "sort": "hybridrel"})
    try:
        data = json.loads(ps.http_get(url, 60) or "{}")
    except Exception as e:
        log.append(f"gdelt: {type(e).__name__}")
        return []
    out = []
    for a in data.get("articles", []):
        d = a.get("seendate", "")[:8]
        out.append({"type": "news", "lang": (a.get("language") or "")[:2].lower(), "title": ps.clean(a.get("title"), 300),
                    "text": "", "outlet": a.get("domain", ""), "date": f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 else "",
                    "url": a.get("url", ""), "via": "GDELT"})
    log.append(f"gdelt: {len(out)}")
    return out


def openalex(key, log):
    m, y0 = MACH[key], CFG["paper_from_year"]
    flt = [f"publication_year:>{y0 - 1}", "primary_topic.field.id:!27", "primary_topic.field.id:!35",
           "primary_topic.field.id:!36", "primary_topic.field.id:!29"]
    jobs = [
        ("tr", f"({q_or(m['tr'])}) AND ({q_or(CFG['paper_terms']['tr'], quote=False)})", None, 18),
        ("es", f"({q_or(m['es'])}) AND ({q_or(CFG['paper_terms']['es'], quote=False)})", None, 10),
        ("en", f"({q_or(m['en'])}) AND ({q_or(CFG['paper_terms']['en'], quote=False)})", None, 25),
    ]
    out = []
    for lang, q, countries, n in jobs:
        f = list(flt) + (["authorships.countries:" + "|".join(countries)] if countries else [])
        try:
            data = ps.ss.openalex_get({"search.title_and_abstract": q, "filter": ",".join(f), "per_page": n,
                                       "select": ps.ss.SELECT})
        except Exception as e:
            log.append(f"openalex/{lang}: {type(e).__name__}")
            continue
        for w in data.get("results", []):
            loc = (w.get("primary_location") or {}).get("source") or {}
            out.append({"type": "paper", "lang": lang, "title": ps.clean(w.get("display_name"), 300),
                        "text": ps.clean(ps.ss.abstract(w), 900), "outlet": loc.get("display_name") or "",
                        "date": str(w.get("publication_year") or ""), "url": ps.ss.link_of(w),
                        "countries": sorted(ps.ss.countries(w)), "via": "OpenAlex"})
        log.append(f"openalex/{lang}: {len(data.get('results', []))}")
    return out


def collect(key, log):
    raw = ps.timed(google_news, key, log) + ps.timed(gdelt, key, log) + ps.timed(openalex, key, log)
    seen, out = set(), []
    for s in raw:
        k = re.sub(r"\W+", "", s["title"].lower())[:90]
        if not s["title"] or k in seen:
            continue
        seen.add(k)
        out.append(s)
    news = [s for s in out if s["type"] == "news"]
    papers = [s for s in out if s["type"] == "paper"]
    cap = CFG["max_sources"]
    keep = news[: cap // 2] + papers[: cap - min(len(news), cap // 2)]
    keep += news[cap // 2:][: cap - len(keep)]
    for i, s in enumerate(keep, 1):
        s["id"] = f"S{i}"
    return keep


# ---------- 2. Gemini ----------

SYSTEM = """Sen AgriGap'in makine analistisin (https://agrihubai.github.io/agrigap/). Okuyucun tarım makinesi tasarımcıları.
Verilen KAYNAK PAKETİ'ni okuyup bu makinenin (ve aynı işi gören alet/ekipmanın) bugün Türkiye, İspanya ve AB'de
nerede yetmediğini çıkar. İCAT ya da ÇÖZÜM ÖNERMEZSİN; yalnızca kaynaklardan ihtiyaç çıkarırsın.

Üç ihtiyaç türü (type):
- inadequate: ihtiyaç eskisi gibi duruyor ama koşullar değişti (mevzuat, işçi bulunamaması, yakıt/enerji maliyeti, toprak
  sıkışması, kuraklık, küçük/eğimli parsel, iş güvenliği, çevre…) ve mevcut makine artık yetmiyor.
- better_exists: daha etkili bir çözüm/sürüm var (kaynakta adı geçmeli) ama yaygınlaşmamış; nedenini kaynaklara göre yaz.
- new_need: önceden olmayan bir sorun ortaya çıkmış ve kaynaklara göre bunu çözen uygun alet/makine yok ya da yetersiz.

KESİN KURALLAR
- Yalnızca paketteki kaynaklara dayan. Her ihtiyacın "sources" listesinde destekleyen kaynak kimlikleri (S1, S2…) olmalı.
- Ders kitabı genellemesi yazma. Somut ol: hangi koşulda, kim için, ne yetmiyor, neden.
- Sayıyı yalnızca atıf yaptığın kaynağın metninde aynen geçiyorsa yaz. Kaynakta olmayan sayı, yüzde, tutar YAZMA.
- Makineyle ilgisiz kaynakları (ör. aynı kelimeyi taşıyan başka konular) yok say.
- En fazla 8 ihtiyaç; tekrar etme, ilişkili kaynakları birleştir.
- "driver": regulation, labour, energy_cost, input_cost, soil, climate_water, small_farm_slope, safety, precision_data,
  environment, crop_quality, other.
- "crops": kaynaklarda adı geçen ürünler (Türkçe, küçük harf), yoksa boş liste. "region": TR, ES, EU, global.
- Alanlar:
  title: kısa başlık; statement: ihtiyacın tanımı;
  shortfall: mevcut makinenin tam olarak neyi yapamadığı;
  better_versions: kaynaklarda geçen daha iyi sürüm/çözüm (yoksa boş); why_not_adopted: neden yaygın değil (yoksa boş);
  requirement: kaynaklara göre yeni bir tasarımın karşılaması gereken şart (ölçülebilir ise ölçüyle; çözüm adı verme).
- Metin alanlarını Türkçe (tr) ve İngilizce (en) yaz; içerik aynı olsun. Firma övme/yerme.

ÇIKTI: yalnızca bu JSON.
{"born_for": {"tr": "kaynaklar söylüyorsa makinenin ilk çözdüğü sorun, yoksa boş", "en": ""},
 "needs": [{"type": "inadequate", "driver": "", "crops": [], "region": [""], "sources": ["S1"],
   "tr": {"title": "", "statement": "", "shortfall": "", "better_versions": "", "why_not_adopted": "", "requirement": ""},
   "en": {"title": "", "statement": "", "shortfall": "", "better_versions": "", "why_not_adopted": "", "requirement": ""}}],
 "not_found": {"tr": "kaynaklarda bulunamayan önemli bilgi (kısa)", "en": ""}}
"""


def build_prompt(key, sources):
    m = MACH[key]
    lines = [f"MAKİNE: {', '.join(m['tr'])} / {', '.join(m['en'])} / {', '.join(m['es'])}",
             f"TARİH: {ps.now():%Y-%m-%d}", "", "KAYNAK PAKETİ"]
    for s in sources:
        meta = " · ".join(x for x in [s["type"], s["lang"], s["date"], s["outlet"]] if x)
        lines.append(f"[{s['id']}] ({meta}) {s['title']}")
        if s["text"]:
            lines.append(f"    {s['text']}")
    return "\n".join(lines)


# ---------- 3. kontroller ----------

def check(need, by_id):
    issues = []
    srcs = [s for s in need.get("sources", []) if s in by_id]
    unknown = [s for s in need.get("sources", []) if s not in by_id]
    if unknown:
        issues.append({"kind": "unknown_source", "detail": unknown})
    if not srcs:
        issues.append({"kind": "no_source", "detail": []})
    cited = ps.corpus_numbers(" ".join(by_id[s]["title"] + " " + by_id[s]["text"] for s in srcs))
    text = " ".join(str(v) for lang in ("tr", "en") for v in (need.get(lang) or {}).values())
    bad = sorted(n for n in ps.numbers_in(text) if n not in cited)
    if bad:
        issues.append({"kind": "unsourced_number", "detail": bad})
    for lang in ("tr", "en"):
        if not (need.get(lang) or {}).get("statement"):
            issues.append({"kind": "schema", "detail": f"{lang}.statement"})
    need["sources"] = srcs
    need["type"] = need.get("type") if need.get("type") in NEED_TYPES else "inadequate"
    need["driver"] = need.get("driver") if need.get("driver") in DRIVERS else "other"
    need["region"] = [r for r in need.get("region", []) if r in ps.REGIONS]
    need["crops"] = [str(c).lower() for c in need.get("crops", []) if c][:8]
    return issues


# ---------- 4. ürün sorunlarıyla bağlantı ----------

def linked_problems(key):
    words = [w.lower() for w in MACH[key].get("link", [])]
    out = []
    for f in sorted((ROOT / "problems").glob("c*.json")):
        if not re.fullmatch(r"c\d+\.json", f.name):
            continue
        d = ps.load(f)
        for p in d.get("problems", []):
            if not (p.get("machine") or p.get("category") in ("harvest_mech", "labour", "postharvest_storage")):
                continue
            t = (p["tr"].get("title", "") + " " + p["tr"].get("statement", "")).lower()
            if any(w in t for w in words):
                out.append({"id": p.get("id"), "crop": d["crop"], "crop_tr": d["tr"], "crop_en": d["en"],
                            "strength": p.get("strength"), "machine": bool(p.get("machine")),
                            "tr": p["tr"].get("title", ""), "en": (p.get("en") or {}).get("title", "")})
    return out


# ---------- akış ----------

def mock_extract(sources):
    return "mock", {"born_for": {"tr": "", "en": ""},
                    "needs": [{"type": "inadequate", "driver": "safety", "crops": [], "region": ["TR"],
                               "sources": [s["id"] for s in sources[:2]],
                               "tr": {"title": "Deneme", "statement": "Deneme.", "shortfall": "", "better_versions": "",
                                      "why_not_adopted": "", "requirement": ""},
                               "en": {"title": "Test", "statement": "Test.", "shortfall": "", "better_versions": "",
                                      "why_not_adopted": "", "requirement": ""}}],
                    "not_found": {"tr": "", "en": ""}}


def scan(key, models, log, fixture=None, mock=False):
    sources = fixture if fixture is not None else collect(key, log)
    m = MACH[key]
    rec = {"machine": key, "group": m["group"], "tr": m["tr"][0], "en": m["en"][0], "es": m["es"][0],
           "date": ps.now().strftime("%Y-%m-%d"), "method": "machine_scan v1", "sources": sources, "needs": [],
           "rejected": [], "born_for": {}, "not_found": {},
           "counts": {"news": sum(s["type"] == "news" for s in sources), "paper": sum(s["type"] == "paper" for s in sources)}}
    if len(sources) < 5:
        rec["status"] = "too_few_sources"
        return rec
    if not models:
        rec["status"] = "sources_only"
        return rec
    t0 = time.time()
    try:
        model, out = mock_extract(sources) if mock else ps.gemini_extract(models, build_prompt(key, sources), SYSTEM)
    except RuntimeError as e:
        log.append(f"gemini {time.time() - t0:.0f}s: {e}")
        rec["status"], rec["error"] = "gemini_failed", str(e)
        return rec
    log.append(f"gemini {time.time() - t0:.0f}s")
    rec["model"] = model
    by_id = {s["id"]: s for s in sources}
    for n in out.get("needs", [])[:8]:
        issues = check(n, by_id)
        if issues:
            n["issues"] = issues
            rec["rejected"].append(n)
            continue
        n["strength"] = ps.strength(n, by_id)
        rec["needs"].append(n)
    order = {"strong": 0, "medium": 1, "weak": 2}
    rec["needs"].sort(key=lambda n: (order[n["strength"]], -len(n["sources"])))
    for i, n in enumerate(rec["needs"], 1):
        n["id"] = f"{key}-N{i}"
    rec["born_for"] = out.get("born_for") or {}
    rec["not_found"] = out.get("not_found") or {}
    rec["status"] = "mock" if mock else "ok"
    return rec


def rebuild_index():
    rows = []
    for key in CFG["order"]:
        f = MDIR / f"{key}.json"
        d = ps.load(f) if f.exists() else None
        if d is not None:
            d["linked"] = linked_problems(key)  # ürün taraması ilerledikçe bağlantılar güncellenir
            ps.save(f, d)
        types = {t: sum(1 for n in (d or {}).get("needs", []) if n["type"] == t) for t in NEED_TYPES}
        rows.append({"machine": key, "group": MACH[key]["group"], "tr": MACH[key]["tr"][0], "en": MACH[key]["en"][0],
                     "date": (d or {}).get("date", ""), "status": (d or {}).get("status", "queued"),
                     "needs": len((d or {}).get("needs", [])), "types": types,
                     "linked": len((d or {}).get("linked", [])) if d else len(linked_problems(key))})
    ps.save(MDIR / "index.json", {"generated": ps.now().isoformat(timespec="seconds"), "groups": CFG["groups"],
                                  "order": CFG["order"], "machines": rows})


def next_machines(n):
    done = {r["machine"]: r["date"] for r in (ps.load(MDIR / "index.json", {}) or {}).get("machines", [])
            if r.get("status") == "ok"}
    todo = [k for k in CFG["order"] if k not in done]
    old = sorted((d, k) for k, d in done.items())
    return (todo + [k for _, k in old])[:n]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--machines", default=os.environ.get("MACHINES", ""))
    ap.add_argument("--count", type=int, default=int(os.environ.get("COUNT") or CFG["per_run"]))
    ap.add_argument("--fixture")
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--index-only", action="store_true", help="yalnızca dizini ve ürün bağlantılarını yenile")
    args = ap.parse_args()
    if args.index_only:
        rebuild_index()
        return

    keys = [k.strip() for k in args.machines.split(",") if k.strip() in MACH] or next_machines(args.count)
    has_key = bool(os.environ.get("GEMINI_API_KEY", "").strip())
    models = ["mock"] if args.mock else (ps.ic.pick_models() if has_key else [])
    fixture = ps.load(Path(args.fixture)) if args.fixture else None
    run = {"started": ps.now().isoformat(timespec="seconds"), "machines": keys, "models": models, "results": {}}
    print(f"Makineler: {', '.join(keys)} · modeller: {', '.join(models) or 'yok (yalnız kaynak)'}")
    for key in keys:
        log = []
        try:
            rec = scan(key, models, log, fixture, args.mock)
            if not args.mock:
                ps.save(MDIR / f"{key}.json", rec)
            run["results"][key] = {"status": rec["status"], "sources": len(rec["sources"]), "needs": len(rec["needs"]),
                                   "rejected": len(rec["rejected"]), "log": log}
            print(f"  {key} {MACH[key]['tr'][0]}: {rec['status']} · {len(rec['sources'])} kaynak · "
                  f"{len(rec['needs'])} ihtiyaç · {len(rec['rejected'])} reddedildi · {log}")
            if args.mock:
                print(json.dumps(rec["needs"], ensure_ascii=False)[:500])
        except Exception as e:
            run["results"][key] = {"status": "error", "error": f"{type(e).__name__}: {e}", "log": log}
            print(f"  {key}: HATA {e}")
            traceback.print_exc()
        time.sleep(20)
    run["finished"] = ps.now().isoformat(timespec="seconds")
    if not args.mock:
        ps.save(MDIR / "last_run.json", run)
        rebuild_index()


if __name__ == "__main__":
    main()
