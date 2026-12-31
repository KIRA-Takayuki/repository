"""All-journal independent coverage audit and recovery queue; no paid APIs."""
from __future__ import annotations
import concurrent.futures as cf
import datetime as dt
from email.utils import parsedate_to_datetime
import html
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from urllib.parse import urljoin, urlsplit, unquote, quote

import requests
from bs4 import BeautifulSoup
from monitor import crossref_candidates, crossref_to_item, openalex_candidates, openalex_to_item, get, date_parts, first_publication_crossref
from build_daily import kind_guess, abstract_review, text_clean, publisher_urls, extract_publisher

ROOT=Path(__file__).resolve().parent
STATE=ROOT/"state"
JST=dt.timezone(dt.timedelta(hours=9))
NOW=dt.datetime.now(JST).date()
START=NOW-dt.timedelta(days=90)
RECENT=NOW-dt.timedelta(days=45)
UA="JournalCoverageAudit/1.0 scholarly metadata ("+os.getenv("CROSSREF_MAILTO","journal-monitor@example.org")+")"
DOI_RE=re.compile(r"10\.\d{4,9}/[^\s<>\"?#]+",re.I)
LOCK=threading.Lock()
LAST={}
EXTRA={
 "J085":["https://univ-droit.fr/recherche/actualites-de-la-recherche/parutions/65008-revue-dhistoire-des-facultes-de-droit-et-de-la-culture-juridique-2"],
 "J129":["https://www.droitphilosophie.com/volumes/","https://www.droitphilosophie.com/publications/"],
 "J133":["https://juspoliticum.com/volumes"],
 "J009":["https://www.steiner-verlag.de/brand/Archiv-fuer-Rechts-und-Sozialphilosophie"],
 "J044":["https://igjr.org/ojs/index.php/igjr","https://ethik-und-gesellschaft.de/ojs/index.php/igjr/index"],
 "J046":["https://publicreason.ro/arhiva","https://publicreason.ro/home"],
 "J109":["https://journals.ub.uni-koeln.de/index.php/xphi"],
 "J112":["https://yalelawjournal.org/","https://yalelawjournal.org/forum"],
 "J117":["https://texaslawreview.org/","https://texaslawreview.org/archive/"],
 "J122":["https://nyulawreview.org/issues/","https://nyulawreview.org/"],
 "J165":["https://www.inlibra.com/de/journal/view/issn/2364-1355/volumes","https://www.nomos.de/zeitschriften/rphz/"],
 "J166":["https://www.mohrsiebeck.com/zeitschrift/juristenzeitung-jz/aktuelles-heft/","https://www.mohrsiebeck.com/zeitschrift/juristenzeitung-jz/volumes/"],
}
def load(path,default):
    try: return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError: return default
def save(path,x):
    path.write_text(json.dumps(x,ensure_ascii=False,indent=2,sort_keys=True)+"\n",encoding="utf-8")
def norm_doi(s):
    s=unquote(str(s or "")).strip().lower()
    s=re.sub(r"^https?://(?:dx\.)?doi\.org/|^doi:\s*","",s)
    return s.rstrip(".,;)")
def dval(s):
    try: return dt.date.fromisoformat(str(s or "")[:10]).isoformat()
    except ValueError: return ""
def clean(s): return text_clean(BeautifulSoup(str(s or ""),"html.parser").get_text(" ",strip=True))
def error(e): return re.sub(r"(api_key|mailto)=[^&\s]+",r"\1=[redacted]",type(e).__name__+": "+str(e))[:200]
class Session(requests.Session):
    def get(self,url,**kwargs):
        host=urlsplit(url).hostname or ""
        # Bound public API traffic; never circumvent rate or access controls.
        interval=.28 if host=="api.crossref.org" else .32 if host=="api.openalex.org" else .10
        with LOCK:
            wait=max(0,LAST.get(host,0)+interval-time.monotonic())
            if wait: time.sleep(wait)
            LAST[host]=time.monotonic()
        kwargs.setdefault("timeout",12)
        return super().get(url,**kwargs)
def api_params(params):
    key=os.getenv("OPENALEX_API_KEY")
    if key: params["api_key"]=key
    return params
def lookup_oa(s,issns,old):
    if old: return old,"registry"
    for issn in issns:
        try:
            data=get(s,"https://api.openalex.org/sources",api_params({"filter":"issn:"+issn,"per_page":25}))
            matches=[x for x in data.get("results",[]) if issn in (x.get("issn") or []) or x.get("issn_l")==issn]
            if len(matches)==1:
                return matches[0]["id"].split("/")[-1],"exact_issn"
        except Exception:
            pass
    return None,"not_resolved"
def cr_recent_created(s,issn):
    out=[]; cursor="*"
    for _ in range(8):
        m=get(s,"https://api.crossref.org/journals/"+issn+"/works",{"filter":f"from-created-date:{RECENT.isoformat()},until-created-date:{NOW.isoformat()},type:journal-article","rows":100,"cursor":cursor}).get("message",{})
        entries=m.get("items",[]);out+=entries
        if len(entries)<100:return out,False
        n=m.get("next-cursor")
        if not n or n==cursor:return out,True
        cursor=n
    return out,True
