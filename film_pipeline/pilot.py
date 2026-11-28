"""Render the approved first-minute review from VoiceGen audio and SRT."""
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from array import array
from pathlib import Path
import wave

DRIVE = 'https://www.googleapis.com/drive/v3/files'
UPLOAD = 'https://www.googleapis.com/upload/drive/v3/files'
MUSIC = 'https://www.scottbuckley.com.au/library/wp-content/uploads/2023/01/TheLongDark.mp3'
CREDIT = 'The Long Dark by Scott Buckley, CC BY 4.0, excerpt; www.scottbuckley.com.au'
STAMP = r'(\d\d):(\d\d):(\d\d)[,.](\d{3})'
FPS, RATE, SECONDS = 25, 48000, 60


class Stop(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def url_with(url, **parameters):
    return url + '?' + urllib.parse.urlencode(parameters)


def ident(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{5,200}', value):
        raise Stop('Invalid media identifier.')
    return value


def get(url, *, token=None, method=None, data=None, headers=None, limit=30 * 1024**2):
    location = urllib.parse.urlsplit(url)
    if location.scheme != 'https' or location.username or location.password:
        raise Stop('A cloud endpoint is not safe HTTPS.')
    headers = dict(headers or {})
    if token:
        if location.hostname not in ('www.googleapis.com', 'slides.googleapis.com'):
            raise Stop('Invalid destination for Google credentials.')
        headers['Authorization'] = 'Bearer ' + token
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(NoRedirect()) if token else urllib.request.build_opener()
    try:
        with opener.open(request, timeout=90) as response:
            content = response.read(limit + 1)
            if len(content) > limit:
                raise Stop('An input exceeded the size limit.')
            return content, response.headers
    except urllib.error.HTTPError as exc:
        raise Stop(f'Cloud request rejected with HTTP {exc.code}.') from None
    except OSError:
        raise Stop('Cloud request timed out or failed.') from None


def get_json(url, **options):
    return json.loads(get(url, **options)[0])


def authorized(config):
    data = {key: config[key] for key in ('client_id', 'client_secret', 'refresh_token')}
    data['grant_type'] = 'refresh_token'
    return get_json('https://oauth2.googleapis.com/token', data=urllib.parse.urlencode(data).encode())['access_token']


def owned_file(token, folder, file_id):
    url = DRIVE + '/' + ident(file_id)
    info = get_json(url_with(url, fields='parents,mimeType'), token=token)
    if folder not in info.get('parents', []):
        raise Stop('A source is outside the configured project folder.')
    return url, info.get('mimeType')


def command(args, *, cwd=None):
    result = subprocess.run(args, cwd=cwd, capture_output=True, timeout=240, check=False)
    if result.returncode:
        raise Stop(f'{args[0]} returned {result.returncode}; private media paths suppressed.')
    return result.stdout


def ff(work, *args):
    command(['ffmpeg', '-nostdin', '-v', 'error', '-y', *map(str, args)], cwd=work)


def probe(path):
    return json.loads(command(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path)]))


def words(text):
    return re.findall(r'[а-яa-z0-9]+', text.lower().replace('ё', 'е'))


def as_ms(fields):
    h, m, s, ms = map(int, fields)
    return (h * 3600 + m * 60 + s) * 1000 + ms


def timestring(ms):
    second, ms = divmod(ms, 1000)
    minute, second = divmod(second, 60)
    hour, minute = divmod(minute, 60)
    return f'{hour:02}:{minute:02}:{second:02},{ms:03}'


def load_srt(text):
    cues = []
    for block in re.split(r'\n\s*\n', text.replace('\r\n', '\n').strip()):
        lines = block.splitlines()
        match = re.fullmatch(STAMP + r'\s+-->\s+' + STAMP, lines[1].strip()) if len(lines) >= 3 else None
        if not match or not lines[0].strip().isdigit():
            raise Stop('The VoiceGen subtitles are invalid.')
        a, b = as_ms(match.groups()[:4]), as_ms(match.groups()[4:])
        label = '\n'.join(lines[2:]).strip()
        if a >= b or not words(label) or (cues and a < cues[-1][1]):
            raise Stop('Subtitle intervals overlap or are empty.')
        cues.append((a, b, label))
    return cues


