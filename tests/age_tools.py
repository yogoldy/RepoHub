"""The pinned age programs for tests, and throwaway recovery codes. Nothing here touches a real one."""
from pathlib import Path
import subprocess
import tempfile

from tools.package_app import dependency, extract

unpacked = None


def folder():
    """Unpacked once per test run, from the same hash-checked download that the app bundles."""
    global unpacked
    if unpacked is None:
        unpacked = tempfile.TemporaryDirectory(prefix="repohub-age-")
        extract(dependency("age-arm64", Path(tempfile.gettempdir()) / "repohub-test-dependencies"), Path(unpacked.name))
    return Path(unpacked.name) / "age"


def new_code():
    """A made-up recovery code and its public key."""
    lines = subprocess.run([folder() / "age-keygen"], capture_output=True, text=True, check=True).stdout.splitlines()
    code = next(line for line in lines if line.startswith("AGE-SECRET-KEY-"))
    return code, next(line for line in lines if line.startswith("# public key: ")).removeprefix("# public key: ")


def decrypt(code, encrypted, plain):
    """What the app does with a recovery code: hand it to age through a pipe."""
    result = subprocess.run([folder() / "age", "--decrypt", "-i", "-", "-o", plain, encrypted],
                            input=code.encode(), capture_output=True)
    return result.returncode == 0
