import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class InstallerTests(unittest.TestCase):
    def api(self):
        from tools import install
        return install

    def test_install_launcher_and_desktop(self):
        api = self.api()
        with tempfile.TemporaryDirectory(prefix='feather install ') as tmp:
            home = Path(tmp)
            paths = api.install(ROOT, home, {})
            self.assertTrue((paths.app/'feather/window.py').is_file())
            self.assertTrue(os.access(paths.launcher, os.X_OK))
            proc = subprocess.run([str(paths.launcher), '--version'], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('Feather 0.1.0', proc.stdout)
            desktop = paths.desktop.read_text()
            self.assertIn('Type=Application', desktop)
            self.assertIn('x-scheme-handler/https;', desktop)
            self.assertIn('x-scheme-handler/ql;', desktop)
            self.assertIn(' %U', desktop)
            self.assertNotIn('xdg-settings', desktop)

    def test_uninstall_preserves_profile_and_downloads(self):
        api = self.api()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            paths = api.install(ROOT, home, {})
            profile = home/'.local/share/feather'
            profile.mkdir()
            (profile/'browser.sqlite3').write_text('personal data')
            downloads = home/'Downloads'
            downloads.mkdir()
            (downloads/'keep.txt').write_text('keep')
            api.uninstall(home, {})
            self.assertFalse(paths.app.exists())
            self.assertFalse(paths.launcher.exists())
            self.assertFalse(paths.desktop.exists())
            self.assertEqual((profile/'browser.sqlite3').read_text(), 'personal data')
            self.assertTrue((downloads/'keep.txt').exists())

    def test_existing_unrelated_launcher_is_not_overwritten(self):
        api = self.api()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            launcher = home/'.local/bin/feather'
            launcher.parent.mkdir(parents=True)
            launcher.write_text('unrelated')
            with self.assertRaises(RuntimeError):
                api.install(ROOT, home, {})
            self.assertEqual(launcher.read_text(), 'unrelated')

    def test_existing_unrelated_app_is_not_deleted(self):
        api = self.api()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            app = home/'.local/share/feather-app'
            app.mkdir(parents=True)
            (app/'important').write_text('keep')
            with self.assertRaises(RuntimeError):
                api.install(ROOT, home, {})
            self.assertTrue((app/'important').exists())

    def test_reinstall_keeps_one_previous_version(self):
        api = self.api()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            paths = api.install(ROOT, home, {})
            (paths.app/'version-proof').write_text('old')
            api.install(ROOT, home, {})
            self.assertEqual((paths.app.with_name('feather-app.previous')/'version-proof').read_text(), 'old')
            proc = subprocess.run([str(paths.launcher), '--version'], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0)

    def test_custom_xdg_data_home(self):
        api = self.api()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env = {'XDG_DATA_HOME': str(home/'custom data')}
            paths = api.install(ROOT, home, env)
            self.assertEqual(paths.app, home/'custom data/feather-app')
            api.uninstall(home, env)
            self.assertFalse(paths.app.exists())

    def test_desktop_argument_escaping(self):
        api = self.api()
        escaped = api.desktop_quote('/tmp/a "quoted" $name %here/feather')
        self.assertTrue(escaped.startswith('"') and escaped.endswith('"'))
        self.assertIn('%%here', escaped)
        self.assertIn('\\\\$', escaped)

    def test_refuses_symlinked_app_target(self):
        api = self.api()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            target = home/'unrelated'
            target.mkdir()
            app = home/'.local/share/feather-app'
            app.parent.mkdir(parents=True)
            app.symlink_to(target, target_is_directory=True)
            with self.assertRaises(RuntimeError):
                api.install(ROOT, home, {})
            self.assertTrue(target.exists())
