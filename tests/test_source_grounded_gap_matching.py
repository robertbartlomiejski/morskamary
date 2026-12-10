"""Original-source controls for the lexical coverage screen (no acquisition).

Synthetic fixtures test software behavior. The five retained regression cases
exercise the actual ingestion-to-matcher path without treating it as validation
of educational supply or human capability.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re

import pytest

import run_full_analysis as runner
from src.gap_model import GapEvidence, compute_gap_model


def _evidence(
    identifier: str, display: str, source: str = "", *, supply: bool = False,
) -> GapEvidence:
    item = GapEvidence(
        competence_id=identifier, name=display, description=display,
        sector="R&I", qmbd_axis="OCEANIC",
        origin="existing_microcredential" if supply else "static_literature",
        source_file="fixtures/source.csv", source_row=2,
        provider="synthetic_fixture", doi="", title=display, year="2026",
        confidence_score=0.5,
        overlap_status="supply_only" if supply else "demand_only",
    )
    # Assignment also permits the original module to run these RED controls.
    item.source_text = source
    item.source_text_scope = "parsed_curriculum_fragment" if supply else "title"
    if supply:
        item.source_column = 2
        item.source_fragment_index = 0
    item.source_text_sha256 = hashlib.sha256(source.encode()).hexdigest()
    return item


def _cluster(demand: GapEvidence, supply: GapEvidence):
    return compute_gap_model(
        {"R&I": [demand]}, {"R&I": [supply]},
        sectors=["R&I"], qmbd_axes=["OCEANIC"],
    ).all_clusters[0]


@pytest.mark.parametrize("same_id", [False, True])
def test_generated_labels_without_original_text_cannot_cover(same_id):
    display = "Open science FAIR data research policy"
    demand = _evidence("demand", display)
    supply = _evidence("demand" if same_id else "supply", display, supply=True)
    result = _cluster(demand, supply)
    assert result.missing_items == [demand]
    assert demand.match_method is None
    assert supply.overlap_status == "supply_only"


def test_same_id_cannot_cover_contradictory_original_text():
    demand = _evidence("same", "Open science FAIR data", "Fisheries vessel navigation")
    supply = _evidence("same", "Open science FAIR data", "Open science FAIR data", supply=True)
    assert _cluster(demand, supply).missing_items == [demand]
    assert supply.overlap_status == "supply_only"


@pytest.mark.parametrize("side", ["demand", "supply"])
@pytest.mark.parametrize("defect", ["file", "row", "bool_row", "scope", "hash"])
def test_source_provenance_is_required_on_both_sides(side, defect):
    source = "Underwater acoustic monitoring sensing"
    demand = _evidence("same", source, source)
    supply = _evidence("same", source, source, supply=True)
    item = demand if side == "demand" else supply
    if defect == "file":
        item.source_file = ""
    elif defect == "row":
        item.source_row = 0
    elif defect == "bool_row":
        item.source_row = True
    elif defect == "scope":
        item.source_text_scope = "generated_label"
    else:
        item.source_text_sha256 = "0" * 64
    assert _cluster(demand, supply).missing_items == [demand]
    assert supply.overlap_status == "supply_only"


def test_original_text_match_survives_unrelated_display_labels():
    demand = _evidence("demand", "Display label one", "Underwater acoustic monitoring sensing")
    supply = _evidence("supply", "Unrelated representation", "Acoustic underwater sensing monitoring", supply=True)
    assert _cluster(demand, supply).missing_items == []
    assert demand.match_method == "source_text_similarity"
    assert demand.match_score == 1.0
    demand.name = demand.description = "Synthetic policy governance FAIR data"
    supply.name = supply.description = "Different synthetic wording"
    assert _cluster(demand, supply).missing_items == []
    assert demand.match_method == "source_text_similarity"
    assert demand.match_score == 1.0


def test_original_text_exact_match_retains_identity_provenance():
    source = "Underwater acoustic monitoring sensing"
    demand = _evidence("same", "Representation A", source)
    supply = _evidence("same", "Representation B", source, supply=True)
    assert _cluster(demand, supply).missing_items == []
    assert demand.match_method == "exact_id"
    assert demand.matched_supply_id == "same"


def test_generated_credential_cannot_reenter_source_matching():
    source = "Underwater acoustic monitoring sensing"
    demand = _evidence("same", source, source)
    supply = _evidence("same", source, source, supply=True)
    supply.origin = "generated_credential_previous_run"
    assert _cluster(demand, supply).missing_items == [demand]


def test_source_removal_clears_previous_coverage_on_both_sides():
    source = "Underwater acoustic monitoring sensing"
    demand = _evidence("same", source, source)
    supply = _evidence("same", source, source, supply=True)
    assert _cluster(demand, supply).missing_items == []
    supply.source_text = ""
    assert _cluster(demand, supply).missing_items == [demand]
    assert demand.match_method is None
    assert demand.matched_supply_id is None
    assert supply.overlap_status == "supply_only"


@pytest.fixture(scope="module")
def retained_literature():
    return {item.id: item for item in runner.extract_literature_competences()}


@pytest.mark.parametrize("row", [14, 32, 64, 69, 118])
def test_five_retained_fair_prefix_matches_are_rejected(retained_literature, row):
    competence = retained_literature[f"lit_research_gaps_{row:04d}"]
    assert competence.name.startswith("Open science and FAIR data in blue economy:")
    demand = runner._competence_to_gap_evidence(
        competence, sector="R&I", origin="static_literature", provider="retained_csv",
    )
    path = runner.DATA_DERIVED / (
        "Blue Social Competences Univ Szczecin - Blue Clusters for Microcredentials.csv"
    )
    supply = next(
        item for item in runner._collect_supply_from_microcredentials_csv(path)["R&I"]
        if item.competence_id == "csv_mc_a_randi_4_0"
    )
    result = _cluster(demand, supply)
    assert result.missing_items == [demand]
    assert demand.match_method is None
    assert supply.overlap_status == "supply_only"
    # CSV parser ordinal (header included), not a physical line anchor.
    with (runner.REPO_ROOT / demand.source_file).open(newline="", encoding="utf-8") as handle:
        original = list(csv.DictReader(handle))[demand.source_row - 2]
    assert demand.source_text == original["Paper Title"].strip()
    assert demand.source_text == competence.source.source_text
    assert demand.source_text_scope == "title"
    assert demand.source_record_locator == {
        "kind": "csv_record", "record_number": demand.source_row, "field": "Paper Title",
    }
    assert "fair" not in demand.source_text.lower()


def test_adapter_never_uses_display_name_as_original_source():
    competence = runner.Competence(
        id="missing-source", name="Open science FAIR data",
        description="Open science FAIR data", axis=runner.TMBDAxis.OCEANIC,
        dimension="literature", source=runner.CompetenceSource(file="fixture.csv", row=2),
    )
    demand = runner._competence_to_gap_evidence(
        competence, sector="R&I", origin="static_literature", provider="fixture",
    )
    supply = _evidence("supply", competence.name, competence.name, supply=True)
    assert demand.name == competence.name
    assert _cluster(demand, supply).missing_items == [demand]
    assert demand.source_text == ""


def test_live_adapter_preserves_full_original_title(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "REPO_ROOT", tmp_path)
    source = tmp_path / "retained.json"
    title = "Retained original source field " * 8 + "underwater acoustic monitoring"
    source.write_text(json.dumps([{
        "title": title, "provider": "fixture", "year": "2026",
        "source_query": "Open science FAIR data",
    }]), encoding="utf-8")
    competence = runner.extract_live_records_competences(source)[0]
    demand = runner._competence_to_gap_evidence(
        competence, sector="R&I", origin="live", provider="fixture",
    )
    assert len(competence.source.paper_title) == 120
    original = json.loads(source.read_text())[demand.source_row - 2]
    assert demand.source_text == original["title"] == title
    assert demand.source_text_scope == "title"
    assert "FAIR" not in demand.source_text
    assert demand.source_record_locator == {
        "kind": "json_array_item", "array_index": 0, "field": "title",
    }
    assert competence.to_dict()["source"]["record_locator"] == demand.source_record_locator
    assert demand.source_text_sha256 == hashlib.sha256(title.encode()).hexdigest()


def test_curriculum_adapter_preserves_full_cell(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "REPO_ROOT", tmp_path)
    path = tmp_path / "source.csv"
    text = "Original curriculum wording " * 8 + "underwater acoustic monitoring"
    path.write_text("Dimension,R&I (Research & Innovation)\nA. Understanding," + text + "\n")
    supply = runner._collect_supply_from_microcredentials_csv(path)["R&I"][0]
    assert len(supply.name) == 120
    with path.open(newline="") as handle:
        original_cell = list(csv.reader(handle))[supply.source_row - 1][1]
    assert supply.source_text == original_cell == text
    assert supply.source_text_scope == "parsed_curriculum_fragment"
    assert supply.source_column == 2
    assert supply.source_fragment_index == 0
    assert supply.to_dict()["source_text_sha256"] == hashlib.sha256(text.encode()).hexdigest()


def test_baseline_adapter_source_field_matches_parsed_record():
    with runner.BASELINE_CSV.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    competences = runner.load_baseline_competences()
    assert competences
    for competence in competences:
        expected = rows[competence.source.row - 1][2].strip()
        assert competence.source.source_text == expected
        assert competence.source.source_text_scope == "baseline_name"


@pytest.mark.parametrize("report", ["index", "gaps"])
def test_rendered_gap_reports_state_screening_and_supply_limits(tmp_path, report):
    from html.parser import HTMLParser

    class VisibleText(HTMLParser):
        def __init__(self):
            super().__init__()
            self.text = []

        def handle_data(self, data):
            self.text.append(data)

    gaps = {
        sector: runner.GapAnalysis(
            sector=sector, required_ids=[], available_ids=[], missing_ids=[],
            gap_pct=0.0, by_axis={},
        )
        for sector in runner.SECTORS
    }
    output = tmp_path / f"{report}.html"
    if report == "index":
        runner.generate_report_index([], [], gaps, [], output)
    else:
        runner.generate_gaps_html(gaps, {}, output)
    parser = VisibleText()
    parser.feed(output.read_text(encoding="utf-8"))
    visible = " ".join(" ".join(parser.text).split())
    assert "lexical screening from retained original source fields" in visible
    assert "do not establish independently validated educational supply" in visible
    assert "require independent content and supply validation before use as H2 evidence" in visible
    assert "Generated credentials remain proposals for review" in visible


def test_exact_source_identity_does_not_require_long_similarity_tokens():
    demand = _evidence("same", "Display A", "GIS")
    supply = _evidence("same", "Display B", "GIS", supply=True)
    assert _cluster(demand, supply).missing_items == []
    assert demand.overlap_status == "covered"
    assert demand.match_method == "exact_id"
    assert demand.match_score == 1.0


def test_distinct_source_records_with_same_id_keep_distinct_coverage():
    covered = _evidence("same", "Display", "Underwater acoustic monitoring sensing")
    missing = _evidence("same", "Display", "Catering finance accounting")
    supply = _evidence("same", "Display", "Underwater acoustic monitoring sensing", supply=True)
    result = compute_gap_model(
        {"R&I": [covered, missing]}, {"R&I": [supply]},
        sectors=["R&I"], qmbd_axes=["OCEANIC"],
    ).all_clusters[0]
    assert result.missing_items == [missing]
    assert covered.overlap_status == "covered"
    assert covered.match_method == "exact_id"
    assert missing.overlap_status == "demand_only"
    assert missing.match_method is None
    assert supply.overlap_status == "covered"
    assert result.gap_ratio == 0.5


@pytest.mark.parametrize("field,value", [
    ("source_column", 0), ("source_column", True),
    ("source_fragment_index", -1), ("source_fragment_index", False),
])
def test_curriculum_fragment_requires_its_cell_locator(field, value):
    source = "Underwater acoustic monitoring sensing"
    demand = _evidence("same", source, source)
    supply = _evidence("same", source, source, supply=True)
    setattr(supply, field, value)
    assert _cluster(demand, supply).missing_items == [demand]


def test_retained_curriculum_fragments_resolve_to_exact_cell_and_position():
    path = runner.DATA_DERIVED / (
        "Blue Social Competences Univ Szczecin - Blue Clusters for Microcredentials.csv"
    )
    with path.open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.reader(handle))
    evidence = runner._collect_supply_from_microcredentials_csv(path)
    checked = 0
    split_cells = 0
    for items in evidence.values():
        for item in items:
            assert item.source_text_scope == "parsed_curriculum_fragment"
            cell = rows[item.source_row - 1][item.source_column - 1]
            # Independently replay the documented line/code-boundary locator.
            parts = []
            for line in cell.replace("\r", "").split("\n"):
                parts.extend(
                    part.strip() for part in re.split(r"(?=[A-Z]\.\d+:)", line)
                    if part.strip()
                )
            assert parts[item.source_fragment_index] == item.source_text
            assert item.source_record_locator == {
                "kind": "csv_record_fragment", "record_number": item.source_row,
                "column_number": item.source_column, "fragment_index": item.source_fragment_index,
            }
            assert hashlib.sha256(item.source_text.encode()).hexdigest() == item.source_text_sha256
            checked += 1
            split_cells += item.source_text != cell
    assert checked > 0
    assert split_cells > 0


@pytest.mark.parametrize("filename", ["data/source with spaces.csv", "outputs/live.json"])
def test_logical_source_record_does_not_create_physical_line_anchor(filename):
    source = runner.CompetenceSource(file=filename, row=17)
    assert source.github_url == f"{runner.REPO_GITHUB_BASE}/{filename.replace(' ', '%20')}"
    assert "#L" not in source.github_url


def test_explicit_physical_line_preserves_precise_source_link():
    source = runner.CompetenceSource(file="data/source.txt", row=2, physical_line=17)
    assert source.github_url == f"{runner.REPO_GITHUB_BASE}/data/source.txt#L17"


def test_boolean_does_not_fabricate_physical_line_evidence():
    source = runner.CompetenceSource(file="data/source.txt", row=2, physical_line=True)
    assert "#L" not in source.github_url
