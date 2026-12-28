"""Nested objects and enums are typed in the OpenAPI schema, so the typed client needs no cast."""

from typing import Any

import pytest
from django.core.exceptions import FieldDoesNotExist
from drf_spectacular.generators import SchemaGenerator

# A partial job patch of mixed types, left free-form on purpose.
FREE_FORM = {
    ("ChangeRequest", "changes"),
    ("ChangeRequest", "current"),
    ("ChangeRequestCreateRequest", "changes"),
}


@pytest.fixture(scope="module")
def generated() -> tuple[SchemaGenerator, dict[str, Any]]:
    generator = SchemaGenerator()
    return generator, generator.get_schema(request=None, public=True)


@pytest.fixture(scope="module")
def schemas(generated: tuple[SchemaGenerator, dict[str, Any]]) -> dict[str, Any]:
    components: dict[str, Any] = generated[1]["components"]["schemas"]
    return components


def _is_free_form(node: Any) -> bool:
    if isinstance(node, dict):
        if node.get("additionalProperties") in ({}, True):
            return True
        return any(_is_free_form(value) for value in node.values())
    return isinstance(node, list) and any(_is_free_form(item) for item in node)


def _ref(node: dict[str, Any]) -> str | None:
    """The component a property points at, written bare or wrapped in `allOf`."""
    wrapped = node.get("allOf", [node])
    target: str | None = wrapped[0].get("$ref")
    return target.rsplit("/", 1)[-1] if target and len(wrapped) == 1 else None


def _values(schemas: dict[str, Any], node: dict[str, Any]) -> list[Any]:
    """Every value an enum property allows, `None` among them when it may be null; empty for a
    property that is not an enum."""
    if "oneOf" in node:
        return [value for part in node["oneOf"] for value in _values(schemas, part)]
    name = _ref(node)
    values: list[Any] = (schemas[name] if name else node).get("enum", [])
    return values


def test_only_the_job_patches_are_free_form(schemas: dict[str, Any]) -> None:
    found = {
        (component, name)
        for component, schema in schemas.items()
        for name, node in schema.get("properties", {}).items()
        if _is_free_form(node)
    }

    assert found == FREE_FORM


@pytest.mark.parametrize(
    ("component", "name", "target"),
    [
        ("Channel", "job", "ChannelJob"),
        ("Channel", "company", "ChannelCompany"),
        ("Channel", "recruiter", "ChannelRecruiter"),
        ("Channel", "last_message", "ChannelLastMessage"),
        ("PublicJob", "company", "PublicCompany"),
        ("RecruiterJob", "company", "RecruiterJobCompany"),
        ("RecruiterJobDetail", "company", "RecruiterJobDetailCompany"),
        ("MarketplaceJobListItem", "company", "MarketplaceCompany"),
        ("MarketplaceJob", "company", "MarketplaceCompany"),
    ],
)
def test_a_nested_object_has_its_component(
    schemas: dict[str, Any], component: str, name: str, target: str
) -> None:
    assert _ref(schemas[component]["properties"][name]) == target


@pytest.mark.parametrize(
    ("component", "keys"),
    [
        ("ChannelJob", {"id", "title", "status"}),
        ("ChannelCompany", {"id", "name"}),
        ("ChannelRecruiter", {"id", "nickname"}),
        (
            "ChannelLastMessage",
            {"id", "kind", "body", "author_id", "author_name", "attachment_name", "created_at"},
        ),
        ("PublicCompany", {"name", "about", "logo_url"}),
        ("RecruiterJobCompany", {"id", "name", "logo"}),
        ("RecruiterJobDetailCompany", {"id", "name", "industry", "logo"}),
        ("MarketplaceCompany", {"id", "name", "industry"}),
    ],
)
def test_a_nested_component_requires_every_key(
    schemas: dict[str, Any], component: str, keys: set[str]
) -> None:
    assert set(schemas[component]["properties"]) == keys
    assert set(schemas[component]["required"]) == keys


@pytest.mark.parametrize(
    ("component", "name"),
    [
        ("Channel", "last_message"),
        ("ChannelLastMessage", "author_id"),
        ("PublicCompany", "logo_url"),
        ("RecruiterJobCompany", "logo"),
        ("RecruiterJobDetailCompany", "logo"),
    ],
)
def test_a_value_that_can_be_missing_is_nullable(
    schemas: dict[str, Any], component: str, name: str
) -> None:
    assert schemas[component]["properties"][name]["nullable"] is True


