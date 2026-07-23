"""Script entry point for the Serial-to-Telnet bridge."""

from __future__ import annotations


def main() -> int:
    """Start the GUI application once the application module is available."""
    from serial_telnet_bridge.app import main as app_main

    return app_main()


if __name__ == "__main__":
    raise SystemExit(main())
