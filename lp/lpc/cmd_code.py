"""`lpc code [DIR]`: the coding workspace (lpws serve) for the folder, on 127.0.0.1, opened with a one-time pair link."""
from .folder import open_folder


def run(argv):
    return open_folder("code", argv)
