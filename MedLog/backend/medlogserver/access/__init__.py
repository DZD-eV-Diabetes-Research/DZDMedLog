"""Capability based access control.

The backend knows a fixed list of capabilities (`capabilities.py`). Fixed built-in roles bundle
them (`roles.py`). A role reaches a user only through a grant `(user, role, scope, study, source)`.
`resolver.py` turns the grants of a user into the effective capabilities per study and on
instance level, `guards.py` checks them per route. The capability idea goes back to the proposal
by Andreas in https://github.com/DZD-eV-Diabetes-Research/DZDMedLog/issues/108.
"""
