"""Versioned descriptive publication tables from retained, unmodified CSVs.

The primary table counts distinct evidence/sector/axis associations supported by
semantic signals. It does not count validated capabilities or infer supply.
"""
from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import math
import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import yaml  # type: ignore[import-untyped]

from .schema_v2_identity import decision_content_hash_matches, normalize_canonical_label
from .cumulative_scientific_database import canonical_label_is_allowed

VERSION = "1.0.0"
AXES = {"MARINE": "M", "MARITIME": "T", "OCEANIC": "O", "HYDRONIZATION": "H"}
ROOT = Path(__file__).resolve().parents[2]
KEYS = {
    "evidence_records": "evidence_id",
    "evidence_occurrences": "occurrence_pk",
    "evidence_fragments": "fragment_id",
    "semantic_signals": "signal_id",
    "competence_demand_signals": "signal_id",
    "competence_candidates": "candidate_id",
    "canonical_competences": "canonical_competence_id",
    "sector_competence_assignments": "assignment_id",
    "validation_decisions": "validation_decision_id",
    "derived_competence_demands": "competence_demand_id",
    "credential_translation_eqf4_7": "credential_id",
    "learning_outcomes": "outcome_id",
    "hypothesis_semantic_fragments": "fragment_id",
    "sector_axis_gap_model": "sector|axis_group",
    "run_novelty_metrics": "current_run_id",
    "VARIABLE_LABELS": "variable_name",
    "VALUE_LABELS": "variable_name|value_code",
}
INTEGER_FIELDS = {
    "year", "citation_count", "provider_count", "record_recurrence_count",
    "span_start_offset", "span_end_offset", "exact_span_start_offset",
    "exact_span_end_offset", "eqf_level", "evidence_record_count",
    "unique_doi_count", "record_occurrence_count", "query_count",
}
REAL_FIELDS = {
    "confidence_score", "demand_strength_score", "provider_diversity_score",
    "query_diversity_score", "temporal_recency_score", "semantic_confidence_mean",
    "cross_sector_recurrence_score", "ects",
}
RELATIONS = (
    ("semantic_signals", "evidence_id", "evidence_records", "evidence_id"),
    ("competence_demand_signals", "evidence_id", "evidence_records", "evidence_id"),
    ("evidence_fragments", "evidence_id", "evidence_records", "evidence_id"),
    ("semantic_signals", "fragment_id", "evidence_fragments", "fragment_id"),
    ("semantic_signals", "fragment_id|evidence_id", "evidence_fragments", "fragment_id|evidence_id"),
    ("semantic_signals", "fragment_id|evidence_id|run_id|source_provenance_id",
     "evidence_fragments", "fragment_id|evidence_id|run_id|source_provenance_id"),
    ("competence_candidates", "signal_id|fragment_id", "semantic_signals", "signal_id|fragment_id"),
    ("competence_candidates", "fragment_id", "evidence_fragments", "fragment_id"),
    ("competence_candidates", "fragment_id|evidence_id|run_id",
     "evidence_fragments", "fragment_id|evidence_id|run_id"),
    ("competence_candidates", "signal_id|fragment_id|evidence_id",
     "semantic_signals", "signal_id|fragment_id|evidence_id"),
    ("competence_candidates", "evidence_id", "evidence_records", "evidence_id"),
    ("canonical_competences", "source_candidate_id", "competence_candidates", "candidate_id"),
    ("canonical_competences", "validation_decision_id", "validation_decisions", "validation_decision_id"),
    ("sector_competence_assignments", "canonical_competence_id", "canonical_competences", "canonical_competence_id"),
    ("sector_competence_assignments", "validation_decision_id", "validation_decisions", "validation_decision_id"),
    ("validation_decisions", "target_candidate_id", "competence_candidates", "candidate_id"),
    ("learning_outcomes", "credential_id", "credential_translation_eqf4_7", "credential_id"),
    ("learning_outcomes", "competence_demand_id", "derived_competence_demands", "competence_demand_id"),
    ("learning_outcomes", "evidence_id", "evidence_records", "evidence_id"),
)
FILES = ("publication_tables.json", "publication_data_audit.json",
         "unit_reconciliation.csv", "sector_qmbd_publication.csv",
         "publication_metric_contract.csv", "publication_tables.html")
CELL_COLUMNS = (
    "sector", "axis_group", "axis_code", "row_kind", "observational_unit",
    "assignment_count", "unique_evidence_n", "row_denominator", "column_denominator",
    "grand_denominator", "row_pct", "column_pct", "total_pct", "missing_n",
    "excluded_signal_n", "status", "reason", "warning", "run_id",
)
UNIT_COLUMNS = (
    "metric_id", "observational_unit", "value", "n", "missing_n",
    "missing_n_reason", "status", "reason", "source", "run_id",
)
METRIC_COLUMNS = (
    "metric_id", "observational_unit", "numerator", "denominator",
    "eligible_population", "n_definition", "missing_n_definition", "exclusions",
    "formula", "source", "run_id",
)


