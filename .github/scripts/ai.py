"""AI 캐릭터 메시지 · 편지 · 답글 · 기억 만들기 (GitHub Actions에서 실행)

  python ai.py chat   --out p.json                 # 내가 보낸 메시지에 답장
  python ai.py letter [--date D] [--force] --out p.json   # 오늘의 편지 (하루 한 통)
  python ai.py reply  --date D --out p.json        # 편지에 단 내 답장에 답글
  python ai.py memory --out p.json                 # 기억 지금 바로 다시 정리
  python ai.py apply  p.json                       # 만든 결과를 최신 data/chat.json 에 덧붙임 (두 번 해도 같음)

필요한 Secret: GEMINI_API_KEY (서브 키 GEMINI_API_KEY_2 ~ _4 는 있으면 한도 찰 때 차례로), VAULT_KEY
사진 만들기용: CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_API_TOKEN
공개 저장소의 Actions 기록은 누구나 볼 수 있으니 대화 내용은 절대 print 하지 않음.
"""
import argparse
import base64
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
STORE = 'data/chat.json'
CONFIG = 'data/config.json'
ARCHIVE = 'data/archive/'
KEEP_DAYS = 90
TXT = 'ENC1.'

# ---------------------------------------------------------------- 암호화 (core.js 와 같은 방식)
#   파일 내용 = "ENC1." + base64( iv 12바이트 + AES-256-GCM 암호문 )


def _aes():
    k = ''.join((os.environ.get('VAULT_KEY') or '').split())
    if not k:
        sys.exit('VAULT_KEY 가 없어요. 저장소 Settings → Secrets and variables → Actions 에 넣어 주세요.')
    raw = base64.b64decode(k + '=' * (-len(k) % 4))
    if len(raw) != 32:
        sys.exit('VAULT_KEY 모양이 틀려요 (설정 화면에서 만든 열쇠를 그대로 넣어 주세요).')
    return AESGCM(raw)


def seal(data: bytes) -> str:
    iv = os.urandom(12)
    return TXT + base64.b64encode(iv + _aes().encrypt(iv, data, None)).decode()


def unseal(text: str) -> bytes:
    text = text.strip()
    if not text.startswith(TXT):
        return text.encode()          # 아직 안 잠긴 파일 (처음 한 번)
    raw = base64.b64decode(text[len(TXT):])
    return _aes().decrypt(raw[:12], raw[12:], None)


def path(p):
    return os.path.join(ROOT, p)


def load(p, fallback):
    try:
        with open(path(p), encoding='utf-8') as f:
            return json.loads(unseal(f.read()).decode('utf-8'))
    except FileNotFoundError:
        return fallback


def write(p, data):
    os.makedirs(os.path.dirname(path(p)), exist_ok=True)
    with open(path(p), 'w', encoding='utf-8') as f:
        f.write(seal(json.dumps(data, ensure_ascii=False, indent=1).encode('utf-8')))


def write_plain(p, data):        # 패치 파일 (러너 임시 폴더, 저장소에 안 올라감)
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False)


# ---------------------------------------------------------------- 시간
TZ = ZoneInfo('Asia/Seoul')
WEEK = '월화수목금토일'


def now():
    return datetime.now(TZ)


def stamp(t=None):
    return (t or now()).isoformat(timespec='seconds')


def new_id(prefix):
    return prefix + format(int(time.time() * 1000), 'x') + os.urandom(2).hex()


def letter_day(t=None):
    """새벽 5시 전은 아직 '어제' 밤"""
    return ((t or now()) - timedelta(hours=5)).strftime('%Y-%m-%d')


def date_label(day):
    d = datetime.strptime(day, '%Y-%m-%d')
    return f'{d.year}년 {d.month}월 {d.day}일 {WEEK[d.weekday()]}요일'


def clip(s, n):
    s = (s or '').strip()
    return s if len(s) <= n else s[:n] + '…'


# ---------------------------------------------------------------- 설정 (data/config.json — 설정 화면에서 고침)
DEFAULTS = {
    'ai_name': 'AI', 'user_name': '나', 'timezone': 'Asia/Seoul',
    'prompt': {},
    'models': {'main': [], 'light': []},
    'think': {'chat': 'high', 'letter': 'high'},
    'temperature': 0.95,
    'max_bubbles': 4,
    'one_sentence': False,
    'translate': False,
    'max_chat_replies_per_day': 60,
    'max_letter_replies': 5,
    'memory_every': 40,
    'memory_chars': 600,
    'history': 30,
    'history_days': 3,
}


def C(cfg, k):
    v = cfg.get(k)
    return DEFAULTS[k] if v in (None, '', []) else v


def P(cfg, k, d=''):
    return str((cfg.get('prompt') or {}).get(k) or d).strip()


def models(cfg, kind):
    m = (cfg.get('models') or {})
    out = [x.strip() for x in (m.get(kind) or []) + (m.get('light') if kind == 'main' else m.get('main') or []) if x and x.strip()]
    out = list(dict.fromkeys(out))
    if not out:
        sys.exit('설정 → AI 에 모델 이름을 한 줄 이상 넣어 주세요.')
    return out


def think(cfg, kind):
    v = str((cfg.get('think') or {}).get(kind) or 'high').lower()
    return v if v in ('off', 'low', 'medium', 'high') else 'high'


OOC = []
OOC_RE = re.compile(r'\*\s*OOC\s*[:：]\s*([\s\S]*?)\s*\*', re.I)

