"""Keep runtime modules ordered and free of parser-blocking downloads."""

from html.parser import HTMLParser

from tests.contract.snapshot_tools import read_shell_template


class ShellScripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == 'script' and attrs.get('src'):
            self.scripts.append(attrs)


def test_shell_runtime_scripts_are_deferred_in_dependency_order():
    parser = ShellScripts()
    parser.feed(read_shell_template())
    blocking = [attrs['src'].split('?')[0] for attrs in parser.scripts if 'defer' not in attrs]
    assert blocking == ['/static/js/browser-session.js', '/static/js/shell/shell-early-boot.js']
    assert all('async' not in attrs for attrs in parser.scripts)
    deferred = [attrs['src'].split('?')[0] for attrs in parser.scripts if 'defer' in attrs]
    assert deferred[0] == '/static/js/shell/shell-config.js'
    registry = '/static/js/embedded-ui/resource-registry.js'
    assert registry in deferred
    assert deferred.index(registry) < deferred.index('/static/js/shell/shell-client-identity.js')
    assert deferred.index(registry) < deferred.index('/static/js/shell/shell-page-switching.js')
    registry_attrs = next(attrs for attrs in parser.scripts if attrs['src'].split('?')[0] == registry)
    assert 'data-shell-runtime' not in registry_attrs
    assert deferred.index('/static/js/shell/shell-main.js') < deferred.index('/static/js/navigation.js')
    assert deferred.index('/static/js/state.js') < deferred.index('/static/js/api.js')
    assert deferred.index('/static/js/api.js') < deferred.index('/static/js/navigation.js')
    for dependency in ('aoa-playback.js', 'aoa-debug.js', 'aoa-recorder.js'):
        assert deferred.index(f'/static/js/shell/{dependency}') < deferred.index('/static/js/shell/shell-aoa.js')

    assert deferred.index('/static/js/gms-scan-controller.js') < deferred.index('/static/js/shell/utility-tools.js')
