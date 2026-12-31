"""What a login may be, asked of the database itself."""

from __future__ import annotations

from typing import Final

# In ``group``, without the right to pass it on, and nothing more: no attribute (the guards
# of the database take a CREATEROLE login for the owner), no other role, also none it does
# not inherit but could switch to (MEMBER counts those), and nothing that it owns or that
# was given to the login itself, except to connect. The login is ``session_user``: a setting
# can have it start as another role.
IS_ONLY_IN: Final = (
    "SELECT pg_has_role(r.oid, %(group)s::name, 'USAGE')"
    " AND NOT pg_has_role(r.oid, %(group)s::name, 'MEMBER WITH ADMIN OPTION')"
    " AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication"
    "   OR r.rolbypassrls)"
    " AND NOT EXISTS (SELECT 1 FROM pg_roles o WHERE o.rolname NOT IN (%(group)s::name, r.rolname)"
    "   AND pg_has_role(r.oid, o.oid, 'MEMBER'))"
    " AND NOT EXISTS (SELECT 1 FROM pg_shdepend d WHERE d.refclassid = 'pg_authid'::regclass"
    "   AND d.refobjid = r.oid AND (d.classid, d.deptype) <> ('pg_database'::regclass, 'a'))"
    " AND NOT EXISTS (SELECT 1 FROM pg_database b, aclexplode(b.datacl) a"
    "   WHERE a.grantee = r.oid AND a.privilege_type <> 'CONNECT')"
    " AND NOT has_database_privilege(r.oid, current_database(), 'CREATE')"
    " AS allowed FROM pg_roles r WHERE r.rolname = session_user"
)