def record_to_item(r,jid):
    x=crossref_to_item(r,jid)
    if x:return x
    title=clean(" ".join(r.get("title") or []));doi=norm_doi(r.get("DOI"))
    if not title or not DOI_RE.fullmatch(doi):return None
    return {"doi":doi,"title":title,"authors":[" ".join(filter(None,[a.get("given"),a.get("family")])) for a in r.get("author",[])],
      "date":(first_publication_crossref(r).isoformat() if first_publication_crossref(r) else ""),"abstract":clean(r.get("abstract","")),"journal_id":jid,"journal":(r.get("container-title") or [""])[0],
      "url":"https://doi.org/"+doi,"origin":"crossref","crossref_subtype":r.get("subtype") or ""}
def merge(target,work,src):
    d=norm_doi(work.get("doi"))
    if not DOI_RE.fullmatch(d):return
    x=target.setdefault(d,dict(work,doi=d,source_dates={},sources=[]))
    if src not in x["sources"]:x["sources"].append(src)
    if dval(work.get("date")):x["source_dates"][src]=dval(work["date"])
    for k in ("title","authors","abstract","journal","journal_id","crossref_subtype","url"):
        if not x.get(k) and work.get(k):x[k]=work[k]
    x["url"]="https://doi.org/"+d
def choose_date(x):
    for key in ("publisher_oai","publisher_article","crossref_online","crossref","crossref_created","datacite","openalex","doaj","publisher_feed","publisher_doi_lead","previous"):
        if x.get("source_dates",{}).get(key):
            x["date"]=x["source_dates"][key];x["date_source"]=key;return
    x["date"]="";x["date_source"]=""
def doi_from_href(href):
    m=DOI_RE.search(unquote(href or ""))
    return norm_doi(m.group(0)) if m else ""
def host_eq(a,b):
    return (urlsplit(a).hostname or "").removeprefix("www.")==(urlsplit(b).hostname or "").removeprefix("www.")
LAW_REVIEWS={"J111","J112","J113","J114","J115","J116","J117","J118","J122","J123","J162"}
LAW_PATTERNS={
    "J111":r"/(?:print|forum)/vol-\d+/[^/]+/?",
    "J115":r"/(?:print|online)/[^/]+/?",
    "J116":r"/20\d{2}/\d{2}/\d{2}/[^/]+/?",
    "J118":r"/dlj/vol\d+/iss\d+/\d+/?",
    "J162":r"/(?:print-archive|online-archive)/(?!volume/)[^/]+/?|/uclrev/vol\d+/iss\d+/\d+/?",
}
def candidate_link(jid,url,title):
    path=urlsplit(url).path.lower()
    if re.search(r"/(?:content/dam|download|pdf|galley|login|submit|search|about|archive|authors?)/|\.pdf$|guidelines|editorial-board|sample-issue",path):return False
    if re.search(r"^(?:submit|read more|view all|access contributor guidelines|view the editorial board|view a sample issue|recommendations aux auteurs|contacter|statuts|shfd accueil|editorial board|supreme court collections)\b",title,re.I):return False
    if jid in LAW_PATTERNS and re.fullmatch(LAW_PATTERNS[jid],path):
        if not re.search(r"/(?:category|tag|author|search|about|archive)/",path):return True
    return bool(re.search(r"/(?:article|articles|artikel|essay|essays|forum|note|notes|comment|comments|content|publication|publications)/[^/]+",path) or (jid=="J122" and re.search(r"/issues/volume-[^/]+/[^/]+",path)) or (jid=="J117" and re.fullmatch(r"/[a-z0-9-]{12,}/?",path)))
def feed_date(raw):
    d=dval(raw)
    if d:return d
    try:return parsedate_to_datetime(raw).date().isoformat()
    except (ValueError,TypeError):return ""
def law_review_no_doi(w,j):
    """Matched OpenAlex source, not proof of publisher date or identity; keep as a discovery lead."""
    wid=w.get("id") or ""; title=clean(w.get("title") or "")
    if not re.fullmatch(r"https://openalex\.org/W\d+",wid) or not title or not dval(w.get("publication_date")):return None
    loc=w.get("primary_location") or {};url=loc.get("landing_page_url") or ""
    if not (any(host_eq(url,r) for r in direct_routes(j)) and candidate_link(j["id"],url,title)):url=wid
    return {"title":title,"url":url,"openalex_id":wid,"date":dval(w.get("publication_date")),"date_source":"openalex_unverified","authors":[(a.get("author") or {}).get("display_name","") for a in w.get("authorships",[])],"origin":"openalex_no_doi","listing_url":wid}
def valid_direct_lead(jid,item):
    if item.get("doi") or candidate_link(jid,item.get("url",""),item.get("title","")):return True
    return jid in LAW_REVIEWS and item.get("origin")=="openalex_no_doi" and bool(item.get("title")) and bool(re.fullmatch(r"https://openalex\.org/W\d+",item.get("openalex_id","")))
def direct_routes(j):
    route_data=load(ROOT/"data"/"journal-fallback-routes.json",{})
    extra=next((x.get("urls",[]) for x in route_data.get("journals",[]) if x["id"]==j["id"]),[])
    return list(dict.fromkeys([j["site"]]+EXTRA.get(j["id"],[])+extra))
