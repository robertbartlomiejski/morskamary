"""MOR-21 negative controls for grain, missingness, joins and projections."""
import csv
import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from src.scientific_sources.publication_tables import (
    add_publication_sqlite, build_publication_tables, publication_artifacts,
    render_publication_tables, validate_publication_outputs, write_publication_tables,
)
from src.scientific_sources.schema_v2_identity import make_decision_content_hash


def write_csv(path: Path, rows: list[dict], headers: list[str] | None = None) -> None:
    """Write a fixture CSV with explicit columns, including empty retained tables."""
    if path.name == 'evidence_fragments.csv' and rows:
        rows = [dict(row) for row in rows]
        for row in rows:
            row.setdefault('source_field', 'title')
            row.setdefault('source_provenance_id', 'provenance-fixture')
            row.setdefault('source_retrieved_at_utc', '2025-12-31T00:00:00Z')
            row.setdefault('source_field', 'abstract')
            row.setdefault('run_id', 'run-fixture')
            row.setdefault('fragment_text', 'Marine skill training')
            row.setdefault('span_start_offset', '0')
            row.setdefault('span_end_offset', '21')
            row.setdefault('surface_text_hash', hashlib.sha256(b'marine skill training').hexdigest())
    if path.name == 'semantic_signals.csv' and rows:
        rows = [dict(row) for row in rows]
        for row in rows:
            row.setdefault('run_id', 'run-fixture')
            row.setdefault('source_provenance_id', 'provenance-fixture')
            row.setdefault('matched_phrase', 'skill')
            row.setdefault('context_text', 'Marine skill training')
    if path.name == 'competence_candidates.csv' and rows:
        rows = [dict(row) for row in rows]
        for row in rows:
            row.setdefault('run_id', 'run-fixture')
    if path.name == 'competence_demand_signals.csv' and rows:
        rows = [dict(row) for row in rows]
        for row in rows:
            row.setdefault('semantic_scope', 'title')
    if path.name == 'validation_decisions.csv' and rows:
        rows = [dict(row) for row in rows]
        for row in rows:
            row.setdefault('decision_at_utc', '2026-01-01T00:00:00Z')
            row.setdefault('source_provenance_ids', 'provenance-fixture')
            row.setdefault('reviewer', 'reviewer-fixture')
            row.setdefault('decision_reason', 'Fixture acceptance.')
            if 'decision_content_sha256' not in row:
                row['decision_content_sha256'] = make_decision_content_hash(
                    validation_decision_id=row.get('validation_decision_id', ''),
                    decision_status=row.get('decision_status', ''),
                    target_candidate_id=row.get('target_candidate_id', ''),
                    canonical_label=row.get('canonical_label', ''),
                    reviewer_identifier=row.get('reviewer', ''),
                    decision_rationale=row.get('decision_reason', ''),
                    decision_at_utc=row.get('decision_at_utc', ''),
                    evidence_ids=row.get('evidence_ids', ''),
                    fragment_ids=row.get('fragment_ids', ''),
                    source_provenance_ids=row.get('source_provenance_ids', ''),
                    superseded_validation_decision_id=row.get('superseded_validation_decision_id', ''),
                )
    with path.open('w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=headers or list(rows[0]), lineterminator='\n')
        w.writeheader()
        w.writerows(rows)


def bundle(path: Path) -> Path:
    """Create a retained legacy fixture with overlapping evidence associations."""
    path.mkdir(exist_ok=True)
    (path / 'run_novelty_metrics.json').write_text(json.dumps({'current_run_id': 'snapshot-1'}))
    (path / 'cumulative_database_manifest.json').write_text(json.dumps({'schema_version': '1.0.0'}))
    write_csv(path / 'evidence_records.csv', [
        {'evidence_id': 'e1', 'year': '2020'}, {'evidence_id': 'e2', 'year': ''},
        {'evidence_id': 'e3', 'year': 'not_computable'},
    ])
    write_csv(path / 'competence_demand_signals.csv', [
        {'signal_id': 's1', 'evidence_id': 'e1', 'sector': 'blue_biotech', 'axis_group': 'MARINE',
         'signal_type': 'skill', 'confidence_score': '0.45', 'manual_review_status': 'review_required'},
        {'signal_id': 's2', 'evidence_id': 'e1', 'sector': 'blue_biotech', 'axis_group': 'MARINE',
         'signal_type': 'education', 'confidence_score': '', 'manual_review_status': 'review_required'},
        {'signal_id': 's3', 'evidence_id': 'e1', 'sector': 'desalination', 'axis_group': 'HYDRONIZATION',
         'signal_type': 'skill', 'confidence_score': 'broken', 'manual_review_status': 'review_required'},
        {'signal_id': 's4', 'evidence_id': 'e2', 'sector': 'blue_biotech', 'axis_group': 'MARINE',
         'signal_type': 'skill', 'confidence_score': '0.75', 'manual_review_status': 'review_required'},
    ])
    return path


def metric(model, name):
    """Select a governed reconciliation measure by its stable identifier."""
    return next(r for r in model['unit_reconciliation'] if r['metric_id'] == name)


def cell(model, sector, axis):
    """Select a sector/axis cell or recomputed margin."""
    return next(r for r in model['sector_qmbd'] if (r['sector'], r['axis_group']) == (sector, axis))


def test_multiple_signals_do_not_inflate_evidence_associations(tmp_path):
    """Verify multiple signals do not inflate evidence associations."""
    model = build_publication_tables(bundle(tmp_path))
    total = cell(model, 'ALL', 'ALL')
    assert total['assignment_count'] == 3
    assert total['unique_evidence_n'] == 2
    assert cell(model, 'blue_biotech', 'MARINE')['row_pct'] == 100
    assert cell(model, 'blue_biotech', 'MARINE')['total_pct'] == 66.666667
    assert sum(r['unique_evidence_n'] for r in model['sector_qmbd'] if r['row_kind'] == 'cell') == 3
    assert model['audit']['duplicate_associations_collapsed'] == 1
    assert metric(model, 'competence_candidates')['value'] is None
    assert metric(model, 'provider_query_occurrences')['missing_n'] is None


@pytest.mark.parametrize('snapshot', ['missing', 'blank', 'nonstring', 'conflicting'])
def test_missing_or_conflicting_snapshot_blocks_publication(tmp_path, snapshot):
    p = bundle(tmp_path)
    if snapshot == 'conflicting':
        (p / 'layer4_manifest.json').write_text(json.dumps({'current_run_id': 'other-run'}))
    else:
        (p / 'run_novelty_metrics.json').write_text(
            json.dumps({} if snapshot == 'missing' else
                       {'current_run_id': 123 if snapshot == 'nonstring' else '  '}))
    with pytest.raises(ValueError, match='missing_or_inconsistent_current_run_id'):
        build_publication_tables(p)
    out = tmp_path / 'publication'
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / 'scripts/build_publication_tables.py'),
         '--database-dir', str(p), '--output-dir', str(out)],
        capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert not (out / 'publication_tables.json').exists()