PROMPT_PARTS = [('character', ''), ('user', '{user}에 대해'), ('examples', '말투 예시'), ('rules', '절대 규칙')]


JOSA = [('이(가)', '이', '가'), ('은(는)', '은', '는'), ('을(를)', '을', '를'), ('와(과)', '과', '와'), ('아(야)', '아', '야')]


def fix_josa(s):
    """하루이(가) → 하루가, 지민이(가) → 지민이 (받침 따라)"""
    for pat, yes, no in JOSA:
        s = re.sub(r'([가-힣])' + re.escape(pat),
                   lambda m: m.group(1) + (yes if (ord(m.group(1)) - 0xAC00) % 28 else no), s)
    return s


def image_cfg(cfg):
    """사진 만들기 설정 (설정 화면 → 사진 만들기). 꺼져 있으면 예전처럼 설명 카드만 보냄"""
    c = cfg.get('image') or {}
    try:
        per_day = int(c.get('per_day') if c.get('per_day') is not None else 5)
    except (TypeError, ValueError):
        per_day = 5
    return {'on': bool(c.get('on')), 'refs': [x for x in c.get('refs') or [] if x][:4],
            'models': [x.strip() for x in c.get('models') or [] if x.strip()] or IMAGE_MODELS,
            'look': str(c.get('look') or '').strip(), 'per_day': per_day}


IMAGE_MODELS = ['@cf/black-forest-labs/flux-2-klein-9b', '@cf/black-forest-labs/flux-2-klein-4b']      # Cloudflare (매일 무료 한도)


def names(cfg, s):
    return fix_josa(s.replace('{ai}', C(cfg, 'ai_name')).replace('{user}', C(cfg, 'user_name')))


def system_prompt(cfg):
    parts = []
    for k, title in PROMPT_PARTS:
        v = P(cfg, k)
        if v:
            parts.append((names(cfg, title) + '\n' if title else '') + names(cfg, v))
    if C(cfg, 'translate'):
        style = ('- 행동 묘사(*…*, (웃음) 같은 괄호)는 쓰지 말고, 실제로 보낼 말만 써.\n'
                 '- 말은 영어로 하고, 영어 한 덩어리(말풍선 하나, 편지는 문단 하나)마다 바로 다음 줄에 그 한국어 번역을 괄호로 붙여.\n'
                 '  예)\n  Hi! Did you sleep well?\n  (안녕! 잘 잤어?)\n'
                 '- 괄호는 한국어 번역과 사진에만 써. 사진 카드 (사진: …), (셀카: …) 는 한국어로만, 번역 없이 써.\n')
    else:
        style = '- 행동 묘사(*…*, (웃음) 같은 괄호)는 쓰지 말고, 실제로 보낼 말만 써.\n'
    parts.append(names(cfg, '형식 규칙\n- 지금은 {ai}이(가) {user}와(과) 휴대폰 메신저로 대화하는 상황이야.\n'
                       + style +
                       '- 아래 [대화] 안의 [시각] 표시는 참고용이야. 답에는 시각을 붙이지 마.'))
    if OOC:
        parts.append(names(cfg, '{user}의 지시 (OOC · 대화 밖에서 남긴 지시. 여기에 대답하거나 언급하지 말고, 모든 답에 그대로 따를 것. 서로 겹치면 나중 것 우선)\n')
                     + '\n'.join(f'- {t}' for t in OOC))
    return '\n\n'.join(parts)


# ---------------------------------------------------------------- Gemini 호출 (모델 차례로 · 키 차례로)
KEY_NAMES = ['GEMINI_API_KEY', 'GEMINI_API_KEY_2', 'GEMINI_API_KEY_3', 'GEMINI_API_KEY_4']
SAFETY = [{'category': c, 'threshold': 'BLOCK_ONLY_HIGH'} for c in (
    'HARM_CATEGORY_HARASSMENT', 'HARM_CATEGORY_HATE_SPEECH', 'HARM_CATEGORY_DANGEROUS_CONTENT', 'HARM_CATEGORY_SEXUALLY_EXPLICIT')]
SPENT = set()
NO_THINK = set()


def api_keys():
    out = []
    for n in KEY_NAMES:
        k = os.environ.get(n, '').strip()
        if k and k not in [x for _, x in out]:
            out.append((n, k))
    if not out:
        sys.exit('GEMINI_API_KEY 가 없어요. 저장소 Settings → Secrets and variables → Actions 에 넣어 주세요.')
    return out


