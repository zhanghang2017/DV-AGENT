"""The backend and its descendants die together, including after a hard crash."""
import os

_job = None


def contain_process_tree():
    global _job
    if os.name != "nt":
        return
    import win32api
    import win32job
    _job = win32job.CreateJobObject(None, "")
    limits = win32job.QueryInformationJobObject(_job, win32job.JobObjectExtendedLimitInformation)
    limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(_job, win32job.JobObjectExtendedLimitInformation, limits)
    win32job.AssignProcessToJobObject(_job, win32api.GetCurrentProcess())
