#!/usr/bin/env python3
"""Five-discipline discovery via free OpenAlex/Crossref.

This is discovery, not a publication verifier or automatic introduction ledger writer.
No email sending, paid APIs, or OpenAI API use.
"""
import datetime as dt
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlencode
import requests

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "state"
STATE.mkdir(exist_ok=True)
UA = "ScholarlyDiscovery/1.0 (GitHub KIRA-Takayuki/repository; respectful noncommercial metadata checks)"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA, "Accept": "application/json"})
TODAY = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
SINCE = TODAY - dt.timedelta(days=14)
CATEGORIES = {
    "Ethics": ["Ethics", "Philosophy"],
    "Philosophy": ["Philosophy"],
    "History & Philosophy of Science": ["History and Philosophy of Science"],
    "Law": ["Law"],
    "Political Science": ["Political Science and International Relations", "Political Science"],
}

def norm(doi):
    return re.sub(r"^doi:\s*", "", re.sub(r"^https?://(?:dx\.)?doi\.org/", "", (doi or "").strip(), flags=re.I), flags=re.I).lower().strip().rstrip(".,;")

def request_json(url, params=None):
    err = None
    for tries in range(3):
        try:
            r = SESSION.get(url, params=params, timeout=25)
            if r.status_code in (403, 401):
                raise PermissionError("HTTP %s" % r.status_code)
            if r.status_code == 429 or r.status_code >= 500:
                raise requests.HTTPError("HTTP %s" % r.status_code)
            if not r.ok:
                raise RuntimeError("HTTP %s" % r.status_code)
            return r.json()
        except Exception as exc:
            err = exc
            if isinstance(exc, PermissionError):
                break
            time.sleep(1.5*(tries+1))
    raise RuntimeError(str(err))

def abstracts(inverted):
    if not isinstance(inverted, dict): return ""
    pairs = [(pos, word) for word, positions in inverted.items() for pos in positions]
    return " ".join(word for _, word in sorted(pairs))[:18000]

def authors(work):
    return [a.get("author", {}).get("display_name", "") for a in (work.get("authorships") or []) if a.get("author", {}).get("display_name")][:20]

def parse_categories():
    # Search taxonomy, match *exact* subfield name; never silently widen categories.
    tax = {}
    for label, target_names in CATEGORIES.items():
        try:
            results = request_json("https://api.openalex.org/subfields", {"search": target_names[0], "per_page": 100})
            matches = [x for x in results.get("results", []) if x.get("display_name", "").casefold() in {v.casefold() for v in target_names}]
            if not matches and label == "Ethics":
                # OpenAlex often groups normative ethics under Philosophy; flag overlap.
                backup = request_json("https://api.openalex.org/subfields", {"search": "Philosophy", "per_page": 100})
                matches = [x for x in backup.get("results", []) if x.get("display_name", "").casefold() == "philosophy"]
            tax[label] = [{"id": str(x.get("id", "")).rsplit("/", 1)[-1], "name": x.get("display_name")} for x in matches]
        except Exception as exc:
            tax[label] = [{"error": str(exc)[:160]}]
    return tax

class OpenAlexScanMismatch(RuntimeError):
    """The records returned do not establish complete coverage of a window."""


