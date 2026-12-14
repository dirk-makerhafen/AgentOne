from __future__ import annotations

import glob as glob_module
import os
import time
import traceback
from typing import Optional

# Hard safety limits. Not function parameters: glob output is consumed by an
# LLM, so callers cannot ask for a larger result. Without these, a pattern
# like "**/*" over the workspace root returns every file (100k+ paths),
# which floods the result payload and burns the calling agent's whole
# step budget. Same caps as grep.py/tree.py.
MAX_MATCHES = 2000
MAX_OUTPUT_CHARS = 100_000
MAX_SECONDS = 30.0


def glob(pattern: str, path: str | None = None) -> tuple[bool, dict]:
    '''
    Fast file pattern matching tool that works with any codebase size.

    - Supports glob patterns like "**/*.js" or "src/**/*.tsx".
    - Returns matching file paths sorted by modification time.
    - Use this tool when you need to find files by name patterns.
    - If the directory is not specified, the current working
      directory is used.

    Args:
        pattern: The glob pattern to match files against
            (e.g., "**/*.py", "src/**/*.ts").
        path: The directory to search in. If not specified, the
            current working directory is used.

    Returns:
        A tuple of (success, result).
        On success, result contains:
            - status: "success"
            - matches: list of matching file paths
            - count: int
            - truncated: bool (only when a hard cap was hit)
            - truncate_reason: str (only when truncated)

        Output is hard-capped at 2000 matches, 100000 characters and 30
        seconds; a truncated result contains only the part collected so
        far (sorted by modification time) and count is that part's length.
    On error, result contains:
            - status: "error"
            - message: str
    '''
    try:
        if not pattern:
            return (False, {'status': 'error', 'message': 'Pattern not provided'})

        if path is None:
            path = os.getcwd()
        search_pattern = os.path.join(path, pattern)

        started = time.monotonic()
        matches = []
        output_chars = 0
        stop_reason = None
        for match in glob_module.iglob(search_pattern, recursive=True):
            if len(matches) >= MAX_MATCHES:
                stop_reason = 'match_limit'
                break
            if output_chars + len(match) + 1 > MAX_OUTPUT_CHARS:
                stop_reason = 'output_limit'
                break
            if len(matches) % 256 == 0 and time.monotonic() - started >= MAX_SECONDS:
                stop_reason = 'time_limit'
                break
            matches.append(match)
            output_chars += len(match) + 1

        def _mtime(p: str) -> float:
            try:
                return os.path.getmtime(p)
            except OSError:
                return 0.0

        matches.sort(key=_mtime)

        result = {
            'status': 'success',
            'count': len(matches),
            'matches': matches,
        }
        if stop_reason:
            result['truncated'] = True
            result['truncate_reason'] = stop_reason
            result['message'] = (
                f"Results truncated ({stop_reason}); narrow the pattern "
                'or path to see more.'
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

    parser = argparse.ArgumentParser(description='Fast file pattern matching.')
    parser.add_argument('pattern', type=str, help='Glob pattern (e.g., "**/*.py")')
    parser.add_argument('--path', type=str, default=None, help='Directory to search in')
    args = parser.parse_args()

    success, result = glob(pattern=args.pattern, path=args.path)
    print(json.dumps(result, indent=2))
    exit(0 if success else 1)
