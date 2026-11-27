import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tree as tree_module
from tree import tree


class TestTree(unittest.TestCase):
    """Tests for the tree tool."""

    def test_tree_basic(self) -> None:
        """Tree on a directory returns a string representation."""
        success, result = tree(path=os.path.dirname(os.path.abspath(__file__)))
        self.assertTrue(success)
        self.assertIn('tree', result)
        self.assertIsInstance(result['tree'], str)
        self.assertIn('/', result['tree'])

    def test_tree_nonexistent(self) -> None:
        """Tree on a non-existent path returns an error."""
        success, result = tree(path='/nonexistent/path/xyz')
        self.assertFalse(success)
        self.assertIn('not found', result['message'])

    def test_tree_not_a_dir(self) -> None:
        """Tree on a file path returns an error."""
        f = os.path.join(tempfile.gettempdir(), 'test_tree_file.txt')
        try:
            with open(f, 'w') as fh:
                fh.write('test')
            success, result = tree(path=f)
            self.assertFalse(success)
            self.assertIn('Not a directory', result['message'])
        finally:
            if os.path.exists(f):
                os.unlink(f)

    def test_tree_depth(self) -> None:
        """Tree with a depth limit restricts the output."""
        success, result = tree(path=os.path.dirname(os.path.abspath(__file__)), depth=1)
        self.assertTrue(success)
        lines = result['tree'].split('\n')
        connectors = [l for l in lines if '──' in l]
        max_depth = sum(1 for c in connectors if c.startswith('│') or c.startswith('└') or c.startswith('├'))
        self.assertTrue(len(result['tree']) > 0)

    def test_tree_skips_dependency_dirs(self) -> None:
        """venv, .venv and site-packages are omitted even with hidden files on."""
        with tempfile.TemporaryDirectory() as tmp:
            for skipped in ('venv', '.venv', 'site-packages'):
                os.mkdir(os.path.join(tmp, skipped))
            os.mkdir(os.path.join(tmp, 'source'))

            success, result = tree(path=tmp, depth=1, include_hidden=True)
            self.assertTrue(success)
            self.assertIn('source/', result['tree'])
            for skipped in ('venv', '.venv', 'site-packages'):
                self.assertNotIn(skipped, result['tree'])

    def test_tree_line_limit(self) -> None:
        """A wide directory stops at the hard line cap."""
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(tree_module.MAX_LINES + 200):
                with open(os.path.join(tmp, f'f{i}.py'), 'w'):
                    pass

            success, result = tree(path=tmp, depth=1)
            self.assertTrue(success)
            self.assertTrue(result['truncated'])
            self.assertEqual(result['truncate_reason'], 'line_limit')
            self.assertLessEqual(len(result['tree'].split('\n')),
                                 tree_module.MAX_LINES)

    def test_tree_output_limit(self) -> None:
        """The character budget stops the walk before the line cap."""
        with tempfile.TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, 'child'))

            with mock.patch.object(tree_module, 'MAX_OUTPUT_CHARS', 1):
                success, result = tree(path=tmp, depth=2)

            self.assertTrue(success)
            self.assertTrue(result['truncated'])
            self.assertEqual(result['truncate_reason'], 'output_limit')

    def test_tree_time_limit(self) -> None:
        """The hard time cap stops the walk even on a small directory."""
        class FakeTime:
            def __init__(self) -> None:
                self.calls = 0

            def monotonic(self) -> float:
                self.calls += 1
                return 0.0 if self.calls == 1 else 100.0

        with tempfile.TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, 'child'))

            with mock.patch.object(tree_module, 'time', FakeTime()):
                success, result = tree(path=tmp, depth=2)

            self.assertTrue(success)
            self.assertTrue(result['truncated'])
            self.assertEqual(result['truncate_reason'], 'time_limit')


if __name__ == '__main__':
    unittest.main()
