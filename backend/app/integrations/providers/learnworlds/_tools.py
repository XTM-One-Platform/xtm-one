# SPDX-License-Identifier: Apache-2.0

"""LearnWorlds tools: the reads, the per-course summary and the gated writes.

Every list tool reads its listing to the end (``LearnWorldsClient.all_pages``),
writes every timestamp as ISO 8601 UTC and takes ``since`` / ``until`` (ISO
dates) applied to the row's own date field. Writes (user create and update,
tags, enrol and unenrol) are declared writes: a read-only binding withholds
them, the live-writes setting and the approval policy decide the rest.

User profiles carry personal data the school holds (email, name, custom
sign-up fields): the tools return what the API returns for the users the
agent asks about, never a credential (secrets, tokens and passwords are
dropped from every answer).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._client import (
    PROVIDER,
    SOURCE,
    LearnWorldsClient,
    LearnWorldsPage,
    epoch_of,
    iso_utc,
    parse_bound,
    seg,
    with_iso_dates,
)

MAX_ANSWER_CHARS = 60_000
#: The summary reads at most this many courses' enrolments (one call each,
#: 30 calls per 10 seconds per school).
SUMMARY_MAX_COURSES = 60
_PRODUCT_TYPES = ["course", "bundle", "subscription"]
_SECRET_KEYS = frozenset({"password", "client_secret", "access_token", "refresh_token", "token", "api_key", "secret"})
REDACTED = "[redacted]"


def redact(data: Any) -> Any:
    """*data* without any credential-like field."""
    if isinstance(data, dict):
        return {
            k: (REDACTED if isinstance(k, str) and k.lower() in _SECRET_KEYS else redact(v)) for k, v in data.items()
        }
    if isinstance(data, list):
        return [redact(item) for item in data]
    return data


def render(title: str, data: Any) -> str:
    """A tool answer: a title line, then the data as compact JSON, bounded."""
    if data is None:
        return title
    body = json.dumps(redact(with_iso_dates(data)), ensure_ascii=False, default=str, separators=(",", ":"))
    if len(body) > MAX_ANSWER_CHARS:
        body = (
            body[:MAX_ANSWER_CHARS]
            + f"... [cut at {MAX_ANSWER_CHARS} of {len(body)} characters: narrow the call with since / until "
            "or the filters]"
        )
    return f"{title}\n{body}"


def _bounds(since: str | None, until: str | None) -> tuple[float | None, float | None]:
    return parse_bound(since), parse_bound(until)


def _in_window(row: Any, keys: tuple[str, ...], lo: float | None, hi: float | None) -> bool:
    if lo is None and hi is None:
        return True
    if not isinstance(row, dict):
        return False
    for key in keys:
        epoch = epoch_of(row.get(key))
        if epoch is not None:
            return (lo is None or epoch >= lo) and (hi is None or epoch < hi)
    return False


def _page_note(page: LearnWorldsPage, kept: int) -> str:
    total = f" of {page.total}" if page.total is not None else ""
    cut = " (stopped at the page cap: narrow the call)" if page.truncated else ""
    return f"{kept} row(s) kept, {len(page.rows)}{total} read over {page.pages_read} page(s){cut}"


def _money(row: dict[str, Any]) -> float:
    for key in ("price", "amount", "final_price", "total", "paid_amount"):
        value = row.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                continue
    return 0.0


def _product_id(row: dict[str, Any]) -> str:
    product = row.get("product")
    if isinstance(product, dict) and product.get("id"):
        return str(product["id"])
    for key in ("product_id", "productId", "course_id"):
        if row.get(key):
            return str(row[key])
    return ""


def _currency(row: dict[str, Any]) -> str:
    value = row.get("currency")
    return str(value) if value else ""


_Handler = Callable[..., Awaitable[str]]

_COURSE_DATES = ("created", "modified")
_USER_DATES = ("created", "signup_date")
_PAYMENT_DATES = ("created", "date")
_CERTIFICATE_DATES = ("issued", "created")
_ENROLMENT_DATES = ("created", "enrolled", "enrolled_at", "date")


def build_tools(client: LearnWorldsClient, executor: CallableToolExecutor) -> list[ToolDefinition]:
    """Every LearnWorlds tool on *client*."""

    async def _listing(
        path: str,
        action: str,
        label: str,
        *,
        params: dict[str, Any] | None = None,
        date_keys: tuple[str, ...] = ("created",),
        since: str | None = None,
        until: str | None = None,
    ) -> str:
        try:
            lo, hi = _bounds(since, until)
        except ValueError as exc:
            return f"Error: {exc}"
        page, err = await client.all_pages(path, action, params=params)
        if err or page is None:
            return err or f"Error: {PROVIDER} answered nothing while trying to {action}."
        rows = [row for row in page.rows if _in_window(row, date_keys, lo, hi)]
        return render(f"{PROVIDER} {label}: {_page_note(page, len(rows))}", rows)

    async def _one(path: str, action: str, label: str, params: dict[str, Any] | None = None) -> str:
        data, err = await client.request("GET", path, action, params=params)
        if err:
            return err
        return render(f"{PROVIDER} {label}", data)

    # --- courses, bundles, subscriptions ---------------------------------------

    async def list_learnworlds_courses(
        access: str | None = None, categories: str | None = None, since: str | None = None, until: str | None = None
    ) -> str:
        return await _listing(
            "/courses",
            "list the courses",
            "courses",
            params={"access": access, "categories": categories},
            date_keys=_COURSE_DATES,
            since=since,
            until=until,
        )

    async def get_learnworlds_course(course_id: str, include_contents: bool = False) -> str:
        data, err = await client.request("GET", f"/courses/{seg(course_id)}", f"read the course {course_id}")
        if err:
            return err
        answer: dict[str, Any] = {"course": data}
        if include_contents:
            contents, err = await client.request(
                "GET", f"/courses/{seg(course_id)}/contents", f"read the sections of course {course_id}"
            )
            answer["contents"] = err or contents
        return render(f"{PROVIDER} course {course_id}", answer)

    async def list_learnworlds_bundles(since: str | None = None, until: str | None = None) -> str:
        return await _listing(
            "/bundles", "list the bundles", "bundles", date_keys=_COURSE_DATES, since=since, until=until
        )

    async def get_learnworlds_bundle(bundle_id: str) -> str:
        return await _one(f"/bundles/{seg(bundle_id)}", f"read the bundle {bundle_id}", f"bundle {bundle_id}")

    async def list_learnworlds_subscription_plans(since: str | None = None, until: str | None = None) -> str:
        return await _listing(
            "/subscription-plans",
            "list the subscription plans",
            "subscription plans",
            date_keys=_COURSE_DATES,
            since=since,
            until=until,
        )

    # --- users -----------------------------------------------------------------

    async def list_learnworlds_users(
        email: str | None = None,
        tags: str | None = None,
        status: str | None = None,
        include_suspended: bool = False,
        since: str | None = None,
        until: str | None = None,
    ) -> str:
        if email:
            return await _one(f"/users/{seg(email)}", f"find the user {email}", f"user {email}")
        return await _listing(
            "/users",
            "list the users",
            "users",
            params={
                "items_per_page": 200,
                "tags": tags,
                "status": status,
                "include_suspended": "true" if include_suspended else None,
            },
            date_keys=_USER_DATES,
            since=since,
            until=until,
        )

    async def get_learnworlds_user(user: str) -> str:
        return await _one(f"/users/{seg(user)}", f"read the user {user}", f"user {user}")

    # --- enrolments, progress, certificates ------------------------------------

    async def list_learnworlds_user_enrollments(user: str, since: str | None = None, until: str | None = None) -> str:
        return await _listing(
            f"/users/{seg(user)}/courses",
            f"list the enrolments of user {user}",
            f"enrolments of user {user}",
            date_keys=_ENROLMENT_DATES,
            since=since,
            until=until,
        )

    async def list_learnworlds_course_users(course_id: str, since: str | None = None, until: str | None = None) -> str:
        return await _listing(
            f"/courses/{seg(course_id)}/users",
            f"list the users enrolled in course {course_id}",
            f"users enrolled in course {course_id}",
            params={"items_per_page": 200},
            date_keys=_ENROLMENT_DATES,
            since=since,
            until=until,
        )

    async def get_learnworlds_course_progress(user: str, course_id: str) -> str:
        return await _one(
            f"/users/{seg(user)}/courses/{seg(course_id)}/progress",
            f"read the progress of user {user} in course {course_id}",
            f"progress of user {user} in course {course_id}",
        )

    async def get_learnworlds_user_progress(user: str) -> str:
        return await _listing(
            f"/users/{seg(user)}/progress",
            f"read the progress of user {user}",
            f"progress of user {user} in every course",
            date_keys=("last_activity", "created"),
        )

    async def list_learnworlds_certificates(
        user: str | None = None,
        course_id: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> str:
        # LearnWorlds refuses a certificate listing without a user or a course.
        if not user and not course_id:
            return "Error: give user or course_id: LearnWorlds lists certificates per user or per course."
        return await _listing(
            "/certificates",
            "list the certificates",
            "certificates",
            params={"user_id": user, "course_id": course_id},
            date_keys=_CERTIFICATE_DATES,
            since=since,
            until=until,
        )

    # --- payments and analytics ------------------------------------------------

    async def list_learnworlds_payments(
        product_type: str | None = None,
        product_id: str | None = None,
        user: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> str:
        return await _listing(
            "/payments",
            "list the payments",
            "payments",
            params={"product_type": product_type, "product_id": product_id, "user_id": user, "items_per_page": 200},
            date_keys=_PAYMENT_DATES,
            since=since,
            until=until,
        )

    async def get_learnworlds_course_analytics(course_id: str) -> str:
        return await _one(
            f"/courses/{seg(course_id)}/analytics",
            f"read the analytics of course {course_id}",
            f"analytics of course {course_id}",
        )

    async def get_learnworlds_course_summary(
        since: str | None = None,
        until: str | None = None,
        course_ids: list[str] | None = None,
        include_drafts: bool = True,
    ) -> str:
        """Per course: status, dates, enrolments, completions and sales in the window."""
        try:
            lo, hi = _bounds(since, until)
        except ValueError as exc:
            return f"Error: {exc}"
        page, err = await client.all_pages("/courses", "list the courses")
        if err or page is None:
            return err or f"Error: {PROVIDER} answered nothing while trying to list the courses."
        courses = [c for c in page.rows if isinstance(c, dict)]
        if course_ids:
            wanted = {str(c) for c in course_ids}
            courses = [c for c in courses if str(c.get("id")) in wanted]
        if not include_drafts:
            courses = [c for c in courses if str(c.get("access") or "").lower() != "draft"]
        skipped = max(0, len(courses) - SUMMARY_MAX_COURSES)
        courses = courses[:SUMMARY_MAX_COURSES]

        payments_page, pay_err = await client.all_pages(
            "/payments", "list the payments", params={"product_type": "course", "items_per_page": 200}
        )
        revenue: dict[str, dict[str, Any]] = {}
        if payments_page is not None:
            for row in payments_page.rows:
                if not isinstance(row, dict) or not _in_window(row, _PAYMENT_DATES, lo, hi):
                    continue
                entry = revenue.setdefault(_product_id(row), {"sales": 0, "revenue": 0.0, "currencies": set()})
                entry["sales"] += 1
                entry["revenue"] += _money(row)
                if _currency(row):
                    entry["currencies"].add(_currency(row))

        rows: list[dict[str, Any]] = []
        for course in courses:
            course_id = str(course.get("id") or "")
            analytics, an_err = await client.request(
                "GET", f"/courses/{seg(course_id)}/analytics", f"read the analytics of course {course_id}"
            )
            analytics = analytics if isinstance(analytics, dict) and not an_err else {}
            enrolled = analytics.get("students") or analytics.get("enrollments") or analytics.get("users")
            completed = analytics.get("completed") or analytics.get("completions") or analytics.get("certificates")
            if enrolled is None:
                users, users_err = await client.request(
                    "GET",
                    f"/courses/{seg(course_id)}/users",
                    f"count the users of course {course_id}",
                    params={"page": 1, "items_per_page": 1},
                )
                meta = users.get("meta") if isinstance(users, dict) and not users_err else None
                if isinstance(meta, dict) and isinstance(meta.get("totalItems"), int):
                    enrolled = meta["totalItems"]
            sold = revenue.get(course_id, {})
            rows.append(
                {
                    "id": course_id,
                    "title": course.get("title"),
                    "status": course.get("access") or course.get("status"),
                    "created": course.get("created"),
                    "last_update": iso_utc(course.get("modified") or course.get("updated")),
                    "published": course.get("published") or course.get("publish_date"),
                    "price": course.get("final_price", course.get("price")),
                    "enrollments": enrolled,
                    "completions": completed,
                    "average_progress": analytics.get("avg_score_rate") or analytics.get("progress_rate"),
                    "time_spent_seconds": analytics.get("total_time_spent") or analytics.get("time_spent"),
                    "sales_in_window": sold.get("sales", 0),
                    "revenue_in_window": round(sold.get("revenue", 0.0), 2),
                    "currencies": sorted(sold.get("currencies", set())),
                    "analytics": "read" if analytics else (an_err or "none").removeprefix("Error: ")[:120],
                }
            )
        window = f"{since or 'the start'} to {until or 'now'}"
        notes = [f"{len(rows)} course(s) of {len(page.rows)} in the school, sales counted from {window}"]
        if skipped:
            notes.append(f"{skipped} more course(s) not read (cap {SUMMARY_MAX_COURSES}: pass course_ids)")
        if pay_err:
            notes.append(f"payments unread: {pay_err.removeprefix('Error: ')[:160]}")
        elif payments_page is not None and payments_page.truncated:
            notes.append("payments stopped at the page cap: narrow the window")
        return render(f"{PROVIDER} course summary: " + "; ".join(notes), rows)

    # --- writes ----------------------------------------------------------------

    async def _write(method: str, path: str, action: str, body: dict[str, Any] | None) -> str:
        data, err = await client.request(method, path, action, body=body)
        if err:
            return err
        return render(f"{PROVIDER}: done, {action}", data)

    async def create_learnworlds_user(
        email: str, username: str | None = None, fields: dict[str, Any] | None = None, send_welcome_email: bool = False
    ) -> str:
        body = {
            k: v
            for k, v in {
                "email": email,
                "username": username,
                "fields": fields,
                "send_registration_email": send_welcome_email,
            }.items()
            if v not in (None, "", {})
        }
        return await _write("POST", "/users", f"create the user {email}", body)

    async def update_learnworlds_user(
        user: str,
        email: str | None = None,
        username: str | None = None,
        fields: dict[str, Any] | None = None,
        suspended: bool | None = None,
    ) -> str:
        body = {
            k: v
            for k, v in {"email": email, "username": username, "fields": fields, "is_suspended": suspended}.items()
            if v not in (None, "", {})
        }
        if not body:
            return "Error: nothing to update: give email, username, fields or suspended."
        return await _write("PUT", f"/users/{seg(user)}", f"update the user {user}", body)

    async def set_learnworlds_user_tags(user: str, tags: list[str], action: str = "attach") -> str:
        clean = [str(t).strip() for t in tags or [] if str(t).strip()]
        if not clean:
            return "Error: give at least one tag."
        if action not in ("attach", "detach"):
            return "Error: action is attach or detach."
        return await _write(
            "PUT", f"/users/{seg(user)}/tags", f"{action} tags on user {user}", {"tags": clean, "action": action}
        )

    async def enroll_learnworlds_user(
        user: str,
        product_id: str,
        product_type: str = "course",
        price: float = 0,
        justification: str | None = None,
        send_enrollment_email: bool = False,
    ) -> str:
        if product_type not in _PRODUCT_TYPES:
            return f"Error: product_type is one of {', '.join(_PRODUCT_TYPES)}."
        body = {
            "productId": product_id,
            "productType": product_type,
            "price": price,
            "send_enrollment_email": send_enrollment_email,
        }
        if justification:
            body["justification"] = justification
        return await _write(
            "POST", f"/users/{seg(user)}/enrollment", f"enrol user {user} in {product_type} {product_id}", body
        )

    async def unenroll_learnworlds_user(user: str, product_id: str, product_type: str = "course") -> str:
        if product_type not in _PRODUCT_TYPES:
            return f"Error: product_type is one of {', '.join(_PRODUCT_TYPES)}."
        return await _write(
            "DELETE",
            f"/users/{seg(user)}/enrollment",
            f"unenrol user {user} from {product_type} {product_id}",
            {"productId": product_id, "productType": product_type},
        )

    # --- definitions -----------------------------------------------------------

    window = {
        "since": {"type": "string", "description": "ISO date; keep rows dated on or after it (UTC)."},
        "until": {"type": "string", "description": "ISO date; keep rows dated before it (UTC)."},
    }
    user_arg = {"user": {"type": "string", "description": "The user id or email."}}
    course_arg = {"course_id": {"type": "string", "description": "The course id (its titleId)."}}
    product = {
        "product_id": {"type": "string", "description": "The course, bundle or subscription plan id."},
        "product_type": {"type": "string", "enum": _PRODUCT_TYPES},
    }

    reads: list[tuple[str, _Handler, str, dict[str, Any], list[str]]] = [
        (
            "list_learnworlds_courses",
            list_learnworlds_courses,
            "List every course of the school with its access (paid, free, draft, private, coming_soon), price, "
            "created and last modified dates, all pages read.",
            {
                "access": {
                    "type": "string",
                    "enum": ["paid", "free", "draft", "private", "coming_soon", "enrollment_closed"],
                },
                "categories": {"type": "string", "description": "Category names, separated by commas."},
                **window,
            },
            [],
        ),
        (
            "get_learnworlds_course",
            get_learnworlds_course,
            "Read one course: title, access, price, dates, author; with include_contents its sections and units.",
            {**course_arg, "include_contents": {"type": "boolean"}},
            ["course_id"],
        ),
        ("list_learnworlds_bundles", list_learnworlds_bundles, "List the bundles of the school.", {**window}, []),
        (
            "get_learnworlds_bundle",
            get_learnworlds_bundle,
            "Read one bundle and its products.",
            {"bundle_id": {"type": "string"}},
            ["bundle_id"],
        ),
        (
            "list_learnworlds_subscription_plans",
            list_learnworlds_subscription_plans,
            "List the subscription plans of the school.",
            {**window},
            [],
        ),
        (
            "list_learnworlds_users",
            list_learnworlds_users,
            "List the school's users (all pages), or find one by email; filters on tags and status.",
            {
                "email": {"type": "string", "description": "Find this user only."},
                "tags": {"type": "string", "description": "Tag names, separated by commas."},
                "status": {"type": "string", "enum": ["paying", "non_paying", "suspended", "never_logged_in"]},
                "include_suspended": {"type": "boolean"},
                **window,
            },
            [],
        ),
        (
            "get_learnworlds_user",
            get_learnworlds_user,
            "Read one user: profile, tags, sign-up and last login dates.",
            {**user_arg},
            ["user"],
        ),
        (
            "list_learnworlds_user_enrollments",
            list_learnworlds_user_enrollments,
            "List the courses a user is enrolled in, with the enrolment dates.",
            {**user_arg, **window},
            ["user"],
        ),
        (
            "list_learnworlds_course_users",
            list_learnworlds_course_users,
            "List the users enrolled in a course, with the enrolment dates.",
            {**course_arg, **window},
            ["course_id"],
        ),
        (
            "get_learnworlds_course_progress",
            get_learnworlds_course_progress,
            "Read a user's progress in one course: status, progress rate, score, time spent, units done.",
            {**user_arg, **course_arg},
            ["user", "course_id"],
        ),
        (
            "get_learnworlds_user_progress",
            get_learnworlds_user_progress,
            "Read a user's progress in every course they are enrolled in.",
            {**user_arg},
            ["user"],
        ),
        (
            "list_learnworlds_certificates",
            list_learnworlds_certificates,
            "List the certificates issued to a user or in a course, with the issue dates (give one of them).",
            {
                "user": {"type": "string", "description": "This user's certificates (id or email)."},
                **course_arg,
                **window,
            },
            [],
        ),
        (
            "list_learnworlds_payments",
            list_learnworlds_payments,
            "List the payments (sales) of the school, by product type, product or user, in a date window.",
            {
                "product_type": {"type": "string", "enum": _PRODUCT_TYPES},
                "product_id": {"type": "string"},
                "user": {"type": "string"},
                **window,
            },
            [],
        ),
        (
            "get_learnworlds_course_analytics",
            get_learnworlds_course_analytics,
            "Read a course's analytics: students, completions, average progress and score, time spent.",
            {**course_arg},
            ["course_id"],
        ),
        (
            "get_learnworlds_course_summary",
            get_learnworlds_course_summary,
            "One row per course: status, created, last update, publish date, price, enrolments, completions "
            "and the sales and revenue of the window. Answers 'what shipped and what is used' in one call.",
            {
                **window,
                "course_ids": {"type": "array", "items": {"type": "string"}, "description": "Only these courses."},
                "include_drafts": {"type": "boolean"},
            },
            [],
        ),
    ]
    writes: list[tuple[str, _Handler, str, dict[str, Any], list[str]]] = [
        (
            "create_learnworlds_user",
            create_learnworlds_user,
            "Create a user in the school.",
            {
                "email": {"type": "string"},
                "username": {"type": "string"},
                "fields": {"type": "object", "description": "Sign-up fields (first_name, last_name, company...)."},
                "send_welcome_email": {"type": "boolean"},
            },
            ["email"],
        ),
        (
            "update_learnworlds_user",
            update_learnworlds_user,
            "Update a user's email, username or sign-up fields, or suspend or reinstate them.",
            {
                **user_arg,
                "email": {"type": "string"},
                "username": {"type": "string"},
                "fields": {"type": "object"},
                "suspended": {"type": "boolean"},
            },
            ["user"],
        ),
        (
            "set_learnworlds_user_tags",
            set_learnworlds_user_tags,
            "Attach or detach tags on a user.",
            {
                **user_arg,
                "tags": {"type": "array", "items": {"type": "string"}},
                "action": {"type": "string", "enum": ["attach", "detach"]},
            },
            ["user", "tags"],
        ),
        (
            "enroll_learnworlds_user",
            enroll_learnworlds_user,
            "Enrol a user in a course, bundle or subscription; price is what is recorded as paid (0 for free).",
            {
                **user_arg,
                **product,
                "price": {"type": "number"},
                "justification": {"type": "string"},
                "send_enrollment_email": {"type": "boolean"},
            },
            ["user", "product_id"],
        ),
        (
            "unenroll_learnworlds_user",
            unenroll_learnworlds_user,
            "Remove a user's enrolment from a course, bundle or subscription.",
            {**user_arg, **product},
            ["user", "product_id"],
        ),
    ]

    tools: list[ToolDefinition] = []
    for is_write, group in ((False, reads), (True, writes)):
        for name, fn, description, props, required in group:
            executor.register(name, fn)
            tools.append(
                ToolDefinition(
                    name=name,
                    effects=Effects.CHANGES if is_write else Effects.READ,
                    description=description,
                    input_schema={
                        "type": "object",
                        "properties": props,
                        "required": required,
                        "additionalProperties": False,
                    },
                    source=SOURCE,
                    priority=1,
                    read_only=not is_write,
                    writes=is_write,
                )
            )
    return tools
