Speed Up a Full Studio Reindex: Bounded In-Flight Tasks and Tag Prefetch
########################################################################

Status
******

Draft

Context
*******

``./manage.py cms reindex_studio`` enqueues the Celery task
``rebuild_index_incremental``, which runs ``rebuild_index(incremental=True)``.
Incremental population is the only mode. It writes directly into the live
``studio_content`` index (there is no ``_new`` index and no swap) and records
each finished course or library in ``IncrementalIndexCompleted`` so that an
interrupted run can resume.

``rebuild_index()`` indexes courses one at a time. ``index_course()`` builds the
documents for one course, sends them with one ``add_documents`` call, and then
calls ``_wait_for_meili_task()``, which blocks until Meilisearch has finished
that task. Only after that does ``rebuild_index()`` create the
``IncrementalIndexCompleted`` row. Library collections and containers in
``rebuild_index()`` use the same wait-per-batch pattern.

On a large instance a full reindex takes hours. A real ``reindex_studio`` run on
one such instance (Verawood, v22.0.1 image, 1,698 courses and 5 libraries,
599,934 blocks) took 13,002 s (3 h 37 min). We measured where the time goes on
the same instance with a timing job that runs the real ``index_course()`` and
wraps ``get_course``, ``searchable_doc_for_course_block``,
``searchable_doc_tags`` and ``_wait_for_meili_task``.

Building documents only (no writes):

* 5,175 s in total, about 8.6 ms per document.
* Tag lookups 2,634 s (51%), document building 2,277 s (44%), everything else
  168 s. ``get_course`` is 98 s (about 2%).
* No S3 calls happened on this path.

Building and writing the first 200 courses (90,521 documents), waiting after
each course as ``rebuild_index()`` does:

* 4,141 s in total, of which 3,313 s (80%) was spent in ``_wait_for_meili_task``.
  That is about 21 s per task for 155 tasks.
* The wait does not grow with course size. A task with one document still took
  about 5.2 s. ``_wait_for_meili_task`` polls with exponential backoff capped at
  2 s, so each course also pays up to 2 s of polling granularity.
* Do not extrapolate from this run. The real full run (below) averages about
  5.3 s of waiting per task, not 21 s, so the first 200 courses were slower than
  the rest, probably because of load on Meilisearch at that time.

The real ``reindex_studio`` run on the whole instance (waiting after each
course):

* 13,002 s in total for 599,934 blocks (1,698 courses, 5 libraries).
* The per-task cost is visible in the logs. A course with 4 documents takes
  5.30 s between two consecutive "Now indexing course" lines, while building its
  documents takes about 0.05 s.
* Waiting is therefore about 13,002 - 5,331 = 7,670 s (59%) of the run, which is
  about 5.3 s for each of the 1,456 non-empty courses.

The same 200 courses, enqueuing every task without waiting and waiting once for
the last task at the end:

* 838 s in total (4.9 times faster), within about 2% of the build-only time.
* The final wait was 4 s for 155 tasks, and no task failed.
* Meilisearch had no backlog at about 108 documents per second. A bulk import of
  510,130 documents on the same instance ran at about 340 documents per second,
  which is a rough ceiling before Meilisearch becomes the bottleneck.

The full index, enqueuing every task without waiting and waiting once for the
last task at the end:

* 5,460 s (91 min) for 1,688 courses and 599,897 documents, which is 2.4 times
  faster than the real run (13,002 s) and saves about 2.1 h. That is 5.5%
  above the build-only time.
* The final wait was 122 s for 1,456 tasks (232 courses had no documents and
  sent no task), and no task failed. Meilisearch finished 122 s after the last
  send, so it kept up with the job.
* Per-course sums: tags 2,761 s (52%), document building 2,271 s (43%),
  ``get_course`` 65 s, other 234 s (including the time to send the documents).

The full index with option A prototyped (window of 20 unconfirmed tasks, a
course is marked done only after its task succeeded):

* 5,273 s (88 min) for 1,688 courses and 599,897 documents, which is 2.5 times
  faster than the real run (13,002 s) and 187 s faster than the run without
  confirmation. That gap is within the noise of a single run, so confirming
  each task costs nothing measurable.
* The window filled up to its limit of 20 (``max_in_flight=20``) and no task
  failed. All 1,688 courses were marked done. The total time spent waiting was
  61 s (52 s while the window was full, 9 s for the final drain), which is
  about 36 ms for each of the 1,456 tasks.
* Per-course sums: tags 2,715 s (52%), document building 2,248 s (43%), other
  201 s (4%), ``get_course`` 58 s, waiting 52 s. The cost is about 8.8 ms per
  document.

The full index with option A and per-course tag prefetch (same window of 20,
one bulk tag query per course instead of one lookup per block):
* 2,574 s (43 min) for 1,688 courses and 599,897 documents, which is 5.1 times
  faster than the real run (13,002 s) and 2.0 times faster than option A alone
  (5,273 s). All 1,688 courses were marked done, ``failed=0`` and
  ``tasks_failed=0``.
