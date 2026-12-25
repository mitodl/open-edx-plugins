"""The one model the plugin looks up."""

from django.db import models


class UserTaskStatus(models.Model):
    """Stands in for the django-user-tasks model of the same name."""

    def __str__(self):
        """Return the row's ID."""
        return str(self.pk)
