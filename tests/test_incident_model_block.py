"""The console says where the repair model is chosen; it is not an error."""
from notification_center.admin_http import _incident_model_block
from notification_center.incident_model_policy import MODEL_IN_HERDER, incident_model_state


def test_model_chosen_in_herder_is_plain_information_without_a_form():
    block = _incident_model_block(incident_model_state(None), 'csrf')
    assert MODEL_IN_HERDER in block
    assert 'role="alert"' not in block and '<form' not in block
