# Dual-Layer Legal Graph RAG — Phase 4: Verification and evaluation

## Zero-leakage tests

`tests/test_rbac_zero_leakage.py` ingests documents through the real redaction pipeline and calls
all five AI endpoints over gRPC, with a model that repeats its whole prompt back, so anything that
reaches a prompt reaches the answer.

| Checked | Result |
|---|---|
| Another firm's or another matter's documents, on every endpoint | none returned |
| Real names and numbers from documents, in research and reasoning prompts | none sent |
| Naming someone else's matter as the anchor | no document of theirs returned; same sources as for an unknown matter |
| Placeholders planted in a pleading or typed into a question | **leaked a real name before this phase; fixed** |
| A member removed from a matter | loses its documents on the next request |

`tests/test_graph_integrity.py` runs the isolation invariants (`app/rag/integrity.cypher`) and
plants one breach of each to show it is caught. Run `python -m app.rag.integrity` nightly on the
server; it exits 1 on a violation.

`tests/test_edge_cases.py` and `tests/test_rag_integration.py` cover the OCR thresholds, the first
day a law applies and the day it is repealed, and matter dates.

## Fixed here

- **Placeholders.** Any placeholder in an answer was turned back into its value, whichever matter it
  came from. Only values recorded for the passages the user retrieved are restored now, and
  placeholder-like text in an uploaded document is defused before redaction.
- **Matter dates** (Phase 3) were shown as UTC days, and today's were left out.
- **Existence of a document.** The gateway answered 403 for a hidden document and 404 for a missing
  one. Both are 403 now.

## Known gaps (not fixed)

- **Drafting sends the matter's recorded details** (client name, description, advocate) to the model
  unredacted.
- **The question as typed** goes to the model unredacted.
- **Matter details are firm-wide**: every default role can view all matters, so a title or client
  name can be read, and drafted from, by someone not on the team. The team rule covers documents.
- The separate migration-owner database role (threat T13) is not done.

The first two are expected failures in the suite (`xfail`), so a fix will be noticed.
