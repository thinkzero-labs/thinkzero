"""Old path of the post-commit hook. Installed `.git/hooks/post-commit` files run this module, so it stays real."""
from ..hooks.git_commit import *  # noqa: F401,F403
from ..hooks.git_commit import main

if __name__ == "__main__":
    raise SystemExit(main())
