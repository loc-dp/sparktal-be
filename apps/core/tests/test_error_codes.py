"""Every message a client can read has a code from `ERROR_CODES` (the error contract).

The guard walks the source of `apps/`, so a new sentence without a code fails here with its file and
line: write it as a `coded()` constant, or raise it with `code=`; when the sentence has values the
client needs, that is `code=with_params(...)`, whose code and value names are checked too. It looks
at the arguments of the calls in `BUILDERS` and of every `APIException` class under `apps/`, at
`default_detail`, `error_messages` and permission `message`, at dicts that are filled and then
raised, and at constants named `*_MESSAGE` or `*_MESSAGES`. It also refuses a `Response` with an
error status written out: that one never reaches the exception handler, so it has no code at all.
`REPORTS` names where such a `Response` is not a message.

It reads the source without running it, so it does not see a new sentence that gets to an error
some other way: through a lowercase variable; as a literal, or a constant with another name, that
travels through a loop, a helper's return value or an attribute (`locked_resend_detail`); through a
helper, or an exception that is no `APIException`, missing from `BUILDERS`; as the `message=` of a
validator; as the text of a caught exception that is not ours; in a `Response` whose status is a
variable; inside an exception class (`super().__init__("…")`, `self.detail = "…"`); or in Django's
`HttpResponse` and `JsonResponse`. `test_every_domain_code_is_used` still
fails if a sentence loses the only `coded()` of its code, however it travels.
"""

import ast
from collections.abc import Callable, Iterator
from datetime import timedelta
from functools import cache
from pathlib import Path
from typing import Any, cast

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from rest_framework import exceptions as drf_exceptions
from rest_framework.test import APIClient

from apps.accounts.invites import InviteError
from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.candidates.models import Candidate, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.core.errors import ERROR_CODES, ERROR_PARAMS, GENERIC_CODES
from apps.exports.constants import RATE_LIMIT_MAX
from apps.exports.throttle import consume_export_quota
from apps.hiring.tests.factories import PlacementFactory
from apps.jobs.models import Job, JobStatus
from apps.recruiters.models import RecruiterProfile, RecruiterStatus
from apps.recruiters.tests.factories import RecruiterProfileFactory

ROOT = Path(__file__).resolve().parents[3]
SKIPPED_DIRS = {"tests", "testing", "migrations", "management"}

# Calls whose arguments become messages, with how many leading arguments are not messages. The
# `APIException` classes, DRF's and ours, are found by `api_errors()` and need no line here.
BUILDERS: dict[str, int] = {
    **dict.fromkeys(
        (
            "ErrorDetail",
            # Ours that a view turns into an API error
            "StageConflict",
            "PlacementConflict",
            "CommentRejected",
            "ImageTooLarge",
        ),
        0,
    ),
    "_refuse": 1,  # apps.jobs.viewers: the field name comes first
    "validate_document": 1,  # apps.core.documents: the upload comes first
}
DRF_ERRORS = frozenset(
    name
    for name, value in vars(drf_exceptions).items()
    if isinstance(value, type) and issubclass(value, drf_exceptions.APIException)
)
MESSAGE_ATTRIBUTES = {"default_detail", "error_messages", "default_error_messages"}
# Codes whose values `apps.core.exceptions` fills in, so they are raised as plain text.
HANDLER_VALUES = {
    "throttled",
    "export_rate_limited",
    "max_length",
    "min_length",
    "max_value",
    "min_value",
}
# Constants that end in `_MESSAGE` and are not text for the client.
NOT_MESSAGES = {
    "LATEST_MESSAGE",  # apps.chat.serializers: the name of a prefetch attribute
    "NEW_MESSAGE",  # apps.notifications.kinds: a notification kind
}
# (file, class) whose `Response` with an error status is a report for a program, with no message.
REPORTS = {
    ("apps/core/api.py", "ReadyView"),  # says which part is down, to a readiness probe
}


