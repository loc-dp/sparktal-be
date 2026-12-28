"""Stable codes for API errors: the frontend translates by code, not by the English sentence.

`coded()` ties a message to its code where the message is written; the exception handler finds
the code again with `code_for()`. A shipped code is never renamed or reused.

A message with run-time values in it is raised with `code=with_params(code, name=value)` instead,
so the client gets the values beside the sentence.

A new code also needs a sentence in the frontend's `messages/en.json` and `messages/vi.json`, and
`npm run api:sync` there, after `openapi.yaml` is regenerated here.
"""

# Codes DRF itself produces, and our catch-alls. Their messages are not registered.
GENERIC_CODES: frozenset[str] = frozenset(
    {
        "required",
        "blank",
        "null",
        "invalid",
        "invalid_choice",
        "max_length",
        "min_length",
        "max_value",
        "min_value",
        "unique",
        "not_found",
        "permission_denied",
        "not_authenticated",
        "authentication_failed",
        "throttled",
        "csrf_failed",
        "parse_error",
        "method_not_allowed",
        "invalid_request",
        "error",
    }
)

ERROR_CODES: frozenset[str] = GENERIC_CODES | frozenset(
    {
        # Contact details
        "email_invalid",
        "phone_invalid",
        # Candidates and uploaded documents
        "job_not_open",
        "not_assigned",
        "not_joined",
        "cv_required",
        "already_submitted",
        "notes_locked",
        "notes_job_closed",
        "candidate_in_use",
        "boolean_syntax",
        "cv_parse_quota",
        "age_out_of_range",
        "too_many_skills",
        "too_many_languages",
        "full_name_required",
        "years_out_of_range",
        "salary_negative",
        "cv_file_type",
        "cv_file_size",
        "file_content_mismatch",
        # Chat
        "chat_file_type",
        "chat_file_size",
        "mention_not_allowed",
        "message_too_long",
        "message_empty",
        # Companies
        "no_company",
        "cannot_edit_company_page",
        "admin_only_team",
        "member_not_found",
        "team_not_found",
        "file_too_large",
        "unsupported_image",
        "image_too_large",
        "invite_email_failed",
        "password_already_set",
        "email_taken",
        "account_locked",
        "invite_locked_account",
        "last_admin",
        "cannot_remove_self",
        "team_required",
        "team_foreign",
        "company_name_length",
        "team_name_length",
        "team_name_taken",
        "team_not_empty",
        "team_has_jobs",
        "team_choice_conflict",
        "address_incomplete",
        "office_place_required",
        "company_name_required",
        "website_invalid",
        "linkedin_url_invalid",
        "facebook_url_invalid",
        "text_too_long",
        "company_location_required",
        "too_many_offices",
        "year_out_of_range",
        "industry_required",
        "company_type_required",
        "year_required",
        "size_range_required",
        "about_required",
        "about_too_short",
        # Exports
        "export_rate_limited",
        "export_not_ready",
        "export_expired",
        "too_many_exports",
        "export_empty",
        "applications_not_in_job",
        # Hiring
        "pick_teammate",
        "only_approver",
        "not_your_note",
        "stage_conflict",
        "cannot_revert",
        "not_a_duplicate",
        "duplicate_review_requested",
        "start_date_out_of_range",
        "placement_started",
        "start_date_from_today",
        "not_payable",
        "no_show_window",
        "leave_window",
        "approval_decided",
        "approval_pending",
        "archive_reason_required",
        "offer_deadline_past",
        "offer_deadline_too_far",
        "interview_time_order",
        "decline_reason_required",
        "note_empty",
        "discussion_empty",
        "left_date_required",
        "left_reason_required",
        "left_note_required",
        # Jobs
        "not_yours",
        "admin_only_proposals",
        "comment_reply_closed",
        "not_your_comment",
        "job_comments_closed",
        "cannot_hide_comment",
        "jd_parsing_off",
        "jd_parse_quota",
        "jd_file_type",
        "jd_file_size",
        "bounty_type_required",
        "bounty_amount_required",
        "bounty_pct_range",
        "bounty_amount_too_large",
        "job_not_posted",
        "job_not_waiting",
        "bounty_required",
        "recruiter_required",
        "job_not_distributed",
        "marketplace_off",
        "job_not_live",
        "recruiter_not_approved",
        "last_recruiter",
        "distribution_refused",
        "job_delete_blocked",
        "job_rule",
        "job_title_required",
        "job_why_required",
        "job_roles_required",
        "job_qualifications_required",
        "job_role_type_required",
        "job_working_hours_required",
        "job_languages_required",
        "job_office_required",
        "job_work_times_required",
        "work_times_incomplete",
        "work_times_order",
        "work_hours_describe",
        "proposal_decided",
        "proposal_job_changed",
        "proposal_empty",
        "note_required",
        "office_foreign",
        "skill_too_long",
        "salary_range",
        "teams_foreign",
        "team_pick_required",
        "private_job_team",
        "viewer_not_in_teams",
        "viewer_own_team",
        "team_without_viewer",
        # Ops
        "unknown_recruiter",
        "payment_date_future",
        # Recruiters
        "profile_rejected",
        "nickname_invalid",
        "too_many_expertise",
        "expertise_invalid",
        "nickname_taken",
        "bio_too_long",
        "recruiter_already_approved",
        "recruiter_already_rejected",
        "review_refused",
        "recruiter_invite_failed",
        "recruiter_pending_review",
        "recruiter_account_required",
        # Ops permissions
        "staff_only",
    }
)

