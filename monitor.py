"""Incremental journal metadata monitor; fail closed on uncertain journal identity."""
from __future__ import annotations
import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time
import unicodedata
from collections import Counter

# Seven prioritized publishers; journal counts are derived from the manifest.
MAJOR_PUBLISHERS = frozenset({'Springer Nature', 'Cambridge University Press', 'Wiley',
                              'Oxford University Press', 'SAGE', 'Taylor & Francis',
                              'University of Chicago Press'})
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
DATA = ROOT / 'data' / 'journals.json'
REGISTRY = ROOT / 'state' / 'registry.json'
STATE = ROOT / 'state' / 'state.json'
SEEN = ROOT / 'state' / 'first-seen.json'
REPORT = ROOT / 'state' / 'latest-report.json'
DIGEST = ROOT / 'state' / 'latest-digest.txt'
UA = 'JournalMonitor/1.0 (scholarly metadata; contact: ' + os.getenv('CROSSREF_MAILTO', 'journal-monitor@example.org') + ')'


def norm(value: str) -> str:
    t = unicodedata.normalize('NFKD', value or '').casefold()
    t = ''.join(c for c in t if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]+', '', t)


def json_read(path: Path, default: Any):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding='utf-8'))


def json_write(path: Path, val: Any):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(val, ensure_ascii=False, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def get(session: requests.Session, url: str, params: dict | None = None) -> dict:
    for n in range(4):
        try:
            response = session.get(url, params=params, timeout=25)
            if response.status_code == 429 or response.status_code >= 500:
                raise requests.HTTPError(f'HTTP {response.status_code}: {url}')
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            status = getattr(getattr(exc, 'response', None), 'status_code', None)
            if n == 3 or (status is not None and 400 <= status < 500 and status != 429):
                raise
            time.sleep(2 ** n)
    raise RuntimeError('unreachable')


def journal_identifiers(session: requests.Session, journal: dict, old: dict | None) -> dict:
    """Identify using exact journal names; ambiguous matches are never accepted."""
    # Publisher-verified ISSN in the manifest overrides unreliable title matching.
    if journal.get('issn'):
        fixed = journal['issn']
        if old and old.get('issn') == fixed and old.get('status') == 'identified':
            return old
        return {'name': journal['journal'], 'issn': fixed, 'issns': [fixed],
                'openalex_id': (old or {}).get('openalex_id'), 'status': 'identified',
                'notes': ['Publisher-verified ISSN in data/journals.json']}
    if old and (old.get('issn') or old.get('openalex_id')):
        return old
    name = journal['journal']
    entry = {'name': name, 'issn': None, 'issns': [], 'openalex_id': None, 'status': 'unresolved', 'notes': []}
    # Some publisher URLs expose an eight-digit ISSN; validate its official label later.
    try:
        results = get(session, 'https://api.crossref.org/journals', {'query': name, 'rows': 15}).get('message', {}).get('items', [])
        matches = [a for a in results if norm(a.get('title', '')) == norm(name)]
        if len(matches) == 1:
            entry['issns'] = matches[0].get('ISSN', [])
            entry['issn'] = entry['issns'][0] if entry['issns'] else None
        elif len(matches) > 1:
            # This can happen when multiple ISSNs are listed under multiple metadata records.
            identifiers = {tuple(sorted(m.get('ISSN', []))) for m in matches}
            if len(identifiers) == 1:
                entry['issns'] = list(next(iter(identifiers)))
                entry['issn'] = entry['issns'][0] if entry['issns'] else None
            else:
                entry['notes'].append('Crossref: ambiguous exact title')
        else:
            entry['notes'].append('Crossref: no exact title match')
    except Exception as exc:
        entry['notes'].append('Crossref lookup error: ' + str(exc)[:160])
    try:
        params={'search': name, 'per_page': 15}
        if os.getenv('OPENALEX_API_KEY'): params['api_key']=os.getenv('OPENALEX_API_KEY')
        results = get(session, 'https://api.openalex.org/sources', params).get('results', [])
        matches = [a for a in results if norm(a.get('display_name', '')) == norm(name)]
        # If ISSN is already trusted, prefer that source over identical-titled unrelated publications.
        if entry['issns']:
            matches = [a for a in matches if set(a.get('issn') or []) & set(entry['issns'])] or matches
        if len(matches) == 1:
            entry['openalex_id'] = matches[0]['id'].split('/')[-1]
            if not entry['issn']:
                entry['issns'] = matches[0].get('issn') or []
                entry['issn'] = matches[0].get('issn_l') or (entry['issns'][0] if entry['issns'] else None)
        elif len(matches) > 1:
            entry['notes'].append('OpenAlex: ambiguous exact title')
        else:
            entry['notes'].append('OpenAlex: no exact title match')
    except Exception as exc:
        entry['notes'].append('OpenAlex lookup error: ' + str(exc)[:160])
    if entry['issn'] or entry['openalex_id']:
        entry['status'] = 'identified'
    return entry


def date_parts(obj: dict | None):
    if not obj or not obj.get('date-parts'):
        return None
    p = obj['date-parts'][0]
    if len(p) < 3:
        return None  # not safe to invent publication day
    try:
        return dt.date(*p[:3])
    except (TypeError, ValueError):
        return None


def first_publication_crossref(work: dict) -> dt.date | None:
    # Online First takes precedence over later print/issue publication.
    if work.get('published-online'):
        return date_parts(work['published-online'])
    # Some publishers provide only "published" or "issued"; never use creation/deposit date.
    if work.get('published-print'):
        return date_parts(work['published-print'])
    return date_parts(work.get('published')) or date_parts(work.get('issued'))


def crossref_candidates(session: requests.Session, issn: str, start: dt.date, end: dt.date):
    cursor = '*'
    out = []
    for _ in range(8):  # bounded; overflow is explicitly reported, not silently ignored
        msg = get(session, f'https://api.crossref.org/journals/{issn}/works', {
            'filter': f'from-pub-date:{start.isoformat()},until-pub-date:{end.isoformat()},type:journal-article',
            'rows': 100, 'cursor': cursor,
        }).get('message', {})
        items = msg.get('items', [])
        out.extend(items)
        if len(items) < 100:
            return out, False
        nxt = msg.get('next-cursor')
        if not nxt or nxt == cursor:
            return out, True
        cursor = nxt
    return out, True


def openalex_candidates(session: requests.Session, source_id: str, start: dt.date, end: dt.date):
    works, ids = [], set()
    expected = None
    for page in range(1, 9):
        params = {
            'filter': f'primary_location.source.id:{source_id},from_publication_date:{start.isoformat()},to_publication_date:{end.isoformat()}',
            'sort': 'openalex:asc', 'per_page': 200, 'page': page,
        }
        if os.getenv('OPENALEX_API_KEY'):
            params['api_key'] = os.getenv('OPENALEX_API_KEY')
        js = get(session, 'https://api.openalex.org/works', params)
        count = (js.get('meta') or {}).get('count')
        chunk = js.get('results')
        if type(count) is not int or count < 0 or not isinstance(chunk, list):
            raise ValueError('OpenAlex missing accurate count/results')
        if expected is None:
            expected = count
        elif count != expected:
            raise ValueError('OpenAlex count changed during paging')
        for w in chunk:
            wid = w.get('id')
            if not wid or wid in ids:
                raise ValueError('OpenAlex missing or repeated work ID')
            ids.add(wid)
        works.extend(chunk)
        if len(ids) == expected:
            return works, False
        if len(ids) > expected or len(chunk) != 200:
            raise ValueError(f'OpenAlex incomplete: {len(ids)} unique works versus {expected}')
    return works, True


def crossref_to_item(record: dict, jid: str) -> dict | None:
    title = html.unescape(re.sub('<[^>]+>', '', ' '.join(record.get('title') or []))).strip()
    doi = (record.get('DOI') or '').lower().strip()
    when = first_publication_crossref(record)
    if not title or not doi or not when:
        return None
    # Keep book reviews; separate them from research in the daily digest.
    if re.search(r'^(erratum|correction|corrigendum|retraction|editorial)\b',title,re.I):
        return None
    authors = []
    for a in record.get('author', []):
        authors.append(' '.join(filter(None, [a.get('given'), a.get('family')])) or a.get('name') or '')
    abstract = BeautifulSoup(record.get('abstract', ''), 'html.parser').get_text(' ', strip=True)
    return {'doi':doi,'title':title,'authors':list(filter(None,authors)), 'date':when.isoformat(), 'journal_id':jid,
            'url':'https://doi.org/'+doi,'abstract':abstract,'origin':'crossref','journal':(record.get('container-title') or [''])[0], 'crossref_subtype':record.get('subtype') or '', 'date_source':'crossref_online' if date_parts(record.get('published-online')) else 'crossref'}


def recover_openalex_abstract(inverted):
    if not inverted:
        return ''
    words=[]
    for word, locs in inverted.items():
        for i in locs:
            words.append((i,word))
    return ' '.join(w for _,w in sorted(words))


def openalex_to_item(record: dict, jid: str) -> dict | None:
    doi=(record.get('doi') or '').removeprefix('https://doi.org/').lower()
    title=record.get('title') or ''
    when=record.get('publication_date') or ''
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',when) or not doi or not title:
        return None
    authors=[a.get('author',{}).get('display_name','') for a in record.get('authorships',[])]
    return {'doi':doi,'title':title,'authors':[a for a in authors if a],'date':when,
            'journal_id':jid,'url':'https://doi.org/'+doi,
            'abstract':recover_openalex_abstract(record.get('abstract_inverted_index')),
            'origin':'openalex','journal':((record.get('primary_location') or {}).get('source') or {}).get('display_name',''), 'date_source':'openalex'}


def merge_candidate(target, item):
    """Combine records without losing a better abstract or letting OA overwrite
    Crossref's explicit online date. Every source date remains inspectable."""
    doi=item["doi"]
    src=item.get("date_source") or item.get("origin") or "unknown"
    if doi not in target:
        target[doi]=dict(item, source_dates={src:item.get("date")}, sources=[item.get("origin")])
        return
    existing=target[doi]
    existing.setdefault("source_dates", {})[src]=item.get("date")
    if item.get("origin") not in existing.setdefault("sources",[]):
        existing["sources"].append(item.get("origin"))
    for key in ("title","authors","abstract","journal","crossref_subtype"):
        if not existing.get(key) and item.get(key):existing[key]=item[key]
    priority={"crossref_online":3,"crossref":2,"openalex":1}
    if priority.get(src,0)>priority.get(existing.get("date_source") or existing.get("origin"),0):
        for key in ("date","date_source","origin","journal_id"):
            if item.get(key):existing[key]=item[key]


def is_in_range(item: dict, start: dt.date, end: dt.date):
    try: return start <= dt.date.fromisoformat(item['date']) <= end
    except (TypeError, ValueError): return False


def short_bib(item: dict, journal: dict) -> str:
    names=item['authors']
    if not names:
        who='著者未収録'
    else:
        def fmt(n):
            parts=n.split()
            return (parts[-1]+', '+ ''.join(p[0]+'.' for p in parts[:-1])) if len(parts)>1 else n
        who=fmt(names[0]) + (' et al.' if len(names)>2 else (' & '+fmt(names[1]) if len(names)==2 else ''))
    abbrev=journal.get('abbrev') or journal['journal']
    return f'{who} ({item["date"][:4]}). {item["title"]}. {abbrev}.'


def digest_text(entries: list[dict], journals: dict, report: dict):
    today=dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date().isoformat()
    lines=[f'学術誌・論文メタデータ候補｜{today}',f'要確認の候補：{len(entries)}本','',
           '※翻訳・要約・出版社による初回公開日の照合は、ChatGPT内で別途実施する。',
           '※このファイルはメール本文ではなく調査候補一覧である。','']
    for n,item in enumerate(entries,1):
        j=journals[item['journal_id']]
        lines += [f'{n}. {item["title"]}',short_bib(item,j),item['url'],
                  'Abstract (original): '+(item.get('abstract') or 'Not available'), '']
    counts=report['counts']
    major=report.get('major_publishers',{})
    lines += ['【調査状況】',
              f'主要7出版社{major.get("total",0)}誌：API照会成功 {major.get("checked",0)}誌／未解決・取得失敗等 {major.get("total",0)-major.get("checked",0)}誌。',
              f'全{report.get("journal_total",0)}誌：API照会成功 {counts.get("checked",0)}誌／識別子未解決 {counts.get("unresolved",0)}誌／取得失敗 {counts.get("failed",0)}誌／件数上限 {counts.get("truncated",0)}誌。',
              'これはCrossref/OpenAlex等の機械照会状況であり、出版社新着ページの直接確認ではない。',
              '初回オンライン公開日と研究論文かどうかを検証した後にのみ新着として紹介する。']
    return '\n'.join(lines)+'\n'


def run(argv=None):
    parser=argparse.ArgumentParser()
    parser.add_argument('--dry-run',action='store_true')
    parser.add_argument('--initialize-ids',action='store_true')
    parser.add_argument('--days',type=int,default=45)
    parser.add_argument('--limit-journals',type=int,default=0)
    opt=parser.parse_args(argv)
    source=json_read(DATA,{})
    assert isinstance(source.get('journals'),list) and source.get('total')==len(source['journals']), 'journal manifest count mismatch'
    seen_ids=[j['id'] for j in source['journals']]
    assert len(set(seen_ids))==len(seen_ids), 'duplicate journal IDs'
    jmap={j['id']:j for j in source['journals']}
    reg=json_read(REGISTRY,{})
    # Independent all-journal audit resolves missing OpenAlex identifiers by exact ISSN.
    audited=json_read(ROOT/'state'/'latest-journal-audit.json',{})
    audit_ids={x['id']:dict(x.get('openalex',{}),audit_issns=list(x.get('crossref',{}))) for x in audited.get('journals',[])}
    state=json_read(STATE,{'sent_dois':{},'first_run':True})
    seen=json_read(SEEN,{})
    # Bootstrap the DOI ledger from the previous full scan.  This is NOT a
    # record of papers actually verified or delivered in ChatGPT.
    previous=json_read(ROOT/'state'/'latest-candidates.json',{})
    for item in previous.get('items',[]):
        if item.get('doi'):
            seen.setdefault(item['doi'].lower(), previous.get('collected_on','historical'))
    session=requests.Session(); session.headers.update({'User-Agent':UA, 'Accept':'application/json'})

    now=dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
    # Initial run is strictly bounded; later runs look back to catch late metadata updates.
    start=now - dt.timedelta(days=7 if state.get('first_run',True) else max(1,opt.days))
    status={};candidates={};errors=[]
    # Stable partition: query all major-publisher titles before the other titles.
    def is_priority(j):
        return j['platform'] in MAJOR_PUBLISHERS
    ordered_journals = sorted(source['journals'], key=lambda j: 0 if is_priority(j) else 1)
    priority_count = sum(is_priority(j) for j in ordered_journals)
    journals=ordered_journals[:opt.limit_journals] if opt.limit_journals else ordered_journals
    for index,j in enumerate(journals,1):
        jid=j['id']
        ent=journal_identifiers(session,j,reg.get(jid))
        audited_oa=audit_ids.get(jid,{})
        if not ent.get('openalex_id') and audited_oa.get('resolved_by')=='exact_issn' and audited_oa.get('source_id') and set(audited_oa.get('audit_issns',[])) & set(ent.get('issns') or [ent.get('issn')]):
            ent['openalex_id']=audited_oa['source_id']
        reg[jid]=ent
        if opt.initialize_ids:
            status[jid]={'status':ent['status'],'count':0}
            continue
        if ent['status']!='identified':
            status[jid]={'status':'unresolved','detail':'; '.join(ent['notes'][:3])};continue
        found=[]; success=False; crossref_success=False; openalex_success=False; truncated=False; failures=[]
        if ent.get('issn'):
            # An online ISSN and a print ISSN may be separately registered.
            # Try alternative identifiers if the primary one returns zero records.
            identifiers = list(dict.fromkeys([ent['issn']] + (ent.get('issns') or [])))
            for issn in identifiers:
                try:
                    rs,overflow=crossref_candidates(session,issn,start,now)
                    found += [x for r in rs if (x:=crossref_to_item(r,jid)) and is_in_range(x,start,now)]
                    success=True;crossref_success=True;truncated |= overflow
                except Exception as exc:failures.append('Crossref '+str(exc)[:110])
        # Use OpenAlex without a key ONLY when Crossref failed.  A limited
        # fallback avoids hitting anonymous rate limits for all 145 titles.
        # An optional OpenAlex key continues to enable full dual-source checks.
        need_fallback = not success or not found
        if ent.get('openalex_id') and (os.getenv('OPENALEX_API_KEY') or need_fallback):
            try:
                rs,overflow=openalex_candidates(session,ent['openalex_id'],start,now)
                found += [x for r in rs if (x:=openalex_to_item(r,jid)) and is_in_range(x,start,now)]
                success=True;openalex_success=True;truncated |= overflow
            except Exception as exc:failures.append('OpenAlex '+re.sub(r"(api_key|mailto)=[^& ]+",r"\1=[redacted]",str(exc))[:110])
        unique_found=len({it['doi'] for it in found if it.get('doi')})
        # A successful empty fallback does NOT establish journal coverage after Crossref failed.
        coverage=('nonempty_multiple_sources' if unique_found and crossref_success and openalex_success
                  else 'nonempty_one_source' if unique_found
                  else 'empty_both_sources_need_official_check' if crossref_success and openalex_success
                  else 'empty_one_source_need_official_check' if crossref_success or openalex_success
                  else 'no_source_completed')
        state_status=('truncated' if truncated else 'unresolved' if not unique_found and not crossref_success and openalex_success
                      else 'checked' if success else 'failed')
        status[jid]={'status':state_status,'coverage_status':coverage,'crossref_completed':crossref_success,
                      'openalex_completed':openalex_success,'candidate_count':unique_found,'errors':failures}
        for it in found:
            if not it['doi']:continue
            merge_candidate(candidates,it)
        if index % 20==0:
            print(f'checked {index}/{len(journals)} journals',flush=True)
    json_write(REGISTRY,reg)
    counts=Counter(x['status'] for x in status.values())
    report={'journal_total':len(source['journals']), 'checked_at_utc':dt.datetime.now(dt.timezone.utc).isoformat(), 'window_start':start.isoformat(),
            'window_end':now.isoformat(),'counts':{**{k:0 for k in ('checked','unresolved','failed','truncated')},**dict(counts)},'journal_status':status,
            'possible_new_count':len(candidates),'mail_sent':False,'dry_run':opt.dry_run}
    # Persist diagnostic report even if later mail sending fails.
    json_write(REPORT,report)
    if opt.initialize_ids:
        return 0
    # Keep the entire lookback cache, not an imaginary list of verified sent
    # publications.  sent_dois was never updated and is intentionally unused.
    new=list(candidates.values())
    new.sort(key=lambda a:(a['date'],a['doi']))
    first_observed_this_run=[]
    for item in new:
        doi=item['doi'].lower()
        if doi not in seen:
            first_observed_this_run.append(doi)
            seen[doi]=now.isoformat()
        item['first_seen_jst']=seen[doi]
    json_write(SEEN,seen)
    major_ids={j['id'] for j in source['journals'] if is_priority(j)}
    major_status={jid:v for jid,v in status.items() if jid in major_ids}
    report['major_publishers']={
        'total':len(major_ids),
        'checked':sum(1 for v in major_status.values() if v['status']=='checked'),
        'unresolved':sum(1 for v in major_status.values() if v['status']=='unresolved'),
        'failed':sum(1 for v in major_status.values() if v['status']=='failed'),
        'truncated':sum(1 for v in major_status.values() if v['status']=='truncated')}
    report['major_unchecked']=[{'journal':jmap[jid]['journal'], 'status':v['status'],
                               'detail':v.get('detail') or '; '.join(v.get('errors',[]))}
                              for jid,v in major_status.items() if v['status'] != 'checked']
    report['source_coverage_counts']=dict(Counter(x.get('coverage_status','not_applicable') for x in status.values()))
    report['candidate_count']=len(new)
    report['candidate_count_scope']='Lookback cache, NOT verified new research papers'
    report['first_observed_doi_count']=len(first_observed_this_run)
    report['mode']='metadata_only_no_OpenAI_API_no_Gmail'
    report['publisher_pages_verified']=False
    report['mail_sent']=False
    # Preserve every candidate and full original abstracts for subsequent
    # publisher verification, deduplication, and Japanese summaries in ChatGPT.
    json_write(ROOT/'state'/'latest-candidates.json',
               {'collected_on':now.isoformat(),'window_start':start.isoformat(),
                'window_end':now.isoformat(),'needs_publisher_verification':True,
                'items':new})
    DIGEST.write_text(digest_text(new,jmap,report),encoding='utf-8')
    state['first_run']=False
    state['last_metadata_scan']=now.isoformat()
    json_write(STATE,state)
    json_write(REPORT,report)
    print(json.dumps({'counts':dict(counts),'major':report['major_publishers'],
                      'candidates':len(new),'mail_sent':False},ensure_ascii=False),flush=True)
    return 0

if __name__ == '__main__':
    sys.exit(run())