def official_probe(s,j):
    roots=direct_routes(j)
    pages=[];links={};dois=set();feeds=[];toc=[];failures=[]
    def visit(url,follow=True):
        try:
            r=s.get(url,timeout=12,headers={"Accept":"text/html,application/xhtml+xml,application/xml"})
            if r.status_code>=400:
                failures.append({"url":url,"status":r.status_code});return
            body=r.content[:1800000]
            challenge=body[:30000].decode("utf-8",errors="replace")
            if re.search(r"Access Denied: error code|Anubis version|Just a moment\.\.\.|verify you are human|captcha challenge",challenge,re.I):
                failures.append({"url":url,"status":"access_challenge"});return
            soup=BeautifulSoup(body,"html.parser");txt=soup.get_text(" ",strip=True);page={"url":r.url,"title":clean(soup.title.get_text()) if soup.title else "","year_markers":sorted(set(re.findall(r"\b202[56]\b",txt)))}
            articles=0
            for a in soup.find_all("a",href=True):
                h=urljoin(r.url,a["href"]);t=clean(a.get_text(" ",strip=True));path=urlsplit(h).path.lower()
                doi=doi_from_href(h)
                if doi:dois.add(doi)
                if not t or not host_eq(h,r.url):continue
                heading_link=bool(a.find(["h2","h3","h4"]) or a.find_parent(["h2","h3","h4"]))
                texas_slug=j["id"]=="J117" and heading_link and re.fullmatch(r"/[a-z0-9-]{12,}/?",path)
                if len(t)>=14 and candidate_link(j["id"],h,t) and (j["id"]!="J117" or texas_slug or "/article/" in path):
                    if len(links)<150:links.setdefault(h,{"url":h,"title":t,"listing_url":r.url})
                    articles+=1
                if follow and (re.search(r"latest (?:articles|issue)|current issue|firstview|advance articles|online first|recent articles|sommaire|dernier numéro|aktuelle(?:s|r)? (?:heft|ausgabe)|newest|publications|issues|volumes",t,re.I) or (j["id"]=="J122" and "/issues/volume-" in path) or (j["id"] in {"J177","J044","J127"} and "/issue/view/" in path) or (j["id"]=="J111" and re.fullmatch(r"/archives/vol-\d+-no-\d+/?",path)) or (j["id"] in {"J118","J162"} and re.fullmatch(r"/(?:dlj|uclrev)/vol\d+/iss\d+/?",path)) or (j["id"]=="J162" and "/print-archive/volume/volume-" in path)):
                    if len(t)<130 and h!=r.url:toc.append(h)
            for a in soup.find_all("link",href=True):
                if "rss" in (a.get("type") or "").lower() or "atom" in (a.get("type") or "").lower():
                    h=urljoin(r.url,a["href"])
                    if host_eq(h,r.url):feeds.append(h)
            for a in soup.find_all("meta"):
                if (a.get("name") or "").lower()=="citation_doi":
                    d=norm_doi(a.get("content"))
                    if DOI_RE.fullmatch(d):dois.add(d)
            page["article_links"]=articles;pages.append(page)
        except Exception as e:failures.append({"url":url,"error":error(e)})
    for url in roots[:(6 if j["id"] in LAW_REVIEWS else 3)]:visit(url)
    visited={p["url"] for p in pages}
    for u in list(dict.fromkeys(toc))[:2]:
        if u not in visited:visit(u,False)
    feed_items=[];feed_errors=[]
    for u in list(dict.fromkeys(feeds))[:1]:
        try:
            r=s.get(u,timeout=12);r.raise_for_status();root=ET.fromstring(r.content)
            nodes=root.findall(".//item")+root.findall(".//{http://www.w3.org/2005/Atom}entry")
            for n in nodes[:100]:
                def txt(*keys):
                    for key in keys:
                        x=n.find(key)
                        if x is not None and (x.text or x.get("href")):return x.text or x.get("href")
                    return ""
                l=txt("link","{http://www.w3.org/2005/Atom}link");g=txt("guid","{http://www.w3.org/2005/Atom}id")
                d=doi_from_href(l) or doi_from_href(g)
                if d:dois.add(d)
                t=clean(txt("title","{http://www.w3.org/2005/Atom}title"))
                raw_date=txt("pubDate","{http://www.w3.org/2005/Atom}published","{http://www.w3.org/2005/Atom}updated")
                datestr=feed_date(raw_date)
                if t and l and (d or candidate_link(j["id"],l,t)) and (not datestr or START.isoformat()<=datestr<=NOW.isoformat()):
                    feed_items.append({"title":t,"url":l,"doi":d,"feed_url":u,"raw_date":raw_date,"feed_date":datestr})
        except Exception as e:feed_errors.append(error(e))
    status="feed_items_found" if feed_items else "article_listing_found" if links or dois else "site_accessible_no_article_listing" if pages else "unavailable"
    if j["id"]=="J163":status="no_confirmed_current_public_toc"
    if j["id"]=="J085" and pages and not links and not feed_items:status="official_toc_requires_text_review"
    return {"status":status,"pages":pages,"doi_count":len(dois),"dois":sorted(dois),"article_link_count":len(links),"article_links":list(links.values()),"feed_items":feed_items,"failures":failures[:5],"feed_errors":feed_errors}
