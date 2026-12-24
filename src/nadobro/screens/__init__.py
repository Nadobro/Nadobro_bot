"""What the user reads: every approved screen as a pure function of plain data.

A leaf package: it imports only ``i18n`` and ``utils``, never a venue, a database or
``handlers``. Callers gather the figures and send the result; a screen never fetches.
The approved design is pinned word for word in ``tests/screens/approved.py``.
"""