# The values a code comes with, by name. A client may still get the code without them.
ERROR_PARAMS: dict[str, frozenset[str]] = {
    # Filled in by `apps.core.exceptions`
    "throttled": frozenset({"minutes"}),
    "export_rate_limited": frozenset({"minutes"}),
    "max_length": frozenset({"limit"}),
    "min_length": frozenset({"limit"}),
    "max_value": frozenset({"limit"}),
    "min_value": frozenset({"limit"}),
    # Given where the error is raised
    "file_content_mismatch": frozenset({"type"}),
    "file_too_large": frozenset({"size", "limit"}),
    "unsupported_image": frozenset({"name"}),
    "year_out_of_range": frozenset({"max"}),
    "about_too_short": frozenset({"remaining"}),
    "only_approver": frozenset({"name"}),
    "team_without_viewer": frozenset({"team"}),
}

_CODES: dict[str, str] = {}  # message -> code


class ErrorCode(str):
    """A code that carries the values of its message.

    DRF rebuilds the text of an error but passes the code object on as it is, so the values
    reach the exception handler on the code.
    """

    params: dict[str, str | int | float]


def with_params(code: str, **params: str | int | float) -> ErrorCode:
    """`code` with the values of its message, named as in `ERROR_PARAMS`."""
    if code not in ERROR_CODES:
        raise ValueError(f"Unknown error code {code!r}.")
    names = ERROR_PARAMS.get(code, frozenset())
    if params.keys() != names:
        raise ValueError(f"{code!r} takes the values {sorted(names)}, not {sorted(params)}.")
    carrier = ErrorCode(code)
    carrier.params = params
    return carrier


def coded(text: str, code: str) -> str:
    """Register `text` as the message of `code` and return it unchanged.

    One message has one code and one code has one message, so a clash raises at import time.
    """
    if code not in ERROR_CODES:
        raise ValueError(f"Unknown error code {code!r}.")
    if _CODES.get(text, code) != code:
        raise ValueError(f"{text!r} already has the code {_CODES[text]!r}.")
    for message, known in _CODES.items():
        if known == code and message != text:
            raise ValueError(f"{code!r} already has the message {message!r}.")
    _CODES[text] = code
    return text


def code_for(text: str) -> str | None:
    """The code registered for a message, or None."""
    return _CODES.get(text)


# DRF's `EmailField` writes the first sentence itself. Registered here, it carries our code on
# every email field, with nothing to repeat on the field.
EMAIL_INVALID = coded("Enter a valid email address.", "email_invalid")
PHONE_INVALID = coded("Enter a valid phone number.", "phone_invalid")
