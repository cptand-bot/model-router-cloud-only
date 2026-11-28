"""Get the approved pilot narration in the cloud before invoking the renderer."""
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

import pilot

API = 'https://api.qw1voicegencore.pro/api/v1/client'
API_HOST = 'api.qw1voicegencore.pro'
MEDIA_HOST = '6a9805a4a87386e6e80a58a2428b550e.r2.cloudflarestorage.com'
JOB_NAME = 'first-minute-voice-job.json'
SUBTITLE_NAME = 'first-minute-voice-original.srt'
LIMIT = 64 * 1024**2


class VoiceHTTP(pilot.Stop):
    def __init__(self, status, location=None):
        self.status = status
        self.location = location
        super().__init__(f'VoiceGen returned HTTP {status}.')


def send(url, key=None, payload=None):
    address = urllib.parse.urlsplit(url)
    if address.scheme != 'https' or address.netloc != (API_HOST if key else MEDIA_HOST):
        raise pilot.Stop('Unexpected VoiceGen destination; request halted.')
    headers = {'Accept': 'application/json'} if key else {}
    data = None
    if key:
        headers['Authorization'] = 'Bearer ' + key
    if payload is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.build_opener(pilot.NoRedirect()).open(request, timeout=35) as response:
            result = response.read(LIMIT + 1)
            if len(result) > LIMIT:
                raise pilot.Stop('VoiceGen media exceeds the review size limit.')
            return result
    except urllib.error.HTTPError as exc:
        raise VoiceHTTP(exc.code, exc.headers.get('Location')) from None
    except OSError:
        raise pilot.Stop('VoiceGen connection failed.') from None


def api_json(path, key, payload=None):
    result = json.loads(send(API + path, key, payload))
    if not isinstance(result, dict) or result.get('success') is False:
        raise pilot.Stop('Unexpected VoiceGen API response.')
    return result


def download(path, key):
    url = urllib.parse.urljoin(API + '/', path)
    if urllib.parse.urlsplit(url).netloc == MEDIA_HOST:
        return send(url)
    try:
        return send(url, key)
    except VoiceHTTP as exc:
        if exc.status not in (302, 303, 307, 308) or not exc.location:
            raise
        return send(exc.location)


def search_file(token, folder, name):
    result = pilot.get_json(pilot.url_with(pilot.DRIVE,
        q=f"'{folder}' in parents and trashed=false and name='{name}'", fields='files(id)', pageSize=2), token=token)
    found = result.get('files', [])
    if len(found) > 1:
        raise pilot.Stop('Duplicate job or media names in the film folder.')
    return pilot.ident(found[0]['id']) if found else None


def read_folder_file(token, folder, file_id):
    src, _ = pilot.owned_file(token, folder, file_id)
    return pilot.get(pilot.url_with(src, alt='media'), token=token, limit=LIMIT)[0]


def save(token, folder, work, name, data, kind):
    path = work / name
    path.write_bytes(data)
    pilot.deliver(token, folder, path, name, kind)
    saved = search_file(token, folder, name)
    if not saved:
        raise pilot.Stop('Drive did not return a saved narration or checkpoint.')
    return saved


def write_job(token, folder, work, job):
    save(token, folder, work, JOB_NAME, json.dumps(job, ensure_ascii=False).encode('utf-8'), 'application/json')


def await_result(key, task_id):
    deadline = time.monotonic() + 240
    delay = 2
    while time.monotonic() < deadline:
        try:
            task = api_json('/tasks/' + pilot.ident(task_id), key)['task']
            state = task['status']
            if state == 'done':
                return task
            if state in {'error','failed','cancelled','canceled','deleted'}:
                raise pilot.Stop('VoiceGen ended the recorded request without usable media.')
        except VoiceHTTP as error:
            if error.status != 429 and error.status < 500:
                raise
        time.sleep(delay)
        delay = min(delay * 2, 20)
    raise pilot.Stop('VoiceGen is still processing. Re-run to resume the recorded request.')


def extract(result, task, key):
    archive = io.BytesIO(result)
    subtitle = None
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as bundle:
            tracks = [item for item in bundle.infolist() if Path(item.filename).suffix.lower() in ('.mp3','.wav')]
            captions = [item for item in bundle.infolist() if Path(item.filename).suffix.lower() == '.srt']
            if len(tracks) != 1 or len(captions) > 1 or any(item.file_size > LIMIT for item in tracks + captions):
                raise pilot.Stop('VoiceGen did not return one combined voice and a usable subtitle file.')
            audio = bundle.read(tracks[0])
            ext = Path(tracks[0].filename).suffix.lower()
            if captions:
                subtitle = bundle.read(captions[0])
    else:
        audio = result
        ext = '.wav' if audio.startswith(b'RIFF') and audio[8:12] == b'WAVE' else '.mp3'
        if ext == '.mp3' and not (audio.startswith(b'ID3') or (len(audio) > 2 and audio[0] == 255 and audio[1] & 224 == 224)):
            raise pilot.Stop('VoiceGen did not return WAV, MP3, or a supported archive.')
    if subtitle is None and task.get('timestamps_url'):
        subtitle = download(task['timestamps_url'], key)
    if not audio or not subtitle:
        raise pilot.Stop('VoiceGen did not return original timed subtitles.')
    pilot.load_srt(subtitle.decode('utf-8-sig'))
    return audio, ext, subtitle


