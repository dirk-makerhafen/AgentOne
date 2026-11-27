import os

from celery import Celery
from celery.signals import task_postrun, task_prerun, worker_process_init

# Set the default Django settings module for the 'celery' program.
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

app = Celery('agentTasks')
app.config_from_object('django.conf:settings', namespace='CELERY')

# Load task modules from all registered Django apps.
app.autodiscover_tasks()


@worker_process_init.connect
def _close_db_connections_on_fork(**_kwargs):
    """Drop inherited DB state after Celery prefork worker startup.

    A forked worker inherits the parent's DB file descriptors; reusing them
    across processes corrupts the connection. Closing here forces Django to
    open fresh connections in the worker.
    """
    from django.db import connections

    connections.close_all()


@task_prerun.connect
def _close_stale_db_connections(**_kwargs):
    """Close stale DB connections before each task runs.

    Long-lived Celery workers can hold MySQL connections past the server's
    wait_timeout, causing intermittent "OperationalError: (2006, 'Server has
    gone away')" on the first query of a task. close_old_connections() drops
    unusable/obsolete connections while respecting CONN_MAX_AGE.
    """
    from django.db import close_old_connections

    close_old_connections()


@task_postrun.connect
def _close_db_connections_after_task(**_kwargs):
    """Release DB connections after each task.

    Prevents workers from holding connections idle across tasks, reducing the
    chance MySQL closes them server-side before the next task_prerun cleanup.
    """
    from django.db import close_old_connections

    close_old_connections()


@app.task(bind=True, ignore_result=True)
def debug_task(self):
    print(f'Request: {self.request!r}')
