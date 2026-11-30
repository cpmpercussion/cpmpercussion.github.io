# /// script
# requires-python = ">=3.11"
# dependencies = ["bibtexparser>=1.4,<2", "pyyaml>=6"]
# ///
"""Prepare records for ANU Research Portal Plus (Pure).

Pure's public portal sits behind a Cloudflare bot check, and staff can't write
to its API, so this script prepares files for you to load by hand:

  traditional   publications.bib -> _pure/out/missing-traditional.bib
                (upload via Pure: Add new > Research output > Import from file)
  ntro sync     merge performances and recordings from publications.bib and
                smcclab.au's _data/performances.yml into the hand-curated
                register _pure/ntros.yml. Adds new records and fills empty
                fields only; it never overwrites what you have edited.
  ntro sheets   _pure/ntros.yml -> _pure/out/ntro-sheets.md, one copy-paste
                sheet per NTRO still to enter, with missing fields flagged.

Pass --in-pure FILE (repeatable) to leave out what Pure already holds. FILE
can be a BibTeX or RIS export from Pure, a portal page saved from your browser
(.html), or a plain-text list of titles/DOIs.

Run from homepage/:  uv run scripts/pure_export.py all --in-pure ~/Downloads/pure.html
"""

from __future__ import annotations

import argparse
import difflib
import html
import re
import sys
import unicodedata
from pathlib import Path

import bibtexparser
import yaml
from bibtexparser.bparser import BibTexParser
from bibtexparser.bwriter import BibTexWriter
from bibtexparser.customization import convert_to_unicode

ROOT = Path(__file__).resolve().parent.parent
BIB = ROOT / "_bibliography" / "publications.bib"
SMCC_PERFS = ROOT.parent / "smcclab.github.io" / "_data" / "performances.yml"
REGISTER = ROOT / "_pure" / "ntros.yml"
OUT = ROOT / "_pure" / "out"

ME = "Charles Martin"

# --- classification ---------------------------------------------------------

NTRO_KEYWORDS = {"artistic-performance", "research-performance", "music-recording", "album"}
TRADITIONAL_KEYWORDS = {
    "refereed", "conference-paper", "journal-article", "book-chapter",
    "workshop-paper", "thesis", "conference-presentation", "invited",
}
NON_OUTPUT_KEYWORDS = {
    "open-source-code-project", "github", "zenodo", "supplemental-data",
    "open-data", "app", "video", "tutorial",
}
# Fields Pure's BibTeX importer can use; the rest are BibDesk/site metadata.
KEEP_FIELDS = {
    "author", "title", "booktitle", "journal", "year", "month", "pages",
    "volume", "number", "publisher", "address", "doi", "url", "editor",
    "series", "isbn", "issn", "abstract", "school", "note", "articleno",
}

# ERA-style NTRO categories used by Australian Pure instances. The labels on
# ANU's Pure form may differ: check them the first time you enter one.
PURE_TYPES = {
    "live-performance": "Live performance of creative work",
    "recorded-work": "Recorded/rendered creative work",
    "original-creative-work": "Original creative work",
    "curated-event": "Curated or produced substantial public exhibition/event",
}
SMCC_TYPE_MAP = {
    "concert": "live-performance", "concert series": "live-performance",
    "festival": "live-performance", "live soundtrack": "live-performance",
    "installation": "original-creative-work", "creative work": "original-creative-work",
}
MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], 1)}
MONTHS.update({k[:3]: v for k, v in list(MONTHS.items())})
AU_STATES = {"ACT", "NSW", "VIC", "QLD", "SA", "WA", "TAS", "NT"}
STATEMENT_LIMIT = 2000  # characters, background + contribution + significance


# --- helpers ----------------------------------------------------------------

def keywords(entry: dict) -> set[str]:
    return {k.strip().lower() for k in entry.get("keywords", "").split(",") if k.strip()}


def strip_tex(s: str) -> str:
    s = re.sub(r"\\[a-zA-Z]+\s*\{([^{}]*)\}", r"\1", s)  # \emph{x} -> x
    return re.sub(r"[{}]", "", s).strip()


