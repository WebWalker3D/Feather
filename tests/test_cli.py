import os
import tempfile
import unittest
from pathlib import Path
from feather import core


class CLITests(unittest.TestCase):
    def api(self):
        from feather import cli
        return cli

    def test_default_options(self):
        options = self.api().parse_args([])
        self.assertFalse(options.private)
        self.assertFalse(options.minimal)
        self.assertEqual(options.urls, [])
        self.assertIsNone(options.ql_config)

    def test_ql_configuration_and_uri_are_separate_arguments(self):
        options = self.api().parse_args(['--ql-config', '/tmp/ql sites.json', 'ql://demo.ql/'])
        self.assertEqual(options.ql_config, '/tmp/ql sites.json')
        self.assertEqual(options.urls, ['ql://demo.ql/'])

    def test_modes(self):
        options = self.api().parse_args(['--private', '--minimal', '--software-rendering', '--fresh', 'example.com'])
        self.assertTrue(all([options.private, options.minimal, options.software_rendering, options.fresh]))
        self.assertEqual(options.urls, ['example.com'])

    def test_xdg_paths(self):
        paths = self.api().profile_paths(None, {'XDG_DATA_HOME': '/a', 'XDG_CONFIG_HOME': '/b', 'XDG_CACHE_HOME': '/c'}, Path('/home/test'))
        self.assertEqual(paths.data, Path('/a/feather'))
        self.assertEqual(paths.settings, Path('/b/feather/settings.json'))
        self.assertEqual(paths.cache, Path('/c/feather'))

    def test_relative_xdg_ignored(self):
        paths = self.api().profile_paths(None, {'XDG_DATA_HOME': 'relative'}, Path('/home/test'))
        self.assertEqual(paths.data, Path('/home/test/.local/share/feather'))

    def test_custom_profile(self):
        paths = self.api().profile_paths('/tmp/my profile', {}, Path('/home/test'))
        self.assertEqual(paths.settings, Path('/tmp/my profile/settings.json'))
        self.assertEqual(paths.cache, Path('/tmp/my profile/cache'))

    def test_private_application_id_is_distinct(self):
        cli = self.api()
        a = cli.profile_paths('/tmp/a', {}, Path('/home/test'))
        b = cli.profile_paths('/tmp/b', {}, Path('/home/test'))
        self.assertNotEqual(cli.application_id(a, False), cli.application_id(a, True))
        self.assertNotEqual(cli.application_id(a, False), cli.application_id(b, False))
        self.assertEqual(cli.application_id(a, False), cli.application_id(a, False))

    def test_minimal_is_only_in_memory(self):
        cli = self.api()
        s = core.Settings()
        changed = cli.apply_modes(s, cli.parse_args(['--minimal']))
        self.assertEqual((changed.max_live_tabs, changed.idle_seconds), (1, 60))
        self.assertEqual(s.max_live_tabs, 3)

    def test_profile_lock_exclusive_and_released(self):
        cli = self.api()
        with tempfile.TemporaryDirectory() as d:
            a = cli.ProfileLock(Path(d))
            b = cli.ProfileLock(Path(d))
            a.acquire()
            try:
                with self.assertRaises(RuntimeError):
                    b.acquire()
            finally:
                a.close()
            b.acquire()
            b.close()
            b.close()
