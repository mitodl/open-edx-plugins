OL Open edX Course Utilities
============================

A set of Open edX CMS management commands for working with courses.

This plugin is for course commands that have no models or settings of their
own. A command that needs either belongs in its own plugin.

Version Compatibility
---------------------

Supports Open edX releases from **Ulmo** and onwards.

For this plugin's compatibility with Open edX, see the
`Open edX Release Compatibility table <../../docs#open-edx-release-compatibility>`_.

Installing The Plugin
---------------------

For detailed installation instructions, please refer to the
`plugin installation guide <../../docs#installation-guide>`_.

Installation required in:

* CMS

Commands
--------

copy_video_thumbnails
~~~~~~~~~~~~~~~~~~~~~

Copies a course's video thumbnails from another Open edX instance's storage
after the course was moved over with Studio export/import.

Course export only carries each thumbnail's storage key
(``video-images/<uuid>.png``), not the image. Import creates the edx-val
``VideoImage`` rows with those keys, but the files stay in the source
instance's bucket, so thumbnails are broken on the target. This command
downloads the missing files and saves them under the same keys.

Run it on the target instance after importing the course, passing the source
instance's media storage, either as a public URL:

.. code-block:: bash

    ./manage.py cms copy_video_thumbnails "course-v1:ORG+NUMBER+RUN" \
        https://xpro-production-edxapp-storage.s3.amazonaws.com/media/

or as an S3 location:

.. code-block:: bash

    ./manage.py cms copy_video_thumbnails "course-v1:ORG+NUMBER+RUN" \
        s3://xpro-production-edxapp-storage/media/

With a URL, the source objects must be publicly readable. With ``s3://``, they
are read with the target instance's own AWS credentials, which need
``s3:GetObject`` on the source's ``media/video-images/*``. Without
``s3:ListBucket``, S3 answers ``AccessDenied`` for a file that doesn't exist too.

Files are written through edx-val's configured image storage
(``VIDEO_IMAGE_SETTINGS``).

For each thumbnail key of the course the command prints one line:

* ``skipped <key>``: already in local storage, never overwritten;
* ``copied <key>``: read from ``<source><key>`` and saved under the same key;
* ``missing <key>: ...``: the read failed, the file wasn't an image
  (usually a wrong source), or storage rejected the key. Nothing is saved
  and the other keys still run.

If any key is missing, the command ends with a ``CommandError`` (exit status
1) once every key has been tried. If the course has no thumbnails at all it
says so, which usually means the course key isn't the one on this instance.
It is safe to run again, for example after a re-import.
