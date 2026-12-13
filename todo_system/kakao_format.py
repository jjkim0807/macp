"""Compatibility shim — the module moved to :mod:`todo_system.notify_format`.

Importing ``todo_system.kakao_format`` returns the ``notify_format`` module
object itself (not a copy), so ``kakao_format.route is notify_format.route`` and
a monkeypatch through either name changes the one set of attributes. External
callers that still import the old name keep working; the shim-removal task
deletes this file once none are left.
"""

import sys

from . import notify_format as _notify_format

sys.modules[__name__] = _notify_format