@pytest.mark.parametrize('damage', [
    'missing_start', 'bad_start', 'negative_start', 'reversed_offsets', 'past_end',
    'slice_mismatch', 'wrong_hash', 'missing_hash',
])
def test_fragment_context_integrity_blocks_publication_counts(tmp_path, damage):
    p = bundle(tmp_path)
    fragment = {'fragment_id': 'f', 'evidence_id': 'e1', 'fragment_text': 'skill',
                'span_start_offset': '7', 'span_end_offset': '12',
                'surface_text_hash': hashlib.sha256(b'marine skill training').hexdigest()}
    signal = {'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1',
              'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M',
              'context_text': 'Marine skill training', 'matched_phrase': 'skill'}
    write_csv(p / 'evidence_fragments.csv', [fragment])
    write_csv(p / 'semantic_signals.csv', [signal])
    assert metric(build_publication_tables(p), 'screening_evidence_assignments')['value'] == 1
    field, value = {
        'missing_start': ('span_start_offset', ''), 'bad_start': ('span_start_offset', '1.0'),
        'negative_start': ('span_start_offset', '-1'), 'reversed_offsets': ('span_start_offset', '13'),
        'past_end': ('span_end_offset', '22'), 'slice_mismatch': ('span_start_offset', '6'),
        'wrong_hash': ('surface_text_hash', 'wrong'), 'missing_hash': ('surface_text_hash', ''),
    }[damage]
    fragment[field] = value
    write_csv(p / 'evidence_fragments.csv', [fragment])
    model = build_publication_tables(p)
    assert metric(model, 'screening_evidence_assignments')['value'] is None
    assert 'invalid_fragment_context' in metric(model, 'semantic_signals')['reason']
    out = tmp_path / 'publication'
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / 'scripts/build_publication_tables.py'),
         '--database-dir', str(p), '--output-dir', str(out)],
        check=True, capture_output=True, text=True,
    )
    projection = json.loads((out / 'publication_tables.json').read_text(encoding='utf-8'))
    assert metric(projection, 'screening_evidence_assignments')['value'] is None


def test_zero_denominator_and_empty_retained_table_differ_from_absent(tmp_path):
    """Verify zero denominator and empty retained table differ from absent."""
    p = bundle(tmp_path)
    rows = list(csv.DictReader((p / 'competence_demand_signals.csv').open()))
    write_csv(p / 'competence_demand_signals.csv', [], list(rows[0]))
    m = build_publication_tables(p)
    assert metric(m, 'semantic_signals')['value'] == 0
    assert cell(m, 'ALL', 'ALL')['row_pct'] is None
    assert cell(m, 'ALL', 'ALL')['reason'] == 'zero_denominator'
    (p / 'competence_demand_signals.csv').unlink()
    assert metric(build_publication_tables(p), 'semantic_signals')['value'] is None


@pytest.mark.parametrize('bad', ['oops', 'NaN', 'Infinity', '-1', '1.5', 'not_computable', ''])
def test_invalid_or_missing_year_never_coerced_to_zero(tmp_path, bad):
    """Verify invalid or missing year never coerced to zero."""
    p = bundle(tmp_path)
    write_csv(p / 'evidence_records.csv', [{'evidence_id': 'e1', 'year': bad}])
    m = build_publication_tables(p)
    assert m['evidence_facts'][0]['year'] is None
    assert m['evidence_facts'][0]['year_status'] in ('missing', 'invalid')


def test_duplicate_parent_exposes_join_expansion_and_suppresses_table(tmp_path):
    """Verify duplicate parent exposes join expansion and suppresses table."""
    p = bundle(tmp_path)
    write_csv(p / 'evidence_records.csv', [{'evidence_id': 'e1'}, {'evidence_id': 'e1'}, {'evidence_id': 'e2'}])
    m = build_publication_tables(p)
    relation = next(r for r in m['audit']['relations'] if r['child'] == 'competence_demand_signals')
    assert relation['before_n'] == 4
    assert relation['inner_join_n'] == 7
    assert relation['excess_join_rows'] == 3
    assert cell(m, 'ALL', 'ALL')['assignment_count'] is None
    assert metric(m, 'unique_evidence')['value'] is None


def test_orphan_signal_suppresses_table_instead_of_publishing_incomplete_count(tmp_path):
    """Verify orphan signal suppresses table instead of publishing incomplete count."""
    p = bundle(tmp_path)
    write_csv(p / 'evidence_records.csv', [{'evidence_id': 'unrelated'}])
    m = build_publication_tables(p)
    assert cell(m, 'ALL', 'ALL')['status'] == 'not_computable'
    assert 'invalid_relation:evidence_id' in m['audit']['table_blockers']


def test_missing_dimensions_have_explicit_exclusion_and_missing_grain(tmp_path):
    """Verify missing dimensions have explicit exclusion and missing grain."""
    p = bundle(tmp_path)
    rows = list(csv.DictReader((p / 'competence_demand_signals.csv').open()))
    rows[0]['axis_group'] = ''
    rows[1]['manual_review_status'] = 'rejected'
    write_csv(p / 'competence_demand_signals.csv', rows)
    m = build_publication_tables(p)
    total = cell(m, 'ALL', 'ALL')
    assert total['assignment_count'] == 2
    assert total['missing_n'] == 1
    assert total['excluded_signal_n'] == 2


def test_unknown_axis_does_not_become_observed_zero(tmp_path):
    """Verify unknown axis does not become observed zero."""
    p = bundle(tmp_path)
    rows = list(csv.DictReader((p / 'competence_demand_signals.csv').open()))
    rows[0]['axis_group'] = 'TYPO'
    write_csv(p / 'competence_demand_signals.csv', rows)
    m = build_publication_tables(p)
    assert cell(m, 'ALL', 'ALL')['assignment_count'] is None


def test_modern_missing_signals_cannot_fall_back_to_legacy(tmp_path):
    """Verify modern missing signals cannot fall back to legacy."""
    p = bundle(tmp_path)
    (p / 'cumulative_database_manifest.json').write_text(json.dumps({'schema_version': '2.0.0'}))
    m = build_publication_tables(p)
    assert metric(m, 'semantic_signals')['value'] is None
    assert cell(m, 'ALL', 'ALL')['status'] == 'not_computable'


def test_typed_sqlite_preserves_nulls_and_explicit_relationships(tmp_path):
    """Verify typed sqlite preserves nulls and explicit relationships."""
    m = build_publication_tables(bundle(tmp_path))
    with sqlite3.connect(':memory:') as c:
        add_publication_sqlite(c, m)
        assert c.execute(
            "SELECT typeof(year),year FROM analysis_evidence_v1 WHERE evidence_id='e1'").fetchone() == ('integer', 2020)
        assert c.execute(
            "SELECT confidence_score,confidence_status FROM analysis_signals_v1 "
            "WHERE signal_id='s3'").fetchone() == (None, 'invalid')
        assert c.execute('PRAGMA foreign_key_check').fetchall() == []
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("INSERT INTO analysis_assignments_v1 VALUES ('absent', 'blue_biotech','MARINE')")
        assert c.execute("SELECT assignment_count,unique_evidence_n FROM analysis_sector_qmbd_v1 "
                         "WHERE sector='ALL' AND axis_group='ALL'").fetchone() == (3, 2)


@pytest.mark.parametrize('name', ['publication_tables.json', 'publication_data_audit.json',
                                  'unit_reconciliation.csv', 'sector_qmbd_publication.csv',
                                  'publication_metric_contract.csv', 'publication_tables.html'])
def test_cross_format_drift_rejected(tmp_path, name):
    """Verify cross format drift rejected."""
    p = bundle(tmp_path / 'input')
    out = tmp_path / 'report'
    m = build_publication_tables(p)
    write_publication_tables(m, out)
    validate_publication_outputs(m, out)
    (out / name).write_bytes((out / name).read_bytes() + b'tamper')
    with pytest.raises(ValueError, match='publication_projection_mismatch'):
        validate_publication_outputs(m, out)


