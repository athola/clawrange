"""Settings for every test in the repository."""

import os

# Git runs hooks with variables that point at the repository being pushed. The
# pre-push hook runs this suite, and with them set a test's `git init` in a
# temporary folder changes the real repository instead. As in
# `git rev-parse --local-env-vars`.
HOOK_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_INTERNAL_SUPER_PREFIX",
)
for _name in HOOK_VARS:
    os.environ.pop(_name, None)
