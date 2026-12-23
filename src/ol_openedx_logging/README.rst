OL OpenedX Logging
##################

A django app plugin to standardize logging across Open edX.

Version Compatibility
######################

For this plugin's compatibility with Open edX, see the
`Open edX Release Compatibility table <../../docs#open-edx-release-compatibility>`_.

User Tasks
##########

When a user starts an asynchronous task, such as a course import, the plugin logs a
``user_task_created`` event with ``user_id``, ``remote_addr``, ``x_forwarded_for``,
``task_name``, ``task_class`` and ``task_id``. When OpenTelemetry instruments both
Django and Celery, it has the same ``trace_id`` as the task's own log lines.
