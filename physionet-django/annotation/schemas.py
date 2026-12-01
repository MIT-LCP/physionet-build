"""
Validation of annotation labels against the JSON Schema of their type.

Schemas are self-contained: a reference ("$ref") can point to another part
of the same schema or to a standard JSON Schema meta-schema.
Regular-expression constraints are disallowed because label values are
untrusted and Python's regex engine has no match timeout.
"""

import re

from jsonschema import SchemaError, ValidationError
from jsonschema.exceptions import best_match
from jsonschema.validators import validator_for
from referencing import Registry
from referencing.exceptions import CannotDetermineSpecification, Unresolvable
from referencing.jsonschema import UnknownDialect, specification_with
from jsonschema_specifications import REGISTRY as META_SCHEMAS

REFERENCE_KEYWORDS = ("$ref", "$dynamicRef", "$recursiveRef")


class InvalidLabelSchema(Exception):
    """A label schema is not valid or self-contained."""


class InvalidLabels(Exception):
    """Labels do not match their label schema."""


def _get_validator(schema):
    if not isinstance(schema, (dict, bool)):
        raise InvalidLabelSchema("The label schema must be a JSON Schema object.")
    try:
        validator_class = validator_for(schema)
        validator_class.check_schema(schema)
    except SchemaError as e:
        raise InvalidLabelSchema(f"Invalid label schema: {e.message}") from e
    except (AttributeError, TypeError, ValueError, RecursionError) as e:
        raise InvalidLabelSchema("Invalid label schema.") from e
    try:
        dialect = validator_class.ID_OF(validator_class.META_SCHEMA)
        resource = specification_with(dialect).create_resource(schema)
        _reject_regex_constraints(resource)
    except (
        CannotDetermineSpecification,
        UnknownDialect,
        AttributeError,
        TypeError,
        ValueError,
        RecursionError,
    ) as e:
        raise InvalidLabelSchema("Invalid label schema.") from e
    # An explicit registry limits references to the schema and meta-schemas
    return validator_class(schema, registry=Registry())


def _reject_regex_constraints(resource):
    """Reject schema keywords that execute user-supplied regular expressions."""
    schema = resource.contents
    if isinstance(schema, dict):
        for keyword in ("pattern", "patternProperties"):
            if keyword in schema:
                raise InvalidLabelSchema(
                    f"{keyword} is not supported in annotation label schemas."
                )
        if schema.get("format") == "regex":
            raise InvalidLabelSchema(
                "format: regex is not supported in annotation label schemas."
            )
    for subresource in resource.subresources():
        _reject_regex_constraints(subresource)


def _check_references(resource, resolver):
    if isinstance(resource.contents, dict):
        for keyword in REFERENCE_KEYWORDS:
            reference = resource.contents.get(keyword)
            if isinstance(reference, str):
                resolver.lookup(reference)
    for subresource in resource.subresources():
        _check_references(subresource, resolver.in_subresource(subresource))


def check_label_schema(schema):
    """
    Raise InvalidLabelSchema unless the schema is valid and its references
    can be resolved.
    """
    validator = _get_validator(schema)
    try:
        dialect = validator.ID_OF(validator.META_SCHEMA)
        resource = specification_with(dialect).create_resource(schema)
        _check_references(resource, META_SCHEMAS.resolver_with_root(resource))
    except Unresolvable as e:
        raise InvalidLabelSchema(f"Cannot resolve the reference '{e.ref}' in the label schema.") from e
    except (CannotDetermineSpecification, UnknownDialect, AttributeError, TypeError, ValueError,
            RecursionError) as e:
        raise InvalidLabelSchema("Invalid label schema.") from e


def check_labels(labels, schema):
    """
    Raise InvalidLabels if the labels do not match the schema, or
    InvalidLabelSchema if the schema cannot be used.
    """
    validator = _get_validator(schema)
    try:
        error = best_match(validator.iter_errors(labels))
    except Unresolvable as e:
        raise InvalidLabelSchema(f"Cannot resolve the reference '{e.ref}' in the label schema.") from e
    except (CannotDetermineSpecification, UnknownDialect, AttributeError, TypeError, ValueError,
            RecursionError, re.error) as e:
        raise InvalidLabelSchema("Invalid label schema.") from e
    if isinstance(error, ValidationError):
        raise InvalidLabels(error.message) from error