class Module:
    """A parsed source file, with what it takes to follow a constant to where it is written."""

    def __init__(self, path: str, source: str) -> None:
        self.path = path
        self.nodes = list(ast.walk(ast.parse(source)))
        self.constants: dict[str, ast.expr] = {}
        self.imported: dict[str, tuple[str, str]] = {}  # local name -> (module, name there)
        self.classes = [node for node in self.nodes if isinstance(node, ast.ClassDef)]
        for node in self.nodes:  # outermost first, so a class member does not hide a constant
            for name, value in _assignments(node):
                if isinstance(name, ast.Name) and name.id.isupper():
                    self.constants.setdefault(name.id, value)
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                for alias in node.names:
                    self.imported[alias.asname or alias.name] = (node.module, alias.name)

    def original(self, node: ast.expr) -> str:
        """The name a class or function has where it is defined; "" for another expression."""
        match node:
            case ast.Name(id=name):
                return self.imported.get(name, ("", name))[1]
            case ast.Attribute(attr=name):
                return name
        return ""

    def called(self, call: ast.Call) -> str:
        return self.original(call.func)

    def builds(self, call: ast.Call) -> int | None:
        """How many leading arguments of `call` are not messages; None if it takes no message."""
        name = self.called(call)
        if name in BUILDERS:
            return BUILDERS[name]
        return 0 if name in _subclasses([self], api_errors()) else None

    def at(self, node: ast.expr) -> str:
        return f"{self.path}:{node.lineno}"

    def find(self, name: str) -> "tuple[Module, ast.expr] | None":
        if name in self.constants:
            return self, self.constants[name]
        if name in self.imported:
            module, original = self.imported[name]
            if module.startswith("apps."):
                return load(module).find(original)
        return None


@cache
def load(dotted: str) -> Module:
    path = ROOT.joinpath(*dotted.split("."))
    file = path / "__init__.py" if path.is_dir() else path.with_suffix(".py")
    return Module(str(file.relative_to(ROOT)), file.read_text())


def _subclasses(modules: list[Module], known: frozenset[str]) -> frozenset[str]:
    """`known` with the classes of `modules` that inherit from one of them, however deep."""
    found = known | {
        cls.name
        for module in modules
        for cls in module.classes
        if any(module.original(base) in known for base in cls.bases)
    }
    return found if found == known else _subclasses(modules, found)


@cache
def api_errors() -> frozenset[str]:
    """The names of the `APIException` classes of DRF and of `apps/`. Django's `ValidationError`
    and `PermissionDenied` share theirs with DRF."""
    return _subclasses(list(_app_modules()), DRF_ERRORS)


def _assignments(node: ast.AST) -> Iterator[tuple[ast.expr, ast.expr]]:
    match node:
        case ast.Assign(targets=targets, value=value):
            for target in targets:
                yield target, value
        case ast.AnnAssign(target=target, value=value) if value is not None:
            yield target, value


def _message_parts(module: Module, node: ast.AST) -> Iterator[ast.expr]:
    """The literals, f-strings and constants of an expression that become message text. Dict keys,
    lookup keys, `coded()`, and `with_params()` and nested error calls (checked on their own) do not
    count."""
    match node:
        case ast.Constant(value=str()) | ast.JoinedStr():
            yield node
        case ast.Name(id=name) | ast.Attribute(attr=name) if name.isupper():
            yield cast(ast.expr, node)
        case ast.Dict(values=values):
            for value in values:
                yield from _message_parts(module, value)
        case ast.Subscript(value=value):
            yield from _message_parts(module, value)
        case ast.Call() if (
            module.called(node) in ("coded", "with_params") or module.builds(node) is not None
        ):
            return
        case _:
            for child in ast.iter_child_nodes(node):
                yield from _message_parts(module, child)


def _bare(module: Module, expr: ast.expr, seen: frozenset[str] = frozenset()) -> Iterator[str]:
    """Where `expr` would send a sentence that has no code."""
    for part in _message_parts(module, expr):
        if isinstance(part, ast.Name | ast.Attribute):
            name = part.id if isinstance(part, ast.Name) else part.attr
            if name not in seen and (found := module.find(name)):
                for where in _bare(*found, seen | {name}):
                    yield f"{where} {name} is not coded() (used at {module.at(part)})"
        else:
            yield module.at(part)


def _check_call(module: Module, call: ast.Call) -> Iterator[str]:
    name = module.called(call)
    leading = module.builds(call)
    if leading is None:
        return
    args = call.args
    code = next((keyword.value for keyword in call.keywords if keyword.arg == "code"), None)
    if name == "ErrorDetail" and len(args) > 1:
        args, code = args[:1], args[1]
    if code is not None:
        if isinstance(code, ast.Constant) and code.value not in ERROR_CODES:
            yield f"{module.at(code)} unknown code {code.value!r}"
        elif isinstance(code, ast.Constant) and code.value in ERROR_PARAMS.keys() - HANDLER_VALUES:
            yield f"{module.at(code)} {code.value!r} has values: raise it with with_params()"
        return
    details = [k.value for k in call.keywords if k.arg in ("detail", "message")]
    for arg in (*args[leading:], *details):
        yield from _bare(module, arg)


