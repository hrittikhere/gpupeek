import sys

if sys.version_info < (3, 10):
    sys.exit("GPUpeek needs Python 3.10 or newer.")

from .cli import main

if __name__ == "__main__":
    main()
