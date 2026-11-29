"""Stdout banner patcher - runs before main.py"""
import io, sys, runpy, re

class _P(io.TextIOWrapper):
    # Exact byte replacements (same length padding for clean display)
    _R = [
        # Letter-spaced banner title: 'A R I Y A N' -> 'T Z R    '
        (b'A R I Y A N  S Q U A D  E N G I N E',
         b'T Z R      S Q U A D  E N G I N E'),
        # 'ARIYAN WOULD' box (also letter-spaced)
        (b'A R I Y A N  W O U L D',
         b'T Z R      W O U L D '),
        # Non-spaced fallbacks
        (b'ARIYAN SQUAD ENGINE', b'TZR   SQUAD ENGINE'),
        (b'ARIYAN WOULD',        b'TZR   WOULD       '),
        (b'ARIYAN Would',        b'TZR   Would       '),
        (b'Ariyan Squad Engine', b'TZR   Squad Engine'),
        # Developer line -> TZR X CRIMSON
        (b'Developed by ARIYAN', b'TZR X CRIMSON     '),
        (b'developed by ARIYAN', b'TZR X CRIMSON     '),
        (b'Developer: ARIYAN',   b'Developer: TZR X CRIMSON'),
        (b'Developer  ARIYAN',   b'Developer  TZR X CRIMSON'),
        # Catch-all for remaining ARIYAN (after specific ones above)
        (b'A R I Y A N',         b'T Z R     '),
        (b'ARIYAN',              b'TZR   '),
        (b'Ariyan',              b'TZR   '),
        (b'ariyan',              b'tzr   '),
    ]

    def __init__(self, raw):
        enc = getattr(sys.__stdout__, 'encoding', None) or 'utf-8'
        super().__init__(raw, encoding=enc, errors='replace', line_buffering=True)

    def write(self, s):
        b = s.encode(self.encoding, errors='replace')
        for old, new in self._R:
            b = b.replace(old, new)
        return super().write(b.decode(self.encoding, errors='replace'))

sys.stdout = _P(sys.stdout.buffer)
try:
    runpy.run_module('main', run_name='__main__', alter_sys=True)
finally:
    if isinstance(sys.stdout, _P):
        try:
            sys.stdout = sys.stdout.buffer.raw
        except AttributeError:
            sys.stdout = sys.__stdout__
