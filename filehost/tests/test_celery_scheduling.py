from unittest import mock

from django.test import SimpleTestCase

from LFS.celery import setup_periodic_tasks
from filehost import tasks


class PeriodicTaskSetupTests(SimpleTestCase):
    def test_tasks_are_scheduled_and_not_run_when_scheduling(self):
        sender = mock.Mock()
        with mock.patch.object(tasks, "expire_files") as expire, \
             mock.patch.object(tasks, "cleanup_orphaned_files_async") as cleanup:
            setup_periodic_tasks(sender)

        scheduled = [call.args[1] for call in sender.add_periodic_task.call_args_list]
        self.assertEqual(scheduled, [expire.s.return_value, cleanup.s.return_value])
        expire.assert_not_called()
        cleanup.assert_not_called()