"""Service for managing reference duplicate detection."""

from typing import assert_never
from uuid import UUID

from opentelemetry import trace

from app.core.config import DedupCandidateScoringConfig, Environment, get_settings
from app.core.exceptions import DeduplicationError, DeduplicationValueError
from app.core.telemetry.attributes import Attributes, trace_attribute
from app.core.telemetry.logger import get_logger
from app.domain.references.models.models import (
    Candidate,
    CandidateCanonicalSearchFields,
    CandidateCanonicalSearchQuery,
    CandidateElasticsearchRoute,
    CandidateIdentifier,
    CandidateIdentifierRoute,
    CandidateSelectionDiagnostics,
    CandidateSelectionInput,
    CandidateSelectionRequest,
    CandidateSelectionResult,
    DeduplicationAssessment,
    DeduplicationAssessmentOutcome,
    DeduplicationUnresolvedReason,
    DuplicateDecisionAuthority,
    DuplicateDecisionTrigger,
    DuplicateDetermination,
    EnhancementType,
    ExternalIdentifierType,
    GenericExternalIdentifier,
    IdentifierLookup,
    InputSearchability,
    Reference,
    ReferenceDuplicateDecision,
    ReferenceDuplicateDeterminationResult,
    YearDecay,
)
from app.domain.references.models.projections import (
    CandidateReferenceProjection,
    ReferenceSearchFieldsProjection,
)
from app.domain.references.models.retrieval_policy import (
    RetrievalPolicy,
    YearStrategy,
    resolve_retrieval_policy,
)
from app.domain.references.services.anti_corruption_service import (
    ReferenceAntiCorruptionService,
)
from app.domain.references.services.deduplication_assessment_service import (
    summarise_candidates,
)
from app.domain.service import GenericService
from app.persistence.es.uow import AsyncESUnitOfWork
from app.persistence.sql.uow import AsyncSqlUnitOfWork
from app.utils.regex import UNICODE_LETTER_PATTERN, is_meaningful_token

logger = get_logger(__name__)
settings = get_settings()
tracer = trace.get_tracer(__name__)

# ES does not index identifiers, so exact-identifier candidates come from Postgres.
_UNIONABLE_IDENTIFIER_TYPES = frozenset(
    {
        ExternalIdentifierType.DOI,
        ExternalIdentifierType.PM_ID,
        ExternalIdentifierType.OPEN_ALEX,
    }
)


def _candidate_author_terms(
    authors: list[str], *, scoring_config: DedupCandidateScoringConfig
) -> tuple[str, ...]:
    """Return bounded, deduplicated author terms for candidate retrieval."""
    queries: list[str] = []
    seen_terms: set[str] = set()
    for author in authors:
        tokens = [
            token
            for token in UNICODE_LETTER_PATTERN.findall(author)
            if is_meaningful_token(token, scoring_config.min_author_token_length)
        ]
        if not tokens:
            continue

        terms = " ".join(tokens)
        if terms in seen_terms:
            continue

        seen_terms.add(terms)
        queries.append(terms)
        if len(queries) >= scoring_config.max_author_clauses:
            break

    return tuple(queries)


def build_candidate_canonical_search_query(
    search_fields: CandidateCanonicalSearchFields,
    *,
    scoring_config: DedupCandidateScoringConfig,
    policy: RetrievalPolicy,
    reference_id: UUID | None,
) -> CandidateCanonicalSearchQuery:
    """Interpret a retrieval policy as a service-owned search specification."""
    if not search_fields.title:
        msg = "Candidate retrieval requires a title."
        raise DeduplicationValueError(msg)

    publication_year_decay: YearDecay | None = None
    match policy.year_strategy:
        case YearStrategy.HARD_WINDOW:
            publication_year_range = (
                (
                    search_fields.publication_year - 1,
                    search_fields.publication_year + 1,
                )
                if search_fields.publication_year
                else None
            )
        case YearStrategy.NO_FILTER:
            publication_year_range = None
        case YearStrategy.SOFT_DECAY:
            if policy.year_decay is None:
                msg = "soft_year_decay requires a decay config."
                raise DeduplicationValueError(msg)
            publication_year_range = None
            # No year means no decay origin; a year-optional input then scores on
            # title and authors alone (eligibility is owned by is_input_searchable).
            publication_year_decay = (
                YearDecay(
                    **policy.year_decay.model_dump(),
                    origin=search_fields.publication_year,
                )
                if search_fields.publication_year
                else None
            )
        case _:  # pragma: no cover - exhaustiveness guard
            assert_never(policy.year_strategy)

    return CandidateCanonicalSearchQuery(
        title=search_fields.title,
        title_fuzziness=policy.title_fuzziness,
        title_boost=2.0,
        title_operator="or",
        title_minimum_should_match=policy.title_minimum_should_match,
        author_terms=_candidate_author_terms(
            search_fields.authors, scoring_config=scoring_config
        ),
        # The best-matching author dominates; additional matches add 10% each.
        author_tie_breaker=0.1,
        publication_year_range=publication_year_range,
        publication_year_decay=publication_year_decay,
        # Prevent concurrently deduplicated references forming conflicting links.
        duplicate_determination=DuplicateDetermination.CANONICAL,
        excluded_reference_id=reference_id,
    )