def test_visible_html_and_sqlite_tampering_rejected(tmp_path):
    """Verify visible html and sqlite tampering rejected."""
    p = bundle(tmp_path / 'input')
    out = tmp_path / 'report'
    m = build_publication_tables(p)
    write_publication_tables(m, out)
    html_path = out / 'morskamary_statistical_report.html'
    html_path.write_text(render_publication_tables(m).replace('<td>66.666667</td>', '<td>99</td>'))
    with pytest.raises(ValueError, match='main_html'):
        validate_publication_outputs(m, out)
    html_path.unlink()
    with sqlite3.connect(':memory:') as conn:
        add_publication_sqlite(conn, m)
        validate_publication_outputs(m, out, conn)
        conn.execute("UPDATE analysis_sector_qmbd_v1 SET assignment_count=999 WHERE sector='ALL'")
        with pytest.raises(ValueError, match='sqlite'):
            validate_publication_outputs(m, out, conn)


def test_repeated_build_is_byte_identical_and_source_changes_detected(tmp_path):
    """Verify repeated build is byte identical and source changes detected."""
    p = bundle(tmp_path / 'input')
    out = tmp_path / 'output'
    first = build_publication_tables(p)
    second = build_publication_tables(p)
    assert publication_artifacts(first) == publication_artifacts(second)
    write_publication_tables(first, out)
    with (p / 'evidence_records.csv').open('a') as f:
        f.write('e4,2026\n')
    with pytest.raises(ValueError, match='publication_projection_mismatch'):
        validate_publication_outputs(build_publication_tables(p), out)


def test_composite_signal_key_preserves_two_fragments(tmp_path):
    """Verify composite signal key preserves two fragments."""
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [
        {'fragment_id': 'f1', 'evidence_id': 'e1'}, {'fragment_id': 'f2', 'evidence_id': 'e1'}])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 'same', 'fragment_id': f, 'evidence_id': 'e1', 'sector': 'blue_biotech',
         'axis_group': 'MARINE', 'axis_code': 'M'} for f in ('f1', 'f2')])
    m = build_publication_tables(p)
    assert metric(m, 'semantic_signals')['value'] == 2
    assert cell(m, 'ALL', 'ALL')['assignment_count'] == 1
    with sqlite3.connect(':memory:') as c:
        add_publication_sqlite(c, m)
        assert c.execute('SELECT count(*) FROM analysis_signals_v1').fetchone() == (2,)


def test_claimed_validation_without_backing_decision_is_unavailable(tmp_path):
    """Verify claimed validation without backing decision is unavailable."""
    p = bundle(tmp_path)
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'c1', 'source_candidate_id': 'absent', 'validation_decision_id': 'd1',
         'validation_status': 'accepted', 'provenance_guard_status': 'passed'}])
    m = build_publication_tables(p)
    assert metric(m, 'validated_canonical_competences')['value'] is None
    assert 'unverified_canonical_validation' in metric(m, 'validated_canonical_competences')['reason']


def test_sqlite_rejects_wrong_type_and_parity_covers_facts(tmp_path):
    """Verify sqlite rejects wrong type and parity covers facts."""
    m = build_publication_tables(bundle(tmp_path / 'input'))
    out = tmp_path / 'output'
    write_publication_tables(m, out)
    with sqlite3.connect(':memory:') as c:
        add_publication_sqlite(c, m)
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE analysis_evidence_v1 SET year='invalid'")
        c.execute("UPDATE analysis_evidence_v1 SET year=2019 WHERE evidence_id='e1'")
        with pytest.raises(ValueError, match='sqlite:evidence'):
            validate_publication_outputs(m, out, c)


def test_missing_parent_table_blocks_modern_signal_count(tmp_path):
    """Verify missing parent table blocks modern signal count."""
    p = bundle(tmp_path)
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1', 'sector': 'blue_biotech', 'axis_group': 'MARINE'}])
    m = build_publication_tables(p)
    assert metric(m, 'semantic_signals')['value'] is None
    assert cell(m, 'ALL', 'ALL')['assignment_count'] is None


def test_retained_protocol_binding_mismatch_is_rejected(tmp_path):
    """Verify retained protocol binding mismatch is rejected."""
    p = bundle(tmp_path)
    retained = p / 'retained_protocol/live_query_protocol.yml'
    retained.parent.mkdir()
    retained.write_bytes((Path(__file__).resolve().parents[1] / 'config/live_query_protocol.yml').read_bytes())
    (p / 'cumulative_database_manifest.json').write_text(json.dumps({
        'schema_version': '1.0.0', 'protocol_binding': {'protocol_sha256': 'wrong'}}))
    with pytest.raises(ValueError, match='protocol_binding_mismatch'):
        build_publication_tables(p)


def test_whitespace_missingness_agrees_with_column_audit(tmp_path):
    """Verify whitespace missingness agrees with column audit."""
    p = bundle(tmp_path)
    rows = list(csv.DictReader((p / 'competence_demand_signals.csv').open()))
    rows[0]['axis_group'] = '  '
    write_csv(p / 'competence_demand_signals.csv', rows)
    m = build_publication_tables(p)
    assert cell(m, 'ALL', 'ALL')['missing_n'] == 1
    assert cell(m, 'ALL', 'ALL')['assignment_count'] == 3
    rows[0]['signal_id'] = '  '
    write_csv(p / 'competence_demand_signals.csv', rows)
    m = build_publication_tables(p)
    assert metric(m, 'semantic_signals')['missing_n'] == 1
    assert metric(m, 'semantic_signals')['value'] is None


def test_mismatched_fragment_evidence_lineage_blocks_associations(tmp_path):
    """Verify mismatched fragment evidence lineage blocks associations."""
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [{'fragment_id': 'f', 'evidence_id': 'e2'}])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1', 'sector': 'blue_biotech', 'axis_group': 'MARINE'}])
    m = build_publication_tables(p)
    assert 'invalid_relation:fragment_id|evidence_id' in m['audit']['table_blockers']
    assert cell(m, 'ALL', 'ALL')['assignment_count'] is None
    assert metric(m, 'semantic_signals')['value'] is None


@pytest.mark.parametrize('field,value', [
    ('run_id', 'other-run'), ('source_provenance_id', 'other-source'),
    ('run_id', ''), ('source_provenance_id', ''), ('run_id', '  '),
])
def test_signal_occurrence_must_match_reviewed_fragment(tmp_path, field, value):
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [{'fragment_id': 'f', 'evidence_id': 'e1'}])
    signal = {'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1',
              'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M',
              'run_id': 'run-fixture', 'source_provenance_id': 'provenance-fixture'}
    write_csv(p / 'semantic_signals.csv', [signal])
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1'}])
    write_csv(p / 'validation_decisions.csv', [
        {'validation_decision_id': 'd', 'target_candidate_id': 'c', 'decision_status': 'accepted',
         'canonical_label': 'Marine skill', 'fragment_ids': 'f', 'evidence_ids': 'e1'}])
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'k', 'source_candidate_id': 'c', 'validation_decision_id': 'd',
         'validation_status': 'accepted', 'provenance_guard_status': 'passed', 'preferred_label': 'Marine skill'}])
    write_csv(p / 'sector_competence_assignments.csv', [
        {'assignment_id': 'a', 'canonical_competence_id': 'k', 'validation_decision_id': 'd',
         'source_candidate_id': 'c', 'evidence_ids': 'e1',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}])
    names = ('screening_evidence_assignments', 'validated_canonical_competences', 'validated_sector_assignments')
    assert [metric(build_publication_tables(p), n)['value'] for n in names] == [1, 1, 1]
    signal[field] = value
    write_csv(p / 'semantic_signals.csv', [signal])
    model = build_publication_tables(p)
    assert [metric(model, n)['value'] for n in names] == [None, None, None]
    assert 'invalid_relation:fragment_id|evidence_id|run_id|source_provenance_id' in model['audit']['table_blockers']
    out = tmp_path / 'occurrence-publication'
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / 'scripts/build_publication_tables.py'),
         '--database-dir', str(p), '--output-dir', str(out)],
        check=True, capture_output=True, text=True,
    )
    projection = json.loads((out / 'publication_tables.json').read_text(encoding='utf-8'))
    assert [metric(projection, n)['value'] for n in names] == [None, None, None]


