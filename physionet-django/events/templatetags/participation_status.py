from django import template

from project.authorization.events import (
    has_access_to_event_dataset as has_access_to_event_dataset_func,
)

register = template.Library()


@register.filter(name="has_access_to_event_dataset")
def has_access_to_event_dataset(user, dataset):
    return has_access_to_event_dataset_func(user, dataset)


@register.filter(name="get_applicant_info")
def get_applicant_info(event_details, event_id):
    return event_details[event_id]
