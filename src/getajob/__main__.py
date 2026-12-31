import os
import sys

if __name__ == "__main__":
    # Started without a console (pythonw), there is nowhere to print, and libraries that try fail.
    sys.stdout = sys.stdout or open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    sys.stderr = sys.stderr or open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115

    from getajob.cli.main import app

    app()
