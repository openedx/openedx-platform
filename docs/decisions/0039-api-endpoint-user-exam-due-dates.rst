ADR: API Endpoint for User Exam Due Dates in the Mobile App
###########################################################

Status
******

Proposed

Context
*******

To improve the Open edX mobile experience, we need to provide learners with a fast, accurate list of upcoming exam and assignment due dates across all of their enrolled courses. This is critical for enabling mobile-first learning workflows, proactive planning, and push notifications.

The current approach, which relies on ``get_course_date_blocks()`` and ``modulestore`` traversal, is inefficient, especially for multi-course scenarios. Furthermore, the Open edX community has committed to limiting ``modulestore`` usage in runtime systems (as per ADR 0011) and modularizing content and date management.

Decision
********

We will reuse and extend the ``edx-when`` application as the unified backend for both course-level and user-level due dates.

Key Implementation Details
==========================

* **Data Storage**:
    * Use ``edx-when.ContentDate`` to store canonical due dates published from course metadata.
    * Use ``edx-when.UserDate`` to store user-specific overrides, such as instructor-granted extensions, and whether a date is gated for the learner.
    * For self-paced courses with relative dates enabled (``SelfPacedRelativeDatesConfig``), ``ContentDate`` stores a relative date. It is resolved against the learner's ``Schedule`` when it is read.
* **Service Layer**: Implement a dedicated Python service layer within ``edx-when`` to resolve dates. This service will merge ``ContentDate`` and ``UserDate`` records and apply visibility filtering. This ensures the logic is reusable by the LMS, background tasks, and the REST API.
* **API Endpoint**: Create a new REST API endpoint at ``/api/date/v1/user_dates/`` that returns a merged, filtered, and sorted list of upcoming due dates for the authenticated user across all enrollments. The path follows :doc:`0038-standardize-rest-api-url-structure`: the API name is the domain (``date``) rather than the Django app name, and the collection is plural ``snake_case``.
* **Encapsulation**: The REST API will reside within ``edx-when`` to keep it co-located with the models, provided that it does not require circular dependencies on ``edx-platform``. ``edx-platform`` mounts it explicitly under ``api/date/v1/``. Results are limited to active enrollments through the ``Schedule`` model, which ``edx-when`` already uses for this.
* **Testing**: Code in ``edx-when`` is not covered by ``edx-platform`` CI. The view, serializers and service layer will therefore be tested in the ``edx-when`` suite, and ``edx-platform`` will add an integration test that calls the mounted URL, so that a version bump of ``edx-when`` cannot break the endpoint unnoticed.

Data Population
===============

The endpoint only reads from ``edx-when``. The data is written ahead of time, as follows:

.. list-table::
   :header-rows: 1
   :widths: 25 35 40

   * - Data
     - When it is written
     - How
   * - ``ContentDate`` dates
     - On every course publish
     - The existing ``extract_dates`` receiver of ``course_published``
   * - ``ContentDate`` assignment metadata (title, subsection name)
     - On every publish of an instructor-paced course, asynchronously
     - The ``update_assignment_dates_for_course`` Celery task (`openedx-platform#37988`_)
   * - The same metadata for courses published before that task existed
     - Once, run by the operator
     - The ``seed_content_dates`` management command (`openedx-platform#37989`_, in review)
   * - ``UserDate`` date overrides
     - When an instructor grants or removes an extension
     - The existing ``edx_when.api.set_date_for_block``
   * - ``UserDate`` gating metadata
     - On course publish, and when a learner's enrollment, enrollment mode or cohort changes
     - Celery tasks behind a course waffle flag (planned as a follow-up)

Because part of the data is written asynchronously, a change can take a short time to appear in the endpoint after a publish.

Scope Limitations
=================

* **CCX Courses**: Custom Courses for edX (CCX) are excluded from this endpoint due to their unique override structure and management complexity.

Consequences
************

Positive
========

* **Performance**: Replaces slow runtime block traversal with indexed database queries.
* **Consistency**: Centralizes date management into a single canonical system for LMS, MFE, and Mobile.
* **Scalability**: Reduces the load on the ``modulestore`` and aligns with the platform's long-term goal of removing MongoDB dependencies.
* **Maintainability**: Avoids the creation of redundant data models for "exam dates" specifically.

Negative/Risks
==============

* **Dependency Management**: We must ensure ``edx-when`` does not import code from ``edx-platform`` to maintain clean encapsulation. If complex platform logic is required, a thin wrapper API may need to be hosted in ``edx-platform`` instead. The one existing exception is the optional import of the ``Schedule`` model, which is planned to move into ``edx-when``.
* **Self-paced courses**: The publish task skips self-paced courses so that it does not replace their relative dates with absolute ones. Their assignment metadata is not populated yet and needs a follow-up before the endpoint can return titles for them. Where relative dates are not enabled, self-paced courses have no assignment dates in ``ContentDate`` at all, so the endpoint returns none.
* **Load on publish**: Writing ``UserDate`` rows for every enrolled learner is expensive for large courses. This is why it is planned behind a course waffle flag and split into batches.

Rejected Alternatives
*********************

1. **Continue Using XBlock Metadata**
   * *Description*: Store all start, due, and grace period fields in ``modulestore``.
   * *Reason for Rejection*: No support for user-level overrides without course republishing; cannot support dynamic scheduling or extensions effectively.

2. **Use Only the 'Schedules' App**
   * *Description*: Centralize all date logic through ``schedules.Schedule``.
   * *Reason for Rejection*: Not designed for block-level (exam-specific) due dates; would require significant refactoring of upstream APIs.

3. **Compute Dates On-the-Fly at Runtime**
   * *Description*: Dynamically calculate due dates based on enrollment and pacing without persistence.
   * *Reason for Rejection*: Degrades performance at scale and provides no audit trail for extension history.

4. **Separate Microservice**
   * *Description*: Introduce a new service for exam dates.
   * *Reason for Rejection*: Adds unnecessary operational overhead and duplicates functionality already available in ``edx-when``.

.. _openedx-platform#37988: https://github.com/openedx/openedx-platform/pull/37988
.. _openedx-platform#37989: https://github.com/openedx/openedx-platform/pull/37989
