"""Machine providers. Each provider turns an image recipe into a running, guarded machine and can run
shell commands on it. The CLI (lp/machine/cli.py) only talks to this interface."""
import shlex

from ...util import LpError

NAMES = ("local", "ssh", "homelab", "vps", "vast", "android")


def get(name):
    if name == "local":
        from .own import LocalProvider
        return LocalProvider()
    if name == "ssh":
        from .own import SshProvider
        return SshProvider()
    if name == "vast":
        from .vast import VastProvider
        return VastProvider()
    if name == "homelab":
        from .homelab import HomelabProvider
        return HomelabProvider()
    if name == "vps":
        from .vps import VpsProvider
        return VpsProvider()
    if name == "android":
        from .android import AndroidProvider
        return AndroidProvider()
    raise LpError("unknown provider %r (%s)" % (name, ", ".join(NAMES)))


class Provider:
    name = "?"
    paid = False

    def available(self):
        return True, ""

    def up(self, rec, img, opts):
        raise NotImplementedError

    def destroy(self, rec, reason):
        raise NotImplementedError

    def status(self, rec):
        return {}

    def run(self, rec, cmd, **kw):
        """Run a bash command string on the machine (heartbeat included). Returns CompletedProcess."""
        raise NotImplementedError

    def ssh_argv(self, rec):
        raise LpError("%s machines have no interactive ssh; use lp machine exec" % self.name)

    def tunnel_argv(self, rec, remote_port, local_port):
        raise LpError("tunnels are not supported for %s machines" % self.name)

    def reap(self, recs):
        return []

    def lp_dir(self, rec):
        """where the image's lib/scripts live on the machine (bare machines: a folder in the user's home)"""
        return "/opt/lp"

    def setup_script(self, rec, img):
        return "setup.sh"

    def health_script(self, rec, img):
        return "health.sh"

    def bootstrap_image(self, rec, img, log):
        """Default: push lib + image dir + run setup.sh on the machine (used by vast; homelab/vps bake templates)."""
        from .. import core
        core.push_image(self, rec, img)
        core.run_setup(self, rec, img, log)


def q(s):
    return shlex.quote(s)
