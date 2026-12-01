.. _export-procedure:

Exporting References
====================

.. contents:: Table of Contents
    :depth: 2
    :local:

An export writes references to a file you can download, as JSON Lines (the default) or RIS. You can export every reference matching a search, or a list of references you name. Both run in the background: you request the export, poll until it completes, then download the result.

The export endpoints require :doc:`authentication <oauth>`. We recommend using the :doc:`SDK <../sdk/sdk>` to call them, though the `underlying API <https://api.evidence-repository.org/redoc#tag/exports>`_ is also available. Endpoint paths on this page are relative to the versioned API root, for example ``https://api.evidence-repository.org/v1``.

Limits
------

.. csv-table::
    :header: "Export", "Permission", "Limit"

    "Search", "``reference.reader``", "10,000 references"
    "Search", "``reference.reader`` and ``reference.large_export.requester``", "1,000,000 references"
    "List of references", "``reference.reader``", "10,000 references"

A search export counts its matches before it starts and is refused if they exceed your limit, rather than cut short at the limit.

The limits, chunk size and link lifetime on this page are the current settings and may change. The `API documentation <https://api.evidence-repository.org/redoc#tag/exports>`_ always states the limits in force.

.. _large-exports:

Getting larger exports
^^^^^^^^^^^^^^^^^^^^^^

The Evidence Repository website (``data.evidence-repository.org``) exports up to 10,000 references at a time. To export more, request the export through the API with the ``reference.large_export.requester`` permission. This permission is granted on request: :ref:`reach out <oauth-provisioning>`, naming the environments you need it in.


Exporting a Search
------------------

Requesting
^^^^^^^^^^

The ``POST /references/search/exports/`` endpoint accepts the same parameters as the :ref:`query string search <search-procedure>`, except ``page``, along with an ``export_format`` of ``jsonl`` (the default) or ``ris``. References are written in the order the search returns them, so ``sort`` applies.

The response carries the ``id`` of the export and a ``status`` of ``pending``.

A search matching more references than you may export is refused: with ``403`` if it matches more than 10,000 and you do not hold ``reference.large_export.requester``, or with ``400`` if it matches more than the large export limit. Narrow the search, or split it into several exports, for instance by publication year.

Tracking Progress
^^^^^^^^^^^^^^^^^

The ``GET /references/search/exports/{id}/`` endpoint returns the export and its ``status``, which moves from ``pending`` to ``running`` and then to ``completed`` or ``failed``.

A ``failed`` export gives the reason in ``error``, or in the ``error`` of the chunk that failed. It is not resumed, so request the export again.

.. seealso::
    :class:`SearchExportRead <libs.sdk.src.destiny_sdk.references.SearchExportRead>`

Downloading
^^^^^^^^^^^

An export is produced as one or more ``chunks``. Each chunk is a file with its own ``status`` and, once it completes, a signed ``result_url``.

- An export of up to 10,000 references has a single chunk. Its URL is also given as the ``result_url`` of the export.
- A larger export is split into chunks of 1,000 references and has no ``result_url`` of its own. Download each chunk and join them in ``chunk_index`` order to get the whole export. Chunks complete independently, so you can download the finished ones while the rest are running.

Each ``result_url`` is a download link that needs no token and works for one hour. If a link has expired, poll the export again to get a new one.

SDK Example Usage
^^^^^^^^^^^^^^^^^

The SDK has no dedicated export methods yet, so this uses the :meth:`underlying client <libs.sdk.src.destiny_sdk.client.OAuthClient.get_client>`:

.. code-block:: python

    # Requires destiny-sdk>=0.19.2
    import time

    import httpx2
    from destiny_sdk.client import OAuthClient
    from destiny_sdk.references import ExportStatus, SearchExportRead

    client = OAuthClient(env="production").get_client()

    response = client.post(
        "/references/search/exports/",
        params={"q": "climate change AND health", "sort": "-publication_year"},
    )
    response.raise_for_status()
    export = SearchExportRead.model_validate(response.json())

    while export.status in (ExportStatus.PENDING, ExportStatus.RUNNING):
        time.sleep(10)
        response = client.get(f"/references/search/exports/{export.id}/")
        response.raise_for_status()
        export = SearchExportRead.model_validate(response.json())

    if export.status == ExportStatus.FAILED:
        chunk_errors = [chunk.error for chunk in export.chunks if chunk.error]
        raise RuntimeError(export.error, *chunk_errors)

    with open("export.jsonl", "wb") as file:
        for chunk in export.chunks:
            download = httpx2.get(str(chunk.result_url))
            download.raise_for_status()
            file.write(download.content)

A large export can take longer to download than its links last. If a download is refused, poll again for new links and carry on from that chunk.


Exporting a List of References
------------------------------

The ``POST /references/exports/`` endpoint takes a JSON array of up to 10,000 reference IDs as its body, along with the same ``export_format`` parameter. An empty list, or one naming a reference that does not exist, is rejected.

Poll ``GET /references/exports/{id}/`` in the same way. This export is always a single file, given as its ``result_url``.

.. seealso::
    :class:`ReferenceExportRead <libs.sdk.src.destiny_sdk.references.ReferenceExportRead>`


File Contents
-------------

Each reference is written in its :ref:`deduplicated <deduplicated-projection>` form, limited to what your permissions let you see.

- ``jsonl`` files hold one :class:`Reference <libs.sdk.src.destiny_sdk.references.Reference>` per line.
- ``ris`` files hold one RIS record per reference.
