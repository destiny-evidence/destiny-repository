Search
======

.. contents:: Table of Contents
    :depth: 3
    :local:


Search Procedures
-----------------

.. _search-procedure:

API Query String Search
^^^^^^^^^^^^^^^^^^^^^^^

The simplest API interface for searching references is the `query string search <https://api.evidence-repository.org/redoc#tag/search/operation/search_references_v1_references_search__get>`_ at `/v1/references/search/`. This endpoint requires :doc:`authentication <oauth>`.

Parameters
""""""""""

The only required parameter is the query string ``q``. Additional optional parameters can be provided to filter, sort, and page through results.

.. _query-string:

Query String (required)
_____________________________

The ``q`` parameter is a query string in the `Lucene syntax <https://www.elastic.co/guide/en/elasticsearch/reference/current/query-dsl-query-string-query.html#query-string-syntax>`_.

At it's simplest, this can be a simple keyword search, which will search over ``title`` and ``abstract``:

.. code-block::

    # Get references with "climate change" anywhere in the title or abstract:
    ?q=climate change

    # Get references with both "climate change" and "health" anywhere in the title or abstract:
    ?q=climate change AND health

.. note::
    Query parameters must be `URL-encoded <https://www.w3schools.com/tags/ref_urlencode.ASP>`_. For example, spaces must be encoded as ``%20`` or ``+``. Most HTTP client libraries will do this automatically.

More complex queries can be constructed using the search syntax and the set of :ref:`searchable fields <search-fields>`.

.. code-block::

    # Get references with "climate", "climatology" etc in the title and either "John Doe" or "Jane Smith" as an author:
    ?q=title:"climat*" AND authors:("John Doe" OR "Jane Smith")

    # Get references with "adaptation" or "mitigation" in the abstract that haven't yet been classified against the `Intervention` taxonomy:
    ?q=abstract:(adaptation OR mitigation) AND NOT evaluated_schemes:classification:taxonomy:Intervention

    # Get references with "climate change" in any order and a typoed "health":
    ?q="change climate"~2 AND helth~

Start Year and End Year
__________________________________________________

The minimum and maximum publication years (inclusive) for references to return.

.. code-block::

    # Get references published from 2015 onwards:
    ?q=...&start_year=2015

    # Get references published up to and including 2020:
    ?q=...&end_year=2020

    # Get references published from 2015 to 2020:
    ?q=...&start_year=2015&end_year=2020

Annotations
__________________________

The ``annotation`` parameter can be used to filter results based on their annotations.

These are provided in the format ``<scheme>[/<label>][@score]``.

- If an annotation is provided without a score, results will be filtered for that annotation being true
- If a score is specified, results will be filtered for that annotation having a score greater than or equal to the given value.
- If the label is omitted, results will be filtered if any annotation with the given scheme is true.

Multiple annotations can be provided; they will be combined using a logical ``AND``.

.. code-block::

    # Get references annotated with `classification:taxonomy:Outcomes/Stroke` as true:
    ?q=...&annotation=classification:taxonomy:Outcomes/Stroke

    # Get references with an inclusion:destiny score of at least 0.8:
    ?q=...&annotation=inclusion:destiny@0.8

    # Get references annotated with `classification:taxonomy:Outcomes/Stroke` as true and inclusion:destiny as true:
    ?q=...&annotation=classification:taxonomy:Outcomes/Stroke&annotation=inclusion:destiny

Concepts
__________________________

The ``concept`` parameter filters results by their linked-data concept URIs (matched against the ``linked_data_concepts`` field).

- Each ``concept`` value is a fully-qualified concept URI, or a comma-separated list of URIs.
- Within a single ``concept`` value, URIs are combined using a logical ``OR`` - a reference matches if it carries any one of them.
- Multiple ``concept`` parameters are combined using a logical ``AND`` - a reference must match each one.

.. code-block::

    # Get references annotated with the C00001 concept:
    ?q=...&concept=https://vocab.evidence-repository.org/scheme/C00001

    # Get references annotated with either the C00001 or C00002 concept:
    ?q=...&concept=https://vocab.evidence-repository.org/scheme/C00001,https://vocab.evidence-repository.org/scheme/C00002

    # Get references annotated with (C00001 OR C00002) AND a third concept:
    ?q=...&concept=https://vocab.evidence-repository.org/scheme/C00001,https://vocab.evidence-repository.org/scheme/C00002&concept=https://vocab.evidence-repository.org/scheme/C00003

Countries, World Bank Regions and Income Groups
_______________________________________________

These parameters filter results by country, or by the World Bank region or income group derived from each country.

.. list-table::
    :header-rows: 1

    * - Parameter
      - Matches on
      - Accepted values
    * - ``country``
      - ``linked_data_countries``
      - ISO 3166-1 alpha-2 codes. Validated for shape only (two letters).
    * - ``country_wb_region``
      - ``linked_data_country_wb_regions``
      - ``EAS``, ``ECS``, ``LCN``, ``MEA``, ``NAC``, ``SAS``, ``SSF``
    * - ``country_wb_income_group``
      - ``linked_data_country_wb_income_groups``
      - ``HIC``, ``UMC``, ``LMC``, ``LIC``

All three behave the same way:

- Each value is a single code, or a comma-separated list of codes.
- Within a single value, codes are combined using ``OR``; multiple parameters AND, including across different parameters.
- Codes are uppercased on input, so ``us`` and ``US`` both match. Codes outside the accepted values return ``400``.
- Regions and income groups are the World Bank's current classification of each country, not the classification when the research was published.

.. code-block::

    # Get references tagged with the United States:
    ?q=...&country=US

    # Get references tagged with the United States, the UK, or France:
    ?q=...&country=US,GB,FR

    # Get references tagged with (US OR GB) AND (FR OR DE):
    ?q=...&country=US,GB&country=FR,DE

    # Get references tagged with North America or East Asia & Pacific:
    ?q=...&country_wb_region=NAC,EAS

    # Get references tagged with Sub-Saharan Africa AND a low-income country
    # (not necessarily the same country):
    ?q=...&country_wb_region=SSF&country_wb_income_group=LIC

Page
_____________

The page number of results to return, indexed from 1.

If omitted, defaults to the first page.

.. code-block::

    # Get the 41st to 60th results:
    ?q=...&page=3

Page size
_____________

The number of results per page, up to 100. If omitted, defaults to 20.

Don't change the page size while paging through a search.

.. code-block::

    # Get the 101st to 150th results:
    ?q=...&page=3&page_size=50

Sort
_____________

The field(s) to sort the results by.

Multiple sort fields can be provided; they will be applied in the order given.

If ``sort`` is omitted, results default to ``relevance`` in descending order.

Sort by mapped fields
    Mapped fields (such as ``publication_year`` or ``inclusion_destiny``)
    sort in **ascending** order. Prefix a field with ``-`` to sort it in **descending**
    order instead.

Sorting by relevance
    The special ``relevance`` key sorts by the search engine's relevance score rather
    than a mapped field. Unlike mapped fields, ``relevance`` defaults to **descending**
    order to provide best matches first. To reverse this and return the least relevant results
    first, prefix it as ``-relevance``.

Any of the :ref:`searchable fields <search-fields>` may be sorted on, except free-text
fields (``title``, ``abstract``, ``authors`` and ``linked_data_labels``), which cannot be
used as sort keys.

.. code-block::

    # Sort by relevance, same as no sort parameter:
    ?q=...&sort=relevance

    # Sort by publication year descending:
    ?q=...&sort=-publication_year

    # Sort by publication year ascending, then inclusion score descending:
    ?q=...&sort=publication_year&sort=-inclusion_destiny

    # Sort by relevance first, then break ties by newest publication year:
    ?q=...&sort=relevance&sort=-publication_year

Returns
"""""""

Returns a :class:`ReferenceSearchResult <libs.sdk.src.destiny_sdk.references.ReferenceSearchResult>` object.

Limitations
"""""""""""