@pytest.mark.parametrize('scope', ['source_query', 'title+source_query', '', 'unknown'])
def test_legacy_invalid_semantic_scope_blocks_associations(tmp_path, scope):
    p = bundle(tmp_path)
    with (p / 'competence_demand_signals.csv').open(encoding='utf-8', newline='') as f:
        signals = list(csv.DictReader(f))
    signals[0]['semantic_scope'] = 'title+subject+abstract+full_text'
    write_csv(p / 'competence_demand_signals.csv', signals)
    assert metric(build_publication_tables(p), 'screening_evidence_assignments')['value'] == 3
    signals[0]['semantic_scope'] = scope
    write_csv(p / 'competence_demand_signals.csv', signals)
    result = metric(build_publication_tables(p), 'screening_evidence_assignments')
    assert result['value'] is None
    assert 'invalid_semantic_scope' in result['reason']
    out = tmp_path / 'legacy-publication'
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / 'scripts/build_publication_tables.py'),
         '--database-dir', str(p), '--output-dir', str(out)],
        check=True, capture_output=True, text=True,
    )
    projection = json.loads((out / 'publication_tables.json').read_text(encoding='utf-8'))
    assert metric(projection, 'screening_evidence_assignments')['value'] is None


@pytest.mark.parametrize('damage', [
    'candidate_run', 'missing_candidate_run', 'empty_text', 'unrelated_text',
    'partial_word', 'empty_phrase',
])
def test_candidate_run_and_fragment_text_are_verified(tmp_path, damage):
    p = bundle(tmp_path)
    text = 'Marine  skill\ntraining'
    fragment = {'fragment_id': 'f', 'evidence_id': 'e1', 'fragment_text': text,
                'span_start_offset': '0', 'span_end_offset': str(len(text)),
                'surface_text_hash': hashlib.sha256(b'marine skill training').hexdigest()}
    signal = {'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1',
              'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M',
              'matched_phrase': 'SKILL training', 'context_text': text}
    candidate = {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f',
                 'evidence_id': 'e1', 'run_id': 'run-fixture'}
    write_csv(p / 'evidence_fragments.csv', [fragment])
    write_csv(p / 'semantic_signals.csv', [signal])
    write_csv(p / 'competence_candidates.csv', [candidate])
    write_csv(p / 'validation_decisions.csv', [
        {'validation_decision_id': 'd', 'target_candidate_id': 'c', 'decision_status': 'accepted',
         'canonical_label': 'Marine skill', 'fragment_ids': 'f', 'evidence_ids': 'e1'}])
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'k', 'source_candidate_id': 'c', 'validation_decision_id': 'd',
         'validation_status': 'accepted', 'provenance_guard_status': 'passed', 'preferred_label': 'Marine skill'}])
    write_csv(p / 'sector_competence_assignments.csv', [
        {'assignment_id': 'a', 'canonical_competence_id': 'k', 'validation_decision_id': 'd',
         'source_candidate_id': 'c', 'evidence_ids': 'e1',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}])
    names = ('screening_evidence_assignments', 'validated_canonical_competences', 'validated_sector_assignments')
    assert [metric(build_publication_tables(p), n)['value'] for n in names] == [1, 1, 1]
    if damage in ('candidate_run', 'missing_candidate_run'):
        candidate['run_id'] = 'other-run' if damage == 'candidate_run' else ' '
        write_csv(p / 'competence_candidates.csv', [candidate])
        expected = [1, None, None]
    else:
        if damage == 'empty_phrase':
            signal['matched_phrase'] = ''
            write_csv(p / 'semantic_signals.csv', [signal])
        else:
            fragment['fragment_text'] = {'empty_text': ' ', 'unrelated_text': 'Marine education',
                                         'partial_word': 'Marine upskill training'}[damage]
            write_csv(p / 'evidence_fragments.csv', [fragment])
        expected = [None, None, None]
    model = build_publication_tables(p)
    assert [metric(model, n)['value'] for n in names] == expected
    out = tmp_path / 'publication'
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / 'scripts/build_publication_tables.py'),
         '--database-dir', str(p), '--output-dir', str(out)],
        check=True, capture_output=True, text=True,
    )
    projection = json.loads((out / 'publication_tables.json').read_text(encoding='utf-8'))
    assert [metric(projection, n)['value'] for n in names] == expected


def test_candidate_cannot_reassign_signal_to_another_existing_source(tmp_path):
    """Verify candidate cannot reassign signal to another existing source."""
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [{'fragment_id': 'f', 'evidence_id': 'e1'}])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1', 'sector': 'blue_biotech',
         'axis_group': 'MARINE', 'axis_code': 'M'}])
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e2'}])
    m = build_publication_tables(p)
    assert metric(m, 'competence_candidates')['value'] is None
    assert 'invalid_relation:signal_id|fragment_id|evidence_id' in metric(m, 'competence_candidates')['reason']
    assert cell(m, 'ALL', 'ALL')['assignment_count'] == 1


@pytest.mark.parametrize('label,title', [
    ('Crossref: marine skill', 'Independent research'),
    ('Marine navigation training', 'Marine navigation training'),
    ('marine navigation training', 'Advanced marine navigation training methods'),
])
def test_invalid_canonical_label_suppresses_validated_counts(tmp_path, label, title):
    p = bundle(tmp_path)
    write_csv(p / 'evidence_records.csv', [{'evidence_id': 'e1', 'canonical_title': title}])
    write_csv(p / 'evidence_fragments.csv', [{'fragment_id': 'f', 'evidence_id': 'e1'}])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}])
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1'}])
    decision = {'validation_decision_id': 'd', 'target_candidate_id': 'c', 'decision_status': 'accepted',
                'canonical_label': 'Marine skill', 'fragment_ids': 'f', 'evidence_ids': 'e1'}
    canonical = {'canonical_competence_id': 'k', 'source_candidate_id': 'c', 'validation_decision_id': 'd',
                 'validation_status': 'accepted', 'provenance_guard_status': 'passed', 'preferred_label': 'Marine skill'}
    write_csv(p / 'validation_decisions.csv', [decision])
    write_csv(p / 'canonical_competences.csv', [canonical])
    write_csv(p / 'sector_competence_assignments.csv', [
        {'assignment_id': 'a', 'canonical_competence_id': 'k', 'validation_decision_id': 'd',
         'source_candidate_id': 'c', 'evidence_ids': 'e1', 'sector': 'blue_biotech',
         'axis_group': 'MARINE', 'axis_code': 'M'}])
    names = ('validated_canonical_competences', 'validated_sector_assignments')
    assert [metric(build_publication_tables(p), n)['value'] for n in names] == [1, 1]
    decision['canonical_label'] = label
    canonical['preferred_label'] = label
    write_csv(p / 'validation_decisions.csv', [decision])
    write_csv(p / 'canonical_competences.csv', [canonical])
    assert [metric(build_publication_tables(p), n)['value'] for n in names] == [None, None]