def publisher_ojs(s,j):
    root=next((u for u in EXTRA.get(j["id"],[])+[j["site"]] if "/index.php/" in u and j["id"] in {"J044","J109","J127","J177"}),None)
    if not root:return {"status":"not_applicable","items":[]}
    root=root.split("/index.php/",1)[0]+"/index.php/"+root.split("/index.php/",1)[1].split("/",1)[0]+"/oai"
    ns={"oai":"http://www.openarchives.org/OAI/2.0/","dc":"http://purl.org/dc/elements/1.1/"}
    out=[];token=None
    try:
        for page in range(8):
            params={"verb":"ListRecords","resumptionToken":token} if token else {"verb":"ListRecords","metadataPrefix":"oai_dc","from":START.isoformat()}
            response=s.get(root,params=params,timeout=15);response.raise_for_status()
            doc=ET.fromstring(response.content)
            errors=doc.findall("oai:error",ns)
            if errors:
                if errors[0].get("code")=="noRecordsMatch":return {"status":"complete_empty","url":root,"items":out}
                return {"status":"failed","url":root,"error":errors[0].get("code"),"items":out}
            for metadata in doc.findall(".//oai:metadata",ns):
                values=lambda k:[x.text.strip() for x in metadata.findall(".//dc:"+k,ns) if x.text and x.text.strip()]
                ids=values("identifier");urls=[u for u in ids if u.startswith("https://") and "/article/" in u]
                d=next((doi_from_href(u) for u in ids if doi_from_href(u)),"")
                titles=values("title");dates=[dval(v) for v in values("date") if dval(v)]
                if not titles or not (d or urls):continue
                # OAI response datestamp is modification time, not publication date.
                date=dates[0] if dates else ""
                if date and not START.isoformat()<=date<=NOW.isoformat():continue
                out.append({"doi":d,"title":titles[0],"authors":values("creator"),"date":date,"url":urls[0] if urls else "https://doi.org/"+d,"abstract":clean((values("description") or [""])[0]),"journal_id":j["id"],"journal":j["journal"],"origin":"publisher_oai","oai_url":root})
            next_token=doc.find(".//oai:resumptionToken",ns)
            token=(next_token.text or "").strip() if next_token is not None else ""
            if not token:return {"status":"complete","url":root,"items":out}
        return {"status":"truncated","url":root,"items":out}
    except Exception as e:return {"status":"failed","url":root,"error":error(e),"items":out}
# Official article pages established these exact journal-specific DOI patterns.
DATACITE_PREFIX={"J044":"10.24357/igjr.","J109":"10.18716/ojs/xphi/","J127":"10.71163/zjapanr."}
def additional_datacite(s,j):
    prefix=DATACITE_PREFIX.get(j["id"])
    if not prefix:return {"status":"not_applicable","items":[]}
    output=[];seen=set();total=None;latest=""
    try:
        for page in range(1,9):
            registrant,suffix=prefix.split("/",1)
            query="prefix:"+registrant+" AND suffix:"+suffix.replace("/",r"\/")+"*"
            r=get(s,"https://api.datacite.org/dois",{"query":query,"page[size]":100,"page[number]":page})
            records=r.get("data",[]);count=r.get("meta",{}).get("total")
            if not isinstance(records,list) or not isinstance(count,int):raise ValueError("DataCite missing count")
            if total is not None and total!=count:raise ValueError("DataCite total changed during pagination")
            total=count
            for row in records:
                b=row.get("attributes",{});d=norm_doi(b.get("doi"))
                if not d.startswith(prefix) or d in seen:raise ValueError("DataCite unexpected DOI or duplicate")
                seen.add(d)
                date=next((dval(z.get("date")) for z in b.get("dates",[]) if z.get("dateType") in {"Issued","Available"} and dval(z.get("date"))),"")
                if date:latest=max(latest,date)
                year=str(b.get("publicationYear") or "")
                if date and not START.isoformat()<=date<=NOW.isoformat():continue
                if not date and year not in {str(NOW.year),str(START.year)}:continue
                title=clean((b.get("titles") or [{}])[0].get("title"))
                if not title:continue
                abs_=next((z.get("description") for z in b.get("descriptions",[]) if z.get("descriptionType")=="Abstract"),"")
                output.append({"doi":d,"title":title,"authors":[x.get("name","") for x in b.get("creators",[])],"date":date,"abstract":clean(abs_),"journal_id":j["id"],"journal":j["journal"],"url":"https://doi.org/"+d,"origin":"datacite","publication_year":year})
            if len(seen)==total:return {"status":"complete","total":total,"latest_issued_day":latest,"items":output}
            if not records:raise ValueError("DataCite incomplete pagination")
        return {"status":"truncated","total":total,"latest_issued_day":latest,"items":output}
    except Exception as e:return {"status":"failed","error":error(e),"items":output}
