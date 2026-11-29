"""Recognize text in one local image using the packaged Windows OCR adapter."""

import json
from pathlib import Path
import sys


def recognize(path):
    from PIL import Image, ImageOps

    sys.path.insert(0, str(Path(__file__).with_name('bridge')))
    from moments_ocr import MomentsOCRError, MomentsOCR

    try:
        with Image.open(path) as source:
            if source.width * source.height > 40_000_000:
                return {'ok': False, 'message': '图片分辨率过大，Windows OCR 未处理。'}
            image = ImageOps.exif_transpose(source).convert('RGB')
            image.thumbnail((3800, 3800))
            lines = MomentsOCR.recognize(image, compact=False)
    except (ImportError, MomentsOCRError):
        return {'ok': False, 'message': 'Windows OCR 未能启动或识别。请检查 Windows 是否安装了对应的 OCR 语言。'}
    except (OSError, ValueError, Image.DecompressionBombError):
        return {'ok': False, 'message': '图片文件无法读取。'}
    text = '\n'.join(line[0] for line in lines)
    return {'ok': True, 'message': text[:5000] or 'Windows OCR 未识别到可读文字。'}


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    print(json.dumps(recognize(Path(sys.argv[1])), ensure_ascii=False))
