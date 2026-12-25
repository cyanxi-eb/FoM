"""Trusted unittest entry for frozen builds: real Python interpreter, tests in a disposable copy."""
import importlib.util, os, sys, unittest
from pathlib import Path

def main():
    cwd=Path(os.getcwd());sys.path.insert(0,str(cwd))
    # In frozen builds sys.executable is fom.exe; existing tests expect Python's -m/-c interface.
    # unittest accepts module paths; tests run against the copied source, not the frozen base.
    os.chdir(cwd)
    # During frozen verification, process-spawning tests must use a real Python
    # interpreter rather than fom.exe, which is not Python-compatible for -m/-c.
    python = os.environ.get('FOM_FORGE_TEST_PYTHON')
    if python and Path(python).is_file(): sys.executable = python
    result=unittest.main(module=None,argv=['unittest',*sys.argv[2:]],exit=False)
    return 0 if result.result.wasSuccessful() else 1

if __name__=='__main__':sys.exit(main())