def additional_doaj(s,j,issns):
    out={};checked={}
    for issn in issns:
        try:
            endpoint="https://doaj.org/api/search/articles/"+quote("issn:"+issn,safe=":")
            seen=set();total=None
            for p in range(1,21 if j["id"] in DATACITE_PREFIX else 6):
                b=get(s,endpoint,{"page":p,"pageSize":100})
                rs=b.get("results");n=b.get("total")
                if not isinstance(n,int) or not isinstance(rs,list) or (total is not None and n!=total):raise ValueError("DOAJ invalid or changed total")
                total=n
                for r in rs:
                    rid=r.get("id")
                    if not rid or rid in seen:raise ValueError("DOAJ repeated record")
                    seen.add(rid);a=r.get("bibjson",{})
                    d=norm_doi(next((x.get("id") for x in a.get("identifier",[]) if x.get("type","").lower()=="doi"),""))
                    date=dval(a.get("publication_date"));year=str(a.get("year") or "")
                    if date and not START.isoformat()<=date<=NOW.isoformat():continue
                    if not date and year not in {str(NOW.year),str(START.year)}:continue
                    if not DOI_RE.fullmatch(d) or not a.get("title"):continue
                    out[d]={"doi":d,"title":clean(a["title"]),"authors":[x.get("name","") for x in a.get("author",[])],"date":date,"abstract":clean(a.get("abstract","")),"journal_id":j["id"],"journal":j["journal"],"url":"https://doi.org/"+d,"origin":"doaj","publication_year":year}
                if len(seen)==total:break
                if not rs:raise ValueError("DOAJ incomplete pagination")
            checked[issn]={"status":"complete" if len(seen)==total else "truncated","records_seen":len(seen),"total":total}
        except Exception as e:checked[issn]={"status":"failed","error":error(e)}
    return {"status":"complete" if checked and all(x["status"]=="complete" for x in checked.values()) else "partial_or_failed","issns":checked,"items":list(out.values())}
