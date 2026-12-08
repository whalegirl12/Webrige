"""Select a session engine independently of persona, transport and delivery."""

from functools import partial

from acp_client import AcpError, Harness
from codex_client import Codex
from desktop_client import APPS, DesktopApp


ENGINES = {
    'deepseek': 'DeepSeek Harness',
    'codex': 'Codex',
    'doubao': '豆包 Windows 客户端',
    'workbuddy': 'WorkBuddy Windows 客户端',
}


class EngineRouter:
    def __init__(self, state, stopping, emit, permissions, tools, factories=None):
        self.factories = ({'deepseek': Harness, 'codex': Codex,
                           **{key: partial(DesktopApp, key=key) for key in APPS}}
                          if factories is None else factories)
        self.arguments = (state, stopping, emit, permissions)
        self.tools = tools
        self.current = None
        self.key = ''

    def engine(self, settings):
        key = settings.get('engine', 'deepseek')
        if not isinstance(key, str) or key not in self.factories:
            raise AcpError(f'{ENGINES.get(str(key), "所选引擎")} 的接入接口已预留，当前还没有启用。')
        if self.key != key:
            self.close()
            self.current = self.factories[key](*self.arguments, tools=self.tools)
            self.key = key
        return self.current

    def catalog(self, settings, system, selected=''):
        key = settings.get('engine', 'deepseek')
        if not isinstance(key, str) or key not in self.factories:
            label = ENGINES.get(str(key), '所选引擎')
            return {'models': [], 'reasoning': [], 'currentModel': '', 'currentReasoning': '',
                    'message': label + ' 接口已预留，当前未启用。'}
        return self.engine(settings).catalog(settings, system, selected)

    def workspace(self, settings):
        return self.engine(settings).workspace(settings)

    def prewarm(self, settings, system=''):
        """引擎空转预热：DSH/Codex 先把进程拉起来；桌面引擎没有常驻进程，不碰用户窗口。"""
        engine = self.engine(settings)
        warm = getattr(engine, 'prewarm', None)
        if warm is not None:
            warm(settings, system)

    def execute(self, settings, system, previous, remember, text, context, attachments=(), control=None):
        engine = self.engine(settings)
        key = self.key
        return engine.execute(settings, system, lambda stamp: previous(key + ':' + stamp),
                              lambda stamp, session: remember(key + ':' + stamp, session),
                              text, context, attachments=attachments, control=control)

    def close(self):
        current = self.current
        self.current, self.key = None, ''
        if current is not None:
            current.close()
