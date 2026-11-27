from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional

# Hard safety limits. Not function parameters: tree output is consumed by an
# LLM, so callers cannot ask for a larger tree.
MAX_LINES = 2000
MAX_OUTPUT_CHARS = 100_000
MAX_SECONDS = 30.0


def tree(
    path: str,
    depth: int = 3,
    include_hidden: bool = False,
) -> tuple[bool, dict]:
    '''
    Display a visual directory tree structure.

    Shows files and directories in a tree format, useful for
    understanding project structure. Much better UX than a flat
    directory listing.

    Args:
        path: The directory to display. Defaults to the working
            directory.
        depth: Maximum depth to traverse. Default: 3.
        include_hidden: Include hidden files/dirs (starting with ".").
            Default: false.

    Returns:
        A tuple of (success, result).
        On success, result contains:
            - status: "success"
            - tree: visual tree output (str)
            - path: str
            - truncated: bool (only when a hard cap was hit)
            - truncate_reason: str (only when truncated)
        Output is hard-capped at 2000 lines, 100000 characters and 30
        seconds; a truncated result contains only the part built so far.

    On error, result contains:
            - status: "error"
            - message: str
    '''

    try:
        target_path = Path(path)
        if not target_path.exists():
            return (False, {'status': 'error', 'message': f'Path not found: {path}'})
        if not target_path.is_dir():
            return (False, {'status': 'error', 'message': f'Not a directory: {path}'})

        skip_dirs = {'.git', '__pycache__', '.DS_Store', 'node_modules',
                     '.pytest_cache', '_staticfiles', 'venv', '.venv',
                     'site-packages'}

        started = time.monotonic()
        lines = []
        total_chars = 0
        stop_reason = None

        def _append(line: str) -> bool:
            nonlocal total_chars, stop_reason
            if len(lines) >= MAX_LINES:
                stop_reason = 'line_limit'
                return False
            if total_chars >= MAX_OUTPUT_CHARS:
                stop_reason = 'output_limit'
                return False
            if time.monotonic() - started >= MAX_SECONDS:
                stop_reason = 'time_limit'
                return False
            lines.append(line)
            total_chars += len(line) + 1
            return True

        def _walk(dir_path: str, prefix: str, current_depth: int) -> bool:
            '''Recursively walk a directory and build tree lines.

            Args:
                dir_path: Path to the directory to walk.
                prefix: String prefix for tree indentation.
                current_depth: Current recursion depth.

            Returns:
                False if a hard limit stopped the walk.
            '''
            nonlocal stop_reason
            if current_depth > depth or stop_reason:
                return False
            try:
                entries = sorted(os.scandir(dir_path), key=lambda e: e.name)
            except PermissionError:
                return True

            dirs = []
            files = []
            for entry in entries:
                if time.monotonic() - started >= MAX_SECONDS:
                    stop_reason = 'time_limit'
                    return False
                if not include_hidden and entry.name.startswith('.'):
                    continue
                if entry.is_dir():
                    if entry.name not in skip_dirs:
                        dirs.append(entry)
                else:
                    files.append(entry)

            all_items = dirs + files
            for i, entry in enumerate(all_items):
                if stop_reason:
                    return False
                is_last = (i == len(all_items) - 1)
                connector = "\u2514\u2500\u2500 " if is_last else "\u251c\u2500\u2500 "
                if entry.is_dir():
                    if not _append(f"{prefix}{connector}{entry.name}/"):
                        return False
                    extension = "    " if is_last else "\u2502   "
                    if not _walk(entry.path, prefix + extension, current_depth + 1):
                        return False
                else:
                    try:
                        size = entry.stat().st_size
                        size_str = _human_size(size)
                        line = f"{prefix}{connector}{entry.name} ({size_str})"
                    except OSError:
                        line = f"{prefix}{connector}{entry.name}"
                    if not _append(line):
                        return False
            return True

        def _human_size(n: float) -> str:
            '''Convert a byte count to a human-readable string.

            Args:
                n: Number of bytes.

            Returns:
                Human-readable size string (e.g., "1KB", "2MB").
            '''
            for unit in ['B', 'KB', 'MB', 'GB']:
                if n < 1024:
                    return f"{n:.0f}{unit}" if n > 0 else f"0{unit}"
                n /= 1024
            return f"{n:.0f}TB"

        _append(target_path.name + "/")
        _walk(target_path.as_posix(), "", 1)

        result = {
            'status': 'success',
            'path': str(target_path),
            'tree': '\n'.join(lines),
        }
        if stop_reason:
            result['truncated'] = True
            result['truncate_reason'] = stop_reason
            result['message'] = (
                f"Tree truncated ({stop_reason}); use a smaller depth or "
                'a narrower path to see more.'
            )
        return (True, result)

    except Exception as e:
        import traceback
        return (False, {'status': 'error', 'message': f'Error generating tree: {str(e)}\n{traceback.format_exc()}'})

if __name__ == '__main__':
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(description='Display directory tree.')
    parser.add_argument('path', type=str, nargs='?', default=None, help='Directory to display')
    parser.add_argument('--depth', type=int, default=3, help='Max depth to traverse')
    parser.add_argument('--hidden', action='store_true', default=False, help='Include hidden files')
    args = parser.parse_args()

    success, result = tree(path=args.path, depth=args.depth, include_hidden=args.hidden)
    if success:
        print(result.get('tree', ''))
        if result.get('truncated'):
            print(f"[{result.get('message')}]", file=sys.stderr)
    else:
        print(json.dumps(result, indent=2))
    exit(0 if success else 1)