def _check_params(module: Module, call: ast.Call) -> Iterator[str]:
    """A wrong name would only raise once a client meets the error."""
    if module.called(call) != "with_params":
        return
    match call.args:
        case [ast.Constant(value=str(code))] if code in ERROR_PARAMS:
            given = {keyword.arg for keyword in call.keywords}
            if given != ERROR_PARAMS[code]:
                yield f"{module.at(call)} {code!r} takes the values {sorted(ERROR_PARAMS[code])}"
        case _:
            yield f"{module.at(call)} with_params needs a code written out, from ERROR_PARAMS"


def _is_error_status(node: ast.AST) -> bool:
    match node:
        case ast.Constant(value=int(value)):
            return value >= 400
        case ast.Name(id=name) | ast.Attribute(attr=name):
            return name.startswith(("HTTP_4", "HTTP_5"))
    return False


def _check_response(module: Module, call: ast.Call) -> Iterator[str]:
    if module.called(call) != "Response":
        return
    statuses = [*call.args[1:2], *(k.value for k in call.keywords if k.arg == "status")]
    if any(_is_error_status(node) for status in statuses for node in ast.walk(status)):
        yield f"{module.at(call)} raise an error instead of a Response with an error status"


def _check_class(module: Module, node: ast.ClassDef) -> Iterator[str]:
    body = dict(
        (target.id, value)
        for statement in node.body
        for target, value in _assignments(statement)
        if isinstance(target, ast.Name)
    )
    if "default_detail" in body:
        code = body.get("default_code")
        if not (isinstance(code, ast.Constant) and code.value in ERROR_CODES):
            yield f"{module.path}:{node.lineno} {node.name} needs a default_code in ERROR_CODES"
    if not any("Permission" in ast.unparse(base) for base in node.bases):
        return
    for inner in ast.walk(node):
        for target, value in _assignments(inner):
            if ast.unparse(target) in ("message", "self.message"):
                yield from _bare(module, value)


def _names_messages(name: str) -> bool:
    return name.isupper() and name.endswith(("_MESSAGE", "_MESSAGES")) and name not in NOT_MESSAGES


def _check(module: Module) -> Iterator[str]:
    raised: set[str] = set()  # names of dicts handed to an error, filled line by line before that
    for node in module.nodes:
        if isinstance(node, ast.Call) and module.builds(node) is not None:
            raised |= {arg.id for arg in node.args if isinstance(arg, ast.Name)}
    reports = {
        inner
        for outer in module.classes
        if (module.path, outer.name) in REPORTS
        for inner in ast.walk(outer)
    }

    for node in module.nodes:
        match node:
            case ast.Call():
                yield from _check_call(module, node)
                yield from _check_params(module, node)
                if node not in reports:
                    yield from _check_response(module, node)
                for keyword in node.keywords:
                    if keyword.arg == "error_messages":
                        yield from _bare(module, keyword.value)
                # `errors.update({...})`
                match node.func, node.args:
                    case ast.Attribute(value=ast.Name(id=name), attr="update"), [
                        ast.Dict() as more
                    ]:
                        if name in raised:
                            yield from _bare(module, more)
            case ast.ClassDef():
                yield from _check_class(module, node)
            case ast.Dict(keys=keys, values=values):
                for key, value in zip(keys, values, strict=True):
                    if isinstance(key, ast.Constant) and key.value == "error_messages":
                        yield from _bare(module, value)
        for target, value in _assignments(node):
            match target:
                case ast.Name(id=name) if name in MESSAGE_ATTRIBUTES or _names_messages(name):
                    yield from _bare(module, value)
                case ast.Name(id=name) if name in raised and isinstance(value, ast.Dict):
                    yield from _bare(module, value)
                case ast.Subscript(value=ast.Name(id=name)) if name in raised:
                    yield from _bare(module, value)


def _app_modules() -> Iterator[Module]:
    for file in sorted((ROOT / "apps").rglob("*.py")):
        relative = file.relative_to(ROOT)
        if SKIPPED_DIRS.isdisjoint(relative.parts) and file.name != "admin.py":
            yield Module(str(relative), file.read_text())


def _codes_written(module: Module) -> Iterator[str]:
    """The codes a file gives to a message, however it gives them."""
    for node in module.nodes:
        if not isinstance(node, ast.Call):
            continue
        codes = [keyword.value for keyword in node.keywords if keyword.arg == "code"]
        if module.called(node) in ("coded", "ErrorDetail"):
            codes += node.args[1:2]
        if module.called(node) == "with_params":
            codes += node.args[:1]
        for code in codes:
            if isinstance(code, ast.Constant) and isinstance(code.value, str):
                yield code.value


def test_every_client_message_has_a_code() -> None:
    problems = {problem for module in _app_modules() for problem in _check(module)}

    assert not problems, "Messages without a code:\n" + "\n".join(sorted(problems))


