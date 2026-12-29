"""
Entry point. Starts the Flask UI then opens the control panel in the default browser.

Flags:
  --noui      Skip opening the browser tab
  --install   Install the Chrome browser (one-time setup) then exit
"""

import sys
import os
import threading
import webbrowser
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import get_env_var

PORT = int(get_env_var("UI_PORT", "8080"))


def _install_chrome():
    """Install the patchright-managed Chrome. Called via --install flag."""
    print("Installing Chrome browser via patchright...")
    try:
        from patchright._impl._driver import compute_driver_executable, get_driver_env
        import subprocess
        executable = compute_driver_executable()
        env = {**os.environ, **get_driver_env()}
        result = subprocess.run(
            [str(executable), "install", "chrome"],
            env=env,
        )
        if result.returncode == 0:
            print("\nChrome installed successfully. You can now run the bot.")
        else:
            print("\nInstallation failed. Check output above.")
            sys.exit(1)
    except Exception as e:
        print(f"\nInstallation error: {e}")
        sys.exit(1)


def _open_browser():
    import time
    time.sleep(1.5)
    webbrowser.open(f"http://localhost:{PORT}")


def _run():
    if "--install" in sys.argv:
        _install_chrome()
        sys.exit(0)

    no_ui = "--noui" in sys.argv
    if not no_ui:
        threading.Thread(target=_open_browser, daemon=True).start()
    # Point every module at the chosen game domain before anything (live view,
    # player lookups) fetches a game page; bot start sets it again.
    try:
        import config as _cfg, urls as _urls
        _urls.set_domain(_urls.domain_from_config(_cfg.load()))
    except Exception:
        pass
    from ui.app import run
    run()


if __name__ == "__main__":
    try:
        _run()
    except SystemExit:
        raise
    except Exception:
        import traceback
        crash_log = os.path.join(os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__)), "crash.log")
        traceback.print_exc()
        with open(crash_log, "a", encoding="utf-8") as f:
            f.write(traceback.format_exc() + "\n")
        if getattr(sys, "frozen", False):
            print(f"\nA crash log was written to: {crash_log}")
            input("Press Enter to exit...")
        sys.exit(1)