Pagination is limited to the first ``page.max_result_window`` results, currently
10,000. The :class:`total <libs.sdk.src.destiny_sdk.search.SearchResultTotal>` counts
all matching references exactly, including matches beyond that limit. To find how many
pages can be reached, clamp the total to the window and divide by the page size.
To retrieve every match, :ref:`export the search <export-procedure>`.

.. _facets-procedure:

API Facet Counts
^^^^^^^^^^^^^^^^

The `facets endpoint <https://api.evidence-repository.org/redoc#tag/search/operation/count_facets_for_search_v1_references_search_facets__get>`_ at `/v1/references/search/facets/` returns per-facet term counts across the references matching the search.

Accepts the same filter parameters as `/v1/references/search/` plus one or more ``facet`` values. Only the requested facet types appear in the response. ``facet=concepts`` also requires a ``vocabulary`` URI, and counts only that vocabulary's concepts.

.. code-block::

    # Count the vocabulary's concepts across all references matching a query:
    ?q=climate&facet=concepts&vocabulary=https://vocab.evidence-repository.org/published/01935f56-2c8e-7000-8000-000000000001/vocabulary.ttl

Sibling-aware facet counts
__________________________

When you filter on a field *and* request that field's facet, the bucket counts show what you'd see if your selection were toggled - not the co-occurrence under your filter. The behaviour is OR within a sibling family and AND with everything else.

