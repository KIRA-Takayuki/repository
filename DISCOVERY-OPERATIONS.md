# Scholarly discovery operations

Use `state/latest-disciplinary-audit.json` first. Do not load the full candidate JSON into chat for debugging. The candidate JSON is retained for DOI-specific verification and filtered retrieval. GitHub Actions preserves both files before enforcing the all-source gate. A green run requires exact OpenAlex and Crossref query counts across all five categories and a fresh complete journal scan (OOIR was removed on 2026-12-09). Query counts are not proof of semantic relevance or global completeness.

Resume by inspecting the latest workflow run and its compact audit; inspect individual failed queries only. Never infer successful collection from a successful commit or stale candidate file. A failing source requires targeted repair and a new run. Do not mark DOIs as introduced during discovery. Check candidate provenance and publication metadata separately before delivery.

Current migration commits: 9252ad774583ff310b72f427375e78bf3ef1b6d2 and d78edded48e1e79a2388c469edef7148c436414e. Live validation of this migration must be established from Actions, not this document.

## Resume checkpoint — 2026-12-08 JST

Latest persisted audit blob: `68e048006fb60d49f8c6c33b32e5f865490e3037`. 37,623 candidates; OpenAlex and Crossref gates pass; OOIR five categories return HTTP 403; journal scan dated Dec 7 (170/176 checked, six failed). Overall gate fails. Next: inspect six journal failures from compact daily status, repair and rerun journal scan before discovery; diagnose OOIR using existing probe. Do not weaken gate or mark candidates introduced.

Context budget: never fetch `state/latest-disciplinary-candidates.json` through chat tools (currently 67,639,867 bytes); use GitHub Actions to generate bounded, paginated candidate projections. Read audit and workflow status first, cap each tool output to 2 KB unless a specific source excerpt is needed; persist checkpoint before switching chats.


## Resume checkpoint — 2026-12-10 JST

- Run [48519532125](https://github.com/KIRA-Takayuki/repository/actions/runs/48519532125) at `21bbaffaa5b369d627170a0572d625dee3ad1cb8` preserved 44,049 candidates and then failed the gate. Crossref passed; OpenAlex returned fewer distinct IDs than advertised in all five categories; journal metadata scan checked 170/176. These are two independent gate failures.
- OpenAlex patch `b7b648c62882e65d621bbbe4d0c3de2252e2c221`: stable work ID order, disjoint date partitions on mismatch/basic limit, bounded retries on a single day, and no partial pages from a failed partition treated as complete. No API key required for basic paging. Verification run [48522888282](https://github.com/KIRA-Takayuki/repository/actions/runs/48522888282). Six paging regression cases cover exact counts, duplicate rows, changing counts, persistent shortfall, cursor mode and split at the offset limit.
- Journal repairs: J127 source `S4306535602` verified by both ISSNs; J166 print ISSN `0022-6882` verified by publisher and live Crossref. J085, J129, J133 and J163 lack verifiable current DOI feeds and remain listed with official URLs under publisher_only_journals, outside the automatic target. Do not treat these journals as checked or infer that the official sites had no new articles. Historical records and registry entries stay intact.
- Acceptance: current-day pipeline run, five exact OpenAlex categories, exact Crossref counts, all active journals checked, all fail/truncation/unresolved counts zero, prior DOI ledger unchanged. Rerun discovery against a fresh journal scan after targeted repairs; never record success from a green structural validation alone.

The journal backup run now requires the current manifest count to match checked titles and all failure counters to be zero before skipping a rescan. Report automatic coverage explicitly as 172 titles, not 176.

## Verification follow-up — 2026-12-10 19:30 JST

- Discovery run `48522888282`: Crossref passed, four OpenAlex categories passed. Ethics/Philosophy shared subfield 1211; a single date in the Ethics scan changed counts between pages while the later Philosophy scan passed. Reuse only fully validated scans for identical subfields, split an unstable date into disjoint filters, keep the exact-count gate, and use OpenAlex's supported 100 results/page. Seven paging regression tests pass.
- Journal run `48523613600`: 172/172 checked, 0 failed/truncated/unresolved, quality tooling passed. Publishing failed due to a rebase conflict in the generated workflow-status file. Recovered the independently verified daily, report, and quality outputs from artifact `16394945560` (SHA-256 `4a1138b4e9b77e7167d125d4e48e3ae9fc8336fac7ee5e04e1d1dcf9cbc6ce7f`). Other output files remain in the artifact until the full rerun publishes them. Serialise actual journal scans and retry publication against the latest branch without changing the introduced DOI ledger.
- Revalidate end-to-end at the current master SHA; do not count publisher-only journals or unverified article candidates as complete.

## Verified — 2026-12-10 19:41 JST

- Commit `995b70ce7ef117b1990acff89ef1ceefaaa861d3`, GitHub runs [48525732899](https://github.com/KIRA-Takayuki/repository/actions/runs/48525732899) and [48525732962](https://github.com/KIRA-Takayuki/repository/actions/runs/48525732962), both completed successfully. The checked-in discovery audit matches the run summary timestamp `2026-12-10T10:39:59.941202+00:00` and reports `passed: true` for OpenAlex (5/5), Crossref and the journals. Ethics and Philosophy used the same validated OpenAlex subfield scan of 2,308 records; other raw scan counts were 1,441 (history/philosophy of science), 10,272 (law) and 8,979 (political science). These are source query counts, not introduced papers.
- The new journal run persisted `pipeline_success: true` and `checked: 172, failed: 0, truncated: 0, unresolved: 0`; its own latest scan superseded the recovered artifact. Seven OpenAlex regression tests ran in Actions. Four journals remain separately listed as publisher-only; no claim of automated coverage for them. The introduced DOI ledger was not part of the repair.
- Routine schedule remains active. On any future failure read the current compact audit before modifying code; never derive success solely from a green artifact/commit step.