def gemini(model_list, system, prompt, max_tokens=4096, temperature=0.95, think_level='high', images=None):
    """위 모델부터 써 봄. 한도(429)면 다음 키, 모델 이름이 틀렸거나(404) 막히면 다음 모델"""
    if os.environ.get('AI_MOCK'):       # 테스트용: 실제 호출 없이
        return os.environ['AI_MOCK'], 'mock'
    keys = api_keys()
    body = {
        'systemInstruction': {'parts': [{'text': system}]},
        'contents': [{'role': 'user', 'parts': [{'text': prompt}] + [{'inlineData': {'mimeType': m, 'data': d}} for m, d in images or []]}],
        'generationConfig': {'temperature': temperature, 'maxOutputTokens': max_tokens},
        'safetySettings': SAFETY,
    }
    errors = []
    for model in model_list:
        skip = False
        body['generationConfig'].pop('thinkingConfig', None)
        if think_level != 'off' and model not in NO_THINK:
            body['generationConfig']['thinkingConfig'] = {'thinkingLevel': think_level}
        for name, key in keys:
            if skip:
                break
            if (name, model) in SPENT:
                continue
            for attempt in range(3):
                req = urllib.request.Request(
                    f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent',
                    data=json.dumps(body).encode(), method='POST',
                    headers={'Content-Type': 'application/json', 'x-goog-api-key': key})
                try:
                    with urllib.request.urlopen(req, timeout=180) as r:
                        data = json.load(r)
                    cand = (data.get('candidates') or [{}])[0]
                    text = ''.join(p.get('text', '') for p in (cand.get('content') or {}).get('parts') or [] if not p.get('thought')).strip()
                    if text:
                        print(f'[모델] {model} · {name}')
                        return text, model
                    errors.append(f'{model} · {name}: 빈 응답 ({cand.get("finishReason") or data.get("promptFeedback")})')
                    skip = True
                    break
                except urllib.error.HTTPError as e:
                    msg = e.read().decode(errors='replace')[:300]
                    errors.append(f'{model} · {name}: HTTP {e.code} {msg}')
                    if e.code == 400 and 'thinkingConfig' in body['generationConfig'] and 'think' in msg.lower():
                        del body['generationConfig']['thinkingConfig']      # 이 모델은 thinkingLevel 을 모름 → 빼고 다시
                        NO_THINK.add(model)
                        continue
                    if e.code == 400 and 'api key' in msg.lower():
                        SPENT.add((name, model))
                        break
                    if e.code in (400, 404):
                        skip = True
                        break
                    if e.code == 429:
                        if attempt == 0 and 'per day' not in msg.lower() and 'PerDay' not in msg:
                            time.sleep(20)          # 분당 한도 → 잠깐 쉬고 한 번 더
                            continue
                        SPENT.add((name, model))
                        print(f'[한도] {name} · {model} → 다음 키')
                        break
                    if e.code in (500, 503) and attempt == 0:
                        time.sleep(8)
                        continue
                    if e.code in (500, 503):
                        skip = True
                        break
                    if e.code in (401, 403):
                        SPENT.add((name, model))
                    break
                except Exception as e:
                    errors.append(f'{model} · {name}: {type(e).__name__}')
                    break
    sys.exit('AI 호출 실패\n' + '\n'.join(errors))


# ---------------------------------------------------------------- 사진 만들기 (@cf/… = Cloudflare Workers AI, 그 밖 = Gemini 이미지 모델 · 유료)
IMAGE_SECONDS = 170             # 사진 한 장에 쓰는 최대 시간 (사이트가 기다리는 시간 안에 끝나게)


def read_image(p):
    with open(path(p), encoding='utf-8') as f:
        return base64.b64encode(unseal(f.read())).decode()


# 이미지 모델은 "없애라"보다 "이렇게 해라"를 잘 알아들어서 원하는 피부를 그대로 적음
SKIN = ('Flawless smooth porcelain skin, even pale complexion, completely clean-shaven with a smooth jaw and upper lip, '
        'fresh and well-rested face in his early-to-mid 20s, soft refined features. '
        'Soft diffused flattering light on the face, gentle beauty-camera smoothing, slightly soft focus.')


def image_prompt(cfg, ic, kind, desc, refs):
    t = now()
    out = ['Create ONE realistic photo that looks like it was casually taken on a smartphone and sent in a private chat.',
           f'What the photo shows (Korean): {desc}',
           f'Local time: {t.strftime("%H:%M")}, month {t.month}. Match the light and season to this unless the description says otherwise.']
    if kind == '셀카':
        out.append('The person is a fictional adult man in his mid-20s. This is his own photo of himself: '
                   'a front-camera selfie, a mirror selfie, or a snapshot, whichever fits the description.')
        if refs:
            out.append('The attached images are references for this same fictional character. Keep his face, hair and overall mood consistent with them, '
                       'but do NOT copy their pose, clothes or background; follow the description instead.')
        if ic['look']:
            out.append(f'His look (Korean): {names(cfg, ic["look"])}')
        out.append('Fully clothed, everyday, non-suggestive. Natural hands.')
        out.append(SKIN)
    else:
        out.append('Do not show any person\'s face. Show the object or scene as the sender would see it.')
    out.append('Vertical 3:4. No text, captions, watermark, borders, collage or phone UI.')
    return '\n'.join(out)


def to_jpeg(raw):
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert('RGB')
        im.thumbnail((1280, 1280))
        buf = io.BytesIO()
        im.save(buf, 'JPEG', quality=86)
        return buf.getvalue(), im.width > im.height
    except Exception as e:
        print(f'[사진 줄이기 건너뜀] {type(e).__name__}')
        return raw, False


