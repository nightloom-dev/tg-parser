"""The self-check, one module per area. Run through test_pipeline.py at the repo root."""

import os

# The runner points the project at an in-memory database and a fake bot before
# it imports anything. Imported any other way, these modules would run against
# whatever database the shell's environment names.
if os.environ.get("DB_PATH") != ":memory:":
    raise ImportError("tests/ runs through test_pipeline.py at the repo root, not on its own")
