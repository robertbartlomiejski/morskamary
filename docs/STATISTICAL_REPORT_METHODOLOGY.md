# Statistical Report Methodology (PR-190 Layer 4-5)

Reference documentation for the live cumulative Blue Economy competence
demand analysis pipeline (Layers 4 and 5). This file explains every
formula, index, hypothesis, and classification rule used by
`src/scientific_sources/derived_competence_analysis.py` and the CLI
scripts under `scripts/`. PR-190 Stage A-C wires a full pipeline scaffold;
it must not be described as a completed professor-level scientific-statistical
validation until the follow-up work replaces the heuristic coverage model with
evidence-based credential coverage and richer inferential tests.

Measurement-governance rule: no classifier or statistical stage may convert a
no-match or weak-match state into substantive OCEANIC evidence by default.
Uncertain classification must remain explicit and reviewable.

## 1. Layers at a glance

| Layer | Purpose                                                | Primary output                                        |
|-------|--------------------------------------------------------|-------------------------------------------------------|
| 0     | Query protocol registry                                | `config/live_query_protocol.yml`                      |
| 1     | Raw provider acquisition                               | `outputs/live_runs/<run_id>/raw/`                     |
| 2     | Deduplicated cumulative evidence records               | `evidence_records.{csv,jsonl}`                        |
| 3     | Versioned fragments, semantic signals, candidates and validation chain | `evidence_fragments.{csv,jsonl}`, `semantic_signals.{csv,jsonl}`, `competence_candidates.{csv,jsonl}`, `canonical_competences.{csv,jsonl}`, `sector_competence_assignments.{csv,jsonl}`, `validation_decisions.{csv,jsonl}` |
| 4     | Legacy category-aggregate compatibility view, accepted canonical-lineage view, and statistical indices | `derived_competence_demands.{csv,jsonl}` + statistics |
| 5     | Sector gap model + EQF 4-7 credential translation      | `sector_axis_gap_model.csv` + credentials + outcomes  |

## 2. Mandated demand-strength formula

```
demand_strength_score =
    0.30 * normalized_unique_doi_count
  + 0.20 * provider_diversity_score
  + 0.20 * temporal_recency_score
  + 0.15 * query_diversity_score
  + 0.15 * semantic_confidence_mean
```

Weights are fixed and sum to 1.00 by construction (see the test
`test_demand_strength_weights_sum_to_one`). The formula is embedded
verbatim in `build_layer4()` as an inline comment so downstream reviewers
can audit it without re-reading this file.

Component definitions:

* `normalized_unique_doi_count = min(1.0, unique_doi_count / 10.0)` — a
  reference of 10 unique DOIs is the saturation point.
* `provider_diversity_score` — number of distinct providers observed for
  the label divided by the maximum providers observed in the run in the legacy
  compatibility view. In the accepted canonical view, the numerator counts
  providers on reviewed fragments supporting the demand's context. The
  denominator counts distinct providers on all fragments reviewed in the
  decisions that support that demand.
* `temporal_recency_score` — recency function derived from
  `latest_seen_at_utc` using an exponential decay (see `_recency_score`).
* `query_diversity_score` — number of distinct query families divided by
  the maximum query family count for the run.
* `semantic_confidence_mean` — arithmetic mean of `confidence_score` on
  the underlying signals.

## 3. Growth-eligible reliability rule

Growth indexes and derived-demand aggregation are computed **only** on
evidence rows with `record_novelty_status` in
`GROWTH_ELIGIBLE_STATUSES`:

* `new_record`
* `updated_metadata`
* `provider_enriched`
* `semantic_enriched`

`duplicate_only` records are **excluded** from novelty growth so that
package version bumps and re-runs cannot inflate the corpus size.

Accepted canonical lineage is a separate reviewed construct-validity view.
It is built only from an accepted canonical competence, its retained decision,
candidate, semantic context, and sector assignment; it does not convert a
legacy category aggregate into a canonical claim. Legacy rows alone feed the
Layer-4 descriptive indices, cross-tables, and the Layer-5 live-literature
counter. Accepted canonical rows supply the validation-backed Layer-5/H2
denominator without double-counting those empirical compatibility measures.

