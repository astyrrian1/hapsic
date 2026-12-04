from unittest.mock import Mock

import pytest
from hapsic_controller import HapsicController


@pytest.mark.parametrize("missing_service", ["light/turn_off", "button/press", "switch/turn_on"])
def test_startup_retries_safety_park_before_starting_control(missing_service):
    controller = HapsicController()
    controller.args = {}
    controller.get_state = Mock(return_value=None)
    controller.run_every = Mock()
    controller.run_in = Mock()
    controller.log = Mock()
    actions = []

    def call_service(service, **kwargs):
        actions.append(service)
        if service == missing_service:
            raise RuntimeError("domain unavailable during Home Assistant startup")

    controller.call_service = call_service
    controller.turn_off = lambda entity: controller.call_service("light/turn_off", entity_id=entity)

    controller.initialize()

    park_actions = ["light/turn_off", "button/press", "switch/turn_on"]
    assert actions == park_actions
    controller.run_every.assert_not_called()
    controller.run_in.assert_called_once()
    retry, delay = controller.run_in.call_args.args
    assert delay == 5

    # A repeated failure schedules one more retry and leaves the control loop stopped.
    controller.run_in.reset_mock()
    retry({})
    assert actions == park_actions * 2
    controller.run_every.assert_not_called()
    controller.run_in.assert_called_once()

    controller.run_in.reset_mock()
    controller.call_service = lambda service, **kwargs: actions.append(service)
    retry({})
    assert actions == park_actions * 3
    controller.run_in.assert_not_called()
    controller.run_every.assert_called_once_with(controller.master_tick, "now", 5)