def norm_title(s: str) -> str:
    s = unicodedata.normalize("NFKD", strip_tex(html.unescape(s)))
    s = re.sub(r"\[(album|.*?)\]", " ", s, flags=re.I)
    s = re.sub(r"[^\w\s]", " ", s.lower())
    return " ".join(s.split())


def norm_doi(s: str) -> str:
    s = s.strip().lower()
    return re.sub(r"^(https?://)?(dx\.)?doi\.org/", "", s)


DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"<>]+", re.I)


def slug(s: str) -> str:
    return "-".join(norm_title(s).split()[:6])


def load_bib(path: Path) -> list[dict]:
    parser = BibTexParser(common_strings=True)
    parser.customization = convert_to_unicode
    parser.ignore_nonstandard_types = False
    with path.open(encoding="utf-8") as f:
        return bibtexparser.load(f, parser=parser).entries


# --- what Pure already has --------------------------------------------------

class PureHoldings:
    def __init__(self) -> None:
        self.dois: set[str] = set()
        self.titles: list[str] = []

    def add_file(self, path: Path) -> None:
        text = path.read_text(encoding="utf-8", errors="replace")
        ext = path.suffix.lower()
        self.dois |= {norm_doi(d.rstrip(".,;)")) for d in DOI_RE.findall(text)}
        if ext == ".bib":
            self.titles += [norm_title(e.get("title", "")) for e in load_bib(path)]
        elif ext == ".ris":
            self.titles += [norm_title(m) for m in re.findall(r"^(?:TI|T1)  - (.+)$", text, re.M)]
        elif ext in {".html", ".htm"}:
            # Research outputs link to /en/publications/<slug>/ on the portal.
            for m in re.finditer(r'<a[^>]+href="[^"]*/publications/[^"/?#]+/?"[^>]*>(.*?)</a>', text, re.S):
                t = norm_title(re.sub(r"<[^>]+>", " ", m.group(1)))
                if len(t.split()) >= 2:
                    self.titles.append(t)
        else:
            self.titles += [norm_title(line) for line in text.splitlines() if line.strip()]
        self.titles = [t for t in self.titles if t]

    def __bool__(self) -> bool:
        return bool(self.dois or self.titles)

    def holds(self, title: str, doi: str = "") -> bool:
        if doi and norm_doi(doi) in self.dois:
            return True
        t = norm_title(title)
        if t in self.titles:
            return True
        return any(difflib.SequenceMatcher(None, t, x).ratio() >= 0.92 for x in self.titles)


# --- traditional outputs ----------------------------------------------------

def is_traditional(e: dict) -> bool:
    kw = keywords(e)
    if kw & NTRO_KEYWORDS or (kw & NON_OUTPUT_KEYWORDS and not kw & TRADITIONAL_KEYWORDS):
        return False
    return bool(kw & TRADITIONAL_KEYWORDS) or e["ENTRYTYPE"] in {
        "article", "inproceedings", "incollection", "phdthesis", "mastersthesis"}


def clean_for_pure(e: dict) -> dict:
    out = {"ID": e["ID"], "ENTRYTYPE": e["ENTRYTYPE"]}
    for k, v in e.items():
        if k in KEEP_FIELDS and v.strip():
            out[k] = strip_tex(v) if k not in {"url", "doi", "abstract"} else v.strip()
    if "doi" in out:
        out["doi"] = norm_doi(out["doi"])
    if "url" not in out and e.get("archiveprefix", "").lower() == "arxiv" and e.get("eprint"):
        out["url"] = f"https://arxiv.org/abs/{e['eprint']}"
    if "articleno" in out and "pages" not in out:
        out["pages"] = out.pop("articleno")
    out.pop("articleno", None)
    return out


