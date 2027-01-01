"""A small argparse for lpc's own commands: usage errors as out.Fail("usage") (exit 2), global flags stripped first."""
import argparse

from . import out


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise out.Fail("usage", out.clean_usage(message), hint="%s --help" % self.prog)


def parse(p, argv):
    return p.parse_args(out.strip_globals(list(argv)))
