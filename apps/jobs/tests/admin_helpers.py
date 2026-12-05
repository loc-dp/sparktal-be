"""What a browser posts to the Django Admin change form of a job."""

from typing import Any

from django import forms
from django.test import Client

from apps.jobs.models import Job


def _values(form: forms.BaseForm) -> dict[str, Any]:
    """Every field of `form` as the browser posts it, under the form's prefix."""
    data: dict[str, Any] = {}
    for name, field in form.fields.items():
        value = form[name].value()
        if value is None or value is False:
            continue
        key = form.add_prefix(name)
        if isinstance(field, forms.ModelMultipleChoiceField):
            data[key] = [str(item) for item in value]  # one value per ticked option
        elif isinstance(value, list | tuple):
            data[key] = ",".join(map(str, value))  # an array field's comma-separated text
        else:
            data[key] = value
    return data


def job_change_form(client: Client, job: Job, **overrides: Any) -> tuple[str, dict[str, Any]]:
    """The change URL and what the browser would post for `job`, with `overrides` on top.

    That is every field as the form shows it, and each inline (the viewer rows) with its
    management data and every row it shows, which Django refuses the post without.
    """
    url = f"/admin/jobs/job/{job.pk}/change/"
    context = client.get(url).context
    data = _values(context["adminform"].form)
    for inline in context["inline_admin_formsets"]:
        management = inline.formset.management_form
        for name in management.fields:
            data[management.add_prefix(name)] = management[name].value()
        for form in inline.formset.initial_forms:
            data.update(_values(form))
    data.update(overrides)
    return url, {key: "" if value is None else value for key, value in data.items()}
