import io
import unittest
from unittest import mock

from helpers import Base
from dial_install import workflow
from dial_install.runner import _hidden
from dial_install.screen import Screen
from test_workflow import KNATIVE_SAMPLE, ApplyTests, options, patched_tools
from dial_install import tools


class ScreenTests(Base):
    def screen(self):
        out, log, detail = io.StringIO(), [], []
        return Screen(log.append, detail.append, out=out), out, log, detail

    def test_while_the_list_is_shown_details_go_to_the_detailed_log_only(self):
        screen, out, log, detail = self.screen()
        screen.plan([("a", "First"), ("b", "Second")])
        screen.start()
        screen.step("a")
        screen("    NAME: dial-cluster-base")
        screen("  warning: something to know")
        screen.step("b")
        screen.close()
        self.assertNotIn("dial-cluster-base", out.getvalue())
        self.assertIn("    NAME: dial-cluster-base", detail)
        self.assertIn("warning: something to know", out.getvalue())
        self.assertIn("2 of 2 steps done", out.getvalue())
        screen("the summary")
        self.assertIn("the summary", out.getvalue())

    def test_a_failure_marks_the_running_line(self):
        screen, out, _log, _detail = self.screen()
        screen.plan([("a", "First")])
        screen.start()
        screen.step("a")
        screen.close(failed=True)
        self.assertIn("[FAIL] First", out.getvalue())

    def test_password_values_are_not_written_with_the_command(self):
        self.assertEqual(_hidden(["aws", "x", "--temporary-password", "Secret1!", "--region", "r"])[3], "***")

    def test_a_whole_apply_with_the_list(self):
        screen, out, _log, detail = self.screen()
        runner = ApplyTests("test_values_file_is_not_left_behind_and_not_passed_inline").full_runner()
        with patched_tools(), mock.patch.object(tools, "which", side_effect=lambda tool: f"/usr/bin/{tool}"), \
                mock.patch.object(tools, "download_text", return_value=KNATIVE_SAMPLE), mock.patch("time.sleep"), \
                mock.patch.object(workflow, "installation_state", return_value=workflow.NEW):
            code = workflow.cmd_apply(options(), runner, screen, ask=lambda _p: "y")
        text = out.getvalue()
        self.assertEqual(code, 0, text)
        last = text.rsplit("Installation: ", 1)[1]
        self.assertNotIn("[    ]", last.split("DIAL is installed")[0])
        self.assertIn("DIAL is installed", text)


if __name__ == "__main__":
    unittest.main()
