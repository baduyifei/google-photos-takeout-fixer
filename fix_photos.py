import json
import re
import subprocess
from datetime import datetime
from pathlib import Path

IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.heic', '.mp4', '.mov', '.gif', '.webp'}


# ── JSON 查找（五种策略，保持不变）────────────────────────────────────────────

def find_json(photo_path: Path):
    def candidates_for(p: Path) -> list:
        full = 'supplemental-metadata'
        result = []
        for length in range(len(full), 0, -1):
            result.append(p.parent / (p.name + f'.{full[:length]}.json'))
        result.append(p.parent / (p.name + '.json'))
        result.append(p.parent / (p.name + '..json'))
        return result

    def bare_candidates_for(p: Path) -> list:
        full = 'supplemental-metadata'
        result = []
        for length in range(len(full), 0, -1):
            result.append(p.parent / f'{p.stem}.{full[:length]}.json')
        result.append(p.parent / f'{p.stem}.json')
        result.append(p.parent / f'{p.stem}..json')
        return result

    def fuzzy_prefix_search(base_name, folder, exclude_names):
        MIN_PREFIX = 20
        prefix = base_name[:MIN_PREFIX]
        if len(prefix) < MIN_PREFIX:
            return None
        for candidate in sorted(folder.iterdir()):
            if candidate.suffix.lower() != '.json':
                continue
            if not candidate.name.startswith(prefix):
                continue
            if candidate.name in exclude_names:
                continue
            return candidate
        return None

    strategy1_candidates = candidates_for(photo_path)
    strategy1_names = {c.name for c in strategy1_candidates}
    for c in strategy1_candidates:
        if c.exists():
            return c

    stem = photo_path.stem
    suffix = photo_path.suffix
    m = re.match(r'^(.*?)(\(\d+\))$', stem)
    if m:
        base_stem, number = m.group(1), m.group(2)
        base_path = photo_path.with_name(base_stem + suffix)
        for c in candidates_for(base_path):
            new_name = c.name.replace('.json', f'{number}.json')
            candidate = photo_path.parent / new_name
            if candidate.exists():
                return candidate

    strategy3_candidates = bare_candidates_for(photo_path)
    strategy3_names = {c.name for c in strategy3_candidates}
    for c in strategy3_candidates:
        if c.exists():
            return c

    exclude_names = strategy1_names | strategy3_names
    result = fuzzy_prefix_search(photo_path.name, photo_path.parent, exclude_names)
    if result:
        return result

    m2 = re.match(r'^(.*?)(_\d+_compressed|_compressed)$',
                  photo_path.stem, re.IGNORECASE)
    if m2:
        base_stem = m2.group(1)
        base_path = photo_path.with_name(base_stem + photo_path.suffix)
        s5a = candidates_for(base_path)
        for c in s5a:
            if c.exists():
                return c
        s5b = bare_candidates_for(base_path)
        for c in s5b:
            if c.exists():
                return c
        exclude_5 = {c.name for c in s5a} | {c.name for c in s5b}
        result = fuzzy_prefix_search(base_path.name, photo_path.parent, exclude_5)
        if result:
            return result

    return None


# ── 文件头检测（修复MOV识别 + 支持所有格式）──────────────────────────────────

def detect_real_ext(path: Path):
    """
    读取文件头，返回真实扩展名（含点，小写）。
    若与当前扩展名一致或无法识别，返回 None（无需处理）。

    MOV/MP4 修复：ftyp box 的位置不固定（取决于第一个 box 的 size），
    改为扫描前 64 字节搜索 b'ftyp'，不再依赖固定 offset。
    """
    try:
        with open(path, 'rb') as f:
            header = f.read(64)
    except OSError:
        return None

    if header[:3] == b'\xff\xd8\xff':
        real = '.jpg'
    elif header[:4] == b'\x89PNG':
        real = '.png'
    elif header[:4] == b'GIF8':
        real = '.gif'
    elif header[:4] == b'RIFF' and header[8:12] == b'WEBP':
        real = '.webp'
    elif b'ftyp' in header[:64]:
        # MP4/MOV：保持原扩展名（.mp4 / .mov / .jpg 等）
        # 若当前扩展名不是视频扩展名，统一改为 .mov
        cur = path.suffix.lower()
        real = cur if cur in {'.mp4', '.mov'} else '.mov'
    else:
        return None

    return None if real == path.suffix.lower() else real


