"""PyInstaller entry point for AutoVision Engineer Studio."""

from studio.desktop_app import launch_studio_app

if __name__ == "__main__":
    raise SystemExit(launch_studio_app())
