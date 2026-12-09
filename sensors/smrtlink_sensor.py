import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from lib.smrt_client import SMRTClient
from lib.pacbio_samplesheet import (
    EXPERIMENT_KEY_PREFIX,
    STATUS_DISPATCHED,
    STATUS_FAILED,
    STATUS_PENDING,
    dump_record,
)

# Subclasses PollingSensor: StackStorm's sensor plugin loader requires
# run/add_trigger/update_trigger/remove_trigger, which plain `object` doesn't
# provide. Falls back to a minimal stand-in when st2reactor isn't installed
# (e.g. local pytest runs, which stub st2common but not st2reactor).
try:
    from st2reactor.sensor.base import PollingSensor
except ImportError:
    class PollingSensor:
        def __init__(self, sensor_service, config=None, poll_interval=5):
            self._sensor_service = sensor_service
            self.sensor_service = sensor_service
            self._config = config or {}
            self.config = self._config
            self._poll_interval = poll_interval

        def run(self):
            pass

POLL_INTERVAL = 600      # seconds
RUN_MAX_AGE_DAYS = 30    # ignore runs older than this on startup
STATE_KEY = "smrtlink.run_state"
# Where a state value that cannot be decoded is copied before the sensor
# refuses to run. Separate key so the original is recoverable by hand.
QUARANTINE_KEY = "smrtlink.run_state.corrupt"

# Registered experiments (samplesheet Experiment == SMRT Link run name).
EXPERIMENT_TRIGGER = "ductus.pacbio_experiment_run_complete"
WARNING_TRIGGER = "ductus.pacbio_experiment_warning"
COLLECTION_COMPLETE = "Complete"
COLLECTION_FAILED = "Failed"
COLLECTION_IN_PROGRESS = ("Ready", "Running")
KNOWN_COLLECTION_STATUSES = (COLLECTION_COMPLETE, COLLECTION_FAILED) + COLLECTION_IN_PROGRESS
DEFAULT_STALE_DAYS = 7   # warn once if a registered run is still not transferred