@pytest.mark.parametrize("component", ["Message", "Channel", "RecruiterJob"])
def test_a_response_only_component_requires_every_property(
    schemas: dict[str, Any], component: str
) -> None:
    assert set(schemas[component]["required"]) == set(schemas[component]["properties"])


@pytest.mark.parametrize(
    ("component", "name", "values"),
    [
        ("ChannelJob", "status", ["draft", "submitted", "pending", "active", "closed"]),
        ("ChannelLastMessage", "kind", ["user", "system"]),
        (
            "HomeJobRow",
            "current_stage",
            ["shortlisted", "new", "screen", "interview", "offer", "onboarded", "rejected", None],
        ),
        (
            "HomeAction",
            "kind",
            ["job_submitted", "change_request", "job_pending", "new_applicants"],
        ),
        ("HomeAction", "proposal_kind", ["edit", "close", "reopen", "delete"]),
    ],
)
def test_a_choice_is_an_enum(
    schemas: dict[str, Any], component: str, name: str, values: list[str | None]
) -> None:
    assert _values(schemas, schemas[component]["properties"][name]) == values


def test_the_proposal_of_a_home_action_stays_optional(schemas: dict[str, Any]) -> None:
    # Only a `change_request` action carries them.
    assert not {"proposal_kind", "proposed_by"} & set(schemas["HomeAction"]["required"])


@pytest.mark.parametrize("name", ["MessageKindEnum", "StageEnum"])
def test_an_enum_shared_by_two_components_keeps_its_name(
    schemas: dict[str, Any], name: str
) -> None:
    assert name in schemas


@pytest.mark.parametrize(
    ("component", "name", "enum"),
    [
        ("Candidate", "location", "LocationEnum"),
        ("CandidateFacts", "location", "LocationEnum"),
        ("SubmissionCandidateFacts", "location", "LocationEnum"),
        ("OpsJobDetail", "working_hours", "WorkingHoursEnum"),
        ("OpsJobDetail", "role_type", "RoleTypeEnum"),
        ("OpsJobDetail", "search_duration", "SearchDurationEnum"),
        ("RecruiterJobDetail", "working_hours", "WorkingHoursEnum"),
        ("RecruiterJobDetail", "role_type", "RoleTypeEnum"),
        ("RecruiterJobDetail", "search_duration", "SearchDurationEnum"),
    ],
)
def test_a_read_only_choice_that_may_be_blank_says_so(
    schemas: dict[str, Any], component: str, name: str, enum: str
) -> None:
    node = schemas[component]["properties"][name]

    assert [_ref(part) for part in node["oneOf"]] == [enum, "BlankEnum"]
    assert node["readOnly"] is True
    assert "nullable" not in node


def _referenced(node: Any) -> set[str]:
    """The names of the components `node` points at, however deep."""
    if isinstance(node, dict):
        own = {node["$ref"].rsplit("/", 1)[-1]} if "$ref" in node else set()
        return own.union(*map(_referenced, node.values()))
    return set().union(*map(_referenced, node)) if isinstance(node, list) else set()


def _stores_blank(model: Any, source: str) -> bool:
    """Whether the model field behind `source` has choices, may be "" and is never null."""
    *path, last = source.split(".")
    try:
        for step in path:
            model = model._meta.get_field(step).related_model
            if model is None:
                return False  # a step that is not a relation
        field = model._meta.get_field(last)
    except FieldDoesNotExist:
        return False  # an annotation, a property or a method
    return bool(getattr(field, "choices", None)) and field.blank and not field.null


def test_no_response_choice_forbids_the_blank_its_model_field_stores(
    generated: tuple[SchemaGenerator, dict[str, Any]], schemas: dict[str, Any]
) -> None:
    generator, document = generated
    responses = [op["responses"] for path in document["paths"].values() for op in path.values()]
    reachable, todo = set(), _referenced(responses)
    while todo:
        reachable.add(name := todo.pop())
        todo |= _referenced(schemas[name]) - reachable
    checked, missing = set(), set()
    for (name, kind), component in generator.registry._components.items():
        serializer = component.object
        model = getattr(getattr(serializer, "Meta", None), "model", None)
        if kind != "schemas" or name not in reachable or model is None:
            continue
        cls = serializer if isinstance(serializer, type) else type(serializer)
        for prop, field in cls().fields.items():
            values = _values(schemas, schemas[name]["properties"].get(prop, {}))
            if values and _stores_blank(model, field.source):
                checked.add(f"{name}.{prop}")
                if "" not in values:
                    missing.add(f"{name}.{prop}")

    assert "Candidate.location" in checked  # the walk reaches the fields; it did not pass empty
    assert missing == set()