def produce(config, token, folder, manifest, work, key):
    review = manifest['review_scope']
    narration = review['narration'].strip()
    template_id = pilot.ident(manifest['voicegen']['template_id'])
    if review.get('target_duration_seconds') != 60 or len(review.get('shots', [])) != 24 or not 1 <= len(narration) <= 1400:
        raise pilot.Stop('Only the approved first-minute narration can be sent to VoiceGen.')
    stamp = hashlib.sha256((folder+'\n'+template_id+'\n'+narration).encode('utf-8')).hexdigest()
    existing = search_file(token, folder, JOB_NAME)
    if existing:
        job = json.loads(read_folder_file(token, folder, existing).decode('utf-8'))
        if job.get('fingerprint') != stamp:
            raise pilot.Stop('The approved voice text differs from the existing job checkpoint.')
        if job.get('state') == 'complete':
            return pilot.ident(job['audio_id']), pilot.ident(job['srt_id'])
        if not job.get('task_id'):
            raise pilot.Stop('Previous submission has no confirmed ID. Inspect VoiceGen history before any repeat.')
    else:
        access = pilot.get_json(pilot.url_with(pilot.DRIVE+'/'+folder, fields='capabilities(canAddChildren)'),token=token)
        if not access.get('capabilities',{}).get('canAddChildren'):
            raise pilot.Stop('The film folder is not writable from the runner.')
        pilot.owned_file(token,folder,review['visual_source_document'])
        allocation = api_json('/balance', key)
        if allocation.get('active') is not True or (allocation.get('unlimited') is not True and (
                type(allocation.get('available')) is not int or allocation['available'] < len(narration))):
            raise pilot.Stop('VoiceGen allocation is insufficient for the approved first minute.')
        chosen = api_json('/templates/' + template_id, key)
        if not chosen.get('updated_at'):
            raise pilot.Stop('The approved VoiceGen template could not be confirmed.')
        expected_voice = manifest['voicegen'].get('voice_id')
        if chosen.get('voice_id') and expected_voice and chosen['voice_id'] != expected_voice:
            raise pilot.Stop('The selected template points to a different voice.')
        job = {'fingerprint':stamp, 'state':'submission_uncertain', 'client_task_id':stamp[:32]}
        write_job(token,folder,work,job)
        data = {'template_id':template_id, 'text':narration, 'client_task_id':job['client_task_id'],
                'include_timestamps':True, 'timestamps_granularity':'sentence', 'auto_start':True,
                'thread_count':1, 'result_format':'single', 'split_into_chunk_files':False,
                'split_into_paragraph_files':False, 'auto_dubbing_languages':[], 'auto_import_elevenlabs_voice':False}
        created = api_json('/tasks', key, data)['task']
        job.update(state='submitted', task_id=pilot.ident(created['task_id']))
        write_job(token,folder,work,job)
    task = await_result(key, job['task_id'])
    response = download(API + '/tasks/' + pilot.ident(job['task_id']) + '/download', key)
    audio, ext, subtitle = extract(response, task, key)
    audio_id = save(token,folder,work,'first-minute-voice-original'+ext,audio,'audio/mpeg' if ext=='.mp3' else 'audio/wav')
    srt_id = save(token,folder,work,SUBTITLE_NAME,subtitle,'application/x-subrip')
    job.update(state='complete',audio_id=audio_id,srt_id=srt_id)
    write_job(token,folder,work,job)
    print('Approved original narration and SRT verified in Drive.')
    return audio_id,srt_id


def main():
    if sys.argv[1:] == ['--self-test']:
        assert urllib.parse.urlsplit(API).netloc == API_HOST
        try:
            send('https://example.org/', 'unused check token')
        except pilot.Stop as problem:
            assert 'Unexpected VoiceGen destination' in str(problem)
        else:
            raise AssertionError('An external authentication destination was accepted.')
        print('VoiceGen destination guard self-test: passed')
        return
    if os.environ.get('GITHUB_ACTIONS') != 'true' or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted':
        raise pilot.Stop('A GitHub-hosted runner is required.')
    key = os.environ.get('VOICEGEN_API_KEY')
    if not key:
        raise pilot.Stop('VoiceGen authorization is missing.')
    config = json.loads(os.environ['FILM_DRIVE_AUTH'])
    token = pilot.authorized(config)
    folder = pilot.ident(config['folder_id'])
    src, mimetype = pilot.owned_file(token,folder,config['manifest_id'])
    if mimetype != 'application/vnd.google-apps.document':
        raise pilot.Stop('The configured manifest is not a Google Doc.')
    manifest = json.loads(pilot.get(pilot.url_with(src+'/export',mimeType='text/plain'),token=token)[0].decode('utf-8-sig'))
    if manifest.get('output_folder_id') != folder:
        raise pilot.Stop('Wrong output folder in the production manifest.')
    with tempfile.TemporaryDirectory(prefix='pilot-voice-') as temporary:
        audio_id,srt_id = produce(config,token,folder,manifest,Path(temporary),key)
    os.environ['FILM_DRIVE_AUTH'] = json.dumps({**config,'voice_audio_id':audio_id,'voice_srt_id':srt_id})
    pilot.main()


if __name__ == '__main__':
    try:
        main()
    except pilot.Stop as error:
        print('Pilot stopped: ' + str(error), file=sys.stderr)
        sys.exit(1)
    except (KeyError, ValueError, TypeError, OSError, zipfile.BadZipFile):
        print('Pilot stopped: invalid cloud response or configuration; sensitive details withheld.', file=sys.stderr)
        sys.exit(1)