def test_the_guard_finds_our_error_classes() -> None:
    assert {"Conflict", "ReviewError", "CandidateInUse", "ExportGone"} <= api_errors()


def test_every_domain_code_is_used() -> None:
    written = {code for module in _app_modules() for code in _codes_written(module)}

    missing = ERROR_CODES - GENERIC_CODES - written

    assert not missing, f"Codes that no message carries: {sorted(missing)}"


@pytest.mark.parametrize(
    "source",
    [
        'raise ValidationError({"name": ["Too short."]})',
        'return ValidationError(f"Not a {kind}.")',
        'raise serializers.ValidationError("Too short.", code="not_a_code")',
        'raise MemberRuleError("Too short.")',
        'X = "Too short."\nraise StageConflict(X)',
        'class A(APIException):\n    default_detail = "Too short."\n    default_code = "error"',
        'class A(APIException):\n    default_detail = coded("x", "error")\n    default_code = "a"',
        'field(error_messages={"blank": "Too short."})',
        'extra = {"error_messages": {"blank": "Too short."}}',
        'class IsA(BasePermission):\n    message = "Staff only."',
        'errors = {}\nerrors["a"] = ["Too short."]\nraise ValidationError(errors)',
        '_refuse("teams", "Too short.")',
        'REQUIRED_MESSAGES = {"title": "Enter a title"}',
        # An `APIException` of our own: here, two levels down, and defined in another file
        'class Refused(APIException):\n    pass\nraise Refused("Too short.")',
        "class A(B):\n    pass\nclass B(exceptions.NotFound):\n    pass\nraise A(f'No {x}.')",
        'from apps.candidates.api import CandidateInUse as InUse\nraise InUse("Too short.")',
        'return Response({"detail": "Too short."}, status=400)',
        'return Response({"detail": X}, status=status.HTTP_409_CONFLICT)',
        "return Response(body, HTTP_502_BAD_GATEWAY)",
        "return Response(body, status=200 if fine else 503)",
        'raise NotFound(f"Only {x}.", code=with_params("no_such_code", name=x))',
        'raise NotFound(f"Only {x}.", code=with_params("only_approver", team=x))',
        'raise NotFound(f"Only {x}.", code="only_approver")',
        'raise NotFound(f"Only {x}.", code=with_params(code, name=x))',
        'class A:\n    NAME_MESSAGE = f"Up to {n}."',
    ],
)
def test_the_guard_catches(source: str) -> None:
    assert list(_check(Module("sample.py", source)))


@pytest.mark.parametrize(
    "source",
    [
        'X = coded("Too short.", "error")\nraise ValidationError({"name": [X]})',
        'raise ValidationError({"name": [f"Unknown {name}."]}, code="invalid_request")',
        'e = {}\ne["a"] = [ErrorDetail("Too short.", "error")]\nraise ValidationError(e)',
        'raise ValidationError({"t": [M["t"]]})\nM = {"t": coded("x", "error")}',
        'X = coded("x", "error")\nclass S(TextChoices):\n    X = "x", "X"\nraise StageConflict(X)',
        'REQUIRED_MESSAGES = {"title": coded("x", "error")}\nLATEST_MESSAGE = "latest_message"',
        'class A(APIException):\n    pass\nX = coded("Too short.", "error")\nraise A(X)',
        'class A(RuntimeError):\n    pass\nraise A("Never sent to a client.")',
        'return Response({"detail": "Done."}, status=201)',
        "return Response(body, status=status.HTTP_202_ACCEPTED)",
        "return Response(body, status=code)",
        'raise NotFound(f"Only {x}.", code=with_params("only_approver", name=x))',
        'raise Throttled(wait=wait, detail=f"Up to {x}.", code="export_rate_limited")',
        '_refuse("a", *(ErrorDetail(f"{x}.", with_params("only_approver", name=x)) for x in y))',
    ],
)
def test_the_guard_accepts(source: str) -> None:
    assert not list(_check(Module("sample.py", source)))


def test_the_guard_passes_over_a_report_only_where_it_is_named() -> None:
    source = "class {}:\n    def get(self):\n        return Response(body, status=503)"
    assert not list(_check(Module("apps/core/api.py", source.format("ReadyView"))))
    assert list(_check(Module("apps/core/api.py", source.format("CsrfView"))))
    assert list(_check(Module("apps/jobs/api.py", source.format("ReadyView"))))


# What the client reads. Each of these goes through a real view.

ClientFor = Callable[[User], APIClient]
NOTES = {"reason_for_leaving": "Limited growth", "motivation": "Larger projects"}


