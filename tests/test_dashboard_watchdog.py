import os
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'nas', 'dashboard_watchdog.sh')


@unittest.skipUnless(shutil.which('sh') and shutil.which('curl'), 'needs sh and curl')
class DashboardWatchdog(unittest.TestCase):
    def run_once(self, tmp, url='http://127.0.0.1:1/x'):
        env = dict(os.environ, EPG_WD_STATE=os.path.join(tmp, 'state'), EPG_WD_LOG=os.path.join(tmp, 'log'),
                   EPG_WD_URL=url, EPG_WD_COOLDOWN='900', EPG_WD_START='echo STARTED')
        subprocess.run(['sh', SCRIPT], env=env, check=True, capture_output=True)

    def log(self, tmp):
        path = os.path.join(tmp, 'log')
        if not os.path.exists(path):
            return ''
        with open(path) as handle:
            return handle.read()

    def test_one_miss_is_ignored_two_start_and_cooldown_holds(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.run_once(tmp)
            self.assertNotIn('STARTED', self.log(tmp))
            self.run_once(tmp)
            self.assertEqual(self.log(tmp).count('STARTED'), 1)
            self.run_once(tmp)          # inside the 15 minute cooldown: no second start
            self.assertEqual(self.log(tmp).count('STARTED'), 1)


if __name__ == '__main__':
    unittest.main()
