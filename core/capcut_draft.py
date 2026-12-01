import os
import re
import json
import shutil
import logging
from typing import Dict, List, Any, Optional

from core.platform_paths import get_default_draft_dir
from core.text_utils import clean_subtitle_text

logger = logging.getLogger('CCSubsPro.CapCutDraft')

DEFAULT_DRAFT_DIR = get_default_draft_dir()

MANAGED_SUBTITLE_TRACK_NAMES = {
    '',
    'general',
    'subtítulos',
    'subtitulos',
    'subtitle',
    'subtitles',
    'escalera_0',
    'escalera_1',
    'escalera_2',
    'escalera_3',
    'dinamico_0',
    'dinamico_1',
    'dinamico_2',
    'dinamico_3',
}


def is_user_overlay_text_track(
    trk: Dict[str, Any],
    texts_by_id: Optional[Dict[str, Any]] = None,
    draft_duration_us: int = 0,
) -> bool:
    """
    Returns True for user-created graphic/title/ranking text tracks (e.g.
    'Ranking - Título Superior (Subtítulo)', 'Ranking Puesto #1', static
    headers) that must NOT be parsed as speech subtitles or deleted.
    """
    if not isinstance(trk, dict) or trk.get('type') != 'text':
        return False

    name = (trk.get('name') or '').strip()
    name_low = name.lower()
    if name_low == 'pasos':
        return False

    if name and name_low not in MANAGED_SUBTITLE_TRACK_NAMES and not re.fullmatch(r'text_\d+', name_low):
        return True

    if texts_by_id:
        segs = trk.get('segments', [])
        if trk.get('flag', 1) == 0 and 1 <= len(segs) <= 6:
            durs = []
            all_static_text = True
            for seg in segs:
                mat = texts_by_id.get(seg.get('material_id'))
                if not isinstance(mat, dict):
                    all_static_text = False
                    break
                w_starts = (mat.get('words') or {}).get('start_time') or []
                if mat.get('type') != 'text' or bool(mat.get('recognize_task_id')) or len(w_starts) > 1:
                    all_static_text = False
                    break
                durs.append(int(seg.get('target_timerange', {}).get('duration', 0) or 0))
            if all_static_text and durs:
                min_dur = min(durs)
                sum_dur = sum(durs)
                if min_dur >= 8_000_000 or (draft_duration_us >= 12_000_000 and sum_dur >= 0.7 * draft_duration_us):
                    return True

    return False


def is_non_subtitle_text_track(
    trk: Dict[str, Any],
    texts_by_id: Optional[Dict[str, Any]] = None,
    draft_duration_us: int = 0,
) -> bool:
    """Returns True if track is 'Pasos' or a protected user overlay text track."""
    if not isinstance(trk, dict) or trk.get('type') != 'text':
        return False
    if (trk.get('name') or '').strip() == 'Pasos':
        return True
    return is_user_overlay_text_track(trk, texts_by_id=texts_by_id, draft_duration_us=draft_duration_us)

