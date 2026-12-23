Changelog
=========

[0.2.0] - 2026-12-23
---------------------

Added
~~~~~
- ``copy_video_thumbnails`` accepts an ``s3://bucket/prefix/`` source, read with
  the target instance's AWS credentials, so the source bucket doesn't have to be
  public.

[0.1.0] - 2026-11-24
---------------------

Added
~~~~~
- ``copy_video_thumbnails`` management command: copies an imported
  course's video thumbnails from the source instance's public storage into
  this instance's edx-val image storage, under the same keys.