def cf_prompt(cfg, ic, kind, desc, nrefs):
    """FLUX 는 영어를 더 잘 알아들어서 설명을 영어로 옮김 (안 되면 한국어 그대로)"""
    look = names(cfg, ic['look']) if kind == '셀카' else ''
    src = f'Scene: {desc}' + (f'\nAppearance: {look}' if look else '')
    try:
        src, _ = gemini(models(cfg, 'light'), 'You translate Korean photo descriptions into plain, concrete English for an image model.',
                        'Translate to English. Keep every visual detail, add nothing. Output only the translation, same line labels.\n\n' + src,
                        max_tokens=2048, temperature=0.2, think_level='low')
    except SystemExit:
        print('[사진 설명 번역 건너뜀]')
    t = now()
    when = f'Local time {t.strftime("%H:%M")}, {t.strftime("%B")}.'
    if kind != '셀카':
        return '\n'.join(['A realistic, candid smartphone photo, vertical framing.', src,
                          'Only the object or scene, seen from the photographer\'s own point of view.',
                          when + ' Matching natural light, muted soft colors.'])
    if not nrefs:
        return '\n'.join(['A realistic smartphone selfie, vertical close-up.', src,
                          'An adult man in his mid-20s, alone, fully clothed.', SKIN, when + ' Muted, cool, desaturated colors.'])
    # 참고 사진이 있으면 얼굴은 말로 설명하지 않고 사진만 따라가게 (말이 많을수록 딴 얼굴이 됨)
    which = 'image 0' if nrefs == 1 else 'images 0 to ' + str(nrefs - 1)
    return '\n'.join([
        f'A new selfie of the exact same man as in {which}. Copy his face precisely from the reference images: '
        'same face shape, eyes, nose, lips, jawline, skin, silver-white hair and earring.',
        f'Only the pose, outfit and place are new. {src}',
        'Close-up portrait: his head and shoulders fill the frame. Calm, languid expression with relaxed closed or barely parted lips.',
        'Same photographic style as the reference images: soft dim diffused light, muted cool desaturated colors, smooth clear skin, clean-shaven.',
        'He is an adult in his mid-20s, alone, fully clothed. ' + when])


def small_ref(d):
    """참고 사진은 512x512 보다 작아야 함"""
    from PIL import Image
    im = Image.open(io.BytesIO(base64.b64decode(d))).convert('RGB')
    im.thumbnail((504, 504))
    buf = io.BytesIO()
    im.save(buf, 'JPEG', quality=92)
    return buf.getvalue()


def multipart(fields, files):
    b = 'x' + os.urandom(16).hex()
    out = b''
    for k, v in fields.items():
        out += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    for k, v in files.items():
        out += f'--{b}\r\nContent-Disposition: form-data; name="{k}"; filename="{k}.jpg"\r\nContent-Type: image/jpeg\r\n\r\n'.encode() + v + b'\r\n'
    return out + f'--{b}--\r\n'.encode(), f'multipart/form-data; boundary={b}'


def make_cf(cfg, ic, kind, desc, cf_models):
    acct = ''.join(os.environ.get('CLOUDFLARE_ACCOUNT_ID', '').split())
    tok = ''.join(os.environ.get('CLOUDFLARE_API_TOKEN', '').split())
    if not acct or not tok:
        print('[사진 실패] CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN 이 없음')
        return None, False, '', 'cfkey'
    refs = []
    if kind == '셀카':
        for p in ic['refs']:
            try:
                refs.append(small_ref(read_image(p)))
            except Exception as e:
                print(f'[참고 사진 못 읽음] {type(e).__name__}')
    body, ctype = multipart({'prompt': cf_prompt(cfg, ic, kind, desc, len(refs)), 'width': 768, 'height': 1024},
                            {f'input_image_{i}': r for i, r in enumerate(refs)})
    end = time.time() + IMAGE_SECONDS
    why = 'error'
    for model in cf_models:
        for attempt in range(2):
            left = end - time.time()
            if left < 5:
                return None, False, '', 'timeout'
            req = urllib.request.Request(f'https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/{model}', data=body, method='POST',
                                         headers={'Content-Type': ctype, 'Authorization': f'Bearer {tok}', 'User-Agent': 'istwins'})
            try:
                with urllib.request.urlopen(req, timeout=min(90, left)) as r:
                    data = json.load(r)
                res = data.get('result') or data
                if res.get('image'):
                    jpg, land = to_jpeg(base64.b64decode(res['image'].split(',')[-1]))
                    print(f'[사진] {model}')
                    return jpg, land, model, ''
                print(f'[사진 안 나옴] {model}')
                why = 'error'
                break
            except urllib.error.HTTPError as e:
                msg = e.read().decode(errors='replace')
                low = msg.lower()
                codes = re.findall(r'"code"\s*:\s*(\d+)', msg)
                print(f'[사진 실패] {model}: HTTP {e.code} · 코드 {",".join(codes) or "?"}')
                if e.code in (401, 403) or '7003' in codes:       # 토큰·계정 ID 가 틀림 → 다른 모델도 소용없음
                    return None, False, '', 'cfkey'
                if e.code == 429 and ('3036' in codes or 'daily' in low or 'neurons' in low):
                    return None, False, '', 'cflimit'
                if (e.code >= 500 or e.code == 429) and attempt == 0:
                    time.sleep(6)
                    continue
                why = 'blocked' if 'flagged' in low or 'nsfw' in low else 'model' if e.code == 404 else 'error'
                break
            except Exception as e:
                print(f'[사진 실패] {model}: {type(e).__name__}')
                why = 'timeout' if isinstance(e, TimeoutError) else 'error'
                break
    return None, False, '', why


def make_image(cfg, ic, kind, desc):
    cf = [m for m in ic['models'] if m.startswith('@cf/')]
    other = [m for m in ic['models'] if not m.startswith('@cf/')]
    out = (None, False, '', 'model')
    if cf:
        out = make_cf(cfg, ic, kind, desc, cf)
    if not out[0] and other:
        out = make_gemini_image(cfg, dict(ic, models=other), kind, desc)
    return out