def test_modern_signal_requires_axis_code_column(tmp_path):
    p = bundle(tmp_path)
    assert metric(build_publication_tables(p), 'screening_evidence_assignments')['value'] == 3
    write_csv(p / 'evidence_fragments.csv', [{'fragment_id': 'f', 'evidence_id': 'e1'}])
    signal = {'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1',
              'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}
    write_csv(p / 'semantic_signals.csv', [signal])
    assert metric(build_publication_tables(p), 'screening_evidence_assignments')['value'] == 1
    del signal['axis_code']
    write_csv(p / 'semantic_signals.csv', [signal])
    result = metric(build_publication_tables(p), 'screening_evidence_assignments')
    assert result['value'] is None
    assert 'dimension_columns_unavailable' in result['reason']


def test_json_roundtrip_keeps_nonempty_sqlite_fact_columns(tmp_path):
    """Verify json roundtrip keeps nonempty sqlite fact columns."""
    model = build_publication_tables(bundle(tmp_path / 'input'))
    out = tmp_path / 'report'
    write_publication_tables(model, out)
    roundtripped = json.loads((out / 'publication_tables.json').read_text())
    with sqlite3.connect(':memory:') as conn:
        add_publication_sqlite(conn, roundtripped)
        validate_publication_outputs(model, out, conn)
        validate_publication_outputs(roundtripped, out, conn)


@pytest.mark.parametrize('code', ['', 'M'])
def test_empty_axis_pair_is_missing_but_unpaired_code_is_invalid(tmp_path, code):
    """Verify empty axis pair is missing but unpaired code is invalid."""
    p = bundle(tmp_path)
    rows = list(csv.DictReader((p / 'competence_demand_signals.csv').open()))
    for r in rows:
        r['axis_code'] = 'H' if r['axis_group'] == 'HYDRONIZATION' else 'M'
    rows[0].update(axis_group='', axis_code=code)
    write_csv(p / 'competence_demand_signals.csv', rows)
    m = build_publication_tables(p)
    assert cell(m, 'ALL', 'ALL')['missing_n'] == 1
    assert cell(m, 'ALL', 'ALL')['assignment_count'] == (None if code else 3)


def test_superseded_accepted_decision_cannot_validate_canonical_or_assignment(tmp_path):
    """Verify superseded accepted decision cannot validate canonical or assignment."""
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [{'fragment_id': 'f', 'evidence_id': 'e1'}])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}])
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1'}])
    decisions = [
        {'validation_decision_id': 'd1', 'target_candidate_id': 'c', 'decision_status': 'accepted',
         'canonical_label': 'Marine skill', 'fragment_ids': 'f', 'evidence_ids': 'e1',
         'superseded_validation_decision_id': '', 'decision_at_utc': '2026-01-01T00:00:00Z'}]
    write_csv(p / 'validation_decisions.csv', decisions)
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'k', 'source_candidate_id': 'c', 'validation_decision_id': 'd1',
         'validation_status': 'accepted', 'provenance_guard_status': 'passed', 'preferred_label': 'Marine skill'}])
    write_csv(p / 'sector_competence_assignments.csv', [
        {'assignment_id': 'a', 'canonical_competence_id': 'k', 'validation_decision_id': 'd1',
         'source_candidate_id': 'c', 'evidence_ids': 'e1',
                  'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}])
    before = build_publication_tables(p)
    assert metric(before, 'validated_canonical_competences')['value'] == 1
    assert metric(before, 'validated_sector_assignments')['value'] == 1
    decisions.append({'validation_decision_id': 'd2', 'target_candidate_id': 'c', 'decision_status': 'rejected',
                      'fragment_ids': 'f', 'evidence_ids': 'e1', 'superseded_validation_decision_id': 'd1',
                      'decision_at_utc': '2026-01-02T00:00:00Z'})
    write_csv(p / 'validation_decisions.csv', decisions)
    after = build_publication_tables(p)
    assert metric(after, 'validated_canonical_competences')['value'] is None
    assert metric(after, 'validated_sector_assignments')['value'] is None


@pytest.mark.parametrize('path', ['../outside.yml', '/tmp/outside.yml'])
def test_bound_protocol_cannot_escape_snapshot(tmp_path, path):
    """Verify bound protocol cannot escape snapshot."""
    p = bundle(tmp_path)
    (p / 'cumulative_database_manifest.json').write_text(json.dumps({
        'schema_version': '1.0.0', 'protocol_binding': {'retained_protocol_artifact': path}}))
    with pytest.raises(ValueError, match='protocol_binding_path_invalid'):
        build_publication_tables(p)


@pytest.mark.parametrize('retained_present,fallback_present', [(True, True), (True, False), (False, True), (False, False)])
def test_unbound_protocol_precedence(tmp_path, retained_present, fallback_present):
    """Unbound report and release callers must select the same retained protocol."""
    from src.scientific_sources.publication_tables import ROOT, resolve_publication_protocol
    p = bundle(tmp_path)
    retained = p / 'retained_protocol/live_query_protocol.yml'
    fallback = p / 'fallback.yml'
    fallback.write_text('sectors: {fallback_only: {}}')
    if retained_present:
        retained.parent.mkdir()
        retained.write_text('sectors: {blue_biotech: {}}')
    supplied = fallback if fallback_present else None
    expected = retained if retained_present else fallback if fallback_present else ROOT / 'config/live_query_protocol.yml'
    assert resolve_publication_protocol(p, supplied) == expected
    if retained_present:
        assert build_publication_tables(p, supplied) == build_publication_tables(p)


@pytest.mark.parametrize('candidate,evidence', [
    ('missing', 'e1'), ('c2', 'e2'), ('c', 'e2'), ('c', 'e1|e2'), ('', 'e1'), ('c', '')])
def test_assignment_requires_reviewed_candidate_and_exact_evidence(tmp_path, candidate, evidence):
    """Reject unsupported assignments while preserving a valid positive control."""
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [
        {'fragment_id': 'f', 'evidence_id': 'e1'}, {'fragment_id': 'f2', 'evidence_id': 'e2'}])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'},
        {'signal_id': 's2', 'fragment_id': 'f2', 'evidence_id': 'e2',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}])
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1'},
        {'candidate_id': 'c2', 'signal_id': 's2', 'fragment_id': 'f2', 'evidence_id': 'e2'}])
    write_csv(p / 'validation_decisions.csv', [
        {'validation_decision_id': 'd', 'target_candidate_id': 'c', 'decision_status': 'accepted',
         'canonical_label': 'Marine skill', 'fragment_ids': 'f', 'evidence_ids': 'e1'}])
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'k', 'source_candidate_id': 'c', 'validation_decision_id': 'd',
         'validation_status': 'accepted', 'provenance_guard_status': 'passed', 'preferred_label': 'Marine skill'}])
    assignment = {'assignment_id': 'a', 'canonical_competence_id': 'k', 'validation_decision_id': 'd',
                  'source_candidate_id': 'c', 'evidence_ids': 'e1',
                  'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}
    write_csv(p / 'sector_competence_assignments.csv', [assignment])
    assert metric(build_publication_tables(p), 'validated_sector_assignments')['value'] == 1
    assignment.update(source_candidate_id=candidate, evidence_ids=evidence)
    write_csv(p / 'sector_competence_assignments.csv', [assignment])
    result = metric(build_publication_tables(p), 'validated_sector_assignments')
    assert result['value'] is None
    assert result['status'] == 'not_computable'
    assert 'unverified_assignment_validation' in result['reason']


@pytest.mark.parametrize('damage', ['none', 'label', 'sector', 'axis', 'code', 'missing_context'])
def test_assignment_grain_and_reviewed_context(tmp_path, damage):
    """Two reviewed candidates support one tuple; incompatible context is blocked."""
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [
        {'fragment_id': 'f1', 'evidence_id': 'e1'}, {'fragment_id': 'f2', 'evidence_id': 'e2'}])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': f's{i}', 'fragment_id': f'f{i}', 'evidence_id': f'e{i}',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'} for i in (1, 2)])
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': f'c{i}', 'signal_id': f's{i}', 'fragment_id': f'f{i}', 'evidence_id': f'e{i}'} for i in (1, 2)])
    write_csv(p / 'validation_decisions.csv', [
        {'validation_decision_id': f'd{i}', 'target_candidate_id': f'c{i}', 'decision_status': 'accepted',
         'canonical_label': 'Other skill' if damage == 'label' and i == 2 else ' marine   skill ',
         'fragment_ids': f'f{i}', 'evidence_ids': f'e{i}'} for i in (1, 2)])
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'k', 'source_candidate_id': 'c1', 'validation_decision_id': 'd1',
         'validation_status': 'accepted', 'provenance_guard_status': 'passed', 'preferred_label': 'Marine skill'}])
    assignments = [
        {'assignment_id': f'a{i}', 'canonical_competence_id': 'k', 'validation_decision_id': f'd{i}',
         'source_candidate_id': f'c{i}', 'evidence_ids': f'e{i}', 'sector': 'blue_biotech',
         'axis_group': 'MARINE', 'axis_code': 'M'} for i in (1, 2)]
    changes = {'sector': {'sector': 'desalination'}, 'axis': {'axis_group': 'HYDRONIZATION', 'axis_code': 'H'},
               'code': {'axis_code': 'T'}, 'missing_context': {'sector': ''}}
    assignments[1].update(changes.get(damage, {}))
    write_csv(p / 'sector_competence_assignments.csv', assignments)
    model = build_publication_tables(p)
    result = metric(model, 'validated_sector_assignments')
    assert result['value'] == (1 if damage == 'none' else None)
    if damage == 'none':
        contract = next(r for r in model['metric_contract'] if r['metric_id'] == 'validated_sector_assignments')
        assert contract['formula'] == 'COUNT(DISTINCT (canonical_competence_id, sector, axis_group))'


