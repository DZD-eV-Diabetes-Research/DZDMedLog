# Registers the before_insert listener that fills a missing study key. Done here and not in
# db/study.py so that it does not depend on which db module a caller imports first: a plain
# session insert of a Study would otherwise fail on the NOT NULL key column whenever nothing
# had imported db/study.py yet.
from medlogserver.db import study_key  # noqa: F401
