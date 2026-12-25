"""
gap_model.py — Explicit multi-layer gap model for Blue Economy competence analysis.

Implements the four-layer gap model:
  1. demand_evidence  — static literature + live API-derived competences, by sector × QMBD axis
  2. supply_evidence  — baseline competences + existing coursework/credential/curriculum files
  3. missing_clusters — demand clusters not covered by supply
  4. priority_score   — composite score (7 equal-weight factors):
       gap_ratio + missing_count_normalized + evidence_frequency + recency
       + provider_confidence + multi_source_support + QMBD_axis_undercoverage

Each evidence item carries full provenance: origin, source_file, source_row,
provider, doi, title, year, sector, qmbd_axis, confidence_score, overlap_status,
supporting_providers.

Supply origin taxonomy
----------------------
static_baseline               — verified Univ. Szczecin Blue Social Competences baseline
existing_microcredential      — parsed from existing curriculum/microcredential CSV
generated_credential_previous_run — from outputs/credentials_database.json of a prior run
                                    (recommended, not verified institutional supply)
supply_file_unparsed          — supply file detected but not yet parsed into evidence
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence


# ---------------------------------------------------------------------------
# Provenance-rich evidence item
# ---------------------------------------------------------------------------


@dataclass
class GapEvidence:
    """A single evidence item (demand or supply side) with full provenance.

    Attributes:
        competence_id: Unique ID of the source competence.
        name: Human-readable competence name.
        description: Short description or focus statement.
        sector: Blue economy sector this evidence applies to.
        qmbd_axis: QMBD axis name (MARINE, MARITIME, OCEANIC, HYDRONIZATION).
        origin: Provenance origin tag.
            Values: 'static_baseline' | 'static_literature' | 'live' | 'supply_file'
        source_file: Relative repo path (or URL) of the originating file.
        source_row: 1-based row index in source file; 0 for live / derived records.
        provider: Research provider or data source identifier (e.g. 'crossref',
            'scopus', 'baseline', 'credentials_database').
        doi: DOI string if available, else empty string.
        title: Paper or document title if available, else competence name.
        year: Publication/creation year string (e.g. '2023'), or empty string.
        confidence_score: Reliability score in [0.0, 1.0].
        overlap_status: 'demand_only' | 'covered' | 'supply_only'.
        supporting_providers: Additional provider IDs that corroborate this item.
        matched_supply_id: ID of the supply item that covered this demand item.
            Populated only for **demand-side** items whose ``overlap_status``
            becomes ``'covered'``; always ``None`` for supply-side items and for
            demand items that remain ``'demand_only'``.
        matched_supply_origin: Origin of the matched supply item.  Same
            population rules as ``matched_supply_id``.
        match_method: How this demand item was matched: ``'exact_id'`` |
            ``'source_text_similarity'``.  ``None`` for supply-side items and unmatched
            demand items.
        match_score: Jaccard similarity score for ``'source_text_similarity'`` matches
            (0–1); ``1.0`` for ``'exact_id'`` matches; ``None`` for supply-side
            items and unmatched demand items.
    """

    competence_id: str
    name: str
    description: str
    sector: str
    qmbd_axis: str
    origin: str  # see supply origin taxonomy in module docstring
    source_file: str
    source_row: int
    provider: str
    doi: str
    title: str
    year: str
    confidence_score: float
    overlap_status: str  # 'demand_only' | 'covered' | 'supply_only'
    supporting_providers: List[str] = field(default_factory=list)
    # Item-level match provenance — populated only for demand-side items that
    # are covered by a supply item; always None for supply-side items and for
    # demand items that remain 'demand_only'.
    matched_supply_id: Optional[str] = field(default=None)
    matched_supply_origin: Optional[str] = field(default=None)
    match_method: Optional[str] = field(default=None)  # 'exact_id' | 'source_text_similarity'
    match_score: Optional[float] = field(default=None)  # Jaccard score for source_text_similarity
    # Original, untruncated source field supplied by the ingestion adapter.
    # Display names/descriptions and generated credentials are never a fallback.
    source_text: str = ""
    source_text_scope: str = ""
    source_text_sha256: str = ""
    source_record_locator: Dict[str, Any] = field(default_factory=dict)
    # Parsed curriculum fragments additionally identify their CSV cell and
    # zero-based fragment position within that cell's deterministic split.
    source_column: int = 0
    source_fragment_index: int = -1

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to plain dictionary."""
        return {
            "competence_id": self.competence_id,
            "name": self.name,
            "description": self.description,
            "sector": self.sector,
            "qmbd_axis": self.qmbd_axis,
            "origin": self.origin,
            "source_file": self.source_file,
            "source_row": self.source_row,
            "provider": self.provider,
            "doi": self.doi,
            "title": self.title,
            "year": self.year,
            "confidence_score": self.confidence_score,
            "overlap_status": self.overlap_status,
            "supporting_providers": self.supporting_providers,
            "matched_supply_id": self.matched_supply_id,
            "matched_supply_origin": self.matched_supply_origin,
            "match_method": self.match_method,
            "match_score": self.match_score,
            "source_text": self.source_text,
            "source_text_scope": self.source_text_scope,
            "source_text_sha256": self.source_text_sha256,
            "source_record_locator": self.source_record_locator,
            "source_column": self.source_column,
            "source_fragment_index": self.source_fragment_index,
        }


