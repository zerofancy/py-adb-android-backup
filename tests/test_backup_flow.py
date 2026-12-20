"""Verify configuration precedes every backup side effect."""
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

import backup
from android_backup import apps, photos, ui


class BackupFlowTests(unittest.TestCase):
    def run_flow(self, selected, *, confirm=True, root=True, photo_plan=None,
                 app_plan=None, photo_error=None, devices=None, roots=None,
                 execution_error=False):
        events = []
        directory = Path(self.tmp.name) / 'backup'
        def prepare_photo():
            events.append('photo-choice')
            if photo_error:
                raise RuntimeError(photo_error)
            return photo_plan or {'root': '/sdcard', 'albums': []}
        def prepare_app():
            events.append('app-choice')
            return app_plan or []
        def start():
            events.append('confirm')
            return confirm
        def create(parent=None):
            events.append('mkdir')
            directory.mkdir()
            return directory
        def execute(name):
            def call(*args):
                events.append(name)
                self.assertIn('confirm', events)
                if execution_error and name == 'photo-backup':
                    raise RuntimeError('pull failed')
                return True
            return call
        with ExitStack() as stack:
            for name in ('begin_progress_section', 'progress_start', 'progress_done',
                         'show_warning', 'show_error', 'show_result'):
                stack.enter_context(mock.patch.object(ui, name))
            stack.enter_context(mock.patch.object(backup.ui, 'out_md'))
            stack.enter_context(mock.patch.object(backup.ui, 'out_text'))
            stack.enter_context(mock.patch.object(backup.adb, 'ensure_device', side_effect=devices or ['device', 'device']))
            stack.enter_context(mock.patch.object(backup.adb, 'try_adb_root'))
            stack.enter_context(mock.patch.object(backup.adb, 'has_root_access', side_effect=roots or [root, root]))
            stack.enter_context(mock.patch.object(ui, 'select_items', return_value=selected))
            stack.enter_context(mock.patch.object(ui, 'confirm_backup', side_effect=start))
            stack.enter_context(mock.patch.object(photos, 'prepare_backup', side_effect=prepare_photo))
            stack.enter_context(mock.patch.object(apps, 'prepare_backup', side_effect=prepare_app))
            stack.enter_context(mock.patch.object(apps, '_get_app_label', return_value=None))
            stack.enter_context(mock.patch.object(photos, 'backup', side_effect=execute('photo-backup')))
            stack.enter_context(mock.patch.object(apps, 'backup', side_effect=execute('app-backup')))
            stack.enter_context(mock.patch.object(backup, '_new_backup_dir', side_effect=create))
            backup._run()
        return events, directory

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.photo_plan = {'root': '/sdcard', 'albums': [{'rel_path': 'DCIM/Camera', 'remote': '/sdcard/DCIM/Camera'}]}

    def test_all_choices_before_execution(self):
        events, directory = self.run_flow(['photos', 'apps'], photo_plan=self.photo_plan, app_plan=['com.example'])
        self.assertEqual(events, ['photo-choice', 'app-choice', 'confirm', 'mkdir', 'photo-backup', 'app-backup'])
        self.assertEqual([i['id'] for i in json.loads((directory / 'manifest.json').read_text())['items']], ['photos', 'apps'])

    def test_cancel_and_all_empty_create_nothing(self):
        for selected, confirm, plan in [(['photos'], False, self.photo_plan), (['photos', 'apps'], True, None), ([], True, None)]:
            events, directory = self.run_flow(selected, confirm=confirm, photo_plan=plan)
            self.assertNotIn('mkdir', events)
            self.assertFalse(directory.exists())

    def test_failed_configuration_and_empty_apps_not_successful(self):
        events, directory = self.run_flow(['photos', 'apps'], photo_error='scan failed', app_plan=['com.example'])
        self.assertEqual(events, ['photo-choice', 'app-choice', 'confirm', 'mkdir', 'app-backup'])
        self.assertEqual([i['id'] for i in json.loads((directory / 'manifest.json').read_text())['items']], ['apps'])

    def test_nonroot_filters_apps_before_configuration(self):
        events, _ = self.run_flow(['photos', 'apps'], root=False, photo_plan=self.photo_plan)
        self.assertNotIn('app-choice', events)
        self.assertIn('photo-backup', events)

    def test_device_change_and_root_loss_prevent_output(self):
        for kwargs in ({'devices': ['device', 'other']}, {'roots': [True, False]}):
            events, directory = self.run_flow(['apps'], app_plan=['com.example'], **kwargs)
            self.assertNotIn('mkdir', events)
            self.assertFalse(directory.exists())

    def test_execution_error_continues_without_input(self):
        events, directory = self.run_flow(['photos', 'apps'], photo_plan=self.photo_plan,
                                          app_plan=['com.example'], execution_error=True)
        self.assertEqual(events, ['photo-choice', 'app-choice', 'confirm', 'mkdir', 'photo-backup', 'app-backup'])
        self.assertEqual([i['id'] for i in json.loads((directory / 'manifest.json').read_text())['items']], ['apps'])


