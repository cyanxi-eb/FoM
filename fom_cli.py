import sys
from desktop.forge_cli import main

if __name__ == "__main__":
    if sys.argv[1:] == ["--vision-worker"]:
        from fom.vision import main
    sys.exit(main())