* Per-course sums: tags 19 s (was 2,715 s), document building 2,255 s (88%),
  other 176 s, ``get_course`` 72 s, waiting 52 s. The cost is about 4.3 ms per
  document (was 8.8 ms). The total dropped by 2,699 s, which matches the 2,696 s
  saved in tags, so nothing else changed.
* The prefetch ran 1,456 bulk queries (one for each non-empty course), served
  all 599,897 blocks and had 0 fallbacks.
* The old tag cost was the number of lookups, not their results. Before this
  change tags cost about 4.5 ms per block (2,715 s over 599,897 blocks), one
  database round trip each. On this instance ``oel_tagging_objecttag`` and
  ``oel_tagging_tag`` have no rows, so every one of those lookups returned
  nothing. Prefetch costs about 13 ms per course (19 s over 1,456 courses).
* ``blocks_with_tags=0`` and ``verified=False``. No block had tags, so the code
  that attaches prefetched tags to documents did not run, and the counters
  ``mismatches=0`` and ``order_diffs=0`` are not evidence of correctness. The
  result shows the speedup for untagged content only.
Building documents in parallel would only attack the 41% of the real run that is
not waiting. Waiting is the largest single cost (59%), and after it is removed,
building (tags 52%, documents 43%) is what is left. Meilisearch kept up with
the builder in every run without waiting, so the window size is not a tuning
problem on this instance.

The problem with simply not waiting
===================================

``IncrementalIndexCompleted`` currently means "this course is indexed". That is
true only because the wait comes before the row is created. If tasks are not
waited for and the row is created right after sending, the row only means
"sent". A task that Meilisearch later fails (for example because of a bad
document or a full disk) leaves a course with a row but no documents. Resume
skips that course, so the gap is silent and the only way to repair it is to
delete every row and reindex everything. Any solution must create the row only
after the task is confirmed as succeeded.

Options considered
******************

Option A: bounded in-flight window (no schema change)
=====================================================

Keep a bounded in-memory queue of ``(context_key, task)`` pairs. Send the next
course without waiting. When the queue holds N tasks, wait for the oldest one,
and create its ``IncrementalIndexCompleted`` row only after it has succeeded.
When all courses are sent, drain the queue the same way.

* Change is confined to ``rebuild_index()``, with no migration. A row still
  means "confirmed indexed".
* Crash: the unconfirmed courses (at most N) have no row, so a resume indexes
  them again. This is harmless because writing the same documents twice
  overwrites them. The cost is at most N courses of rework.
* Failure: the run raises at the first failed task, naming the course. Courses
  sent after it have no row and are redone by the next run, so nothing is
  skipped by mistake.
* N = 1 is today's behaviour.
* Speed: the same as option B. Meilisearch processes tasks in order, so waiting
  for the oldest task only bounds the queue.

Option B: persisted task status
===============================

Add ``status`` (``enqueued``, ``done``, ``failed``) and ``task_uid`` columns to
``IncrementalIndexCompleted``. A row is created as ``enqueued`` when a course is
sent. The job checks Meilisearch without blocking (one ``get_task`` call per
unconfirmed task) and updates the rows. After the last course it polls the rows
that are not ``done`` until each is ``done`` or ``failed``.

* Needs a migration, and a decision for existing rows (they mean ``done``).
* Resume skips only ``done`` rows. The final
  ``IncrementalIndexCompleted.objects.all().delete()`` runs only when every row
  is ``done``, so that a rerun repeats only the failed courses.
* On a crash, resume can check each stored ``task_uid`` and mark the succeeded
  ones ``done`` without reindexing them. A ``task_uid`` that Meilisearch no
  longer knows must count as ``failed``.
* The run continues past failures and reports every failed course at the end.
  It must still finish with an error, so that the Celery task does not look
  successful.
* Meilisearch has no per-task callback, so this needs polling. A separate
  polling thread is possible but adds database-connection and error-handling
  problems. Polling in the main loop avoids them.
* Meilisearch keeps every queued payload until processed, so the number of
  unconfirmed tasks should still be capped.

Tag prefetch: one bulk query per course
=======================================

``index_course()`` calls ``searchable_doc_tags()`` for every block, and that
calls ``tagging_api.get_object_tags()``, which is one database query per block.
Most blocks have no tags, so most of these queries return nothing. This is
independent of how tasks are confirmed, so it combines with option A or B.

Load the tags of the whole course with one query before building its documents
(the comment in ``documents.py`` already suggests ``get_all_object_tags()``),
and have ``index_course()`` look each block up in the result instead of
querying.

* The output must be identical to the per-block path. That includes a block
  with no tags, which must still get the empty ``tags`` structure, because that
  is how tags removed from a block are cleared in the index. It also includes
  the order of the taxonomies and tags in each field.
