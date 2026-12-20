"""
Department authorization. Enforced in code, never only in the prompt.

A user with every department in ALL_DEPARTMENTS sees the full catalogue.
Everyone else is limited to user.departments, including tool arguments,
dashboard aggregates, and RAG hits.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from aurelia.auth import User

ALL_DEPARTMENTS = [
    "Bags",
    "Eyewear",
    "Footwear",
    "Jewellery",
    "Keychains",
    "Small leather goods",
]

_current_user: ContextVar[User | None] = ContextVar("aurelia_user", default=None)

NOT_PERMITTED = "not permitted"


def set_current_user(user: User | None):
    return _current_user.set(user)


def reset_current_user(token) -> None:
    _current_user.reset(token)


def get_current_user() -> User | None:
    return _current_user.get()


def has_all_departments(user: User | None) -> bool:
    if user is None:
        return True
    return set(ALL_DEPARTMENTS).issubset(set(user.departments or []))


def allowed_departments(user: User | None) -> list[str] | None:
    """None means unrestricted."""
    if has_all_departments(user):
        return None
    return list(user.departments or [])


def regional_head_user():
    from aurelia.auth import User
    return User(
        sub="regional.head",
        name="Regional Head",
        email="regional.head@aurelia.local",
        roles=["viewer", "admin"],
        departments=list(ALL_DEPARTMENTS),
    )


def _products():
    from aurelia import db
    return db.load()["products"]


def department_for_sku(sku: str) -> str | None:
    if not sku:
        return None
    from aurelia.tools import _resolve_sku
    code = _resolve_sku(sku) or sku
    p = _products()
    hit = p[p.sku == code]
    if hit.empty:
        return None
    return str(hit.iloc[0].department)


def departments_for_model(model: str) -> list[str]:
    if not model:
        return []
    p = _products()
    hit = p[p.model == model]
    return sorted({str(x) for x in hit.department.unique()})


def can_access_department(user: User | None, department: str | None) -> bool:
    if not department:
        return True
    allowed = allowed_departments(user)
    if allowed is None:
        return True
    return department in allowed


def check_scope(user: User | None, *, department: str | None = None,
                model: str | None = None, sku: str | None = None) -> str | None:
    """Return a reason if the scope is outside the user's departments, else None."""
    if has_all_departments(user):
        return None
    if department and not can_access_department(user, department):
        return f"department {department} is outside your access"
    if sku:
        dept = department_for_sku(sku)
        if dept and not can_access_department(user, dept):
            return f"sku {sku} is outside your access"
    if model:
        depts = departments_for_model(model)
        if depts and not any(can_access_department(user, d) for d in depts):
            return f"model {model} is outside your access"
    return None


def check_tool_args(user: User | None, tool: str, args: dict) -> str | None:
    """Pre-execution check. A non-None result means do not run the tool."""
    if has_all_departments(user):
        return None
    reason = check_scope(
        user,
        department=args.get("department"),
        model=args.get("model"),
        sku=args.get("sku"),
    )
    if reason:
        return reason
    if tool == "compare":
        level = args.get("level") or "model"
        for name in args.get("names") or []:
            if level == "department":
                r = check_scope(user, department=name)
            elif level == "sku":
                r = check_scope(user, sku=name)
            else:
                r = check_scope(user, model=name)
            if r:
                return r
    return None


def restrict_frame(products, user: User | None):
    allowed = allowed_departments(user)
    if allowed is None:
        return products
    return products[products.department.isin(allowed)]


def post_filter_result(user: User | None, result: Any) -> Any:
    """Drop rows whose department the user cannot see."""
    allowed = allowed_departments(user)
    if allowed is None or result is None:
        return result
    allowed_set = set(allowed)

    def ok_dept(value) -> bool:
        return value in allowed_set

    if isinstance(result, dict):
        out = {}
        for k, v in result.items():
            if k == "department" and v and not ok_dept(v) and v != "the business":
                return {
                    "error": NOT_PERMITTED,
                    "reason": f"department {v} is outside your access",
                }
            if k in ("flagged", "category_wide_examples", "rows", "items",
                     "passages", "documents", "external", "by_sku"):
                out[k] = post_filter_result(user, v)
            elif k == "by_issue" and isinstance(v, dict):
                out[k] = {ik: post_filter_result(user, iv) for ik, iv in v.items()}
            else:
                out[k] = post_filter_result(user, v) if isinstance(v, (dict, list)) else v
        return out
    if isinstance(result, list):
        kept = []
        for item in result:
            if isinstance(item, dict) and item.get("department"):
                if not ok_dept(item["department"]):
                    continue
            kept.append(post_filter_result(user, item) if isinstance(item, (dict, list)) else item)
        return kept
    return result


def document_acl(source_path: str, title: str = "") -> tuple[list[str], list[str]]:
    """
    allowed_roles, allowed_departments.
    Empty departments = every viewer who has the role.
    """
    blob = f"{source_path} {title}".lower()
    if "buying_committee" in blob:
        return ["admin"], []
    if "category_review" in blob:
        depts = [d for d in ALL_DEPARTMENTS if d.lower() in blob]
        return ["viewer", "admin"], depts
    return ["viewer", "admin"], []


def document_visible(user: User | None, allowed_roles: list | None,
                     allowed_departments: list | None) -> bool:
    if user is None:
        return True
    roles = list(allowed_roles or [])
    depts = list(allowed_departments or [])
    if roles and not any(user.has_role(r) for r in roles):
        return False
    if depts and not any(can_access_department(user, d) for d in depts):
        return False
    return True