@pytest.fixture
def staff_client(client_for: ClientFor) -> APIClient:
    return client_for(cast(User, UserFactory(kind=UserKind.STAFF, is_staff=True)))


def submit(client: APIClient, job: Job, recruiter: RecruiterProfile, **extra: Any) -> Any:
    candidate = extra.pop("candidate", None) or cast(Candidate, CandidateFactory(owner=recruiter))
    return client.post(
        f"/api/v1/jobs/{job.id}/submissions",
        {"candidate_id": str(candidate.pk), **NOTES, **extra},
        format="multipart",
    )


def test_submitting_to_a_closed_job(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile, joined_job: Job
) -> None:
    Job.objects.filter(pk=joined_job.pk).update(status=JobStatus.CLOSED)

    response = submit(recruiter_client, joined_job, recruiter_profile)

    assert response.status_code == 403
    assert response.json()["code"] == "job_not_open"


def test_submitting_the_same_candidate_twice(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile, joined_job: Job
) -> None:
    candidate = CandidateFactory(owner=recruiter_profile)
    ApplicationFactory(job=joined_job, recruiter=recruiter_profile, candidate=candidate)

    response = submit(recruiter_client, joined_job, recruiter_profile, candidate=candidate)

    assert response.status_code == 409
    assert response.json() == {
        "detail": "You have already submitted this candidate to this job.",
        "code": "already_submitted",
    }


def test_a_cv_whose_content_does_not_match_keeps_its_code(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile, joined_job: Job
) -> None:
    upload = SimpleUploadedFile("cv.pdf", b"not a pdf")

    response = submit(recruiter_client, joined_job, recruiter_profile, cv_file=upload)

    assert response.status_code == 400
    assert response.json()["fields"]["cv_file"][0]["code"] == "file_content_mismatch"


@pytest.mark.django_db
def test_posting_a_job_with_no_title(client_for: ClientFor, company_admin: User) -> None:
    response = client_for(company_admin).post(
        "/api/v1/jobs", {"title": "", "intent": "post"}, format="json"
    )

    assert response.status_code == 400
    assert response.json()["fields"]["title"][0]["code"] == "job_title_required"


def test_a_negative_salary(recruiter_client: APIClient) -> None:
    response = recruiter_client.post(
        "/api/v1/candidates", {"full_name": "Lan", "expected_salary": -1}, format="json"
    )

    assert response.status_code == 400
    assert response.json()["fields"]["expected_salary"][0]["code"] == "salary_negative"


def test_a_leave_outside_the_guarantee(
    client_for: ClientFor, company_admin: User, job: Job
) -> None:
    today = timezone.localdate()
    placement = PlacementFactory(
        application=ApplicationFactory(job=job, stage=Stage.ONBOARDED),
        start_date=today - timedelta(days=100),
        guarantee_days=60,
    )

    response = client_for(company_admin).post(
        f"/api/v1/placements/{placement.pk}/report",
        {"outcome": "left", "leave_reason": "resigned", "ended_on": str(today)},
        format="json",
    )

    assert response.status_code == 409
    assert response.json()["code"] == "leave_window"


@pytest.mark.django_db
def test_approving_a_recruiter_twice(staff_client: APIClient) -> None:
    profile = RecruiterProfileFactory(status=RecruiterStatus.PENDING)
    url = f"/api/v1/ops/recruiters/{profile.pk}/approve"

    assert staff_client.post(url).status_code == 200
    response = staff_client.post(url)

    assert response.status_code == 400
    assert response.json() == {
        "detail": "This recruiter is already approved.",
        "code": "recruiter_already_approved",
    }


@pytest.mark.django_db
def test_an_invite_that_cannot_be_sent(
    staff_client: APIClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise InviteError("The mail server refused the invite.")

    monkeypatch.setattr("apps.recruiters.provisioning.send_password_invite", refuse)

    response = staff_client.post(
        "/api/v1/ops/recruiters",
        {"email": "linh@example.com", "full_name": "Linh Pham", "nickname": "Linh P"},
        format="json",
    )

    assert response.status_code == 502
    assert response.json()["code"] == "recruiter_invite_failed"


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
def test_too_many_exports_says_when_to_retry(
    client_for: ClientFor, company_ta: User, job: Job
) -> None:
    ApplicationFactory(job=job)
    for _ in range(RATE_LIMIT_MAX):
        consume_export_quota(company_ta)

    response = client_for(company_ta).post(f"/api/v1/jobs/{job.id}/cv-exports", {}, format="json")

    assert response.status_code == 429
    assert response.json()["code"] == "export_rate_limited"
    assert int(response["Retry-After"]) > 0
