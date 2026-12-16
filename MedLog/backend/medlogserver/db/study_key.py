"""Fills the key of a new study that was inserted without one.

Imported by `medlogserver/db/__init__.py`, so the listener is registered as soon as any part
of the db layer is loaded, whatever module a caller imports first. Kept apart from
`db/study.py` because that module pulls in the API paginator and the CRUD base, which the
package init must not load.
"""

import sqlalchemy as sa
from sqlalchemy import event as sa_event, orm as sa_orm

from medlogserver.model.study import Study, study_key_base, unique_study_key


# A listener rather than a step in the StudyCRUD methods: it also covers the generic
# `create` of the CRUD base (provisioning files) and several studies added in one flush.
# It lives in db/ and not next to the model because it queries the database.
@sa_event.listens_for(Study, "before_insert")
def fill_missing_study_key(mapper, connection, target: Study) -> None:
    """Give every new study without an explicit key a unique key derived from its name.

    Not safe against two concurrent transactions creating names with the same slug: the
    second one fails on the unique index. Rare (study creation is an admin action); a
    retry gets the next number.
    """
    if target.key:
        return
    base = study_key_base(target.display_name)
    study_table = Study.__table__
    taken = set(
        connection.execute(
            sa.select(study_table.c.key).where(
                sa.or_(
                    study_table.c.key == base,
                    study_table.c.key.like(f"{base}-%"),
                )
            )
        ).scalars()
    )
    # Studies added in the same flush are not in the database yet, but have their key.
    session = sa_orm.object_session(target)
    if session is not None:
        taken |= {
            pending.key
            for pending in session.new
            if isinstance(pending, Study) and pending is not target and pending.key
        }
    target.key = unique_study_key(base, taken)
