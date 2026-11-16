"""Text folded for comparison: the board's search and the search optimiser
match "Genève" with "geneve" and "Straße" with "strasse"."""

import unicodedata

_PRE = str.maketrans({'ß': 'ss', 'ẞ': 'ss', 'ø': 'o', 'æ': 'ae', 'œ': 'oe', 'ł': 'l', 'đ': 'd',
                      'ı': 'i', '’': "'", '‘': "'", '–': '-', '—': '-', '\xa0': ' '})


def fold(text):
    """Lower case, without accents: "Genève" -> "geneve", "Straße" -> "strasse"."""
    s = (text or '').casefold().translate(_PRE)
    if s.isascii():
        return s
    return unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode()