def openalex_pages(sid, label, diagnostics, lo=SINCE, hi=TODAY):
    """Scan stable ID order, splitting/retrying instead of accepting partial pages."""
    key = os.environ.get("OPENALEX_API_KEY", "").strip()
    page_size = 100
    fields = "id,doi,type,title,authorships,primary_location,publication_date,abstract_inverted_index"

    def scan(start, end, partitions=()):
        params = {
            "filter": f"from_publication_date:{start},to_publication_date:{end},topics.subfield.id:{sid},type:article|review,primary_location.source.type:journal",
            # Publication date is shared by many works. Sort by the unique ID
            # so offset pagination has a stable tie-break even without a key.
            "sort": "openalex:asc", "per_page": page_size, "select": fields,
        }
        if partitions:
            params["filter"] += "," + ",".join(partitions)
        if key:
            params["api_key"] = key

        def fetch(**paging):
            return request_json("https://api.openalex.org/works", {**params, **paging})

        def halves():
            mid = start + (end - start) // 2
            yield from scan(start, mid, partitions)
            yield from scan(mid + dt.timedelta(days=1), end, partitions)

        for attempt in range(1, 4):
            diag = {"from": str(start), "to": str(end), "unique": 0, "pages": 0,
                    "mode": "cursor" if key else "basic", "attempt": attempt,
                    "complete": False}
            if partitions:
                diag["filters"] = list(partitions)
            diagnostics.append(diag)
            try:
                page, cursor = 1, "*"
                cursors, seen, records = set(), set(), []
                while True:
                    res = fetch(cursor=cursor) if key else fetch(page=page)
                    diag["pages"] += 1
                    meta = res.get("meta") or {}
                    count = meta.get("count")
                    if type(count) is not int or count < 0:
                        raise OpenAlexScanMismatch("Missing/invalid meta.count")
                    if page == 1:
                        expected = count
                        diag["expected"] = expected
                        if not key and expected > 10000:
                            if start == end:
                                raise RuntimeError(f"Single-day result exceeds basic paging limit: {start} ({expected})")
                            diag["split"] = "basic paging limit"
                            break
                    elif count != expected:
                        raise OpenAlexScanMismatch(f"API count changed from {expected} to {count}")
                    batch = res.get("results")
                    if not isinstance(batch, list):
                        raise OpenAlexScanMismatch("Missing/invalid results")
                    for w in batch:
                        wid = w.get("id")
                        if not wid or wid in seen:
                            raise OpenAlexScanMismatch("Missing or repeated OpenAlex work ID")
                        seen.add(wid)
                    records.extend(batch)
                    diag["unique"] = len(seen)
                    if len(seen) > expected:
                        raise OpenAlexScanMismatch(f"Unique results {len(seen)} > API count {expected}")
                    if key:
                        nxt = meta.get("next_cursor")
                        if not nxt:
                            break
                        if nxt in cursors or not batch:
                            raise OpenAlexScanMismatch("Repeated cursor or empty nonterminal page")
                        cursors.add(nxt)
                        cursor = nxt
                    else:
                        if page * page_size >= expected:
                            break
                        if len(batch) != page_size:
                            raise OpenAlexScanMismatch("Short basic page before the last page")
                    page += 1
                    time.sleep(0.3)
                if not diag.get("split") and len(seen) != expected:
                    raise OpenAlexScanMismatch(f"Unique results {len(seen)} != API count {expected}")
            except OpenAlexScanMismatch as exc:
                diag["error"] = str(exc)
                if start < end:
                    diag["split"] = "pagination or index changed"
                    yield from halves()
                    return
                # Split a moving single date into exhaustive disjoint buckets.
                facets = ("has_doi", "is_oa", "has_abstract")
                if attempt == 3 and len(partitions) < len(facets):
                    facet = facets[len(partitions)]
                    diag["split"] = facet
                    for value in ("true", "false"):
                        yield from scan(start, end, (*partitions, f"{facet}:{value}"))
                    return
                if attempt == 3:
                    raise
                time.sleep(attempt)
            else:
                if diag.get("split"):
                    yield from halves()
                    return
                diag["complete"] = True
                for offset in range(0, len(records), page_size):
                    yield records[offset:offset + page_size]
                return

    seen_across_partitions = set()
    for batch in scan(lo, hi):
        for work in batch:
            wid = work["id"]
            if wid in seen_across_partitions:
                raise OpenAlexScanMismatch("A work appeared in more than one partition")
            seen_across_partitions.add(wid)
        yield batch


