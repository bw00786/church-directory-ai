"""States a vision input (and the source behind it) can be in.

Reported per input by ``FrameCaptureService.status()`` and rolled up into the
``vision`` row of ``/health/ready``. Only ``ready`` means usable frames.
"""

STATE_CONNECTING = "connecting"  # no frame yet, inside the startup grace
STATE_READY = "ready"  # fresh decoded frames at or above the minimum rate
STATE_DEGRADED = "degraded"  # fresh frames, below the minimum rate
STATE_RECONNECTING = "reconnecting"  # the stream was up and is being reopened
STATE_STALE = "stale"  # the newest frame is too old
STATE_AUTH_FAILED = "auth_failed"  # the camera rejected the credentials
STATE_EMPTY_RESPONSE = "empty_response"  # the camera answered with no image
STATE_FAILED = "failed"  # no frame after the grace, blocked worker, or misconfigured
STATE_DISABLED = "disabled"  # configured off
STATE_STOPPED = "stopped"  # a stream owner that is not running
