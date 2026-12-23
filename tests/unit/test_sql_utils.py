"""单元测试：infra.sql_utils.quote_sqlite_ident"""

import pytest

from infra.sql_utils import quote_sqlite_ident


def test_quote_sqlite_ident_strict_valid():
    assert quote_sqlite_ident("pet_config") == '"pet_config"'
    assert quote_sqlite_ident("_col123") == '"_col123"'


def test_quote_sqlite_ident_strict_rejects_injection_and_invalid():
    for bad in ("", "a; DROP TABLE x;--", "a b", 'a"b', "1col", "a\x00b"):
        with pytest.raises(ValueError):
            quote_sqlite_ident(bad)


def test_quote_sqlite_ident_allow_any_escapes_double_quotes():
    assert quote_sqlite_ident('my "table"', allow_any=True) == '"my ""table"""'
    assert quote_sqlite_ident("weird-name", allow_any=True) == '"weird-name"'
    for bad in ("", "bad\x00name"):
        with pytest.raises(ValueError):
            quote_sqlite_ident(bad, allow_any=True)