def audit_one(j,reg,previous):
    s=Session();s.headers.update({"User-Agent":UA})
    jid=j["id"];r=reg.get(jid,{})
    issns=list(dict.fromkeys(x for x in [j.get("issn"),r.get("issn")]+(r.get("issns") or []) if x))
    target={};cr={};oa={};old=previous.get(jid,[]);no_doi_leads=[]
    direct=j.get("source_method")=="publisher" or bool(j.get("automatic_exclusion"))
    if not direct:
        for issn in issns:
            cr[issn]={}
            try:
                records,overflow=crossref_candidates(s,issn,START,NOW)
                ids=set()
                for w in records:
                    x=record_to_item(w,jid)
                    if not x:continue
                    ids.add(x["doi"]);merge(target,x,"crossref")
                    if date_parts(w.get("published-online")):merge(target,x,"crossref_online")
                cr[issn]["publication"]={"status":"truncated" if overflow else "complete","doi_count":len(ids)}
            except Exception as e:cr[issn]["publication"]={"status":"failed","error":error(e)}
            # Independently query recently created records, not using registration date as publication.
            try:
                records,overflow=cr_recent_created(s,issn)
                ids=set()
                for w in records:
                    x=record_to_item(w,jid)
                    if not x:continue
                    ids.add(x["doi"]);merge(target,x,"crossref_created")
                    if date_parts(w.get("published-online")):merge(target,x,"crossref_online")
                cr[issn]["created"]={"status":"truncated" if overflow else "complete","doi_count":len(ids)}
            except Exception as e:cr[issn]["created"]={"status":"failed","error":error(e)}
        source,how=lookup_oa(s,issns,r.get("openalex_id") or j.get("openalex_id"))
        oa={"source_id":source,"resolved_by":how}
        if source:
            try:
                rs,overflow=openalex_candidates(s,source,START,NOW);ids=set()
                for w in rs:
                    x=openalex_to_item(w,jid)
                    if x:ids.add(x["doi"]);merge(target,x,"openalex")
                    elif jid in LAW_REVIEWS and not w.get("doi"):
                        lead=law_review_no_doi(w,j)
                        if lead:no_doi_leads.append(lead)
                oa.update(status="truncated" if overflow else "complete",doi_count=len(ids),records_seen=len(rs),no_doi_record_count=sum(not w.get("doi") for w in rs),no_doi_lead_count=len(no_doi_leads))
            except Exception as e:oa.update(status="failed",error=error(e))
        else:oa["status"]="unresolved"
    publisher=official_probe(s,j)
    if jid in LAW_REVIEWS:
        route=next((r for r in load(ROOT/"data"/"journal-fallback-routes.json",{}).get("journals",[]) if r["id"]==jid),{})
        indexed=[x for x in route.get("verified_article_leads",[]) if candidate_link(jid,x.get("url",""),x.get("title",""))]
        publisher["indexed_official_article_lead_count"]=len(indexed)
        publisher["openalex_no_doi_lead_count"]=len(no_doi_leads)
        merged={url_key(x["url"]):x for x in publisher["article_links"]+no_doi_leads+indexed}
        publisher["article_links"]=list(merged.values())
    dc=additional_datacite(s,j)
    for item in dc['items']:merge(target,item,'datacite')
    doaj=additional_doaj(s,j,issns) if not target and not direct and issns else {'status':'not_needed','items':[]}
    for item in doaj['items']:merge(target,item,'doaj')
    publisher['datacite']={k:v for k,v in dc.items() if k!='items'}
    publisher['datacite']['candidate_count']=len(dc['items'])
    publisher['doaj']={k:v for k,v in doaj.items() if k!='items'}
    publisher['doaj']['candidate_count']=len(doaj['items'])
    oai=publisher_ojs(s,j)
    publisher["ojs_oai"]={k:v for k,v in oai.items() if k!="items"}
    publisher["ojs_oai"]["count"]=len(oai["items"])
    for item in oai["items"]:
        if item["doi"]:merge(target,item,"publisher_oai")
        else:publisher["feed_items"].append({**item,"feed_url":item["oai_url"],"raw_date":item["date"]})
    # Publisher DOI leads must be matched to this journal by an exact ISSN
    # before entering the recovery queue. Never infer dates from list position.
    publisher["matched_doi_leads"]=0
    publisher["doi_lead_errors"]=0
    leads=list(dict.fromkeys([f.get("doi") for f in publisher["feed_items"] if f.get("doi")]+publisher["dois"]))
    unmatched=[d for d in leads if d not in target and d not in {norm_doi(x.get("doi")) for x in old}]
    publisher["unmatched_doi_leads_to_review"]=len(unmatched)
    for doi in unmatched[:8]:
        try:
            record=get(s,"https://api.crossref.org/works/"+doi,{}).get("message",{})
            if not set(record.get("ISSN",[])) & set(issns):continue
            x=record_to_item(record,jid)
            if x and START.isoformat()<=x.get("date","")<=NOW.isoformat():
                merge(target,x,"publisher_doi_lead")
                if date_parts(record.get("published-online")):merge(target,x,"crossref_online")
                publisher["matched_doi_leads"]+=1
        except Exception:publisher["doi_lead_errors"]+=1
    # A differing metadata date can hide an article at the seven-day boundary.
    # Probe the most consequential mismatches first, preserving all unresolved.
    conflict_items=[x for x in target.values() if len(set(x["source_dates"].values()))>1]
    cutoff=(NOW-dt.timedelta(days=7)).isoformat()
    conflict_items.sort(key=lambda x: (not (min(x["source_dates"].values())<=cutoff<=max(x["source_dates"].values())), not any(RECENT.isoformat()<=v<=NOW.isoformat() for v in x["source_dates"].values()),x["doi"]))
    for x in conflict_items[:3]:
        x["publisher_date_check"]="unresolved"
        for url in publisher_urls(x["url"],x["doi"],x.get("date"))[:2]:
            try:
                resp=s.get(url,timeout=8)
                if resp.status_code!=200:continue
                evidence=extract_publisher(resp.text[:1300000],x["doi"])
                if evidence["doi_matched"] and evidence["online_date"]:
                    x["source_dates"]["publisher_article"]=evidence["online_date"]
                    x["sources"].append("publisher_article")
                    x["publisher_date_check"]="verified"
                    x["publisher_date_evidence_url"]=resp.url
                    if evidence["abstract"] and not x.get("abstract"):x["abstract"]=evidence["abstract"]
                    break
            except Exception:continue
    publisher["date_conflicts_verified"]=sum(x.get("publisher_date_check")=="verified" for x in conflict_items)
    publisher["date_conflicts_total"]=len(conflict_items)
    # J028 independently proved its publisher OAI route; do not downgrade on HTML challenge.
    if jid=="J028":
        fe=load(STATE/"latest-free-equal.json",{})
        if fe.get("sources",{}).get("publisher_oai",{}).get("status")=="complete":
            publisher["independent_oai_verified"]=True
    for x in target.values():choose_date(x)
    pubs={d for d,x in target.items() if any(k.startswith("crossref") for k in x["sources"]) or "publisher_doi_lead" in x["sources"]}
    oas={d for d,x in target.items() if "openalex" in x["sources"]}
    conflicts=[{"doi":d,"source_dates":x["source_dates"],"selected_date":x["date"],"selected_source":x["date_source"]} for d,x in target.items() if len(set(x["source_dates"].values()))>1]
    oldset={norm_doi(x["doi"]) for x in old}
    recent_new=[d for d,x in target.items() if d not in oldset and RECENT.isoformat()<=x["date"]<=NOW.isoformat()]
    pub_novel=[d for d in publisher["dois"] if d not in target and d not in oldset]
    observed=bool(target)
    source_success=any(a.get("publication",{}).get("status")=="complete" for a in cr.values()) or oa.get("status")=="complete" or oai["status"] in {"complete","complete_empty"}
    status=("metadata_candidates" if observed else "metadata_zero_needs_independent_confirmation" if source_success else "metadata_unavailable")
    if direct:status="publisher_only_"+("oai_complete" if oai["status"] in {"complete","complete_empty"} else publisher["status"])
    result={"id":jid,"journal":j["journal"],"status":status,"crossref":cr,"openalex":oa,"crossref_unique":len(pubs),"openalex_unique":len(oas),"union":len(target),"openalex_only":len(oas-pubs),"crossref_only":len(pubs-oas),"date_conflicts":len(conflicts),"date_conflict_samples":conflicts[:10],"new_same_45day_window":len(recent_new),"publisher":publisher,"publisher_unmatched_doi_count":len(pub_novel),"publisher_unmatched_dois":pub_novel[:100],"previous_count":len(old)}
    s.close();return result,list(target.values())
def previous_direct_pending():
    idx=load(STATE/"latest-publisher-direct.json",{})
    rows=idx.get("journals",[])
    if "shards" in idx:
        rows=[]
        for name in idx["shards"]:
            part=load(STATE/name,{})
            if part.get("run_id")!=idx.get("run_id"):raise ValueError("publisher shard/run mismatch")
            rows+=part.get("journals",[])
        if len(rows)!=idx.get("count"):raise ValueError("publisher recovery inventory incomplete")
    return {x["journal_id"]:x for x in rows}
