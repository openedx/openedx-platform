"""
Template tags for the survey report banner on the LMS admin site.
"""
from datetime import datetime

from dateutil.relativedelta import relativedelta
from django import template
from django.conf import settings

from openedx.features.survey_report.models import SurveyReport

register = template.Library()


@register.simple_tag
def should_show_survey_report_banner():
    """
    Determine whether to show the survey report banner based on the threshold.

    This is a template tag, and not a context processor, so that it only runs for pages that can
    show the banner. A context processor would run for every page that the LMS renders.
    """
    if not settings.SURVEY_REPORT_ENABLE:
        return False

    months_threshold = get_months_threshold(settings.SURVEY_REPORT_CHECK_THRESHOLD)

    try:
        latest_report = SurveyReport.objects.latest('created_at')
        return latest_report.created_at.date() <= months_threshold
    except SurveyReport.DoesNotExist:
        return True


def get_months_threshold(months):
    """
    Calculate the date threshold based on the specified number of months.
    """
    return datetime.today().date() - relativedelta(months=months)