def timing(shot_list, text, cues, duration):
    tokens = []
    locations = []
    for start, end, label in cues:
        group = words(label)
        tokens.extend(group)
        locations.extend((start + (end - start) * n / len(group)) / 1000 for n in range(len(group)))
    if tokens != words(text):
        raise Stop('The provided SRT does not match the approved narration.')
    voice_window = SECONDS - .25
    speed = max(1.0, duration / voice_window)
    if speed > 1.12 or cues[-1][1] / 1000 > duration + .2:
        raise Stop('Narration could not be fitted safely to the first minute.')
    positions = []
    cursor = 0
    for shot in shot_list:
        if shot['anchor'] is None:
            positions.append(None)
            continue
        phrase = words(shot['anchor'])
        for i in range(cursor, len(tokens) - len(phrase) + 1):
            if tokens[i:i + len(phrase)] == phrase:
                positions.append(locations[i] / speed)
                cursor = i + len(phrase)
                break
        else:
            raise Stop('An approved edit phrase was not found in order.')
    starts = [0]
    for i in range(1, len(positions)):
        position = positions[i]
        if position is None:
            if i + 1 >= len(positions) or positions[i + 1] is None or positions[i - 1] is None:
                raise Stop('The title must be between spoken cues.')
            position = max(positions[i - 1] + .35, positions[i + 1] - .75)
        starts.append(round(position * FPS))
    lengths = [b - a for a, b in zip(starts, starts[1:] + [SECONDS * FPS])]
    if min(lengths) < 7:
        raise Stop('Some cuts are too close after aligning to the actual voice.')
    return speed, starts, lengths


def download_frame(token, deck, frame, path):
    url = f'https://slides.googleapis.com/v1/presentations/{deck}/pages/{frame}/thumbnail'
    result = get_json(url_with(url, **{'thumbnailProperties.thumbnailSize': 'LARGE'}), token=token)
    asset = result['contentUrl']
    host = urllib.parse.urlsplit(asset).hostname or ''
    if not (host.endswith('.googleusercontent.com') or host.endswith('.googleapis.com')):
        raise Stop('Unexpected Google Slides image host.')
    png = get(asset, limit=10 * 1024**2)[0]
    if not png.startswith(b'\x89PNG\r\n\x1a\n'):
        raise Stop('A visual did not resolve to a PNG.')
    path.write_bytes(png)


def foley(path, starts):
    rng = random.Random(73028)
    samples = array('h', [0]) * (RATE * SECONDS)
    for scene, length, hz in [(0,.12,84), (3,.09,168), (8,.18,76), (12,.16,145), (16,.31,60), (20,.1,101)]:
        origin = starts[scene] * RATE // FPS
        for i in range(round(RATE * length)):
            t = i / RATE
            envelope = (1 - math.exp(-260*t)) * math.exp(-6*t/length)
            signal = .55 * math.sin(math.tau*hz*t) + .45*rng.uniform(-1, 1)
            samples[origin+i] += round(1200*envelope*signal)
    with wave.open(str(path), 'wb') as out:
        out.setparams((1, 2, RATE, len(samples), 'NONE', 'not compressed'))
        out.writeframes(samples.tobytes())


def original_score(path):
    chords = [
        (8, (55, 82.4, 130.8, 174.6)), (7, (58.3, 87.3, 130.8, 196.0)),
        (9, (49, 73.4, 116.5, 164.8)), (7, (55, 82.4, 123.5, 185.0)),
        (8, (43.7, 65.4, 110.0, 155.6)), (8, (49, 73.4, 130.8, 174.6)),
        (7, (58.3, 87.3, 123.5, 164.8)), (6, (55, 82.4, 130.8, 174.6)),
    ]
    with wave.open(str(path), 'wb') as out:
        out.setparams((1, 2, RATE, SECONDS * RATE, 'NONE', 'not compressed'))
        for index, (duration, chord) in enumerate(chords):
            bass, low, mid, high = [math.tau * frequency for frequency in chord]
            segment = array('h')
            for sample in range(duration * RATE):
                t = sample / RATE
                fade = min(1.0, t * 1.15, (duration - t) * .9)
                drift = .72 + .28 * math.sin(t * (1.0 + index * .11))
                body = 5200 * math.sin(bass * t) + 2700 * math.sin(low * t)
                color = 3200 * math.sin(mid * t) + 1600 * math.sin(high * t)
                segment.append(round(fade * (body + drift * color)))
            out.writeframesraw(segment.tobytes())


