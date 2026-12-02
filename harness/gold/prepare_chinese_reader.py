"""为已冻结的标注材料生成中文展示副本，保持证据和评审身份不变。"""

import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
from zoneinfo import ZoneInfo

from harness.gold.prepare_round_a import render_page


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _check_source(source, manifest):
    for name, wanted in manifest['files_sha256'].items():
        path = source / name
        if (Path(name).is_absolute() or any(part in ('', '.', '..') for part in name.split('/'))
                or not path.resolve().is_relative_to(source)
                or any(parent.is_symlink() for parent in [path, *path.parents] if parent.is_relative_to(source))
                or digest(path) != wanted):
            raise ValueError(f'原始材料路径或校验值不符：{name}')


def build(source, translations_path, output):
    source, translations_path, output = (Path(p).resolve() for p in (source, translations_path, output))
    if output.exists():
        raise FileExistsError(f'拒绝覆盖已有目录：{output}')
    if output.is_relative_to(source):
        raise ValueError('中文展示目录不能位于原始材料目录内')
    original_manifest = json.loads((source / 'manifest.json').read_text())
    _check_source(source, original_manifest)
    materials = json.loads((source / 'materials.json').read_text())
    translations_bytes = translations_path.read_bytes()
    translations = json.loads(translations_bytes)
    if not isinstance(translations, list):
        raise ValueError('中文对照必须是列表')
    by_id = {}
    for row in translations:
        if (not isinstance(row, dict) or not isinstance(row.get('instance_id'), str)
                or row['instance_id'] in by_id
                or any(not isinstance(row.get(k), str) or not row[k].strip()
                       for k in ('title_zh', 'problem_statement_zh', 'source_problem_statement_sha256'))):
            raise ValueError('中文对照有重复用例或缺少必要字段')
        by_id[row['instance_id']] = row
    if set(by_id) != {case['instance_id'] for case in materials['cases']}:
        raise ValueError('中文对照与原始用例清单不同')
    for case in materials['cases']:
        expected = hashlib.sha256(case['task']['problem_statement'].encode('utf-8')).hexdigest()
        if by_id[case['instance_id']]['source_problem_statement_sha256'] != expected:
            raise ValueError(f'中文对照绑定的原文不同：{case["instance_id"]}')
    encoded = json.dumps(translations, ensure_ascii=False, allow_nan=False)
    for char, escaped in (('<', '\\u003c'), ('>', '\\u003e'), ('&', '\\u0026'),
                          ('\u2028', '\\u2028'), ('\u2029', '\\u2029')):
        encoded = encoded.replace(char, escaped)
    html = render_page(materials).replace('<script id="material-data"',
        f'<script id="task-translations" type="application/json">{encoded}</script>\n<script id="material-data"', 1)
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.chinese-reader-', dir=output.parent))
    try:
        # 只复制清单内已核验的文件，不从原包重新计算评分或生成模板。
        for name in original_manifest['files_sha256']:
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / name, target)
        shutil.copyfile(source / 'manifest.json', staging / 'source-materials.manifest.json')
        (staging / 'translations.json').write_bytes(translations_bytes)
        (staging / 'index.html').write_text(html, encoding='utf-8')
        (staging / 'README.md').write_text(
            '# A轮标注材料中文展示版\n\n打开 index.html。题面默认显示中文对照，原文可展开核对。'
            '译文由 AI 辅助翻译，仅供阅读，不含评分或失败归因；代码、日志和真实轨迹保留原文。\n\n'
            '原 materials.json、空白表、运行证据和 package_id 均保持不变。'
            '若已在旧页填写，请先导出草稿备份，再在本页点击“恢复草稿备份”；不要清空旧浏览器数据。'
            '完成后仍导出 A 轮 JSONL，至少间隔168小时再盲做B轮。\n', encoding='utf-8')
        manifest = {
            **original_manifest, 'view_version': 'coding-round-a-zh-view-v1',
            'view_created_at': datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),
            'translation_origin': 'ai_assisted_translation_not_human_annotation',
            'parent_materials': {'path': str(source), 'manifest_sha256': digest(source / 'manifest.json')},
            'translations_source': {'path': str(translations_path), 'sha256': hashlib.sha256(translations_bytes).hexdigest()},
            'view_sources_sha256': {str(p): digest(p) for p in (
                Path(__file__), Path(__file__).parents[1] / 'assets/round_a_page.html',
                Path(__file__).parents[1] / 'assets/round_a_page.js')},
            'files_sha256': {str(p.relative_to(staging)): digest(p) for p in sorted(staging.rglob('*')) if p.is_file()},
        }
        (staging / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        _check_source(source, original_manifest)
        if translations_path.read_bytes() != translations_bytes:
            raise ValueError('生成期间中文对照发生变化')
        if output.exists():
            raise FileExistsError('生成期间出现同名输出目录')
        staging.rename(output)
        return manifest
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path, help='已冻结的原始标注材料目录')
    parser.add_argument('--translations', required=True, type=Path, help='绑定原文校验值的中文对照 JSON')
    parser.add_argument('--output', required=True, type=Path, help='尚不存在的中文展示输出目录')
    args = parser.parse_args()
    result = build(args.source, args.translations, args.output)
    print(json.dumps({'输出目录': str(args.output), '展示版本': result['view_version']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