class BackendPlanTests(unittest.TestCase):
    def test_photos_success_writes_existing_manifest_format(self):
        def pull(remote, local):
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(b'jpg')
            return True
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            stack.enter_context(mock.patch.object(ui, 'select_items', side_effect=AssertionError('unexpected input')))
            stack.enter_context(mock.patch.object(ui, 'progress_start'))
            stack.enter_context(mock.patch.object(ui, 'progress_done'))
            stack.enter_context(mock.patch.object(photos, '_remote_file_size', return_value=3))
            stack.enter_context(mock.patch.object(photos, '_list_remote_media_files', return_value=['/sdcard/DCIM/Camera/one.jpg']))
            stack.enter_context(mock.patch.object(photos, '_pull_file_with_retry', side_effect=pull))
            self.assertTrue(photos.backup(Path(tmp), {'root': '/sdcard', 'albums': [{'rel_path': 'DCIM/Camera', 'remote': '/sdcard/DCIM/Camera'}]}))
            manifest = json.loads((Path(tmp) / 'photos/manifest.json').read_text())
            self.assertEqual(manifest['source_root'], '/sdcard')
            self.assertEqual(manifest['albums'][0]['local_relpath'], 'DCIM/Camera')
            self.assertEqual(manifest['total_files'], 1)

    def test_apps_execute_only_plan_without_input(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            stack.enter_context(mock.patch.object(ui, 'select_items', side_effect=AssertionError('unexpected input')))
            stack.enter_context(mock.patch.object(apps, 'list_third_party_packages', side_effect=AssertionError('unexpected enumeration')))
            stack.enter_context(mock.patch.object(apps, '_get_app_label', return_value=None))
            stack.enter_context(mock.patch.object(ui, 'progress_start'))
            stack.enter_context(mock.patch.object(ui, 'progress_done'))
            execute = stack.enter_context(mock.patch.object(apps, 'backup_one_package', side_effect=[{'pkg': 'one'}, RuntimeError('failed')]))
            self.assertTrue(apps.backup(Path(tmp), ['one', 'two', 'one']))
            self.assertEqual([c.args[0] for c in execute.call_args_list], ['one', 'two'])
            self.assertFalse(apps.backup(Path(tmp), []))

    def test_photos_execute_plan_without_input_or_album_scan(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            stack.enter_context(mock.patch.object(ui, 'select_items', side_effect=AssertionError('unexpected input')))
            stack.enter_context(mock.patch.object(photos, '_scan_album_dirs', side_effect=AssertionError('unexpected scan')))
            stack.enter_context(mock.patch.object(ui, 'progress_start'))
            stack.enter_context(mock.patch.object(ui, 'progress_done'))
            listing = stack.enter_context(mock.patch.object(photos, '_list_remote_media_files', return_value=[]))
            with self.assertRaisesRegex(RuntimeError, '所有选中的相册'):
                photos.backup(Path(tmp), {'root': '/sdcard', 'albums': [{'rel_path': 'DCIM/Camera', 'remote': '/sdcard/DCIM/Camera'}]})
            listing.assert_called_once_with('/sdcard/DCIM/Camera')
