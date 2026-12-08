import sys


def main() -> int:
    if "--check" in sys.argv:
        from .selfcheck import run

        return run()
    from . import server

    server.start_peers()
    try:
        server.mcp.run()
    finally:
        if server.peers is not None:
            server.peers.stop()
        if server._editor is not None:
            server._editor.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