def test_validated_canonical_requires_label_match_with_active_decision(tmp_path):
    """Canonical validation must preserve the reviewer's accepted label."""
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [
        {'fragment_id': 'f', 'evidence_id': 'e1'}])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}])
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1'}])
    write_csv(p / 'validation_decisions.csv', [
        {'validation_decision_id': 'd', 'target_candidate_id': 'c',
         'decision_status': 'accepted', 'canonical_label': 'Reviewed marine skill',
         'fragment_ids': 'f', 'evidence_ids': 'e1'}])
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'k', 'source_candidate_id': 'c',
         'validation_decision_id': 'd', 'validation_status': 'accepted',
         'provenance_guard_status': 'passed', 'preferred_label': 'Different skill'}])
    result = metric(build_publication_tables(p), 'validated_canonical_competences')
    assert result['value'] is None
    assert result['status'] == 'not_computable'
    assert 'unverified_canonical_validation' in result['reason']


def test_assignment_context_uses_immutable_decision_fragment_snapshot(tmp_path):
    """Post-review candidate fragments cannot expand a validated assignment context."""
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [
        {'fragment_id': 'f1', 'evidence_id': 'e1'},
        {'fragment_id': 'f2', 'evidence_id': 'e1'}])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': 'f1', 'evidence_id': 'e1',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'},
        {'signal_id': 's', 'fragment_id': 'f2', 'evidence_id': 'e1',
         'sector': 'desalination', 'axis_group': 'HYDRONIZATION', 'axis_code': 'H'}])
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f1',
         'fragment_ids': 'f1|f2', 'evidence_id': 'e1'}])
    write_csv(p / 'validation_decisions.csv', [
        {'validation_decision_id': 'd', 'target_candidate_id': 'c',
         'decision_status': 'accepted', 'canonical_label': 'Marine skill',
         'fragment_ids': 'f1', 'evidence_ids': 'e1'}])
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'k', 'source_candidate_id': 'c',
         'validation_decision_id': 'd', 'validation_status': 'accepted',
         'provenance_guard_status': 'passed', 'preferred_label': 'Marine skill'}])
    write_csv(p / 'sector_competence_assignments.csv', [
        {'assignment_id': 'a', 'canonical_competence_id': 'k',
         'validation_decision_id': 'd', 'source_candidate_id': 'c',
         'evidence_ids': 'e1', 'sector': 'desalination',
         'axis_group': 'HYDRONIZATION', 'axis_code': 'H'}])
    result = metric(build_publication_tables(p), 'validated_sector_assignments')
    assert result['value'] is None
    assert result['status'] == 'not_computable'
    assert 'unverified_assignment_validation' in result['reason']


def test_empty_decision_fragment_snapshot_cannot_fall_back_to_candidate(tmp_path):
    """An explicit empty reviewed snapshot must fail closed for validated contexts."""
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [
        {'fragment_id': 'f1', 'evidence_id': 'e1'},
        {'fragment_id': 'f2', 'evidence_id': 'e1'}])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': 'f1', 'evidence_id': 'e1',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'},
        {'signal_id': 's', 'fragment_id': 'f2', 'evidence_id': 'e1',
         'sector': 'desalination', 'axis_group': 'HYDRONIZATION', 'axis_code': 'H'}])
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f1',
         'fragment_ids': 'f1|f2', 'evidence_id': 'e1'}])
    write_csv(p / 'validation_decisions.csv', [
        {'validation_decision_id': 'd', 'target_candidate_id': 'c',
         'decision_status': 'accepted', 'canonical_label': 'Marine skill',
         'fragment_ids': '', 'evidence_ids': 'e1'}])
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'k', 'source_candidate_id': 'c',
         'validation_decision_id': 'd', 'validation_status': 'accepted',
         'provenance_guard_status': 'passed', 'preferred_label': 'Marine skill'}])
    write_csv(p / 'sector_competence_assignments.csv', [
        {'assignment_id': 'a', 'canonical_competence_id': 'k',
         'validation_decision_id': 'd', 'source_candidate_id': 'c',
         'evidence_ids': 'e1', 'sector': 'desalination',
         'axis_group': 'HYDRONIZATION', 'axis_code': 'H'}])
    result = metric(build_publication_tables(p), 'validated_sector_assignments')
    assert result['value'] is None
    assert result['status'] == 'not_computable'
    assert 'unverified_assignment_validation' in result['reason']