def merge_candidate(candidates, introduced, doi, record, source, labels=()):
    doi = norm(doi)
    if not doi.startswith("10.") or doi in introduced or doi.startswith(("10.3390/", "10.5281/zenodo.", "10.48550/arxiv.")):
        return False
    if "mdpi" in str(record.get("publisher", "")).lower():
        return False
    rec = candidates.setdefault(doi, {"doi": doi, "categories": [], "crossref": {}, "review_status": "candidate_unverified"})
    origins = rec.setdefault("sources", [rec["source"]] if rec.get("source") else [])
    if source not in origins: origins.append(source)
    for k, v in record.items():
        if v and not rec.get(k): rec[k] = v
    for label in labels:
        if label not in rec["categories"]: rec["categories"].append(label)
    rec.setdefault("source", source)
    return True

def crossref_record(w):
    date = (w.get("published-online") or w.get("published") or {}).get("date-parts", [[]])[0]
    date = "-".join(str(v).zfill(2) for v in date) if len(date) == 3 else ""
    return {"title": (w.get("title") or [""])[0], "journal": (w.get("container-title") or [""])[0],
            "authors": [" ".join(filter(None, (a.get("given"), a.get("family")))) for a in w.get("author", [])],
            "publisher": w.get("publisher"), "publication_date_openalex": date,
            "abstract": re.sub(r"<[^>]+>", " ", w.get("abstract") or "")}

def crossref_independent(candidates, introduced):
    # Independent bibliographic searches: Crossref has no dependable current subject taxonomy.
    # Search topic terms without relying on OpenAlex DOIs.
    terms = {"Ethics": ["ethics", "moral philosophy", "bioethics", "normative ethics"],
             "Philosophy": ["philosophy", "epistemology", "metaphysics", "political philosophy"],
             "History & Philosophy of Science": ["philosophy of science", "history of science"],
             "Law": ["law", "jurisprudence", "legal theory"],
             "Political Science": ["political science", "political theory", "political institutions"]}
    status = {}
    for label, queries in terms.items():
        results = []
        for term in queries:
            seen = set()
            diag = {"query": term, "count": 0, "complete": False}
            try:
                params = {"query.bibliographic": term, "filter": f"from-pub-date:{SINCE},until-pub-date:{TODAY},type:journal-article", "rows": 1000, "cursor": "*"}
                mail = os.environ.get("CROSSREF_MAILTO", "").strip()
                if mail: params["mailto"] = mail
                cursors = set()
                while True:
                    msg = request_json("https://api.crossref.org/works", params)["message"]
                    diag["total_results"] = msg["total-results"]
                    batch = msg["items"]
                    for w in batch:
                        doi = norm(w.get("DOI"))
                        if doi: seen.add(doi)
                        if w.get("type") == "journal-article":
                            merge_candidate(candidates, introduced, doi, crossref_record(w), "Crossref-independent", [label])
                    if len(seen) >= msg["total-results"]:
                        diag["complete"] = len(seen) == msg["total-results"]
                        break
                    if not batch:
                        raise RuntimeError("Empty page before expected count")
                    cursor = msg.get("next-cursor")
                    if not cursor or cursor in cursors: raise RuntimeError("Missing/repeated Crossref cursor")
                    cursors.add(cursor)
                    params["cursor"] = cursor
                    time.sleep(0.3)
            except Exception as exc:
                diag["error"] = str(exc)
            diag["count"] = len(seen)
            results.append(diag)
        status[label] = results
    return status

