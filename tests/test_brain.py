import contextlib
import importlib.util
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import urlsplit, parse_qs

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'plugins/kollate/hooks/kollate.py'
spec = importlib.util.spec_from_file_location('kollate', SCRIPT)
k = importlib.util.module_from_spec(spec)
spec.loader.exec_module(k)


class BrainCommands(unittest.TestCase):
    def run_command(self, verb='brain', args=None, env=None, endpoint='https://workspace.example'):
        output = io.StringIO()
        with mock.patch.dict(os.environ, env or {}, clear=True), \
             mock.patch.object(k, 'credentials', return_value={'endpoint': endpoint, 'capture_token': 'DO-NOT-LEAK'}), \
             mock.patch.object(k, 'write_json_private', side_effect=AssertionError('no writes')), \
             mock.patch.object(k, 'capture_session', side_effect=AssertionError('no capture')), \
             mock.patch.object(k.subprocess, 'run', side_effect=AssertionError('no subprocess')), \
             contextlib.redirect_stdout(output):
            code = k.cmd_brain(verb, args or ['--source', 'codex'])
        return code, output.getvalue()

    def test_both_actions_match_web_handoff_contract(self):
        for verb, action in [('brain', 'add'), ('no-brain', 'exclude')]:
            for source in ['codex', 'claude_code']:
                code, text = self.run_command(verb, ['--source', source, '--session', 'session-1234'])
                self.assertEqual(code, 0)
                url = urlsplit(text[text.index('https://'):].split()[0])
                self.assertEqual(url.path, '/brain-action')
                self.assertEqual(url.query, '')
                self.assertEqual(parse_qs(url.fragment), {'source': [source], 'session': ['session-1234'], 'action': [action]})
                self.assertNotIn('DO-NOT-LEAK', text)
                self.assertIn('Nothing changes until', text)

    def test_nested_host_uses_its_own_identity(self):
        env = {'CODEX_THREAD_ID': 'codex-session', 'CLAUDE_CODE_SESSION_ID': 'claude-session'}
        for source, session in [('codex', 'codex-session'), ('claude_code', 'claude-session')]:
            code, text = self.run_command(args=['--source', source], env=env)
            self.assertEqual(code, 0)
            self.assertIn('session=' + session, text)
        for source, env in [('codex', {'CLAUDE_CODE_SESSION_ID': 'parent-session'}),
                            ('claude_code', {'CODEX_THREAD_ID': 'parent-session'})]:
            code, text = self.run_command(args=['--source', source], env=env)
            self.assertEqual(code, 1)
            self.assertNotIn('/brain-action', text)

    def test_empty_claude_argument_uses_host_session_but_malformed_argument_fails(self):
        env = {'CLAUDE_CODE_SESSION_ID': 'claude-session', 'CODEX_THREAD_ID': 'outer-thread'}
        for verb in ['brain', 'no-brain']:
            code, text = self.run_command(verb, ['--source', 'claude_code', '--session', ''], env)
            self.assertEqual(code, 0)
            self.assertIn('source=claude_code&session=claude-session', text)
            code, text = self.run_command(verb, ['--source', 'claude_code', '--session', 'bad'], env)
            self.assertEqual(code, 1)
            self.assertNotIn('/brain-action', text)

    def test_invalid_or_missing_identity_fails_without_a_link(self):
        for session in ['', 'short', '${CLAUDE_SESSION_ID}', 'x' * 161, 'session-123&action=exclude', 'session-123\n']:
            code, text = self.run_command(args=['--source', 'claude_code', '--session', session])
            self.assertEqual(code, 1)
            self.assertNotIn('/brain-action', text)

    def test_invalid_endpoint_is_not_linked(self):
        for endpoint in ['javascript:alert(1)', 'https://user:secret@example.com', 'https://example.com?secret=token']:
            code, text = self.run_command(env={'CODEX_THREAD_ID': 'session-123'}, endpoint=endpoint)
            self.assertEqual(code, 1)
            self.assertNotIn(endpoint, text)

    def test_cli_runs_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, str(SCRIPT), 'brain', '--source', 'codex'],
                                env={**os.environ, 'HOME': directory, 'USERPROFILE': directory,
                                     'CLAUDE_PLUGIN_DATA': directory, 'CODEX_THREAD_ID': 'session-123',
                                     'CODEX_SANDBOX_NETWORK_DISABLED': '1',
                                     'CLAUDE_PLUGIN_OPTION_ENDPOINT': 'https://workspace.example'},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('/brain-action#source=codex&session=session-123&action=add', result.stdout)


if __name__ == '__main__':
    unittest.main()