class SubtitleItem:
    def __init__(self, track_index: int, segment: Dict[str, Any], text_material: Dict[str, Any]):
        self.track_index = track_index
        self.segment = segment
        self.text_material = text_material
        self.segment_id = segment.get('id', '')
        self.material_id = segment.get('material_id', '')
        self.target_timerange = segment.get('target_timerange', {})
        self.start_us = self.target_timerange.get('start', 0)
        self.duration_us = self.target_timerange.get('duration', 0)
        self.extra_material_refs = segment.setdefault('extra_material_refs', [])
        self.clip = segment.get('clip', {})
        
        self.raw_content = text_material.get('content', '')
        self.parsed_content: Dict[str, Any] = {}
        try:
            self.parsed_content = json.loads(self.raw_content)
        except Exception as e:
            logger.warning(f"Could not parse inner content JSON for material {self.material_id}: {e}")
            self.parsed_content = {'text': text_material.get('recognize_text', ''), 'styles': []}

    @property
    def text(self) -> str:
        return self.parsed_content.get('text', '')

    @text.setter
    def text(self, new_text: str):
        self.set_text(new_text)


    def sync_content_to_material(self):
        serialized = json.dumps(self.parsed_content, ensure_ascii=False, separators=(',', ':'))
        self.text_material['content'] = serialized
        if 'base_content' in self.text_material:
            self.text_material['base_content'] = serialized

    def set_text(self, new_text: str, keep_punctuation: bool = False) -> str:
        """Sets new text for the subtitle item, ensuring clean punctuation, style range sync, and uppercase preservation."""
        is_already_upper = not any(c.islower() for c in new_text) if new_text else False
        cleaned = clean_subtitle_text(new_text, preserve_case=is_already_upper, keep_punctuation=keep_punctuation).strip()
        if is_already_upper:
            cleaned = cleaned.upper()
        self.parsed_content['text'] = cleaned
        styles = self.parsed_content.get('styles', [])
        if len(styles) == 1:
            styles[0]['range'] = [0, len(cleaned)]
        if 'words' in self.text_material and isinstance(self.text_material['words'], dict):
            w_dict = self.text_material['words']
            w_texts = w_dict.get('text', [])
            if len(w_texts) <= 1:
                w_dict['text'] = [cleaned]
            else:
                tokens = [t for t in re.split(r'(\s+)', cleaned) if t]
                if len(tokens) == len(w_texts):
                    w_dict['text'] = tokens
                else:
                    # Trim outer whitespace-only tokens if present
                    w_starts = w_dict.get('start_time', [])
                    w_ends = w_dict.get('end_time', [])
                    if len(w_texts) == len(w_starts) == len(w_ends):
                        while len(w_texts) > 1 and not str(w_texts[0]).strip():
                            w_texts.pop(0)
                            w_starts.pop(0)
                            w_ends.pop(0)
                        while len(w_texts) > 1 and not str(w_texts[-1]).strip():
                            w_texts.pop()
                            w_starts.pop()
                            w_ends.pop()
                    elif w_texts:
                        while len(w_texts) > 1 and not str(w_texts[0]).strip():
                            w_texts.pop(0)
                        while len(w_texts) > 1 and not str(w_texts[-1]).strip():
                            w_texts.pop()
        if 'recognize_text' in self.text_material:
            self.text_material['recognize_text'] = cleaned
        self.sync_content_to_material()
        return cleaned

    def clean_text(self, keep_punctuation: bool = False) -> str:
        """Removes commas, periods, and colons from subtitle text unless keep_punctuation is True, and updates materials and style ranges."""
        return self.set_text(self.text, keep_punctuation=keep_punctuation)


