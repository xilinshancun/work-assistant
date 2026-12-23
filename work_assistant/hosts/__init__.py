"""Select the trusted inbound host; records never select an executable."""
from .none import NoHost
from .paseo import PaseoHost, Worktrees, prepare_paseo


def prepare(settings, base):
    if settings['host'] == 'paseo':
        prepare_paseo(settings, base)


def configured(settings, store, cli=None):
    if settings['host'] == 'none':
        return NoHost()
    return PaseoHost(settings, store, cli)
