3. Offline content generation architecture
==========================================

Status
------

Proposed

Supersedes `ADR-001`_ and keeps its product decisions: a user-agnostic view that XBlocks opt into (ADR-001's
``offline_view``, named ``content_view`` here because the online views are built on it, decision 3), archives
generated on publish, an ``offline_download`` field in the mobile API, and a JavaScript bridge for offline
submissions. Narrows `ADR-002`_: its shared-resources archive (decision 1) holds only the platform's common libraries.
Decisions 2–4 are unaffected. ADR-001 is marked superseded and ADR-002 gains a status line pointing here.

Context
-------

ADR-001 decided the product shape of offline content: a user-agnostic view that XBlocks opt into,
archives generated when a course is published, an ``offline_download`` field in the mobile API, and a
JavaScript bridge through which a page hands offline submissions to the application. The mobile applications
implement their side of it and fix the wire contract the platform must honour: ``offline_download {file_url,
last_modified, file_size}`` on ``/api/mobile/v4/course_info/blocks/``, a ZIP containing ``index.html`` and
``assets/``, and ``GET /api/mobile/v1/download_courses/{username}`` for the application-level downloads page.
Three things change for the applications in this scope: archives are downloaded with the learner's credentials
(decisions 5 and 6), pages load the platform's libraries from a shared archive (decision 4), and the bridge they
ship today is replaced (decision 7).

Three documents accompany this ADR and hold the detail of decisions 3, 7 and 8: `content_view for xblock-poll`_,
which also defines the runtime interface every ``content_view`` uses, `Read-only content_view for problem`_, and
`The contract for the mobile applications`_, which gathers what the applications implement.

Specification
-------------

1. One application, two roles
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The feature is one Django application, ``openedx.features.offline_content``, installed in both the LMS and the
CMS with one ``AppConfig``. The CMS generates. Its ``course_published`` and ``course_deleted`` receivers are
connected in both services, like the platform's other receivers of these signals, and act only in the CMS: the
LMS also sends ``course_published`` for CCX courses and those have no offline content in this scope. Its
tasks, renderer, collector, packager, storage writes and management command run on the CMS Celery workers: a
deployment without a CMS worker generates nothing, and Python-scripted problems need codejail on those workers.
The LMS serves: it reads the manifest through one read-only module.

2. Trigger: the CMS publish signal, gated by a flag and the course's mobile availability
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Generation is triggered by the existing ``SignalHandler.course_published`` signal in the CMS. The waffle
flag ``offline_content.enable_offline_content`` is on for the course: it is a course waffle
flag, so an operator turns it on for the whole site and can override it per organisation or per course.
This scope adds no separate author setting.

*Enqueueing.* On transaction commit the receiver enqueues one course task ``OFFLINE_CONTENT_PUBLISH_DELAY``
seconds later. It does not enqueue when a task for the course is already queued and has not started which a
shared-cache key tracks and the task deletes as it starts; when the cache is unavailable, every publish
enqueues.

*The course task.* The receiver checks the flag. The task checks the course's mobile availability on the
published course it reads and does nothing for a course that is not available on mobile. Otherwise it walks the
published structure once, with the course's handouts and updates blocks (decision 10), and reconciles the manifest:
rows for new blocks. The settings an archive depends on are compared as one hash: every inheritable field's value
as the block sees it and the course's custom CSS and JavaScript (decision 4).

*What a publish covers.* A unit publish renders that unit's components. A save of the handouts or of an update
is a publish of that block (decision 10). Deleting a section, subsection or unit publishes so their archives go
at the next pass. A component deleted from a unit keeps its archive until the unit is published. A save of the
course's settings or of a subsection publishes that block alone, its components re-render when the settings they
inherit changed (Advanced Settings' ``max_attempts`` or ``showanswer``, a subsection's ``show_correctness``) or the
course's custom CSS or JavaScript did.
Changes that happen outside a publish reach archives only through the management command ``generate_offline_content``.
The command also back-fills one course or all courses, reports coverage and prunes.