def test_missing_decision_fragment_snapshot_cannot_fall_back_to_candidate(tmp_path):
    """A missing reviewed snapshot cannot inherit mutable candidate fragments."""
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [
        {'fragment_id': 'f1', 'evidence_id': 'e1'}])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': 'f1', 'evidence_id': 'e1',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}])
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f1',
         'fragment_ids': 'f1', 'evidence_id': 'e1'}])
    write_csv(p / 'validation_decisions.csv', [
        {'validation_decision_id': 'd', 'target_candidate_id': 'c',
         'decision_status': 'accepted', 'canonical_label': 'Marine skill', 'evidence_ids': 'e1'}])
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'k', 'source_candidate_id': 'c',
         'validation_decision_id': 'd', 'validation_status': 'accepted',
         'provenance_guard_status': 'passed', 'preferred_label': 'Marine skill'}])
    write_csv(p / 'sector_competence_assignments.csv', [
        {'assignment_id': 'a', 'canonical_competence_id': 'k',
         'validation_decision_id': 'd', 'source_candidate_id': 'c',
         'evidence_ids': 'e1', 'sector': 'blue_biotech',
         'axis_group': 'MARINE', 'axis_code': 'M'}])
    result = metric(build_publication_tables(p), 'validated_sector_assignments')
    assert result['value'] is None
    assert result['status'] == 'not_computable'
    assert 'unverified_assignment_validation' in result['reason']


def test_canonical_rejects_decision_evidence_snapshot_mismatch(tmp_path):
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [
        {'fragment_id': 'f1', 'evidence_id': 'e1'},
        {'fragment_id': 'f2', 'evidence_id': 'e2'},
    ])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': 'f1', 'evidence_id': 'e1',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}])
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f1', 'evidence_id': 'e1'}])
    write_csv(p / 'validation_decisions.csv', [
        {'validation_decision_id': 'd', 'target_candidate_id': 'c',
         'decision_status': 'accepted', 'canonical_label': 'Marine skill',
         'fragment_ids': 'f1', 'evidence_ids': 'e2'}])
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'k', 'source_candidate_id': 'c',
         'validation_decision_id': 'd', 'validation_status': 'accepted',
         'provenance_guard_status': 'passed', 'preferred_label': 'Marine skill'}])
    write_csv(p / 'sector_competence_assignments.csv', [
        {'assignment_id': 'a', 'canonical_competence_id': 'k',
         'validation_decision_id': 'd', 'source_candidate_id': 'c',
         'evidence_ids': 'e1', 'sector': 'blue_biotech',
         'axis_group': 'MARINE', 'axis_code': 'M'}])
    model = build_publication_tables(p)
    assert metric(model, 'validated_canonical_competences')['value'] is None
    assert metric(model, 'validated_sector_assignments')['value'] is None


def test_provider_query_occurrences_not_computable_without_query_identity(tmp_path):
    p = bundle(tmp_path)
    write_csv(p / 'evidence_occurrences.csv', [
        {'occurrence_pk': 'o1', 'record_pk': 'r1', 'run_pk': 'run1',
         'bundle_pk': '', 'dataset_code': '1', 'dataset_label': 'live_records',
         'provider_code': '1', 'provider_label': 'crossref',
         'occurrence_type_code': '1', 'occurrence_type_label': 'run_observation',
         'timestamp_utc': '2026-01-01T00:00:00Z'}])
    result = metric(build_publication_tables(p), 'provider_query_occurrences')
    assert result['value'] is None
    assert result['status'] == 'not_computable'
    assert 'query_identity_not_retained' in result['reason']


def test_explicit_decision_evidence_cannot_mask_unknown_reviewed_fragment(tmp_path):
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [
        {'fragment_id': 'f', 'evidence_id': 'e1'}])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}])
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f',
         'fragment_ids': 'f', 'evidence_id': 'e1'}])
    write_csv(p / 'validation_decisions.csv', [
        {'validation_decision_id': 'd', 'target_candidate_id': 'c',
         'decision_status': 'accepted', 'canonical_label': 'Marine skill',
         'fragment_ids': 'f|NONEXISTENT', 'evidence_ids': 'e1'}])
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'k', 'source_candidate_id': 'c',
         'validation_decision_id': 'd', 'validation_status': 'accepted',
         'provenance_guard_status': 'passed', 'preferred_label': 'Marine skill'}])
    write_csv(p / 'sector_competence_assignments.csv', [
        {'assignment_id': 'a', 'canonical_competence_id': 'k',
         'validation_decision_id': 'd', 'source_candidate_id': 'c',
         'evidence_ids': 'e1', 'sector': 'blue_biotech',
         'axis_group': 'MARINE', 'axis_code': 'M'}])
    model = build_publication_tables(p)
    assert metric(model, 'validated_canonical_competences')['value'] is None
    assert metric(model, 'validated_sector_assignments')['value'] is None


@pytest.mark.parametrize('damage', ['missing_hash', 'stale_hash', 'foreign_signal'])
def test_review_integrity_suppresses_validated_counts(tmp_path, damage):
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [
        {'fragment_id': 'f1', 'evidence_id': 'e1'},
        {'fragment_id': 'f2', 'evidence_id': 'e1'}])
    signals = [
        {'signal_id': 's', 'fragment_id': fragment, 'evidence_id': 'e1',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}
        for fragment in ('f1', 'f2')]
    write_csv(p / 'semantic_signals.csv', signals)
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f1',
         'fragment_ids': 'f1|f2', 'evidence_id': 'e1'}])
    decision = {'validation_decision_id': 'd', 'target_candidate_id': 'c',
                'decision_status': 'accepted', 'canonical_label': 'Marine skill',
                'fragment_ids': 'f1|f2', 'evidence_ids': 'e1'}
    write_csv(p / 'validation_decisions.csv', [decision])
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'k', 'source_candidate_id': 'c',
         'validation_decision_id': 'd', 'validation_status': 'accepted',
         'provenance_guard_status': 'passed', 'preferred_label': 'Marine skill'}])
    write_csv(p / 'sector_competence_assignments.csv', [
        {'assignment_id': 'a', 'canonical_competence_id': 'k',
         'validation_decision_id': 'd', 'source_candidate_id': 'c',
         'evidence_ids': 'e1', 'sector': 'blue_biotech',
         'axis_group': 'MARINE', 'axis_code': 'M'}])
    valid = build_publication_tables(p)
    for name in ('validated_canonical_competences', 'validated_sector_assignments'):
        assert metric(valid, name)['value'] == 1

    if damage == 'foreign_signal':
        signals[1]['signal_id'] = 'another_signal'
        write_csv(p / 'semantic_signals.csv', signals)
    else:
        if damage == 'stale_hash':
            decision['decision_status'] = 'rejected'
            write_csv(p / 'validation_decisions.csv', [decision])
        with (p / 'validation_decisions.csv').open(encoding='utf-8', newline='') as f:
            retained = next(csv.DictReader(f))
        retained['decision_status'] = 'accepted'
        if damage == 'missing_hash':
            retained['decision_content_sha256'] = ''
        write_csv(p / 'validation_decisions.csv', [retained])
    invalid = build_publication_tables(p)
    for name in ('validated_canonical_competences', 'validated_sector_assignments'):
        result = metric(invalid, name)
        assert result['value'] is None
        assert result['status'] == 'not_computable'
    if damage != 'foreign_signal':
        assert 'invalid_decision_content_sha256' in invalid['audit']['validation_ledger_problems']
    out = tmp_path / 'publication'
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / 'scripts/build_publication_tables.py'),
         '--database-dir', str(p), '--output-dir', str(out)],
        check=True, capture_output=True, text=True,
    )
    projection = json.loads((out / 'publication_tables.json').read_text(encoding='utf-8'))
    for name in ('validated_canonical_competences', 'validated_sector_assignments'):
        assert metric(projection, name)['status'] == 'not_computable'
        assert metric(projection, name)['value'] is None


