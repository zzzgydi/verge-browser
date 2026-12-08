"""One command, one connection. Never launch or retry a browser operation."""

import json
import socket
import sys


MAX_RESPONSE_BYTES = 24 * 1024 * 1024


def main():
    command = json.load(sys.stdin)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(60)
        client.connect("/run/sandbox/camoufox.sock")
        client.sendall((json.dumps(command) + "\n").encode())
        raw = client.makefile("rb").readline(MAX_RESPONSE_BYTES + 1)
    if not raw:
        response = {"success": False, "error": "empty response from camoufox worker"}
    elif len(raw) > MAX_RESPONSE_BYTES or not raw.endswith(b"\n"):
        response = {"success": False, "error": "response exceeds camoufox control limit"}
    else:
        response = json.loads(raw)
    print(json.dumps(response))
    return 0 if response.get("success") else 1


if __name__ == "__main__":
    sys.exit(main())