def url_key(url):return (url or "").lower().replace("https://","").replace("http://","").removeprefix("www.").rstrip("/")
def retain_direct(direct,prior):
    delivered={url_key(x.get("url")) for x in load(STATE/"introduced-publisher-articles.json",{}).get("articles",[])}
    rows={x["journal_id"]:x for x in direct}
    for jid,old in prior.items():
        row=rows.setdefault(jid,dict(old,publisher_status="prior_listing_retained"))
        for key in ("article_links","feed_items"):
            merged={}
            for item in old.get(key,[])+row.get(key,[]):
                url=item.get("url","");title=item.get("title","");k=url_key(url)
                if not k or k in delivered or not valid_direct_lead(jid,item):continue
                merged[k]=item
            row[key]=list(merged.values())
    for jid,row in rows.items():
        for key in ("article_links","feed_items"):
            row[key]=[item for item in row.get(key,[]) if url_key(item.get("url")) not in delivered]
    return sorted(rows.values(),key=lambda r:r["journal_id"])
def previous_pending():
    index=load(STATE/"latest-journal-recovery.json",{})
    result={}
    for name in index.get("shards",[]):
        if not re.fullmatch(r"journal-recovery-\d{3}\.json",name):raise ValueError("invalid recovery shard")
        shard=load(STATE/name,{})
        if shard.get("run_id")!=index.get("run_id"):raise ValueError("recovery shard/run mismatch")
        for item in shard.get("items",[]):
            d=norm_doi(item.get("doi"))
            if not d or d in result:raise ValueError("invalid or duplicate recovery DOI")
            result[d]=item
    if len(result)!=index.get("count",0):raise ValueError("prior recovery inventory incomplete")
    return result
def valid_dispositions():
    ledger=load(STATE/"journal-review-dispositions.json",{}).get("dispositions",{})
    return {norm_doi(d) for d,v in ledger.items() if isinstance(v,dict) and v.get("decision")=="excluded" and all(v.get(k) for k in ("reason","evidence","reviewed_on"))}
def retain_pending(fresh,prior,previous,introduced,excluded):
    pending={}
    for item in list(prior.values())+list(previous)+list(fresh.values()):
        doi=norm_doi(item.get("doi"))
        if not doi or doi in introduced or doi in excluded:continue
        if doi not in pending:pending[doi]=dict(item,doi=doi)
        else:
            x=pending[doi]
            # New evidence may update dates; never overwrite good metadata with blanks.
            for k,v in item.items():
                if v and k not in ("sources","source_dates","abstract"):
                    x[k]=v
            if len(item.get("abstract") or "")>len(x.get("abstract") or ""):x["abstract"]=item["abstract"]
            x["sources"]=sorted({v for v in x.get("sources",[])+item.get("sources",[]) if v})
            x["source_dates"]={**x.get("source_dates",{}),**item.get("source_dates",{})}
            if x["source_dates"]:choose_date(x)
        pending[doi]["kind_guess"]=kind_guess(pending[doi].get("title",""),pending[doi].get("crossref_subtype",""))
        pending[doi]["abstract_review"]=abstract_review(pending[doi].get("abstract",""))
    return pending
def test_recovery():
    doi="10.1234/example"
    old={doi:{"doi":doi,"date":"2025-01-01","title":"Old pending","abstract":"Retained"}}
    new={doi:{"doi":doi,"date":"2025-01-01","title":"Old pending","abstract":""}}
    assert retain_pending(new,old,[],set(),set())[doi]["abstract"]=="Retained"
    assert doi in retain_pending({},old,[],set(),set())
    assert not retain_pending(new,old,[],{doi},set())
    assert not retain_pending(new,old,[],set(),{doi})
def test_law_review_routes():
    from pathlib import Path
    routes=load(ROOT/"data"/"journal-fallback-routes.json",{})
    checked=[(r["id"],x) for r in routes.get("journals",[]) for x in r.get("verified_article_leads",[])]
    assert len(checked)>=12 and sum(jid=="J111" for jid,_ in checked)==8
    assert all(candidate_link(jid,x["url"],x["title"]) for jid,x in checked)
    assert not candidate_link("J111","https://harvardlawreview.org/archives/vol-140-no-2/","Volume 140 Issue 2")
    assert not candidate_link("J118","https://scholarship.law.duke.edu/dlj/vol76/iss3/","Volume 76 Issue 3")
    mock={"id":"https://openalex.org/W123456789","title":"Example DOI-free article","publication_date":"2026-12-01","primary_location":{"landing_page_url":"https://harvardlawreview.org/print/vol-140/example/"}}
    lead=law_review_no_doi(mock,{"id":"J111","site":"https://harvardlawreview.org/"})
    assert lead and valid_direct_lead("J111",lead)
    mock["primary_location"]={}
    lead=law_review_no_doi(mock,{"id":"J111","site":"https://harvardlawreview.org/"})
    assert lead["url"]==mock["id"] and valid_direct_lead("J111",lead)