@pytest.mark.parametrize('damage', [
    'later_retrieval', 'missing_retrieval', 'invalid_retrieval', 'non_utc_retrieval',
    'missing_decision_time', 'invalid_decision_time', 'non_utc_decision_time',
    'missing_provenance', 'mismatched_provenance', 'missing_fragment_provenance',
])
def test_review_snapshot_chronology_and_provenance(tmp_path, damage):
    p = bundle(tmp_path)
    fragments = [
        {'fragment_id': 'f1', 'evidence_id': 'e1', 'source_provenance_id': 'p1',
         'source_retrieved_at_utc': '2026-01-01T00:00:00Z'},
        {'fragment_id': 'f2', 'evidence_id': 'e1', 'source_provenance_id': 'p2',
         'source_retrieved_at_utc': '2025-12-31T23:59:59+00:00'},
    ]
    write_csv(p / 'evidence_fragments.csv', fragments)
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': f, 'evidence_id': 'e1', 'source_provenance_id': provenance,
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}
        for f, provenance in (('f1', 'p1'), ('f2', 'p2'))])
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f1',
         'fragment_ids': 'f1|f2', 'evidence_id': 'e1'}])
    decision = {'validation_decision_id': 'd', 'target_candidate_id': 'c',
                'decision_status': 'accepted', 'canonical_label': 'Marine skill',
                'fragment_ids': 'f1|f2', 'evidence_ids': 'e1',
                'decision_at_utc': '2026-01-01T00:00:00+00:00',
                'source_provenance_ids': 'p1|p2'}
    write_csv(p / 'validation_decisions.csv', [decision])
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'k', 'source_candidate_id': 'c',
         'validation_decision_id': 'd', 'validation_status': 'accepted',
         'provenance_guard_status': 'passed', 'preferred_label': 'Marine skill'}])
    write_csv(p / 'sector_competence_assignments.csv', [
        {'assignment_id': 'a', 'canonical_competence_id': 'k',
         'validation_decision_id': 'd', 'source_candidate_id': 'c',
         'evidence_ids': 'e1', 'sector': 'blue_biotech',
         'axis_group': 'MARINE', 'axis_code': 'M'}])
    valid = build_publication_tables(p)
    for name in ('validated_canonical_competences', 'validated_sector_assignments'):
        assert metric(valid, name)['value'] == 1

    if damage in ('later_retrieval', 'missing_retrieval', 'invalid_retrieval', 'non_utc_retrieval'):
        fragments[1]['source_retrieved_at_utc'] = {
            'later_retrieval': '2026-01-01T00:00:01Z', 'missing_retrieval': '',
            'invalid_retrieval': 'not-a-time', 'non_utc_retrieval': '2025-12-31T23:59:59+01:00',
        }[damage]
    elif damage == 'missing_fragment_provenance':
        fragments[1]['source_provenance_id'] = ''
    elif damage in ('missing_decision_time', 'invalid_decision_time', 'non_utc_decision_time'):
        decision['decision_at_utc'] = {
            'missing_decision_time': '', 'invalid_decision_time': 'not-a-time',
            'non_utc_decision_time': '2026-01-01T00:00:00',
        }[damage]
    else:
        decision['source_provenance_ids'] = '' if damage == 'missing_provenance' else 'p1|other'
    write_csv(p / 'evidence_fragments.csv', fragments)
    write_csv(p / 'validation_decisions.csv', [decision])
    invalid = build_publication_tables(p)
    for name in ('validated_canonical_competences', 'validated_sector_assignments'):
        result = metric(invalid, name)
        assert result['value'] is None
        assert result['status'] == 'not_computable'
    out = tmp_path / 'snapshot-publication'
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / 'scripts/build_publication_tables.py'),
         '--database-dir', str(p), '--output-dir', str(out)],
        check=True, capture_output=True, text=True,
    )
    projection = json.loads((out / 'publication_tables.json').read_text(encoding='utf-8'))
    for name in ('validated_canonical_competences', 'validated_sector_assignments'):
        assert metric(projection, name)['status'] == 'not_computable'
        assert metric(projection, name)['value'] is None


@pytest.mark.parametrize('surface', ['source_query', '', 'query_text'])
def test_query_derived_fragment_cannot_become_screening_evidence(tmp_path, surface):
    p = bundle(tmp_path)
    (p / 'competence_demand_signals.csv').unlink()
    write_csv(p / 'evidence_fragments.csv', [{'fragment_id': 'f', 'evidence_id': 'e1', 'source_field': 'title'}])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1', 'sector': 'blue_biotech',
         'axis_group': 'MARINE', 'axis_code': 'M', 'signal_type': 'skill'}])
    assert metric(build_publication_tables(p), 'screening_evidence_assignments')['value'] == 1
    write_csv(p / 'evidence_fragments.csv', [{'fragment_id': 'f', 'evidence_id': 'e1', 'source_field': surface}])
    model = build_publication_tables(p)
    assert metric(model, 'screening_evidence_assignments')['value'] is None
    assert 'invalid_parent:evidence_fragments' in metric(model, 'screening_evidence_assignments')['reason']
    assert 'invalid_evidence_source_field' in metric(model, 'evidence_fragments')['reason']


@pytest.mark.parametrize('field,value', [
    ('reviewer', ''), ('reviewer', 'x'), ('reviewer', 'bad reviewer!'),
    ('decision_reason', ''), ('decision_reason', '   ')])
def test_missing_review_metadata_suppresses_validated_counts(tmp_path, field, value):
    p = bundle(tmp_path)
    write_csv(p / 'evidence_fragments.csv', [{'fragment_id': 'f', 'evidence_id': 'e1'}])
    write_csv(p / 'semantic_signals.csv', [
        {'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1',
         'sector': 'blue_biotech', 'axis_group': 'MARINE', 'axis_code': 'M'}])
    write_csv(p / 'competence_candidates.csv', [
        {'candidate_id': 'c', 'signal_id': 's', 'fragment_id': 'f', 'evidence_id': 'e1'}])
    decision = {'validation_decision_id': 'd', 'target_candidate_id': 'c',
                'decision_status': 'accepted', 'canonical_label': 'Marine skill',
                'fragment_ids': 'f', 'evidence_ids': 'e1'}
    write_csv(p / 'validation_decisions.csv', [decision])
    write_csv(p / 'canonical_competences.csv', [
        {'canonical_competence_id': 'k', 'source_candidate_id': 'c',
         'validation_decision_id': 'd', 'validation_status': 'accepted',
         'provenance_guard_status': 'passed', 'preferred_label': 'Marine skill'}])
    write_csv(p / 'sector_competence_assignments.csv', [
        {'assignment_id': 'a', 'canonical_competence_id': 'k',
         'validation_decision_id': 'd', 'source_candidate_id': 'c',
         'evidence_ids': 'e1', 'sector': 'blue_biotech',
         'axis_group': 'MARINE', 'axis_code': 'M'}])
    names = ('validated_canonical_competences', 'validated_sector_assignments')
    valid = build_publication_tables(p)
    assert [metric(valid, n)['value'] for n in names] == [1, 1]
    decision[field] = value
    write_csv(p / 'validation_decisions.csv', [decision])
    invalid = build_publication_tables(p)
    assert [metric(invalid, n)['value'] for n in names] == [None, None]