def _json(value: Any) -> str:
    """Serialize a deterministic JSON projection without non-finite numbers."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"


def _number(raw: str, field: str) -> Tuple[Optional[float], str]:
    """Strict parsing: unavailable and invalid tokens never become zero."""
    text = raw.strip()
    if not text or text.lower() in {"null", "none", "na", "n/a", "unknown"} or text.startswith("not_computable"):
        return None, "missing"
    if field in INTEGER_FIELDS and not re.fullmatch(r"[+-]?\d+", text):
        return None, "invalid"
    if field in INTEGER_FIELDS:
        integer = int(text)
        return (integer, "valid") if 0 <= integer <= 2**63 - 1 else (None, "invalid")
    try:
        value = float(text)
    except ValueError:
        return None, "invalid"
    if not math.isfinite(value) or value < 0:
        return None, "invalid"
    if field == "confidence_score" and value > 1:
        return None, "invalid"
    return value, "valid"


def _load(path: Path) -> Any:
    """Read a retained JSON object, or report an absent file as an empty mapping."""
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def resolve_publication_protocol(database_dir: Path, fallback: Optional[Path] = None) -> Path:
    """Prefer the manifest-bound retained protocol; never relabel a bound snapshot."""
    manifest = _load(database_dir / "cumulative_database_manifest.json")
    if not isinstance(manifest, dict):
        raise ValueError("publication_manifest_must_be_object")
    binding = manifest.get("protocol_binding")
    if binding:
        if not isinstance(binding, dict):
            raise ValueError("publication_protocol_binding_malformed")
        relative = binding.get("retained_protocol_artifact", "retained_protocol/live_query_protocol.yml")
        if not isinstance(relative, str):
            raise ValueError("publication_protocol_binding_path_invalid")
        retained = (database_dir / relative).resolve()
        if Path(relative).is_absolute() or database_dir.resolve() not in retained.parents:
            raise ValueError("publication_protocol_binding_path_invalid")
        if not retained.is_file():
            raise ValueError("publication_protocol_binding_artifact_missing")
        return retained
    retained = database_dir / "retained_protocol/live_query_protocol.yml"
    if retained.is_file():
        return retained
    return fallback or ROOT / "config/live_query_protocol.yml"


def build_publication_tables(database_dir: Path, protocol_path: Optional[Path] = None) -> Dict[str, Any]:
    """Profile source CSVs and calculate a single reproducible publication model."""
    protocol_path = resolve_publication_protocol(database_dir, protocol_path)
    protocol = yaml.safe_load(protocol_path.read_text(encoding="utf-8"))
    sector_config = protocol.get("sectors", {}) if isinstance(protocol, dict) else {}
    sectors = sorted(sector_config) if isinstance(sector_config, dict) else []
    manifests = {name: _load(database_dir / name) for name in (
        "cumulative_database_manifest.json", "run_novelty_metrics.json",
        "layer4_manifest.json", "layer5_manifest.json",
    )}
    if any(not isinstance(value, dict) for value in manifests.values()):
        raise ValueError("publication_manifest_must_be_object")
    binding = manifests["cumulative_database_manifest.json"].get("protocol_binding", {})
    if binding and (not isinstance(binding, dict) or binding.get("protocol_sha256") !=
                    hashlib.sha256(protocol_path.read_bytes()).hexdigest()):
        raise ValueError("publication_protocol_binding_mismatch")
    run_ids = {v["current_run_id"].strip() for v in manifests.values()
               if isinstance(v.get("current_run_id"), str) and v["current_run_id"].strip()}
    if len(run_ids) != 1:
        raise ValueError("missing_or_inconsistent_current_run_id")
    run_id = next(iter(run_ids))
    source_version = str(manifests["cumulative_database_manifest.json"].get("schema_version", "unknown"))
    sources: Dict[str, Any] = {}
    rows: Dict[str, List[Dict[str, str]]] = {}
    headers: Dict[str, List[str]] = {}
    profiles: List[Dict[str, Any]] = []
    columns: List[Dict[str, Any]] = []
    problems: Dict[str, List[str]] = {name: [] for name in KEYS}
    for name, key in KEYS.items():
        path = database_dir / (name + ".csv")
        if not path.is_file():
            profiles.append({"table": name, "status": "unavailable", "reason": "source_not_retained"})
            continue
        data = path.read_bytes()
        sources[path.name] = hashlib.sha256(data).hexdigest()
        reader = csv.DictReader(io.StringIO(data.decode("utf-8")))
        headers[name] = list(reader.fieldnames or [])
        parsed = list(reader)
        if len(set(headers[name])) != len(headers[name]) or any(
            None in r or any(v is None for v in r.values()) for r in parsed
        ):
            raise ValueError(f"Malformed publication CSV shape: {path.name}")
        rows[name] = parsed
        key_fields = (key, "fragment_id") if name == "semantic_signals" else tuple(key.split("|"))
        counts = Counter(tuple(r.get(k, "") for k in key_fields) for r in parsed
                         if all(r.get(k, "").strip() for k in key_fields))
        missing_keys = sum(any(not r.get(k, "").strip() for k in key_fields) for r in parsed)
        duplicate_rows = sum(c - 1 for c in counts.values())
        if any(k not in headers[name] for k in key_fields):
            problems[name].append("key_column_unavailable")
        if missing_keys:
            problems[name].append("missing_key")
        if duplicate_rows:
            problems[name].append("duplicate_key")
        profiles.append({"table": name, "status": "retained", "row_count": len(parsed),
                         "key": "|".join(key_fields), "missing_key_n": missing_keys,
                         "duplicate_key_rows": duplicate_rows,
                         "exact_duplicate_rows": len(parsed) - len({tuple(sorted(r.items())) for r in parsed})})
        for field in headers[name]:
            typ = "INTEGER" if field in INTEGER_FIELDS else "REAL" if field in REAL_FIELDS else "TEXT"
            states = Counter(_number(r[field], field)[1] if typ != "TEXT"
                             else "missing" if not r[field].strip() else "valid" for r in parsed)
            columns.append({"table": name, "column": field, "declared_analytical_type": typ,
                            "physical_source_type": "CSV text", "n": len(parsed),
                            "missing_n": states["missing"], "invalid_n": states["invalid"]})
    for name in manifests:
        path = database_dir / name
        if path.is_file():
            sources[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    relations: List[Dict[str, Any]] = []
    for child, field, parent, parent_key in RELATIONS:
        item: Dict[str, Any] = {"child": child, "field": field, "parent": parent, "parent_key": parent_key}
        child_fields, parent_fields = field.split("|"), parent_key.split("|")
        if (child not in rows or parent not in rows
                or any(f not in headers[child] for f in child_fields)
                or any(f not in headers[parent] for f in parent_fields)):
            item.update(status="unavailable", reason="table_or_join_key_not_retained")
            if rows.get(child):
                problems[child].append("unavailable_relation:" + field)
        else:
            occurrence_relation = field in {
                "fragment_id|evidence_id|run_id|source_provenance_id",
                "fragment_id|evidence_id|run_id",
            }
            parent_keys = [tuple(r[f].strip() if occurrence_relation else r[f] for f in parent_fields)
                           for r in rows[parent]]
            parent_counts = Counter(key for key in parent_keys if all(key))
            child_keys = [tuple(r[f].strip() if occurrence_relation else r[f] for f in child_fields)
                          for r in rows[child]]
            orphan = sum(all(k) and k not in parent_counts for k in child_keys)
            missing = sum(not all(k) for k in child_keys)
            joined = sum(parent_counts.get(k, 0) for k in child_keys)
            matched = sum(k in parent_counts for k in child_keys)
            item.update(status="invalid" if orphan or missing or joined != matched else "valid",
                        before_n=len(rows[child]), matched_child_n=matched,
                        inner_join_n=joined, left_join_n=joined + len(rows[child]) - matched,
                        orphan_n=orphan, missing_key_n=missing, excess_join_rows=joined - matched)
            if item["status"] == "invalid":
                problems[child].append("invalid_relation:" + field)
        relations.append(item)
    for fragment in rows.get("evidence_fragments", []):
        if fragment.get("source_field") not in {"title", "subject_terms", "abstract", "full_text"}:
            problems["evidence_fragments"].append("invalid_evidence_source_field")
        if not fragment.get("fragment_text", "").strip():
            problems["evidence_fragments"].append("missing_fragment_text")
    fragments_by_id = {r.get("fragment_id", ""): r for r in rows.get("evidence_fragments", [])}
    for signal in rows.get("semantic_signals", []):
        fragment = fragments_by_id.get(signal.get("fragment_id", ""), {})
        phrase = re.sub(r"\s+", " ", signal.get("matched_phrase", "")).strip()
        text = re.sub(r"\s+", " ", fragment.get("fragment_text", "")).strip()
        if not phrase or not text or not re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text, re.IGNORECASE):
            problems["semantic_signals"].append("invalid_fragment_phrase")
        context_text = signal.get("context_text", "")
        start = fragment.get("span_start_offset", "")
        end = fragment.get("span_end_offset", "")
        normalized_context = re.sub(r"\s+", " ", context_text).strip().lower()
        context_hash = hashlib.sha256(normalized_context.encode("utf-8")).hexdigest() if normalized_context else ""
        if (not re.fullmatch(r"[+-]?\d+", start) or not re.fullmatch(r"[+-]?\d+", end)
                or not 0 <= int(start) <= int(end) <= len(context_text)
                or context_text[int(start):int(end)] != fragment.get("fragment_text", "")
                or context_hash != fragment.get("surface_text_hash", "")):
            problems["semantic_signals"].append("invalid_fragment_context")
    for signal in rows.get("competence_demand_signals", []):
        scope = signal.get("semantic_scope", "").strip().lower().split("+")
        if any(part.strip() not in {"title", "subject", "subject_terms", "abstract", "full_text"}
               for part in scope):
            problems["competence_demand_signals"].append("invalid_semantic_scope")
    # Propagate invalid ancestry without counting joined rows as new observations.
    for _ in range(len(KEYS)):
        changed = False
        for child, field, parent, _key in RELATIONS:
            reason = "invalid_parent:" + parent
            if rows.get(child) and problems[parent] and reason not in problems[child]:
                problems[child].append(reason)
                changed = True
        if not changed:
            break
    decisions = {r.get("validation_decision_id", ""): r for r in rows.get("validation_decisions", [])}
    inactive_ids = {r.get("superseded_validation_decision_id") for r in decisions.values()
                    if r.get("superseded_validation_decision_id")}
    for key, decision in decisions.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,127}", decision.get("reviewer", "")):
            problems["validation_decisions"].append("invalid_reviewer_identifier")
        if not decision.get("decision_reason", "").strip():
            problems["validation_decisions"].append("missing_decision_reason")
        if not decision_content_hash_matches(decision):
            problems["validation_decisions"].append("invalid_decision_content_sha256")
        previous_id = decision.get("superseded_validation_decision_id")
        if previous_id:
            previous = decisions.get(previous_id, {})
            if not previous or previous.get("target_candidate_id") != decision.get("target_candidate_id"):
                problems["validation_decisions"].append("invalid_supersession_reference")
            try:
                if datetime.fromisoformat(decision["decision_at_utc"].replace("Z", "+00:00")) <= datetime.fromisoformat(
                    previous["decision_at_utc"].replace("Z", "+00:00")
                ):
                    problems["validation_decisions"].append("invalid_supersession_order")
            except (ValueError, TypeError, KeyError):
                problems["validation_decisions"].append("unavailable_supersession_chronology")
        visited = set()
        cursor = key
        while cursor in decisions:
            if cursor in visited:
                problems["validation_decisions"].append("cyclic_supersession")
                break
            visited.add(cursor)
            cursor = decisions[cursor].get("superseded_validation_decision_id", "")
    decisions = {key: row for key, row in decisions.items() if key not in inactive_ids}
    active_counts = Counter(r.get("target_candidate_id") for r in decisions.values())
    if any(n > 1 for n in active_counts.values()):
        problems["validation_decisions"].append("multiple_active_decisions")
    candidates = {r.get("candidate_id", ""): r for r in rows.get("competence_candidates", [])}
    fragments = {
        r.get("fragment_id", ""): r
        for r in rows.get("evidence_fragments", [])
        if r.get("fragment_id")
    }
    fragment_evidence = {key: row.get("evidence_id", "") for key, row in fragments.items()}
    signal_lineage = {
        (r.get("signal_id", ""), r.get("fragment_id", ""), r.get("evidence_id", ""))
        for r in rows.get("semantic_signals", [])
    }

    def decision_evidence_ids(decision: Mapping[str, Any]) -> set[str]:
        return {
            value.strip()
            for value in re.split(r"[|;,]", decision.get("evidence_ids", ""))
            if value.strip()
        }

    def decision_snapshot_is_valid(
        decision: Mapping[str, Any],
        candidate: Mapping[str, Any],
    ) -> bool:
        decision_fragments = {
            value.strip()
            for value in re.split(r"[|;,]", decision.get("fragment_ids", ""))
            if value.strip()
        }
        candidate_fragments = {
            value.strip()
            for value in re.split(
                r"[|;,]",
                candidate.get("fragment_ids", "") or candidate.get("fragment_id", ""),
            )
            if value.strip()
        }
        if not decision_fragments or not decision_fragments <= candidate_fragments:
            return False
        if any(fragment_id not in fragment_evidence for fragment_id in decision_fragments):
            return False
        if any(
            (candidate.get("signal_id", ""), fragment_id, candidate.get("evidence_id", ""))
            not in signal_lineage
            for fragment_id in decision_fragments
        ):
            return False
        provenance_ids = {
            value.strip()
            for value in re.split(r"[|;,]", decision.get("source_provenance_ids", ""))
            if value.strip()
        }
        reviewed_provenance = {
            fragments[fragment_id].get("source_provenance_id", "").strip()
            for fragment_id in decision_fragments
        }
        if not provenance_ids or "" in reviewed_provenance or provenance_ids != reviewed_provenance:
            return False
        try:
            decision_at = datetime.fromisoformat(decision.get("decision_at_utc", "").replace("Z", "+00:00"))
            retrieved_at = [
                datetime.fromisoformat(fragments[fragment_id].get("source_retrieved_at_utc", "").replace("Z", "+00:00"))
                for fragment_id in decision_fragments
            ]
            if decision_at.utcoffset() != timedelta(0) or any(
                timestamp.utcoffset() != timedelta(0) or timestamp > decision_at
                for timestamp in retrieved_at
            ):
                return False
        except ValueError:
            return False
        reviewed_evidence = {
            fragment_evidence[fragment_id] for fragment_id in decision_fragments
        }
        return reviewed_evidence == decision_evidence_ids(decision)

    evidence_by_id = {r.get("evidence_id", ""): r for r in rows.get("evidence_records", [])}
    accepted_canonical = set()
    for r in rows.get("canonical_competences", []):
        candidate = candidates.get(r.get("source_candidate_id", ""), {})
        decision = decisions.get(r.get("validation_decision_id", ""), {})
        reviewed_evidence = decision_evidence_ids(decision)
        candidate_evidence = str(candidate.get("evidence_id", "")).strip()
        preferred_label = r.get("preferred_label", "").strip()
        source_title = evidence_by_id.get(candidate_evidence, {}).get("canonical_title", "")
        label_allowed, _ = canonical_label_is_allowed(preferred_label, retained_source_titles=(source_title,))
        if (r.get("validation_status") == "accepted" and r.get("provenance_guard_status") == "passed"
                and not problems["validation_decisions"] and decision.get("decision_status") == "accepted"
                and decision.get("target_candidate_id") == r.get("source_candidate_id")
                and decision_snapshot_is_valid(decision, candidate)
                and candidate_evidence and reviewed_evidence == {candidate_evidence}
                and preferred_label and label_allowed
                and normalize_canonical_label(preferred_label).lower()
                == normalize_canonical_label(decision.get("canonical_label")).lower()):
            accepted_canonical.add(r.get("canonical_competence_id"))
        else:
            problems["canonical_competences"].append("unverified_canonical_validation")
    canonicals = {r.get("canonical_competence_id", ""): r for r in rows.get("canonical_competences", [])}
    semantic_rows = rows.get("semantic_signals", [])
    for r in rows.get("sector_competence_assignments", []):
        candidate_id = r.get("source_candidate_id", "")
        candidate = candidates.get(candidate_id, {})
        decision = decisions.get(r.get("validation_decision_id", ""), {})
        canonical = canonicals.get(r.get("canonical_competence_id", ""), {})
        decision_fragments = {value.strip() for value in re.split(
            r"[|;,]", decision.get("fragment_ids", "")) if value.strip()}
        reviewed_fragments = decision_fragments
        contexts = {(signal.get("sector"), signal.get("axis_group"), signal.get("axis_code"))
                    for signal in semantic_rows if signal.get("signal_id") == candidate.get("signal_id")
                    and signal.get("fragment_id") in reviewed_fragments}
        context = (r.get("sector"), r.get("axis_group"), r.get("axis_code"))
        evidence_ids = {value.strip() for value in re.split(r"[|;,]", r.get("evidence_ids", "")) if value.strip()}
        reviewed_evidence = decision_evidence_ids(decision)
        if (r.get("canonical_competence_id") not in accepted_canonical
                or decision.get("decision_status") != "accepted"
                or not candidate or problems["competence_candidates"]
                or not canonical.get("preferred_label", "").strip()
                or normalize_canonical_label(canonical.get("preferred_label")).lower()
                != normalize_canonical_label(decision.get("canonical_label")).lower()
                or context not in contexts or r.get("sector") not in sectors
                or r.get("axis_group") not in AXES or AXES.get(r.get("axis_group", "")) != r.get("axis_code")
                or decision.get("target_candidate_id") != candidate_id
                or not decision_snapshot_is_valid(decision, candidate)
                or reviewed_evidence != {candidate.get("evidence_id", "")}
                or evidence_ids != {candidate.get("evidence_id", "")}
                or problems["canonical_competences"] or problems["validation_decisions"]):
            problems["sector_competence_assignments"].append("unverified_assignment_validation")
    modern = "semantic_signals" in rows or source_version.startswith("2.")
    signal_table = "semantic_signals" if modern else "competence_demand_signals"
    evidence = {r["evidence_id"]: r for r in rows.get("evidence_records", []) if r.get("evidence_id")}
    signals = rows.get(signal_table, [])
    dimension_fields = ("sector", "axis_group", "evidence_id", "axis_code") if modern else (
        "sector", "axis_group", "evidence_id")
    complete_dimensions = all(f in headers.get(signal_table, []) for f in dimension_fields)
    missing_dimensions = sum(not r.get("sector", "").strip() or not r.get("axis_group", "").strip() for r in signals)
    invalid_dimensions = sum(bool(r.get("sector", "").strip()) and r["sector"] not in sectors or
                             bool(r.get("axis_group", "").strip()) and r["axis_group"] not in AXES or
                             ("axis_code" in r and (bool(r.get("axis_group", "").strip()) or
                                                    bool(r.get("axis_code", "").strip()))
                              and r.get("axis_code") != AXES.get(r.get("axis_group", "")))
                             for r in signals)
    eligible = [r for r in signals if r.get("evidence_id") in evidence
                and r.get("sector") in sectors and r.get("axis_group") in AXES
                and r.get("manual_review_status") != "rejected"]
    reasons = list(problems["evidence_records"] + problems[signal_table])
    if "evidence_records" not in rows or signal_table not in rows:
        reasons.append("source_not_retained")
    if not complete_dimensions:
        reasons.append("dimension_columns_unavailable")
    if invalid_dimensions:
        reasons.append("unknown_sector_or_axis")
    if not sectors:
        reasons.append("protocol_sectors_unavailable")
    if not run_id:
        reasons.append("missing_or_inconsistent_current_run_id")
    if reasons:
        eligible = []
    assignments = sorted({(r["evidence_id"], r["sector"], r["axis_group"]) for r in eligible})
    evidence_facts = [{"evidence_id": key,
                       "year": _number(r.get("year", ""), "year")[0],
                       "year_status": _number(r.get("year", ""), "year")[1]}
                      for key, r in sorted(evidence.items())]
    signal_facts = [{"signal_id": r["signal_id"], "fragment_id": r.get("fragment_id", ""),
                     "evidence_id": r["evidence_id"],
                     "sector": r["sector"], "axis_group": r["axis_group"],
                     "confidence_score": _number(r.get("confidence_score", ""), "confidence_score")[0],
                     "confidence_status": _number(r.get("confidence_score", ""), "confidence_score")[1]}
                    for r in sorted(eligible, key=lambda r: (r["signal_id"], r.get("fragment_id", "")))]
    assignment_facts = [{"evidence_id": e, "sector": s, "axis_group": a} for e, s, a in assignments]
    units: List[Dict[str, Any]] = []
    definitions: List[Dict[str, Any]] = []

    def unit(metric: str, source: str, grain: str, value: Optional[int], reason: str = "",
             missing: Optional[int] = 0, missing_reason: str = "") -> None:
        """Append a count and its metric contract with explicit availability."""
        units.append(dict(zip(UNIT_COLUMNS, (
            metric, grain, value, value, missing, missing_reason,
            "computable" if value is not None else "not_computable", reason, source, run_id,
        ))))
        definitions.append(dict(zip(METRIC_COLUMNS, (
            metric, grain, "count of retained distinct unit identifiers", "not_applicable_count",
            "retained cumulative snapshot; not the entire literature", "retained counted units",
            "missing required identifiers in retained rows; absent universe is unknown", reason,
            "COUNT(DISTINCT governed identifier)", source, run_id,
        ))))

    table_units = [
        ("unique_evidence", "evidence_records", "canonical evidence record"),
        ("provider_query_occurrences", "evidence_occurrences", "provider-query occurrence"),
        ("evidence_fragments", "evidence_fragments", "retained evidence fragment"),
        ("semantic_signals", signal_table, "semantic signal"),
        ("competence_candidates", "competence_candidates", "competence candidate"),
        ("validated_canonical_competences", "canonical_competences", "accepted canonical competence"),
        ("validated_sector_assignments", "sector_competence_assignments", "canonical competence-sector-axis assignment"),
        ("legacy_demand_aggregates", "derived_competence_demands", "screening aggregate; not validated competence"),
        ("credential_design_candidates", "credential_translation_eqf4_7", "credential-design candidate"),
        ("learning_outcome_candidates", "learning_outcomes", "learning-outcome candidate"),
    ]
    for metric, table, grain in table_units:
        issue = "source_not_retained" if table not in rows else "|".join(sorted(set(problems[table])))
        counted = rows.get(table, [])
        if table == "canonical_competences":
            counted = [r for r in counted if r.get("validation_status") == "accepted"
                       and r.get("provenance_guard_status") == "passed"]
        fields: Tuple[str, ...] = (KEYS[table], "fragment_id") if table == "semantic_signals" else (KEYS[table],)
        if table == "sector_competence_assignments":
            fields = ("canonical_competence_id", "sector", "axis_group")
        if metric == "provider_query_occurrences":
            issue = (
                issue + "|query_identity_not_retained"
                if issue else "query_identity_not_retained"
            )
        value = None if issue else len({tuple(r[f] for f in fields) for r in counted})
        unit(metric, table + ".csv", grain, value, issue,
             None if table not in rows else sum(any(not r.get(f, "").strip() for f in fields) for r in rows[table]),
             "population_not_retained" if table not in rows else "")
        definitions[-1].update(
            numerator="distinct " + ", ".join(fields),
            formula="COUNT(DISTINCT (" + ", ".join(fields) + "))",
            exclusions=("requires accepted decision and passed provenance guard; invalid ancestry suppresses count"
                        if metric.startswith("validated_") else "invalid keys or relations suppress count"),
        )
    categories = {r["signal_type"] for r in signals if r.get("signal_type")}
    category_available = signal_table in rows and "signal_type" in headers.get(signal_table, [])
    unit("signal_categories", signal_table + ".csv", "signal type", len(categories) if category_available else None,
         "" if category_available else "source_or_field_not_retained", None,
         "missing signal rows cannot identify the number of missing distinct categories")
    unit("validated_supply_mappings", "independently validated supply registry", "validated supply mapping", None,
         "no_row_level_supply_registry_consumed; credentials are proposals", None, "population_not_retained")
    unit("screening_evidence_assignments", signal_table + ".csv", "distinct evidence-sector-axis association",
         None if reasons else len(assignments), "|".join(sorted(set(reasons))),
         None if not complete_dimensions else missing_dimensions,
         "missing dimensions counted at signal-row grain, not unknown distinct associations")
    unit("evidence_with_screening_assignment", signal_table + ".csv", "unique evidence with eligible semantic signal",
         None if reasons else len({e for e, _, _ in assignments}), "|".join(sorted(set(reasons))), None,
         "source-wide unobserved semantic coverage cannot be measured")
    for definition in definitions:
        if definition["metric_id"] in {"screening_evidence_assignments", "evidence_with_screening_assignment"}:
            definition.update(
                numerator=("distinct evidence_id, sector, axis_group" if definition["metric_id"] ==
                           "screening_evidence_assignments" else "distinct evidence_id"),
                eligible_population="retained signals with valid dimensions and evidence reference; non-rejected",
                formula="COUNT(DISTINCT eligible " + definition["observational_unit"] + ")",
                exclusions="rejected signals and missing dimensions; structural errors suppress result",
                missing_n_definition="global signal rows lacking dimensions; distinct missing units unknown",
            )
    grand = len(assignments)
    cells: List[Dict[str, Any]] = []
    pairs = [(s, a) for s in sectors for a in AXES] + [(s, "ALL") for s in sectors]
    pairs += [("ALL", a) for a in AXES] + [("ALL", "ALL")]
    for sector, axis in pairs:
        selected = [(e, s, a) for e, s, a in assignments
                    if (sector == "ALL" or s == sector) and (axis == "ALL" or a == axis)]
        count = len(selected)
        row_n = sum(sector == "ALL" or s == sector for _, s, _ in assignments)
        col_n = sum(axis == "ALL" or a == axis for _, _, a in assignments)
        status = "not_computable" if reasons or grand == 0 else "computable"
        cells.append(dict(zip(CELL_COLUMNS, (
            sector, axis, AXES.get(axis, ""), "total" if "ALL" in (sector, axis) else "cell",
            "distinct evidence-sector-axis association", None if reasons else count,
            None if reasons else len({e for e, _, _ in selected}),
            None if reasons else row_n, None if reasons else col_n, None if reasons else grand,
            round(100 * count / row_n, 6) if row_n and not reasons else None,
            round(100 * count / col_n, 6) if col_n and not reasons else None,
            round(100 * count / grand, 6) if grand and not reasons else None,
            None if not complete_dimensions else missing_dimensions, len(signals) - len(eligible),
            status, "|".join(sorted(set(reasons))) if reasons else "zero_denominator" if not grand else
            "zero_row_denominator" if not row_n else "zero_column_denominator" if not col_n else "",
            "small_cell_n_lt_5" if count < 5 and not reasons else "", run_id,
        ))))
    for metric, denominator in (("row_pct", "sector marginal association count"),
                                ("column_pct", "axis marginal association count"),
                                ("total_pct", "grand association count")):
        definitions.append(dict(zip(METRIC_COLUMNS, (
            metric, "distinct evidence-sector-axis association", "cell assignment_count", denominator,
            "retained semantic signals with valid evidence link and both dimensions; non-rejected",
            "grand number of distinct evidence/sector/axis tuples", "signal rows lacking sector or axis",
            "rejected signals; missing dimensions; structural errors suppress table",
            "100 * numerator / denominator; NULL if denominator=0",
            signal_table + ".csv; evidence_records.csv", run_id,
        ))))
    return {
        "schema_version": VERSION, "run_id": run_id, "source_schema_version": source_version,
        "scope": "retained cumulative snapshot; screening evidence associations, not validated capabilities",
        "protocol_sha256": hashlib.sha256(protocol_path.read_bytes()).hexdigest(),
        "sources_sha256": sources, "unit_reconciliation": units, "sector_qmbd": cells,
        "metric_contract": definitions,
        "audit": {"tables": profiles, "columns": columns, "relations": relations,
                  "table_blockers": sorted(set(reasons)), "missing_dimension_signal_n": missing_dimensions,
                  "validation_ledger_problems": sorted(set(problems["validation_decisions"])),
                  "invalid_dimension_signal_n": invalid_dimensions,
                  "duplicate_associations_collapsed": len(eligible) - len(assignments),
                  "source_unit_warning": "run_id identifies the cumulative snapshot, not a filter on source run_id"},
        "evidence_facts": evidence_facts, "signal_facts": signal_facts, "assignment_facts": assignment_facts,
    }


def _cell(value: Any) -> str:
    """Render NULL as an empty field while preserving observed zero."""
    return "" if value is None else str(value)


def _csv(rows: List[Dict[str, Any]], fields: Tuple[str, ...]) -> str:
    """Serialize rows in contract field order with stable line endings."""
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def render_publication_tables(model: Dict[str, Any]) -> str:
    """Render visible values from the same rows exported to CSV/JSON/SQLite."""
    text = ('<section id="publication-tables-v1"><h2>Observational unit reconciliation and sector × QMBD</h2>'
            '<p>Counts describe retained screening evidence. A source may contribute to several cells. '
            'Unique-source totals are recomputed, not summed across overlapping groups. '
            'Percentages use association counts. Missing values and unavailable results are not zero. '
            'Small-cell warning: fewer than 5 associations; descriptive threshold, not a significance test. '
            'missing_n counts signal rows lacking dimensions, not missing distinct associations. '
            'The snapshot includes source history; its run ID is not a source-run filter.</p>')
    for label, key, fields in (("Unit reconciliation", "unit_reconciliation", UNIT_COLUMNS),
                               ("Sector × QMBD", "sector_qmbd", CELL_COLUMNS)):
        text += '<h3>' + label + '</h3><table data-publication-table="' + key + '"><thead><tr>'
        text += ''.join('<th>' + f + '</th>' for f in fields) + '</tr></thead><tbody>'
        for row in model[key]:
            text += '<tr>' + ''.join('<td>' + html.escape(_cell(row[f])) + '</td>' for f in fields) + '</tr>'
        text += '</tbody></table>'
    return text + '</section>'


def publication_artifacts(model: Dict[str, Any]) -> Dict[str, bytes]:
    """Pure, deterministic projections; never modify retained input artifacts."""
    return {
        "publication_tables.json": _json(model).encode(),
        "publication_data_audit.json": _json(model["audit"]).encode(),
        "unit_reconciliation.csv": _csv(model["unit_reconciliation"], UNIT_COLUMNS).encode(),
        "sector_qmbd_publication.csv": _csv(model["sector_qmbd"], CELL_COLUMNS).encode(),
        "publication_metric_contract.csv": _csv(model["metric_contract"], METRIC_COLUMNS).encode(),
        "publication_tables.html": ("<!doctype html><html lang=\"en\"><meta charset=\"utf-8\">"
                                    "<title>Publication tables</title><body>" + render_publication_tables(model)
                                    + "</body></html>\n").encode(),
    }


def write_publication_tables(model: Dict[str, Any], output: Path) -> None:
    """Materialize the deterministic sidecars from an already calculated model."""
    output.mkdir(parents=True, exist_ok=True)
    for name, data in publication_artifacts(model).items():
        (output / name).write_bytes(data)


def add_publication_sqlite(conn: sqlite3.Connection, model: Dict[str, Any]) -> None:
    """Add versioned typed tables alongside untouched legacy TEXT projections."""
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript('''
CREATE TABLE analysis_metadata_v1 (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE analysis_evidence_v1 (evidence_id TEXT NOT NULL PRIMARY KEY,
 year INTEGER CHECK(year IS NULL OR typeof(year)='integer'),
 year_status TEXT NOT NULL CHECK(year_status IN ('valid','missing','invalid')));
CREATE TABLE analysis_signals_v1 (signal_id TEXT NOT NULL, fragment_id TEXT NOT NULL,
 evidence_id TEXT NOT NULL REFERENCES analysis_evidence_v1(evidence_id),
 sector TEXT NOT NULL, axis_group TEXT NOT NULL CHECK(axis_group IN ('MARINE','MARITIME','OCEANIC','HYDRONIZATION')),
 confidence_score REAL CHECK(confidence_score IS NULL OR
 (typeof(confidence_score)='real' AND confidence_score BETWEEN 0 AND 1)),
 confidence_status TEXT NOT NULL CHECK(confidence_status IN ('valid','missing','invalid')),
 PRIMARY KEY(signal_id, fragment_id));
CREATE TABLE analysis_assignments_v1 (
 evidence_id TEXT NOT NULL REFERENCES analysis_evidence_v1(evidence_id),
 sector TEXT NOT NULL, axis_group TEXT NOT NULL CHECK(axis_group IN ('MARINE','MARITIME','OCEANIC','HYDRONIZATION')),
 PRIMARY KEY(evidence_id, sector, axis_group));
''')
    meta = {k: model[k] for k in ("schema_version", "run_id", "source_schema_version", "scope", "protocol_sha256")}
    meta.update({"sources_sha256": _json(model["sources_sha256"]), "audit": _json(model["audit"])})
    conn.executemany("INSERT INTO analysis_metadata_v1 VALUES (?,?)", sorted(meta.items()))
    fact_fields = {
        "evidence": ("evidence_id", "year", "year_status"),
        "signals": ("signal_id", "fragment_id", "evidence_id", "sector", "axis_group",
                    "confidence_score", "confidence_status"),
        "assignments": ("evidence_id", "sector", "axis_group"),
    }
    for table, fields in fact_fields.items():
        key = {"evidence": "evidence_facts", "signals": "signal_facts", "assignments": "assignment_facts"}[table]
        conn.executemany(
            f"INSERT INTO analysis_{table}_v1 ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})",
            [tuple(row[field] for field in fields) for row in model[key]],
        )
    int_fields = {"value", "n", "missing_n", "assignment_count", "unique_evidence_n", "row_denominator",
                  "column_denominator", "grand_denominator", "excluded_signal_n"}
    for key, fields in (("unit_reconciliation", UNIT_COLUMNS),
                        ("sector_qmbd", CELL_COLUMNS), ("metric_contract", METRIC_COLUMNS)):
        declarations = ','.join(f'"{f}" ' + ("INTEGER" if f in int_fields else "REAL" if f.endswith("_pct") else "TEXT")
                                for f in fields)
        primary = "sector,axis_group" if key == "sector_qmbd" else "metric_id"
        conn.execute(f'CREATE TABLE analysis_{key}_v1 ({declarations}, PRIMARY KEY({primary}))')
        conn.executemany(f'INSERT INTO analysis_{key}_v1 VALUES ({",".join("?" for _ in fields)})',
                         [tuple(row[f] for f in fields) for row in model[key]])
    if conn.execute("PRAGMA foreign_key_check").fetchall():
        raise ValueError("Publication SQLite foreign-key violation")


def validate_publication_outputs(model: Dict[str, Any], output: Path,
                                 conn: Optional[sqlite3.Connection] = None) -> None:
    """Reject stale or divergent projections, including visible HTML values."""
    for name, expected in publication_artifacts(model).items():
        if not (output / name).is_file() or (output / name).read_bytes() != expected:
            raise ValueError("publication_projection_mismatch:" + name)
    report = output / "morskamary_statistical_report.html"
    if report.is_file() and render_publication_tables(model) not in report.read_text(encoding="utf-8"):
        raise ValueError("publication_projection_mismatch:main_html")
    if conn is not None:
        validate_publication_sqlite(model, conn)


def validate_publication_sqlite(model: Dict[str, Any], conn: sqlite3.Connection) -> None:
    """Check facts, metadata and summaries in the actual SQLite projection."""
    reference = sqlite3.connect(":memory:")
    try:
        add_publication_sqlite(reference, model)
        for table in ("metadata", "evidence", "signals", "assignments"):
            query = f"SELECT * FROM analysis_{table}_v1"
            if sorted(conn.execute(query).fetchall(), key=str) != sorted(reference.execute(query).fetchall(), key=str):
                raise ValueError("publication_projection_mismatch:sqlite:" + table)
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("publication_projection_mismatch:sqlite:foreign_keys")
    finally:
        reference.close()
    for key, fields in (("unit_reconciliation", UNIT_COLUMNS),
                        ("sector_qmbd", CELL_COLUMNS), ("metric_contract", METRIC_COLUMNS)):
        actual = conn.execute(f'SELECT {",".join(fields)} FROM analysis_{key}_v1').fetchall()
        expected_rows = [tuple(row[f] for f in fields) for row in model[key]]
        if sorted(actual, key=str) != sorted(expected_rows, key=str):
            raise ValueError("publication_projection_mismatch:sqlite:" + key)