def _unsearchable_reason(
    search_fields: CandidateCanonicalSearchFields,
    policy: RetrievalPolicy,
    *,
    title_stopwords_only: bool,
) -> str:
    """Explain which Elasticsearch search fields are absent, per policy."""
    checks: list[tuple[str, object]] = [
        (
            ("title (stopwords only)", None)
            if title_stopwords_only
            else ("title", search_fields.title)
        ),
        ("authors", search_fields.authors),
    ]
    if policy.requires_publication_year:
        checks.append(("publication_year", search_fields.publication_year))
    missing = [name for name, value in checks if not value]
    return (
        f"Not searchable via Elasticsearch (missing: {', '.join(missing)}); "
        "exact identifier matches, if any, are still returned."
    )


def _searchability_reason(
    search_fields: CandidateCanonicalSearchFields,
    policy: RetrievalPolicy,
    *,
    searchable: bool,
    title_stopwords_only: bool,
) -> str:
    """Reason string separating year-absent-but-permitted from ordinary cases."""
    if not searchable:
        return _unsearchable_reason(
            search_fields, policy, title_stopwords_only=title_stopwords_only
        )
    if search_fields.publication_year is None:
        return (
            f"searchable: publication_year absent, not required by "
            f"policy '{policy.name}'"
        )
    return "ok"


def _trace_candidate_selection(
    result: CandidateSelectionResult,
    search_fields: CandidateCanonicalSearchFields,
    *,
    identifier_only_returned: int,
) -> None:
    """Record the retrieval diagnostics as bounded span attributes."""
    diagnostics = result.diagnostics
    trace_attribute(
        Attributes.CANDIDATE_SELECTION_SEARCHABLE, result.input_searchability.searchable
    )
    # Truthiness throughout, matching the searchability gate where a 0 year is absent.
    trace_attribute(
        Attributes.CANDIDATE_SELECTION_TITLE_PRESENT, bool(search_fields.title)
    )
    trace_attribute(
        Attributes.CANDIDATE_SELECTION_AUTHORS_PRESENT, bool(search_fields.authors)
    )
    trace_attribute(
        Attributes.CANDIDATE_SELECTION_PUBLICATION_YEAR_PRESENT,
        bool(search_fields.publication_year),
    )
    if diagnostics.es_took_ms is not None:
        trace_attribute(
            Attributes.CANDIDATE_SELECTION_ES_TOOK_MS, diagnostics.es_took_ms
        )
    if diagnostics.es_total_hits is not None:
        trace_attribute(
            Attributes.CANDIDATE_SELECTION_ES_TOTAL_HITS, diagnostics.es_total_hits
        )
    trace_attribute(Attributes.CANDIDATE_SELECTION_ES_RETURNED, diagnostics.es_returned)
    trace_attribute(
        Attributes.CANDIDATE_SELECTION_IDENTIFIER_RETURNED,
        diagnostics.identifier_returned,
    )
    trace_attribute(
        Attributes.CANDIDATE_SELECTION_IDENTIFIER_ONLY_RETURNED,
        identifier_only_returned,
    )
    trace_attribute(
        Attributes.CANDIDATE_SELECTION_CANDIDATE_COUNT, diagnostics.candidate_count
    )
    trace_attribute(Attributes.CANDIDATE_SELECTION_TRUNCATED, diagnostics.truncated)


# Recorded with each assessment. Change it whenever decide_from_assessment changes.
ACTING_POLICY_GENERATION = "stand-in-pair-checks"


def decide_from_assessment(
    assessment: DeduplicationAssessment,
) -> ReferenceDuplicateDeterminationResult:
    """
    Turn an assessment into a decision.

    A stand-in until an automatic policy is implemented, except that a candidate
    failing a pair check is never merged with, and never decides which one is.
    """
    vetoed = {
        scored.candidate.reference_id
        for scored in assessment.scored_candidates
        if scored.failed_pair_checks
    }
    clearing = [
        candidate_id
        for candidate_id in assessment.threshold_clearing_candidate_ids
        if candidate_id not in vetoed
    ]
    # With some clearing candidates vetoed and others left, a veto would choose the
    # merge, so the set stays as scored.
    if clearing and len(clearing) < len(assessment.threshold_clearing_candidate_ids):
        clearing = assessment.threshold_clearing_candidate_ids
    outcome, proposed_duplicate_of_id = summarise_candidates(
        clearing,
        assessment.unscorable_candidate_ids,
        input_searchable=assessment.candidate_selection.input_searchability.searchable,
    )
    match outcome:
        case DeduplicationAssessmentOutcome.PROPOSE_CANONICAL:
            return ReferenceDuplicateDeterminationResult(
                duplicate_determination=DuplicateDetermination.CANONICAL,
            )
        case DeduplicationAssessmentOutcome.PROPOSE_DUPLICATE:
            return ReferenceDuplicateDeterminationResult(
                duplicate_determination=DuplicateDetermination.DUPLICATE,
                canonical_reference_id=proposed_duplicate_of_id,
            )
        case DeduplicationAssessmentOutcome.NO_PROPOSAL:
            if assessment.unscorable_candidate_ids:
                reason = DeduplicationUnresolvedReason.UNSCORABLE_CANDIDATE
            elif len(clearing) > 1:
                reason = DeduplicationUnresolvedReason.MULTIPLE_CLEARING
            else:
                # The input could not be searched, so the candidate set is incomplete.
                return ReferenceDuplicateDeterminationResult(
                    duplicate_determination=DuplicateDetermination.UNSEARCHABLE,
                    detail=assessment.candidate_selection.input_searchability.reason,
                )
            return ReferenceDuplicateDeterminationResult(
                duplicate_determination=DuplicateDetermination.UNRESOLVED,
                detail=f"Unresolved: {reason}",
            )
        case _:  # pragma: no cover - exhaustiveness guard
            assert_never(outcome)