def cmd_traditional(entries: list[dict], pure: PureHoldings) -> None:
    trad = [e for e in entries if is_traditional(e)]
    held = [e for e in trad if pure and pure.holds(e.get("title", ""), e.get("doi", ""))]
    missing = [e for e in trad if e not in held]
    db = bibtexparser.bibdatabase.BibDatabase()
    db.entries = [clean_for_pure(e) for e in sorted(missing, key=lambda e: e.get("year", ""), reverse=True)]
    writer = BibTexWriter()
    writer.order_entries_by = None
    writer.indent = "  "
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "missing-traditional.bib").write_text(writer.write(db), encoding="utf-8")
    print(f"traditional: {len(trad)} outputs in publications.bib, "
          f"{len(held)} already in Pure, {len(missing)} written to "
          f"{(OUT / 'missing-traditional.bib').relative_to(ROOT)}")
    if not pure:
        print("  (no --in-pure file given, so nothing was excluded)")
    skipped = [e for e in entries if not is_traditional(e) and not keywords(e) & NTRO_KEYWORDS]
    print(f"  {len(skipped)} software/data/video entries left out (not research outputs)")


# --- NTROs ------------------------------------------------------------------

def parse_when_where(location: str, year) -> tuple[str, str, str]:
    """'Canberra, Australia · 19 November 2026' -> (date, city, country)."""
    place, _, when = (location or "").partition("·")
    date = str(year or "")
    m = re.search(r"(\d{1,2})?\s*([A-Za-z]+)\s+(\d{4})", when)
    if m and m.group(2).lower() in MONTHS:
        date = f"{m.group(3)}-{MONTHS[m.group(2).lower()]:02d}"
        if m.group(1):
            date += f"-{int(m.group(1)):02d}"
    parts = [p.strip() for p in place.split(",") if p.strip()]
    city = parts[0] if parts else ""
    country = parts[-1] if len(parts) > 1 else ""
    if country in AU_STATES:
        country = "Australia"
    return date, city, country


def parse_credit(raw: str) -> list[dict]:
    """Best effort: '<strong>A</strong> and B, with C and D' -> contributors."""
    text = html.unescape(re.sub(r"<[^>]+>", "", raw))
    text = re.split(r"\s+[—–]\s+|\s+\(", text)[0]
    names = re.split(r",\s*(?:and\s+)?|\s+and\s+|\s+with\s+|,?\s*with\s+", text)
    people = []
    for n in names:
        n = n.strip(" ,")
        if not n or len(n.split()) > 4 or n[0].islower():
            continue
        people.append({"name": n, "role": "Performer"})
    return people


def candidates_from_bib(entries: list[dict]) -> list[dict]:
    out = []
    for e in entries:
        kw = keywords(e)
        if not kw & NTRO_KEYWORDS:
            continue
        recorded = bool(kw & {"music-recording", "album"})
        authors = [strip_tex(a) for a in re.split(r"\s+and\s+", e.get("author", ""))]
        authors = [" ".join(reversed(a.split(", "))) if ", " in a else a for a in authors]
        month = e.get("month", "")[:3].lower()
        date = e.get("year", "")
        if month in MONTHS:
            date += f"-{MONTHS[month]:02d}"
        out.append({
            "title": re.sub(r"\s*\[Album\]", "", strip_tex(e.get("title", "")), flags=re.I),
            "pure_type": "recorded-work" if recorded else "live-performance",
            "date": date,
            "venue": strip_tex(e.get("booktitle", "") or e.get("publisher", "") or e.get("howpublished", "")),
            "city": strip_tex(e.get("address", "")).split(",")[0],
            "country": strip_tex(e.get("address", "")).split(",")[-1].strip() if "," in e.get("address", "") else "",
            "contributors": [{"name": a, "role": "Performer"} for a in authors if a],
            "url": e.get("url", ""),
            "video": e.get("video", ""),
            "doi": norm_doi(e.get("doi", "")) if e.get("doi") else "",
            "source": f"publications.bib:{e['ID']}",
        })
    return out


