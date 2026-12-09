import os
import sys
from datetime import datetime, timezone

# st2 puts the sensor's own directory on sys.path; adding it here as well
# lets the tests import this file directly.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from analysis_file_client import AnalysisFileClient  # noqa: E402

try:
    from st2reactor.sensor.base import PollingSensor
except ImportError:  # local test runs without the st2 source tree
    class PollingSensor:
        def __init__(self, sensor_service, config=None, poll_interval=5):
            self._sensor_service = sensor_service
            self.sensor_service = sensor_service
            self._config = config or {}
            self.config = self._config
            self._poll_interval = poll_interval

        def run(self):
            pass

TRIGGER = "ductus.pacbio_samplesheet_received"


class PacbioSamplesheetSensor(PollingSensor):
    """Watches pacbio_samplesheet_folders for new .csv samplesheets and
    dispatches one trigger per file.

    Deliberately does no parsing: a bad sheet should fail a visible st2
    execution (ductus.register_pacbio_experiment, which emails bioinfo), not
    a log line in the sensor container. AnalysisFileClient marks each file
    with a .processed.<name> sibling before it is dispatched, so a sheet is
    picked up once; to resubmit, drop it in under a new name.
    """

    def __init__(self, sensor_service, config=None, poll_interval=None):
        super().__init__(sensor_service=sensor_service, config=config,
                         poll_interval=poll_interval)
        self._sensor_service = sensor_service
        self._config = config or {}
        self._logger = sensor_service.get_logger(__name__)
        self._client = None

    def setup(self):
        folders = self._config.get("pacbio_samplesheet_folders") or []
        if not folders:
            self._logger.error(
                "pacbio_samplesheet_folders is not set in the pack config; "
                "no PacBio samplesheet will be picked up"
            )
        self._client = AnalysisFileClient(folders, self._logger)

    def poll(self):
        try:
            result = self._client.next_ready()
        except OSError as e:
            # Most likely the folder is missing or unmounted. Log and keep
            # polling rather than let the exception kill the sensor.
            self._logger.error("Could not scan PacBio samplesheet folders: %s", e)
            return
        if not result:
            return
        path = result["analysis_file"]
        self._logger.info("New PacBio samplesheet: %s", path)
        self._sensor_service.dispatch(
            trigger=TRIGGER,
            payload={
                "samplesheet_path": path,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    def cleanup(self):
        pass

    def add_trigger(self, trigger):
        pass

    def update_trigger(self, trigger):
        pass

    def remove_trigger(self, trigger):
        pass
