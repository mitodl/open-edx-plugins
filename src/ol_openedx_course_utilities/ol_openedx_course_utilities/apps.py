"""App configuration for the ol-openedx-course-utilities plugin."""

from django.apps import AppConfig


class OLOpenEdxCourseUtilitiesConfig(AppConfig):
    """App configuration for the ol-openedx-course-utilities plugin."""

    name = "ol_openedx_course_utilities"
    verbose_name = "OL Open edX Course Utilities"

    # Empty, but it must be set: edx-django-utils skips apps without plugin_app
    # when building INSTALLED_APPS, and then the command isn't found.
    plugin_app: dict = {}