# ---------------------------------------------------------------------------
# Cluster (sector × QMBD axis)
# ---------------------------------------------------------------------------


@dataclass
class GapCluster:
    """Gap cluster for one sector × QMBD axis combination.

    Attributes:
        sector: Blue economy sector name.
        qmbd_axis: QMBD axis name.
        demand_items: Evidence items representing demand for competences.
        supply_items: Evidence items representing available supply.
        missing_items: Demand items NOT covered by any supply item.
        priority_score: Composite priority score in [0.0, 1.0].
        coverage_method: How covered items were matched.
            Values: 'exact_id' | 'source_text_similarity' | 'mixed' | 'uncovered' | 'no_demand'
    """

    sector: str
    qmbd_axis: str
    demand_items: List[GapEvidence] = field(default_factory=list)
    supply_items: List[GapEvidence] = field(default_factory=list)
    missing_items: List[GapEvidence] = field(default_factory=list)
    priority_score: float = 0.0
    coverage_method: str = "no_demand"

    @property
    def gap_ratio(self) -> float:
        """Fraction of demand items not covered by supply."""
        if not self.demand_items:
            return 0.0
        return len(self.missing_items) / len(self.demand_items)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to plain dictionary."""
        return {
            "sector": self.sector,
            "qmbd_axis": self.qmbd_axis,
            "demand_count": len(self.demand_items),
            "supply_count": len(self.supply_items),
            "missing_count": len(self.missing_items),
            "gap_ratio": round(self.gap_ratio, 4),
            "priority_score": round(self.priority_score, 4),
            "coverage_method": self.coverage_method,
            "demand_items": [e.to_dict() for e in self.demand_items],
            "supply_items": [e.to_dict() for e in self.supply_items],
            "missing_items": [e.to_dict() for e in self.missing_items],
        }


# ---------------------------------------------------------------------------
# Full model result
# ---------------------------------------------------------------------------


@dataclass
class GapModelResult:
    """Complete gap model result across all sectors and QMBD axes.

    Attributes:
        demand_evidence: Demand items grouped by sector.
        supply_evidence: Verified supply items grouped by sector (static_baseline +
            existing_microcredential).  These items are used in coverage calculations.
        generated_supply_evidence: Audit-only supply items from prior-run generated
            credentials (``generated_credential_previous_run`` origin).  These are
            stored separately so they never inflate verified supply summaries or
            affect gap ratios.
        all_clusters: All sector × axis clusters (including zero-gap ones).
        missing_clusters: Clusters where gap_ratio > 0.
    """

    demand_evidence: Dict[str, List[GapEvidence]]
    supply_evidence: Dict[str, List[GapEvidence]]
    generated_supply_evidence: Dict[str, List[GapEvidence]]
    all_clusters: List[GapCluster]
    missing_clusters: List[GapCluster]

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to plain dictionary (compact: counts only for evidence maps)."""
        return {
            "demand_sector_counts": {
                sector: len(items) for sector, items in self.demand_evidence.items()
            },
            "supply_sector_counts": {
                sector: len(items) for sector, items in self.supply_evidence.items()
            },
            "generated_supply_sector_counts": {
                sector: len(items)
                for sector, items in self.generated_supply_evidence.items()
            },
            "all_clusters": [c.to_dict() for c in self.all_clusters],
            "missing_clusters": [c.to_dict() for c in self.missing_clusters],
        }