*Overlaps and deletion.* Passes may overlap - the write rule of decision 5 keeps them correct. A receiver of the
existing ``course_deleted`` signal removes a deleted course's rows and archives. There is no ``item_deleted``
receiver, no new modulestore signal, no coupling to other publish-time tasks and nothing crosses from the CMS
to the LMS through a queue or an HTTP call.

3. ``content_view`` is the only view that is rendered
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``content_view`` is a named XBlock view that a block class opts into, implemented in the block's own package:
``xblocks-core`` for the extracted HTML and problem blocks, ``xblock-poll`` for the survey and poll,
``xblock-drag-and-drop-v2`` for drag and drop, and ``openedx-platform`` itself for the course handouts and
updates (decision 10).

``content_view`` is the one rendering of a block's content, not a second frontend beside ``student_view``. It
renders content and settings only. The learner's state is fetched by the block's JavaScript after load and
interactions go through the ``runtime`` object the JavaScript is given (decision 7).

The CMS renders it with no user and no request (in the course language) through a runtime prepared like
Studio's preview runtime minus everything that comes from a request: no user, no session, no Studio wrappers,
no asides. A view that depends on the learner or on a handler URL fails when it is generated. An archive is
rendered once: the labels a block writes are in the course language, even for a learner whose LMS language differs.
There is no ``student_view`` fallback: a block without ``content_view`` is recorded as unsupported and never
announced in the API.

The block declines by raising ``xblock.exceptions.ViewDeclined`` when its content differs per learner or needs
a live handler to display: for example randomization other than "Never", learner substitutions such as
``%%USER_ID%%`` and ``%%USER_EMAIL%%`` or a problem script that reads the learner's identity. The block is
recorded ``unsupported`` with the exception's message. Any other exception is a failure.

The platform decides **audience**, before it renders. A block that is staff-only or carries group access or sits
in a timed or proctored subsection is ``unsupported`` with that reason.

4. Packaging from the fragment, not from the page
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The archive is assembled from the ``Fragment`` (body and resources) and a DOM pass over the body. Both are the
packager's work on what the view returned: a block neither collects files nor rewrites references for an
archive. The same fragment therefore serves the online views that are built on ``content_view`` (decision 8),
where the LMS resolves the same references.

