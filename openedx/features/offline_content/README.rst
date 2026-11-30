Offline content
===============

Archives of course blocks that the Open edX mobile applications download and render offline. The CMS
generates them when a course is published; the LMS announces them through the mobile API. The architecture
is in `ADR-003`_; what exists today is the manifest and its lifecycle, with its read API; rendering and
packaging follow.

The manifest
------------

One ``OfflineCourse`` row per course holds an opaque version that moves whenever an archive of the course
changes or goes away, so the applications can tell from one value whether to look again. One ``OfflineArchive``
row per leaf block of a published course, which references its course's row, records whether the block has an
offline archive (``pending``, ``generated``, ``unsupported`` or ``failed``, with the reason), where the archive
is, its size, its content hash and what was left out of it. The row is what the mobile API reads and what
generation compares against; the storage is never listed to answer a request. Both are browsable in the Django
admin under *Offline Content*.

The models are private: other code goes through ``api.py``, which returns plain values and the data classes of
``data.py``. Its ``get_course_versions`` and ``get_generated_archives`` read the manifest in one query each;
``generate_course`` and ``prune_course`` keep it in line with the published course, and every read and write
they make of it is in ``manifest.py``.

Enabling it
-----------

The course waffle flag ``offline_content.enable_offline_content`` is a site-wide switch that can be overridden
per organisation or per course: with it off nothing is generated, and in the design nothing is served either
(nothing serves archives yet). Generation also needs the course's *Mobile Course Available* setting, so a
course that is not available on mobile gets no archives. With the flag on, every publish of the course
enqueues one generation task on the CMS workers. The task has no request, so only the flag's *Everyone*
setting and the course and organisation overrides turn generation on; its *Staff*, *Superusers*, *Testing*
and percentage settings never do.

Settings
--------

Archives are written and read through ``STORAGES["offline_content"]`` when it is defined, else through the
default storage. The LMS and the CMS must resolve the same storage: the same ``STORAGES["offline_content"]`` in
both, or a default storage they share (with the platform's defaults their media directories differ). The storage
needs no public access; in the default storage, archives are as reachable as the platform's other media, so to
keep them private a deployment defines ``STORAGES["offline_content"]`` with a private backend. Archive names are
made of digests of the course key, the usage key and the content, never of author-controlled strings.

Operating it
------------

``python manage.py cms generate_offline_content --course <key>`` or ``--all`` back-fills courses;
``--prune`` removes the rows and archives that must no longer exist (flag off, course not available on mobile,
course gone, block no longer published). ``--all`` takes the courses of the split modulestore's course index in
key order, a page at a time, and ``--start-after <key>`` resumes an interrupted run after the last course it
printed; with ``--prune`` it takes the courses of the manifest. Passes over one course run one at a time; a pass
that finds the course published again since it read it writes nothing and leaves the work to the next one.

.. _ADR-003: docs/003-offline-content-generation-architecture.rst