def candidates_from_smcclab(path: Path) -> list[dict]:
    if not path.exists():
        print(f"  note: {path} not found; skipping smcclab.au performances")
        return []
    out = []
    for p in yaml.safe_load(path.read_text(encoding="utf-8")) or []:
        if ME not in re.sub(r"<[^>]+>", "", p.get("authors", "")):
            continue
        date, city, country = parse_when_where(p.get("location", ""), p.get("year"))
        url = p.get("url", "")
        if url.startswith("/"):
            url = "https://smcclab.au" + url
        out.append({
            "title": html.unescape(p["title"]),
            "pure_type": SMCC_TYPE_MAP.get(p.get("type", "").lower(), "live-performance"),
            "date": date,
            "venue": p.get("venue", ""),
            "city": city,
            "country": country,
            "contributors": parse_credit(p.get("authors", "")),
            "url": url,
            "video": p.get("video", ""),
            "doi": norm_doi(url) if "doi.org/" in url else "",
            "source": f"smcclab:{date}:{slug(p['title'])}",
        })
    return out


def same_work(a: dict, b: dict) -> bool:
    if str(a.get("date", ""))[:4] != str(b.get("date", ""))[:4]:
        return False
    if a.get("doi") and a.get("doi") == b.get("doi"):
        return True
    ta, tb = set(norm_title(a["title"]).split()), set(norm_title(b["title"]).split())
    return bool(ta and tb) and len(ta & tb) / len(ta | tb) >= 0.6


def new_record(c: dict) -> dict:
    return {
        "id": f"{str(c['date'])[:4]}-{slug(c['title'])}",
        "title": c["title"],
        "pure_type": c["pure_type"],
        "date": c["date"],
        "venue": c["venue"],
        "city": c["city"],
        "country": c["country"],
        "my_role": "",
        "contributors": c["contributors"],
        "url": c["url"],
        "video": c["video"],
        "doi": c["doi"],
        "evidence": [],
        "research_statement": {"background": "", "contribution": "", "significance": ""},
        "pure": {"status": "todo", "id": ""},
        "sources": [c["source"]],
    }


def cmd_ntro_sync(entries: list[dict], smcc: Path) -> None:
    register = yaml.safe_load(REGISTER.read_text(encoding="utf-8")) if REGISTER.exists() else None
    register = register or []
    added = merged = 0
    for c in candidates_from_smcclab(smcc) + candidates_from_bib(entries):
        rec = next((r for r in register if c["source"] in r.get("sources", [])), None)
        rec = rec or next((r for r in register if same_work(r, c)), None)
        if rec is None:
            register.append(new_record(c))
            added += 1
            continue
        if c["source"] not in rec.setdefault("sources", []):
            rec["sources"].append(c["source"])
            merged += 1
        for k in ("venue", "city", "country", "url", "video", "doi"):
            if not rec.get(k) and c.get(k):
                rec[k] = c[k]
        if len(str(c["date"])) > len(str(rec.get("date", ""))):
            rec["date"] = c["date"]  # a more precise date
        if not rec.get("contributors"):
            rec["contributors"] = c["contributors"]
    register.sort(key=lambda r: str(r.get("date", "")), reverse=True)
    REGISTER.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# NTRO register for ANU Research Portal Plus (Pure). Hand-curated.\n"
        "# `uv run scripts/pure_export.py ntro sync` adds new records and fills empty\n"
        "# fields; it never overwrites values you have set. Set pure.status to\n"
        "# todo | submitted | in-pure | skip. pure_type is one of:\n"
        + "".join(f"#   {k}: {v}\n" for k, v in PURE_TYPES.items())
        + f"# research_statement: three parts, {STATEMENT_LIMIT} characters in total.\n\n"
    )
    REGISTER.write_text(header + yaml.safe_dump(register, sort_keys=False, allow_unicode=True, width=88),
                        encoding="utf-8")
    print(f"ntro sync: {added} new, {merged} merged from a second source, "
          f"{len(register)} records in {REGISTER.relative_to(ROOT)}")


