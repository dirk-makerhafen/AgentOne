import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import grep as grep_module
from grep import grep


class TestGrep(unittest.TestCase):
    """Tests for the grep tool."""

    def test_grep_in_dir(self) -> None:
        """Grep a directory for a common pattern returns matches."""
        success, result = grep('def ', path=os.path.dirname(os.path.abspath(__file__)))
        self.assertTrue(success)
        self.assertGreater(result['match_count'], 0)
        self.assertGreater(result['file_count'], 0)

    def test_grep_no_pattern(self) -> None:
        """Grep with an empty pattern returns an error."""
        success, result = grep('')
        self.assertFalse(success)
        self.assertIn('Pattern not provided', result['message'])

    def test_grep_with_include(self) -> None:
        """Grep with an include filter restricts matches to matching files."""
        success, result = grep('def ', path=os.path.dirname(os.path.abspath(__file__)), include='*.py')
        self.assertTrue(success)
        self.assertGreater(result['match_count'], 0)

    def test_grep_regex(self) -> None:
        """Grep with a regex pattern finds matching lines."""
        success, result = grep(r'def test_\w+', path=os.path.dirname(os.path.abspath(__file__)))
        self.assertTrue(success)
        self.assertGreater(result['match_count'], 0)

    def test_grep_nonexistent_dir(self) -> None:
        """Grep a non-existent directory returns an error."""
        success, result = grep('pattern', path='/nonexistent/dir/xyz')
        self.assertFalse(success)
        self.assertIn('not found', result['message'])

    def test_grep_file_path_searches_that_file(self) -> None:
        """Grep with a file path searches the file (not silent empty)."""
        target = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              'grep.py')
        success, result = grep(r'def grep\(', path=target)
        self.assertTrue(success)
        self.assertGreater(result['match_count'], 0)
        self.assertEqual(result['file_count'], 1)

    def test_grep_file_path_no_match(self) -> None:
        """Grep with a file path and no hit returns empty success."""
        target = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              'grep.py')
        success, result = grep('zzz_no_such_token_zzz', path=target)
        self.assertTrue(success)
        self.assertEqual(result['match_count'], 0)

    def test_grep_skips_dependency_dirs(self) -> None:
        """venv, .venv and site-packages are excluded from directory walks."""
        with tempfile.TemporaryDirectory() as tmp:
            kept = os.path.join(tmp, 'source.py')
            with open(kept, 'w', encoding='utf-8') as handle:
                handle.write('needle_token\n')

            for skipped in ('venv', '.venv', 'site-packages'):
                skipped_dir = os.path.join(tmp, skipped)
                os.mkdir(skipped_dir)
                with open(os.path.join(skipped_dir, 'hidden.py'), 'w',
                          encoding='utf-8') as handle:
                    handle.write('needle_token\n')

            success, result = grep('needle_token', path=tmp)
            self.assertTrue(success)
            self.assertEqual(result['file_count'], 1)
            self.assertEqual(result['matches'][0]['file'], kept)

    def test_grep_match_limit(self) -> None:
        """Hitting the hard match cap returns partial results."""
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, 'many.py')
            with open(target, 'w', encoding='utf-8') as handle:
                handle.write('needle\n' * (grep_module.MAX_MATCHES + 200))

            success, result = grep('needle', path=tmp)
            self.assertTrue(success)
            self.assertEqual(result['match_count'], grep_module.MAX_MATCHES)
            self.assertTrue(result['truncated'])
            self.assertEqual(result['truncate_reason'], 'match_limit')

    def test_grep_output_limit(self) -> None:
        """A single huge matching line is clipped to the output budget."""
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, 'huge.py')
            with open(target, 'w', encoding='utf-8') as handle:
                handle.write('x' * (grep_module.MAX_OUTPUT_CHARS * 2) + '\n')

            success, result = grep('x+', path=tmp)
            self.assertTrue(success)
            self.assertTrue(result['truncated'])
            self.assertEqual(result['truncate_reason'], 'output_limit')
            self.assertLessEqual(len(result['matches'][0]['line']),
                                 grep_module.MAX_OUTPUT_CHARS)

    def test_grep_time_limit(self) -> None:
        """The hard time cap stops a search even when matches are available."""
        class FakeTime:
            def __init__(self) -> None:
                self.calls = 0

            def monotonic(self) -> float:
                self.calls += 1
                return 0.0 if self.calls == 1 else 100.0

        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, 'source.py')
            with open(target, 'w', encoding='utf-8') as handle:
                handle.write('needle\n')

            with mock.patch.object(grep_module, 'time', FakeTime()):
                success, result = grep('needle', path=tmp)

            self.assertTrue(success)
            self.assertTrue(result['truncated'])
            self.assertEqual(result['truncate_reason'], 'time_limit')
            self.assertEqual(result['match_count'], 0)


if __name__ == '__main__':
    unittest.main()