There are two flavours, distinguished by how siblings are defined:

**Concepts.** A concept's siblings are every member of its scheme in the SKOS vocabulary. Each ``concept=`` parameter is one scheme's selection.

For example, ``concept=Botany,Zoology`` AND ``concept=Africa`` with ``facet=concepts``:

- The Botany/Zoology group's counts show every concept in the Topics scheme (Biology, Chemistry, Botany, Zoology, Microbiology, …) as if you swapped the selection, with the Africa filter still applied.
- The Africa group's counts show every concept in the Region scheme (Africa, Asia, Europe, …), with the (Botany OR Zoology) filter still applied.
- An "unselected" bucket surfaces any other of the vocabulary's concepts present on the matching references.

.. code-block::

    # (Botany OR Zoology) AND Africa, with sibling-aware concept counts.
    ?q=*&concept=https://vocab.evidence-repository.org/Botany,https://vocab.evidence-repository.org/Zoology
        &concept=https://vocab.evidence-repository.org/Africa
        &facet=concepts
        &vocabulary=https://vocab.evidence-repository.org/published/01935f56-2c8e-7000-8000-000000000001/vocabulary.ttl

Restrictions (400 on violation):

1. URIs inside one ``concept=`` must belong to the same scheme.
2. Different ``concept=`` filters must be in different schemes.
3. Every URI must resolve in the supplied vocabulary.

**Countries, WB regions and WB income groups.** There's no vocabulary hierarchy here - the entire field is treated as one sibling family.

.. code-block::

    ?q=*&country=KE&facet=countries

Restrictions (400 on violation):

1. Only a single OR'd filter is supported when requesting the facet counts.

Returns
""""""""""

Returns a :class:`ReferenceFacetResult <libs.sdk.src.destiny_sdk.references.ReferenceFacetResult>` object. Each bucket's count is "references matching if you toggled this value's selection state and left everything else alone."

Pass ``totals=true`` to also get exact ``totals``:

- ``totals.search`` is the number of references matching the search. Sibling-aware buckets can be larger, because they ignore the facet's own selection.
- ``totals.mapped`` is only returned with ``axes``. It's the number of references with a value on every axis. With two axes it matches ``totals.mapped`` from ``/cross-facets/``.

Pass two ``axes`` for an evidence map, in the same format as ``/cross-facets/``, or one for a single-axis map like a country heat map:

.. code-block::

    # Country counts, plus the number of references with any country.
    ?q=*&facet=countries&axes=countries&totals=true

Limitations
""""""""""""

Each facet returns at most ``ES_AGGREGATION_MAX_BUCKETS`` buckets (default 1000). If the requested vocabulary's concept set exceeds the limit, the request is refused rather than silently truncated.

.. _cross-facets-procedure:

API Cross-Facet Counts
^^^^^^^^^^^^^^^^^^^^^^^

The cross-facets endpoint at `/v1/references/search/cross-facets/` cross-tabulates two axes over the references matching the search, for evidence maps. It accepts the same filter parameters as `/v1/references/search/` plus two ``axes``.

Each axis is one of:

* a concept-scheme URI
* the literal ``countries``
* the literal ``country_wb_regions``
* the literal ``country_wb_income_groups``

Mixed types are allowed. When an axis is a concept-scheme URI, supply ``vocabulary=`` — its concepts scope that axis (via the SKOS membership of the scheme, at every depth). Cell values are reported in the same order the axes are given.

.. code-block::

    # WHO region x thematic focus, across malaria references since 2015:
    ?q=malaria
        &axes=https://vocab.evidence-repository.org/scheme/WHORegion
        &axes=https://vocab.evidence-repository.org/scheme/Themes
        &vocabulary=https://vocab.evidence-repository.org/vocabulary/v1
        &start_year=2015

Counting is simpler than the facets endpoint: each returned cell is a strict intersection - references matching both its axis values, all panel filters and the query string. Only non-zero cells are returned.

Returns
""""""""""

Returns a :class:`ReferenceCrossFacetResult <libs.sdk.src.destiny_sdk.references.ReferenceCrossFacetResult>`: two exact ``totals`` plus the non-zero ``{axes, count}`` cells (``axes`` is a 2-tuple in the requested order), sorted by descending count. ``totals.search`` counts every reference matching the search; ``totals.mapped`` counts the subset with a value on both axes. Cells may sum to more than ``totals.mapped`` because a reference can carry multiple values on an axis, but never to less.

