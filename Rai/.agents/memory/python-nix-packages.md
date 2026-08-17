---
name: Python dependencies in this workspace
description: The project’s immutable Python runtime needs Nix-provided packages instead of pip installs.
---

Use the matching `python313Packages.*` Nix attributes for Python dependencies in this workspace; pip and generic language-package installation target an externally managed immutable environment and fail.

**Why:** The runtime has no writable site-packages/pip target, while Nix package installation places modules on the active Python path.

**How to apply:** Prefer `installSystemDependencies` with the exact Python 3.13 package attribute, then keep the dependency listed in `requirements.txt` for project documentation.