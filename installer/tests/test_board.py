import io
import unittest

from helpers import Base
from dial_install.board import Board, CopyBoard


class BoardTests(Base):
    def test_on_a_terminal_the_table_is_redrawn_in_place(self):
        out, logged = io.StringIO(), []

        def say(_message):
            raise AssertionError("the screen is the table")
        say.log_only = logged.append
        with Board(["network", "compute"], say, live=True, out=out) as board:
            board.set("network", "running", "creating")
            board.set("network", "done", "done")
        text = out.getvalue()
        self.assertIn("\x1b[3F\x1b[J", text)                      # back over the three lines of the previous table
        self.assertIn("1 of 2 done", text)
        self.assertEqual(len(logged), 2)

    def test_without_a_terminal_each_change_is_one_line(self):
        said = []
        with Board(["network"], said.append, live=False) as board:
            board.set("network", "done", "done")
        self.assertEqual(said, ["  [done] network    done"])

    def test_the_image_copy_stays_a_few_lines(self):
        out = io.StringIO()
        with CopyBoard(43, lambda _m: None, live=True, out=out) as board:
            board.event("repo/naya-dial-core:1", "copying", "x")
            self.assertEqual(len(board.lines()), 3)
            self.assertIn("naya-dial-core:1", board.lines()[2])
            board.event("repo/naya-dial-core:1", "copied", "x")
            board.event("repo/other:1", "present", "x")
        self.assertIn("2 of 43", board.lines()[0])
        self.assertEqual(len(board.lines()), 2)


if __name__ == "__main__":
    unittest.main()
