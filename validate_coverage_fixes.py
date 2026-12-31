"""Live targeted validation of repaired journal identities and recovery logic."""
import concurrent.futures as cf
import json,os,datetime as dt
from build_daily import daily_candidates,load_all_journal_recovery
from audit_journals import ROOT,STATE,NOW,load,save,audit_one,previous_pending,previous_direct_pending,retain_pending,retain_direct,valid_dispositions,norm_doi,test_recovery,candidate_link

def main():
    test_recovery()
    manifest=load(ROOT/"data"/"journals.json",{})
    reg=load(STATE/"registry.json",{})
    full=load(STATE/"latest-journal-audit.json",{})
    assert full["summary"]["audited_count"]==178
    pending=previous_pending()
    introduced={norm_doi(d) for d in load(STATE/"introduced-dois.json",{}).get("introduced_dois",{})}
    excluded=valid_dispositions()
    retained=retain_pending({},pending,[],introduced,excluded)
    assert set(retained)==set(pending)-introduced-excluded
    assert not candidate_link("J163","https://www.sweetandmaxwell.co.uk/content/dam/ue/en-gb/documents/journal-pdf/law-quarterly-review/law-quarterly-review-sample-issue.pdf","View a sample issue")
    assert candidate_link("J122","https://nyulawreview.org/issues/volume-101-number-5/from-power-to-rights-in-public-law/","From Power to Rights in Public Law")
    assert candidate_link("J117","https://texaslawreview.org/the-rise-of-global-fcpa-settlements/","The Rise of Global FCPA Settlements")
    recovery_index,items=load_all_journal_recovery()
    assert recovery_index['count']==len(pending)==len(items)
    actual_main=load(STATE/'latest-candidates.json',{})
    fe=load(STATE/'latest-free-equal.json',{})
    selected={norm_doi(x['doi']) for x in daily_candidates(actual_main,fe,NOW,introduced,items)}
    expected={norm_doi(x['doi']) for x in items if (NOW-dt.timedelta(days=7)).isoformat()<=x.get('date','')<=NOW.isoformat()}-introduced
    assert expected<=selected and not selected & introduced
    publisher_pending=retain_direct([],previous_direct_pending())
    delivered={i["url"].rstrip("/") for i in load(STATE/"introduced-publisher-articles.json",{}).get("articles",[])}
    assert not any(x.get("url","").rstrip("/") in delivered for j in publisher_pending for k in ("article_links","feed_items") for x in j.get(k,[]))
    targets={"J017","J040","J042","J044","J096","J109","J111","J112","J117","J122","J127","J163","J164","J165","J177"}
    journals=[j for j in manifest["journals"]+manifest.get("publisher_only_journals",[]) if j["id"] in targets]
    assert len(journals)==len(targets)
    assert reg["J096"]["issns"]==["2330-4014"]
    assert next(j for j in journals if j["id"]=="J017")["site"]=="https://currentlegalproblems.org/"
    results={}
    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        for row,items in pool.map(lambda j:audit_one(j,reg,{}),journals):
            p=row["publisher"]
            results[row["id"]]={"journal":row["journal"],"status":row["status"],"union":row["union"],"crossref_unique":row["crossref_unique"],"openalex_unique":row["openalex_unique"],"openalex":row["openalex"],"publisher_status":p["status"],"pages":p["pages"],"feed_items":len(p["feed_items"]),"article_links":p["article_link_count"],"ojs_oai":p.get("ojs_oai"),"datacite":p.get("datacite"),"doaj":p.get("doaj"),"failures":p["failures"]}
    checks={"full_audit_178":True,"durable_doi_queue":True,"durable_publisher_queue":True,"navigation_not_articles":True,"normal_daily_integration":True,"recovery_recent_candidates_in_daily":len(expected),
        "ergo_actual_candidates":results["J096"]["union"]>0,
        "igjr_alternative_candidate_discovery":results["J044"]["union"]>0 or (results["J044"]["ojs_oai"] or {}).get("status") in {"complete","complete_empty"},
        "ucl_new_publisher_page":any("currentlegalproblems.org" in p["url"] or "uclpress.co.uk" in p["url"] for p in results["J017"]["pages"]),
        "yale_article_leads":results["J112"]["article_links"]>0,
        "nyu_publisher_leads":results["J122"]["article_links"]+results["J122"]["feed_items"]>0,
        "cjpp_publisher_leads":results["J177"]["article_links"]+results["J177"]["feed_items"]>0 or (results["J177"]["ojs_oai"] or {}).get("count",0)>0,
        "lqr_not_falsely_complete":results["J163"]["publisher_status"]=="no_confirmed_current_public_toc"}
    report={"run_id":os.getenv("GITHUB_RUN_ID"),"commit_sha":os.getenv("GITHUB_SHA"),"checked_on":NOW.isoformat(),"source_full_audit":full["summary"]["run_id"],"prior_pending":len(pending),"retained_pending":len(retained),"checks":checks,"journals":results}
    save(STATE/"targeted-journal-fixes.json",report)
    print(json.dumps({"checks":checks,"journal_count":len(results),"prior_pending":len(pending),"retained":len(retained)},ensure_ascii=False))
    assert all(v for k,v in checks.items() if k!="recovery_recent_candidates_in_daily"), "One or more actual regression gates need repair"
if __name__=="__main__":main()
