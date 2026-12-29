"""Two requests at the same moment must not spoil each other's token check.

Live on 29.12 a valid event was answered with "internal error" (sqlite3
InterfaceError), others with a false "invalid bearer token".
"""
from concurrent.futures import ThreadPoolExecutor

import pytest

from notification_center.core import NotificationCenter
from tests.test_consumer_onboarding import matrix_policy


@pytest.mark.parametrize('readonly', [False, True])
def test_simultaneous_token_checks_all_succeed(tmp_path, readonly):
    center = NotificationCenter(tmp_path / 'notice.db', {})
    tokens = [center.create_consumer(f'project-{i}', 'Project', matrix_policy())['intake_token'] for i in range(4)]

    def check(number):
        try:
            scope = center._token_scope(tokens[number % 4], readonly=readonly)
            return scope['project'] == f'project-{number % 4}'
        except Exception as error:
            return repr(error)
    try:
        with ThreadPoolExecutor(8) as pool:
            assert set(pool.map(check, range(20000))) == {True}
    finally:
        center._connection.close()
