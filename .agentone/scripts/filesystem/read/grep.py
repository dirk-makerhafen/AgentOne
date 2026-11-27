from __future__ import annotations

import fnmatch
import os
import re
import time
import traceback
from pathlib import Path
from typing import Optional

# Hard safety limits. These are deliberately module constants, not function
# parameters: results are consumed by an LLM, so callers cannot ask for more.
MAX_MATCHES = 2000
MAX_OUTPUT_CHARS = 100_000
MAX_SECONDS = 30.0


def grep(
    pattern: str,
    path: str | None = None,
    include: Optional[str] = None,
) -> tuple[bool, dict]:
    '''
    Fast content search tool that works with any codebase size.

    - Searches file contents using regular expressions.
    - Supports full regex syntax (e.g., "log.*Error",
      "function\\s+\\w+").
    - Filter files by pattern with the include parameter
      (e.g., "*.js", "*.{ts,tsx}").
    - Returns file paths and line numbers with at least one match.
    - If the directory is not specified, the current working
      directory is used.
    - Results are hard-capped at 2000 matches, 100000 output characters
      and 30 seconds. On a cap the partial result has truncated=True and
      truncate_reason; narrow the search to get the rest.

    Args:
        pattern: The regex pattern to search for in file contents.
        path: The directory to search in, or a single file to search.
        include: File pattern to include in the search
            (e.g., "*.js", "*.{ts,tsx}").

    Returns:
        A tuple of (success, result).
        On success, result contains:
            - status: "success"
            - matches: list of dicts with keys 'file', 'line_number',
              'line'
            - file_count: int (files with at least one match)
            - match_count: int (matching lines returned)
            - truncated: bool (only when a hard cap was hit)
            - truncate_reason: str (only when truncated)
        On error, result contains:
            - status: "error"
            - message: str
    '''
    try:
        if not pattern:
            return (False, {'status': 'error', 'message': 'Pattern not provided'})

        if path is None:
            path = os.getcwd()
        search_dir = Path(path)

        if not search_dir.exists():
            return (False, {'status': 'error', 'message': f'Search directory not found: {search_dir}'})

        regex = re.compile(pattern)
        started = time.monotonic()
        matches = []
        files_with_matches = set()
        output_chars = 0
        stop_reason = None

        def _reason() -> str | None:
            if len(matches) >= MAX_MATCHES:
                return 'match_limit'
            if output_chars >= MAX_OUTPUT_CHARS:
                return 'output_limit'
            if time.monotonic() - started >= MAX_SECONDS:
                return 'time_limit'
            return None

        def _search_file(filepath: str) -> str | None:
            nonlocal output_chars
            try:
                p = Path(filepath)
                try:
                    content = p.read_text(encoding='utf-8')
                except UnicodeDecodeError:
                    return None

                for line_num, line in enumerate(content.split('\n'), 1):
                    # Check time even on long stretches with no matches.
                    if line_num & 511 == 0 and time.monotonic() - started >= MAX_SECONDS:
                        return 'time_limit'
                    if not regex.search(line):
                        continue

                    reason = _reason()
                    if reason:
                        return reason

                    remaining = MAX_OUTPUT_CHARS - output_chars
                    text = line.strip()
                    clipped = len(text) > remaining
                    if clipped:
                        text = text[:max(0, remaining - 1)] + '\u2026'
                    matches.append({
                        'file': str(filepath),
                        'line_number': line_num,
                        'line': text,
                    })
                    output_chars += len(text)
                    files_with_matches.add(filepath)

                    if clipped:
                        return 'output_limit'
                    if len(matches) >= MAX_MATCHES:
                        return 'match_limit'
                return None
            except (OSError, PermissionError):
                return None

        # A file path searches just that file (os.walk on a file would
        # silently yield nothing — a bare "success, 0 matches" trap).
        if search_dir.is_file():
            if include and not fnmatch.fnmatch(search_dir.name, include):
                pass
            else:
                stop_reason = _search_file(str(search_dir))
        else:
            skip_dirs = {'.git', '__pycache__', '.DS_Store', 'node_modules',
                         '.pytest_cache', '_staticfiles', 'venv', '.venv',
                         'site-packages'}
            for root, dirs, files in os.walk(search_dir):
                dirs[:] = [d for d in dirs if d not in skip_dirs]

                for filename in files:
                    if stop_reason:
                        break
                    if time.monotonic() - started >= MAX_SECONDS:
                        stop_reason = 'time_limit'
                        break
                    if include and not fnmatch.fnmatch(filename, include):
                        continue

                    reason = _search_file(os.path.join(root, filename))
                    if reason:
                        stop_reason = reason
                        break
                if stop_reason:
                    break

        result = {
            'status': 'success',
            'file_count': len(files_with_matches),
            'match_count': len(matches),
            'matches': matches,
        }
        if stop_reason:
            result['truncated'] = True
            result['truncate_reason'] = stop_reason
            result['message'] = (
                f"Results truncated ({stop_reason}); narrow the pattern, "
                'path or include filter to see more.'
            )
        return (True, result)

    except Exception as e:
        return (False, {
            'status': 'error',
            'message': f"Error searching for pattern '{pattern}': {str(e)}\n{traceback.format_exc()}",
        })

if __name__ == '__main__':
    import argparse
    import json

    parser = argparse.ArgumentParser(description='Fast content search with regex.')
    parser.add_argument('pattern', type=str, help='Regex pattern to search for')
    parser.add_argument('--path', type=str, default=None, help='Directory to search in')
    parser.add_argument('--include', type=str, default=None, help='File pattern to include (e.g., "*.js")')
    args = parser.parse_args()

    success, result = grep(pattern=args.pattern, path=args.path, include=args.include)
    print(json.dumps(result, indent=2))
    exit(0 if success else 1)
