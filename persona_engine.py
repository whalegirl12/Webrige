"""Run the original persona implementation against Webrige conversation data."""

import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent


def compose(settings, state, row, owner, notes, count, group_title=''):
    config = settings.get('persona') or {}
    message = {'text': row['text'], 'senderName': row['sender'],
               'chatType': 'group' if row['chat'].endswith('@chatroom') else 'private',
               'isMaster': owner, 'chatTitle': group_title}
    payload = {'persona': config, 'state': str(state), 'message': message,
               'notes': [notes] if notes else [], 'count': count}
    program = ROOT / 'persona-runtime' / 'node.exe'
    if not program.is_file():
        raise FileNotFoundError('人设运行时缺失，请重新安装 Webrige。')
    result = subprocess.run([str(program), str(ROOT / 'persona-runtime' / 'persona.cjs')],
                            input=json.dumps(payload, ensure_ascii=False), capture_output=True,
                            encoding='utf-8', check=True, timeout=10,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    return json.loads(result.stdout)
