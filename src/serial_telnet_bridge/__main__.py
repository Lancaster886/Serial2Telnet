"""Module entry point for ``python -m serial_telnet_bridge``."""

from __future__ import annotations


def main() -> int:
    """Start the application when the GUI implementation is installed."""
    from .app import main as app_main

    return app_main()


if __name__ == "__main__":
    raise SystemExit(main())