class CapCutProject:
    def __init__(self, project_path: str):
        self.project_path = os.path.abspath(project_path)
        if os.path.isdir(self.project_path):
            self.content_file = os.path.join(self.project_path, 'draft_content.json')
        else:
            self.content_file = self.project_path
            self.project_path = os.path.dirname(self.content_file)

        if not os.path.isfile(self.content_file):
            raise FileNotFoundError(f"draft_content.json not found at {self.content_file}")

        self.data: Dict[str, Any] = {}
        self.subtitles: List[SubtitleItem] = []
        self.timeline_files: List[str] = []
        self._find_timeline_files()
        self._load()

    def _find_timeline_files(self):
        self.timeline_files.clear()
        timelines_dir = os.path.join(self.project_path, 'Timelines')
        if os.path.isdir(timelines_dir):
            proj_meta = os.path.join(timelines_dir, 'project.json')
            if os.path.isfile(proj_meta):
                try:
                    with open(proj_meta, 'r', encoding='utf-8') as f:
                        meta = json.load(f)
                    main_id = meta.get('main_timeline_id')
                    if main_id:
                        p = os.path.join(timelines_dir, main_id, 'draft_content.json')
                        if os.path.isfile(p):
                            self.timeline_files.append(p)
                except Exception as e:
                    logger.debug(f"Error reading project.json in Timelines: {e}")

            for item in os.listdir(timelines_dir):
                sub = os.path.join(timelines_dir, item)
                if os.path.isdir(sub):
                    for c_name in ['draft_content.json', 'template.json']:
                        candidate = os.path.join(sub, c_name)
                        if os.path.isfile(candidate) and candidate not in self.timeline_files:
                            self.timeline_files.append(candidate)

    def _load(self):
        with open(self.content_file, 'r', encoding='utf-8') as f:
            self.data = json.load(f)

        if 'materials' not in self.data or 'tracks' not in self.data:
            raise ValueError(f"Invalid CapCut draft structure in {self.content_file}: missing materials or tracks.")

        self._parse_subtitles()

    def _parse_subtitles(self):
        self.subtitles.clear()
        materials = self.data.setdefault('materials', {})
        texts = materials.setdefault('texts', [])
        texts_by_id = {t.get('id'): t for t in texts if isinstance(t, dict) and 'id' in t}
        templates = materials.setdefault('text_templates', [])
        templates_by_id = {t.get('id'): t for t in templates if isinstance(t, dict) and 'id' in t}

        tracks = self.data.get('tracks', [])
        draft_dur = int(self.data.get('duration', 0) or 0)
        for trk_idx, trk in enumerate(tracks):
            if trk.get('type') == 'text':
                # Ignore corner step-badge overlay track and user graphic/ranking tracks
                if is_non_subtitle_text_track(trk, texts_by_id, draft_dur):
                    continue
                for seg in trk.get('segments', []):
                    mat_id = seg.get('material_id')
                    text_mat = None
                    if mat_id in texts_by_id:
                        text_mat = texts_by_id[mat_id]
                    elif mat_id in templates_by_id:
                        tmpl = templates_by_id[mat_id]
                        res_list = tmpl.get('text_info_resources', [])
                        if res_list:
                            t_mat_id = res_list[0].get('text_material_id')
                            if t_mat_id in texts_by_id:
                                text_mat = texts_by_id[t_mat_id]
                    if text_mat:
                        if text_mat.get('recognize_task_id') == 'step_badge':
                            continue
                        sub_item = SubtitleItem(trk_idx, seg, text_mat)
                        self.subtitles.append(sub_item)

        self.subtitles.sort(key=lambda s: (s.start_us, s.track_index))

    def clean_all_subtitles(self, keep_punctuation: bool = False) -> int:
        """Cleans commas, periods, and colons from all subtitles in the project (preserves them if keep_punctuation is True)."""
        self._parse_subtitles()
        count = 0
        for sub in self.subtitles:
            sub.clean_text(keep_punctuation=keep_punctuation)
            count += 1
        return count

    def create_backup(self) -> str:
        backup_path = os.path.join(self.project_path, 'draft_content.backup.json')
        shutil.copy2(self.content_file, backup_path)

        root_t2 = os.path.join(self.project_path, 'template-2.tmp')
        if os.path.isfile(root_t2):
            try:
                shutil.copy2(root_t2, root_t2 + '.backup')
            except Exception:
                pass

        for tf in self.timeline_files:
            try:
                tf_backup = tf + '.backup'
                shutil.copy2(tf, tf_backup)
                tdir = os.path.dirname(tf)
                for tmp_name in ['template-2.tmp', 'template.tmp']:
                    tmp_p = os.path.join(tdir, tmp_name)
                    if os.path.isfile(tmp_p):
                        shutil.copy2(tmp_p, tmp_p + '.backup')
            except Exception:
                pass

        logger.info(f"Backup created at: {backup_path}")
        return backup_path

    def save(self, create_backup: bool = True) -> str:
        if create_backup:
            self.create_backup()

        self._parse_subtitles()
        for sub in self.subtitles:
            sub.sync_content_to_material()

        serialized = json.dumps(self.data, ensure_ascii=False, separators=(',', ':'))

        temp_file = self.content_file + '.tmp'
        with open(temp_file, 'w', encoding='utf-8') as f:
            f.write(serialized)
        os.replace(temp_file, self.content_file)
        logger.info(f"Saved modified project to {self.content_file}")

        root_t2 = os.path.join(self.project_path, 'template-2.tmp')
        if os.path.isfile(root_t2):
            try:
                with open(root_t2, 'w', encoding='utf-8') as f:
                    f.write(serialized)
                logger.info(f"Synced to root template-2.tmp: {root_t2}")
            except Exception as e:
                logger.warning(f"Could not sync to root template-2.tmp: {e}")

        root_bak = os.path.join(self.project_path, 'draft_content.json.bak')
        if os.path.isfile(root_bak):
            try:
                with open(root_bak, 'w', encoding='utf-8') as f:
                    f.write(serialized)
            except Exception as e:
                logger.warning(f"Could not sync to root draft_content.json.bak: {e}")

        for tf in self.timeline_files:
            try:
                tf_temp = tf + '.tmp'
                with open(tf_temp, 'w', encoding='utf-8') as f:
                    f.write(serialized)
                os.replace(tf_temp, tf)
                logger.info(f"Synced to timeline file: {tf}")

                tdir = os.path.dirname(tf)
                for tmp_name in ['template-2.tmp', 'template.tmp', 'draft_content.json.bak']:
                    tmp_p = os.path.join(tdir, tmp_name)
                    if os.path.isfile(tmp_p):
                        with open(tmp_p, 'w', encoding='utf-8') as f:
                            f.write(serialized)
                        logger.info(f"Synced to timeline cache: {tmp_p}")

                # CapCut 9.4/9.8 patch journal guard: remove stale mini_draft.json/patch.json
                patch_dir = os.path.join(tdir, 'attachment', 'patch')
                if os.path.isdir(patch_dir):
                    shutil.rmtree(patch_dir, ignore_errors=True)
            except Exception as e:
                logger.warning(f"Could not sync to {tf}: {e}")

        return self.content_file