def make_gemini_image(cfg, ic, kind, desc):
    """→ (jpeg 바이트, 가로 사진인지, 모델, '') 또는 (None, False, '', 이유). 실패해도 답장은 그대로 감"""
    refs = []
    if kind == '셀카':
        for p in ic['refs']:
            try:
                refs.append(read_image(p))
            except Exception as e:
                print(f'[참고 사진 못 읽음] {type(e).__name__}')
    parts = [{'inlineData': {'mimeType': 'image/jpeg', 'data': d}} for d in refs]
    parts.append({'text': image_prompt(cfg, ic, kind, desc, refs)})
    ratio = {'aspectRatio': '3:4'}
    shapes = [{'imageConfig': ratio}, {'responseFormat': {'image': ratio}}, {}]     # 모델마다 받는 이름이 달라서 차례로
    end = time.time() + IMAGE_SECONDS
    why = 'error'
    for model in ic['models']:
        skip = False
        for name, key in api_keys():
            shape = tries = 0
            while not skip:
                left = end - time.time()
                if left < 5:
                    return None, False, '', 'timeout'
                body = {'contents': [{'role': 'user', 'parts': parts}],
                        'generationConfig': {'responseModalities': ['TEXT', 'IMAGE'], **shapes[shape]}}
                req = urllib.request.Request(
                    f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent',
                    data=json.dumps(body).encode(), method='POST',
                    headers={'Content-Type': 'application/json', 'x-goog-api-key': key})
                try:
                    with urllib.request.urlopen(req, timeout=min(120, left)) as r:
                        data = json.load(r)
                    cand = (data.get('candidates') or [{}])[0]
                    for part in (cand.get('content') or {}).get('parts') or []:
                        d = part.get('inlineData') or part.get('inline_data')
                        if d and d.get('data') and not part.get('thought'):
                            jpg, land = to_jpeg(base64.b64decode(d['data']))
                            print(f'[사진] {model} · {name}')
                            return jpg, land, model, ''
                    print(f'[사진 안 나옴] {model}: {cand.get("finishReason") or (data.get("promptFeedback") or {}).get("blockReason")}')
                    why = 'blocked'
                    skip = True
                except urllib.error.HTTPError as e:
                    msg = e.read().decode(errors='replace')
                    print(f'[사진 실패] {model} · {name}: HTTP {e.code}')
                    low = msg.lower()
                    if e.code == 400 and 'api key' not in low and 'billed' not in low and 'billing' not in low:
                        if 'unknown name' in low and shape < 2:
                            shape += 1
                            continue
                        why, skip = 'error', True
                    elif e.code == 404:
                        why, skip = 'model', True
                    elif e.code in (500, 503) and tries == 0:
                        tries = 1
                        time.sleep(5)
                        continue
                    elif e.code in (400, 401, 402, 403, 429):
                        why = 'billing'         # 무료 키는 한도 0 으로 429 가 옴
                    else:
                        why = 'error'
                    break
                except Exception as e:
                    print(f'[사진 실패] {model} · {name}: {type(e).__name__}')
                    why = 'error'
                    break
            if skip:
                break
    return None, False, '', why


def photos_today(store):
    day = now().strftime('%Y-%m-%d')
    return sum(1 for r in store['chat'] if r['from'] == 'ai' and r.get('img') and r['at'][:10] == day)


def attach_photo(rows, cfg, ic):
    """답장 속 (사진: …)/(셀카: …) 하나를 진짜 사진으로 바꿈. → 저장할 파일 {경로: base64}"""
    for r in rows:
        m = PHOTO.fullmatch(r['text'])
        if not m:
            continue
        kind = '셀카' if m.group(1) == '셀카' or m.group(2).strip().startswith('셀카') else '사진'
        jpg, land, model, why = make_image(cfg, ic, kind, m.group(2).strip())
        if not jpg:
            r['img_err'] = why
            return {}
        p = f"data/images/chat/{int(time.time() * 1000)}_{os.urandom(3).hex()}.enc"
        r.update(text='', img=p, land=land, cap=f'{m.group(1)}: {m.group(2).strip()}', img_model=model)
        return {p: base64.b64encode(jpg).decode()}
    return {}


# ---------------------------------------------------------------- 저장소 읽기
def load_store():
    s = load(STORE, {}) or {}
    s.setdefault('chat', [])
    s.setdefault('letters', {})
    s.setdefault('memory', {'summary': '', 'upto': ''})
    OOC[:] = [m.strip() for r in s['chat'] if r.get('from') == 'me'
              for m in OOC_RE.findall(str(r.get('text') or '')) if m.strip()]
    view = []                       # AI 에게 보여 줄 땐 OOC 를 뺀 대화 (지시만 있던 메시지는 없는 걸로)
    for r in s['chat']:
        t = re.sub(r'[ \t]{2,}', ' ', OOC_RE.sub(' ', str(r.get('text') or ''))).strip()
        if r.get('from') == 'me' and not t and not r.get('img'):
            continue
        view.append(dict(r, text=t))
    s['view'] = view
    return s


def who(cfg, r):
    return C(cfg, 'ai_name') if r['from'] == 'ai' else C(cfg, 'user_name')


def history(store, cfg, n=None, days=None):
    n = n or int(C(cfg, 'history'))
    days = days if days is not None else float(C(cfg, 'history_days'))
    cut = (now() - timedelta(days=days)).isoformat()
    rows = [r for r in store['view'] if r['at'] >= cut][-n:]
    if not rows:                    # 며칠 쉬었다 와도 마지막 몇 마디는 보이게
        rows = store['view'][-6:]

    def line(r):
        t = f"[{r['at'][5:16].replace('T', ' ')}] {who(cfg, r)}: "
        if r.get('img'):
            return t + f"(사진을 보냄{' — 아래 첨부' if r.get('_new') else ''}{' — ' + r['cap'] if r.get('cap') else ''}) {r.get('text') or ''}".rstrip()
        return t + r['text']
    return '\n'.join(line(r) for r in rows)


