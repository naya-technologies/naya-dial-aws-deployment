import unittest

from helpers import Base
from dial_install import infra
from dial_install.cloud import Cloud
from dial_install.errors import SessionExpired, is_session_problem
from dial_install.runner import FakeRunner, Result


class SessionTests(unittest.TestCase):
    def test_expired_login_is_not_read_as_a_missing_stack(self):
        runner = FakeRunner({("aws", "cloudformation", "describe-stacks"): Result(255, "", "Error when retrieving credentials from container-role")})
        with self.assertRaises(SessionExpired):
            Cloud(runner, "us-east-1", None, "").aws_json("cloudformation", "describe-stacks", "--stack-name", "x", check=False)

    def test_markers(self):
        self.assertTrue(is_session_problem("An error occurred (ExpiredToken) when calling"))
        self.assertFalse(is_session_problem("Stack does not exist"))


class WaitTests(unittest.TestCase):
    def test_waits_for_a_stack_an_earlier_session_started(self):
        import json
        states = iter(["CREATE_IN_PROGRESS", "CREATE_IN_PROGRESS", "CREATE_COMPLETE"])
        runner = FakeRunner({("aws", "cloudformation", "describe-stacks"):
                             lambda argv: Result(0, json.dumps({"Stacks": [{"StackStatus": next(states)}]}), "")})

        class Ctx:
            cloud = Cloud(runner, "us-east-1", None, "")
        said = []
        infra.POLL_SECONDS = 0
        self.assertEqual(infra.wait_for_stack(Ctx, "dial-compute", said.append), "CREATE_COMPLETE")
        self.assertTrue(any("still being worked on" in line for line in said))