def list_available_projects(draft_dir: str = DEFAULT_DRAFT_DIR) -> List[Dict[str, Any]]:
    projects = []
    if not os.path.exists(draft_dir):
        return projects

    for name in os.listdir(draft_dir):
        proj_dir = os.path.join(draft_dir, name)
        content_path = os.path.join(proj_dir, 'draft_content.json')
        if os.path.isdir(proj_dir) and os.path.isfile(content_path):
            try:
                mtime = os.path.getmtime(content_path)
                with open(content_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                texts = data.get('materials', {}).get('texts', [])
                sub_count = sum(1 for t in texts if t.get('type') == 'subtitle' or t.get('recognize_task_id'))
                projects.append({
                    'name': name,
                    'path': proj_dir,
                    'mtime': mtime,
                    'total_texts': len(texts),
                    'subtitle_count': sub_count,
                    'duration_us': data.get('duration', 0)
                })
            except Exception as e:
                logger.debug(f"Skipping {name}: {e}")

    projects.sort(key=lambda x: x['mtime'], reverse=True)
    return projects


def close_lufast_subtitle_gaps(data: Dict[str, Any], max_gap_us: int = 2_500_000) -> int:
    """
    LuFast-only post-pass: closes visual gaps (<= max_gap_us) between consecutive
    subtitles on the primary general subtitle track so text stays on screen during
    mini-pauses until the next subtitle begins. Leaves highlight/Pasos tracks intact.
    """
    tracks = data.get('tracks', [])
    if not isinstance(tracks, list):
        return 0

    candidates = [
        t for t in tracks
        if isinstance(t, dict)
        and t.get('type') == 'text'
        and (t.get('name') or '').strip().lower() not in ('pasos', 'titulo', 'título')
        and isinstance(t.get('segments'), list)
        and len(t.get('segments', [])) >= 2
    ]
    if not candidates:
        return 0

    # Primary subtitle track is the non-Pasos text track with the most segments
    main_track = max(candidates, key=lambda t: len(t.get('segments', [])))
    segs = sorted(
        [s for s in main_track['segments'] if isinstance(s, dict) and isinstance(s.get('target_timerange'), dict)],
        key=lambda s: int(s['target_timerange'].get('start', 0) or 0),
    )

    # Collect occupied intervals from other subtitle text tracks (e.g. highlight track)
    # so closing a gap on main_track never extends a general subtitle underneath a
    # highlighted word/phrase on another track.
    other_intervals: List[tuple] = []
    texts_by_id = {
        m.get('id'): m
        for m in data.get('materials', {}).get('texts', [])
        if isinstance(m, dict) and m.get('id')
    }
    for t in tracks:
        if not isinstance(t, dict) or t is main_track or t.get('type') != 'text':
            continue
        if (t.get('name') or '').strip().lower() in ('pasos', 'titulo', 'título'):
            continue
        if is_user_overlay_text_track(t, texts_by_id=texts_by_id):
            continue
        for s in t.get('segments', []):
            if not isinstance(s, dict) or not isinstance(s.get('target_timerange'), dict):
                continue
            tr = s['target_timerange']
            o_start = int(tr.get('start', 0) or 0)
            o_dur = int(tr.get('duration', 0) or 0)
            if o_dur > 0:
                other_intervals.append((o_start, o_start + o_dur))
    other_intervals.sort()

    healed = 0
    for i in range(len(segs) - 1):
        tr_curr = segs[i]['target_timerange']
        tr_next = segs[i + 1]['target_timerange']
        curr_start = int(tr_curr.get('start', 0) or 0)
        curr_dur = int(tr_curr.get('duration', 0) or 0)
        curr_end = curr_start + curr_dur
        next_start = int(tr_next.get('start', 0) or 0)

        target_end = next_start
        for o_start, o_end in other_intervals:
            if o_end <= curr_end:
                continue
            if o_start < target_end:
                target_end = max(curr_end, o_start)
            break

        gap = target_end - curr_end
        if 0 < gap <= max_gap_us and target_end > curr_start:
            tr_curr['duration'] = target_end - curr_start
            healed += 1

    return healed
