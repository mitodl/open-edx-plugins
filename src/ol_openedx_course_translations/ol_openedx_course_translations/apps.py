"""
ol_openedx_course_translations Django application initialization.
"""

from django.apps import AppConfig
from edx_django_utils.plugins import PluginSettings
from openedx.core.djangoapps.plugins.constants import ProjectType, SettingsType


class OLOpenedXCourseTranslationsConfig(AppConfig):
    """
    Configuration for the ol_openedx_course_translations Django application.
    """

    name = "ol_openedx_course_translations"
    verbose_name = "OL Course Translations"

    plugin_app = {
        PluginSettings.CONFIG: {
            ProjectType.CMS: {
                SettingsType.COMMON: {PluginSettings.RELATIVE_PATH: "settings.cms"},
                SettingsType.PRODUCTION: {
                    PluginSettings.RELATIVE_PATH: "settings.production"
                },
            },
            ProjectType.LMS: {
                SettingsType.COMMON: {PluginSettings.RELATIVE_PATH: "settings.lms"},
                SettingsType.PRODUCTION: {
                    PluginSettings.RELATIVE_PATH: "settings.production"
                },
            },
        },
    }

    def ready(self):
        """Register the dubbing Celery tasks, which live outside tasks.py."""
        from ol_openedx_course_translations.dubbing import (  # noqa: F401, PLC0415
            tasks,
        )