def reconcile_journals(candidates, introduced):
    daily = json.loads((STATE / "latest-daily.json").read_text(encoding="utf-8"))
    manifest = json.loads((ROOT / "data/journals.json").read_text(encoding="utf-8"))
    journals = {j["id"]: j for j in manifest["journals"]}
    counts = {}
    differences = {"journal_only": [], "discipline_only": [], "both": []}
    daily_dois = set()
    for w in daily["items"]:
        doi = norm(w.get("doi"))
        if not doi: continue
        if not doi.startswith("10.") or doi.startswith(("10.3390/", "10.5281/zenodo.", "10.48550/arxiv.")): continue
        daily_dois.add(doi)
        old = candidates.get(doi, {})
        origins = old.get("sources", [old.get("source")])
        match = any(x in ("OpenAlex", "Crossref-independent") for x in origins)
        differences["both" if match else "journal_only"].append(doi)
        journal = journals.get(w.get("journal_id"), {})
        category = journal.get("category", "")
        labels = []
        if "法" in category: labels.append("Law")
        if "倫理" in category: labels.append("Ethics")
        if "哲学" in category: labels.append("Philosophy")
        if "政治" in category: labels.append("Political Science")
        if doi in introduced: continue
        merge_candidate(candidates, introduced, doi, {"title": w.get("title"), "authors": w.get("authors"), "journal": w.get("journal"), "publication_date_openalex": w.get("date"), "abstract": w.get("abstract"), "journal_id": w.get("journal_id")}, "Journal-monitor", labels)
        counts[category] = counts.get(category, 0) + 1
    # Compare only the journal scan's publication window and monitored journal names.
    names = {j["journal"].casefold().strip() for j in journals.values()}
    lo, hi = daily.get("window_start_jst", ""), daily.get("window_end_jst", "")
    for doi, w in candidates.items():
        if doi not in daily_dois and str(w.get("journal") or "").casefold().strip() in names and lo <= (w.get("publication_date_openalex") or "") <= hi:
            differences["discipline_only"].append(doi)
    return {"journal_total": len(journals), "publisher_only_ids": [j["id"] for j in manifest.get("publisher_only_journals", [])], "scanned_journal_total": daily.get("journal_total"), "collected_on": daily.get("collected_on"), "fresh": daily.get("collected_on") == str(TODAY), "journal_scan_counts": daily.get("counts") or {}, "category_counts": counts, "differences": differences, "counts": {k: len(v) for k,v in differences.items()}}

