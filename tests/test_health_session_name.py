"""The name of a repair session tells a person which incident it is about."""
import unittest

from notification_center.agent_job_helper import _health_session_name


class HealthSessionNameTests(unittest.TestCase):
    def test_human_title_preserves_incident_and_bounded_secondary_identity(self):
        profile = {'name': 'health_diagnosis_100'}
        event = {'incident': {'id': 'one', 'title': 'Нагрузка\nна сервере 100 token=secret-value'}}
        title = _health_session_name(profile, 'health-diagnosis', event)
        self.assertTrue(title.startswith('Диагностика: Нагрузка на сервере 100'))
        self.assertNotIn('secret-value', title)
        self.assertNotEqual(title, _health_session_name(profile, 'health-diagnosis', {'incident': {**event['incident'], 'id': 'two'}}))
        self.assertLessEqual(len(_health_session_name(profile, 'health-orchestrator', {'incident': {'title': 'я' * 500}})), 128)
        self.assertEqual(profile['name'], _health_session_name(profile, 'other-job', event))