Restrictions (400 on violation):

1. A concept-scheme axis requires ``vocabulary=`` (whose host must be a subdomain of the configured vocabulary host), and the scheme must resolve to at least one concept in it.
2. A matrix whose bucket count would exceed ``ES_CROSS_FACET_MAX_CELLS`` (default 50,000) is refused rather than aborting server-side.

.. _lookup-procedure:

API Lookup
^^^^^^^^^^

Though not strictly a `search`, the `lookup endpoint <https://api.evidence-repository.org/redoc#tag/v1/operation/lookup_references_v1_references__get>`_ at `/v1/references/` can be used to retrieve references by their identifiers. This endpoint requires :doc:`authentication <oauth>`.

Parameters
""""""""""

Identifiers (required)
____________________________________

The identifier(s) to look up. Multiple identifiers can be provided, either in a comma-separated list or as multiple parameters.

Identifiers are in the format ``[[<other>:]<type>:]<identifier>``:

- If looking up a reference by its Destiny UUID id, no type prefix is needed: ``09547790-7dfe-455e-a8df-5dca91963a5b``.
- If looking up a reference by a supported :class:`identifier type <libs.sdk.src.destiny_sdk.identifiers.ExternalIdentifierType>`, the type must be prefixed: ``doi:10.1000/xyz123``.
- If looking up a reference by a custom identifier type, the type must be prefixed with ``other:``: ``other:custom:internal-id-001``.


Returns
"""""""

Returns a list of :class:`Reference <libs.sdk.src.destiny_sdk.references.Reference>` objects in :ref:`deduplicated <deduplicated-projection>` form.

Limitations
"""""""""""

There is a hard cap of 100 identifiers per request. If more are needed, multiple requests must be made.

.. _search-fields:


Search Fields
-------------

Search Field Selection
^^^^^^^^^^^^^^^^^^^^^^

References may have multiple sources of information, so search fields are collapsed into a single set of searchable fields. The relevant data is prioritised by:

- Fields provided on the :doc:`canonical reference <deduplication>` are prioritised over those on duplicate references.
- Then, the most recently added data is prioritised.


Bibliographic
^^^^^^^^^^^^^

.. autoattribute:: app.domain.references.models.es.ReferenceSearchFieldsMixin.title
    :no-index:
    :annotation: str

.. autoattribute:: app.domain.references.models.es.ReferenceSearchFieldsMixin.authors
    :no-index:
    :annotation: list[str]

.. autoattribute:: app.domain.references.models.es.ReferenceSearchFieldsMixin.publication_year
    :no-index:
    :annotation: int

Abstract
^^^^^^^^

.. autoattribute:: app.domain.references.models.es.ReferenceSearchFieldsMixin.abstract
    :no-index:
    :annotation: str

Annotations
^^^^^^^^^^^

.. autoattribute:: app.domain.references.models.es.ReferenceSearchFieldsMixin.annotations
    :no-index:
    :annotation: list[str]

.. autoattribute:: app.domain.references.models.es.ReferenceSearchFieldsMixin.evaluated_schemes
    :no-index:
    :annotation: list[str]

.. autoattribute:: app.domain.references.models.es.ReferenceSearchFieldsMixin.inclusion_destiny
    :no-index:
    :annotation: float[0-1]

Linked Data
^^^^^^^^^^^

.. autoattribute:: app.domain.references.models.es.ReferenceSearchFieldsMixin.linked_data_concepts
    :no-index:
    :annotation: list[str]

.. autoattribute:: app.domain.references.models.es.ReferenceSearchFieldsMixin.linked_data_labels
    :no-index:
    :annotation: list[str]

.. autoattribute:: app.domain.references.models.es.ReferenceSearchFieldsMixin.linked_data_evaluated_properties
    :no-index:
    :annotation: list[str]

.. autoattribute:: app.domain.references.models.es.ReferenceSearchFieldsMixin.linked_data_countries
    :no-index:
    :annotation: list[str]

.. autoattribute:: app.domain.references.models.es.ReferenceSearchFieldsMixin.linked_data_country_wb_regions
    :no-index:
    :annotation: list[str]

.. autoattribute:: app.domain.references.models.es.ReferenceSearchFieldsMixin.linked_data_country_wb_income_groups
    :no-index:
    :annotation: list[str]
