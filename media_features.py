"""Media preferences shared by the chat kernel and the existing WeChat transports."""

import json
import os
from pathlib import Path
import random
import re
import tempfile


STICKER_TYPES = {'.png', '.jpg', '.jpeg', '.gif', '.webp'}
VOICE_REQUEST = re.compile(r'(?:(?:发|来|回复|说)(?:给我|一条|一段|一句|个|点)?\s*语音|用语音(?:回|说|讲))')
VOICE_NEGATIVE = re.compile(r'(?:别|不用|不要|取消).{0,10}语音|(?:只用|用)(?:文字|文本)')


def section(settings, name):
    value = settings.get(name)
    return value if isinstance(value, dict) else {}


def probability(value, default=0):
    try:
        return max(0, min(100, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def voice_config(settings):
    config = section(settings, 'voiceSend')
    provider = config.get('Provider', 'deepseek')
    if provider not in ('deepseek', 'breezeblue', 'minimax', 'siliconflow'):
        provider = 'deepseek'
    # These IDs match the defaults in the reused voice worker.
    defaults = {'deepseek': ('deepseek-tts', 'stella'), 'breezeblue': ('breeze-tts-2', 'voc_u3nxkd5578wc'),
                'minimax': ('speech-2.8-turbo', 'qiaopi_mengmei'),
                'siliconflow': ('FunAudioLLM/CosyVoice2-0.5B', 'FunAudioLLM/CosyVoice2-0.5B:claire')}
    return dict(config, Provider=provider, Enabled=config.get('Enabled') is True,
                Probability=probability(config.get('Probability')), Model=config.get('Model') or defaults[provider][0],
                Voice=config.get('Voice') or defaults[provider][1])


def sync_voice(state, settings):
    folder = state / 'transport' / 'data'
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder, delete=False) as output:
        json.dump(voice_config(settings), output, ensure_ascii=False)
    try:
        os.replace(output.name, folder / 'voice-send.json')
    finally:
        Path(output.name).unlink(missing_ok=True)


def choose_voice(settings, incoming, group, reply, rng=random.random):
    config = voice_config(settings)
    return (config['Enabled'] and config.get('Groups' if group else 'Private', True) is True
            and len(reply) <= 450 and not VOICE_NEGATIVE.search(incoming)
            and (bool(VOICE_REQUEST.search(incoming)) or rng() * 100 < config['Probability']))


def sticker_enabled(settings, group):
    config = section(settings, 'stickers')
    return config.get('enabled') is True and config.get('groups' if group else 'private', True) is True


def choose_sticker(state, settings, group, incoming, rng=random.random):
    if not sticker_enabled(settings, group):
        return ''
    config = section(settings, 'stickers')
    if '别发表情' in incoming or '不要发表情' in incoming:
        return ''
    if not re.search(r'(?:发|来)(?:一张|个|一个)?表情包', incoming) and rng() * 100 >= probability(config.get('chance')):
        return ''
    library = (state / 'stickers').resolve()
    category = config.get('category', '')
    if not isinstance(category, str) or any(char in category for char in '/\\:') or category in ('.', '..'):
        return ''
    try:
        folder = (library / category).resolve(strict=True)
        if not folder.is_relative_to(library):
            return ''
        pictures = []
        for entry in folder.glob('*' if category else '*/*'):
            if entry.suffix.lower() in STICKER_TYPES and not entry.is_symlink() and entry.is_file() and entry.resolve().is_relative_to(library):
                pictures.append(entry)
            if len(pictures) >= 500:
                break
        return str(random.choice(pictures)) if pictures else ''
    except (OSError, ValueError):
        return ''


def asr_runtime(state, settings):
    import os
    from urllib.parse import urlsplit

    config = section(settings, 'voiceAsr')
    provider = config.get('provider', 'deepseek')
    known = {'dashscope': 'https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation',
             'deepseek': 'https://api.deepseek.com/v1/tools/asr'}
    supplied = str(config.get('baseUrl') or '').strip()
    if provider == 'follow':
        provider = 'deepseek' if settings.get('engine', 'deepseek') == 'deepseek' else ''
        supplied = ''
    elif provider == 'auto':
        if not supplied:
            provider = 'deepseek'
        else:
            try:
                host = urlsplit(supplied).hostname
            except ValueError:
                host = ''
            provider = {'api.deepseek.com': 'deepseek', 'dashscope.aliyuncs.com': 'dashscope',
                        'dashscope-intl.aliyuncs.com': 'dashscope'}.get(host, '')
            if provider:
                supplied = known[provider].replace(urlsplit(known[provider]).hostname, host)
    endpoint = supplied if provider == 'custom' or config.get('provider') == 'auto' else known.get(provider, '')
    endpoint = endpoint or known.get(provider, '')
    try:
        parsed = urlsplit(endpoint)
        valid = ((parsed.scheme == 'https' or (parsed.scheme == 'http' and parsed.hostname in ('localhost', '127.0.0.1', '::1')))
                 and parsed.hostname and not (parsed.username or parsed.password or parsed.fragment))
    except ValueError:
        valid = False
    key = ''
    if config.get('enabled') is True and valid and provider in (*known, 'custom'):
        for identifier in dict.fromkeys((config.get('provider', provider), provider)):
            try:
                import win32crypt
                encrypted = (state / (identifier + '-asr.key')).read_bytes()
                key = win32crypt.CryptUnprotectData(encrypted, None, None, None, 0)[1].decode('utf-8')
                break
            except Exception:
                continue
        if not key and provider in known:
            key = os.environ.get('DEEPSEEK_API_KEY' if provider == 'deepseek' else 'DASHSCOPE_API_KEY', '')
    def bounded(name, default, minimum, maximum):
        try:
            return max(minimum, min(maximum, int(config.get(name, default))))
        except (TypeError, ValueError):
            return default
    return {'VOICE_ENABLED': config.get('enabled') is True and bool(valid and provider), 'VOICE_API_KEY': key,
            'VOICE_BASE_URL': endpoint, 'VOICE_TIMEOUT': bounded('timeout', 70, 1, 300),
            'VOICE_MAX_SECONDS': bounded('maxSeconds', 60, 1, 600), 'VOICE_PROVIDER': provider,
            'VOICE_MODEL': str(config.get('model') or ('qwen3-asr-flash' if provider == 'dashscope' else ''))}
