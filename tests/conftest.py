"""Many tests measure `python -c ...`, a name some systems (Ubuntu) don't have."""

import os
import shutil
import sys
from pathlib import Path

if shutil.which("python") is None:
    os.environ["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