def main():
    ledger = json.loads((STATE / "introduced-dois.json").read_text(encoding="utf-8")).get("introduced_dois", {})
    introduced = {norm(x) for x in (ledger.keys() if isinstance(ledger, dict) else ledger)}
    taxonomy = parse_categories()
    candidates = {}
    stats = {}
    subfield_cache = {}
    previous_path = STATE / 'latest-disciplinary-candidates.json'
    if previous_path.exists():
        previous = json.loads(previous_path.read_text(encoding='utf-8'))
        for rec in previous.get('candidates', []):
            doi = norm(rec.get('doi'))
            if doi and not doi.startswith(("10.3390/", "10.5281/zenodo.", "10.48550/arxiv.")) and doi not in introduced and (rec.get('publication_date_openalex') or '') >= str(TODAY - dt.timedelta(days=45)):
                candidates[doi] = rec
    for label, subfields in taxonomy.items():
        ids = [x["id"] for x in subfields if "id" in x]
        count = 0
        errors = [x['error'] for x in subfields if 'error' in x]
        if not ids: errors.append('No matching taxonomy')
        complete = bool(ids)
        diagnostics = []
        for sid in ids:
            try:
                # Ethics and Philosophy may map to the same subfield. Both
                # labels must use the same fully verified query result.
                if sid not in subfield_cache:
                    source_diagnostics = []
                    try:
                        try:
                            batches = list(openalex_pages(sid, label, source_diagnostics))
                        except OpenAlexScanMismatch:
                            batches = list(openalex_pages(sid, label, source_diagnostics))
                    finally:
                        diagnostics.extend(source_diagnostics)
                    subfield_cache[sid] = (batches, source_diagnostics)
                else:
                    batches, source_diagnostics = subfield_cache[sid]
                    diagnostics.extend(dict(entry, reused_subfield=sid) for entry in source_diagnostics)
                for batch in batches:
                    count += len(batch)
                    for w in batch:
                        doi = norm(w.get("doi"))
                        # Keep journal research output; avoid repositories, dissertations and book chapters.
                        if w.get("type") not in ("article", "review"): continue
                        if not ((w.get("primary_location") or {}).get("source") or {}).get("display_name"): continue
                        if not doi or not doi.startswith("10.") or doi in introduced or doi.startswith(("10.3390/", "10.5281/zenodo.", "10.48550/arxiv.")): continue
                        source = ((w.get("primary_location") or {}).get("source") or {})
                        if "mdpi" in str(source.get("host_organization_name", "")).lower() or source.get("type") != "journal": continue
                        rec = candidates.setdefault(doi, {"doi": doi, "title": w.get("title"), "authors": authors(w),
                            "journal": source.get("display_name"), "publication_date_openalex": w.get("publication_date"),
                            "abstract": abstracts(w.get("abstract_inverted_index")), "openalex_id": w.get("id"),
                            "categories": [], "crossref": {}, "source": "OpenAlex", "review_status": "candidate_unverified"})
                        if label not in rec["categories"]: rec["categories"].append(label)
                        origins = rec.setdefault("sources", [rec["source"]] if rec.get("source") else [])
                        if "OpenAlex" not in origins: origins.append("OpenAlex")
            except Exception as exc:
                errors.append(f"subfield {sid}: {str(exc)[:150]}")
        stats[label] = {"taxonomy": subfields, "raw_records_scanned": count,
                        "queries": diagnostics, "complete": complete and not errors, "errors": errors}
    crossref_status = crossref_independent(candidates, introduced)
    # Crossref enrichment is bounded per run; unprocessed candidates persist.
    chosen = []
    for label in CATEGORIES:
        chosen.extend([doi for doi, value in candidates.items() if label in value["categories"] and not value.get("crossref")][:20])
    for doi in list(dict.fromkeys(chosen))[:100]:
        try:
            msg = request_json("https://api.crossref.org/works/" + doi).get("message", {})
            candidates[doi]["crossref"] = {
                "title": (msg.get("title") or [""])[0], "type": msg.get("type"),
                "published_online": msg.get("published-online", {}).get("date-parts"),
                "published": msg.get("published", {}).get("date-parts"),
                "abstract": re.sub(r"<[^>]+>", " ", msg.get("abstract") or "")[:12000],
            }
        except Exception as exc:
            candidates[doi]["crossref_error"] = str(exc)[:160]
    reconciliation = reconcile_journals(candidates, introduced)
    report = {"crossref_independent": crossref_status, "journal_reconciliation": reconciliation, "collected_at_utc":dt.datetime.now(dt.timezone.utc).isoformat(),
              "window_start":str(SINCE), "window_end":str(TODAY), "categories":stats,
              "openalex_complete":all(x["complete"] for x in stats.values()), "candidate_count":len(candidates),
              "candidates":sorted(candidates.values(), key=lambda c:(c.get("publication_date_openalex") or ""), reverse=True),
              "note":"Candidate metadata only. Not formally introduced; verify original paper and prior conversations."}
    (STATE/"latest-disciplinary-candidates.json").write_text(json.dumps(report,ensure_ascii=False,separators=(',', ':'))+"\n",encoding="utf-8")
    checks = {
        "openalex": report["openalex_complete"],
        "crossref": all(q["complete"] and q["count"] == q.get("total_results") for qs in crossref_status.values() for q in qs),
        "journals": reconciliation["fresh"] and reconciliation["scanned_journal_total"] == reconciliation["journal_total"] and reconciliation["journal_scan_counts"].get("checked") == reconciliation["journal_total"] and not any(reconciliation["journal_scan_counts"].get(k) for k in ("failed","truncated","unresolved")),
    }
    summary = {
        "collected_at_utc": report["collected_at_utc"], "window_end": str(TODAY),
        "candidate_count": len(candidates), "checks": checks, "passed": all(checks.values()),
        "openalex": stats, "crossref": crossref_status,
        "journals": {k:v for k,v in reconciliation.items() if k != "differences"},
    }
    (STATE/"latest-disciplinary-audit.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    print(json.dumps({"checks":checks,"candidate_count":len(candidates)},ensure_ascii=False))
    # Output even on limited API failures so errors remain visible.
if __name__ == "__main__":
    main()
