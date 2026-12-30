import errno
import socket
import subprocess
import sys

import pytest


def test_socket_is_blocked_before_a_destination_is_contacted():
    with pytest.raises(PermissionError) as error:
        socket.socket()
    assert error.value.errno == errno.EPERM


def test_an_isolated_child_without_python_hooks_is_also_blocked():
    result = subprocess.run(
        [sys.executable, "-IS", "-c",
         "import socket, sys\ntry: socket.socket()\nexcept PermissionError as e: sys.exit(e.errno != 1)\nsys.exit(1)"],
        timeout=5,
    )
    assert result.returncode == 0