class DeduplicationService(GenericService[ReferenceAntiCorruptionService]):
    """Service for managing reference duplicate detection."""

    def __init__(
        self,
        anti_corruption_service: ReferenceAntiCorruptionService,
        sql_uow: AsyncSqlUnitOfWork,
        es_uow: AsyncESUnitOfWork,
    ) -> None:
        """Initialize the service with a unit of work."""
        super().__init__(anti_corruption_service, sql_uow, es_uow)

    @tracer.start_as_current_span("Select deduplication candidates")
    async def get_deduplication_candidates(
        self,
        request: CandidateSelectionRequest,
        *,
        deep_deduplication: bool = False,
        request_timeout: float | None = None,
    ) -> CandidateSelectionResult:
        """Return ranked candidates with provenance, without persisting state."""
        trace_attribute(
            Attributes.CANDIDATE_SELECTION_DEEP_DEDUPLICATION, deep_deduplication
        )
        k = request.k or settings.dedup_scoring.candidate_k
        policy_name = (
            request.retrieval_policy or settings.dedup_scoring.default_retrieval_policy
        )
        policy = resolve_retrieval_policy(policy_name)
        # Set before any I/O: an errored span is still groupable by what it was running.
        trace_attribute(
            Attributes.CANDIDATE_SELECTION_RETRIEVAL_POLICY, policy_name.value
        )
        trace_attribute(Attributes.CANDIDATE_SELECTION_K_REQUESTED, k)

        (
            search_fields,
            self_id,
            identifier_lookups,
        ) = await self._resolve_candidate_selection_input(request.input)

        # Identifier matching remains available when bibliographic input cannot
        # pass the Elasticsearch searchability gate.
        identifier_matches: dict[UUID, dict[tuple, CandidateIdentifier]] = {}
        if policy.union_identifiers and identifier_lookups:
            identifier_matches = await self._union_identifier_matches(
                identifier_lookups, self_id=self_id
            )

        searchable = policy.is_input_searchable(search_fields)
        title_query = search_fields.title
        title_stopwords_only = False
        if searchable and policy.title_query_filters:
            # The cluster tokenises the title as the index did and drops what the
            # policy excludes. A title left empty (e.g. "To Be or Not") would
            # match on stopwords alone, so it is not searchable by title.
            terms = await self.es_uow.references.analyze_title(
                search_fields.title or "",
                filters=policy.title_query_filters,
                request_timeout=request_timeout,
            )
            title_query = " ".join(terms) or None
            title_stopwords_only = title_query is None
            searchable = not title_stopwords_only
        es_result = None
        # Only deep deduplication is bounded. The placeholder decision path does not
        # handle a stopped search, and the evaluation endpoint needs complete results.
        scoring = settings.dedup_scoring
        terminate_after = (
            scoring.retrieval_terminate_after if deep_deduplication else None
        )
        search_timeout = (
            scoring.retrieval_search_timeout_seconds if deep_deduplication else None
        )
        if searchable:
            query = build_candidate_canonical_search_query(
                search_fields.model_copy(update={"title": title_query}),
                scoring_config=settings.dedup_scoring,
                policy=policy,
                reference_id=self_id,
            )
            es_result = await self.es_uow.references.search_for_candidate_canonicals(
                query,
                k=k,
                track_total_hits=request.track_total_hits,
                request_timeout=request_timeout,
                terminate_after=terminate_after,
                search_timeout=search_timeout,
            )

        es_hits = es_result.hits if es_result else []
        es_scores = {hit.id: hit.score for hit in es_hits}
        es_ranks = {hit.id: rank for rank, hit in enumerate(es_hits, start=1)}

        # Identifier-only matches rank ahead of ES-scored matches for evaluator
        # visibility; everything carrying an ES score follows in score order.
        identifier_only_ids = [
            cid for cid in identifier_matches if cid not in es_scores
        ]
        ordered_ids = identifier_only_ids + [hit.id for hit in es_hits]

        hydrated_by_id: dict[UUID, Reference] = {}
        if request.hydrate and ordered_ids:
            hydrated = await self.sql_uow.references.get_hydrated(
                ordered_ids, enhancement_types=[EnhancementType.BIBLIOGRAPHIC]
            )
            hydrated_by_id = {reference.id: reference for reference in hydrated}

        candidates = []
        for rank, cid in enumerate(ordered_ids, start=1):
            routes: list[CandidateElasticsearchRoute | CandidateIdentifierRoute] = []
            if cid in es_scores:
                routes.append(
                    CandidateElasticsearchRoute(
                        policy=policy.name,
                        rank=es_ranks[cid],
                        score=es_scores[cid],
                    )
                )
            if cid in identifier_matches:
                routes.append(
                    CandidateIdentifierRoute(
                        matched_identifiers=list(identifier_matches[cid].values())
                    )
                )
            candidates.append(
                Candidate(
                    reference_id=cid,
                    rank=rank,
                    routes=routes,
                    reference=CandidateReferenceProjection.get_from_reference(
                        hydrated_by_id[cid]
                    )
                    if request.hydrate and cid in hydrated_by_id
                    else None,
                )
            )

        es_returned = len(es_hits)
        result = CandidateSelectionResult(
            retrieval_policy=policy.name,
            k_requested=k,
            input_searchability=InputSearchability(
                searchable=searchable,
                reason=_searchability_reason(
                    search_fields,
                    policy,
                    searchable=searchable,
                    title_stopwords_only=title_stopwords_only,
                ),
            ),
            diagnostics=CandidateSelectionDiagnostics(
                es_took_ms=es_result.took_ms if es_result else None,
                es_total_hits=es_result.total.value if es_result else None,
                es_returned=es_returned,
                identifier_returned=len(identifier_matches),
                candidate_count=len(ordered_ids),
                truncated=(es_result.total.value > es_returned) if es_result else False,
                kth_es_score=es_hits[k - 1].score if es_returned >= k else None,
                lowest_es_score=es_hits[-1].score if es_hits else None,
            ),
            candidates=candidates,
        )
        _trace_candidate_selection(
            result, search_fields, identifier_only_returned=len(identifier_only_ids)
        )
        return result

    async def _resolve_candidate_selection_input(
        self, selection_input: CandidateSelectionInput
    ) -> tuple[CandidateCanonicalSearchFields, UUID | None, list[IdentifierLookup]]:
        """Resolve request input into search fields, a self-id, and id lookups."""
        if selection_input.reference_id is not None:
            reference = await self.sql_uow.references.get_by_pk(
                selection_input.reference_id,
                preload=["enhancements", "identifiers"],
            )
            search_fields = (
                ReferenceSearchFieldsProjection.get_canonical_candidate_search_fields(
                    reference
                )
            )
            lookups = [
                IdentifierLookup.from_specific(linked.identifier)
                for linked in (reference.identifiers or [])
                if linked.identifier.identifier_type in _UNIONABLE_IDENTIFIER_TYPES
            ]
            return search_fields, reference.id, lookups

        search_fields = CandidateCanonicalSearchFields(
            title=selection_input.title,
            authors=selection_input.authors,
            publication_year=selection_input.publication_year,
        )
        lookups = [
            self._identifier_lookup_from_candidate(identifier)
            for identifier in selection_input.identifiers
            if identifier.identifier_type in _UNIONABLE_IDENTIFIER_TYPES
        ]
        return search_fields, selection_input.excluded_reference_id, lookups

    @staticmethod
    def _identifier_lookup_from_candidate(
        identifier: CandidateIdentifier,
    ) -> IdentifierLookup:
        """Normalise an input identifier into a lookup, canonicalising its value."""
        try:
            return IdentifierLookup.model_validate(identifier.model_dump())
        except ValueError as exc:
            msg = f"Invalid identifier for candidate selection: {identifier.identifier}"
            raise DeduplicationValueError(msg) from exc

    async def _union_identifier_matches(
        self,
        lookups: list[IdentifierLookup],
        *,
        self_id: UUID | None,
    ) -> dict[UUID, dict[tuple, CandidateIdentifier]]:
        """Exact-match identifiers in Postgres, resolved to canonical candidates."""
        matched_references = await self.sql_uow.references.find_with_identifiers(
            lookups,
            preload=["identifiers", "duplicate_decision"],
            match="any",
        )
        query_keys = {(lookup.identifier_type, lookup.identifier) for lookup in lookups}
        matches: dict[UUID, dict[tuple, CandidateIdentifier]] = {}
        for reference in matched_references:
            if reference.id == self_id:
                continue
            # Identifier matches are not restricted to canonical-at-rest records.
            # A duplicate match resolves to its canonical reference.
            if reference.is_canonical_like:
                canonical_id = reference.id
            elif (
                reference.duplicate_decision
                and reference.duplicate_decision.canonical_reference_id
            ):
                canonical_id = reference.duplicate_decision.canonical_reference_id
            else:
                msg = (
                    "Identifier match is a determined duplicate without a canonical "
                    "reference id. This should not happen."
                )
                raise DeduplicationError(msg)
            if canonical_id == self_id:
                continue
            bucket = matches.setdefault(canonical_id, {})
            for linked in reference.identifiers or []:
                key = (
                    linked.identifier.identifier_type,
                    str(linked.identifier.identifier),
                )
                if key in query_keys:
                    bucket[key] = CandidateIdentifier.from_specific(linked.identifier)
        return matches

    async def find_exact_duplicate(self, reference: Reference) -> Reference | None:
        """
        Find exact duplicate references for the given reference.

        This is *not* part of the regular deduplication flow but is used to circumvent
        importing and processing redundant references.

        Exact duplicates are defined in
        :attr:`app.domain.references.models.models.Reference.is_superset()`.
        A reference may have more than one exact duplicate, this just returns the first.

        :param reference: The reference to find duplicates for.
        :type reference: app.domain.references.models.models.Reference
        :return: The supersetting reference, or None if no duplicate was found.
        :rtype: app.domain.references.models.models.Reference | None
        """
        if not reference.identifiers:
            msg = "Reference must have identifiers to find duplicates."
            raise DeduplicationValueError(msg)

        # We can't be sure of low cardinality on "other" identifiers, so make sure
        # there's at least one defined identifier type.
        if not any(
            identifier.identifier.identifier_type != ExternalIdentifierType.OTHER
            for identifier in reference.identifiers
        ):
            logger.warning(
                "Reference did not have any non-other identifiers, exact duplicate "
                "search skipped."
            )
            return None

        # Find candidates using only non-"other" identifiers. The "other" type
        # index (ix_external_identifier_type_other) has poor selectivity at scale,
        # causing multi-second scans. is_superset validates the full match. (#604)
        candidates = await self.sql_uow.references.find_with_identifiers(
            [
                GenericExternalIdentifier.from_specific(identifier.identifier)
                for identifier in reference.identifiers
                if identifier.identifier.identifier_type != ExternalIdentifierType.OTHER
            ],
            preload=["identifiers", "all_enhancements", "duplicate_decision"],
        )

        # Now, find if any candidates are perfect supersets of the new reference.
        # Try canonical references first to form a nicer tree, but it's
        # not super important.
        for candidate in sorted(
            candidates,
            key=lambda candidate: (
                1
                if candidate.is_canonical is True
                else 0
                if candidate.is_canonical is False
                else -1
            ),
            reverse=True,
        ):
            if candidate.is_superset(reference):
                return candidate
        return None

    async def register_pending_import_decision(
        self,
        reference_id: UUID,
    ) -> ReferenceDuplicateDecision:
        """
        Register the initial PENDING decision for a newly ingested reference.

        Inserted directly because :meth:`map_duplicate_decision` takes only terminal
        determinations. Safe to bypass the guard: an inactive row displaces nothing.

        :param reference_id: The reference being ingested.
        :type reference_id: UUID
        :return: The registered duplicate decision
        :rtype: ReferenceDuplicateDecision
        """
        return await self.sql_uow.reference_duplicate_decisions.add(
            ReferenceDuplicateDecision(
                reference_id=reference_id,
                decision_authority=DuplicateDecisionAuthority.SYSTEM,
                decision_trigger=DuplicateDecisionTrigger.IMPORT,
                duplicate_determination=DuplicateDetermination.PENDING,
            )
        )

    async def register_exact_duplicate_import_decision(
        self,
        reference_id: UUID,
        canonical_reference_id: UUID,
    ) -> ReferenceDuplicateDecision:
        """
        Register a terminal EXACT_DUPLICATE decision for a reference not imported.

        Safe to bypass :meth:`map_duplicate_decision`: the reference is never stored
        as a row of its own, so it cannot already carry a decision to replace.

        :param reference_id: The reference that was not imported.
        :type reference_id: UUID
        :param canonical_reference_id: The reference it exactly duplicates.
        :type canonical_reference_id: UUID
        :return: The registered duplicate decision
        :rtype: ReferenceDuplicateDecision
        """
        return await self.sql_uow.reference_duplicate_decisions.add(
            ReferenceDuplicateDecision(
                reference_id=reference_id,
                decision_authority=DuplicateDecisionAuthority.SYSTEM,
                decision_trigger=DuplicateDecisionTrigger.IMPORT,
                duplicate_determination=DuplicateDetermination.EXACT_DUPLICATE,
                canonical_reference_id=canonical_reference_id,
                active_decision=True,
            )
        )

    async def select_candidate_canonicals(
        self,
        reference_id: UUID,
        *,
        deep_deduplication: bool = False,
        request_timeout: float | None = None,
    ) -> CandidateSelectionResult:
        """
        Select candidates and return their complete retrieval provenance.

        The caller sets the Elasticsearch budget: the duplicate decision shares
        this method and needs the patient client-wide timeout.
        """
        return await self.get_deduplication_candidates(
            CandidateSelectionRequest(
                input=CandidateSelectionInput(reference_id=reference_id),
                hydrate=False,
            ),
            deep_deduplication=deep_deduplication,
            request_timeout=request_timeout,
        )

    async def _placeholder_duplicate_determinator(
        self, candidate_selection: CandidateSelectionResult
    ) -> ReferenceDuplicateDeterminationResult:
        """
        Choose the first candidate only in tests; production returns unsearchable.

        This temporary behaviour is replaced by the deep-deduplication adjudicator.

        :param candidate_selection: Full candidate retrieval result.
        :type candidate_selection: CandidateSelectionResult
        :return: The result of the duplicate determination.
        :rtype: ReferenceDuplicateDeterminationResult
        """
        if candidate_selection.candidates and settings.env == Environment.TEST:
            return ReferenceDuplicateDeterminationResult(
                duplicate_determination=DuplicateDetermination.DUPLICATE,
                canonical_reference_id=candidate_selection.candidates[0].reference_id,
            )

        if (
            settings.env == Environment.TEST
            and candidate_selection.input_searchability.searchable
        ):
            return ReferenceDuplicateDeterminationResult(
                duplicate_determination=DuplicateDetermination.CANONICAL,
            )

        return ReferenceDuplicateDeterminationResult(
            duplicate_determination=DuplicateDetermination.UNSEARCHABLE,
            detail="Placeholder duplicate determinator used.",
        )

    async def determine_canonical_from_candidates(
        self,
        reference_duplicate_decision: ReferenceDuplicateDecision,
        candidate_selection: CandidateSelectionResult,
    ) -> ReferenceDuplicateDecision:
        """
        Determine a canonical reference from its candidates.

        :param reference_duplicate_decision: The decision to determine duplicates for.
        :type reference_duplicate_decision: ReferenceDuplicateDecision
        :param candidate_selection: Full retrieval result for the scoring path.
        :type candidate_selection: CandidateSelectionResult
        :return: The updated decision with the determination result.
        :rtype: ReferenceDuplicateDecision
        """
        if (
            reference_duplicate_decision.duplicate_determination
            in DuplicateDetermination.get_terminal_states()
        ):
            return reference_duplicate_decision

        duplicate_determination_result = await self._placeholder_duplicate_determinator(
            candidate_selection
        )

        return await self.sql_uow.reference_duplicate_decisions.update_by_pk(
            reference_duplicate_decision.id,
            detail=duplicate_determination_result.detail,
            duplicate_determination=duplicate_determination_result.duplicate_determination,
            canonical_reference_id=duplicate_determination_result.canonical_reference_id,
        )

    async def map_duplicate_decision(
        self,
        new_decision: ReferenceDuplicateDecision,
        *,
        allow_destructive_decision: bool = False,
    ) -> tuple[ReferenceDuplicateDecision, bool, ReferenceDuplicateDecision | None]:
        """
        Apply the persistence changes from the new duplicate decision.

        If the new decision is not terminal, it is not made active.

        :param new_decision: The new decision to apply.
        :type new_decision: ReferenceDuplicateDecision
        :param allow_destructive_decision: If True, bypass the conflict check that
            would otherwise create a DECOUPLED decision. Used by the manual
            endpoint.
        :type allow_destructive_decision: bool
        :return: The applied decision, whether it changed, and the previous active
            decision (now deactivated) if one existed.
        :rtype: tuple[ReferenceDuplicateDecision, bool,
            ReferenceDuplicateDecision | None]
        """
        if (
            new_decision.duplicate_determination
            not in DuplicateDetermination.get_terminal_states()
        ):
            msg = "Only terminal duplicate determinations can be mapped."
            raise DeduplicationValueError(msg)

        if new_decision.canonical_reference_id:
            if new_decision.canonical_reference_id == new_decision.reference_id:
                msg = "Cannot mark a reference as a duplicate of itself."
                raise DeduplicationValueError(msg)

            canonical_ref = await self.sql_uow.references.get_by_pk(
                new_decision.canonical_reference_id,
                preload=["duplicate_decision", "canonical_reference"],
            )
            if not canonical_ref.is_canonical:
                non_canonical_determination = (
                    canonical_ref.duplicate_decision.duplicate_determination
                    if canonical_ref.duplicate_decision
                    else "none"
                )
                msg = (
                    "Cannot mark as duplicate of a non-canonical reference. "
                    f"Reference {new_decision.canonical_reference_id} has "
                    f"active determination: {non_canonical_determination}."
                )
                raise DeduplicationValueError(msg)

        reference = await self.sql_uow.references.get_by_pk(
            new_decision.reference_id,
            preload=["duplicate_decision", "duplicate_references"],
        )
        active_decision = reference.duplicate_decision
        deactivated_decision = None

        # Preset to True, will be flipped if not changed
        decision_changed = True

        # Only the resolving branch reactivates: a decoupled proposal left active
        # would collide with the retained decision on the one-active-decision index.
        new_decision.active_decision = False

        if (
            active_decision
            and active_decision.decision_authority == DuplicateDecisionAuthority.PERSON
            and new_decision.decision_authority == DuplicateDecisionAuthority.SYSTEM
            and not allow_destructive_decision
        ):
            proposed_determination = new_decision.duplicate_determination
            new_decision.duplicate_determination = DuplicateDetermination.DECOUPLED
            new_decision.detail = (
                "Decouple reason: Automatic decisions cannot replace a person-made "
                "active decision. "
                f"Proposed determination: {proposed_determination.value}. "
                + (new_decision.detail if new_decision.detail else "")
            )
            decision_changed = False
        elif (
            active_decision
            and new_decision.duplicate_determination
            == DuplicateDetermination.UNSEARCHABLE
        ):
            # Failing to deduplicate is no reason to replace a decision.
            decision_changed = False
        elif (
            active_decision
            and active_decision.duplicate_determination
            == DuplicateDetermination.DUPLICATE
            and (
                # Duplicate is becoming canonical
                new_decision.duplicate_determination == DuplicateDetermination.CANONICAL
                or (
                    # Duplicate changes canonical reference
                    new_decision.duplicate_determination
                    == DuplicateDetermination.DUPLICATE
                    and active_decision.canonical_reference_id
                    != new_decision.canonical_reference_id
                )
            )
            and not allow_destructive_decision
        ):
            # Destructive change to the old canonical reference which now loses
            # a duplicate. Raise for manual review of the decision and the implications.
            new_decision.duplicate_determination = DuplicateDetermination.DECOUPLED
            new_decision.detail = (
                "Decouple reason: Existing duplicate decision changed. "
                + (new_decision.detail if new_decision.detail else "")
            )
        elif (
            new_decision.duplicate_determination == DuplicateDetermination.DUPLICATE
            and reference.has_duplicates
        ):
            # A canonical reference with duplicates has been flagged as a duplicate.
            # A future implementation may merge duplicate trees here, for now let's flag
            # for manual review.
            new_decision.duplicate_determination = DuplicateDetermination.DECOUPLED
            new_decision.detail = (
                "Decouple reason: Reference has existing duplicates and cannot "
                "become a duplicate itself. Remap existing duplicates before retrying. "
                + (new_decision.detail if new_decision.detail else "")
            )
        else:
            if active_decision:
                if (
                    active_decision.duplicate_determination
                    == new_decision.duplicate_determination
                    and active_decision.canonical_reference_id
                    == new_decision.canonical_reference_id
                ):
                    decision_changed = False
                active_decision.active_decision = False
                deactivated_decision = active_decision
            new_decision.active_decision = True

        # Update in-place, it's just easier
        if active_decision:
            await self.sql_uow.reference_duplicate_decisions.merge(active_decision)
        new_decision = await self.sql_uow.reference_duplicate_decisions.merge(
            new_decision
        )

        return new_decision, decision_changed, deactivated_decision

    async def shortcut_deduplication_using_identifiers(  # noqa: PLR0912
        self,
        reference_duplicate_decision: ReferenceDuplicateDecision,
        trusted_unique_identifier_types: set[ExternalIdentifierType],
    ) -> list[ReferenceDuplicateDecision] | None:
        """
        Deduplicate the given reference using trusted unique identifiers.

        This shortcuts the regular deduplication flow. It runs whenever a pending
        decision is processed, which is on import and through the invoke API.

        This is a very powerful operation and should only be used with identifier types
        that are certain to be unique and reliable. Misuse can lead to incorrect
        duplicate relationships that are hard to correct.

        The search will likely return multiple references ("candidates"),
        to be handled by:

        **Terminal Cases:**

        **A.** If they all belong to the same duplicate relationship graph, the given
        reference will be marked as duplicate of that graph's canonical reference.

        **B.** If they belong to more than one duplicate relationship graph, the given
        reference is marked as decoupled for manual review, as it indicates disconnected
        duplicate relationship graphs and undermines the assumption of the shortcut.

        **C.** If none of them belong to a duplicate relationship graph, the given
        reference becomes the canonical of a new duplicate relationship graph including
        all candidates.

        **D.** If some of them belong to a single duplicate relationship graph and some
        don't, the non-graph references are marked as duplicates of the canonical of
        the graph.


        **Non-terminal Cases:**

        **E.** Finally, if the given reference has no trusted identifiers or no
        candidates are found, no action is taken and regular deduplication continues.


        :param reference: The reference to deduplicate.
        :type reference: app.domain.references.models.models.Reference
        :param trusted_unique_identifier_types: The identifier types considered
            trusted unique identifiers.
        :type trusted_unique_identifier_types: set[ExternalIdentifierType]
        :return: The generated duplicate decisions, if any.
        :rtype: list[ReferenceDuplicateDecision] | None
        """
        if reference_duplicate_decision.duplicate_determination != (
            DuplicateDetermination.PENDING
        ):
            msg = "Shortcut deduplication can only be run on pending decisions."
            raise DeduplicationValueError(msg)

        reference = await self.sql_uow.references.get_by_pk(
            reference_duplicate_decision.reference_id,
            preload=["identifiers", "duplicate_decision"],
        )
        if not reference.identifiers:
            # No identifiers so we can't deduplicate
            return None

        trusted_identifiers = [
            GenericExternalIdentifier.from_specific(identifier.identifier)
            for identifier in reference.identifiers
            if identifier.identifier.identifier_type in trusted_unique_identifier_types
        ]
        candidates = await self.sql_uow.references.find_with_identifiers(
            trusted_identifiers,
            preload=["duplicate_decision"],
            match="any",
        )
        candidates = [
            candidate for candidate in candidates if candidate.id != reference.id
        ]
        if not candidates:
            if not trusted_identifiers:
                # No trusted identifiers to shortcut with, fall through to ES
                return None
            # Has trusted identifiers but no existing matches - new unique reference
            # Skip ES deduplication entirely since the trusted identifier guarantees
            # uniqueness within its source (e.g., OpenAlex W-ID)
            reference_duplicate_decision.duplicate_determination = (
                DuplicateDetermination.CANONICAL
            )
            reference_duplicate_decision.detail = (
                "New reference with trusted identifier(s), no existing matches"
            )
            reference_duplicate_decision, _, _ = await self.map_duplicate_decision(
                reference_duplicate_decision
            )
            return [reference_duplicate_decision]

        canonical_ids, undeduplicated_ids = set(), set()
        for candidate in candidates:
            if (
                not candidate.duplicate_decision
                or candidate.duplicate_decision.duplicate_determination
                == DuplicateDetermination.UNSEARCHABLE
            ):
                undeduplicated_ids.add(candidate.id)
            elif candidate.is_canonical:
                canonical_ids.add(candidate.id)
            elif candidate.duplicate_decision.canonical_reference_id:
                # Duplicate — use the decision's direct canonical reference ID
                canonical_ids.add(candidate.duplicate_decision.canonical_reference_id)

        if len(canonical_ids) > 1:
            return [
                await self.sql_uow.reference_duplicate_decisions.update_by_pk(
                    reference_duplicate_decision.id,
                    duplicate_determination=DuplicateDetermination.DECOUPLED,
                    detail=(
                        "Multiple canonical references found for trusted unique "
                        "identifiers. This may indicate we have disconnected duplicate "
                        "relationship graphs. Manual review required. Canonical IDs: "
                        f"{', '.join(
                            str(canonical_id) for canonical_id in canonical_ids
                        )}"
                    ),
                )
            ]

        if not canonical_ids:
            # No canonicals found, make this reference the canonical
            canonical_id = reference.id
            reference_duplicate_decision.duplicate_determination = (
                DuplicateDetermination.CANONICAL
            )
            reference_duplicate_decision.detail = (
                "Shortcutted with trusted identifier(s)"
            )

            reference_duplicate_decision, _, _ = await self.map_duplicate_decision(
                reference_duplicate_decision
            )
        else:
            # Exactly one canonical found, make this reference a duplicate of it
            canonical_id = canonical_ids.pop()
            reference_duplicate_decision.duplicate_determination = (
                DuplicateDetermination.DUPLICATE
            )
            reference_duplicate_decision.canonical_reference_id = canonical_id
            reference_duplicate_decision.detail = (
                "Shortcutted with trusted identifier(s)"
            )
            reference_duplicate_decision, _, _ = await self.map_duplicate_decision(
                reference_duplicate_decision
            )

        # Map any undeduplicated candidates as duplicates of the canonical
        # Guard: bulk-fetch active decisions to skip candidates another worker
        # already decided. Uses a scalar SELECT to bypass the ORM identity map
        # and see the latest committed state under READ COMMITTED.
        # UNSEARCHABLE decisions are not skipped — they should be pulled into
        # the duplicate graph.
        dedup_repo = self.sql_uow.reference_duplicate_decisions
        existing_decisions = await dedup_repo.get_active_decision_determinations(
            undeduplicated_ids
        )

        side_effect_decisions = []
        for candidate_id in undeduplicated_ids:
            existing_determination = existing_decisions.get(candidate_id)
            if (
                existing_determination is not None
                and existing_determination != DuplicateDetermination.UNSEARCHABLE
            ):
                logger.info(
                    "Candidate already has active non-UNSEARCHABLE "
                    "decision, skipping side-effect.",
                    candidate_id=str(candidate_id),
                    existing_determination=existing_determination,
                )
                continue

            decision, _, _ = await self.map_duplicate_decision(
                ReferenceDuplicateDecision(
                    reference_id=candidate_id,
                    decision_authority=DuplicateDecisionAuthority.SYSTEM,
                    # Same processing run as the proxy reference's decision, so the
                    # same trigger. Legacy decisions have no trigger to copy.
                    decision_trigger=(
                        reference_duplicate_decision.decision_trigger
                        if reference_duplicate_decision.decision_trigger
                        != DuplicateDecisionTrigger.UNCLASSIFIED
                        else DuplicateDecisionTrigger.IMPORT
                    ),
                    duplicate_determination=DuplicateDetermination.DUPLICATE,
                    canonical_reference_id=canonical_id,
                    detail=(
                        f"Shortcutted via proxy reference {reference.id} "
                        "with trusted identifier(s)"
                    ),
                )
            )
            side_effect_decisions.append(decision)

        return [reference_duplicate_decision, *side_effect_decisions]
