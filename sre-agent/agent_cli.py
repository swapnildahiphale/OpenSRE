#!/usr/bin/env -S python3 -I
"""Starts the Claude CLI with only the variables the session may have.

The SDK merges ``options.env`` over the server's whole environment and cannot remove
a variable, so this wrapper runs between the two. See ``session_scope.py``.

It sees every secret of the server. The image therefore keeps it root-owned outside
/app, and ``-I`` ignores PYTHONPATH and the user's site-packages.
"""

import json
import os
import shutil
import sys

# Set by the SDK for the CLI itself.
_SDK_NAMES = {
    "CLAUDE_AGENT_SDK_VERSION",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING",
    "PWD",
    "TRACEPARENT",
    "TRACESTATE",
}


def main() -> None:
    # The SDK's own "-v" check runs without a session: PATH and HOME are enough.
    names = json.loads(os.environ.get("OPENSRE_CHILD_ENV_NAMES", '["PATH", "HOME"]'))
    allowed = _SDK_NAMES.union(names)
    cli = os.environ.get("OPENSRE_CLAUDE_CLI") or shutil.which("claude")
    if not cli:
        sys.exit("Claude CLI not found")
    env = {name: value for name, value in os.environ.items() if name in allowed}
    os.execve(cli, [cli, *sys.argv[1:]], env)


if __name__ == "__main__":
    main()