# ---------------------------------------------------------------------------
# Priority score computation
# ---------------------------------------------------------------------------

_QMBD_AXES = ["MARINE", "MARITIME", "OCEANIC", "HYDRONIZATION"]

# Default equal-weight factor names for compute_priority_score.
# Keys correspond to the seven scoring factors; values must be positive and are
# automatically normalised so they need not sum to 1.0.
_PRIORITY_WEIGHT_KEYS: tuple[str, ...] = (
    "gap_ratio",
    "missing_count_normalized",
    "evidence_frequency",
    "recency",
    "provider_confidence",
    "multi_source_support",
    "qmbd_axis_undercoverage",
)
_DEFAULT_PRIORITY_WEIGHTS: Dict[str, float] = {k: 1.0 for k in _PRIORITY_WEIGHT_KEYS}


def _normalise(value: float, minimum: float, maximum: float) -> float:
    """Linearly normalise *value* to [0, 1]; returns 0.5 if range is zero."""
    span = maximum - minimum
    if span == 0.0:
        return 0.5
    return (value - minimum) / span


def compute_priority_score(
    cluster: GapCluster,
    all_clusters: Sequence[GapCluster],
    *,
    weights: Optional[Dict[str, float]] = None,
) -> float:
    """Compute a composite priority score in [0.0, 1.0] for *cluster*.

    The score is the weighted average of seven factors:

    1. gap_ratio                — fraction of demand not covered (cluster.gap_ratio)
    2. missing_count_normalized — missing item count normalised across all clusters
    3. evidence_frequency       — demand item count normalised across all clusters
    4. recency                  — average year of demand items (normalised)
    5. provider_confidence      — average confidence_score of demand items
    6. multi_source_support     — fraction of demand items with ≥1 supporting provider
    7. qmbd_axis_undercoverage  — fraction of sectors where this axis has >0 missing items

    By default all seven factors receive equal weight (1/7 each), reproducing
    the original equal-weight formula.  Pass a *weights* dict to override:

    .. code-block:: python

        weights = {
            "gap_ratio": 2.0,
            "qmbd_axis_undercoverage": 1.5,
        }
        score = compute_priority_score(cluster, all_clusters, weights=weights)

    Only the keys present in ``_PRIORITY_WEIGHT_KEYS`` are recognised; unknown
    keys are ignored.  Missing keys fall back to 1.0.  Weights are normalised
    internally so they need not sum to any particular value.

    Note: ``uniform_sector_weight`` (formerly ``sector_relevance``) has been
    removed from the formula because a constant 1.0 adds no discriminating power.
    If sector-specific weights are needed in future, they should be supplied via
    a dedicated mapping argument.

    Args:
        cluster: The cluster to score.
        all_clusters: Full set of clusters (used for normalisation and axis stats).
        weights: Optional mapping of factor name → relative weight.  Defaults to
            equal weights.  See ``_PRIORITY_WEIGHT_KEYS`` for valid keys.

    Returns:
        Priority score as float in [0.0, 1.0].
    """
    # Resolve per-factor weights; fall back to 1.0 for any missing key.
    w_map = _DEFAULT_PRIORITY_WEIGHTS if weights is None else weights
    raw_weights = [max(0.0, float(w_map.get(k, 1.0))) for k in _PRIORITY_WEIGHT_KEYS]
    weight_sum = sum(raw_weights)
    if weight_sum == 0.0:
        # All weights are zero — return neutral midpoint to avoid division by zero.
        return 0.5
    norm_weights = [w / weight_sum for w in raw_weights]

    demand_counts = [len(c.demand_items) for c in all_clusters]
    min_dc, max_dc = (
        (min(demand_counts), max(demand_counts)) if demand_counts else (0, 0)
    )
    missing_counts = [len(c.missing_items) for c in all_clusters]
    min_mc, max_mc = (
        (min(missing_counts), max(missing_counts)) if missing_counts else (0, 0)
    )

    # 1. gap_ratio
    f_gap_ratio = cluster.gap_ratio

    # 2. missing_count_normalized
    f_missing = _normalise(len(cluster.missing_items), min_mc, max_mc)

    # 3. evidence_frequency
    f_evidence = _normalise(len(cluster.demand_items), min_dc, max_dc)

    # 4. recency — parse years from demand items
    years: List[int] = []
    for item in cluster.demand_items:
        try:
            years.append(int(item.year))
        except (ValueError, TypeError):
            pass
    avg_year = sum(years) / len(years) if years else 0.0
    all_years: List[int] = []
    for c in all_clusters:
        for item in c.demand_items:
            try:
                all_years.append(int(item.year))
            except (ValueError, TypeError):
                pass
    min_y = min(all_years) if all_years else 0
    max_y = max(all_years) if all_years else 0
    f_recency = _normalise(avg_year, min_y, max_y) if avg_year else 0.5

    # 5. provider_confidence
    if cluster.demand_items:
        f_confidence = sum(i.confidence_score for i in cluster.demand_items) / len(
            cluster.demand_items
        )
    else:
        f_confidence = 0.0

    # 6. multi_source_support — fraction with at least one supporting_provider
    if cluster.demand_items:
        multi = sum(
            1 for i in cluster.demand_items if i.supporting_providers
        ) / len(cluster.demand_items)
    else:
        multi = 0.0

    # 7. qmbd_axis_undercoverage — fraction of sectors where this axis has missing items
    axis = cluster.qmbd_axis
    sectors_with_gap = sum(
        1
        for c in all_clusters
        if c.qmbd_axis == axis and c.missing_items
    )
    total_sectors_for_axis = sum(1 for c in all_clusters if c.qmbd_axis == axis)
    f_axis = (
        sectors_with_gap / total_sectors_for_axis
        if total_sectors_for_axis > 0
        else 0.0
    )

    factors = [f_gap_ratio, f_missing, f_evidence, f_recency, f_confidence, multi, f_axis]
    score = sum(w * f for w, f in zip(norm_weights, factors))
    return max(0.0, min(1.0, score))


