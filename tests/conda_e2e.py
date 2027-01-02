"""CI entry for the real conda-forge recipe build: fetches micromamba + conda-build (LP_CONDA_FETCH=1), builds
install/distros/conda/recipe from this tree's sdist and runs the recipe tests. Not picked up by discover (no test_ prefix):
    python3 -m unittest tests.conda_e2e
"""
import os

os.environ.setdefault("LP_CONDA_FETCH", "1")

from tests.test_distro_conda import *  # noqa: E402,F401,F403