## 4. Classification vocabularies

* `ALLOWED_DEMAND_STATUS = {high_demand, medium_demand, low_demand,
  review_required, duplicate_artifact, provider_bias_warning}`
* Hypothesis `interpretation` ∈ `{supported, partially_supported,
  not_supported, not_computable}`.
* QMBD axes: `MARINE (M)`, `MARITIME (T)`, `OCEANIC (O)`,
  `HYDRONIZATION (H)`.

## 5. Global indices

| Index                              | Definition (informal)                                                            |
|------------------------------------|----------------------------------------------------------------------------------|
| Blue Capability Gap Index          | Weighted uncovered-demand share across all sector×axis cells.                    |
| QMBD Skewness Index                | Concentration of demand across the four QMBD axes (Herfindahl-style).            |
| Micro-Credential Coverage Index    | Ratio of validated demands with at least one EQF 4-7 credential row.             |
| Provider Diversity Index           | 1.0 minus the max-provider share of records.                                     |
| Query Diversity Index              | 1.0 minus the max query-family share.                                            |
| Temporal Recency Index             | Mean per-record recency score.                                                    |
| Cross-Sector Recurrence Index      | Mean number of sectors per competence label / 12.                                |

## 6. Hypotheses

* **H1 — Maritimisation Shift**: Cohen's d on `demand_strength_score`
  between MARITIME and OCEANIC axes. Interpretation:
  `supported` when d ≥ 0.5, `partially_supported` at 0.2–0.5,
  `not_supported` otherwise, `not_computable` when either group is empty.
* **H2 — Hydronization Lag**: ratio of HYDRONIZATION demands lacking a
  credential row at EQF 6-7. `supported` when ratio ≥ 0.5,
  `partially_supported` at 0.25–0.5, `not_supported` otherwise,
  `not_computable` when no HYDRONIZATION signals are present.

Both hypotheses attach a `validity_warning = small_cell_stability`
whenever the sample size falls below the reliable threshold (n < 5).
CI **must not** fail on `not_supported` or `not_computable`. These are
preliminary diagnostic tests, not final inferential validation; follow-up work
should add sector × axis correspondence analysis and sentence-fragment
association models for hydronization lag.

## 7. Multivariate induction

`multivariate_induction_results.json` includes:

* frequency counts, contingency tables, standardized residuals;
* chi-square and Cramer's V (numpy fallback, no scipy dependency);
* provider-set Jaccard between axis groups.

Advanced methods (CA, PCA, K-means, hierarchical clustering) are marked
`method_status: "skipped"` with a clear reason when scipy/sklearn are
unavailable. This is a deterministic behaviour, not a silent failure.

These methods are exploratory utilities, not automatic validity upgrades.
They must not be described as empirical proof of the underlying constructs
without a stabilized observational unit, missingness treatment, and reviewer-
audited interpretation path.

## 8. EQF 4-7 credential translation

For each derived demand, credential rows are generated as **candidate** EQF
translations per matching EQF level using keyword mapping. Unless a future run
passes a validated `existing_credential_coverage` map, these rows are generated
candidate credential translations, not empirically validated coverage against
the existing 48-credential network.


* EQF 4 — operational skills (execute, operate, monitor).
* EQF 5 — technician / supervisory skills.
* EQF 6 — bachelor-level analytical or engineering skills.
* EQF 7 — master / governance / research skills.

The mapping is defined in `EQF_KEYWORD_MAP` and applied deterministically
to `competence_label`, `competence_description`, and axis metadata. Learning
outcome statements now include a Bloom-style action phrase, EQF level, evidence
ID, demand ID, and confidence score so reviewers can trace each candidate back
to Layer 2-4 evidence.

## 9. Static-baseline separation

`sector_axis_gap_model.csv` exposes `static_baseline_available_count` as
a distinct column. Live availability signals are NEVER written to this
column. Live-run acquisition CSVs must not contain records with
`record_origin ∈ {static_baseline, baseline}` — Gate D fails the run if
they do (see `scripts/compute_live_novelty_metrics.py`).