def memory(store):
    return store['memory'].get('summary') or '(아직 없음)'


# ---------------------------------------------------------------- 답을 말풍선으로
PHOTO = re.compile(r'\(\s*(사진|셀카)\s*[:：]\s*([^()]+?)\s*\)')
PHOTO_RULE = ('- 아주 가끔(대화 여러 번에 한 번 정도), 상황에 어울릴 때만 사진을 보낼 수 있어. '
              '그때는 말풍선 하나를 통째로 (사진: 무엇을 찍은 사진인지 짧은 설명) 형식으로 써. 괄호는 사진에만 써.')
PHOTO_ON_RULE = ('- 네가 보내는 사진은 실제 사진으로 만들어져서 전송돼. 한 번에 한 장만.\n'
                 '- 네 모습이 나오는 사진은 (사진: …) 대신 (셀카: …) 로 써. 풍경·음식·물건은 그대로 (사진: …).\n'
                 '- 설명에는 장소, 구도, 빛, 셀카라면 옷차림과 표정까지 한 문장으로 구체적으로 써. 설명 안에 괄호는 쓰지 마.\n'
                 '- 셀카는 얼굴이 크게 나오는 가까운 구도로, 표정은 활짝 웃기보다 무심하거나 나른하게, 빛은 은은하게 써. 얼굴 생김새는 설명하지 마.\n'
                 '- {user}이(가) 사진이나 셀카를 보내 달라고 하면 위 빈도와 상관없이 보내 줘.')
PHOTO_OFF_TODAY = '- 오늘은 사진을 더 보낼 수 없어. (사진: …), (셀카: …) 를 쓰지 말고, 부탁받으면 자연스럽게 다음에 보내겠다고 해.'
SENT_END = re.compile(r'(?<=[.!?…~])\s+(?=\S)')


def clean(text, keep_paren=False):
    text = re.sub(r'\*[^*\n]+\*', '', text)
    lines = []
    for l in text.split('\n'):
        t = l.strip()
        if not keep_paren and re.fullmatch(r'\([^()]*\)', t) and not PHOTO.fullmatch(t):
            continue
        t = re.sub(r'^\[[0-9: \-]+\]\s*', '', t)                      # [11-28 14:30] 같은 시각 표시
        lines.append(t)
    return '\n'.join(lines).strip()


def bubbles(cfg, text):
    limit = int(C(cfg, 'max_bubbles'))
    name = re.escape(C(cfg, 'ai_name'))
    tr = bool(C(cfg, 'translate'))
    text = PHOTO.sub(lambda m: f'\n({m.group(1)}: {m.group(2).strip()})\n', clean(text, keep_paren=tr))
    parts = []
    for p in re.split(r'\n+', text):
        p = re.sub(rf'^{name}\s*[:：]\s*', '', p.strip()).strip().strip('"“”').strip()
        if not p:
            continue
        # 번역 모드: 괄호 한 줄은 바로 앞 영어 말풍선에 붙임 → "Hi!\n(안녕!)"
        if tr and parts and re.fullmatch(r'\([^()]*\)', p) and not PHOTO.fullmatch(p) and not PHOTO.fullmatch(parts[-1]):
            parts[-1] += '\n' + p
        else:
            parts.append(p)
    if C(cfg, 'one_sentence') and not tr:      # 말풍선 하나에 한 문장 (번역 모드에선 짝이 깨지므로 안 함)
        out = []
        for p in parts:
            out += [p] if PHOTO.fullmatch(p) else [x.strip() for x in SENT_END.split(p) if x.strip()]
        parts = out
    while len(parts) > limit:       # 넘치면 뒤에서부터 옆 말풍선과 합침 (말이 잘리지 않게, 사진은 따로)
        i = next((i for i in range(len(parts) - 1, 0, -1)
                  if not PHOTO.fullmatch(parts[i]) and not PHOTO.fullmatch(parts[i - 1])), None)
        if i is None:
            parts = parts[:limit]
            break
        parts[i - 1:i + 1] = [parts[i - 1] + ('\n' if tr else ' ') + parts[i]]
    return parts or ['…']


# ---------------------------------------------------------------- 내 메시지에 답장
def new_photos(store, pending):
    out = []
    for r in store['view']:
        if r.get('img') and r['id'] in pending:
            r['_new'] = True
            try:
                with open(path(r['img']), encoding='utf-8') as f:
                    out.append(('image/jpeg', base64.b64encode(unseal(f.read())).decode()))
            except OSError:
                print('[사진 못 읽음]')
    return out[-3:]