# ---------------------------------------------------------------------------
# Core model computation
# ---------------------------------------------------------------------------

_COVERAGE_STOPWORDS: frozenset = frozenset(
    {
        "and", "the", "for", "with", "from", "into", "that", "this", "are",
        "its", "has", "was", "not", "have", "been", "also", "their", "will",
        "can", "may", "use", "used", "using", "based", "blue", "ocean",
        "marine", "maritime", "oceanic", "sea", "water",
        # generic competence vocabulary — too common to be discriminating
        "skills", "skill", "competence", "competences", "competency",
        "ability", "abilities", "understanding", "awareness", "knowledge",
        "management", "development", "sector", "approach", "practice",
        "practices", "systems", "system", "process", "processes",
    }
)
_NAME_SIM_THRESHOLD: float = 0.30  # minimum Jaccard similarity for name-based coverage
_NAME_SIM_MIN_SHARED: int = 2      # minimum shared meaningful tokens required

# Suffix table for lightweight morphological normalisation.
# Ordered longest-to-shortest so that "digitalisation" strips "-isation" before
# "-tion", and "fisheries" strips "-eries" before "-ies" / "-s".
# All stems are guarded to a minimum length of 4 characters to prevent
# over-stripping short words.
_STEM_SUFFIXES: tuple[str, ...] = (
    "isation",   # globalisation → global
    "ization",   # globalization → global
    "ational",   # navigational → navigat (acceptable for token matching)
    "ication",   # qualification → qualif
    "ation",     # digitalization → digital (after -ization stripped)
    "eries",     # fisheries → fish
    "ical",      # ecological → ecolog
    "ment",      # management → manag
    "ness",      # awareness → aware
    "tion",      # protection → protect
    "ive",       # adaptive → adapt
    "ary",       # customary → custom
    "ing",       # monitoring → monitor
    "ity",       # sustainability → sustainabil
    "ise",       # recognise → recogn
    "ize",       # recognize → recogn
    "ies",       # strategies → strateg
    "ed",        # governed → govern
    "er",        # researcher → research
)
_STEM_MIN_LENGTH: int = 4