def main():
    test_recovery()
    test_law_review_routes()
    prior=previous_pending()
    direct_prior=previous_direct_pending()
    excluded=valid_dispositions()
    manifest=load(ROOT/"data"/"journals.json",{});registry=load(STATE/"registry.json",{})
    journals=manifest["journals"]+manifest.get("publisher_only_journals",[])
    assert len(journals)==178 and len({j["id"] for j in journals})==178
    old=load(STATE/"latest-candidates.json",{});by={}
    for x in old.get("items",[]):by.setdefault(x["journal_id"],[]).append(x)
    ledger={norm_doi(d) for d in load(STATE/"introduced-dois.json",{}).get("introduced_dois",{})}
    rows=[];unintroduced={};direct=[];all_items={}
    with cf.ThreadPoolExecutor(max_workers=12) as pool:
        futures={pool.submit(audit_one,j,registry,by):j for j in journals}
        for f in cf.as_completed(futures):
            j=futures[f]
            try:row,items=f.result()
            except Exception as e:row={"id":j["id"],"journal":j["journal"],"status":"audit_error","error":error(e),"publisher":{"status":"unavailable"}};items=[]
            rows.append(row)
            for x in items:
                d=x["doi"];all_items[d]=x
                if d not in ledger and (x.get("date","")=="" or START.isoformat()<=x["date"]<=NOW.isoformat()):
                    x["kind_guess"]=kind_guess(x["title"],x.get("crossref_subtype",""));x["abstract_review"]=abstract_review(x.get("abstract",""));unintroduced[d]=x
            if len(rows)%20==0:print(f"audited {len(rows)}/{len(journals)}",flush=True)
    rows.sort(key=lambda x:x["id"])
    for row in rows:
        p=row.get("publisher",{})
        if row["status"].startswith("publisher_only") or row.get("union",0)==0 or row["id"] in EXTRA or row["id"] in LAW_REVIEWS or row.get("publisher_unmatched_doi_count",0):
            direct.append({"journal_id":row["id"],"journal":row["journal"],"publisher_status":p.get("status"),"pages":p.get("pages",[]),"article_links":p.get("article_links",[]),"feed_items":p.get("feed_items",[])})
        # keep concise audit records; detailed listings are in separate queue.
        p.pop("article_links",None);p.pop("feed_items",None)
    direct=retain_direct(direct,direct_prior)
    old_dois={norm_doi(x["doi"]) for x in old.get("items",[])}
    recovery=list(retain_pending(unintroduced,prior,old.get("items",[]),ledger,excluded).values())
    recovery.sort(key=lambda x:(x.get("date",""),x["doi"]),reverse=True)
    # Store full original candidate metadata; do not mark it introduced.
    queue={"collected_on":NOW.isoformat(),"run_id":os.getenv("GITHUB_RUN_ID"),"window_start":START.isoformat(),"meaning":"Candidate recovery inventory, not formal introductions. Apply current DOI and publisher-only ledger, substantive selection, and content verification.","items":recovery}
    # Separate partitions of bounded size to avoid connector transport truncation.
    shard_size=40
    shards=[]
    for i in range(0,len(recovery),shard_size):
        name=f"journal-recovery-{i//shard_size+1:03d}.json";save(STATE/name,{"collected_on":NOW.isoformat(),"run_id":queue["run_id"],"items":recovery[i:i+shard_size]});shards.append(name)
    queue.pop("items");queue.update(count=len(recovery),shards=shards)
    save(STATE/"latest-journal-recovery.json",queue)
    direct_shards=[]
    for i in range(0,len(direct),8):
        name=f"journal-publisher-recovery-{i//8+1:03d}.json"
        save(STATE/name,{"collected_on":NOW.isoformat(),"run_id":queue["run_id"],"journals":direct[i:i+8]})
        direct_shards.append(name)
    save(STATE/"latest-publisher-direct.json",{"collected_on":NOW.isoformat(),"run_id":queue["run_id"],"count":len(direct),"shards":direct_shards,"meaning":"Official publisher listing leads, including DOI-less articles; verify dates, authors and previous introductions before selection."})
    summary={"manifest_count":len(journals),"audited_count":len(rows),"checked_on_jst":NOW.isoformat(),"run_id":os.getenv("GITHUB_RUN_ID"),"commit_sha":os.getenv("AUDIT_SOURCE_SHA") or os.getenv("GITHUB_SHA"),"status_counts":dict(Counter(x["status"] for x in rows)),"publisher_status_counts":dict(Counter(x["publisher"]["status"] for x in rows)),"openalex_status_counts":dict(Counter(x.get("openalex",{}).get("status","publisher_only") for x in rows)),"new_openalex_identifiers":sum(x.get("openalex",{}).get("resolved_by")=="exact_issn" and x.get("openalex",{}).get("source_id") is not None for x in rows),"date_conflict_count":sum(x.get("date_conflicts",0) for x in rows),"openalex_only_count":sum(x.get("openalex_only",0) for x in rows),"new_same_45day_window":sum(x.get("new_same_45day_window",0) for x in rows),"unintroduced_90day_count":len(unintroduced),"recovery_count":len(recovery),"publisher_only_count":len(manifest.get("publisher_only_journals",[])),"source_coverage_not_semantically_verified":True,"prior_pending_count":len(prior),"disposition_excluded_count":len(excluded),"retained_prior_pending_count":sum(x["doi"] in prior for x in recovery),"persistent_recovery_test":"passed"}
    save(STATE/"latest-journal-audit.json",{"summary":summary,"journals":rows})
    # Structural gate only; source failures are explicit and must be resolved or carried as coverage gaps.
    assert len(rows)==len(journals) and len({x["id"] for x in rows})==len(journals)
    assert len({x["doi"] for x in recovery})==len(recovery) and not any(x["doi"] in ledger or x["doi"] in excluded for x in recovery)
    assert set(prior)-ledger-excluded <= {x["doi"] for x in recovery}
    print(json.dumps(summary,ensure_ascii=False),flush=True)
if __name__=="__main__":main()
