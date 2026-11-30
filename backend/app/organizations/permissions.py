"""Extensible role and permission matrix for organization authorization."""

from enum import StrEnum


class OrgRole(StrEnum):
    ADMIN = "admin"
    REVIEWER = "reviewer"
    VIEWER = "viewer"


class Permission(StrEnum):
    ORG_READ = "org:read"
    ORG_UPDATE = "org:update"
    ORG_MANAGE_MEMBERS = "org:manage_members"
    AUDIT_READ = "audit:read"
    JOBS_READ = "jobs:read"
    JOBS_REPROCESS = "jobs:reprocess"
    DOCUMENTS_READ = "documents:read"
    DOCUMENTS_WRITE = "documents:write"
    DOCUMENTS_REVIEW = "documents:review"


ROLE_PERMISSIONS: dict[OrgRole, frozenset[Permission]] = {
    OrgRole.ADMIN: frozenset(Permission),
    OrgRole.REVIEWER: frozenset(
        {
            Permission.ORG_READ,
            Permission.JOBS_READ,
            Permission.JOBS_REPROCESS,
            Permission.DOCUMENTS_READ,
            Permission.DOCUMENTS_WRITE,
            Permission.DOCUMENTS_REVIEW,
        }
    ),
    OrgRole.VIEWER: frozenset(
        {
            Permission.ORG_READ,
            Permission.JOBS_READ,
            Permission.DOCUMENTS_READ,
        }
    ),
}


def has_permission(role_str: str, permission: Permission) -> bool:
    """Return True if the given role grants the requested permission."""
    try:
        role = OrgRole(role_str)
    except ValueError:
        return False
    return permission in ROLE_PERMISSIONS[role]