*Shared archive.* The platform's common libraries are packaged once in a shared archive named by a hash of its
content: the page scripts (jQuery, the XBlock JavaScript core and runtime, the archive runtime), the LMS page
globals that block scripts expect (underscore and the UI toolkit's utilities among them), the JavaScript
translation catalogues of the languages the platform offers and MathJax. They are read through the staticfiles
finders, never from paths on disk. If one is missing, the row fails. A page uses the catalogue of the course
language or of the platform's default language when the course language is not offered. Block resources and
course files stay in each block's archive.

*Block resources.* Blocks declare the same JavaScript and CSS in the fragment as for their other views. A
resource given as text is packaged as it is. A URL resource is collected when it is a platform static URL or a
``runtime.local_resource_url`` resource, which is read from the block's package. ``url()`` references inside
collected CSS are rewritten like ``src`` and ``href`` attributes. Markup that a block carries in an attribute for
its script to insert (the problem's ``data-content``) is never parsed: the block builds the URLs in it through
the runtime's ``replace_urls`` service.

*Course assets.* Assets referenced as ``/static/``, ``/asset-v1:`` or ``/c4x/`` are read from the contentstore
only when they belong to the course being generated, under per-file and per-archive size caps. What is skipped
is recorded so the application can say "not available offline". The course's code library
(``python_lib.zip``) is never collected. The course's locked assets are collected: an archive is announced
only to learners who may open the block (decision 6). The packager adds the course's custom CSS and JavaScript
(Advanced Settings) to the archive page as the LMS adds them to its block page, the scripts before the blocks
are initialised. ``content_view`` never carries them, so the online views built on it do not get them twice.
Their course files are collected like other course assets. What their scripts fetch at run time is not collected.

*Other hosts.* Nothing on another host is fetched. Images, frames and stylesheet ``@import`` references on
other hosts stay as they are and are recorded ``external``. Blocks must not ship external ``@import``
references. Root-relative LMS references (``/jump_to_id/``, ``/course/``, ``/courses/``, other LMS paths)
become absolute URLs on the LMS root of the course's site.

*Names.* Every collected path is normalised - ``..`` and absolute paths are refused. Archive member names derive
from hashes, never from author-controlled strings. The layout is ``index.html`` plus ``assets/`` with relative
references, because the applications load the file directly. The shared archive is unpacked next to the block
archives, so the packager points a page at its files as ``../shared/<hash>/``.

5. State: a manifest model and one storage
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Every leaf block of a published course with the flag on and its handouts and updates blocks (decision 10) has a row
in ``OfflineArchive``: course key, usage key, block type, a status (pending, generated, unsupported, failed) and a
reason for unsupported blocks. A generated row adds the content hash, size, generation time, ``built_on`` (the
block's publish time) and the settings hash of the version it was built from, the shared archive its page uses and
the list of skipped assets. Rows of block types without ``content_view`` are created once and never rewritten.
Unsupported blocks keep their rows on purpose: the row says why a block cannot be downloaded (a missing row never has
to be interpreted). The offline coverage of a course or a catalogue is one query by status and block type. The row
is what the API reads and what the task compares against - storage is never listed to answer a request.

*Storage.* Archives are written and read through ``STORAGES["offline_content"]`` when it is defined or
through ``default_storage``. The storage needs no public access: the applications download an archive through an
LMS endpoint that checks the learner's access (decision 6) so a bucket can stay private. Paths derive from the
usage key and the content hash, never from author-controlled strings. A shared archive is written once by the
first pass that needs it and ``generate_offline_content --prune`` deletes one that no row uses (other than the
current one).

*Write rule.* A file is written completely and checked by size before a row says ``generated``. A row is
updated only if it is still the row the writer read (a conditional update on its path and ``built_on``) - a
writer whose update matches nothing deletes the file it wrote (block tasks never insert rows). An old file is
deleted only after no row points at it. A failed re-render of a generated row keeps the row and its archive,
and logs.

*Unchanged content.* Archives are built deterministically (sorted members, fixed timestamps) and the row keeps
the content hash. A re-render that produces the hash the row already has keeps the file, its path and its
generation time, which is the ``last_modified`` the applications compare, so they see nothing new and download
nothing.

*Course version.* The manifest keeps one opaque version per course. It moves whenever an archive of the course
is added, removed or rebuilt with different content. It is a new random value on every move, so it never
returns to a value a device has seen.

*Orphans.* ``generate_offline_content --prune`` may list a course's prefix in the storage to collect orphaned
files. Storage is still never listed to answer a request.

6. The mobile API reads the manifest
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``/api/mobile/v4/course_info/blocks/``, in dict form, adds ``offline_download {file_url, last_modified,
file_size}`` to a block when the flag is on for the course, the block has a generated row, and the requesting
user may open the block now (no authorization denial reason and mobile courseware access to the course).
``file_url`` is the URL of the download endpoint below, not of the storage. ``file_size`` is in bytes,
``last_modified`` identifies the archive version and the applications compare it to decide whether to download
again. A block that implements the state handler of decision 7 is marked, so the applications know whose state
to fetch. The same response announces the handouts and updates archives of part 10 at the course level.

*Download.* ``file_url`` names an LMS endpoint that serves one archive to an authenticated user. It applies the
conditions of the announcement at the time of the download (the flag, a generated row, the user may open the
block now), then redirects to a URL of the storage signed for a few minutes, or streams the file where the
storage cannot sign. Access is checked at download time, so unenrolling revokes it. What is already on a device
stays there and to withdraw content from new downloads an operator prunes it. The applications send their
token to this endpoint and not to the host it redirects to. The same endpoint serves a shared archive to any
authenticated user: it holds only the platform's own files.

*Course version.* Both endpoints return the course version of decision 5, read from the manifest with no call to
the storage: ``download_courses`` per course, the blocks response at the course level. The applications make one
``download_courses`` request for all courses and fetch the blocks response only for the courses whose version
moved. The per-block ``last_modified`` there tells them which archives to fetch.

``GET /api/mobile/v1/download_courses/{username}`` serves the user in the URL, like the other user-scoped
mobile endpoints. It lists the learner's mobile-available enrollments in the current site's organisations
each with ``shared_archives``, the shared archives the course's archives use (usually one, each with its
``file_url`` and ``file_size``), and ``total_size``: the bytes of the course's generated archives and shared
archives, counted for the course as a whole (not per learner) and without video. It reads only the manifest and
checks the flag only for the courses that have archives.

7. Blocks talk to the runtime
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A block's JavaScript reaches its state and its handlers only through the ``runtime`` object: it loads the
learner's state, calls a handler by name, and asks whether handlers are live, queued or unavailable. The LMS
runtime, the Studio preview runtime, the newer runtime's iframe and the archive runtime each implement these
methods, `content_view for xblock-poll`_ and `Read-only content_view for problem`_ define them. The same
script therefore runs online and in an archive, and a block that must run on older platforms falls back to
``handlerUrl`` when the methods are missing.

In an archive, the archive runtime implements them over the bridge to the application
(``window.AndroidBridge`` and ``window.webkit.messageHandlers.IOSBridge``): it obtains the state the
application downloaded, the calls not yet synchronised and the results of the last replay. It also hands each new
call to the application to store. Data crosses the bridge as JSON arguments in both directions, never inside
script text. The application answers every message and refuses one it does not know. On a refusal, or with
no application behind the page, the runtime reports that handlers are unavailable and the block is read-only.
Blocks never use the bridge, and nothing in a block names it. This replaces ``markCompleted`` in ADR-001, and the
``markProblemCompleted`` global and the ``{url, type, data}`` message the applications accept today.

A stored call is a record: the usage key, the handler name with an optional suffix, a JSON body, the version of
the archive it was made from, a sequence number and an id. Back online, the application sends its records to a
batch replay endpoint, as the learner. The endpoint runs them in order through the handler dispatch of the LMS's
XBlock handler route and answers per record with the handler's result and the block's fresh state.A handler may
refuse a replayed call inside a successful response (in a shape only its block knows) so neither the endpoint nor
the applications interpret results: the archive runtime returns them when the block loads its state, and the
block's script tells the learner what was not accepted. The application fetches each block's state from its state
handler when it downloads the archive and after a replay. A block whose state was never fetched loads as unknown,
which is not the same as empty. `The contract for the mobile applications`_ gives the messages, the record and
the endpoints.

8. Problems and drag and drop are read-only, the survey and poll are interactive
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The problem view renders the block for read only with the templates and the script of its ``student_view``:
what a fresh learner sees (no saved answers, hints, solutions or feedback) and with a note that answers are
accepted online, when the runtime reports that handlers are not live (`Read-only content_view for problem`_).
Offline submission for problems is the next scope's (decision 11) and changes the script, not the rendering.

Drag and drop is read-only on the same principle and already separates content from state: its
``content_view`` returns its ``student_view``'s static template with the author's settings, and the two values
of its initialisation data that depend on the clock and the learner are moved to the state.

The HTML block and the course-info block (decision 10) have no learner state and no handlers. One method renders
their content - ``content_view`` returns it and declines on the learner substitutions. When ``student_view`` and 
``public_view`` return it with the substitutions applied.

The survey and poll (``xblock-poll``) are this scope's interactive pilot, described in `content_view for
xblock-poll`_: the vote is a handler call through the runtime, shown as pending until it is replayed. Their
``student_view`` is rebuilt on ``content_view``. They land together with the application releases
that implement the bridge and the replay of decision 7. Android also needs a block type for the poll.

9. The flag and the course's mobile availability gate generation and announcement
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

With the flag off for a course nothing is generated, announced or served: no task is enqueued on publish,
``offline_download`` is omitted, ``download_courses`` counts nothing for the course and the download endpoint
refuses. A course that is not available on mobile generates nothing and the mobile API announces archives only
to users who have mobile access to the course. Existing archives stay in the storage until
``generate_offline_content --prune`` removes them: everything of a course whose flag is off or that is not
available on mobile and the archives of blocks that are no longer published. Turning the flag or the course
setting on generates nothing until the next publish or the command.

10. The course handouts and updates are archives of their ``course_info`` blocks
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The handouts and updates are ``course_info`` blocks of the course, detached from the structure. Studio publishes
them as it saves them. They are archives like any other. The course-info block, which belongs to
``openedx-platform``, implements ``content_view``: the handouts as published, the updates that are not deleted,
newest first. The view declines when there is nothing to show and, for the handouts, on the learner substitutions.
The course task reconciles the two blocks before the leaves of the structure, so each has a row under its usage key
and is rendered, packaged and stored by the same code: the files they link to are collected like images, within the
caps, and their archives count in ``total_size``.

The applications learn of them from the ``v4`` course blocks response, next to the URLs of their online form:
``course_handouts_offline_download`` and ``course_updates_offline_download`` carry the three fields of
``offline_download`` under the same conditions and are absent while there is no archive.

11. Interactive blocks: the next scope builds on these decisions
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The next scope brings every block that can interact offline and adds to this design without changing it,
because the archive is content and interaction is state. Content stays learner-free: a render with the user
would carry the learner's state as it was at generation and stale by the time the block is opened. State travels
beside the archive. Interactions are recorded and replayed as decision 7 decides. A block that cannot complete
one offline (grading, answers, hints are server-side) records it and says so. Content that depends on the learner,
such as per-student randomisation, is the bounded exception the next scope decides with data. Steps that need the
server or other people at the moment of interaction (peer assessment, LTI, discussions, timed exams) stay online.

Rejected Alternatives
---------------------

* **LMS-side generation on behalf of a service user.** The service user's state, seed and language leak into
  every archive, the publish event happens in the CMS.
* **A new modulestore signal sent from a publish-time task.** It couples generation to that task and fires on
  every rebuild of what the task maintains.
* **``student_view`` as the default ``content_view``.** It is the learner's live page: it links handler URLs,
  leaves ``%%USER_ID%%`` in the text and calls handlers on load. The dependency runs the other way.
* **A separate offline rendering and script per block.** Two frontends per block, which drift.
* **Blocks posting to the mobile bridge, and replaying stored HTTP requests.** A script that names the bridge runs
  only in the applications.
* **Archive URLs that need no credentials.** The applications change in this scope anyway.
* **Studio's preview rendering as it is, or the platform's newer XBlock runtime.** The preview needs a request, a
  session and a user; the newer runtime cannot load a course usage key and refuses every view but
  ``public_view`` without a user.
* **Storage as the only state.** It cannot say what was skipped or why, and costs storage calls per request.
* **Caching the handouts and updates responses in the applications.** Their links to course files stay online;
  an archive carries the files.
* **An HTTP endpoint that triggers generation.** It would need its own authentication, rate limit and audit.
* **A separate plugin repository for the generator.** The mobile API and the publish signal are in
  ``openedx-platform``, and ADR-001 placed the feature in ``openedx/features/offline_content``.

References
----------

* `ADR-001`_ and `ADR-002`_ in this directory
* `content_view for xblock-poll`_ and `Read-only content_view for problem`_, the proposals for decisions 3, 7
  and 8, and `The contract for the mobile applications`_
* `wg-mobile#55`_, the mobile working group's offline mode roadmap
* `OEP-17`_ feature toggles, `OEP-19`_ developer documentation

.. _ADR-001: 001-mobile-offline-content-support.rst
.. _ADR-002: 002-mobile-offline-content-support.rst
.. _content_view for xblock-poll: 003-offline-content-support/offline-view-for-xblock-poll.rst
.. _Read-only content_view for problem: 003-offline-content-support/read-only-offline-view-for-problem.rst
.. _The contract for the mobile applications: 003-offline-content-support/contract-for-the-mobile-applications.rst
.. _wg-mobile#55: https://github.com/openedx/wg-mobile/issues/55
.. _OEP-17: https://open-edx-proposals.readthedocs.io/en/latest/best-practices/oep-0017-bp-feature-toggles.html
.. _OEP-19: https://open-edx-proposals.readthedocs.io/en/latest/best-practices/oep-0019-bp-developer-documentation.html
