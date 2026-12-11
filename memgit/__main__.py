"""python -m memgit runs the CLI, for hosts that start memgit through an interpreter."""
from .cli import cli

if __name__ == "__main__":
    cli(prog_name="memgit")