def make_chat(store, cfg):
    upto = store.get('answered_upto') or ''
    pending = [r for r in store['view'] if r['from'] == 'me' and r['at'] > upto]
    if not pending:
        print('답할 메시지가 없어요.')
        return None
    t = now()
    day = t.strftime('%Y-%m-%d')
    today = len({r['at'] for r in store['chat'] if r['from'] == 'ai' and r['at'][:10] == day})
    if today >= int(C(cfg, 'max_chat_replies_per_day')):
        print('오늘 답장 한도를 넘었어요.')
        return None
    imgs = new_photos(store, {r['id'] for r in pending})
    u = C(cfg, 'user_name')
    prompt = (fix_josa(f"지금은 {date_label(day)} {t.strftime('%H:%M')}. {u}이(가) 메시지를 보냈어. 이어서 답장해.\n\n") +
              f"# 기억 (지금까지 알게 된 것)\n{memory(store)}\n\n"
              f"# 최근 편지\n{clip((store['letters'].get(max(store['letters'] or [''])) or {}).get('body'), 400) or '(없음)'}\n\n"
              f"# 대화 (마지막이 방금 온 메시지)\n{history(store, cfg)}\n\n"
              f"# 쓰는 법\n{names(cfg, P(cfg, 'chat', '짧은 말풍선 1~3개. 메신저처럼 자연스럽게.'))}\n"
              f"- 말풍선마다 줄을 바꿔. 메시지 본문만, 최대 {C(cfg, 'max_bubbles')}줄.\n"
              f"{names(cfg, P(cfg, 'photo', PHOTO_RULE))}")
    ic = image_cfg(cfg)
    if ic['on']:
        can = photos_today(store) < ic['per_day']
        prompt += '\n' + names(cfg, PHOTO_ON_RULE if can else PHOTO_OFF_TODAY)
    if imgs:
        prompt += fix_josa(f'\n- {u}이(가) 사진을 보냈어 (첨부). 사진을 직접 보고 그 내용에 맞게 반응해.')
    text, model = gemini(models(cfg, 'light'), system_prompt(cfg), prompt, temperature=float(C(cfg, 'temperature')),
                         think_level=think(cfg, 'chat'), images=imgs)
    at = stamp()
    patch = {'chat': [{'id': new_id('a'), 'from': 'ai', 'text': b, 'at': at, 'model': model} for b in bubbles(cfg, text)],
             'answered_upto': max(r['at'] for r in pending)}
    if ic['on'] and can:
        files = attach_photo(patch['chat'], cfg, ic)
        if files:
            patch['files'] = files
    mem = make_memory(store, cfg, extra_chat=patch['chat'])
    if mem:
        patch['memory'] = mem
    return patch


# ---------------------------------------------------------------- 편지 · 답글
def make_letter(store, cfg, day, force):
    if day in store['letters'] and not force:
        print('오늘 편지는 이미 있어요.')
        return None
    u = C(cfg, 'user_name')
    prev = sorted(k for k in store['letters'] if k < day)[-1:]
    prompt = (f"오늘은 {date_label(day)}. 하루를 마무리하며 {u}에게 오늘의 편지를 써 줘.\n\n"
              f"# 기억\n{memory(store)}\n\n"
              f"# 지난 편지 (같은 말 되풀이하지 않기)\n{''.join(clip(store['letters'][k]['body'], 500) for k in prev) or '(없음)'}\n\n"
              f"# 오늘 주고받은 메시지\n{history(store, cfg, n=40, days=1) or '(없음)'}\n\n"
              f"# 쓰는 법\n{names(cfg, P(cfg, 'letter', '손편지. 500~900자. 오늘 나눈 이야기를 떠올리며.'))}\n- 편지 본문만 출력.")
    body, model = gemini(models(cfg, 'main'), system_prompt(cfg), prompt, max_tokens=8192,
                         temperature=float(C(cfg, 'temperature')), think_level=think(cfg, 'letter'))
    body = re.sub(r'\*[^*\n]+\*', '', body).strip()
    patch = {'letter': {'date': day, 'body': body, 'at': stamp(), 'model': model, 'replies': []}, 'force': force}
    mem = make_memory(store, cfg, letter=(day, body))
    if mem:
        patch['memory'] = mem
    return patch


def make_reply(store, cfg, day):
    lt = store['letters'].get(day)
    if not lt:
        sys.exit('그 날 편지가 없어요.')
    reps = lt.get('replies') or []
    if not reps or reps[-1]['from'] != 'me':
        print('답할 답장이 없어요.')
        return None
    if sum(1 for r in reps if r['from'] == 'ai') >= int(C(cfg, 'max_letter_replies')):
        print('이 편지에는 답글을 더 달지 않아요.')
        return None
    thread = '\n'.join(f"{who(cfg, r)}: {r['text']}" for r in reps)
    prompt = (fix_josa(f"{date_label(day)}에 네가 쓴 편지와, {C(cfg, 'user_name')}이(가) 거기에 단 답장이야. 마지막 답장에 답글을 써.\n\n") +
              f"# 네 편지\n{lt['body']}\n\n# 답장\n{thread}\n\n"
              f"# 쓰는 법\n{names(cfg, P(cfg, 'reply', '짧은 추신. 2~5문장.'))}\n- 본문만.")
    text, model = gemini(models(cfg, 'light'), system_prompt(cfg), prompt,
                         temperature=float(C(cfg, 'temperature')), think_level=think(cfg, 'letter'))
    text = re.sub(r'\*[^*\n]+\*', '', text).strip()
    return {'reply': {'date': day, 'item': {'id': new_id('r'), 'from': 'ai', 'text': text, 'at': stamp(), 'model': model}}}


