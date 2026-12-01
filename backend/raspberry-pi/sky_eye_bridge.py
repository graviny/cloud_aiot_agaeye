#!/usr/bin/env python3
"""Forward Sky Eye's file interface using the paired agaeye device identity (Python 3.9)."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from threading import Event, Thread
from urllib.error import URLError

from agaeye_device import Agent, ApiError, AgentLock, parse_time
from alert_camera import AlertCamera

# Sky Eye analyses about 4-5 frames per second; a shorter period would resend the same frame.
MIN_CAPTURE_INTERVAL = 0.2


def number(value, low=None, high=None):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        return None
    return value if (low is None or value >= low) and (high is None or value <= high) else None


def timestamp(value):
    value = number(value, 1577836800, 253402300799)
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None


def choice(value, allowed, default=None):
    return value if isinstance(value, str) and value in allowed else default


def obj(value):
    return value if isinstance(value, dict) else {}


def identifier(value):
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def fresh(value, now, limit):
    return number(value) is not None and -5 <= now - value <= limit


def map_status(raw, now):
    if not isinstance(raw, dict) or raw.get('schema_version') != 'sky-eye.status.v1':
        raise ValueError('Unsupported status schema')
    root_fresh = fresh(raw.get('wall_time_unix'), now, 5) and raw.get('simulation') is not True
    video = obj(raw.get('video'))
    v = obj(video.get('data'))
    video_ok = root_fresh and video.get('available') is True and fresh(v.get('wall_time_unix'), now, 3) and not v.get('error')
    posture, fall = obj(v.get('posture')), obj(v.get('fall'))
    video_ok = bool(video_ok and posture.get('valid') is True and v.get('posture_state') != 'unavailable')
    elapsed = obj(v.get('risk_elapsed_s'))
    result = {
        'observedAt': timestamp(raw['wall_time_unix']) if root_fresh else timestamp(now),
        'video': {'available': video_ok, 'observedAt': timestamp(v.get('wall_time_unix')) if video_ok else None,
                  'posture': choice(posture.get('posture'), ('supine', 'side', 'prone')),
                  'airway': choice(posture.get('airway'), ('airway_visible', 'airway_covered')),
                  'state': choice(v.get('posture_state'), ('normal', 'caution', 'risk', 'unavailable'), 'unavailable'),
                  'bodyConfidence': number(obj(posture.get('body')).get('conf'), 0, 1),
                  'faceConfidence': number(obj(posture.get('face')).get('conf'), 0, 1),
                  'geometryValid': v.get('geometry_valid') is True and fall.get('observation_valid') is True,
                  'fallState': choice(fall.get('state'), ('monitoring', 'edge_approach', 'edge_departure_warning', 'unavailable'), 'unavailable'),
                  'fps': number(v.get('processing_fps'), 0, 1000),
                  # How long each risk condition has lasted on the Pi, so the web can show progress toward the alert.
                  'riskElapsed': {'prone': number(elapsed.get('prone'), 0, 86400),
                                  'faceCovered': number(elapsed.get('face_covered'), 0, 86400)} if video_ok else None},
    }
    return result


def unavailable(now):
    return map_status({'schema_version': 'sky-eye.status.v1', 'wall_time_unix': now}, now)


def map_event(raw):
    if not isinstance(raw, dict) or raw.get('schema_version') != 'sky-eye.event.v1':
        raise ValueError('Unsupported event schema')
    p = obj(raw.get('payload'))
    if raw.get('simulation') is True or p.get('simulation') is True or p.get('synthetic_feedback') is True:
        return None
    kind = raw.get('kind')
    if p.get('risk_type') == 'cry':
        return None
    if kind not in ('risk_started', 'risk_ended', 'risk_interrupted', 'status_changed', 'posture_changed'):
        return None
    if not isinstance(raw.get('id'), str) or not re.fullmatch('[a-f0-9]{64}', raw['id']):
        raise ValueError('Invalid event identity')
    at = raw.get('wall_time_unix')
    if timestamp(at) is None:
        raise ValueError('Missing UNIX event time')
    source = str(raw.get('source', ''))
    uid = identifier(p.get('episode_uid'))
    episode = uid or str(raw.get('source_event_id') or raw['id'])
    episode_key = hashlib.sha256((source + '\0' + episode).encode()).hexdigest()
    # Video times are monotonic. Only a matching monotonic anchor permits conversion.
    anchor = number(p.get('ts', p.get('video_ts_s')))
    def converted(field):
        value = number(p.get(field))
        if value is None:
            return None
        return timestamp(at + value - anchor) if anchor is not None else None
    result = {'id': raw['id'], 'episodeKey': episode_key, 'kind': kind,
              'riskType': choice(p.get('risk_type'), ('prone', 'face_covered', 'edge_departure_warning')),
              'observedAt': timestamp(at), 'startedAt': converted('started_at'), 'endedAt': converted('ended_at'),
              'episodeUid': uid, 'endReason': choice(p.get('end_reason'), ('quiet', 'input_gap', 'segment_limit', 'service_stopped'))}
    if kind == 'posture_changed':
        # Only posture changes carry these keys, so other events keep their previous body for deduplication.
        result['previousPosture'] = choice(p.get('previous'), ('supine', 'side', 'prone'))
        result['currentPosture'] = choice(p.get('current'), ('supine', 'side', 'prone'))
    return result


class Bridge:
    def __init__(self, agent, root):
        self.agent, self.root = agent, Path(root).expanduser().resolve()
        self.camera = None
        self.output = self.root / 'output'
        self.checkpoint = agent.read('bridge-cursor.json') or {}

    def bind(self):
        self.agent.require_linked_local_state()
        reset = self.agent.read('profile-reset.json')
        if reset and reset.get('phase') != 'complete':
            raise ValueError('Profile reset is unfinished. Run start-agaeye.sh --fresh-profile to resume before sending data.')
        binding = self.agent.read('bridge-binding.json')
        device = self.agent.credential['deviceId']
        if binding and binding['deviceId'] != device and binding['root'] == str(self.root):
            raise ValueError('Child/device binding changed. Run start-agaeye.sh --fresh-profile to back up the previous records and start fresh, or use a separate fresh model deployment.')
        self.agent.write('bridge-binding.json', {'deviceId': device, 'root': str(self.root)})

    def status(self):
        now = time.time()
        try:
            path = self.output / 'status.json'
            if path.stat().st_size > 2 * 1024 * 1024:
                raise ValueError('Status exceeds size limit')
            status = map_status(json.loads(path.read_text(encoding='utf-8')), now)
        except (OSError, ValueError, TypeError, KeyError):
            status = unavailable(now)
        try:
            self.report('/device/sky-eye/status', status)
        except ApiError as error:
            if error.code != 'STALE_MODEL_STATUS':
                raise

    @staticmethod
    def anchor(file, offset):
        file.seek(max(0, offset - 128))
        return hashlib.sha256(file.read(min(128, offset))).hexdigest()

    def events(self, limit=100):
        path = self.output / 'events.jsonl'
        try:
            file = path.open('rb')
        except FileNotFoundError:
            return
        with file:
            stat = os.fstat(file.fileno())
            identity = [str(path), stat.st_dev, stat.st_ino, self.agent.credential['deviceId']]
            cursor = self.checkpoint
            offset = cursor.get('offset', 0)
            if cursor.get('identity') != identity or stat.st_size < offset or cursor.get('anchor') != self.anchor(file, offset):
                offset = 0
            for _ in range(limit):
                file.seek(offset)
                line = file.readline(262145)
                if len(line) > 262144:
                    raise ValueError('Event line exceeds 256 KiB; inspect the source file')
                if not line.endswith(b'\n'):
                    break
                next_offset = file.tell()
                try:
                    body = map_event(json.loads(line))
                    if body:
                        self.report('/device/sky-eye/events', body)
                except (ValueError, TypeError, KeyError):
                    self.reject(offset, line, 'invalid_event')
                except ApiError as error:
                    if error.status not in (409, 422):
                        raise
                    self.reject(offset, line, error.code)
                # Advance only after a confirmed receipt (or an explicit diagnostic quarantine).
                offset = next_offset
                self.checkpoint = {'identity': identity, 'offset': offset, 'anchor': self.anchor(file, offset)}
                self.agent.write('bridge-cursor.json', self.checkpoint)

    def reject(self, offset, line, reason):
        # Keep bounded metadata; never copy raw model output or embeddings into diagnostics.
        errors = self.agent.read('bridge-errors.json') or []
        self.agent.write('bridge-errors.json', (errors + [{'offset': offset, 'hash': hashlib.sha256(line).hexdigest(), 'reason': reason}])[-100:])
        print('Skipped an invalid model event; see bridge-errors.json.', flush=True)

    def run(self, once=False, preview_port=8765, camera=True, capture_interval=0):
        self.camera = AlertCamera(self.agent, preview_port) if camera else None
        if capture_interval < 0 or 0 < capture_interval < MIN_CAPTURE_INTERVAL:
            raise ValueError('Capture interval must be 0 (off) or at least %s seconds.' % MIN_CAPTURE_INTERVAL)
        if self.camera and capture_interval and not once:
            stop = Event()
            worker = Thread(target=self.upload_captures, args=(capture_interval, stop))
            try:
                self._run(capture_worker=worker)
            finally:
                stop.set()
                if worker.ident is not None:
                    worker.join()
        else:
            self._run(once, capture_interval if self.camera else 0)

    def report(self, path, body):
        receipt = self.agent.request(path, body, device=True)
        if self.camera and receipt.get('captures'):
            self.camera.fulfill(receipt['captures'])

    def upload_captures(self, interval, stop):
        last_error = None
        while not stop.is_set():
            started = time.monotonic()
            try:
                self.camera.capture_latest()
                if last_error:
                    print('Periodic capture resumed.', flush=True)
                last_error = None
            except (ApiError, OSError, ValueError) as error:
                # Sub-second intervals would otherwise repeat the same line several times a second.
                if str(error) != last_error:
                    print('Periodic capture unavailable: %s' % error, flush=True)
                last_error = str(error)
            stop.wait(max(0, interval - (time.monotonic() - started)))

    def _run(self, once=False, capture_interval=0, capture_worker=None):
        self.agent.load_key()
        authenticated, delay = False, 3
        while True:
            try:
                if not authenticated:
                    self.agent.authenticate()
                    self.bind()
                    authenticated = True
                self.status()
                if capture_worker and capture_worker.ident is None:
                    capture_worker.start()
                self.events()
                if once:
                    if capture_interval:
                        self.camera.capture_latest()
                        print('Sky Eye capture and analysis uploaded.')
                    print('Sky Eye camera status and event batch synchronized.')
                    return
                delay = 3
                time.sleep(2)
            except ApiError as error:
                if error.code == 'DEVICE_NOT_PAIRED':
                    raise
                if error.status == 401 and authenticated:
                    authenticated = False
                    continue
                if once or error.status not in (429, 500, 502, 503, 504):
                    raise
                print('Backend unavailable; retrying in %ss.' % delay, flush=True)
                time.sleep(delay); delay = min(60, delay * 2)
            except (URLError, TimeoutError, OSError):
                if once:
                    raise
                print('Network/file unavailable; retrying in %ss.' % delay, flush=True)
                time.sleep(delay); delay = min(60, delay * 2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--api-url', default=os.environ.get('AGAEYE_API_URL'))
    parser.add_argument('--state-dir', default=os.environ.get('AGAEYE_STATE_DIR', '~/.local/share/agaeye'))
    parser.add_argument('--sky-eye-dir', default=os.environ.get('SKY_EYE_DIR', '~/sky-eye'))
    parser.add_argument('--allow-http', action='store_true')
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--preview-port', type=int, default=8765)
    parser.add_argument('--capture-interval', type=float, default=0, metavar='SECONDS',
                        help='Upload the latest JPEG and analysis periodically, at least %s s (0 disables)' % MIN_CAPTURE_INTERVAL)
    parser.add_argument('--no-camera', action='store_true', help='Send observations only, without photos')
    args = parser.parse_args()
    if not args.api_url:
        parser.error('--api-url or AGAEYE_API_URL is required')
    try:
        agent = Agent(args.api_url, args.state_dir, args.allow_http)
        with AgentLock(agent.state_dir):
            Bridge(agent, args.sky_eye_dir).run(args.once, args.preview_port, not args.no_camera, args.capture_interval)
    except KeyboardInterrupt:
        print('\nStopped. Cursor and device identity are saved.')
    except (ApiError, ValueError, OSError, URLError) as error:
        print('agaeye bridge: %s' % error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
