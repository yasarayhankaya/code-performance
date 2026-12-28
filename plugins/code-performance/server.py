"""Start the Code Performance server from the version pinned in uv.lock."""

from code_performance.server import main

if __name__ == "__main__":
    raise SystemExit(main())
