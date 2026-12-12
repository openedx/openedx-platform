Offline content
===============

Archives of course blocks that the Open edX mobile applications download and render offline. The CMS generates
them when a course is published and the LMS announces them through the mobile API; the design is in `ADR-003`_.
What exists today is the manifest of the archives and its lifecycle; rendering, packaging and serving follow.

Other code imports only ``api.py`` and the data classes of ``data.py``. The manifest's models are in ``models.py``,
every read and write of them is in ``manifest.py``, and the Django admin shows them read-only under *Offline
Content* (``admin.py``). ``storage.py`` says where the archives are kept. ``blocks.py`` holds the rules about one
block of the published course: whether its type has ``content_view``, whether every learner may see it, and the hash
of the settings its archive is built with.

Enabling it
-----------

Offline content is off until the course waffle flag ``offline_content.enable_offline_content`` is on for a course,
site-wide or by an organisation or course override; ``toggles.py`` says which of the flag's settings count. A course
also needs its *Mobile Course Available* setting. Every publish of an enabled course then queues one generation task
on the CMS workers.

Running the command
-------------------

``generate_offline_content`` generates the offline content of courses outside of a publish, or prunes what must no
longer exist. It runs in the CMS::

    python manage.py cms generate_offline_content --all
    python manage.py cms generate_offline_content --all --prune

Its docstring, in ``management/commands/generate_offline_content.py``, describes the options and the output.

.. _ADR-003: docs/003-offline-content-generation-architecture.rst