def deliver(token, folder, path, name, kind, *, credit=None):
    existing = get_json(url_with(DRIVE, q=f"'{folder}' in parents and trashed=false and name='{name}'",
                                 fields='files(id)', pageSize=2), token=token).get('files', [])
    if len(existing) > 1:
        raise Stop('Duplicate delivery names in the film folder.')
    meta = {'name': name, 'description': ('Private review. ' + credit).strip() if credit else 'Private review.'}
    url = UPLOAD + '/' + ident(existing[0]['id']) if existing else UPLOAD
    if not existing:
        meta['parents'] = [folder]
    size = path.stat().st_size
    _, headers = get(url_with(url, uploadType='resumable', fields='id,parents'), token=token,
                     data=json.dumps(meta).encode(), method='PATCH' if existing else 'POST',
                     headers={'Content-Type':'application/json', 'X-Upload-Content-Type':kind,
                              'X-Upload-Content-Length':str(size)})
    session = headers.get('Location', '')
    if urllib.parse.urlsplit(session).hostname != 'www.googleapis.com':
        raise Stop('Drive did not supply a verified upload session.')
    uploaded = get_json(session, token=token, method='PUT', data=path.read_bytes(),
                        headers={'Content-Type':kind, 'Content-Length':str(size)})
    verified = get_json(url_with(DRIVE+'/'+ident(uploaded['id']), fields='parents,size'), token=token)
    if folder not in verified.get('parents', []) or int(verified.get('size', 0)) != size:
        raise Stop('The uploaded file failed verification.')


def render(token, folder, manifest, config, work):
    review = manifest['review_scope']
    shots = review['shots']
    if review['target_duration_seconds'] != SECONDS or len(shots) != 24:
        raise Stop('The manifest does not contain the approved first-minute scope.')
    for key, name in [('voice_audio_id','voice.mp3'), ('voice_srt_id','source.srt')]:
        source = review.get(key) or config.get(key)
        if not source:
            raise Stop('Approved VoiceGen audio and the original SRT are required.')
        url, _ = owned_file(token, folder, source)
        (work/name).write_bytes(get(url_with(url, alt='media'), token=token)[0])
    source = probe(work/'voice.mp3')
    if not any(s['codec_type']=='audio' for s in source['streams']):
        raise Stop('The approved audio file has no audio stream.')
    subtitles = load_srt((work/'source.srt').read_text(encoding='utf-8-sig'))
    speed, starts, lengths = timing(shots, review['narration'], subtitles, float(source['format']['duration']))
    srt = '\n\n'.join(f'{i}\n{timestring(round(a/speed))} --> {timestring(round(b/speed))}\n{text}'
                       for i,(a,b,text) in enumerate(subtitles,1))
    (work/'checked.srt').write_text(srt+'\n',encoding='utf-8')
    deck = ident(review['visual_source_document'])
    owned_file(token, folder, deck)
    saved = {}
    concat = []
    for i, (shot, length) in enumerate(zip(shots, lengths), 1):
        frame = ident(shot['frame_id'])
        if frame not in saved:
            saved[frame] = work/f'frame-{i:02}.png'
            download_frame(token, deck, frame, saved[frame])
        clip = f'clip-{i:02}.mp4'
        video_filter = 'scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1'
        if i in (2, 7, 10, 15, 17, 22):
            video_filter += ",zoompan=z='min(1.035,1+on/1500)':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d=1:s=1920x1080:fps=25"
        ff(work,'-loop',1,'-framerate',FPS,'-i',saved[frame].name,'-vf',video_filter,'-frames:v',length,
           '-an','-c:v','libx264','-pix_fmt','yuv420p','-threads',2,'-preset','veryfast',clip)
        concat.append(f"file '{clip}'")
    (work/'concat.txt').write_text('\n'.join(concat)+'\n',encoding='utf-8')
    print(f'Rendered {len(concat)} approved shots.', flush=True)
    score_path = work / 'score.mp3'
    credit = CREDIT
    try:
        music, _ = get(MUSIC, headers={'Accept': 'audio/mpeg, */*;q=0.2'})
        if not (music.startswith(b'ID3') or (len(music) > 2 and music[0] == 255 and music[1] & 224 == 224)):
            raise Stop('Source did not return MP3 audio.')
        score_path.write_bytes(music)
    except Stop as problem:
        print(f'Licensed score unavailable ({problem}); using original cloud score.', flush=True)
        score_path = work / 'score.wav'
        credit = 'Original instrumental score and sound effects generated for Razlomy Vremeni.'
        original_score(score_path)
    foley(work/'foley.wav', starts)
    mix = (f'[1:a]atempo={speed:.8f},aresample=48000,aformat=channel_layouts=stereo,volume=-1.5dB,apad,atrim=duration=60[v];'
           '[2:a]aresample=48000,aformat=channel_layouts=stereo,volume=-24dB,afade=t=in:d=1,afade=t=out:st=56:d=3[m];'
           '[3:a]aformat=channel_layouts=stereo[f];[v][m][f]amix=inputs=3:duration=first:normalize=0,alimiter=limit=0.89:level=false[a]')
    ff(work,'-f','concat','-safe',1,'-i','concat.txt','-i','voice.mp3','-i',score_path.name,'-i','foley.wav','-filter_complex',mix,
       '-vf',"subtitles=checked.srt:force_style='FontName=DejaVu Sans,Fontsize=15,Outline=1,Shadow=0,MarginV=5'",
       '-map','0:v:0','-map','[a]','-c:v','libx264','-threads',2,'-preset','fast','-crf',20,'-c:a','aac','-b:a','192k',
       '-metadata','comment='+credit,'-movflags','+faststart','-t',SECONDS,'preview.mp4')
    result = probe(work/'preview.mp4')
    length = float(result['format']['duration'])
    streams = {item['codec_type']:item for item in result['streams']}
    video = streams.get('video',{})
    if abs(length-SECONDS) > .08 or (video.get('width'),video.get('height'),video.get('codec_name')) != (1920,1080,'h264') or streams.get('audio',{}).get('codec_name') != 'aac':
        raise Stop('The rendered preview failed the technical check.')
    command(['ffmpeg','-v','error','-xerror','-i',str(work/'preview.mp4'),'-f','null','-'])
    report = {'duration':length, 'shots':len(shots), 'subtitle_cues':len(subtitles), 'voice_speed':speed,
              'sync':'VoiceGen cue times; word positions within a cue interpolated and need playback review',
              'sha256':hashlib.sha256((work/'preview.mp4').read_bytes()).hexdigest(), 'music':credit}
    (work/'qa.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    for path,name,kind in [('preview.mp4','first-minute-preview.mp4','video/mp4'),
                           ('checked.srt','first-minute-verified.srt','application/x-subrip'),
                           ('qa.json','first-minute-qa.json','application/json'),
                           (score_path.name,'first-minute-music'+score_path.suffix,'audio/mpeg' if score_path.suffix == '.mp3' else 'audio/wav'),
                           ('foley.wav','first-minute-effects.wav','audio/wav')]:
        deliver(token,folder,work/path,name,kind,credit=credit)
    print('Verified private review MP4, SRT and QA in Drive.')