# ── exiftool 调用（含临时改名 + [minor] 自动重试）───────────────────────────

def run_exiftool(photo: Path, dt_str: str, lat: float, lon: float, has_gps: bool):
    """
    返回 (success: bool, note: str)
    处理两种特殊情形：
      A. 扩展名与内容不符（假PNG/假JPG/假MOV）→ 临时改名为真实格式后写入，再改回来
      B. [minor] 错误（如 IFD0 指针损坏）      → 加 -m 重试
    """
    def build_cmd(target: Path, use_m=False):
        cmd = ['exiftool']
        if use_m:
            cmd.append('-m')
        cmd += [
            f'-DateTimeOriginal={dt_str}',
            f'-CreateDate={dt_str}',
            f'-FileModifyDate={dt_str}',
            '-overwrite_original',
        ]
        if has_gps:
            cmd += [
                f'-GPSLatitude={abs(lat)}',
                f'-GPSLatitudeRef={"N" if lat >= 0 else "S"}',
                f'-GPSLongitude={abs(lon)}',
                f'-GPSLongitudeRef={"E" if lon >= 0 else "W"}',
            ]
        cmd.append(str(target))
        return cmd

    real_ext = detect_real_ext(photo)
    work = photo

    # A. 临时改名
    if real_ext:
        temp = photo.with_suffix(real_ext)
        photo.rename(temp)
        work = temp

    try:
        result = subprocess.run(build_cmd(work), capture_output=True, text=True)

        if result.returncode == 0:
            note = f"(修正扩展名 {photo.suffix}→{real_ext}→{photo.suffix})" if real_ext else ""
            return True, note

        err = (result.stderr or result.stdout).strip()

        # B. [minor] 错误 → 加 -m 重试
        if '[minor]' in err:
            result2 = subprocess.run(build_cmd(work, use_m=True), capture_output=True, text=True)
            if result2.returncode == 0:
                note = "(忽略minor错误写入成功)"
                if real_ext:
                    note = f"(修正扩展名 + {note})"
                return True, note
            err = (result2.stderr or result2.stdout).strip()

        return False, err

    finally:
        # 无论成功失败，都把临时文件名改回来
        if real_ext and work.exists() and work != photo:
            work.rename(photo)


# ── 主流程 ────────────────────────────────────────────────────────────────────

def process_folder(folder, dry_run=True):
    folder_path = Path(folder)
    ok, skipped, failed = 0, 0, 0

    for photo in sorted(folder_path.rglob('*')):
        if photo.suffix.lower() not in IMAGE_EXTS:
            continue

        json_path = find_json(photo)
        if not json_path:
            print(f"[无JSON] {photo.name}")
            skipped += 1
            continue

        with open(json_path, encoding='utf-8') as f:
            meta = json.load(f)

        ts = meta.get('photoTakenTime', {}).get('timestamp')
        if not ts:
            print(f"[无时间戳] {photo.name}")
            skipped += 1
            continue

        dt = datetime.fromtimestamp(int(ts)).astimezone()
        dt_str = dt.strftime('%Y:%m:%d %H:%M:%S')
        lat = meta.get('geoData', {}).get('latitude', 0.0)
        lon = meta.get('geoData', {}).get('longitude', 0.0)
        has_gps = abs(lat) > 0.0001 or abs(lon) > 0.0001

        if dry_run:
            real_ext = detect_real_ext(photo)
            tag = f" ⚠️假{photo.suffix.upper()}(实为{real_ext})" if real_ext else ""
            print(f"[预演] {photo.name} → {dt_str}"
                  + (f" GPS({lat},{lon})" if has_gps else "") + tag)
            ok += 1
        else:
            success, note = run_exiftool(photo, dt_str, lat, lon, has_gps)
            if success:
                print(f"[完成] {photo.name} → {dt_str}" + (f" {note}" if note else ""))
                ok += 1
            else:
                print(f"[失败] {photo.name}: {note}")
                failed += 1

    print(f"\n{'预演' if dry_run else '实际'}结果：完成 {ok}，跳过 {skipped}，失败 {failed}")


if __name__ == '__main__':
    import sys
    folder = sys.argv[1] if len(sys.argv) > 1 else '.'
    dry = '--run' not in sys.argv
    process_folder(folder, dry_run=dry)
