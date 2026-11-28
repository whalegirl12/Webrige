"""Read and edit copies of PDF and PowerPoint documents in a task directory."""

import json
from pathlib import Path, PurePosixPath
import posixpath
import shutil
import sys
import tempfile
from xml.dom import minidom
from zipfile import ZipFile, ZIP_DEFLATED

A = 'http://schemas.openxmlformats.org/drawingml/2006/main'
P = 'http://schemas.openxmlformats.org/presentationml/2006/main'
R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'


def pages(value, total, limit=100):
    if not isinstance(value, list) or not value or len(value) > limit or any(
            type(page) is not int or not 1 <= page <= total for page in value):
        raise ValueError('页码无效。')
    return [page - 1 for page in value]


def slide_order(archive):
    def xml(name):
        if archive.getinfo(name).file_size > 5 * 1024 * 1024:
            raise ValueError('幻灯片 XML 过大。')
        return minidom.parseString(archive.read(name))

    listing = xml('ppt/presentation.xml')
    relations = xml('ppt/_rels/presentation.xml.rels')
    lookup = {node.getAttribute('Id'): node.getAttribute('Target') for node in relations.documentElement.childNodes
              if node.nodeType == node.ELEMENT_NODE and node.getAttribute('TargetMode') != 'External'}
    result = []
    for entry in listing.getElementsByTagNameNS(P, 'sldId'):
        link = lookup[entry.getAttributeNS(R, 'id')]
        target = link.lstrip('/') if link.startswith('/') else posixpath.normpath('ppt/' + link)
        if not target.startswith('ppt/slides/') or PurePosixPath(target).suffix != '.xml':
            raise ValueError('幻灯片结构无法识别。')
        result.append(target)
    return result, xml


def read_text(node):
    return ''.join(child.data for child in node.childNodes if child.nodeType == child.TEXT_NODE)


def replace_text(nodes, old, new):
    values = [read_text(node) for node in nodes]
    text = ''.join(values)
    index = text.find(old)
    if index == -1 or text.count(old) != 1:
        return False
    end = index + len(old)
    offset = 0
    for node, value in zip(nodes, values):
        right = offset + len(value)
        if right > index and offset < end:
            prefix = value[:index - offset] + new if offset <= index else ''
            suffix = value[max(0, end - offset):] if end <= right else ''
            for child in list(node.childNodes):
                node.removeChild(child)
            node.appendChild(node.ownerDocument.createTextNode(prefix + suffix))
        offset = right
    return True


def presentation(source, args, output):
    with ZipFile(source) as archive:
        entries = archive.infolist()
        if len(entries) > 8000 or len({entry.filename for entry in entries}) != len(entries) or sum(
                entry.file_size for entry in entries) > 512 * 1024 * 1024:
            raise ValueError('演示文稿结构或解包大小超出限制。')
        order, load = slide_order(archive)
        selected = pages(args.get('pages') or list(range(1, min(10, len(order)) + 1)), len(order), 30)
        operation = args.get('operation')
        if operation == 'read':
            blocks = []
            for index in selected:
                slide = load(order[index])
                lines = [''.join(read_text(t) for t in p.getElementsByTagNameNS(A, 't'))
                         for p in slide.getElementsByTagNameNS(A, 'p')]
                blocks.append(f'第 {index + 1} 页\n' + '\n'.join(line for line in lines if line))
            return f'共 {len(order)} 页\n' + '\n\n'.join(blocks)[:9000]
        if operation != 'replace_text' or len(selected) != 1:
            raise ValueError('修改 PPTX 时请指定一页及一段要替换的文字。')
        old, new = args.get('find'), args.get('replace')
        if not isinstance(old, str) or not isinstance(new, str) or not 0 < len(old) <= 400 or len(new) > 800:
            raise ValueError('替换文字无效。')
        part = order[selected[0]]
        slide = load(part)
        candidates = [p.getElementsByTagNameNS(A, 't') for p in slide.getElementsByTagNameNS(A, 'p')]
        exact = [group for group in candidates if old in ''.join(read_text(node) for node in group)]
        if len(exact) != 1 or not replace_text(exact[0], old, new):
            raise ValueError('该页没有唯一匹配的文字，请指定完整文本。')
        with ZipFile(output, 'w', ZIP_DEFLATED) as revised:
            for entry in entries:
                if entry.filename == part:
                    revised.writestr(entry, slide.toxml(encoding='utf-8'))
                else:
                    with archive.open(entry) as src, revised.open(entry, 'w') as dst:
                        shutil.copyfileobj(src, dst)
    return '已替换指定幻灯片的文字。'


def pdf(source, args, output):
    wheel = Path(__file__).with_name('libraries') / 'pypdf-7.2.0-py3-none-any.whl'
    if wheel.is_file() and str(wheel) not in sys.path:
        sys.path.insert(0, str(wheel))
    from pypdf import PdfReader, PdfWriter

    with source.open('rb') as stream:
        reader = PdfReader(stream)
        operation = args.get('operation')
        if operation == 'read':
            chosen = pages(args.get('pages') or list(range(1, min(5, len(reader.pages)) + 1)), len(reader.pages), 20)
            content = [f'第 {index + 1} 页\n' + ((reader.pages[index].extract_text() or '').strip()
                       or '本页没有可提取的文字，可能需要 OCR。') for index in chosen]
            return f'共 {len(reader.pages)} 页\n' + '\n\n'.join(content)[:9000]
        writer = PdfWriter()
        if operation == 'keep_pages':
            for index in pages(args.get('pages'), len(reader.pages)):
                writer.add_page(reader.pages[index])
        elif operation == 'fill_fields':
            fields = args.get('fields')
            available = reader.get_fields() or {}
            if not fields or not isinstance(fields, dict) or not all(
                    key in available and isinstance(value, str) and len(value) <= 1000
                    for key, value in fields.items()):
                raise ValueError('填写的字段无法与 PDF 表单对应。')
            writer.append(reader)
            writer.update_page_form_field_values(None, fields, auto_regenerate=False)
        else:
            raise ValueError('PDF 工具支持读取文字、选页另存和填写表单。')
        writer.write(output)
    return '已修改 PDF，原附件已保留。'


def operate(source, arguments, directory):
    source = Path(source)
    handler = {'.pdf': pdf, '.pptx': presentation}.get(source.suffix.lower())
    if not handler:
        raise ValueError('文档工具目前支持 PDF 和 PPTX。')
    if arguments.get('operation') == 'read':
        return {'message': handler(source, arguments, None)}
    destination = Path(directory) / (source.stem[:100] + '-修改版' + source.suffix.lower())
    if destination.exists():
        raise ValueError('本轮已有同名成果，请先回传已生成的版本。')
    with tempfile.NamedTemporaryFile(dir=directory, suffix=source.suffix, delete=False) as handle:
        pending = Path(handle.name)
    try:
        message = handler(source, arguments, pending)
        pending.rename(destination)
    finally:
        pending.unlink(missing_ok=True)
    return {'message': message, 'path': str(destination)}


if __name__ == '__main__':
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    request = json.load(sys.stdin)
    try:
        result = operate(request['path'], request['arguments'], request['output'])
        print(json.dumps({'ok': True, **result}, ensure_ascii=False))
    except (TypeError, ValueError) as error:
        print(json.dumps({'ok': False, 'message': str(error)}, ensure_ascii=False))
    except Exception:
        print(json.dumps({'ok': False, 'message': '无法解析这个 PDF 或 PPTX 文件。'}, ensure_ascii=False))