## 10. Reproducibility

Every CSV/JSONL is written with `newline=""`, `lineterminator="\n"`,
`sort_keys=True`, and pre-sorted rows. Package ZIPs use a fixed
`ZipInfo(date_time=(1980,1,1,0,0,0))` so archive member timestamps are stable.
For byte-identical package rebuilds, call
`scripts/build_live_cumulative_release_package.py --generated-at-utc <ISO8601>`
so README, citation, and manifest timestamps are also frozen.

## 11. Original source fields in the legacy gap screen

The separate `run_full_analysis.py` / `src/gap_model.py` lexical gap screen uses
`retained-source-field-v1`. Its `source_text_similarity` matches use an explicit
original source field rather than the generated competence display name or
description. The retained field is the full, untruncated publication title for
literature/live records, the original baseline competence name, or a parsed fragment of the original
curriculum cell. `source_text_scope` distinguishes these cases.

Each gap item exports `source_text`, `source_text_scope` and
`source_text_sha256`, alongside the existing source file and record ordinal. Curriculum fragments use
`source_text_scope=parsed_curriculum_fragment`, a 1-based `source_column`, and a
0-based `source_fragment_index`. To resolve the locator, parse that CSV record
and column, split its cell into nonempty lines, then split each line before
competence-code prefixes (`[A-Z].` followed by digits and `:`), trim each piece,
and enumerate the resulting nonempty pieces. The stored text is that fragment,
not a claim to preserve the entire cell. Missing fragment locators block matching.
For CSV inputs this ordinal counts parsed CSV records, including the header;
embedded newlines do not increment it. The retained live JSON adapter preserves
its existing index convention (`source_row - 2` gives the JSON array index).
These locators are not physical line numbers. Newly generated `github_url` links
therefore point to the source file; a `#L` anchor requires an explicitly supplied
positive integer `physical_line`, never the logical record ordinal. The adapters
also export structured `record_locator` / `source_record_locator` objects with
the CSV record number and named field/column, JSON array index and field, or
CSV fragment position. CSV records/columns are 1-based; JSON array and fragment
positions are 0-based. This changes presentation/provenance, not source content.
The checksum covers the UTF-8 bytes of that field; it is an integrity check,
not proof of authorship, source authenticity, document retention, or independent
review. The adapters populate the field from the retained input. A missing
source field, missing/invalid record provenance, unrecognized scope, or checksum
mismatch cannot produce coverage. Generated credentials cannot re-enter this
path. Display names/descriptions remain available for presentation.

Exact ID equality also requires agreement of the original source text after
case/whitespace normalization, including short original acronyms such as `GIS`.
The token-length/minimum-shared-token restrictions apply only to similarity,
not to exact original-source identity. Demand match status is assigned per
evidence record; distinct records sharing a competence ID can have different
coverage results. Supply overlap status is set only for a supply
item that actually passes a source-backed match, never solely because an ID is
present on the demand side. Similarity retains the existing two-shared-token
minimum and Jaccard threshold of 0.30; changing to an abstract or full-text
comparison would require a separately defined and evaluated matching contract.

`gaps_detailed.json` declares `coverage_interpretation=lexical_screening_only`.
A title-to-curriculum lexical match does not establish a source action span,
CEW-3 context completeness, a human capability, active institutional provision,
or validated H2 supply. The existing origin labels describe where model inputs
were obtained; they do not supply independent validation of educational offers.
Source-grounded matching is therefore a necessary software correction, not an
empirical acceptance decision or gold promotion.

The correction does not change retained source files, reviewer decisions, axes,
H1-H3 definitions or historical hypothesis artifacts. Outputs produced under
the old generated-label rule require a separately reviewed regeneration before
they can represent the new matching contract. Legacy QMBD re-enrichment from
generated competence representations, default/tie axis choices, and EQF proposal
scoring remain distinct limitations. This bounded matching correction does not
establish repository-wide source grounding or publication readiness.