* Code touched: ``index_course()`` and ``searchable_doc_tags()``. The other
  callers (library indexing in ``rebuild_index()`` and
  ``upsert_content_object_tags_index_doc()``) keep the per-object query.
* The prototype falls back to the per-block query for a block that the prefetch
  does not cover, and counts how often this happens (``fallbacks``). It also has
  a verification mode that compares each block's prefetched tags with the
  per-block result and counts ``mismatches`` and ``order_diffs``.
* Cost: one extra query per course, and the tag rows of one course held in
  memory while its documents are built.
* Measured: tags took 19 s instead of 2,715 s, and the full run took 2,574 s
  instead of 5,273 s (see Context). This was measured on content without tags.

Other options
=============

#. **Wait once at the end, with no confirmation.** The fastest, but it has the
   silent gap described above. Rejected.

#. **Several courses per ``add_documents`` call.** Many courses are small or
   empty and each still pays for a task. Sending a few thousand documents per
   call reduces the task count. It must be limited by document count, not by
   course count, and stay well below Meilisearch's HTTP payload limit (100 MB
   by default). One failure then affects several courses. It combines with
   option A or B. Meilisearch already merges consecutive tasks for one index,
   so the extra gain after removing the wait may be small. It has not been
   measured, and Meilisearch ``/batches`` durations were not inspected.

#. **Concurrent document building** (thread or process pool, or Celery fan-out
   with one writer). It reduces the 41% build share only, and adds ordering,
   ``RequestCache`` and modulestore concerns. Worth revisiting after option A
   and tag prefetch, because building is then 88% of the run. Profile it first.
   ``_meili_access_id_from_context_key()`` runs ``SearchAccess.get_or_create()``
   for every block, with the same result for every block in a course, which is
   the same pattern as the tag lookups. This has not been measured.

#. **``bulk_operations`` around ``get_course``.** ``get_course`` is about 2% of
   the time. Not worth the change.

Comparison of options A and B
=============================

========================== ======================== =============================
\                          A: window                B: persisted status
========================== ======================== =============================
Speedup (measured for A)   about 2.5x               expected equal to A
Migration                  no                       yes
Code touched               ``rebuild_index()``      model, migration,
                                                    ``rebuild_index()``, resume
                                                    and cleanup rules
Crash rework               up to N courses          none (checks ``task_uid``)
Failure                    stops at first failure   continues, lists all failures
Review effort              small                    larger
========================== ======================== =============================

Decision
********

Implement option A and the per-course tag prefetch. They are independent and
can be separate commits.

Option A: ``rebuild_index()`` keeps at most N unconfirmed Meilisearch tasks. It
waits for the oldest one when the window is full, checks that it succeeded, and
only then creates the ``IncrementalIndexCompleted`` row. At the end it waits for
the remaining tasks. The default for N is to be chosen with the maintainers, and
it should be configurable. On the instance measured, a window of 20 was enough:
the total wait was 61 s out of 5,273 s. Smaller values were not measured.

Tag prefetch: ``index_course()`` loads the tags of the course with one query and
uses them for every block of that course. Before this is merged, it must be
shown to produce the same ``tags`` field, in the same order, as the per-block
path on courses that have tags, including blocks with no tags and blocks with
several tags in nested taxonomies. The measurements so far do not show this,
because no block on the instance had tags.

Option B is a possible follow-up if failed tasks or crashes turn out to be
common in practice. It does not conflict with option A. Concurrent document
building is not decided here.

Consequences
************

* On the instance measured, the waiting (about 2.1 h of 3.6 h) disappears. A
  full run with a window of 20 took 88 min instead of 217 min (2.5 times
  faster), with every course confirmed before it is marked done.
* With the tag prefetch as well, the same run took 2,574 s (43 min), which is
  5.1 times faster than the original 217 min. Tag lookups drop from one query
  per block to one query per course.
* A failed task is reported up to N courses after the course that caused it.
  The error message must name the course.
* After a crash, up to N courses are indexed again.
* Meilisearch holds up to N queued tasks, which uses a little more memory and
  disk there.
* Measurements have caveats. The writes upserted into an already populated
  index, which is also how the incremental path behaves. The first 200 courses
  average 453 documents per course against 355 overall. The failure paths were
  not exercised: no task failed in any run, so the behaviour on a failed task
  and on resume after a crash is covered by unit tests of the prototype only,
  not by a run on the instance.
* After both changes, document building is 88% of the remaining time (2,255 s
  of 2,565 s), so it is the next target.
* The tag prefetch was measured on an instance without any tagged content, so
  the measurements show its speed but not its correctness when tags exist. The
  verification described in the Decision is required before merging. Timing a
  course with many tag rows is also still open.
* Library collection and container indexing in ``rebuild_index()`` can use the
  same window.