def self_test():
    source = '1\n00:00:00,000 --> 00:00:02,000\nНачало\n\n2\n00:00:02,000 --> 00:00:04,000\nФинал'
    cues = load_srt(source)
    planned = [{'anchor':'Начало'},{'anchor':'Финал'}]
    assert timing(planned,'Начало. Финал.',cues,4) == (1.0,[0,50],[50,1450])
    assert timing(planned, 'Начало. Финал.', cues, 66.72)[0] <= 1.12
    try:
        timing(planned, 'Начало. Финал.', cues, 67.5)
    except Stop as problem:
        assert 'could not be fitted' in str(problem)
    else:
        raise AssertionError('Narration beyond the safe tempo limit was accepted.')
    assert timestring(2000) == '00:00:02,000'
    try:
        timing(planned,'Посторонний текст',cues,4)
    except Stop as problem:
        assert 'does not match' in str(problem)
    else:
        raise AssertionError('Wrong narration was accepted.')
    with tempfile.TemporaryDirectory() as tmp:
        music = Path(tmp) / 'original.wav'
        original_score(music)
        with wave.open(str(music), 'rb') as track:
            assert track.getframerate() == RATE and track.getnframes() == SECONDS * RATE
            assert any(track.readframes(RATE)), 'Original score is silent.'
    print('Pilot timing and original score self-tests: passed')


def main():
    if sys.argv[1:] == ['--self-test']:
        self_test()
        return
    if os.environ.get('GITHUB_ACTIONS')!='true' or os.environ.get('RUNNER_ENVIRONMENT')!='github-hosted':
        raise Stop('A GitHub-hosted runner is required.')
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        command(['sudo','-n','apt-get','update','-qq'])
        command(['sudo','-n','apt-get','install','-y','-qq','ffmpeg'])
    config = json.loads(os.environ['FILM_DRIVE_AUTH'])
    token = authorized(config)
    folder = ident(config['folder_id'])
    url, mime = owned_file(token,folder,config['manifest_id'])
    if mime != 'application/vnd.google-apps.document':
        raise Stop('The production manifest is not a native Google Doc.')
    manifest = json.loads(get(url_with(url+'/export',mimeType='text/plain'),token=token)[0].decode('utf-8-sig'))
    if manifest['output_folder_id'] != folder:
        raise Stop('The manifest output folder differs from the configured folder.')
    with tempfile.TemporaryDirectory(prefix='film-pilot-') as directory:
        render(token,folder,manifest,config,Path(directory))


if __name__ == '__main__':
    try:
        main()
    except Stop as exc:
        print('Pilot blocked: '+str(exc),file=sys.stderr)
        sys.exit(1)
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        print('Pilot blocked: invalid configuration or media. Private details suppressed.',file=sys.stderr)
        sys.exit(1)