def _stem_token(token: str) -> str:
    """Strip common English suffixes for morphological normalisation.

    Applied after stopword removal so that domain-relevant tokens such as
    "digitalisation" and "digitalization" collapse to the same stem, reducing
    false negatives in Jaccard coverage matching.

    The function uses a simple ordered suffix table (longest first) with a
    minimum stem-length guard of 4 characters.  It requires no external
    dependencies (stdlib only).

    Args:
        token: A single lowercase token with stopwords already removed.

    Returns:
        Stemmed token, or the original token if no suffix applies.
    """
    for suffix in _STEM_SUFFIXES:
        if token.endswith(suffix):
            stem = token[: -len(suffix)]
            if len(stem) >= _STEM_MIN_LENGTH:
                return stem
    return token


def _name_tokens(name: str) -> frozenset:
    """Return meaningful lowercased, stemmed tokens from *name* with stopwords removed.

    Tokenization uses word characters only (handles punctuation such as
    hyphens, slashes, and trailing commas transparently).  Tokens shorter
    than 4 characters are discarded before stemming.  Stemming applies
    :func:`_stem_token` to collapse morphological variants (e.g.
    "digitalization" and "digitalisation" share the same stem).
    """
    return frozenset(
        _stem_token(t)
        for t in re.findall(r"[a-zA-Z]+", name.lower())
        if len(t) > 3 and t not in _COVERAGE_STOPWORDS
    )


def _name_similarity_covers(demand_tokens: frozenset, supply_tokens: frozenset) -> bool:
    """Return True if supply tokens adequately cover demand tokens.

    Both the Jaccard threshold AND a minimum shared-token count must be met so
    that names sharing only one generic term (e.g. "digital skills" vs
    "business skills") are not falsely marked as covered.
    """
    shared = demand_tokens & supply_tokens
    if len(shared) < _NAME_SIM_MIN_SHARED:
        return False
    return _jaccard(demand_tokens, supply_tokens) >= _NAME_SIM_THRESHOLD


def _jaccard(a: frozenset, b: frozenset) -> float:
    """Jaccard similarity between two token sets; returns 0.0 if both empty."""
    if not a and not b:
        return 0.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def _retained_source_text(item: GapEvidence) -> str:
    """Return the original matching field only when its lineage is complete.

    This verifies the local adapter contract, not external supply validation or
    the truth of a publication. The text checksum detects corruption; it does
    not replace the retained source or independent review. Legacy objects lack
    these fields and remain unmatched until re-ingested from retained sources.
    """
    if (
        item.origin == "generated_credential_previous_run"
        or not item.source_file.strip()
        or item.source_file.startswith("[redacted")
        or type(item.source_row) is not int
        or item.source_row < 1
        or item.source_text_scope not in {"title", "baseline_name", "parsed_curriculum_fragment"}
        or not item.source_text.strip()
        or hashlib.sha256(item.source_text.encode("utf-8")).hexdigest()
        != item.source_text_sha256
    ):
        return ""
    if item.source_text_scope == "parsed_curriculum_fragment" and (
        type(item.source_column) is not int
        or item.source_column < 1
        or type(item.source_fragment_index) is not int
        or item.source_fragment_index < 0
    ):
        return ""
    return item.source_text


