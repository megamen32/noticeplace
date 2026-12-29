"""Threads share one connection; a read outside the store lock must still get its own row."""
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from notification_center.core import NotificationCenter


@pytest.mark.parametrize('existing', [False, True])
def test_simultaneous_reads_get_their_own_rows(existing):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'state.db'
        if existing:
            NotificationCenter(path, {})._connection.close()
        db = NotificationCenter(path, {})._connection

        def read(number):
            try:
                row = db.execute('SELECT ? AS mine, (SELECT count(*) FROM incidents) AS n', (number,)).fetchone()
                return 'own' if row is not None and row['mine'] == number else 'foreign'
            except Exception as error:
                return type(error).__name__
        with ThreadPoolExecutor(8) as pool:
            seen = set(pool.map(read, range(20000)))
        assert seen == {'own'}