def gaps(r: dict) -> list[str]:
    g = []
    if len(str(r.get("date", ""))) < 10:
        g.append("full date")
    for k in ("venue", "city", "country", "my_role"):
        if not r.get(k):
            g.append(k.replace("_", " "))
    if r.get("pure_type") not in PURE_TYPES:
        g.append("valid pure_type")
    if not (r.get("url") or r.get("video") or r.get("evidence")):
        g.append("evidence link")
    rs = r.get("research_statement") or {}
    if not all(rs.get(k) for k in ("background", "contribution", "significance")):
        g.append("research statement")
    return g


def cmd_ntro_sheets(pure: PureHoldings) -> None:
    if not REGISTER.exists():
        sys.exit("No register yet: run `ntro sync` first.")
    register = yaml.safe_load(REGISTER.read_text(encoding="utf-8")) or []
    todo = [r for r in register
            if (r.get("pure") or {}).get("status", "todo") in {"todo", ""}
            and not (pure and pure.holds(r["title"], r.get("doi", "")))]
    lines = ["# NTROs to enter in Research Portal Plus", "",
             f"{len(todo)} of {len(register)} register entries still to enter. "
             "Generated from `_pure/ntros.yml`; edit that file, not this one.", ""]
    for r in todo:
        rs = r.get("research_statement") or {}
        n = sum(len(rs.get(k) or "") for k in ("background", "contribution", "significance"))
        credits = "; ".join(f"{c['name']} ({c.get('role', '')})" for c in r.get("contributors") or [])
        lines += [f"## {r['title']}", ""]
        g = gaps(r)
        if g:
            lines += [f"> **Missing:** {', '.join(g)}", ""]
        lines += [
            "| Field | Value |", "| --- | --- |",
            f"| Output type | {PURE_TYPES.get(r.get('pure_type'), '?')} |",
            f"| Title | {r['title']} |",
            f"| Date | {r.get('date', '')} |",
            f"| Venue | {r.get('venue', '')} |",
            f"| Place | {', '.join(x for x in (r.get('city'), r.get('country')) if x)} |",
            f"| My role | {r.get('my_role', '')} |",
            f"| Contributors | {credits} |",
            f"| URL | {r.get('url', '')} |",
            f"| Video | {r.get('video', '')} |",
            f"| DOI | {r.get('doi', '')} |",
            f"| Evidence | {'; '.join(r.get('evidence') or [])} |",
            "",
            f"**Research statement** ({n}/{STATEMENT_LIMIT} characters)", "",
        ]
        for k in ("background", "contribution", "significance"):
            lines += [f"*Research {k}:* {rs.get(k) or '_(to write)_'}", ""]
        lines += [f"<sub>register id `{r['id']}` · sources: {', '.join(r.get('sources', []))}</sub>", ""]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "ntro-sheets.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"ntro sheets: {len(todo)} to enter, written to {(OUT / 'ntro-sheets.md').relative_to(ROOT)}")


# --- main -------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["traditional", "ntro", "all"])
    ap.add_argument("action", nargs="?", choices=["sync", "sheets"], help="for `ntro`")
    ap.add_argument("--in-pure", action="append", default=[], type=Path, metavar="FILE",
                    help="export or saved page listing what Pure already holds (repeatable)")
    ap.add_argument("--bib", type=Path, default=BIB)
    ap.add_argument("--performances", type=Path, default=SMCC_PERFS)
    a = ap.parse_args()

    pure = PureHoldings()
    for f in a.in_pure:
        pure.add_file(f.expanduser())
    if a.in_pure:
        print(f"Pure holdings: {len(pure.titles)} titles, {len(pure.dois)} DOIs")
    entries = load_bib(a.bib)

    if a.command in {"traditional", "all"}:
        cmd_traditional(entries, pure)
    if a.command == "all" or (a.command == "ntro" and a.action in {None, "sync"}):
        cmd_ntro_sync(entries, a.performances)
    if a.command == "all" or (a.command == "ntro" and a.action in {None, "sheets"}):
        cmd_ntro_sheets(pure)


if __name__ == "__main__":
    main()
