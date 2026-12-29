"""
Web of Science (Clarivate) provider.

Requires WOS_API_KEY.
Returns a structured "not configured" result when key is absent.
Requires WOS_API_KEY.  Returns a structured "not configured" result when
the key is absent so that the bridge and registry never crash.

Allowed metadata fields (per Clarivate API licence):
- title, authors, year, doi, journal, url, citation_count, subject_terms
Do NOT store full abstracts or restricted WoS database payloads unless
your institutional licence explicitly permits redistribution.

REST endpoint used (WoS Starter API v1):
  GET https://api.clarivate.com/apis/wos-starter/v1/documents
  Headers: X-ApiKey: <key>, Accept: application/json
  Response: hits[] — each hit maps to a LiteratureRecord.
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
import time
from typing import Any, Dict, List, Optional, cast

from src.scientific_sources.attempt_budget import AttemptBudgetError, governed_urlopen
from src.scientific_sources.base import BaseProvider, retain_provider_partial
from src.scientific_sources.models import (
    LiteratureRecord,
    ProviderResult,
    SourceCapability,
    SourceEvidence,
)

_ALLOWED_FIELDS = [
    "title",
    "authors",
    "year",
    "doi",
    "journal",
    "url",
    "citation_count",
    "subject_terms",
    "source_id",
    "provider",
    "source_query",
    "retrieval_timestamp",
]

_WOS_API_BASE = "https://api.clarivate.com/apis/wos-starter/v1/documents"

_LICENCE_NOTE = (
    "Clarivate Web of Science institutional metadata (Stage 1 compliant). "
    "Do not store full abstracts or restricted WoS database payloads."
)


class WebOfScienceProvider(BaseProvider):
    """Web of Science provider."""

    def __init__(self) -> None:
        self._api_key: str = os.getenv("WOS_API_KEY", "")
        self._api_base = "https://api.clarivate.com/apis/wos-starter/v1/documents"

    @property
    def capability(self) -> SourceCapability:
        """Return capability descriptor for Web of Science."""
        live = os.getenv("LIVE_RESEARCH_API_TESTS", "").lower() == "true"
        return SourceCapability(
            name="wos",
            provider="Web of Science (Clarivate)",
            requires_secret=True,
            configured=bool(self._api_key),
            live_test_allowed=live and bool(self._api_key),
            allowed_metadata_fields=_ALLOWED_FIELDS,
            licence_note=(
                "Store only permitted bibliographic fields; "
                "do not store full WoS database payloads."
            ),
        )

    def _request_json(self, url: str) -> Dict[str, Any]:
        req = urllib.request.Request(
            url, headers={"X-ApiKey": self._api_key, "Accept": "application/json"}
        )
        with governed_urlopen(req, timeout=12, provider="wos") as resp:
            payload = json.loads(resp.read().decode())
        return cast(Dict[str, Any], payload)

    @staticmethod
    def _extract_authors(item: Dict[str, Any]) -> str:
        names = item.get("names", {})
        authors = names.get("authors")
        if isinstance(authors, list):
            parts = []
            for author in authors:
                if not isinstance(author, dict):
                    continue
                name = (
                    str(author.get("displayName", "")).strip()
                    or str(author.get("full_name", "")).strip()
                    or str(author.get("wosStandard", "")).strip()
                )
                if name:
                    parts.append(name)
            if parts:
                return ", ".join(parts)
        # Some WoS payload variants expose a pre-flattened author field.
        fallback_author_field = str(item.get("authorString", "")).strip()
        return fallback_author_field or "Unknown"

    @staticmethod
    def _extract_subject_terms(item: Dict[str, Any]) -> List[str]:
        keywords = item.get("keywords", {})
        if not isinstance(keywords, dict):
            return []
        terms: List[str] = []
        for key in ("authorKeywords", "keywordsPlus", "keyword"):
            value = keywords.get(key)
            if isinstance(value, list):
                terms.extend(str(v).strip() for v in value if str(v).strip())
            elif isinstance(value, str) and value.strip():
                terms.append(value.strip())
        # Preserve order while removing duplicates.
        return list(dict.fromkeys(terms))

    @staticmethod
    def _extract_citation_count(item: Dict[str, Any]) -> int | None:
        value = item.get("timesCited")
        if isinstance(value, int):
            return value
        citations = item.get("citations")
        if isinstance(citations, list) and citations:
            first = citations[0]
            if isinstance(first, dict):
                raw = first.get("count")
                if isinstance(raw, (int, str)):
                    try:
                        return int(raw)
                    except (TypeError, ValueError):
                        return None
                return None
        return None

    def _parse_items(
        self, items: List[Dict[str, Any]], query: str
    ) -> List[LiteratureRecord]:
        records: List[LiteratureRecord] = []
        for item in items:
            title = str(item.get("title", "")).strip()
            if not title:
                continue
            source = (
                item.get("source", {}) if isinstance(item.get("source"), dict) else {}
            )
            identifiers = (
                item.get("identifiers", {})
                if isinstance(item.get("identifiers"), dict)
                else {}
            )
            links = item.get("links", {}) if isinstance(item.get("links"), dict) else {}
            year_raw = source.get("publishYear", item.get("publishYear", ""))
            year = str(year_raw).strip()
            doi = str(identifiers.get("doi", item.get("doi", ""))).strip()
            url = str(links.get("record", item.get("url", ""))).strip()
            journal = str(
                source.get("sourceTitle", item.get("sourceTitle", ""))
            ).strip()
            records.append(
                LiteratureRecord(
                    title=title,
                    authors=self._extract_authors(item),
                    year=year,
                    doi=doi,
                    source_id=f"wos:{doi}" if doi else f"wos:{url or title}",
                    provider="Web of Science (Clarivate)",
                    journal=journal,
                    url=url,
                    citation_count=self._extract_citation_count(item),
                    subject_terms=self._extract_subject_terms(item),
                    source_query=query,
                    licence_note="Clarivate Web of Science bibliographic metadata",
                )
            )
        return records

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _headers(self) -> Dict[str, str]:
        """Return WoS API request headers."""
        return {"X-ApiKey": self._api_key, "Accept": "application/json"}

    def _parse_hit(self, hit: Dict[str, Any], query: str) -> LiteratureRecord:
        """Convert a single WoS Starter API hit into a LiteratureRecord.

        Field mapping (WoS Starter v1 JSON → LiteratureRecord):
          title                               → title
          names.authors[].displayName         → authors (comma-joined)
          source.publishYear                  → year
          identifiers.doi                     → doi
          source.sourceTitle                  → journal
          links.record                        → url
          citations[0].count                  → citation_count (transient)
          keywords.authorKeywords + keywordsPlus → subject_terms
          uid                                 → source_id prefix

        Abstract and full-text fields are intentionally excluded.
        """
        title = (hit.get("title") or "Unknown Title").strip()

        # Authors: WoS Starter uses names.authors; some older versions use authors.authors.
        author_objs = hit.get("names", {}).get("authors", []) or hit.get(
            "authors", {}
        ).get("authors", [])
        authors_list: List[str] = []
        for author in author_objs:
            name = (
                author.get("displayName")
                or author.get("fullName")
                or author.get("wosStandard")
                or ""
            ).strip()
            if name:
                authors_list.append(name)
        authors = ", ".join(authors_list) if authors_list else "Unknown"

        source = hit.get("source", {})
        year_raw = source.get("publishYear")
        year = str(year_raw) if year_raw is not None else ""

        identifiers = hit.get("identifiers", {})
        doi = (identifiers.get("doi") or "").strip()

        journal = (source.get("sourceTitle") or "").strip()

        links = hit.get("links", {})
        url = (links.get("record") or "").strip()

        # Citation count (transient — Stage 1 compliance filter drops it from exports).
        citation_count: Optional[int] = None
        citations = hit.get("citations", [])
        if citations and isinstance(citations, list):
            raw_count = citations[0].get("count")
            if raw_count is not None:
                try:
                    citation_count = int(raw_count)
                except (ValueError, TypeError):
                    pass

        # Subject terms: union of author keywords and KeyWords Plus.
        keywords = hit.get("keywords", {})
        author_kws: List[str] = keywords.get("authorKeywords", []) or []
        plus_kws: List[str] = keywords.get("keywordsPlus", []) or []
        subject_terms = [k for k in (author_kws + plus_kws) if k]

        uid = (hit.get("uid") or "").strip()
        if doi:
            source_id = f"wos:{doi}"
        elif uid:
            source_id = f"wos:{uid}"
        else:
            source_id = f"wos:{title[:40]}"

        ts = datetime.now(timezone.utc).isoformat()
        return LiteratureRecord(
            title=title,
            authors=authors,
            year=year,
            doi=doi,
            source_id=source_id,
            provider="Web of Science (Clarivate)",
            journal=journal,
            url=url,
            abstract_available=False,
            abstract_stored=False,
            citation_count=citation_count,
            subject_terms=subject_terms,
            source_query=query,
            retrieval_timestamp=ts,
            licence_note=_LICENCE_NOTE,
        )

    def _parse_hits(
        self, hits: List[Dict[str, Any]], query: str
    ) -> List[LiteratureRecord]:
        """Parse a list of WoS hit dicts into LiteratureRecord objects."""
        return [self._parse_hit(h, query) for h in hits if isinstance(h, dict)]

    def _make_evidence(
        self, query: str, endpoint: str, records: List[LiteratureRecord]
    ) -> List[SourceEvidence]:
        """Create provenance evidence entries for a WoS search call."""
        ts = datetime.now(timezone.utc).isoformat()
        evidence: List[SourceEvidence] = []
        for rec in records:
            raw = f"wos|{query}|{rec.doi}|{rec.source_id}|{rec.title}|{ts}"
            phash = hashlib.sha256(raw.encode()).hexdigest()[:16]
            evidence.append(
                SourceEvidence(
                    record_id=rec.source_id,
                    source_provider="Web of Science (Clarivate)",
                    retrieval_mode="live",
                    query=query,
                    api_endpoint_label=endpoint,
                    timestamp=ts,
                    confidence_score=0.9,
                    provenance_hash=phash,
                )
            )
        return evidence

    @staticmethod
    def _http_error_result(
        action: str,
        exc: urllib.error.HTTPError,
        *,
        physical_request_count: int = 0,
    ) -> ProviderResult:
        if exc.code == 429:
            return ProviderResult(
                warnings=[f"Web of Science {action} rate limited (HTTP 429)."],
                rate_limit_status="rate-limited",
                physical_request_count=physical_request_count,
            )
        if exc.code in (401, 403):
            return ProviderResult(
                errors=[f"Web of Science {action} unauthorized (HTTP {exc.code})."],
                physical_request_count=physical_request_count,
            )
        return ProviderResult(
            errors=[f"Web of Science {action} failed (HTTP {exc.code})."],
            physical_request_count=physical_request_count,
        )

    # ------------------------------------------------------------------
    # Public API (BaseProvider contract)
    # ------------------------------------------------------------------

    def search(self, query: str, max_results: int = 5) -> ProviderResult:
        """Search Web of Science."""
        if not self._api_key:
            return self._not_configured_result()
        wos_query = urllib.parse.quote(f"TS=({query})")
        url = f"{self._api_base}?q={wos_query}&limit={max_results}&page=1"
        physical_request_count = 0
        try:
            physical_request_count += 1
            payload = self._request_json(url)
            items = payload.get("hits", [])
            if not isinstance(items, list):
                items = []
            records = self._parse_items(items, query)
            return ProviderResult(
                records=records,
                provenance=self._make_evidence(query, "wos/documents", records),
                raw_payload=payload,
                physical_request_count=physical_request_count,
            )
        except urllib.error.HTTPError as exc:
            return self._http_error_result(
                "search", exc, physical_request_count=physical_request_count
            )
        except Exception as exc:
            return ProviderResult(
                errors=[f"Web of Science search error: {exc}"],
                physical_request_count=physical_request_count,
            )

    def search_paginated(
        self,
        query: str,
        *,
        pages: int = 1,
        logical_pages: int | None = None,
        rows_per_page: int = 50,
        time_window: Optional[Dict[str, int]] = None,
        sort_strategy: str = "",
    ) -> Any:
        """Paginated WoS search using native page parameter.

        WoS Starter API supports ``limit`` up to 50 per request and a
        ``page`` parameter for sequential paging.  When ``rows_per_page``
        exceeds 50 we chunk into multiple physical requests per logical
        page (same approach Scopus uses).
        """
        del time_window, sort_strategy  # not used by WoS Starter
        legacy_api = logical_pages is not None
        requested_pages = logical_pages if logical_pages is not None else pages
        safe_pages = max(1, int(requested_pages or 1))
        safe_rows = max(1, int(rows_per_page or 1))
        if not self._api_key:
            result = self._not_configured_result()
            result.page_diagnostics = [
                {
                    "provider": "wos",
                    "query": query,
                    "logical_page": 1,
                    "physical_request_index": 0,
                    "cursor_or_offset": "not_configured",
                    "requested_rows": safe_rows,
                    "returned_rows": 0,
                    "normalized_rows": 0,
                    "pagination_status": "provider_not_configured",
                    "error": "not_configured",
                    "errors": "provider_not_configured",
                }
            ]
            return (result, result.page_diagnostics) if legacy_api else result

        _WOS_MAX_LIMIT = 50
        all_records: List[LiteratureRecord] = []
        all_warnings: List[str] = []
        all_errors: List[str] = []
        all_provenance: List[SourceEvidence] = []
        page_diagnostics: List[Dict[str, Any]] = []
        retained_pages: List[Dict[str, Any]] = []

        wos_query = urllib.parse.quote(f"TS=({query})")
        # Global physical page counter across all logical pages
        physical_page = 1
        physical_request_count = 0

        for logical_page_idx in range(safe_pages):
            rows_remaining = safe_rows
            page_records: List[LiteratureRecord] = []
            physical_requests = 0

            while rows_remaining > 0:
                chunk_size = min(rows_remaining, _WOS_MAX_LIMIT)
                url = (
                    f"{self._api_base}?q={wos_query}"
                    f"&limit={chunk_size}&page={physical_page}"
                )
                # Count the attempt before making the request so that every
                # outcome (success, HTTP error, timeout, malformed JSON) is
                # accounted for exactly once.
                physical_requests += 1
                physical_request_count += 1
                try:
                    payload = self._request_json(url)
                    items = payload.get("hits", [])
                    if not isinstance(items, list):
                        items = []
                    records = self._parse_items(items, query)
                    page_records.extend(records)
                    # Retain only the permitted metadata projection, never raw
                    # licensed bulk responses, abstracts or citation analytics.
                    retained_pages.append({
                        "logical_page": logical_page_idx + 1,
                        "physical_page": physical_page,
                        "records": [record.to_dict() for record in records],
                    })
                    physical_page += 1
                    rows_remaining -= chunk_size
                    # Early stop if fewer results than requested
                    if len(records) < chunk_size:
                        rows_remaining = 0
                except AttemptBudgetError as exc:
                    retained_diagnostics = list(page_diagnostics)
                    if physical_requests > 1:
                        retained_diagnostics.append({
                            "provider": "wos", "query": query,
                            "logical_page": logical_page_idx + 1,
                            "physical_request_index": physical_requests - 1,
                            "physical_requests": physical_requests - 1,
                            "cursor_or_offset": f"page:{physical_page - physical_requests + 1}",
                            "requested_rows": safe_rows,
                            "returned_rows": len(page_records),
                            "normalized_rows": len(page_records),
                            "pagination_method": "wos_starter_page",
                            "pagination_status": "budget_stopped",
                        })
                    retain_provider_partial(exc, ProviderResult(
                        records=all_records + page_records,
                        provenance=all_provenance + self._make_evidence(
                            query, f"wos/documents?page={logical_page_idx + 1}", page_records,
                        ),
                        warnings=all_warnings,
                        errors=list(all_errors),
                        raw_payload={
                            "payload_kind": "wos_normalized_bibliographic_metadata_v1",
                            "pages": retained_pages,
                        } if retained_pages else None,
                        page_diagnostics=retained_diagnostics,
                        physical_request_count=physical_request_count - 1,
                    ))
                    raise
                except urllib.error.HTTPError as exc:
                    if exc.code == 429:
                        all_warnings.append(
                            f"WoS page={physical_page} rate-limited (429)"
                        )
                        all_errors.append("rate_limited")
                        page_diagnostics.append(
                            {
                                "provider": "wos",
                                "query": query,
                                "logical_page": logical_page_idx + 1,
                                "physical_request_index": physical_requests,
                                "cursor_or_offset": f"page:{physical_page}",
                                "physical_requests": physical_requests,
                                "requested_rows": safe_rows,
                                "returned_rows": len(page_records),
                                "normalized_rows": len(page_records),
                                "pagination_method": "wos_starter_page",
                                "pagination_status": "rate_limited",
                                "errors": "rate_limited",
                            }
                        )
                        break
                    _http_code = f"http_{exc.code}"
                    all_warnings.append(f"WoS page={physical_page} HTTP {exc.code}")
                    all_errors.append(_http_code)
                    page_diagnostics.append(
                        {
                            "provider": "wos",
                            "query": query,
                            "logical_page": logical_page_idx + 1,
                            "physical_request_index": physical_requests,
                            "cursor_or_offset": f"page:{physical_page}",
                            "physical_requests": physical_requests,
                            "requested_rows": safe_rows,
                            "returned_rows": len(page_records),
                            "normalized_rows": len(page_records),
                            "pagination_method": "wos_starter_page",
                            "pagination_status": "failed",
                            "errors": _http_code,
                        }
                    )
                    break
                except Exception as exc:
                    if isinstance(exc, (urllib.error.URLError, TimeoutError, OSError)):
                        _stable_error = "network_timeout_or_connection_error"
                    elif isinstance(exc, (json.JSONDecodeError, ValueError)):
                        _stable_error = "malformed_response_json_decode_error"
                    else:
                        _stable_error = "acquisition_error"
                    all_warnings.append(
                        f"WoS logical_page={logical_page_idx + 1} {_stable_error}"
                    )
                    all_errors.append(_stable_error)
                    page_diagnostics.append(
                        {
                            "provider": "wos",
                            "query": query,
                            "logical_page": logical_page_idx + 1,
                            "physical_request_index": physical_requests,
                            "cursor_or_offset": f"page:{physical_page}",
                            "physical_requests": physical_requests,
                            "requested_rows": safe_rows,
                            "returned_rows": len(page_records),
                            "normalized_rows": len(page_records),
                            "pagination_method": "wos_starter_page",
                            "pagination_status": "failed",
                            "errors": _stable_error,
                        }
                    )
                    break

                # Polite inter-request delay (avoid burst)
                if rows_remaining > 0:
                    time.sleep(0.3)

            all_records.extend(page_records)
            all_provenance.extend(
                self._make_evidence(
                    query,
                    f"wos/documents?page={logical_page_idx + 1}",
                    page_records,
                )
            )
            if not any(
                d.get("logical_page") == logical_page_idx + 1 for d in page_diagnostics
            ):
                _page_status = (
                    "end_of_results" if len(page_records) < safe_rows else "applied"
                )
                page_diagnostics.append(
                    {
                        "provider": "wos",
                        "query": query,
                        "logical_page": logical_page_idx + 1,
                        "physical_request_index": physical_requests,
                        "cursor_or_offset": f"page:{physical_page - physical_requests}",
                        "physical_requests": physical_requests,
                        "requested_rows": safe_rows,
                        "returned_rows": len(page_records),
                        "normalized_rows": len(page_records),
                        "pagination_method": "wos_starter_page",
                        "pagination_status": _page_status,
                        "errors": "",
                    }
                )

            # Stop paging if last logical page returned fewer than expected
            if len(page_records) < safe_rows:
                break

        rate_limit_status = (
            "rate-limited"
            if any("rate-limited" in w or "rate_limited" in w for w in all_warnings)
            else None
        )
        result = ProviderResult(
            records=all_records,
            errors=all_errors,
            warnings=all_warnings,
            provenance=all_provenance,
            rate_limit_status=rate_limit_status,
            page_diagnostics=page_diagnostics,
            physical_request_count=physical_request_count,
        )
        return (result, page_diagnostics) if legacy_api else result

    def verify_doi(self, doi: str) -> ProviderResult:
        """Verify DOI via Web of Science."""
        if not self._api_key:
            return self._not_configured_result()
        wos_query = urllib.parse.quote(f"DO=({doi})")
        url = f"{self._api_base}?q={wos_query}&limit=1&page=1"
        physical_request_count = 0
        try:
            physical_request_count += 1
            payload = self._request_json(url)
            items = payload.get("hits", [])
            if not isinstance(items, list):
                items = []
            records = self._parse_items(items[:1], doi)
            if records:
                records[0].source_query = doi
            return ProviderResult(
                records=records,
                provenance=self._make_evidence(doi, "wos/documents?doi", records),
                raw_payload=payload,
                physical_request_count=physical_request_count,
            )
        except urllib.error.HTTPError as exc:
            return self._http_error_result(
                "DOI verification", exc, physical_request_count=physical_request_count
            )
        except Exception as exc:
            return ProviderResult(
                errors=[f"Web of Science DOI verification error: {exc}"],
                physical_request_count=physical_request_count,
            )
