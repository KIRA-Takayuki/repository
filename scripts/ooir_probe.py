#!/usr/bin/env python3
"""Probe five OOIR categories from GitHub Actions; no paid APIs or email."""
import datetime
import json
import re
import urllib.parse
import urllib.request
from html.parser import HTMLParser

class Reader(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.links = []
        self.title = []
        self.in_title = False
    def handle_starttag(self, tag, attrs):
        at = dict(attrs)
        if tag == "title":
            self.in_title = True
        if tag == "a" and at.get("href"):
            self.links.append(at["href"])
    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
    def handle_data(self, data):
        x = data.strip()
        if x:
            self.text.append(x)
            if self.in_title:
                self.title.append(x)

FIELDS = [
    ("Ethics", "Philosophy & Religion", "Ethics"),
    ("Philosophy", "Philosophy & Religion", "Philosophy"),
    ("History & Philosophy of Science", "History & Philosophy of Science", "History & Philosophy of Science"),
    ("Law", "Social Sciences", "Law"),
    ("Political Science", "Social Sciences", "Political Science"),
]
results = []
for label, field, category in FIELDS:
    variants = [
        "https://ooir.org/trending.php?" + urllib.parse.urlencode({"field": field, "category": category}),
        "https://www.ooir.org/index.php?" + urllib.parse.urlencode({"field": field, "category": category}),
    ]
    for url in variants:
        entry = {"category": label, "url": url}
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (compatible; ScholarlyJournalAudit/1.0)",
                "Accept": "text/html,application/xhtml+xml",
            })
            with urllib.request.urlopen(req, timeout=25) as res:
                body = res.read(2000000).decode("utf-8", "replace")
                entry.update(http_status=res.status, final_url=res.url, bytes=len(body))
            parsed = Reader()
            parsed.feed(body)
            text = " ".join(parsed.text)
            dois = sorted(set(m.lower().rstrip(".,;)") for m in re.findall(r"10\\.\\d{4,9}/[^\\s<>\"']+", body, re.I)))
            entry.update(title=" ".join(parsed.title)[:160], link_count=len(parsed.links),
                doi_count=len(dois), doi_samples=dois[:15], excerpt=text[:500],
                page_has_articles=bool(re.search(r"latest articles|trending papers|recent articles|journal", text, re.I)))
        except Exception as exc:
            entry["error"] = str(exc)[:250]
        results.append(entry)
        print(json.dumps(entry, ensure_ascii=False), flush=True)
report = {"checked_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(), "results": results}
with open("ooir-probe-result.json", "w", encoding="utf-8") as f:
    json.dump(report, f, ensure_ascii=False, indent=2)
