# Scholarly discovery operations

Use `state/latest-disciplinary-audit.json` first. Do not load the full candidate JSON into chat for debugging. The candidate JSON is retained for DOI-specific verification and filtered retrieval. GitHub Actions preserves both files before enforcing the all-source gate. A green run requires exact OpenAlex and Crossref query counts, successful OOIR responses in all five categories, and a fresh complete journal scan. Query counts are not proof of semantic relevance or global completeness.

Resume by inspecting the latest workflow run and its compact audit; inspect individual failed queries only. Never infer successful collection from a successful commit or stale candidate file. A failing source requires targeted repair and a new run. Do not mark DOIs as introduced during discovery. Check candidate provenance and publication metadata separately before delivery.

Current migration commits: 9252ad774583ff310b72f427375e78bf3ef1b6d2 and d78edded48e1e79a2388c469edef7148c436414e. Live validation of this migration must be established from Actions, not this document.

## Resume checkpoint — 2026-12-08 JST

Latest persisted audit blob: `68e048006fb60d49f8c6c33b32e5f865490e3037`. 37,623 candidates; OpenAlex and Crossref gates pass; OOIR five categories return HTTP 403; journal scan dated Dec 7 (170/176 checked, six failed). Overall gate fails. Next: inspect six journal failures from compact daily status, repair and rerun journal scan before discovery; diagnose OOIR using existing probe. Do not weaken gate or mark candidates introduced.

Context budget: never fetch `state/latest-disciplinary-candidates.json` through chat tools (currently 67,639,867 bytes); use GitHub Actions to generate bounded, paginated candidate projections. Read audit and workflow status first, cap each tool output to 2 KB unless a specific source excerpt is needed; persist checkpoint before switching chats.