class SMRTLinkSensor(PollingSensor):

    def __init__(self, sensor_service, config=None, poll_interval=None):
        super().__init__(
            sensor_service=sensor_service,
            config=config,
            poll_interval=poll_interval or POLL_INTERVAL,
        )
        self._sensor_service = sensor_service
        self._logger = sensor_service.get_logger(__name__)
        self._config = config or {}
        self._client = None

    # ── StackStorm lifecycle ───────────────────────────────────

    def setup(self):
        # get_value() defaults local=True (namespaced key); local=False reads
        # the bare global key that `st2 key set smrtlink.username ...` writes.
        ssl_verify = self._config.get("ssl_verify", True)
        if not ssl_verify:
            # urllib3's InsecureRequestWarning is suppressed in smrt_client, so
            # without this there is no signal anywhere that the credentials
            # get_token() posts are travelling unverified.
            self._logger.warning(
                "ssl_verify is disabled: SMRT Link credentials will be sent over a "
                "connection whose certificate is not validated. Prefer setting "
                "REQUESTS_CA_BUNDLE to trust an internal CA."
            )
        self._client = SMRTClient(
            base_url=self._config.get("base_url"),
            username=self._sensor_service.get_value("smrtlink.username", local=False, decrypt=True),
            password=self._sensor_service.get_value("smrtlink.password", local=False, decrypt=True),
            ssl_verify=ssl_verify,
        )

    def poll(self):
        state = self._load_state()
        if state is None:
            # Corrupt dedup state. Dispatching now would re-fire every run in
            # the window; see _load_state.
            return

        runs = self._get_runs()
        if runs is None:
            return

        # Independent of the run-level `triggered` flag and of the age cutoff
        # below: a samplesheet can arrive after its run was triggered here,
        # or after the run has aged out of the window.
        self._match_experiments(runs)

        cutoff = datetime.now(timezone.utc) - timedelta(days=RUN_MAX_AGE_DAYS)

        for run in runs:
            uid = run.get("uniqueId")
            created_str = run.get("createdAt", "")

            # skip runs older than cutoff (avoids replaying history on first boot)
            try:
                created = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
                if created < cutoff:
                    continue
            except ValueError:
                pass

            # new run — add to state store
            if uid not in state:
                state[uid] = {
                    "name": run.get("name"),
                    "triggered": False,
                    "first_seen": datetime.now(timezone.utc).isoformat(),
                }
                self._logger.info(f"New run detected: {run.get('name')} ({uid})")

            # already triggered — nothing to do
            if state[uid]["triggered"]:
                continue

            # fetched once here and passed down -- the completeness check and
            # the trigger payload need the same collections.
            collections = self._get_collections(uid)
            if collections is None:
                continue  # couldn't ask; retry next poll

            if not collections or not all(c.get("status") == "Complete" for c in collections):
                continue

            self._logger.info(f"Run complete, firing trigger: {state[uid]['name']}")
            if self._dispatch_trigger(run, collections):
                state[uid]["triggered"] = True

        self._save_state(state)

    def cleanup(self):
        pass

    def add_trigger(self, trigger):
        pass

    def update_trigger(self, trigger):
        pass

    def remove_trigger(self, trigger):
        pass

    # ── SMRT Link API ──────────────────────────────────────────

    def _get_runs(self):
        try:
            return self._client.get("/smrt-link/runs")
        except Exception as e:
            self._logger.error(f"Failed to fetch runs: {e}")
            return None

    def _get_collections(self, run_uuid):
        """Collections for a run, or None if SMRT Link couldn't be asked.

        None is distinct from an empty list: empty means the run genuinely
        has no collections yet, None means the question went unanswered and
        the caller should retry rather than draw a conclusion.
        """
        try:
            return self._client.get(f"/smrt-link/runs/{run_uuid}/collections")
        except Exception as e:
            self._logger.error(f"Failed to fetch collections for {run_uuid}: {e}")
            return None

    # The three helpers below deliberately let client errors propagate. Each
    # one's "safe" default would be indistinguishable from a real answer --
    # no barcodes, no multiJobId, not yet split -- so swallowing the error
    # would register a run with missing sample identity, or misroute its
    # demux, and mark it triggered so it never retries. _dispatch_trigger
    # catches these and aborts instead.

    def _get_run_details(self, run_uuid):
        return self._client.get(f"/smrt-link/runs/{run_uuid}")

    def _dataset_already_split(self, ccs_id):
        """True if a collection's ConsensusReadSet already has child datasets,
        i.e. it has already been demultiplexed."""
        dataset = self._client.get(f"/smrt-link/datasets/ccsreads/{ccs_id}")
        return dataset.get("numChildren", 0) > 0

    def _get_barcoded_samples(self, run_uuid, collection_uuid):
        """Per-barcode sample identity for a collection, plus the LIMS
        experiment_id stashed in each barcode's sampleData (Sample-Setup
        convention -- see docs/pacbio_processing_api_contract.md).

        Legitimately empty for a collection with no declared barcodes: that
        includes LongPlex pools (seqWell barcodes are invisible to SMRT Link)
        and possibly plain single-sample wells too -- whether Sample Setup
        creates a barcode record for a non-multiplexed well is unconfirmed,
        so an empty result is logged to make that observable against real
        runs rather than silently assumed.
        """
        barcodes = self._client.get(
            f"/smrt-link/runs/{run_uuid}/collections/{collection_uuid}/barcodes"
        )

        samples = []
        for entry in barcodes or []:
            sample_data = entry.get("sampleData") or {}
            samples.append({
                **entry,
                "experiment_id": sample_data.get("experiment_id"),
            })

        if not samples:
            self._logger.info(
                "Collection %s declared no barcodes -- no per-sample identity or "
                "experiment_id available for it",
                collection_uuid,
            )
        return samples

    def _collection_needs_demux(self, collection):
        """Detects SMRT-Link-visible (native PacBio barcode) multiplexing that
        hasn't already been split into per-sample datasets.

        Does NOT detect LongPlex pools: seqWell barcodes are internal to the
        library and invisible to SMRT Link, so a LongPlex well typically
        reports numBarcodes 0 or 1 despite containing many pooled samples.
        LongPlex detection needs a separate, out-of-band signal (naming
        convention, a populated `sampleData` field, or an external sample
        sheet) that isn't wired up yet — see
        docs/pacbio_processing_api_contract.md.
        """
        if collection.get("numBarcodes", 0) <= 1:
            return False
        ccs_id = collection.get("ccsId")
        if ccs_id and self._dataset_already_split(ccs_id):
            return False
        return True

    # ── Trigger ────────────────────────────────────────────────

    def _dispatch_trigger(self, run, collections):
        # Everything in here needs a complete picture from SMRT Link. If any
        # part of it can't be fetched, abort without dispatching and without
        # marking the run triggered -- the next poll retries. Returning a
        # half-populated payload would register the run with missing sample
        # identity, or route its demux off a default that looks like a real
        # answer, and it would never be revisited.
        try:
            for collection in collections:
                collection["barcoded_samples"] = self._get_barcoded_samples(
                    run["uniqueId"], collection.get("uniqueId")
                )

            multi_job_id = self._get_run_details(run["uniqueId"]).get("multiJobId")

            if multi_job_id:
                # SMRT Link already has an analysis multi-job configured to fire
                # automatically once collections import -- our own demux step
                # would be redundant (or worse, race with it).
                self._logger.info(
                    "Run %s has multiJobId=%s; SMRT Link will handle analysis/demux automatically",
                    run["name"],
                    multi_job_id,
                )
                needs_demux = False
            else:
                needs_demux = any(self._collection_needs_demux(c) for c in collections)
        except Exception as e:
            self._logger.error(
                "Incomplete SMRT Link data for run %s (%s) -- not dispatching, will retry next poll",
                run.get("name"),
                e,
            )
            return False

        if not needs_demux:
            self._logger.warning(
                "Run %s routed as no-demux-needed based on numBarcodes/multiJobId/numChildren -- "
                "this cannot detect LongPlex pools (seqWell barcodes are invisible to SMRT Link), "
                "so a LongPlex run lands here until the out-of-band LongPlex marker is wired up.",
                run["name"],
            )

        # native_demux, not longplex: what was actually detected is declared
        # PacBio barcodes still awaiting a split, which lima handles. LongPlex
        # pooling is a different thing that SMRT Link cannot see at all, so no
        # trigger claims to represent it until the LIMS-side marker
        # (Analysis.demux_status) is wired up -- naming this one _longplex
        # mislabelled runs in both directions.
        trigger_name = (
            "ductus.pacbio_run_complete_native_demux"
            if needs_demux
            else "ductus.pacbio_run_complete"
        )
        payload = {
            "run_uuid": run.get("uniqueId"),
            "run_name": run.get("name"),
            "collection_paths": [c.get("collectionPathUri") for c in collections],
            "collections": collections,
        }
        self._sensor_service.dispatch(
            trigger=trigger_name,
            payload=payload,
        )
        self._logger.info(
            "Dispatched %s for run %s (needs_demux=%s)",
            trigger_name,
            run["name"],
            needs_demux,
        )
        return True

    # ── Registered experiments ─────────────────────────────────
    #
    # ductus.register_pacbio_experiment writes one datastore key per
    # samplesheet Experiment. Each poll, every pending one is looked up by
    # SMRT Link run name. When all of that run's collections have finished
    # (Complete or Failed), the Complete ones are handed to the transfer via
    # EXPERIMENT_TRIGGER, and the record is marked so it never fires again.
    # Anything that needs a human goes out as WARNING_TRIGGER (-> email).

    def _pending_experiments(self):
        try:
            items = self._sensor_service.list_values(
                local=False, prefix=EXPERIMENT_KEY_PREFIX
            )
        except Exception as e:
            self._logger.error("Could not list registered PacBio experiments: %s", e)
            return []
        pending = []
        for item in items or []:
            try:
                record = json.loads(item.value)
            except (TypeError, ValueError):
                self._logger.error(
                    "Could not decode registered experiment %s; ignoring it "
                    "until it is repaired or deleted", item.name
                )
                continue
            if record.get("status") == STATUS_PENDING:
                pending.append((item.name, record))
        return pending

    def _match_experiments(self, runs):
        pending = self._pending_experiments()
        if not pending:
            return
        runs_by_name = {}
        for run in runs:
            runs_by_name.setdefault(run.get("name"), []).append(run)
        for key, record in pending:
            try:
                self._match_experiment(
                    key, record, runs_by_name.get(record.get("experiment"), [])
                )
            except Exception as e:
                # One bad record must not stop the others; retried next poll.
                self._logger.error(
                    "Could not process registered experiment %s: %s", key, e
                )

    def _match_experiment(self, key, record, matches):
        experiment = record["experiment"]

        if len(matches) > 1:
            self._warn_once(
                key, record, "ambiguous_warned", "ERROR",
                "%d SMRT Link runs are named %s (%s). Not transferring any of "
                "them: the samplesheet cannot say which one it means. Rename "
                "the extra run(s) in SMRT Link."
                % (len(matches), experiment,
                   ", ".join(r.get("uniqueId", "?") for r in matches)),
            )
            return
        if not matches:
            self._check_stale(
                key, record,
                "no SMRT Link run named %s has been found -- check that the "
                "Experiment in the samplesheet matches the run name exactly" % experiment,
            )
            return

        run = matches[0]
        collections = self._get_collections(run.get("uniqueId"))
        if collections is None:
            return  # SMRT Link did not answer; retry next poll
        if not collections:
            self._check_stale(key, record, "run %s has no collections yet" % experiment)
            return

        statuses = [c.get("status") for c in collections]
        unknown = sorted({str(s) for s in statuses if s not in KNOWN_COLLECTION_STATUSES})
        if unknown:
            self._logger.warning(
                "Run %s has collections in unrecognised status %s; treating "
                "the run as not finished", experiment, ", ".join(unknown)
            )
        if unknown or any(s in COLLECTION_IN_PROGRESS for s in statuses):
            self._check_stale(
                key, record,
                "run %s is not finished (collection statuses: %s)"
                % (experiment, ", ".join(str(s) for s in statuses)),
            )
            return

        complete = [c for c in collections if c.get("status") == COLLECTION_COMPLETE]
        failed = [c for c in collections if c.get("status") == COLLECTION_FAILED]
        failed_desc = ", ".join(
            "%s (%s)" % (c.get("well"), c.get("context")) for c in failed
        )
        now = datetime.now(timezone.utc).isoformat()

        if not complete:
            self._notify(
                experiment, "ERROR",
                "Every collection of SMRT Link run %s Failed (%s). Nothing was "
                "transferred." % (experiment, failed_desc),
            )
            record.update(status=STATUS_FAILED, run_uuid=run.get("uniqueId"),
                          finished_at=now)
            self._save_record(key, record)
            return

        missing_path = [c.get("well") for c in complete if not c.get("collectionPathUri")]
        if missing_path:
            self._logger.error(
                "Run %s: Complete collection(s) %s have no collectionPathUri; "
                "not dispatching, will retry next poll",
                experiment, ", ".join(str(w) for w in missing_path),
            )
            return

        collection_paths = [c["collectionPathUri"] for c in complete]
        samplesheet_path = record.get("samplesheet_path")
        payload = {
            "experiment": experiment,
            "run_uuid": run.get("uniqueId"),
            "run_name": run.get("name"),
            "collection_paths": collection_paths,
            # What the transfer copies: the BAMs, plus the samplesheet so it
            # lands next to them for the pipeline step that follows.
            "source_paths": collection_paths + ([samplesheet_path] if samplesheet_path else []),
            "samplesheet_path": samplesheet_path,
            "failed_wells": [c.get("well") for c in failed],
        }
        self._sensor_service.dispatch(trigger=EXPERIMENT_TRIGGER, payload=payload)
        self._logger.info(
            "Dispatched %s for experiment %s (%d complete, %d failed collections)",
            EXPERIMENT_TRIGGER, experiment, len(complete), len(failed),
        )
        if failed:
            self._notify(
                experiment, "WARNING",
                "SMRT Link run %s finished with %d Failed collection(s): %s. "
                "Transferring the %d Complete one(s) only."
                % (experiment, len(failed), failed_desc, len(complete)),
            )
        record.update(
            status=STATUS_DISPATCHED,
            run_uuid=run.get("uniqueId"),
            dispatched_at=now,
            transferred_wells=[c.get("well") for c in complete],
            failed_wells=[c.get("well") for c in failed],
        )
        self._save_record(key, record)

    def _check_stale(self, key, record, situation):
        """Warn once when a registered experiment has waited longer than
        pacbio_experiment_stale_days. It stays pending afterwards: a late run
        is still transferred, the email is only so nobody waits on it blind.
        """
        if record.get("stale_warned"):
            return
        try:
            registered = datetime.fromisoformat(record["registered_at"])
        except (KeyError, TypeError, ValueError):
            return
        days = self._config.get("pacbio_experiment_stale_days") or DEFAULT_STALE_DAYS
        age = datetime.now(timezone.utc) - registered
        if age < timedelta(days=days):
            return
        self._warn_once(
            key, record, "stale_warned", "WARNING",
            "Experiment %s was registered %d days ago (from %s) and has not "
            "been transferred: %s. It stays registered and will be "
            "transferred if the run finishes."
            % (record["experiment"], age.days, record.get("samplesheet_path"), situation),
        )

    def _warn_once(self, key, record, flag, severity, message):
        if record.get(flag):
            return
        self._notify(record["experiment"], severity, message)
        record[flag] = True
        self._save_record(key, record)

    def _notify(self, experiment, severity, message):
        log = self._logger.error if severity == "ERROR" else self._logger.warning
        log("Experiment %s: %s", experiment, message)
        self._sensor_service.dispatch(
            trigger=WARNING_TRIGGER,
            payload={"experiment": experiment, "severity": severity, "message": message},
        )

    def _save_record(self, key, record):
        self._sensor_service.set_value(key, dump_record(record), local=False)

    # ── State store ────────────────────────────────────────────

    def _load_state(self):
        """The dedup state, or None if it could not be decoded.

        None is deliberately not {}: an empty dict is a valid state meaning
        "no run has ever been triggered", which on a populated SMRT Link
        re-dispatches every run inside the RUN_MAX_AGE_DAYS window at once.
        This used to reset to {} on a decode error and do exactly that.

        Note the caller must stop rather than continue with a default -- and
        that the corrupt value is left in place on purpose. Clearing it would
        let the very next poll read an empty state and replay the window,
        which is the failure this is here to prevent. The error repeating
        every poll is the alert; repairing STATE_KEY by hand resumes it.

        One way this happens without anyone corrupting anything: get_value()
        defaults to decrypt=False, so a value written with `st2 key set
        --encrypt` comes back as ciphertext. The credentials next to it in
        this namespace are documented as encrypted, so it is an easy habit to
        extend to this key by mistake.
        """
        raw = self._sensor_service.get_value(STATE_KEY)
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            self._quarantine_corrupt_state(raw)
            return None

    def _quarantine_corrupt_state(self, raw):
        # Keep the first corrupt value seen: a later poll must not overwrite
        # the evidence with something derived from it.
        if not self._sensor_service.get_value(QUARANTINE_KEY):
            self._sensor_service.set_value(QUARANTINE_KEY, raw)

        self._logger.error(
            "Could not decode %s as JSON. Copied it to %s and dispatched "
            "nothing this poll: proceeding on empty state would re-fire every "
            "run created in the last %s days. Repair %s by hand to resume "
            "(check whether it was written with --encrypt).",
            STATE_KEY,
            QUARANTINE_KEY,
            RUN_MAX_AGE_DAYS,
            STATE_KEY,
        )

    def _save_state(self, state):
        self._sensor_service.set_value(STATE_KEY, json.dumps(state))
