"""Independent no-cost metadata monitor for Free & Equal (J028).

Harvest Crossref, OpenAlex, the publisher's public OAI-PMH endpoint, and DOAJ.
Preserve a 90-day unintroduced queue even when a source is temporarily down.
Never treat discovery as formal introduction or bypass publisher access controls.
"""
from __future__ import annotations
import datetime as dt
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup
from monitor import crossref_candidates, crossref_to_item, openalex_candidates, openalex_to_item
from build_daily import enrich, daily_candidates, extract_publisher, text_clean

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "state" / "latest-free-equal.json"
LEDGER = ROOT / "state" / "introduced-dois.json"
JOURNAL = "Free & Equal: A Journal of Ethics and Public Affairs"
ISSN = "2977-5930"
SOURCE_ID = "S5407040238"
PREFIX = "10.16995/fe."
JST = dt.timezone(dt.timedelta(hours=9))
KNOWN_TEST = {"10.16995/fe.25312", "10.16995/fe.27183"}
OAI = "https://freeandequaljournal.org/api/oai/"
DOAJ = "https://doaj.org/api/search/articles/" + quote("issn:" + ISSN, safe=":")

def read(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default

def doi_norm(value):
    return re.sub(r"^https?://(?:dx\.)?doi\.org/|^doi:\s*", "", str(value or "").strip(), flags=re.I).lower()

def valid_doi(value):
    return bool(re.fullmatch(r"10\.16995/fe\.\d+", doi_norm(value)))

def day(value):
    try:
        return dt.date.fromisoformat(str(value or "")[:10]).isoformat()
    except ValueError:
        return ""

def clean(value):
    return text_clean(BeautifulSoup(str(value or ""), "html.parser").get_text(" ", strip=True))

def item(doi, title, authors, date, abstract, origin, **extra):
    doi = doi_norm(doi)
    if not valid_doi(doi) or not title:
        return None
    return {"doi": doi, "title": clean(title), "authors": [clean(a) for a in authors if a],
            "date": day(date), "abstract": clean(abstract), "origin": origin, "journal_id": "J028",
            "journal": JOURNAL, "url": "https://doi.org/" + doi, **extra}

def from_crossref(session, start, today):
    records, overflow = crossref_candidates(session, ISSN, start, today)
    if overflow:
        raise ValueError("Crossref pagination not completed")
    out = []
    for r in records:
        if not valid_doi(r.get("DOI")):
            continue
        x = crossref_to_item(r, "J028")
        if x:
            out.append(x)
        elif r.get("title"):
            x = item(r.get("DOI"), r["title"][0], [], "", r.get("abstract"), "crossref")
            if x:
                out.append(x)
    return out

def from_openalex(session, start, today):
    records, overflow = openalex_candidates(session, SOURCE_ID, start, today)
    if overflow:
        raise ValueError("OpenAlex pagination not completed")
    return [x for r in records if (x := openalex_to_item(r, "J028")) and valid_doi(x["doi"])]

def from_oai(session, start, today):
    ns = {"o": "http://www.openarchives.org/OAI/2.0/", "dc": "http://purl.org/dc/elements/1.1/"}
    out = []
    params = {"verb": "ListRecords", "metadataPrefix": "oai_dc"}
    tokens = set()
    for _ in range(20):
        r = session.get(OAI, params=params, timeout=15, headers={"Accept": "application/xml,text/xml"})
        r.raise_for_status()
        root = ET.fromstring(r.content)
        if root.tag != "{" + ns["o"] + "}OAI-PMH":
            raise ValueError("Publisher endpoint did not return OAI-PMH XML")
        error = root.find("o:error", ns)
        if error is not None:
            if error.get("code") == "noRecordsMatch":
                return out
            raise ValueError("OAI " + str(error.get("code")))
        listing = root.find("o:ListRecords", ns)
        if listing is None:
            raise ValueError("OAI ListRecords missing")
        for record in listing.findall("o:record", ns):
            if record.find("o:header", ns).get("status") == "deleted":
                continue
            metadata = record.find("o:metadata", ns)
            if metadata is None:
                continue
            def vals(tag):
                return [n.text or "" for n in metadata.findall(".//dc:" + tag, ns)]
            ids = vals("identifier")
            doi = next((doi_norm(x) for x in ids if valid_doi(x)), "")
            dates = sorted(d for val in vals("date") if (d := day(val)))
            x = item(doi, next(iter(vals("title")), ""), vals("creator"),
                     dates[0] if dates else "", next(iter(vals("description")), ""), "publisher_oai",
                     publisher_metadata_url=OAI)
            if x:
                out.append(x)
        token = listing.find("o:resumptionToken", ns)
        token = (token.text or "").strip() if token is not None else ""
        if not token:
            return out
        if token in tokens:
            raise ValueError("OAI repeated pagination token")
        tokens.add(token)
        params = {"verb": "ListRecords", "resumptionToken": token}
    raise ValueError("OAI pagination limit reached")

def from_doaj(session, start, today):
    out, count = [], None
    seen = set()
    for page in range(1, 21):
        r = session.get(DOAJ, params={"page": page, "pageSize": 100}, timeout=15)
        r.raise_for_status()
        body = r.json()
        records = body.get("results")
        total = body.get("total")
        if not isinstance(records, list) or type(total) is not int or total < 0:
            raise ValueError("DOAJ invalid count/results")
        if count is None:
            count = total
        elif count != total:
            raise ValueError("DOAJ count changed during paging")
        for rec in records:
            rid = rec.get("id")
            if not rid or rid in seen:
                raise ValueError("DOAJ record id missing or repeated")
            seen.add(rid)
            b = rec.get("bibjson", {})
            doi = next((z.get("id") for z in b.get("identifier", []) if z.get("type", "").lower() == "doi"), "")
            # DOAJ year/month are not a day; retain an undated record without inventing one.
            x = item(doi, b.get("title", ""), [a.get("name", "") for a in b.get("author", [])],
                     b.get("publication_date", ""), b.get("abstract", ""), "doaj",
                     publication_year=b.get("year"))
            if x:
                out.append(x)
        if len(seen) == count:
            return out
        if len(seen) > count or not records:
            raise ValueError("DOAJ incomplete pagination")
    raise ValueError("DOAJ pagination limit reached")

def merge(target, work, source):
    doi = doi_norm(work.get("doi"))
    if not valid_doi(doi):
        return
    if doi not in target:
        target[doi] = dict(work)
        target[doi]["sources"] = []
        target[doi]["source_dates"] = {}
    out = target[doi]
    if source not in out["sources"]:
        out["sources"].append(source)
    if day(work.get("date")):
        out["source_dates"][source] = day(work["date"])
    # Crossref and publisher evidence lead; independent indexes fill omissions.
    for k in ("title", "authors", "date", "abstract", "publication_year", "publisher_metadata_url", "crossref_subtype"):
        if not out.get(k) and work.get(k):
            out[k] = work[k]
    out["journal"] = JOURNAL
    out["journal_id"] = "J028"
    out["url"] = "https://doi.org/" + doi

def resolve_date(work):
    """Publisher OAI article date outranks a generic indexing-year date.
    A matching publisher article page is independently checked by enrich().
    """
    dates = work.get("source_dates", {})
    for source in ("publisher_oai", "crossref", "openalex", "doaj", "previous_snapshot"):
        date = day(dates.get(source))
        if date:
            work["date"] = date
            work["date_source"] = source
            return
    work["date_source"] = ""

def self_test():
    assert valid_doi("https://doi.org/10.16995/FE.25312") and not valid_doi("10.16995/pp.25312")
    a = {}
    merge(a, item("10.16995/fe.1", "A", ["A Author"], "2026-01-01", "", "crossref"), "crossref")
    merge(a, item("10.16995/fe.1", "A", ["A Author"], "", "abstract", "doaj"), "doaj")
    assert a["10.16995/fe.1"]["date"] == "2026-01-01" and len(a["10.16995/fe.1"]["sources"]) == 2
    assert not day("2026-12") and not day("2026")
    # Real failure pattern: OpenAlex gives January 1, publisher gives December 30.
    misdated = {}
    merge(misdated, item("10.16995/fe.2", "B", ["Author"], "2026-01-01", "", "openalex"), "openalex")
    merge(misdated, item("10.16995/fe.2", "B", ["Author"], "2026-12-30", "", "publisher_oai"), "publisher_oai")
    resolve_date(misdated["10.16995/fe.2"])
    assert misdated["10.16995/fe.2"]["date"] == "2026-12-30"
    assert misdated["10.16995/fe.2"]["date_source"] == "publisher_oai"
    now = dt.date(2026, 12, 31)
    fe = item("10.16995/fe.123", "Late-detected article", ["Author"], "2026-11-01", "abstract", "crossref")
    other = dict(fe, doi="10.1234/test", journal_id="J001")
    assert [x["doi"] for x in daily_candidates({"items": [other]}, {"items": [fe, fe]}, now, set())] == [fe["doi"]]
    assert not daily_candidates({"items": [fe]}, {"items": [fe]}, now, {fe["doi"]})
    fake = '<meta name="citation_doi" content="10.16995/fe.123"><meta name="citation_publication_date" content="2026/12/30">'
    assert extract_publisher(fake, "10.16995/fe.123")["online_date"] == "2026-12-30"
    assert not extract_publisher(fake, "10.16995/fe.124")["doi_matched"]

def main():
    self_test()
    now = dt.datetime.now(JST)
    today = now.date()
    start = today - dt.timedelta(days=90)
    harvest_start = dt.date(2025, 1, 1)
    previous = read(OUT, {})
    known = {doi_norm(d) for d in read(LEDGER, {}).get("introduced_dois", {})}
    session = requests.Session()
    session.headers.update({"User-Agent": "JournalMonitor/2.0 (scholarly metadata; " + os.getenv("CROSSREF_MAILTO", "journal-monitor@example.org") + ")"})
    target, status = {}, {}
    sources = {"crossref": from_crossref, "openalex": from_openalex, "publisher_oai": from_oai, "doaj": from_doaj}
    for name, fetcher in sources.items():
        try:
            results = fetcher(session, harvest_start, today)
            unique = {doi_norm(x["doi"]) for x in results if valid_doi(x.get("doi"))}
            status[name] = {"status": "complete" if unique else "empty", "doi_count": len(unique),
                            "dois": sorted(unique), "test_dois_found": sorted(unique & KNOWN_TEST)}
            for work in results:
                merge(target, work, name)
        except Exception as exc:
            status[name] = {"status": "failed", "error": type(exc).__name__ + ": " + str(exc)[:180]}
    # Carry forward existing recent candidates when one day's source is incomplete.
    for old in previous.get("items", []):
        if old.get("doi") not in known and start.isoformat() <= old.get("date", "") <= today.isoformat():
            if old["doi"] not in target:
                merge(target, old, "previous_snapshot")
    for work in target.values():
        resolve_date(work)
    date_conflicts = [{"doi": d, "source_dates": work["source_dates"], "selected_date": work["date"],
                       "selected_source": work["date_source"]}
                      for d, work in sorted(target.items()) if len(set(work.get("source_dates", {}).values())) > 1]
    first_seen = read(ROOT / "state" / "first-seen.json", {})
    old_seen = previous.get("first_seen_jst", {})
    first_seen = {d: when for d, when in first_seen.items() if valid_doi(d)} | old_seen
    for d in target:
        first_seen.setdefault(d, today.isoformat())
    pending, unresolved = [], []
    evidence = {}
    for d, work in sorted(target.items(), key=lambda x: (x[1].get("date", ""), x[0]), reverse=True):
        date = work.get("date") or ""
        if not date and d not in known:
            # Unknown publication dates are retained for explicit follow-up, never silently dated.
            unresolved.append({"doi": d, "title": work["title"], "sources": work["sources"]})
        is_pending = d not in known and start.isoformat() <= date <= today.isoformat()
        if not is_pending and not ("--assert-known" in sys.argv and d in KNOWN_TEST):
            continue
        work["first_seen_jst"] = first_seen[d]
        result = enrich(work, session, start.isoformat(), today.isoformat())
        result["already_introduced"] = d in known
        if d in KNOWN_TEST:
            evidence[d] = {"publisher_doi_matched": result.get("publisher_doi_matched"),
                           "publisher_online_date": result.get("publisher_online_date"),
                           "abstract_available": bool(result.get("abstract")), "sources": result["sources"],
                           "source_dates": result.get("source_dates", {}), "selected_date": result.get("date"),
                           "selected_date_source": result.get("date_source")}
        if is_pending:
            pending.append(result)
    complete = [name for name, s in status.items() if s.get("status") == "complete"]
    coverage = "multiple_sources" if len(complete) >= 2 else "single_source" if complete else "failed"
    snapshot = {"journal_id": "J028", "journal": JOURNAL, "collected_on": today.isoformat(),
                "checked_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                "run_id": os.getenv("GITHUB_RUN_ID"), "commit_sha": os.getenv("GITHUB_SHA"),
                "window_start": start.isoformat(), "window_end": today.isoformat(),
                "coverage_status": coverage, "sources": status, "discovered_doi_count": len(target),
                "pending_count": len(pending), "items": pending, "unresolved_metadata": unresolved,
                "first_seen_jst": first_seen, "regression_evidence": evidence, "date_conflicts": date_conflicts,
                "meaning": "Independent candidate queue, not a formal introduction. Re-read introduced DOI ledger before delivery."}
    # Test the actual scheduled-digest consumer on this real run's output
    # (not only on a synthetic fixture). Introduced DOI ledger remains read-only.
    main_source = read(ROOT / "state" / "latest-candidates.json", {})
    selected = daily_candidates(main_source, snapshot, today, known)
    selected_fe = {doi_norm(x["doi"]): x for x in selected if x.get("journal_id") == "J028"}
    expected_pending = {doi_norm(x["doi"]) for x in pending}
    integration_passed = expected_pending <= set(selected_fe) and not (set(selected_fe) & known)
    snapshot["daily_integration"] = {"passed": integration_passed,
                                     "selected_fe_dois": sorted(selected_fe),
                                     "pending_included": sorted(expected_pending & set(selected_fe)),
                                     "introduced_dois_excluded": sorted(KNOWN_TEST & known),
                                     "main_collected_on": main_source.get("collected_on")}
    OUT.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert integration_passed, "Real-data daily shortlist integration failed"
    print(json.dumps({k: snapshot[k] for k in ("coverage_status", "sources", "discovered_doi_count", "pending_count", "regression_evidence")}, ensure_ascii=False))
    if "--assert-known" in sys.argv:
        assert KNOWN_TEST <= set(target), "Current 2026-12-30 control articles not recovered"
        assert all(evidence[d]["abstract_available"] for d in KNOWN_TEST), "Current article abstracts missing"
        assert all(evidence[d]["publisher_doi_matched"] and evidence[d]["selected_date"] == evidence[d]["publisher_online_date"] and evidence[d]["selected_date"] in {"2026-12-30", "2026-12-31"} and evidence[d]["source_dates"].get("publisher_oai") == evidence[d]["selected_date"] for d in KNOWN_TEST), "Known publisher dates not independently recovered"
        assert status.get("publisher_oai", {}).get("status") == "complete", "Official publisher OAI control failed"
        assert coverage == "multiple_sources", "Independent source control failed"
    return 0 if coverage != "failed" else 2

if __name__ == "__main__":
    sys.exit(main())