# ---------------------------------------------------------------- 기억 (메시지 N개마다 · 편지 쓸 때 · 버튼)
def make_memory(store, cfg, extra_chat=(), letter=None, force=False):
    m = store['memory']
    upto = m.get('upto') or ''
    rows = [r for r in store['view'] if r['at'] > upto] + list(extra_chat)
    if not force and len(rows) < int(C(cfg, 'memory_every')) and not letter:
        return None
    if not rows and not letter:
        return None
    convo = '\n'.join(f"[{r['at'][5:16].replace('T', ' ')}] {who(cfg, r)}: {r.get('text') or '(' + (r.get('cap') or '사진') + ')'}" for r in rows[-200:])
    lt = f"\n\n# 오늘 쓴 편지\n{letter[1]}" if letter else ''
    u, a = C(cfg, 'user_name'), C(cfg, 'ai_name')
    prompt = (fix_josa(f"아래는 기존 기억과 그 뒤로 나눈 대화야. {a}이(가) {u}와(과) 대화할 때 참고할 기억을 ") +
              f"{C(cfg, 'memory_chars')}자 안쪽으로 다시 정리해 줘.\n"
              f"- {u}에 대해 새로 알게 된 사실, 요즘 상태, 약속·앞으로 있을 일(날짜 포함), 둘 사이에 있었던 중요한 일 위주.\n"
              "- 오래되고 덜 중요한 건 과감히 빼. 기존 기억에 사람이 직접 고친 내용은 존중해.\n"
              "- 짧은 문장 목록으로, 대화에 실제로 나온 것만. 지어내지 마.\n\n"
              f"# 기존 기억\n{m.get('summary') or '(없음)'}\n\n# 새 대화\n{convo or '(없음)'}{lt}")
    try:
        summary, _ = gemini(models(cfg, 'light'), '너는 대화 기록을 간결하게 정리하는 비서야.', prompt, temperature=0.3, think_level='low')
    except SystemExit:
        print('[기억 정리 건너뜀]')
        return None
    last = max([r['at'] for r in rows] or [upto])
    return {'summary': summary.strip(), 'upto': last, 'at': stamp()}


# ---------------------------------------------------------------- 결과 덧붙이기
def archive(chat):
    month = now().strftime('%Y-%m')
    by = {}
    for r in chat:
        if r['at'][:7] < month:
            by.setdefault(r['at'][:7], []).append(r)
    for mth, rows in by.items():
        f = f'{ARCHIVE}chat-{mth}.json'
        old = load(f, None) or {'month': mth, 'chat': []}
        have = {x.get('id'): x for x in old['chat']}
        changed = not os.path.exists(path(f))
        for r in rows:
            if have.get(r['id']) != r:
                have[r['id']] = r
                changed = True
        if changed:
            write(f, {'month': mth, 'chat': sorted(have.values(), key=lambda x: x.get('at', ''))})


def apply(store, patch):
    store.pop('view', None)
    for p, d in (patch.get('files') or {}).items():      # 만든 사진 (암호화해서 저장)
        os.makedirs(os.path.dirname(path(p)), exist_ok=True)
        with open(path(p), 'w', encoding='utf-8') as f:
            f.write(seal(base64.b64decode(d)))
    ids = {r.get('id') for r in store['chat']}
    for r in patch.get('chat') or []:
        if r['id'] not in ids:
            store['chat'].append(r)
    if patch.get('answered_upto') and patch['answered_upto'] > (store.get('answered_upto') or ''):
        store['answered_upto'] = patch['answered_upto']
    lt = patch.get('letter')
    if lt and (lt['date'] not in store['letters'] or patch.get('force')):
        store['letters'][lt['date']] = lt
    rp = patch.get('reply')
    if rp and rp['date'] in store['letters']:
        reps = store['letters'][rp['date']].setdefault('replies', [])
        if rp['item']['id'] not in {x.get('id') for x in reps}:
            reps.append(rp['item'])
    if patch.get('memory'):
        old = store.get('memory') or {}
        if old.get('summary'):
            log = store.setdefault('memory_log', [])
            if not any(x.get('summary') == old['summary'] for x in log):
                log.append(old)
            store['memory_log'] = log[-40:]
        store['memory'] = patch['memory']
    archive(store['chat'])                       # 지난달까지 대화는 월별 기록으로 (지워지기 전에)
    cut = (now() - timedelta(days=KEEP_DAYS)).strftime('%Y-%m-%d')
    store['chat'] = sorted((r for r in store['chat'] if r['at'][:10] >= cut), key=lambda r: r['at'])
    store['updated_at'] = stamp()
    return store


def main():
    global TZ
    ap = argparse.ArgumentParser()
    ap.add_argument('mode', choices=['chat', 'letter', 'reply', 'memory', 'apply'])
    ap.add_argument('patch', nargs='?')
    ap.add_argument('--date', default='')
    ap.add_argument('--force', action='store_true')
    ap.add_argument('--out')
    a = ap.parse_args()
    cfg = load(CONFIG, None) or {}
    try:
        TZ = ZoneInfo(C(cfg, 'timezone'))
    except Exception:
        pass
    if a.mode == 'apply':
        try:
            with open(a.patch, encoding='utf-8') as f:
                patch = json.load(f)
        except (OSError, TypeError):
            print('덧붙일 결과가 없어요.')
            return
        write(STORE, apply(load_store(), patch))
        print('저장했어요.')
        return
    if not cfg:
        sys.exit(f'{CONFIG} 를 읽지 못했어요. 사이트 설정에서 먼저 저장해 주세요.')
    store = load_store()
    if a.mode == 'chat':
        patch = make_chat(store, cfg)
    elif a.mode == 'letter':
        patch = make_letter(store, cfg, a.date or letter_day(), a.force)
    elif a.mode == 'reply':
        patch = make_reply(store, cfg, a.date or letter_day())
    else:
        mem = make_memory(store, cfg, force=True)
        patch = {'memory': mem} if mem else None
    if patch and a.out:
        write_plain(a.out, patch)
        print('만들었어요.')


if __name__ == '__main__':
    main()