def compute_gap_model(
    demand_evidence: Dict[str, List[GapEvidence]],
    supply_evidence: Dict[str, List[GapEvidence]],
    sectors: Optional[List[str]] = None,
    qmbd_axes: Optional[List[str]] = None,
) -> GapModelResult:
    """Build the full gap model from pre-collected demand and supply evidence.

    Coverage rule (axis-sensitive):
      A demand item is considered *covered* if, within the **same sector × axis**:

      Both sides must carry a retained original source field and its provenance.
      Generated display labels and descriptions never contribute evidence.

      1. **Exact ID match** — IDs and normalized original source text agree.
      2. **Source-text similarity** — original source field tokens overlap with
         a Jaccard similarity ≥
         ``_NAME_SIM_THRESHOLD`` (default 0.30) after stopword removal.

    Cross-axis coverage is intentionally **not** applied: a supply item on the
    MARITIME axis cannot cover a demand item on the MARINE axis within the same
    sector, preventing axis-leakage false positives.

    Args:
        demand_evidence: Dict mapping sector → list of demand GapEvidence items.
        supply_evidence: Dict mapping sector → list of supply GapEvidence items.
        sectors: Optional list of sector names to include. Defaults to all sectors
            present in demand_evidence.
        qmbd_axes: Optional list of axis names to include. Defaults to all four
            canonical QMBD axes.

    Returns:
        GapModelResult with clusters and gap metrics.
    """
    if qmbd_axes is None:
        qmbd_axes = _QMBD_AXES
    if sectors is None:
        sectors = sorted(set(demand_evidence) | set(supply_evidence))

    all_clusters: List[GapCluster] = []

    for sector in sectors:
        d_items = demand_evidence.get(sector, [])
        s_items = supply_evidence.get(sector, [])

        for axis in qmbd_axes:
            d_axis = [i for i in d_items if i.qmbd_axis == axis]
            s_axis = [i for i in s_items if i.qmbd_axis == axis]
            # Pre-compute original-source tokens for axis-scoped supply only.
            supply_texts = [_retained_source_text(si) for si in s_axis]
            supply_token_sets: List[frozenset] = [
                _name_tokens(text) for text in supply_texts
            ]

            missing: List[GapEvidence] = []
            exact_covered = 0
            sim_covered = 0
            covered_supply_indices: set = set()
            for item in d_axis:
                # Clear any stale match provenance from a previous compute pass
                # so reused GapEvidence objects cannot retain stale data.
                item.matched_supply_id = None
                item.matched_supply_origin = None
                item.match_method = None
                item.match_score = None
                source_text = _retained_source_text(item)
                item_tokens = _name_tokens(source_text)
                if not source_text:
                    missing.append(item)
                    continue
                exact_index = next(
                    (
                        index for index, si in enumerate(s_axis)
                        if si.competence_id == item.competence_id
                        and supply_texts[index]
                        and " ".join(supply_texts[index].casefold().split())
                        == " ".join(source_text.casefold().split())
                    ),
                    None,
                )
                if exact_index is not None:
                    # ID equality cannot bypass original-source evidence.
                    exact_covered += 1
                    covered_supply_indices.add(exact_index)
                    matched_si = s_axis[exact_index]
                    item.matched_supply_id = matched_si.competence_id
                    item.matched_supply_origin = matched_si.origin
                    item.match_method = "exact_id"
                    item.match_score = 1.0
                else:
                    # Rule 2: original-source similarity in the same sector × axis.
                    matched = False
                    for s_idx, st in enumerate(supply_token_sets):
                        if st and _name_similarity_covers(item_tokens, st):
                            sim_covered += 1
                            covered_supply_indices.add(s_idx)
                            matched = True
                            score = _jaccard(item_tokens, st)
                            item.matched_supply_id = s_axis[s_idx].competence_id
                            item.matched_supply_origin = s_axis[s_idx].origin
                            item.match_method = "source_text_similarity"
                            item.match_score = round(score, 4)
                            break
                    if not matched:
                        missing.append(item)

            # Determine dominant coverage method for this cluster
            if not d_axis:
                coverage_method = "no_demand"
            elif exact_covered > 0 and sim_covered > 0:
                coverage_method = "mixed"
            elif exact_covered > 0:
                coverage_method = "exact_id"
            elif sim_covered > 0:
                coverage_method = "source_text_similarity"
            else:
                coverage_method = "uncovered"

            cluster = GapCluster(
                sector=sector,
                qmbd_axis=axis,
                demand_items=d_axis,
                supply_items=s_axis,
                missing_items=missing,
                coverage_method=coverage_method,
            )
            # Annotate overlap_status on supply items while indices are available
            for s_idx, item in enumerate(s_axis):
                if s_idx in covered_supply_indices:
                    item.overlap_status = "covered"
                else:
                    item.overlap_status = "supply_only"
            all_clusters.append(cluster)

    # Update overlap_status on demand items
    for cluster in all_clusters:
        # A competence ID can occur in multiple evidence records. One missing
        # record must not erase a different record's successful match.
        missing_objects = {id(i) for i in cluster.missing_items}
        for item in cluster.demand_items:
            if id(item) in missing_objects:
                item.overlap_status = "demand_only"
            else:
                item.overlap_status = "covered"

    # Compute priority scores
    for cluster in all_clusters:
        cluster.priority_score = compute_priority_score(cluster, all_clusters)

    missing_clusters = [c for c in all_clusters if c.missing_items]

    return GapModelResult(
        demand_evidence=demand_evidence,
        supply_evidence=supply_evidence,
        generated_supply_evidence={},
        all_clusters=all_clusters,
        missing_clusters=missing_clusters,
    )
