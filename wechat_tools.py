"""Publish Webrige's scoped actions to an engine through MCP stdio."""

import json
import os
import sys
from urllib.request import Request, urlopen


def definition(name, description, field, detail):
    return {'name': name, 'description': description,
            'inputSchema': {'type': 'object', 'properties': {field: {'type': 'string', 'description': detail}},
                            'required': [field], 'additionalProperties': False}}


TOOLS = [
    {'name': 'pat', 'description': '按当前私聊联系人明确提出的请求，在当前微信私聊拍对方一下。',
     'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False}},
    {'name': 'computer_info', 'description': '读取 Webrige 所在这台 Windows 电脑的实际 CPU 型号。只在用户询问 CPU 或处理器型号时调用。',
     'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False}},
    definition('ocr', '用本机 Windows OCR 识别本轮微信图片上的文字。', 'path', '本轮微信图片附件的路径'),
    definition('send_file', '在用户明确要求时向当前微信会话发回成果或本轮收到的原附件。', 'path', '本轮输出文件或原附件的路径'),
    definition('publish_moment', '按已绑定本人账号的明确指令发表一条微信朋友圈文字。', 'text', '8 至 120 个字的朋友圈正文'),
    {'name': 'document', 'description': '读取当前任务的微信 PDF/PPTX 附件，或在任务输出目录另存修改副本。',
     'inputSchema': {'type': 'object', 'properties': {
         'path': {'type': 'string', 'description': '当前微信附件的文件路径'},
         'operation': {'type': 'string', 'enum': ['read', 'replace_text', 'keep_pages', 'fill_fields']},
         'pages': {'type': 'array', 'items': {'type': 'integer'}, 'description': '从 1 开始的页码'},
         'find': {'type': 'string', 'description': '需要替换的原文字，适用于 PPTX'},
         'replace': {'type': 'string', 'description': '替换值，适用于 PPTX'},
         'fields': {'type': 'object', 'additionalProperties': {'type': 'string'}, 'description': 'PDF 表单的字段名和值'},
     }, 'required': ['path', 'operation'], 'additionalProperties': False}},
]
ATTACHMENT_TOOLS = frozenset({'ocr', 'document', 'send_file'})


def handle(method, params, environment=None):
    if method == 'initialize':
        return {'protocolVersion': '2024-11-05', 'serverInfo': {'name': 'webrige-wechat', 'version': '0.5.5'},
                'capabilities': {'tools': {}}}
    if method == 'ping':
        return {}
    if method == 'tools/list':
        environment = os.environ if environment is None else environment
        return {'tools': [tool for tool in TOOLS
                          if environment.get('WEBRIGE_TOOL_SCOPE', 'owner') == 'owner'
                          or tool['name'] in ATTACHMENT_TOOLS]}
    if method != 'tools/call':
        raise KeyError(method)
    environment = os.environ if environment is None else environment
    request = Request(environment['WEBRIGE_TOOL_URL'],
                      data=json.dumps(params, ensure_ascii=False).encode('utf-8'),
                      headers={'Content-Type': 'application/json', 'x-whale-bridge': '1',
                               'x-bot-token': environment['WEBRIGE_TOOL_TOKEN']})
    try:
        with urlopen(request, timeout=125) as stream:
            reply = json.load(stream)
    except (OSError, ValueError):
        reply = {'message': '桥接工具响应中断，请核对微信发送记录。', 'ok': False}
    return {'content': [{'type': 'text', 'text': reply['message']}], 'isError': not reply.get('ok')}


if __name__ == '__main__':
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    for line in sys.stdin:
        try:
            frame = json.loads(line)
            if not isinstance(frame, dict) or 'id' not in frame:
                continue
            response = {'jsonrpc': '2.0', 'id': frame['id']}
            try:
                response['result'] = handle(frame.get('method'), frame.get('params') or {})
            except KeyError:
                response['error'] = {'code': -32601, 'message': 'Method not found'}
            print(json.dumps(response, ensure_ascii=False), flush=True)
        except ValueError:
            continue
