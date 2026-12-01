import os
import re
import json
import uuid
import copy
import logging
from typing import Dict, List, Any, Optional, Tuple, Callable
from core.capcut_draft import CapCutProject, SubtitleItem, is_non_subtitle_text_track, is_user_overlay_text_track
from core.animator import Animator
from core.platform_paths import (
    resolve_font_path,
    get_default_click_sound_path,
    get_step_enter_sound_path,
    resolve_dynamic_sound_path,
    resolve_effect_path,
    resolve_sticker_path,
)
from core.text_utils import (
    clean_subtitle_text,
    find_phrase_timing,
    convert_spanish_numbers_to_digits,
    sanitize_highlight_phrase,
    SPANISH_STOPWORDS,
    align_ai_corrections_to_raw_items,
    heuristic_punctuation_fallback,
    fix_question_marks_and_broken_tokens,
    rebalance_subtitle_segments,
    ORPHAN_SHORT_WORDS,
    PROCLITIC_ORPHAN_WORDS,
    STRICT_ORPHAN_WORDS,
    COMMON_LOWERCASE_WORDS,
    GALA_UNIQUE_SECOND_WORDS,
    normalize_gala_brand_text,
    _extract_word_tokens,
    _build_item_from_tokens,
    _strip_edge_punct,
    SAFE_MARGIN_VISUAL_MAX_RATIO,
    HARD_MAX_LINE_CHARS,
    measure_visual_width_ratio,
    split_wide_segment_for_safe_margins,
    is_weak_highlight_word,
)
from ai.openrouter_client import OpenRouterClient, DEFAULT_MODEL


logger = logging.getLogger('CCSubsPro.DualStyler')

Y_TOP_DEFAULT = -0.11892300578826598
Y_BOTTOM_DEFAULT = -0.1988648662533823
SCALE_DEFAULT = {"x": 1.3550004042363974, "y": 1.3550004042363974}

NEGATIVE_KEYWORDS = {
    'error', 'errores', 'dolor', 'dolores', 'molestia', 'molestias', 'lesión', 'lesiones',
    'falla', 'fallan', 'daño', 'daños', 'inflamación', 'inflama',
    'fascitis', 'periostitis', 'tendinitis', 'espolón', 'artrosis',
    'fractura', 'deformidad', 'infección', 'infecciones', 'hongo',
    'hongos', 'problema', 'problemas', 'mal', 'malo', 'mala', 'peor',
    'peligro', 'peligroso', 'callo', 'callos', 'dureza', 'durezas',
    'ampolla', 'ampollas', 'herida', 'heridas', 'sobrecarga', 'tensión',
    'rigidez', 'desgaste', 'irritación', 'molesta', 'duele', 'doliendo',
    'roto', 'rotura', 'pronación', 'pronas', 'supinación'
}

_STEP_CARDINAL_WORDS = {
    'uno': 1, 'dos': 2, 'tres': 3, 'cuatro': 4, 'cinco': 5,
    'seis': 6, 'siete': 7, 'ocho': 8, 'nueve': 9, 'diez': 10,
    'once': 11, 'doce': 12, 'trece': 13, 'catorce': 14, 'quince': 15,
    'dieciséis': 16, 'dieciseis': 16, 'diecisiete': 17, 'dieciocho': 18,
    'diecinueve': 19, 'veinte': 20,
}

_STEP_ORDINAL_WORDS = {
    'primero': 1, 'primer': 1, 'primera': 1,
    'segundo': 2, 'segunda': 2,
    'tercero': 3, 'tercer': 3, 'tercera': 3,
    'cuarto': 4, 'cuarta': 4,
    'quinto': 5, 'quinta': 5,
    'sexto': 6, 'sexta': 6,
    'séptimo': 7, 'septimo': 7, 'séptima': 7, 'septima': 7,
    'octavo': 8, 'octava': 8,
    'noveno': 9, 'novena': 9,
    'décimo': 10, 'decimo': 10, 'décima': 10, 'decima': 10,
}

_STEP_LABEL_PREV_WORDS = {
    'número', 'numero', 'paso', 'punto', 'señal', 'regla', 'consejo',
    'hábito', 'habito', 'error', 'clave', 'nivel', 'fase', 'tipo',
    'forma', 'manera', 'día', 'dia', 'días', 'dias', 'año', 'años',
    'mes', 'meses', 'semana', 'semanas', 'vez', 'veces', 'top',
    'del', 'al', 'el', 'la', 'los', 'las', 'unos', 'unas',
    'cada', 'entre', 'son', 'hay', 'de', 'a', 'en', 'con', 'por',
    'o', 'u',
}

_STEP_QUANTITY_NEXT_WORDS = {
    'veces', 'vez', 'años', 'año', 'meses', 'mes', 'días', 'día',
    'dias', 'dia', 'horas', 'hora', 'minutos', 'minuto', 'segundos',
    'segundo', 'semanas', 'semana', 'pasos', 'consejos', 'señales',
    'errores', 'tips', 'razones', 'formas', 'maneras', 'cosas',
    'puntos', 'hábitos', 'habitos', 'o', 'u', 'por', 'ciento',
    'mil', 'kilos', 'gramos', 'ml', 'mg', 'cm', 'mm',
}

_PROCLITIC_NO_CAP_WORDS = set(PROCLITIC_ORPHAN_WORDS) | {'e', 'o', 'u', 'ni', 'pero', 'aunque', 'porque'}
_STEP_SUBJECT_VERBS = {
    'es', 'son', 'está', 'están', 'fue', 'fueron', 'era', 'eran',
    'será', 'consiste', 'trata', 'tiene', 'tienen', 'va', 'viene',
}
_STANDALONE_STEP_HEADER_PREFIX_WORDS = {'número', 'numero', 'paso', 'punto'}


def _is_standalone_step_header_tokens(toks: List[Dict[str, Any]], tok_idx: Optional[int]) -> bool:
    """True for isolated spoken step announcements ('Segundo', 'Número 4', 'Y número cuatro')."""
    if tok_idx is None or not toks or tok_idx != len(toks) - 1:
        return False
    if len(toks) == 1:
        return _strip_edge_punct(toks[0]['word']).lower() in _STEP_ORDINAL_WORDS
    if len(toks) == 2:
        return _strip_edge_punct(toks[0]['word']).lower() in _STANDALONE_STEP_HEADER_PREFIX_WORDS
    if len(toks) == 3:
        w0 = _strip_edge_punct(toks[0]['word']).lower()
        w1 = _strip_edge_punct(toks[1]['word']).lower()
        return w0 in {'y', 'e'} and w1 in _STANDALONE_STEP_HEADER_PREFIX_WORDS
    return False


def _capitalize_leading_alpha(text: str) -> str:
    if not text:
        return text
    m = re.search(r'[A-Za-zÁÉÍÓÚÑÜáéíóúñü]', text)
    if not m:
        return text
    return text[:m.start()] + m.group(0).upper() + text[m.end():]


def _capitalize_item_first_word(item: Dict[str, Any]) -> None:
    if not item or not item.get('text'):
        return
    item['text'] = _capitalize_leading_alpha(item['text'])
    words = item.get('words')
    if isinstance(words, dict) and isinstance(words.get('text'), list):
        for i, tok in enumerate(words['text']):
            if tok and tok.strip():
                words['text'][i] = _capitalize_leading_alpha(tok)
                break


def _find_step_token_in_tokens(toks: List[Dict[str, Any]], target_num: int) -> Tuple[Optional[int], bool]:
    """Return (token_index, is_strippable_cardinal) matching target_num inside tokens."""
    if not toks:
        return None, False

    guarded_cardinal_idx = None
    for k, tok in enumerate(toks):
        bare = _strip_edge_punct(tok['word']).lower()
        if not bare:
            continue
        is_card = (bare.isdigit() and int(bare) == target_num) or (_STEP_CARDINAL_WORDS.get(bare) == target_num)
        if not is_card:
            continue
        prev_bare = _strip_edge_punct(toks[k - 1]['word']).lower() if k > 0 else ""
        next_bare = _strip_edge_punct(toks[k + 1]['word']).lower() if (k + 1) < len(toks) else ""
        if prev_bare in _STEP_LABEL_PREV_WORDS or next_bare in _STEP_QUANTITY_NEXT_WORDS:
            if guarded_cardinal_idx is None:
                guarded_cardinal_idx = k
        else:
            return k, True

    if guarded_cardinal_idx is not None:
        return guarded_cardinal_idx, False

    for k, tok in enumerate(toks):
        bare = _strip_edge_punct(tok['word']).lower()
        if _STEP_ORDINAL_WORDS.get(bare) == target_num:
            return k, False

    return None, False


def _resolve_step_start_in_items(
    raw_items: List[Dict[str, Any]],
    s_pos: int,
    e_pos: int,
    target_num: int,
) -> Tuple[int, Optional[int], bool, int]:
    """Refine step start item index and token-level onset timestamp (us)."""
    toks_s = _extract_word_tokens(raw_items[s_pos])
    tok_idx, can_strip = _find_step_token_in_tokens(toks_s, target_num)

    if tok_idx is None and s_pos + 1 <= e_pos:
        toks_nxt = _extract_word_tokens(raw_items[s_pos + 1])
        nxt_idx, nxt_strip = _find_step_token_in_tokens(toks_nxt, target_num)
        if nxt_idx is not None and (nxt_idx == 0 or (len(toks_nxt) <= 2 and nxt_idx == 1)):
            s_pos = s_pos + 1
            toks_s = toks_nxt
            tok_idx = nxt_idx
            can_strip = nxt_strip

    start_us = int(raw_items[s_pos]['start'])
    is_standalone_header = False
    if tok_idx is not None and not can_strip and s_pos + 1 < len(raw_items):
        nxt_toks = _extract_word_tokens(raw_items[s_pos + 1])
        nxt_first_bare = _strip_edge_punct(nxt_toks[0]['word']).lower() if nxt_toks else ""
        if nxt_first_bare not in _STEP_SUBJECT_VERBS and _is_standalone_step_header_tokens(toks_s, tok_idx):
            is_standalone_header = True
    if tok_idx is not None and (can_strip or is_standalone_header):
        start_us = int(toks_s[tok_idx]['start_us'])

    return s_pos, tok_idx, can_strip, start_us


STEP_BADGE_TRACK_NAME = "Pasos"
STEP_AUDIO_TRACK_NAME = "Pasos Audio"
STEP_BADGE_POS_X = -0.68
STEP_BADGE_POS_Y = 0.54
STEP_BADGE_FONT_SIZE = 52.0
STEP_MINI_ZOOM_ANIM = {
    'enabled': True,
    'resource_id': '6763469998330483213',
    'name': 'Mini zoom',
    'type': 'in',
    'duration': 400000,
    'category_id': 'ruchang_fav',
    'category_name': 'Favoritos',
    'path': '',
}
STEP_ENTER_SOUND_CFG = {
    'name': 'Enter / Click / Select sound',
    'duration': 966666,
    'volume': 1.0,
    'effect_id': '6817134850143684610',
}

DYNAMIC_ANIM_SOUND_PAIRS = {
    'aparicion_progresiva': {
        'anim': {
            'enabled': True,
            'resource_id': '7646371244257955092',
            'third_resource_id': '7646371244257955092',
            'name': 'Aparición progresiva',
            'type': 'in',
            'duration': 333333,
            'category_id': 'ruchang',
            'category_name': 'Entrada',
            'path': '',
        },
        'sound': {
            'key': 'mech_click_10',
            'name': '单击机械键盘10',
            'effect_id': '7380060914324883497',
            'category_id': '-100',
            'category_name': 'Favoritos',
            'mat_duration': 600000,
            'source_start': 200000,
            'play_duration': 400000,
            'volume': 1.0,
        },
    },
    'desenfoque_ascendente': {
        'anim': {
            'enabled': True,
            'resource_id': '7629344963611872528',
            'third_resource_id': '0',
            'name': 'Desenfoque ascendente de entrada',
            'type': 'in',
            'duration': 450000,
            'category_id': 'ruchang',
            'category_name': 'text',
            'path': '',
        },
        'sound': {
            'key': 'stick_whoosh_4',
            'name': '棍子挥舞4',
            'effect_id': '7428294493928343563',
            'category_id': '7313817165235243777',
            'category_name': 'Tendencias',
            'mat_duration': 266666,
            'source_start': 0,
            'play_duration': 266666,
            'volume': 0.364,
        },
    },
    'mini_zoom': {
        'anim': {
            'enabled': True,
            'resource_id': '6763469998330483213',
            'third_resource_id': '6763469998330483213',
            'name': 'Mini zoom',
            'type': 'in',
            'duration': 500000,
            'category_id': 'ruchang_fav',
            'category_name': 'Favoritos',
            'path': '',
        },
        'sound': {
            'key': 'crisp_rising_double',
            'name': '清脆上升双击',
            'effect_id': '7428293234704713764',
            'category_id': '7313817165235243777',
            'category_name': 'Tendencias',
            'mat_duration': 1000000,
            'source_start': 0,
            'play_duration': 1000000,
            'volume': 1.0,
        },
    },
    'manifestar': {
        'anim': {
            'enabled': True,
            'resource_id': '7647062672126561557',
            'third_resource_id': '0',
            'name': 'Manifestar',
            'type': 'in',
            'duration': 400000,
            'category_id': 'ruchang',
            'category_name': 'text',
            'path': '',
        },
        'sound': {
            'key': 'umbrella_01',
            'name': 'Unbrella_01',
            'effect_id': '7594296640082380851',
            'category_id': '7313817165235243777',
            'category_name': 'Tendencias',
            'mat_duration': 700000,
            'source_start': 0,
            'play_duration': 700000,
            'volume': 1.0,
        },
    },
}

def get_effective_font_size(style_cfg: Dict[str, Any], text_str: str) -> float:
    """
    Calcula el tamaño de fuente efectivo en CapCut:
    - Si el preset tiene dynamic_font_size o font_size_short/font_size_long,
      asigna tamaño grande (15-16) para palabras cortas (<=5 caracteres)
      y tamaño menor (al menos 13) para palabras largas.
    - De lo contrario, retorna el font_size estándar del preset.
    """
    if not style_cfg:
        return 10.0
    base_size = float(style_cfg.get('font_size', 10.0))
    clean_text = text_str.strip() if text_str else ""
    clean_len = len(clean_text)

    dyn_cfg = style_cfg.get('dynamic_font_size')
    if dyn_cfg and dyn_cfg.get('enabled', True):
        s_max = dyn_cfg.get('short_max_chars', 5)
        m_max = dyn_cfg.get('medium_max_chars', 8)
        if clean_len <= s_max:
            return float(dyn_cfg.get('short', 16.0))
        elif clean_len <= m_max:
            return float(dyn_cfg.get('medium', 14.5))
        else:
            return float(dyn_cfg.get('long', 13.0))

    if 'font_size_short' in style_cfg and 'font_size_long' in style_cfg:
        if clean_len <= 5:
            return float(style_cfg['font_size_short'])
        elif clean_len <= 8:
            med = style_cfg.get('font_size_medium')
            if med is not None:
                return float(med)
            return (float(style_cfg['font_size_short']) + float(style_cfg['font_size_long'])) / 2.0
        else:
            return float(style_cfg['font_size_long'])

    return base_size


class DualStyler:
    """
    Engine for creating two-layer stacked subtitles (arriba / abajo):
    - Top Track (normal): Aloevera Display Regular, #FFFFFF, y=-0.1189, scale=1.355, no animation
    - Bottom Track (highlight): Behind The Nineties Medium Italic, #2F9FA3, y=-0.1989, scale=1.355,
      slide-in animation 7646371622298914068.
    """

    @staticmethod
    def _is_negative_term(text: str) -> bool:
        if not text:
            return False
        import re
        words = re.findall(r'\b\w+\b', text.lower())
        return any(w in NEGATIVE_KEYWORDS for w in words)

    def __init__(
        self,
        default_style_path: Optional[str] = None,
        highlight_style_path: Optional[str] = None,
        y_top: float = Y_TOP_DEFAULT,
        y_bottom: float = Y_BOTTOM_DEFAULT,
        scale: Optional[Dict[str, float]] = None,
        preset_data: Optional[Dict[str, Any]] = None
    ):
        if preset_data:
            self.preset_data = preset_data
            self.layout = preset_data.get('layout', 'dual')
            top_cfg = preset_data.get('top') or preset_data.get('general', {})
            bot_cfg = preset_data.get('bottom') or preset_data.get('escalera', {})
            self.default_style = top_cfg
            self.highlight_style = bot_cfg
            self.highlight_cfg = preset_data.get('highlight', bot_cfg)
            self.general_cfg = preset_data.get('general', top_cfg)
            self.escalera_cfg = preset_data.get('escalera', bot_cfg)
            self.y_top = top_cfg.get('y', y_top)
            self.y_bottom = bot_cfg.get('y', y_bottom)
            self.x_top = float(top_cfg.get('x', 0.0))
            self.x_bottom = float(bot_cfg.get('x', 0.0))
            self.top_scale = top_cfg.get('scale', scale or SCALE_DEFAULT)
            self.bot_scale = bot_cfg.get('scale', self.top_scale)
            self.scale = self.top_scale
            self.sound_fx = preset_data.get('sound_fx', {'enabled': True, 'volume': 0.65})
            self.pacing = preset_data.get('pacing', {'min_seconds': 3.0, 'max_seconds': 4.5})
            self.margins = preset_data.get('margins', {'max_chars_per_line': HARD_MAX_LINE_CHARS, 'max_words_per_line': 3})
            self.preset_name = preset_data.get('name', 'Custom')
            self.stickers_cfg = preset_data.get('stickers', {})
            self.keep_punctuation = bool(preset_data.get('keep_punctuation', False) or preset_data.get('preserve_punctuation', False))
            self.always_highlight_phrases = list(preset_data.get('always_highlight_phrases', []))
            self.dynamic_subs = bool(preset_data.get('dynamic_subs', False))
            self.enable_animations = True
        else:
            self.preset_data = None
            self.layout = 'dual'
            script_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            def_path = default_style_path or os.path.join(script_dir, 'styles', 'default.json')
            hl_path = highlight_style_path or os.path.join(script_dir, 'styles', 'highlight.json')
            with open(def_path, 'r', encoding='utf-8') as f:
                self.default_style = json.load(f)
            with open(hl_path, 'r', encoding='utf-8') as f:
                self.highlight_style = json.load(f)
            self.highlight_cfg = self.highlight_style

            self.y_top = y_top
            self.y_bottom = y_bottom
            self.x_top = 0.0
            self.x_bottom = 0.0
            self.top_scale = scale or SCALE_DEFAULT
            self.bot_scale = scale or SCALE_DEFAULT
            self.scale = scale or SCALE_DEFAULT
            self.sound_fx = {'enabled': True, 'volume': 0.65, 'name': 'Click_Mouse_Click_02(864360)'}
            self.pacing = {'min_seconds': 3.0, 'max_seconds': 4.5}
            self.margins = {'max_chars_per_line': HARD_MAX_LINE_CHARS, 'max_words_per_line': 3}
            self.preset_name = 'Custom'
            self.stickers_cfg = {}
            self.keep_punctuation = False
            self.always_highlight_phrases = []
            self.dynamic_subs = False
            self.enable_animations = True

    @classmethod
    def from_preset(cls, preset_name_or_data: Any) -> 'DualStyler':
        script_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        preset_dict = None
        if isinstance(preset_name_or_data, dict):
            preset_dict = preset_name_or_data
        elif isinstance(preset_name_or_data, str):
            norm = preset_name_or_data.lower().strip()
            p_name = (norm.replace("letra ", "").replace("letra_", "")
                          .replace("preset ", "").replace("preset_", "")
                          .replace("dr. ", "").replace("dr ", "")
                          .replace("dra. ", "").replace("dra ", "")
                          .replace("de ", "").replace("de_", "").strip())

            # 1. ALWAYS PRIORITIZE INDIVIDUAL FILE IN styles/
            candidates = [p_name, norm]
            if 'carrillo' in norm or 'carillo' in norm:
                candidates.insert(0, 'carrillo')
            if 'juan' in norm:
                candidates.insert(0, 'juan')
            if 'angel' in norm or 'ángel' in norm:
                candidates.insert(0, 'angel_cadenas')
            if 'linares' in norm:
                candidates.insert(0, 'ana_linares')
            if 'costa' in norm or 'calida' in norm or 'cálida' in norm:
                candidates.insert(0, 'costa_calida')

            for cand in candidates:
                cand_clean = cand.replace(" ", "_").strip()
                cand_file = os.path.join(script_dir, 'styles', f'{cand_clean}.json')
                if os.path.isfile(cand_file):
                    try:
                        with open(cand_file, 'r', encoding='utf-8') as f:
                            preset_dict = json.load(f)
                            if preset_dict:
                                break
                    except Exception:
                        pass
                cand_file2 = os.path.join(script_dir, 'styles', f'{cand}.json')
                if not preset_dict and os.path.isfile(cand_file2):
                    try:
                        with open(cand_file2, 'r', encoding='utf-8') as f:
                            preset_dict = json.load(f)
                            if preset_dict:
                                break
                    except Exception:
                        pass

            # 2. Fall back to styles/presets.json
            if not preset_dict:
                presets_file = os.path.join(script_dir, 'styles', 'presets.json')
                if os.path.isfile(presets_file):
                    try:
                        with open(presets_file, 'r', encoding='utf-8') as f:
                            presets = json.load(f)
                        if norm in presets:
                            preset_dict = presets[norm]
                        elif p_name in presets:
                            preset_dict = presets[p_name]
                        else:
                            for k, v in presets.items():
                                if k == norm or k == p_name or norm in k:
                                    preset_dict = v
                                    break
                    except Exception:
                        pass

        if not preset_dict:
            gerardo_file = os.path.join(script_dir, 'styles', 'gerardo.json')
            if os.path.isfile(gerardo_file):
                with open(gerardo_file, 'r', encoding='utf-8') as f:
                    preset_dict = json.load(f)

        return cls(preset_data=preset_dict)

    def _create_text_material(
        self,
        draft_data: Dict[str, Any],
        text_str: str,
        style_cfg: Dict[str, Any],
        is_highlight: bool = False,
        recognize_task_id: str = "manual_styled",
        mat_type: str = "subtitle",
        force_font_size: Optional[float] = None,
    ) -> str:
        text_str = clean_subtitle_text(str(text_str or '').strip(), keep_punctuation=getattr(self, 'keep_punctuation', False)).strip()
        if recognize_task_id != "step_badge" and (
            style_cfg.get('uppercase', False) or (self.preset_data and self.preset_data.get('uppercase', False))
        ):
            text_str = text_str.upper()
        materials = draft_data.setdefault('materials', {})
        texts = materials.setdefault('texts', [])

        mat_id = str(uuid.uuid4()).upper()
        font_info = style_cfg.get('font', {})
        font_name = font_info.get('name') or style_cfg.get('font_name', 'none')
        font_path = resolve_font_path(font_info.get('path') or style_cfg.get('font_path', ''))
        font_size = float(force_font_size) if force_font_size is not None else get_effective_font_size(style_cfg, text_str)
        base_rgb = style_cfg.get('rgb_color', [1.0, 1.0, 1.0])
        shadow_cfg = style_cfg.get('shadow')
        strokes_cfg = style_cfg.get('strokes')

        styles = []
        is_rich = False

        # If Top General text: check if words should be colored in Red (pain/problem) or Yellow (key anatomy)
        if not is_highlight and (style_cfg.get('negative_color') or style_cfg.get('negative_rgb_color')):
            neg_rgb = style_cfg.get('negative_rgb_color', [0.92549, 0.11372, 0.11372])
            hl_rgb = style_cfg.get('highlight_rgb_color', [0.95686, 0.78039, 0.05882])

            lower_str = text_str.lower()
            matched_spans = []

            # 1. Negative keywords -> Red
            for neg_kw in NEGATIVE_KEYWORDS:
                for m in re.finditer(r'\b' + re.escape(neg_kw) + r'\b', lower_str):
                    matched_spans.append((m.start(), m.end(), neg_rgb))

            # 2. Key anatomical terms -> Yellow
            anatomy_keywords = {
                'tibial', 'fascia', 'gemelos', 'plantar', 'tobillo', 'pie', 'dedos',
                'talón', 'bíceps', 'músculo', 'músculos', 'tendón', 'aquiles', 'arco',
                'articulación', 'pisada', 'propiocepción', 'postura', 'isométrica'
            }
            for akw in anatomy_keywords:
                for m in re.finditer(r'\b' + re.escape(akw) + r'\b', lower_str):
                    if not any(s <= m.start() < e or s < m.end() <= e for s, e, _ in matched_spans):
                        matched_spans.append((m.start(), m.end(), hl_rgb))

            if matched_spans:
                is_rich = True
                matched_spans.sort(key=lambda x: x[0])
                curr_idx = 0
                for s_idx, e_idx, col in matched_spans:
                    if s_idx > curr_idx:
                        s_entry = {
                            "fill": {"content": {"render_type": "solid", "solid": {"color": base_rgb}}},
                            "font": {"path": font_path, "id": ""},
                            "size": font_size,
                            "range": [curr_idx, s_idx]
                        }
                        if shadow_cfg:
                            s_entry["shadows"] = [copy.deepcopy(shadow_cfg)]
                        styles.append(s_entry)

                    hl_entry = {
                        "fill": {"content": {"render_type": "solid", "solid": {"color": col}}},
                        "font": {"path": font_path, "id": ""},
                        "size": font_size,
                        "range": [s_idx, e_idx],
                        "useLetterColor": True
                    }
                    if shadow_cfg:
                        hl_entry["shadows"] = [copy.deepcopy(shadow_cfg)]
                    styles.append(hl_entry)
                    curr_idx = e_idx

                if curr_idx < len(text_str):
                    s_entry = {
                        "fill": {"content": {"render_type": "solid", "solid": {"color": base_rgb}}},
                        "font": {"path": font_path, "id": ""},
                        "size": font_size,
                        "range": [curr_idx, len(text_str)]
                    }
                    if shadow_cfg:
                        s_entry["shadows"] = [copy.deepcopy(shadow_cfg)]
                    styles.append(s_entry)

        if not styles:
            style_entry = {
                "fill": {
                    "content": {
                        "render_type": "solid",
                        "solid": {"color": base_rgb}
                    }
                },
                "font": {
                    "path": font_path,
                    "id": ""
                },
                "size": font_size,
                "range": [0, len(text_str)]
            }
            if is_highlight:
                style_entry["useLetterColor"] = True
            if strokes_cfg:
                style_entry["strokes"] = copy.deepcopy(strokes_cfg)
            if style_cfg.get('bold'):
                style_entry["bold"] = True
            if style_cfg.get('italic'):
                style_entry["italic"] = True

            if shadow_cfg:
                style_entry["shadows"] = [copy.deepcopy(shadow_cfg)]
            styles = [style_entry]

        inner_content = {
            "text": text_str,
            "styles": styles
        }

        mat_obj = {
            "id": mat_id,
            "type": mat_type,
            "recognize_task_id": recognize_task_id,
            "recognize_text": text_str,
            "name": "",
            "content": json.dumps(inner_content, ensure_ascii=False, separators=(',', ':')),
            "base_content": json.dumps(inner_content, ensure_ascii=False, separators=(',', ':')),
            "font_path": font_path,
            "font_title": font_name,
            "font_id": "",
            "font_resource_id": "",
            "font_source_platform": 0,
            "fonts": [],
            "letter_spacing": style_cfg.get('letter_spacing', 0.0),
            "font_size": font_size,
            "text_color": style_cfg.get('color', '#FFFFFF'),
            "is_rich_text": is_rich,
            "has_shadow": bool(shadow_cfg),
            "words": {"start_time": [0], "end_time": [1000], "text": [text_str]}
        }
        if 'line_max_width' in style_cfg:
            mat_obj['line_max_width'] = float(style_cfg['line_max_width'])
        if shadow_cfg:
            mat_obj['shadow_color'] = shadow_cfg.get('color', '#000000')
            mat_obj['shadow_alpha'] = float(shadow_cfg.get('alpha', 0.5))
            mat_obj['shadow_distance'] = float(shadow_cfg.get('distance', 3.0))
            mat_obj['shadow_angle'] = float(shadow_cfg.get('angle', -45.0))
            mat_obj['shadow_smoothing'] = float(shadow_cfg.get('diffuse', 0.45))
        texts.append(mat_obj)
        return mat_id

    def _create_animation_from_config(
        self,
        draft_data: Dict[str, Any],
        anim_cfg: Dict[str, Any],
        duration_us: int = 500000,
    ) -> Optional[str]:
        if not anim_cfg or not anim_cfg.get('enabled', True):
            return None

        materials = draft_data.setdefault('materials', {})
        mat_anims = materials.setdefault('material_animations', [])

        anim_id = str(uuid.uuid4()).upper()
        res_id = str(anim_cfg.get('resource_id', '7646371622298914068'))
        anim_dur = min(duration_us, anim_cfg.get('duration', 500000))
        anim_path = anim_cfg.get('path', '')
        if not anim_path or not os.path.exists(anim_path):
            anim_path = resolve_effect_path(res_id, anim_path)
        anim_name = anim_cfg.get('name', 'Entrada deslizante desde la izquierda')
        cat_id = anim_cfg.get('category_id', 'ruchang')
        cat_name = anim_cfg.get('category_name', 'Entrada')
        anim_type = anim_cfg.get('type', 'in')

        new_anim = {
            "id": anim_id,
            "type": "sticker_animation",
            "animations": [{
                "id": res_id,
                "type": anim_type,
                "start": 0,
                "duration": anim_dur,
                "path": anim_path,
                "platform": "all",
                "resource_id": res_id,
                "third_resource_id": str(anim_cfg.get('third_resource_id', res_id)),
                "source_platform": 1,
                "name": anim_name,
                "category_id": cat_id,
                "category_name": cat_name,
                "panel": "",
                "material_type": "sticker",
                "anim_adjust_params": None,
                "request_id": ""
            }],
            "multi_language_current": "none"
        }
        mat_anims.append(new_anim)
        return anim_id

    def _create_animation(self, draft_data: Dict[str, Any], duration_us: int = 500000) -> Optional[str]:
        return self._create_animation_from_config(
            draft_data,
            self.highlight_style.get('animation', {}),
            duration_us=duration_us,
        )

    @staticmethod
    def _collect_preserved_overlay_ids(draft_data: Dict[str, Any]) -> Tuple[set, set, set]:
        materials = draft_data.get('materials', {})
        texts_list = materials.get('texts', [])
        texts_by_id = {t.get('id'): t for t in texts_list if isinstance(t, dict) and t.get('id')}
        templates_by_id = {t.get('id'): t for t in materials.get('text_templates', []) if isinstance(t, dict) and t.get('id')}
        draft_dur = int(draft_data.get('duration', 0) or 0)

        preserved_text_ids = set()
        preserved_tmpl_ids = set()
        preserved_anim_ids = set()

        for trk in draft_data.get('tracks', []):
            if not is_user_overlay_text_track(trk, texts_by_id=texts_by_id, draft_duration_us=draft_dur):
                continue
            for seg in trk.get('segments', []):
                mat_id = seg.get('material_id')
                if mat_id:
                    if mat_id in texts_by_id:
                        preserved_text_ids.add(mat_id)
                    if mat_id in templates_by_id:
                        preserved_tmpl_ids.add(mat_id)
                        for res in templates_by_id[mat_id].get('text_info_resources', []):
                            t_id = res.get('text_material_id')
                            if t_id:
                                preserved_text_ids.add(t_id)
                            for a_id in res.get('extra_material_refs', []):
                                if a_id:
                                    preserved_anim_ids.add(a_id)
                for ref_id in seg.get('extra_material_refs', []):
                    if ref_id:
                        preserved_anim_ids.add(ref_id)
        return preserved_text_ids, preserved_tmpl_ids, preserved_anim_ids

    @staticmethod
    def _get_subtitle_text_track_indices(draft_data: Dict[str, Any]) -> List[int]:
        materials = draft_data.get('materials', {})
        texts_by_id = {t.get('id'): t for t in materials.get('texts', []) if isinstance(t, dict) and t.get('id')}
        draft_dur = int(draft_data.get('duration', 0) or 0)
        return [
            i for i, t in enumerate(draft_data.get('tracks', []))
            if t.get('type') == 'text' and not is_non_subtitle_text_track(t, texts_by_id=texts_by_id, draft_duration_us=draft_dur)
        ]

    @classmethod
    def _get_subtitle_text_tracks(cls, draft_data: Dict[str, Any]) -> List[Dict[str, Any]]:
        tracks = draft_data.get('tracks', [])
        return [tracks[i] for i in cls._get_subtitle_text_track_indices(draft_data)]

    def _ensure_text_tracks(self, draft_data: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        tracks = draft_data.setdefault('tracks', [])
        text_tracks = self._get_subtitle_text_tracks(draft_data)

        # Remove only excess subtitle text tracks beyond the 2 dual tracks, preserving user overlays & Pasos
        if len(text_tracks) > 2:
            for extra in text_tracks[2:]:
                if extra in tracks:
                    tracks.remove(extra)
            text_tracks = text_tracks[:2]

        if not text_tracks:
            top_track = {
                "id": str(uuid.uuid4()).upper(),
                "type": "text",
                "flag": 1,
                "attribute": 0,
                "name": "",
                "segments": []
            }
            tracks.append(top_track)
            text_tracks.append(top_track)
        else:
            top_track = text_tracks[0]

        if len(text_tracks) < 2:
            bot_track = {
                "id": str(uuid.uuid4()).upper(),
                "type": "text",
                "flag": 1,
                "attribute": 0,
                "name": "",
                "segments": []
            }
            top_idx = tracks.index(top_track)
            tracks.insert(top_idx + 1, bot_track)
        else:
            bot_track = text_tracks[1]

        return top_track, bot_track

    def _ensure_sticker_track(self, draft_data: Dict[str, Any]) -> Dict[str, Any]:
        tracks = draft_data.setdefault('tracks', [])
        for t in tracks:
            if t.get('type') == 'sticker':
                return t
        stk_track = {
            "id": str(uuid.uuid4()).upper(),
            "type": "sticker",
            "flag": 0,
            "attribute": 0,
            "name": "",
            "segments": []
        }
        text_indices = [i for i, t in enumerate(tracks) if t.get('type') == 'text']
        if text_indices:
            insert_pos = max(text_indices) + 1
            tracks.insert(insert_pos, stk_track)
        else:
            tracks.append(stk_track)
        return stk_track

    def _create_sticker_material(self, draft_data: Dict[str, Any], stk_info: Dict[str, Any]) -> str:
        materials = draft_data.setdefault('materials', {})
        stickers = materials.setdefault('stickers', [])
        res_id = stk_info.get('resource_id')
        for s in stickers:
            if s.get('resource_id') == res_id:
                return s['id']
        mat_id = str(uuid.uuid4()).upper()
        stk_path = resolve_sticker_path(res_id, stk_info.get('path', ''))
        new_sticker = {
            "id": mat_id,
            "unique_id": "",
            "type": "sticker",
            "path": stk_path,
            "icon_url": stk_info.get('icon_url', ''),
            "preview_cover_url": stk_info.get('preview_cover_url', ''),
            "sticker_id": stk_info.get('sticker_id', res_id),
            "resource_id": res_id,
            "name": stk_info.get('name', 'Sticker'),
            "category_id": stk_info.get('category_id', '123456'),
            "category_name": stk_info.get('category_name', 'Stickers'),
            "platform": "all",
            "unicode": "",
            "source_platform": 1,
            "formula_id": "",
            "check_flag": 1,
            "team_id": "",
            "combo_info": {"text_templates": []},
            "sub_type": 0,
            "radius": {"top_left": 0.0, "top_right": 0.0, "bottom_left": 0.0, "bottom_right": 0.0},
            "global_alpha": 1.0,
            "background_color": "",
            "background_alpha": 1.0,
            "border_line_style": 0,
            "border_width": 0.0,
            "border_color": "",
            "has_shadow": False,
            "shadow_color": "",
            "shadow_alpha": 0.8,
            "shadow_smoothing": 0.0,
            "shadow_distance": 0.0,
            "shadow_point": {"x": 0.0, "y": 0.0},
            "shadow_angle": 0.0,
            "shape_param": {"shape_type": 0, "roundness": [], "custom_points": [], "shape_size": []},
            "original_size": [],
            "update_params": "",
            "aigc_type": "none",
            "sequence_type": False,
            "cycle_setting": True,
            "shape_fill_render_style": {
                "color": {
                    "solid": {"color": "#FFFFFF", "alpha": 1.0},
                    "gradient": {"color": [], "alpha": [], "percent": [], "angle": 90.0, "mode": "all", "style": "linear"},
                    "texture": {"path": "", "flip": [], "scale": 1.0, "alpha": 1.0, "angle": 90.0, "blend": "no", "range": 4, "fill": "tile", "resource_id": "", "effect_id": "", "play_speed": 1.0},
                    "render_type": "solid"
                },
                "alpha": 1.0
            },
            "shape_fill_use_flower_color": False,
            "multi_language_current": "none",
            "corner_pin": None
        }
        stickers.append(new_sticker)
        return mat_id

    def apply_plan(self, project: CapCutProject, layout_plan: List[Dict[str, Any]]) -> Tuple[int, int]:
        data = project.data
        preserved_text_ids, _, _ = self._collect_preserved_overlay_ids(data)
        top_track, bot_track = self._ensure_text_tracks(data)

        top_track['segments'] = []
        bot_track['segments'] = []
        materials = data.setdefault('materials', {})
        materials['texts'] = [
            t for t in materials.get('texts', [])
            if isinstance(t, dict) and t.get('id') in preserved_text_ids
        ]

        stk_track = None
        has_stickers = bool(getattr(self, 'stickers_cfg', {}).get('enabled', False) and getattr(self, 'stickers_cfg', {}).get('pool'))
        if has_stickers:
            stk_track = self._ensure_sticker_track(data)
            stk_track['segments'] = []

        total_top = 0
        total_bot = 0
        bot_starts = []

        for item in layout_plan:
            top_info = item.get('top')
            bot_info = item.get('bot')

            # Anti-Repetition Guard: If Top text is identical to or overlapping Bot text in the same segment
            if top_info and bot_info and top_info.get('text') and bot_info.get('text'):
                t_clean_lower = clean_subtitle_text(top_info['text']).lower().strip()
                b_clean_lower = clean_subtitle_text(bot_info['text']).lower().strip()
                if t_clean_lower == b_clean_lower or t_clean_lower in b_clean_lower or b_clean_lower in t_clean_lower:
                    # Duplicate detected! Do not create duplicate top segment.
                    top_info = None  # prevent adding duplicate top segment!

            if top_info and top_info.get('text'):
                top_text = clean_subtitle_text(top_info['text'], keep_punctuation=getattr(self, 'keep_punctuation', False))
                if top_text and not re.search(r'[\wáéíóúÁÉÍÓÚñÑüÜ]', top_text):
                    top_text = ""
                if self.default_style.get('uppercase', False) or (self.preset_data and self.preset_data.get('uppercase', False)):
                    top_text = top_text.upper()
                t_start = top_info.get('start', 0)
                t_end = top_info.get('end', 0)
                is_top_hl = top_info.get('is_highlight', False)
                if top_text and t_end > t_start:
                    dur = t_end - t_start
                    if is_top_hl:
                        style_to_use = copy.deepcopy(self.highlight_style)
                        neg_col = self.highlight_style.get('negative_color') or self.default_style.get('negative_color')
                        neg_rgb = self.highlight_style.get('negative_rgb_color') or self.default_style.get('negative_rgb_color')
                        if neg_col and neg_rgb:
                            is_neg = (top_info.get('tone') == 'negative') or self._is_negative_term(top_text)
                            if is_neg:
                                style_to_use['color'] = neg_col
                                style_to_use['rgb_color'] = neg_rgb

                        top_mat_id = self._create_text_material(data, top_text, style_to_use, is_highlight=True)
                        anim_ref = self._create_animation(data, dur)
                        extra_refs = [anim_ref] if anim_ref else []
                        bot_starts.append(t_start)
                    else:
                        top_mat_id = self._create_text_material(data, top_text, self.default_style, is_highlight=False)
                        extra_refs = []

                    top_scale = copy.deepcopy(self.top_scale)
                    dyn_top_font = self.highlight_style.get('dynamic_font_size') or self.default_style.get('dynamic_font_size')
                    eff_max_chars = int((self.preset_data or {}).get('margins', {}).get('max_chars_per_line', HARD_MAX_LINE_CHARS) or HARD_MAX_LINE_CHARS)
                    top_font_cfg = (self.highlight_style if is_top_hl else self.default_style).get('font_path', '')
                    is_top_upper = bool(
                        (self.highlight_style if is_top_hl else self.default_style).get('uppercase', False)
                        or (self.preset_data or {}).get('uppercase', False)
                    )
                    top_vis_ratio = measure_visual_width_ratio(
                        top_text,
                        font_path_or_name=top_font_cfg,
                        max_chars=max(eff_max_chars, 18),
                        is_uppercase=is_top_upper,
                    )
                    shrink_factor = 1.0
                    if is_top_hl and not (dyn_top_font and dyn_top_font.get('enabled', True)):
                        char_count = len(top_text.strip())
                        if char_count > 11:
                            shrink_factor = min(shrink_factor, max(0.75, 11.0 / char_count))
                    if (
                        top_vis_ratio > SAFE_MARGIN_VISUAL_MAX_RATIO
                        and not (is_top_hl and dyn_top_font and dyn_top_font.get('enabled', True))
                        and not (not is_top_hl and self.default_style.get('fixed_scale', False))
                    ):
                        shrink_factor = min(shrink_factor, max(0.72, 1.02 / top_vis_ratio))
                    if shrink_factor < 0.999 and isinstance(top_scale, dict) and 'x' in top_scale and 'y' in top_scale:
                        top_scale['x'] = float(top_scale['x']) * shrink_factor
                        top_scale['y'] = float(top_scale['y']) * shrink_factor

                    top_seg = {
                        "id": str(uuid.uuid4()).upper(),
                        "material_id": top_mat_id,
                        "target_timerange": {
                            "start": t_start,
                            "duration": dur
                        },
                        "source_timerange": None,
                        "render_timerange": {"start": 0, "duration": 0},
                        "clip": {
                            'scale': top_scale,
                            'transform': {'x': getattr(self, 'x_top', 0.0), 'y': self.y_top},
                            'rotation': 0.0,
                            'flip': {'vertical': False, 'horizontal': False},
                            'alpha': 1.0
                        },
                        "extra_material_refs": extra_refs,
                        "uniform_scale": {"on": True, "value": 1.0},
                        "state": 0,
                        "speed": 1.0,
                        "visible": True
                    }
                    top_track['segments'].append(top_seg)
                    total_top += 1

            bot_info = item.get('bot')
            if bot_info and bot_info.get('text'):
                bot_text = clean_subtitle_text(bot_info['text'], keep_punctuation=getattr(self, 'keep_punctuation', False))
                if bot_text and not re.search(r'[\wáéíóúÁÉÍÓÚñÑüÜ]', bot_text):
                    bot_text = ""
                if self.highlight_style.get('uppercase', False) or (self.preset_data and self.preset_data.get('uppercase', False)):
                    bot_text = bot_text.upper()
                b_start = bot_info.get('start', 0)
                b_end = bot_info.get('end', 0)
                if top_info and top_info.get('end'):
                    b_end = min(b_end, top_info['end'])
                if bot_text and b_end > b_start:
                    dur = b_end - b_start
                    bot_starts.append(b_start)

                    style_to_use = copy.deepcopy(self.highlight_style)
                    neg_col = self.highlight_style.get('negative_color') or self.default_style.get('negative_color')
                    neg_rgb = self.highlight_style.get('negative_rgb_color') or self.default_style.get('negative_rgb_color')
                    if neg_col and neg_rgb:
                        is_neg = (bot_info.get('tone') == 'negative') or self._is_negative_term(bot_text)
                        if is_neg:
                            style_to_use['color'] = neg_col
                            style_to_use['rgb_color'] = neg_rgb

                    bot_mat_id = self._create_text_material(data, bot_text, style_to_use, is_highlight=True)
                    anim_ref = self._create_animation(data, dur)
                    extra_refs = [anim_ref] if anim_ref else []

                    # Safe margin safeguard: dynamically scale down highlight only when dynamic_font_size is NOT active
                    bot_scale = copy.deepcopy(self.bot_scale)
                    dyn_font = self.highlight_style.get('dynamic_font_size')
                    if not (dyn_font and dyn_font.get('enabled', True)):
                        char_count = len(bot_text.strip())
                        if char_count > 11:
                            shrink_factor = max(0.75, 11.0 / char_count)
                            if isinstance(bot_scale, dict) and 'x' in bot_scale and 'y' in bot_scale:
                                bot_scale['x'] = float(bot_scale['x']) * shrink_factor
                                bot_scale['y'] = float(bot_scale['y']) * shrink_factor

                    eff_bot_y = self.y_bottom
                    dyn_y_cfg = self.highlight_style.get('dynamic_y') or (self.preset_data.get('bottom', {}).get('dynamic_y') if self.preset_data else None)
                    if dyn_y_cfg and dyn_y_cfg.get('enabled', True):
                        top_text_str = top_info.get('text', '') if (top_info and isinstance(top_info, dict)) else ""
                        descenders = set('pqgyj')
                        has_top_descenders = any(c in descenders for c in top_text_str.lower())
                        has_tall_numbers = any(term.isdigit() and len(term) >= 4 for term in bot_text.split()) or len([c for c in bot_text if c.isdigit()]) >= 4
                        sz_used = get_effective_font_size(style_to_use, bot_text)

                        if not top_text_str:
                            eff_bot_y = float(dyn_y_cfg.get('solo_y', self.y_bottom))
                        elif sz_used >= 21.0:
                            if has_top_descenders:
                                eff_bot_y = float(dyn_y_cfg.get('size22_descender_y', dyn_y_cfg.get('descender_y', -0.1200)))
                            else:
                                eff_bot_y = float(dyn_y_cfg.get('size22_y', dyn_y_cfg.get('standard_y', -0.1138)))
                        elif has_tall_numbers:
                            eff_bot_y = float(dyn_y_cfg.get('tall_numbers_y', dyn_y_cfg.get('standard_y', self.y_bottom)))
                        elif has_top_descenders:
                            eff_bot_y = float(dyn_y_cfg.get('descender_y', dyn_y_cfg.get('standard_y', self.y_bottom)))
                        elif bot_text.islower() and not any(c.isdigit() for c in bot_text) and len(bot_text) <= 14 and 'compact_y' in dyn_y_cfg:
                            eff_bot_y = float(dyn_y_cfg.get('compact_y', dyn_y_cfg.get('standard_y', self.y_bottom)))
                        else:
                            eff_bot_y = float(dyn_y_cfg.get('standard_y', self.y_bottom))

                    bot_seg = {
                        "id": str(uuid.uuid4()).upper(),
                        "material_id": bot_mat_id,
                        "target_timerange": {
                            "start": b_start,
                            "duration": dur
                        },
                        "source_timerange": None,
                        "render_timerange": {"start": 0, "duration": 0},
                        "clip": {
                            'scale': bot_scale,
                            'transform': {'x': getattr(self, 'x_bottom', 0.0), 'y': eff_bot_y},
                            'rotation': 0.0,
                            'flip': {'vertical': False, 'horizontal': False},
                            'alpha': 1.0
                        },
                        "extra_material_refs": extra_refs,
                        "uniform_scale": {"on": True, "value": 1.0},
                        "state": 0,
                        "speed": 1.0,
                        "visible": True
                    }
                    bot_track['segments'].append(bot_seg)
                    total_bot += 1

            # Sticker Accompaniment
            stk_info = item.get('sticker')
            if stk_track is not None and stk_info and stk_info.get('resource_id') and stk_info.get('duration', 0) > 0:
                stk_mat_id = self._create_sticker_material(data, stk_info)
                stk_seg = {
                    "id": str(uuid.uuid4()).upper(),
                    "material_id": stk_mat_id,
                    "target_timerange": {
                        "start": stk_info['start'],
                        "duration": stk_info['duration']
                    },
                    "source_timerange": None,
                    "render_timerange": {"start": 0, "duration": 0},
                    "clip": {
                        'scale': copy.deepcopy(stk_info.get('scale', {'x': 1.0, 'y': 1.0})),
                        'transform': copy.deepcopy(stk_info.get('transform', {'x': 0.0, 'y': 0.0})),
                        'rotation': float(stk_info.get('rotation', 0.0)),
                        'flip': {'vertical': False, 'horizontal': False},
                        'alpha': 1.0
                    },
                    "extra_material_refs": [],
                    "uniform_scale": {"on": True, "value": 1.0},
                    "state": 0,
                    "speed": 1.0,
                    "visible": True
                }
                stk_track['segments'].append(stk_seg)

        # Accompaniment Fail-Safe Guarantee: 100% of Bot segments must be accompanied by Top
        top_segs = top_track.get('segments', [])
        bot_segs = bot_track.get('segments', [])
        _mat_text_map: Dict[str, str] = {}
        for _tm in data.get('materials', {}).get('texts', []):
            _mid = _tm.get('id')
            if _mid:
                try:
                    _mat_text_map[_mid] = json.loads(_tm.get('content') or '{}').get('text', '')
                except Exception:
                    _mat_text_map[_mid] = ''
        for b_seg in bot_segs:
            b_tr = b_seg.get('target_timerange', {})
            b_st = b_tr.get('start', 0)
            b_dur = b_tr.get('duration', 0)
            b_et = b_st + b_dur

            covering = [
                t for t in top_segs
                if t.get('target_timerange', {}).get('start', 0) <= b_st + 50000
                and (t.get('target_timerange', {}).get('start', 0) + t.get('target_timerange', {}).get('duration', 0)) >= b_et - 50000
            ]
            if not covering:
                preceding = [
                    t for t in top_segs
                    if t.get('target_timerange', {}).get('start', 0) <= b_st + 50000
                    and (b_st - (t.get('target_timerange', {}).get('start', 0) + t.get('target_timerange', {}).get('duration', 0))) <= 250000
                    and _strip_edge_punct(_mat_text_map.get(t.get('material_id', ''), '')).lower() not in {'y', 'e', 'o', 'u'}
                    and not t.get('extra_material_refs')
                ]
                if preceding:
                    closest = max(preceding, key=lambda t: t.get('target_timerange', {}).get('start', 0))
                    c_st = closest.get('target_timerange', {}).get('start', 0)
                    next_tops = [t for t in top_segs if t.get('target_timerange', {}).get('start', 0) > c_st]
                    max_allowed = min([t.get('target_timerange', {}).get('start', 0) for t in next_tops]) if next_tops else b_et
                    closest['target_timerange']['duration'] = max(closest['target_timerange']['duration'], min(b_et, max_allowed) - c_st)

        # STRICT ANTI-COLLISION CLAMP:
        # Absolutely guarantees that NO two segments on the same track ever overlap in time.
        # This prevents CapCut from ever creating a 3rd text track ("escalera de 3").
        tracks_to_clamp = [top_track, bot_track]
        if stk_track:
            tracks_to_clamp.append(stk_track)
        for trk in tracks_to_clamp:
            trk_segs = trk.get('segments', [])
            for i in range(len(trk_segs) - 1):
                cur_st = trk_segs[i]['target_timerange']['start']
                cur_dur = trk_segs[i]['target_timerange']['duration']
                next_st = trk_segs[i + 1]['target_timerange']['start']
                if cur_st + cur_dur > next_st:
                    trk_segs[i]['target_timerange']['duration'] = max(0, next_st - cur_st)

        # Orphan bottom highlight vertical alignment: if no Top text overlaps a Bot highlight,
        # promote its Y position up to self.y_top so it doesn't float low over empty space.
        dyn_y_cfg = self.highlight_style.get('dynamic_y', {})
        if not (isinstance(dyn_y_cfg, dict) and dyn_y_cfg.get('enabled')):
            final_top_segs = top_track.get('segments', [])
            for b_seg in bot_track.get('segments', []):
                b_tr = b_seg.get('target_timerange', {})
                b_st = b_tr.get('start', 0)
                b_dur = b_tr.get('duration', 0)
                b_et = b_st + b_dur
                if b_dur <= 0:
                    continue
                has_top_overlap = any(
                    min(b_et, t.get('target_timerange', {}).get('start', 0) + t.get('target_timerange', {}).get('duration', 0))
                    - max(b_st, t.get('target_timerange', {}).get('start', 0)) > 50000
                    for t in final_top_segs
                )
                if not has_top_overlap:
                    b_seg.setdefault('clip', {}).setdefault('transform', {})['y'] = self.y_top

        if getattr(self, 'sound_fx', {}).get('enabled', True) and bot_starts:
            vol = float(self.sound_fx.get('volume', 0.65))
            snd_name = self.sound_fx.get('name', 'Click_Mouse_Click_02(864360)')
            snd_path = self.sound_fx.get('path')
            snd_file = self.sound_fx.get('filename', '')
            if not snd_path or not os.path.isfile(snd_path):
                snd_path = get_default_click_sound_path(sound_name=snd_name, filename=snd_file)

            self._add_click_sound_fx(data, bot_starts, volume=vol, sound_name=snd_name, sound_path=snd_path)

        is_upper_required = (
            (self.default_style.get('uppercase', False) and self.highlight_style.get('uppercase', False))
            or (self.preset_data and self.preset_data.get('uppercase', False))
            or self.default_style.get('uppercase', False)
        )
        if is_upper_required:
            for t_mat in data.get('materials', {}).get('texts', []):
                rec_txt = t_mat.get('recognize_text', '')
                if rec_txt:
                    t_mat['recognize_text'] = rec_txt.upper()
                c_raw = t_mat.get('content', '')
                if c_raw:
                    try:
                        c_obj = json.loads(c_raw)
                        c_obj['text'] = c_obj.get('text', '').upper()
                        if 'styles' in c_obj and len(c_obj['styles']) == 1:
                            c_obj['styles'][0]['range'] = [0, len(c_obj['text'])]
                        new_c = json.dumps(c_obj, ensure_ascii=False, separators=(',', ':'))
                        t_mat['content'] = new_c
                        t_mat['base_content'] = new_c
                    except Exception:
                        pass
                if 'words' in t_mat and isinstance(t_mat['words'], dict) and 'text' in t_mat['words']:
                    t_mat['words']['text'] = [w.upper() for w in t_mat['words']['text']]

        self._extend_last_subtitle_to_video_end(project.data)
        project._parse_subtitles()
        return total_top, total_bot

    def _consolidate_number_segments(
        self,
        raw_items: List[Dict[str, Any]],
        max_chars: int = HARD_MAX_LINE_CHARS,
        max_words: int = 3
    ) -> List[Dict[str, Any]]:
        """
        Consolidates consecutive subtitle segments when a spoken number was split across them,
        converting the words to digits and merging the timeline segments into a single segment.
        """
        if not raw_items:
            return []

        import re
        result = []
        i = 0
        n = len(raw_items)

        number_continuators = {
            'y', 'diez', 'veinte', 'treinta', 'cuarenta', 'cincuenta',
            'sesenta', 'setenta', 'ochenta', 'noventa',
            'ciento', 'doscientos', 'doscientas', 'trescientos', 'trescientas',
            'cuatrocientos', 'cuatrocientas', 'quinientos', 'quinientas',
            'seiscientos', 'seiscientas', 'setecientos', 'setecientas',
            'ochocientos', 'ochocientas', 'novecientos', 'novecientas', 'mil'
        }

        def _check_split_percentage(text_a: str, text_b: str):
            # Case 1: text_a ends with '<num> por' or '<num> x', text_b starts with 'ciento / cien / 100'
            m1 = re.search(r'(.*?)\b(\d+)\s+(?:por|x)\s*([?!\'"\)\]\}]*)$', text_a, flags=re.IGNORECASE)
            if m1:
                prefix = m1.group(1)
                num = m1.group(2)
                punct = m1.group(3)
                m2 = re.match(r'^(?:ciento|cien|100)\b\s*(.*)$', text_b, flags=re.IGNORECASE)
                if m2:
                    rem_b = m2.group(1).strip()
                    new_a = f"{prefix}{num}%{punct}".strip()
                    return new_a, rem_b

            # Case 2: text_a ends with '<num>', text_b starts with 'por ciento / por cien / por 100 / porciento / x 100 / x ciento'
            m3 = re.search(r'(.*?)\b(\d+)\s*([?!\'"\)\]\}]*)$', text_a, flags=re.IGNORECASE)
            if m3:
                prefix = m3.group(1)
                num = m3.group(2)
                punct = m3.group(3)
                m4 = re.match(r'^(?:por\s+ciento|por\s+cien|por\s+100|porciento|x\s+100|x\s+ciento)\b\s*(.*)$', text_b, flags=re.IGNORECASE)
                if m4:
                    rem_b = m4.group(1).strip()
                    new_a = f"{prefix}{num}%{punct}".strip()
                    return new_a, rem_b

            return None

        while i < n:
            curr = raw_items[i]
            curr_text = curr['text']

            # Check for split percentage between curr and raw_items[i + 1]
            if i + 1 < n:
                next_item = raw_items[i + 1]
                cand_a = convert_spanish_numbers_to_digits(curr_text)
                cand_b = convert_spanish_numbers_to_digits(next_item['text'])
                pct_split = _check_split_percentage(cand_a, cand_b)
                if pct_split:
                    new_a, rem_b = pct_split
                    if not rem_b:
                        fused_item = {
                            'index': len(result),
                            'item': curr.get('item'),
                            'text': new_a,
                            'start': curr['start'],
                            'end': next_item['end'],
                            'duration': next_item['end'] - curr['start'],
                            'words': curr.get('words'),
                            'absorbed_indices': [next_item['index']]
                        }
                        result.append(fused_item)
                        i += 2
                        continue
                    else:
                        combined_test = f"{new_a} {rem_b}"
                        if len(combined_test) <= max_chars and len(combined_test.split()) <= max_words:
                            fused_item = {
                                'index': len(result),
                                'item': curr.get('item'),
                                'text': combined_test,
                                'start': curr['start'],
                                'end': next_item['end'],
                                'duration': next_item['end'] - curr['start'],
                                'words': curr.get('words'),
                                'absorbed_indices': [next_item['index']]
                            }
                            result.append(fused_item)
                            i += 2
                            continue
                        else:
                            curr_copy = dict(curr)
                            curr_copy['text'] = new_a
                            curr_copy['index'] = len(result)
                            result.append(curr_copy)

                            raw_items[i + 1]['text'] = rem_b
                            if raw_items[i + 1].get('item'):
                                raw_items[i + 1]['item'].text = rem_b
                            i += 1
                            continue

            merged_count = 0
            raw_candidate_text = curr_text
            candidate_end = curr['end']
            converted_candidate = convert_spanish_numbers_to_digits(curr_text)

            j = i + 1
            while j < n:
                next_item = raw_items[j]
                next_text = next_item['text']
                test_raw = f"{raw_candidate_text} {next_text}"

                converted_cand = convert_spanish_numbers_to_digits(raw_candidate_text)
                converted_next = convert_spanish_numbers_to_digits(next_text)
                converted_test = convert_spanish_numbers_to_digits(test_raw)

                digits_cand = re.findall(r'\b\d+\b', converted_cand)
                digits_next = re.findall(r'\b\d+\b', converted_next)
                digits_test = re.findall(r'\b\d+\b', converted_test)

                # Check if combining them resolves a split number
                has_split = False
                if digits_test and digits_test != (digits_cand + digits_next):
                    has_split = True
                elif raw_candidate_text.lower().split() and raw_candidate_text.lower().split()[-1] in number_continuators and digits_test:
                    has_split = True

                if has_split:
                    test_words = converted_test.split()
                    if len(converted_test) <= max_chars and len(test_words) <= max_words:
                        raw_candidate_text = test_raw
                        converted_candidate = converted_test
                        candidate_end = next_item['end']
                        merged_count += 1
                        j += 1
                        continue
                break

            if merged_count > 0:
                fused_item = {
                    'index': len(result),
                    'item': curr.get('item'),
                    'text': converted_candidate,
                    'start': curr['start'],
                    'end': candidate_end,
                    'duration': candidate_end - curr['start'],
                    'words': curr.get('words'),
                    'absorbed_indices': [raw_items[k]['index'] for k in range(i + 1, i + 1 + merged_count)]
                }
                result.append(fused_item)
                i += 1 + merged_count
            else:
                curr_copy = dict(curr)
                curr_copy['text'] = convert_spanish_numbers_to_digits(curr_text)
                curr_copy['index'] = len(result)
                result.append(curr_copy)
                i += 1

        return result

    @staticmethod
    def _normalize_forced_brand_text(text: str, phrases: List[str], all_upper: bool = False) -> str:
        """Restores canonical casing (e.g. 'Gala Unique') for preset always-highlighted brand phrases."""
        if not text or not phrases:
            return text
        out = text
        if any(p and p.strip().lower() == 'gala unique' for p in phrases):
            out = normalize_gala_brand_text(out, all_upper=all_upper)
        for phrase in phrases:
            if not phrase:
                continue
            target = phrase.upper() if all_upper else phrase
            out = re.sub(
                r'(?<!\w)' + re.escape(phrase) + r'(?!\w)',
                lambda _m, t=target: t,
                out,
                flags=re.IGNORECASE,
            )
        return out

    @staticmethod
    def _normalize_words_for_forced_phrases(
        words_data: Any,
        phrases: List[str],
        all_upper: bool = False
    ) -> Any:
        """Expands fused CapCut brand transcriptions (e.g. 'galaunick' -> 'Gala', ' ', 'Unique') in word timing metadata."""
        if not isinstance(words_data, dict) or 'text' not in words_data or not phrases:
            return words_data
        has_gala_brand = any(p and p.strip().lower() == 'gala unique' for p in phrases)
        if not has_gala_brand:
            return words_data

        orig_t = list(words_data.get('text', []))
        orig_s = list(words_data.get('start_time', []))
        orig_e = list(words_data.get('end_time', []))
        if not orig_t or len(orig_s) != len(orig_t) or len(orig_e) != len(orig_t):
            return words_data

        gala_label = 'GALA' if all_upper else 'Gala'
        uniq_label = 'UNIQUE' if all_upper else 'Unique'
        fused_pat = re.compile(r'^(?P<lead>[^\wáéíóúÁÉÍÓÚñÑüÜ]*)(?P<core>gala(?:[yj]?un[iy](?:ck|ke|ch|c|k|x|q|g)?|unique))(?P<trail>[^\wáéíóúÁÉÍÓÚñÑüÜ]*)$', re.IGNORECASE)

        new_t, new_s, new_e = [], [], []
        changed = False
        idx = 0
        while idx < len(orig_t):
            w_tok = str(orig_t[idx])
            s_ms = int(orig_s[idx])
            e_ms = int(orig_e[idx])
            m = fused_pat.match(w_tok)
            if m:
                changed = True
                lead, trail = m.group('lead'), m.group('trail')
                mid_ms = s_ms + int(round((e_ms - s_ms) * 0.42))
                new_t.extend([f"{lead}{gala_label}", ' ', f"{uniq_label}{trail}"])
                new_s.extend([s_ms, mid_ms, mid_ms])
                new_e.extend([mid_ms, mid_ms, e_ms])
                idx += 1
                continue

            # Also check adjacent non-space tokens: 'Gala' + ' ' + 'Unik'/'Unix'/'Unic'
            bare = re.sub(r'[^\wáéíóúÁÉÍÓÚñÑüÜ]', '', w_tok.lower())
            if bare == 'gala':
                j = idx + 1
                while j < len(orig_t) and not str(orig_t[j]).strip():
                    j += 1
                if j < len(orig_t):
                    nxt_tok = str(orig_t[j])
                    nxt_m = re.match(r'^([^\wáéíóúÁÉÍÓÚñÑüÜ]*)([\wáéíóúÁÉÍÓÚñÑüÜ]+)([^\wáéíóúÁÉÍÓÚñÑüÜ]*)$', nxt_tok)
                    if nxt_m and nxt_m.group(2).lower() in GALA_UNIQUE_SECOND_WORDS:
                        w_fixed = re.sub(r'gala', gala_label, w_tok, flags=re.IGNORECASE)
                        n_fixed = f"{nxt_m.group(1)}{uniq_label}{nxt_m.group(3)}"
                        if w_fixed != w_tok or n_fixed != nxt_tok:
                            changed = True
                        new_t.append(w_fixed)
                        new_s.append(s_ms)
                        new_e.append(e_ms)
                        for sp in range(idx + 1, j):
                            new_t.append(orig_t[sp])
                            new_s.append(int(orig_s[sp]))
                            new_e.append(int(orig_e[sp]))
                        new_t.append(n_fixed)
                        new_s.append(int(orig_s[j]))
                        new_e.append(int(orig_e[j]))
                        idx = j + 1
                        continue

            new_t.append(orig_t[idx])
            new_s.append(s_ms)
            new_e.append(e_ms)
            idx += 1

        if not changed:
            return words_data
        out_w = copy.deepcopy(words_data)
        out_w['text'] = new_t
        out_w['start_time'] = new_s
        out_w['end_time'] = new_e
        return out_w

    @staticmethod
    def _match_forced_highlight(text: str, phrases: List[str], all_upper: bool = False) -> Optional[str]:
        """Returns canonical phrase if any forced brand/highlight phrase appears in text."""
        if not text or not phrases:
            return None
        for phrase in phrases:
            if not phrase:
                continue
            if re.search(r'(?<!\w)' + re.escape(phrase) + r'(?!\w)', text, flags=re.IGNORECASE):
                return phrase.upper() if all_upper else phrase
        return None

    @staticmethod
    def _strip_last_word_metadata(words_data: Any) -> Any:
        if not isinstance(words_data, dict) or 'text' not in words_data:
            return words_data
        nw = copy.deepcopy(words_data)
        txts = list(nw.get('text', []))
        while txts and not str(txts[-1]).strip():
            txts.pop()
            for k in ('start_time', 'end_time'):
                if isinstance(nw.get(k), list) and nw[k]:
                    nw[k].pop()
        if txts:
            txts.pop()
            for k in ('start_time', 'end_time'):
                if isinstance(nw.get(k), list) and nw[k]:
                    nw[k].pop()
        while txts and not str(txts[-1]).strip():
            txts.pop()
            for k in ('start_time', 'end_time'):
                if isinstance(nw.get(k), list) and nw[k]:
                    nw[k].pop()
        nw['text'] = txts
        return nw

    @staticmethod
    def _prepend_word_metadata(words_data: Any, word_str: str, added_ms: int) -> Any:
        if not isinstance(words_data, dict) or 'text' not in words_data:
            return words_data
        nw = copy.deepcopy(words_data)
        shift_ms = max(50, int(added_ms))
        nw['text'] = [word_str, ' '] + list(nw.get('text', []))
        nw['start_time'] = [0, shift_ms] + [int(s) + shift_ms for s in nw.get('start_time', [])]
        nw['end_time'] = [shift_ms, shift_ms] + [int(e) + shift_ms for e in nw.get('end_time', [])]
        return nw

    @staticmethod
    def _merge_words_metadata(curr: Dict[str, Any], nxt: Dict[str, Any]) -> Any:
        w1 = curr.get('words')
        w2 = nxt.get('words')
        if not (isinstance(w1, dict) and isinstance(w2, dict) and 'text' in w1 and 'text' in w2):
            return w1 or w2
        merged = copy.deepcopy(w1)
        offset_ms = max(0, int((nxt['start'] - curr['start']) // 1000))
        if merged.get('text'):
            prev_end_ms = int(merged['end_time'][-1]) if merged.get('end_time') else offset_ms
            merged['text'].append(' ')
            merged.get('start_time', []).append(prev_end_ms)
            merged.get('end_time', []).append(max(prev_end_ms, offset_ms))
        merged['text'].extend(list(w2.get('text', [])))
        merged.setdefault('start_time', []).extend(int(s) + offset_ms for s in w2.get('start_time', []))
        merged.setdefault('end_time', []).extend(int(e) + offset_ms for e in w2.get('end_time', []))
        return merged

    @classmethod
    def _regroup_forced_phrases_in_items(
        cls,
        raw_items: List[Dict[str, Any]],
        phrases: List[str],
        all_upper: bool = False
    ) -> List[Dict[str, Any]]:
        """
        Ensures multi-word forced brand phrases (e.g. 'Gala Unique') stay together
        within a single segment so leading context ('En clínica') remains on top and
        'Gala Unique' is highlighted together below.
        """
        if not raw_items or not phrases:
            return raw_items

        multi_phrases = [p.split() for p in phrases if len(p.split()) == 2]
        has_gala_brand = any(p and p.strip().lower() == 'gala unique' for p in phrases)
        items = [dict(it) for it in raw_items]
        for it in items:
            it['words'] = cls._normalize_words_for_forced_phrases(it.get('words'), phrases, all_upper=all_upper)
            it['text'] = cls._normalize_forced_brand_text(it.get('text', ''), phrases, all_upper=all_upper)

        if not multi_phrases:
            return items

        i = 0
        while i < len(items) - 1:
            curr = items[i]
            nxt = items[i + 1]
            c_toks = curr.get('text', '').split()
            n_toks = nxt.get('text', '').split()
            gap_us = nxt['start'] - curr['end']
            if not c_toks or not n_toks or gap_us > 600000 or curr['text'].rstrip().endswith(('.', '?', '!')):
                i += 1
                continue

            c_last_bare = re.sub(r'^[¿¡"\'\(\[\{.,;:?!]+|[¿¡"\'\)\]\},.;:?!]+$', '', c_toks[-1].lower())
            n_first_bare = re.sub(r'^[¿¡"\'\(\[\{.,;:?!]+|[¿¡"\'\)\]\},.;:?!]+$', '', n_toks[0].lower())
            matched_pair = any(c_last_bare == pw[0].lower() and n_first_bare == pw[1].lower() for pw in multi_phrases)
            if not matched_pair and has_gala_brand:
                matched_pair = (c_last_bare == 'gala' and n_first_bare in GALA_UNIQUE_SECOND_WORDS)
            if not matched_pair:
                i += 1
                continue

            rem_toks = c_toks[:-1]
            rem_first_bare = re.sub(r'^[¿¡"\'\(\[\{.,;:?!]+|[¿¡"\'\)\]\},.;:?!]+$', '', rem_toks[0].lower()) if rem_toks else ''
            keep_curr_as_prefix = (
                len(rem_toks) >= 2
                or (len(rem_toks) == 1 and len(rem_first_bare) >= 4 and rem_first_bare not in PROCLITIC_ORPHAN_WORDS)
            )
            if keep_curr_as_prefix and not re.search(r'[.,;:?!]$', c_toks[-1]):
                moved_word = c_toks[-1]
                w_start, _ = find_phrase_timing(curr['start'], curr['duration'], curr.get('words'), curr['text'], moved_word)
                split_us = max(curr['start'] + 150000, min(w_start, curr['end'] - 120000))
                if split_us < curr['end']:
                    old_nxt_start = nxt['start']
                    curr['text'] = " ".join(rem_toks).strip()
                    curr['end'] = split_us
                    curr['duration'] = curr['end'] - curr['start']
                    curr['words'] = cls._strip_last_word_metadata(curr.get('words'))

                    nxt['start'] = min(old_nxt_start, split_us)
                    nxt['duration'] = nxt['end'] - nxt['start']
                    nxt['text'] = cls._normalize_forced_brand_text(
                        f"{moved_word} {nxt['text']}".strip(),
                        phrases,
                        all_upper=all_upper,
                    )
                    added_ms = int((old_nxt_start - nxt['start']) // 1000)
                    nxt['words'] = cls._prepend_word_metadata(nxt.get('words'), moved_word, added_ms)
                    i += 1
                    continue

            # Otherwise merge curr + nxt so 'Gala Unique' stays intact without leaving an orphan preposition
            curr['words'] = cls._merge_words_metadata(curr, nxt)
            curr['text'] = cls._normalize_forced_brand_text(
                f"{curr['text']} {nxt['text']}".strip(),
                phrases,
                all_upper=all_upper,
            )
            curr['end'] = nxt['end']
            curr['duration'] = curr['end'] - curr['start']
            items.pop(i + 1)

        for idx, it in enumerate(items):
            it['index'] = idx
        return items

    def _strip_existing_step_tracks(self, draft_data: Dict[str, Any]) -> None:
        """Elimina pistas y materiales previos de números de paso ('Pasos' / 'Pasos Audio') para idempotencia."""
        if not isinstance(draft_data, dict):
            return
        tracks = draft_data.get('tracks', [])
        removed_mat_ids = set()
        kept_tracks = []
        for trk in tracks:
            is_step_text = trk.get('type') == 'text' and trk.get('name') == STEP_BADGE_TRACK_NAME
            is_step_audio = trk.get('type') == 'audio' and trk.get('name') == STEP_AUDIO_TRACK_NAME
            if is_step_text:
                for seg in trk.get('segments', []):
                    if seg.get('material_id'):
                        removed_mat_ids.add(seg['material_id'])
                continue
            if is_step_audio:
                continue
            kept_tracks.append(trk)
        draft_data['tracks'] = kept_tracks

        materials = draft_data.get('materials', {})
        texts = materials.get('texts', [])
        if texts:
            materials['texts'] = [
                t for t in texts
                if t.get('recognize_task_id') != 'step_badge' and t.get('id') not in removed_mat_ids
            ]

    @staticmethod
    def _strip_existing_sfx_tracks(draft_data: Dict[str, Any]) -> None:
        """Elimina pistas previas gestionadas de SFX de subtítulos ('Efectos de Sonido', 'Efectos de Sonido 2+', 'Efectos de Sonido (Clicks)')."""
        if not isinstance(draft_data, dict):
            return
        tracks = draft_data.get('tracks', [])
        kept_tracks = []
        for trk in tracks:
            if trk.get('type') == 'audio':
                t_name = str(trk.get('name') or '').strip()
                if (
                    t_name == 'Efectos de Sonido'
                    or t_name == 'Efectos de Sonido (Clicks)'
                    or re.fullmatch(r'Efectos de Sonido \d+', t_name)
                ):
                    continue
            kept_tracks.append(trk)
        draft_data['tracks'] = kept_tracks

    @staticmethod
    def _get_video_cut_boundaries(draft_data: Dict[str, Any]) -> List[int]:
        """Devuelve la lista ordenada de cortes v_cut > 0 de la pista principal de video."""
        if not isinstance(draft_data, dict):
            return []
        cuts: List[int] = []
        for trk in draft_data.get('tracks', []):
            if trk.get('type') == 'video' and trk.get('segments'):
                for vseg in trk['segments']:
                    vst = int((vseg.get('target_timerange') or {}).get('start', 0) or 0)
                    if vst > 0:
                        cuts.append(vst)
                break
        return sorted(set(cuts))

    @classmethod
    def _split_items_at_video_cuts(
        cls,
        items: List[Dict[str, Any]],
        draft_data: Dict[str, Any],
        keep_punctuation: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Si un segmento ASR crudo cruza un corte de video v_cut (ej. 'también esto' con 'también'
        al final del clip 1 y 'esto' al inicio del clip 2), lo parte exactamente en ese límite
        para no mezclar palabras de dos clips distintos en una misma línea.
        """
        cuts = cls._get_video_cut_boundaries(draft_data)
        if not items or not cuts:
            return items

        current = list(items)
        for v_cut in cuts:
            next_items: List[Dict[str, Any]] = []
            for it in current:
                st_us = int(it['start'])
                et_us = int(it['end'])
                if not (st_us < v_cut - 180_000 and et_us > v_cut + 180_000):
                    next_items.append(it)
                    continue

                toks = _extract_word_tokens(it)
                if len(toks) < 2:
                    next_items.append(it)
                    continue

                best_k = None
                best_dist = 220_001
                for k in range(1, len(toks)):
                    dist = abs(int(toks[k]['start_us']) - v_cut)
                    if dist < best_dist:
                        best_dist = dist
                        best_k = k

                if best_k is None:
                    next_items.append(it)
                    continue

                left_item = _build_item_from_tokens(it, toks[:best_k], keep_punctuation=keep_punctuation)
                right_item = _build_item_from_tokens(it, toks[best_k:], keep_punctuation=keep_punctuation)
                if left_item and right_item:
                    left_item['end'] = v_cut
                    left_item['duration'] = max(80_000, v_cut - int(left_item['start']))
                    right_item['start'] = v_cut
                    right_item['duration'] = max(80_000, int(right_item['end']) - v_cut)
                    next_items.append(left_item)
                    next_items.append(right_item)
                else:
                    next_items.append(it)
            current = next_items

        for idx, it in enumerate(current):
            it['index'] = idx
        return current

    @staticmethod
    def _split_internal_clause_punctuation(
        items: List[Dict[str, Any]],
        keep_punctuation: bool = False,
        is_all_uppercase: bool = False,
        video_cuts: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Nunca deja el final de una oración/cláusula pegado al inicio de la siguiente en un mismo
        subtítulo (ej. 'al tuntún, hay' -> 'al tuntún,' + 'Hay'). Si el inicio desprendido es corto
        ('Hay') y el siguiente segmento admite unirse ('3 cosas'), los agrupa ('Hay 3 cosas').
        """
        if not items:
            return items

        out: List[Dict[str, Any]] = []
        for it in items:
            txt = (it.get('text') or '').strip()
            words_list = txt.split()
            split_pos = None
            if len(words_list) >= 2:
                for wi in range(len(words_list) - 1):
                    if words_list[wi].rstrip().endswith((',', '.', '?', '!', ';')):
                        split_pos = wi + 1
                        break

            if split_pos is None:
                out.append(it)
                continue

            toks = _extract_word_tokens(it)
            if len(toks) == len(words_list):
                left_toks = toks[:split_pos]
                right_toks = toks[split_pos:]
                left_item = _build_item_from_tokens(it, left_toks, keep_punctuation=keep_punctuation)
                right_item = _build_item_from_tokens(it, right_toks, keep_punctuation=keep_punctuation)
                if left_item and right_item:
                    if not is_all_uppercase:
                        _capitalize_item_first_word(right_item)
                    out.append(left_item)
                    out.append(right_item)
                    continue

            # Fallback proportional split when word tokens don't align 1:1
            left_txt = ' '.join(words_list[:split_pos]).strip()
            right_txt = ' '.join(words_list[split_pos:]).strip()
            if not is_all_uppercase:
                right_txt = _capitalize_leading_alpha(right_txt)
            st_us = int(it['start'])
            et_us = int(it['end'])
            dur_us = max(160_000, et_us - st_us)
            ratio = max(0.25, min(0.75, len(left_txt) / max(1, len(txt))))
            mid_us = st_us + int(dur_us * ratio)
            out.append({
                'index': len(out),
                'text': left_txt,
                'orig_text': left_txt,
                'start': st_us,
                'end': mid_us,
                'duration': mid_us - st_us,
                'words': {'text': [left_txt], 'start_time': [0], 'end_time': [max(1, (mid_us - st_us) // 1000)]},
            })
            out.append({
                'index': len(out),
                'text': right_txt,
                'orig_text': right_txt,
                'start': mid_us,
                'end': et_us,
                'duration': et_us - mid_us,
                'words': {'text': [right_txt], 'start_time': [0], 'end_time': [max(1, (et_us - mid_us) // 1000)]},
            })

        # Merge detached 1-word clause starter ('Hay', 'Pero', 'Y', 'Esto') into the following short segment ('3 cosas' -> 'Hay 3 cosas')
        cuts_list = list(video_cuts or [])
        merged: List[Dict[str, Any]] = []
        i = 0
        while i < len(out):
            cur = out[i]
            cur_words = cur['text'].split()
            crosses_cut = any(abs(int(cur['end']) - vc) <= 50_000 for vc in cuts_list)
            if (
                not crosses_cut
                and i + 1 < len(out)
                and len(cur_words) == 1
                and not cur['text'].rstrip().endswith((',', '.', '?', '!', ';'))
                and _strip_edge_punct(cur_words[0]).lower() in {'hay', 'pero', 'y', 'o', 'si', 'es', 'son', 'fue', 'esto', 'esta', 'este'}
            ):
                nxt = out[i + 1]
                gap_us = nxt['start'] - cur['end']
                nxt_txt = nxt['text']
                if not is_all_uppercase and nxt_txt:
                    nxt_first = _strip_edge_punct(nxt_txt.split()[0]).lower()
                    if nxt_first in COMMON_LOWERCASE_WORDS:
                        nxt_txt = nxt_txt[0].lower() + nxt_txt[1:]
                joined = f"{cur['text']} {nxt_txt}".strip()
                if gap_us <= 350_000 and len(joined) <= 15 and len(joined.split()) <= 3:
                    nxt['words'] = DualStyler._merge_words_metadata(cur, nxt)
                    nxt['text'] = joined
                    nxt['start'] = cur['start']
                    nxt['duration'] = nxt['end'] - nxt['start']
                    merged.append(nxt)
                    i += 2
                    continue
            merged.append(cur)
            i += 1

        for idx, it in enumerate(merged):
            it['index'] = idx
        return merged

    @staticmethod
    def _snap_items_to_video_cuts(
        items: List[Dict[str, Any]],
        draft_data: Dict[str, Any],
    ) -> None:
        """
        Alinea el inicio de los subtítulos con el inicio real de los clips de video:
        - Si el primer subtítulo arranca entre 1ms y 300ms y el primer clip arranca en 0, lo lleva a 0ms.
        - Para cada corte de clip v_cut > 0, ajusta bidireccionalmente (-180ms a +220ms) el subtítulo
          cercano exactamente a v_cut y recorta/ajusta el subtítulo anterior para terminar en v_cut.
        """
        if not items or not isinstance(draft_data, dict):
            return

        first_clip_start = None
        video_cuts: List[int] = []
        for trk in draft_data.get('tracks', []):
            if trk.get('type') == 'video' and trk.get('segments'):
                for vseg in trk['segments']:
                    vst = int((vseg.get('target_timerange') or {}).get('start', 0) or 0)
                    if first_clip_start is None or vst < first_clip_start:
                        first_clip_start = vst
                    if vst > 0:
                        video_cuts.append(vst)
                break

        # 1. Snap first subtitle to 0ms when first video clip starts at 0 and subtitle lags <= 300ms
        if first_clip_start == 0 and 0 < items[0]['start'] <= 300_000:
            lead_ms = int(items[0]['start'] // 1000)
            items[0]['start'] = 0
            items[0]['duration'] = items[0]['end']
            wd0 = items[0].get('words')
            if isinstance(wd0, dict) and lead_ms > 0:
                wd0 = copy.deepcopy(wd0)
                wd0['start_time'] = [int(s) + lead_ms for s in wd0.get('start_time', [])]
                wd0['end_time'] = [int(e) + lead_ms for e in wd0.get('end_time', [])]
                items[0]['words'] = wd0

        if not video_cuts:
            return

        # 2. Bidirectional snap on every jump-cut
        video_cuts.sort()
        snapped_indices = set()
        for v_cut in video_cuts:
            best_k = None
            best_dist = 220_001
            for k, it in enumerate(items):
                if k in snapped_indices:
                    continue
                st_us = it['start']
                et_us = it['end']
                diff_us = st_us - v_cut  # negative = starts before cut, positive = starts after cut
                if not (-180_000 <= diff_us <= 220_000) or diff_us == 0:
                    continue
                if et_us <= v_cut + 120_000:
                    continue
                if k > 0 and items[k - 1]['start'] >= v_cut - 150_000:
                    continue
                dist = abs(diff_us)
                if dist < best_dist:
                    best_dist = dist
                    best_k = k

            if best_k is None:
                continue

            it = items[best_k]
            old_start = it['start']
            it['start'] = v_cut
            it['duration'] = it['end'] - v_cut
            shift_ms = int((v_cut - old_start) // 1000)
            wd = it.get('words')
            if isinstance(wd, dict) and shift_ms != 0:
                wd = copy.deepcopy(wd)
                wd['start_time'] = [max(0, int(s) - shift_ms) for s in wd.get('start_time', [])]
                wd['end_time'] = [max(1, int(e) - shift_ms) for e in wd.get('end_time', [])]
                it['words'] = wd

            if best_k > 0:
                prev_it = items[best_k - 1]
                if prev_it['end'] > v_cut or (v_cut - prev_it['end']) <= 180_000:
                    prev_it['end'] = v_cut
                    prev_it['duration'] = max(80_000, prev_it['end'] - prev_it['start'])
                    pwd = prev_it.get('words')
                    if isinstance(pwd, dict) and len(pwd.get('end_time') or []) == 1:
                        pwd = copy.deepcopy(pwd)
                        pwd['end_time'][0] = min(int(pwd['end_time'][0]), max(1, int(prev_it['duration'] // 1000)))
                        prev_it['words'] = pwd
            snapped_indices.add(best_k)

    @staticmethod
    def _extend_last_subtitle_to_video_end(draft_data: Dict[str, Any]) -> None:
        """
        Extiende el último subtítulo (y cualquier capa simultánea que cierre con él)
        hasta el final exacto del último clip de video para evitar huecos al cierre.
        """
        if not isinstance(draft_data, dict):
            return

        video_end_us = 0
        for trk in draft_data.get('tracks', []):
            if trk.get('type') == 'video' and trk.get('segments'):
                video_end_us = max(
                    int((s.get('target_timerange') or {}).get('start', 0) or 0)
                    + int((s.get('target_timerange') or {}).get('duration', 0) or 0)
                    for s in trk['segments']
                )
                break

        if video_end_us <= 0:
            dur_us = int(draft_data.get('duration', 0) or 0)
            if dur_us > 0:
                video_end_us = dur_us
        if video_end_us <= 0:
            return

        materials = draft_data.get('materials', {})
        texts_by_id = {t.get('id'): t for t in materials.get('texts', []) if isinstance(t, dict) and t.get('id')}
        draft_dur = int(draft_data.get('duration', 0) or 0)

        sub_segs: List[Dict[str, Any]] = []
        for trk in draft_data.get('tracks', []):
            if trk.get('type') == 'text' and not is_non_subtitle_text_track(trk, texts_by_id=texts_by_id, draft_duration_us=draft_dur):
                for seg in trk.get('segments', []):
                    tr = seg.get('target_timerange')
                    if isinstance(tr, dict) and int(tr.get('duration', 0) or 0) > 0:
                        sub_segs.append(seg)

        if not sub_segs:
            return

        max_end_us = max(
            int(s['target_timerange']['start']) + int(s['target_timerange']['duration'])
            for s in sub_segs
        )
        if video_end_us <= max_end_us:
            return

        # Extend all subtitle layers that terminate at the final subtitle boundary
        for seg in sub_segs:
            tr = seg['target_timerange']
            seg_end = int(tr['start']) + int(tr['duration'])
            if abs(max_end_us - seg_end) <= 50_000:
                tr['duration'] = video_end_us - int(tr['start'])

    def _recover_sequential_subtitles(
        self,
        project: CapCutProject,
        is_all_uppercase: bool = False,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """
        Recolecta los subtítulos secuenciales desde 1..N pistas de subtítulos,
        eliminando duplicados solapados de Dual clásico y recortando capas
        estiradas de Subs Dinámicos al inicio del siguiente bloque hablado.
        """
        text_track_indices = self._get_subtitle_text_track_indices(project.data)
        text_tracks = [project.data['tracks'][i] for i in text_track_indices]

        is_multi_layered = False
        if len(text_tracks) >= 2:
            t0_intervals = [
                (s['target_timerange']['start'], s['target_timerange']['start'] + s['target_timerange']['duration'])
                for s in text_tracks[0].get('segments', [])
            ]
            for extra_trk in text_tracks[1:]:
                for s in extra_trk.get('segments', []):
                    st_e = s['target_timerange']['start']
                    et_e = st_e + s['target_timerange']['duration']
                    for st0, et0 in t0_intervals:
                        if max(st0, st_e) < min(et0, et_e):
                            is_multi_layered = True
                            break
                    if is_multi_layered:
                        break
                if is_multi_layered:
                    break

        if is_multi_layered:
            first_text_idx = text_track_indices[0]
            sub_idx_set = set(text_track_indices)
            top_subs = [s for s in project.subtitles if s.track_index == first_text_idx]
            other_subs = [s for s in project.subtitles if s.track_index in sub_idx_set and s.track_index != first_text_idx]

            def _norm_alnum(t: str) -> str:
                return re.sub(r'[^\wáéíóúÁÉÍÓÚñÑüÜ]+', ' ', (t or '').lower()).strip()

            recovered_subs = []
            for s2 in other_subs:
                n2 = _norm_alnum(s2.text)
                if not n2:
                    continue
                s2_st, s2_et = s2.start_us, s2.start_us + s2.duration_us
                duplicated = False
                for s0 in top_subs:
                    s0_st, s0_et = s0.start_us, s0.start_us + s0.duration_us
                    if max(s0_st, s2_st) < min(s0_et, s2_et) + 150000:
                        n0 = _norm_alnum(s0.text)
                        if n2 == n0 or re.search(r'(?<!\w)' + re.escape(n2) + r'(?!\w)', n0):
                            duplicated = True
                            break
                if not duplicated:
                    recovered_subs.append(s2)
            subs = top_subs + recovered_subs
        else:
            subs = list(project.subtitles)

        subs = sorted(subs, key=lambda s: (s.start_us, s.track_index))
        if not subs:
            return [], is_multi_layered

        UNFINISHED_ENDINGS = {
            'el', 'la', 'los', 'las', 'un', 'una', 'unos', 'unas',
            'de', 'del', 'a', 'al', 'en', 'con', 'por', 'para', 'sin', 'sobre', 'tras',
            'hacia', 'hasta', 'desde', 'contra', 'entre',
            'y', 'e', 'ni', 'o', 'u', 'que', 'pero', 'aunque', 'porque', 'como', 'cuando', 'donde', 'si'
        }

        raw_items: List[Dict[str, Any]] = []
        for idx, s in enumerate(subs):
            is_start = True
            if idx > 0 and raw_items:
                prev_txt = raw_items[-1]['text'].strip()
                prev_words = prev_txt.split()
                if prev_words and prev_words[-1].lower().rstrip('?!,.:;') in UNFINISHED_ENDINGS:
                    is_start = False
            txt = clean_subtitle_text(s.text, is_sentence_start=is_start, keep_punctuation=getattr(self, 'keep_punctuation', False))
            if is_all_uppercase:
                txt = txt.upper()
            w_data = s.text_material.get('words')
            if is_all_uppercase and w_data and isinstance(w_data, dict) and 'text' in w_data:
                w_data = copy.deepcopy(w_data)
                w_data['text'] = [w.upper() for w in w_data.get('text', [])]
            if txt and s.duration_us > 0:
                raw_items.append({
                    'index': len(raw_items),
                    'item': s,
                    'text': txt,
                    'orig_text': s.text,
                    'raw_asr_text': s.text,
                    'start': s.start_us,
                    'end': s.start_us + s.duration_us,
                    'duration': s.duration_us,
                    'words': w_data
                })

        if is_multi_layered and len(raw_items) > 1:
            for k in range(len(raw_items) - 1):
                if raw_items[k]['end'] > raw_items[k + 1]['start'] and raw_items[k]['start'] < raw_items[k + 1]['start']:
                    raw_items[k]['end'] = raw_items[k + 1]['start']
                    raw_items[k]['duration'] = raw_items[k]['end'] - raw_items[k]['start']
                    # Keep 1-slot synthetic word end_time consistent with trimmed duration
                    wd = raw_items[k].get('words')
                    if isinstance(wd, dict) and len(wd.get('end_time') or []) == 1:
                        wd = copy.deepcopy(wd)
                        wd['end_time'][0] = min(int(wd['end_time'][0]), max(1, int(raw_items[k]['duration'] // 1000)))
                        raw_items[k]['words'] = wd

        raw_items = self._split_items_at_video_cuts(
            raw_items,
            project.data,
            keep_punctuation=getattr(self, 'keep_punctuation', False),
        )
        self._snap_items_to_video_cuts(raw_items, project.data)

        for idx, it in enumerate(raw_items):
            it['index'] = idx
        return raw_items, is_multi_layered

    def _resolve_openrouter_client(
        self,
        highlighter: Optional[Any] = None,
        openrouter_key: Optional[str] = None,
        model: Optional[str] = None,
    ) -> Optional[OpenRouterClient]:
        """Resuelve la clave y modelo activos de OpenRouter reutilizando config de UI/entorno."""
        effective_key = (
            openrouter_key
            or (getattr(highlighter, 'api_key', None) if getattr(highlighter, 'provider', None) == 'openrouter' else None)
            or os.environ.get('OPENROUTER_API_KEY')
        )
        cfg_model = None
        if not effective_key or not model:
            cfg_p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.cc_subs_pro_config.json')
            if os.path.isfile(cfg_p):
                try:
                    with open(cfg_p, 'r', encoding='utf-8') as f:
                        cfg_d = json.load(f)
                        if not effective_key:
                            effective_key = cfg_d.get('openrouter_key') or cfg_d.get('api_key')
                        cfg_model = cfg_d.get('openrouter_model') or cfg_d.get('model')
                except Exception:
                    pass
        if not effective_key:
            return None
        chosen_model = model or getattr(highlighter, 'model', None) or cfg_model or DEFAULT_MODEL
        return OpenRouterClient(api_key=effective_key, model=chosen_model)

    def _get_step_badge_style(self) -> Dict[str, Any]:
        """Obtiene el estilo de letra destacada del doctor/preset activo para los números de paso."""
        for candidate in (
            getattr(self, 'highlight_cfg', None),
            getattr(self, 'highlight_style', None),
            getattr(self, 'escalera_cfg', None),
            getattr(self, 'default_style', None),
        ):
            if isinstance(candidate, dict) and (
                candidate.get('font_path') or candidate.get('font_name') or candidate.get('rgb_color')
            ):
                return copy.deepcopy(candidate)
        return copy.deepcopy(getattr(self, 'highlight_style', None) or getattr(self, 'default_style', None) or {})

    @staticmethod
    def _build_step_badge_plan(
        raw_items: List[Dict[str, Any]],
        step_detections: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """
        Convierte las detecciones contextuales de OpenRouter en segmentos con tiempo exacto:
        - Empiezan en el segmento/palabra donde se pronuncia el número de paso.
        - Duran hasta que empieza el siguiente número (si el discurso continúa en la secuencia)
          o hasta que el hablante deja de hablar de ese paso.
        """
        if not raw_items or not step_detections:
            return []

        idx_to_pos = {item.get('index', pos): pos for pos, item in enumerate(raw_items)}
        n_items = len(raw_items)
        max_bridge_gap_us = 2500000  # 2.5s puente continuo entre un paso y el siguiente

        resolved: List[Dict[str, Any]] = []
        for det in step_detections:
            s_pos = det.get('start_pos')
            if s_pos is None or not (0 <= s_pos < n_items):
                s_pos = idx_to_pos.get(det.get('start_index'))
            e_pos = det.get('end_pos')
            if e_pos is None or not (0 <= e_pos < n_items):
                e_pos = idx_to_pos.get(det.get('end_index'), s_pos)
            if s_pos is None or e_pos is None or not (0 <= s_pos <= e_pos < n_items):
                continue

            try:
                num_val = int(det['number'])
            except (TypeError, ValueError):
                continue

            s_pos, _, _, start_us = _resolve_step_start_in_items(raw_items, s_pos, e_pos, num_val)
            end_us = int(raw_items[e_pos]['end'])
            resolved.append({
                'number': str(det['number']),
                's_pos': s_pos,
                'start': start_us,
                'end': end_us,
            })

        step_plan: List[Dict[str, Any]] = []
        for i, entry in enumerate(resolved):
            start_us = entry['start']
            end_us = entry['end']
            if i + 1 < len(resolved):
                nxt = resolved[i + 1]
                if nxt['s_pos'] > entry['s_pos'] or nxt['start'] > start_us:
                    next_start_us = nxt['start']
                    if (next_start_us - end_us) <= max_bridge_gap_us and next_start_us > start_us:
                        end_us = next_start_us
                    end_us = min(end_us, next_start_us)

            if end_us - start_us < 250000:
                continue

            step_plan.append({
                'number': entry['number'],
                'start': start_us,
                'end': end_us,
                'duration': end_us - start_us,
            })

        return step_plan

    @staticmethod
    def _prepare_step_numbers_and_clean_items(
        raw_items: List[Dict[str, Any]],
        step_detections: Optional[List[Dict[str, Any]]],
        keep_punctuation: bool = False,
        is_all_uppercase: bool = False,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], set]:
        """Build step badge plan and strip spoken bare cardinal step digits from subtitle text/timing."""
        if not raw_items or not step_detections:
            return raw_items, [], set()

        step_plan = DualStyler._build_step_badge_plan(raw_items, step_detections)
        idx_to_pos = {item.get('index', pos): pos for pos, item in enumerate(raw_items)}
        n_items = len(raw_items)

        cleaned = []
        for it in raw_items:
            it_copy = dict(it)
            if isinstance(it.get('words'), dict):
                it_copy['words'] = copy.deepcopy(it['words'])
            cleaned.append(it_copy)

        removed_positions = set()
        capitalize_after = set()
        split_replacements: Dict[int, List[Dict[str, Any]]] = {}
        stripped_tokens_lower = set()

        for det in step_detections:
            s_pos = det.get('start_pos')
            if s_pos is None or not (0 <= s_pos < n_items):
                s_pos = idx_to_pos.get(det.get('start_index'))
            e_pos = det.get('end_pos')
            if e_pos is None or not (0 <= e_pos < n_items):
                e_pos = idx_to_pos.get(det.get('end_index'), s_pos)
            if s_pos is None or e_pos is None or not (0 <= s_pos <= e_pos < n_items):
                continue

            try:
                num_val = int(det['number'])
            except (TypeError, ValueError):
                continue

            s_pos, _, _, _ = _resolve_step_start_in_items(cleaned, s_pos, e_pos, num_val)
            if s_pos in removed_positions or s_pos in split_replacements:
                continue

            toks = _extract_word_tokens(cleaned[s_pos])
            tok_idx, can_strip = _find_step_token_in_tokens(toks, num_val)
            if tok_idx is None:
                continue

            num_tok = toks[tok_idx]
            if not can_strip:
                nxt_toks = _extract_word_tokens(cleaned[s_pos + 1]) if (s_pos + 1) < len(cleaned) else []
                nxt_first_bare = _strip_edge_punct(nxt_toks[0]['word']).lower() if nxt_toks else ""
                if (
                    (s_pos + 1) < len(cleaned)
                    and nxt_first_bare not in _STEP_SUBJECT_VERBS
                    and _is_standalone_step_header_tokens(toks, tok_idx)
                ):
                    removed_positions.add(s_pos)
                    capitalize_after.add(s_pos)
                    stripped_tokens_lower.add(_strip_edge_punct(num_tok['word']).lower())
                    stripped_tokens_lower.add(str(num_val))
                    header_phrase = " ".join(_strip_edge_punct(t['word']).lower() for t in toks if t.get('word'))
                    if header_phrase:
                        stripped_tokens_lower.add(header_phrase)
                continue

            stripped_tokens_lower.add(_strip_edge_punct(num_tok['word']).lower())
            stripped_tokens_lower.add(str(num_val))

            left_toks = toks[:tok_idx]
            right_toks = toks[tok_idx + 1:]

            # Preserve opening ¿ / ¡ if attached to a stripped leading numeral
            if right_toks:
                num_w = num_tok['word']
                if num_w.startswith(('¿', '¡')) and not right_toks[0]['word'].startswith(('¿', '¡')):
                    right_toks[0]['word'] = num_w[0] + right_toks[0]['word']

            orig_start = int(cleaned[s_pos]['start'])
            orig_end = int(cleaned[s_pos]['end'])
            num_start = int(num_tok['start_us'])

            if not left_toks and not right_toks:
                removed_positions.add(s_pos)
                capitalize_after.add(s_pos)
            elif not left_toks and right_toks:
                if not is_all_uppercase:
                    right_toks[0]['word'] = _capitalize_leading_alpha(right_toks[0]['word'])
                new_it = _build_item_from_tokens(cleaned[s_pos], right_toks, keep_punctuation=keep_punctuation)
                delayed_start = int(new_it['start'])
                if (orig_end - orig_start) >= 220000 and (orig_end - delayed_start) < 220000:
                    safe_start = max(orig_start, orig_end - 220000)
                    delta_ms = max(0, (delayed_start - safe_start) // 1000)
                    new_it['start'] = safe_start
                    words_d = new_it.get('words')
                    if isinstance(words_d, dict):
                        words_d['start_time'] = [int(x) + delta_ms for x in words_d.get('start_time', [])]
                        words_d['end_time'] = [int(x) + delta_ms for x in words_d.get('end_time', [])]
                if (orig_end - int(new_it['end'])) < 100000:
                    new_it['end'] = max(int(new_it['start']) + 150000, orig_end)
                new_it['duration'] = max(0, int(new_it['end']) - int(new_it['start']))
                cleaned[s_pos] = new_it
            elif left_toks and not right_toks:
                new_it = _build_item_from_tokens(cleaned[s_pos], left_toks, keep_punctuation=keep_punctuation)
                if num_start - orig_start >= 220000:
                    trimmed_end = min(orig_end, num_start)
                else:
                    trimmed_end = min(orig_end, max(orig_start + 220000, num_start))
                new_it['end'] = max(int(new_it['start']) + 150000, trimmed_end)
                new_it['duration'] = max(0, int(new_it['end']) - int(new_it['start']))
                last_left_bare = _strip_edge_punct(left_toks[-1]['word']).lower()
                if last_left_bare not in _PROCLITIC_NO_CAP_WORDS:
                    capitalize_after.add(s_pos)
                cleaned[s_pos] = new_it
            else:
                left_it = _build_item_from_tokens(cleaned[s_pos], left_toks, keep_punctuation=keep_punctuation)
                if num_start - orig_start >= 220000:
                    left_end = min(int(right_toks[0]['start_us']), num_start)
                    left_it['end'] = max(int(left_it['start']) + 150000, left_end)
                    left_it['duration'] = max(0, int(left_it['end']) - int(left_it['start']))

                last_left_bare = _strip_edge_punct(left_toks[-1]['word']).lower()
                if not is_all_uppercase and last_left_bare not in _PROCLITIC_NO_CAP_WORDS:
                    right_toks[0]['word'] = _capitalize_leading_alpha(right_toks[0]['word'])
                right_tpl = dict(cleaned[s_pos])
                right_tpl['item'] = None
                right_it = _build_item_from_tokens(right_tpl, right_toks, keep_punctuation=keep_punctuation)
                if (orig_end - int(right_it['end'])) < 100000:
                    right_it['end'] = max(int(right_it['start']) + 150000, orig_end)
                right_it['duration'] = max(0, int(right_it['end']) - int(right_it['start']))
                split_replacements[s_pos] = [left_it, right_it]

        final_items: List[Dict[str, Any]] = []
        pending_cap = False
        for pos, it in enumerate(cleaned):
            if pos in removed_positions:
                if pos in capitalize_after:
                    pending_cap = True
                continue
            if pos in split_replacements:
                final_items.extend(split_replacements[pos])
                pending_cap = pos in capitalize_after
                continue
            if pending_cap and not is_all_uppercase:
                _capitalize_item_first_word(it)
                pending_cap = False
            final_items.append(it)
            pending_cap = pos in capitalize_after

        for idx, it in enumerate(final_items):
            it['index'] = idx

        return final_items, step_plan, stripped_tokens_lower

    def _run_step_number_preparation(
        self,
        raw_items: List[Dict[str, Any]],
        openrouter_key: Optional[str] = None,
        highlighter: Optional[Any] = None,
        model: Optional[str] = None,
        ai_phrases: Optional[List[Any]] = None,
        is_all_uppercase: bool = False,
    ) -> Tuple[List[Dict[str, Any]], Optional[List[Dict[str, Any]]], Optional[List[Any]]]:
        """Detect step numbers with OpenRouter before subtitle styling and strip bare step digits."""
        client = self._resolve_openrouter_client(highlighter=highlighter, openrouter_key=openrouter_key, model=model)
        if not client:
            return raw_items, None, ai_phrases
        try:
            detections = client.detect_step_numbers(raw_items)
        except Exception as e:
            logger.warning(f"Step number detection failed: {e}")
            return raw_items, [], ai_phrases

        if detections is None:
            return raw_items, [], ai_phrases

        cleaned_items, step_plan, stripped_nums = self._prepare_step_numbers_and_clean_items(
            raw_items,
            detections,
            keep_punctuation=getattr(self, 'keep_punctuation', False),
            is_all_uppercase=is_all_uppercase,
        )

        filtered_phrases = ai_phrases
        if ai_phrases and stripped_nums:
            filtered_phrases = []
            for entry in ai_phrases:
                raw_p = entry.get('phrase', '') if isinstance(entry, dict) else str(entry)
                p_bare = _strip_edge_punct(str(raw_p)).lower()
                if p_bare and p_bare in stripped_nums:
                    continue
                filtered_phrases.append(entry)

        return cleaned_items, step_plan, filtered_phrases

    def _build_top_plan_entries_for_safe_margins(
        self,
        item_template: Optional[Dict[str, Any]],
        text: str,
        start_us: int,
        end_us: int,
        max_chars: int,
        max_words: int = 3,
        is_all_uppercase: bool = False,
        keep_punctuation: bool = False,
    ) -> List[Dict[str, Any]]:
        """Split wide or overly dense top text at word boundaries so lines stay balanced within margins."""
        cleaned = clean_subtitle_text(text, preserve_case=is_all_uppercase, keep_punctuation=keep_punctuation)
        if not cleaned:
            return []

        cand_item: Dict[str, Any] = {
            'text': cleaned,
            'start': int(start_us),
            'end': int(end_us),
            'duration': max(0, int(end_us) - int(start_us)),
        }

        if isinstance(item_template, dict) and item_template.get('words'):
            orig_toks = _extract_word_tokens(item_template)
            seg_words = cleaned.split()
            if len(orig_toks) == len(seg_words):
                cand_item['words'] = copy.deepcopy(item_template['words'])
            elif orig_toks and 0 < len(seg_words) < len(orig_toks):
                seg_bares = [_strip_edge_punct(w).lower() for w in seg_words]
                orig_bares = [_strip_edge_punct(t['word']).lower() for t in orig_toks]
                matched_toks = None
                if orig_bares[:len(seg_bares)] == seg_bares:
                    matched_toks = orig_toks[:len(seg_bares)]
                elif orig_bares[-len(seg_bares):] == seg_bares and orig_toks[-len(seg_bares)]['start_us'] >= int(start_us) - 100000:
                    matched_toks = orig_toks[-len(seg_bares):]
                else:
                    for off in range(len(orig_bares) - len(seg_bares) + 1):
                        if orig_bares[off:off + len(seg_bares)] == seg_bares:
                            matched_toks = orig_toks[off:off + len(seg_bares)]
                            break
                if matched_toks:
                    w_text: List[str] = []
                    w_start: List[int] = []
                    w_end: List[int] = []
                    base_us = int(start_us)
                    for idx_t, tok in enumerate(matched_toks):
                        if idx_t > 0:
                            w_text.append(' ')
                            w_start.append(max(0, (matched_toks[idx_t - 1]['end_us'] - base_us) // 1000))
                            w_end.append(max(0, (tok['start_us'] - base_us) // 1000))
                        w_text.append(tok['word'])
                        w_start.append(max(0, (tok['start_us'] - base_us) // 1000))
                        w_end.append(max(0, (tok['end_us'] - base_us) // 1000))
                    cand_item['words'] = {'text': w_text, 'start_time': w_start, 'end_time': w_end}

        font_cfg = self.default_style.get('font_path', '')
        pieces = split_wide_segment_for_safe_margins(
            cand_item,
            max_chars=max_chars,
            max_words=max_words,
            font_path=font_cfg,
            is_uppercase=is_all_uppercase,
            keep_punctuation=keep_punctuation,
        )

        out: List[Dict[str, Any]] = []
        for p in pieces:
            p_txt = clean_subtitle_text(p.get('text', ''), preserve_case=is_all_uppercase, keep_punctuation=keep_punctuation)
            if not p_txt:
                continue
            out.append({
                'top': {
                    'text': p_txt,
                    'start': int(p['start']),
                    'end': int(p['end']),
                },
                'bot': None,
                'sticker': None,
            })
        return out

    @staticmethod
    def _sync_inline_track0_segments(
        project: CapCutProject,
        subs: List[SubtitleItem],
        first_text_idx: Optional[int],
        raw_items: List[Dict[str, Any]],
    ) -> None:
        """Synchronize Track 0 inline segments with modified, merged, removed, or split items."""
        surviving_seg_ids = set()
        for item in raw_items:
            it_obj = item.get('item')
            if it_obj and getattr(it_obj, 'segment', None):
                tr = it_obj.segment.setdefault('target_timerange', {})
                tr['start'] = item['start']
                tr['duration'] = item['duration']
                if item.get('words') and getattr(it_obj, 'text_material', None) is not None:
                    it_obj.text_material['words'] = item['words']
                if 'id' in it_obj.segment:
                    surviving_seg_ids.add(it_obj.segment['id'])
            elif first_text_idx is not None and subs:
                tpl_sub = subs[0]
                new_mat_id = str(uuid.uuid4()).upper()
                new_mat = copy.deepcopy(tpl_sub.text_material)
                new_mat['id'] = new_mat_id
                if item.get('words'):
                    new_mat['words'] = item['words']
                project.data.setdefault('materials', {}).setdefault('texts', []).append(new_mat)
                new_seg = copy.deepcopy(tpl_sub.segment)
                new_seg_id = str(uuid.uuid4()).upper()
                new_seg['id'] = new_seg_id
                new_seg['material_id'] = new_mat_id
                new_seg['target_timerange'] = {'start': item['start'], 'duration': item['duration']}
                project.data['tracks'][first_text_idx].setdefault('segments', []).append(new_seg)
                new_sub = SubtitleItem(first_text_idx, new_seg, new_mat)
                item['item'] = new_sub
                surviving_seg_ids.add(new_seg_id)

        if first_text_idx is not None:
            trk = project.data['tracks'][first_text_idx]
            trk['segments'] = [seg for seg in trk.get('segments', []) if seg.get('id') in surviving_seg_ids]
            trk['segments'].sort(key=lambda seg: seg.get('target_timerange', {}).get('start', 0))

    def _apply_step_badges_to_project(
        self,
        project: CapCutProject,
        step_plan: List[Dict[str, Any]],
    ) -> int:
        """Inserta los números de paso en la esquina superior izquierda con Mini zoom y Enter / Click."""
        data = project.data
        self._strip_existing_step_tracks(data)
        if not step_plan:
            return 0

        badge_style = self._get_step_badge_style()
        tracks = data.setdefault('tracks', [])
        badge_track = {
            "id": str(uuid.uuid4()).upper(),
            "type": "text",
            "flag": 1,
            "attribute": 0,
            "name": STEP_BADGE_TRACK_NAME,
            "is_default_name": False,
            "segments": [],
        }

        text_indices = [i for i, t in enumerate(tracks) if t.get('type') == 'text']
        insert_pos = max(text_indices) + 1 if text_indices else len(tracks)
        tracks.insert(insert_pos, badge_track)

        enter_starts: List[int] = []
        for idx, step in enumerate(step_plan):
            start_us = int(step['start'])
            end_us = int(step['end'])
            if idx + 1 < len(step_plan):
                end_us = min(end_us, int(step_plan[idx + 1]['start']))
            dur_us = end_us - start_us
            if dur_us < 250000:
                continue

            mat_id = self._create_text_material(
                data,
                str(step['number']),
                badge_style,
                is_highlight=True,
                recognize_task_id="step_badge",
                mat_type="text",
                force_font_size=STEP_BADGE_FONT_SIZE,
            )
            anim_ref = self._create_animation_from_config(data, STEP_MINI_ZOOM_ANIM, duration_us=dur_us)
            extra_refs = [anim_ref] if anim_ref else []

            badge_track['segments'].append({
                "id": str(uuid.uuid4()).upper(),
                "material_id": mat_id,
                "target_timerange": {"start": start_us, "duration": dur_us},
                "source_timerange": None,
                "render_timerange": {"start": 0, "duration": 0},
                "clip": {
                    "scale": {"x": 1.0, "y": 1.0},
                    "transform": {"x": STEP_BADGE_POS_X, "y": STEP_BADGE_POS_Y},
                    "rotation": 0.0,
                    "flip": {"vertical": False, "horizontal": False},
                    "alpha": 1.0,
                },
                "extra_material_refs": extra_refs,
                "uniform_scale": {"on": True, "value": 1.0},
                "state": 0,
                "speed": 1.0,
                "visible": True,
                "render_index": 14500,
            })
            enter_starts.append(start_us)

        if enter_starts:
            self._add_sound_track_fx(
                data,
                enter_starts,
                volume=float(STEP_ENTER_SOUND_CFG['volume']),
                sound_name=STEP_ENTER_SOUND_CFG['name'],
                sound_path=get_step_enter_sound_path(),
                duration_us=int(STEP_ENTER_SOUND_CFG['duration']),
                track_name=STEP_AUDIO_TRACK_NAME,
                effect_id=STEP_ENTER_SOUND_CFG['effect_id'],
            )
            return len(enter_starts)

        self._strip_existing_step_tracks(data)
        return 0

    def _detect_and_apply_step_badges(
        self,
        project: CapCutProject,
        raw_items: List[Dict[str, Any]],
        openrouter_key: Optional[str] = None,
        highlighter: Optional[Any] = None,
        model: Optional[str] = None,
        log_fn=None,
        precomputed_step_plan: Optional[List[Dict[str, Any]]] = None,
    ) -> int:
        """Analiza el contexto del guion con OpenRouter antes de insertar números de paso."""
        if precomputed_step_plan is not None:
            step_plan = precomputed_step_plan
        else:
            client = self._resolve_openrouter_client(highlighter=highlighter, openrouter_key=openrouter_key, model=model)
            if not client:
                return 0
            try:
                detections = client.detect_step_numbers(raw_items)
            except Exception as e:
                logger.warning(f"Step number detection failed: {e}")
                return 0

            if detections is None:
                return 0

            step_plan = self._build_step_badge_plan(raw_items, detections)

        if not step_plan:
            if log_fn:
                log_fn("[-] OpenRouter analizó el contexto: sin secuencia de pasos numerados (se omiten números sueltos).")
            return 0

        added = self._apply_step_badges_to_project(project, step_plan)
        if added and log_fn:
            nums_preview = ", ".join(s['number'] for s in step_plan[:added])
            log_fn(f"[+] Pasos numerados aplicados en esquina sup. izquierda ({nums_preview}) con Mini zoom + Enter / Click.")
        return added

    @staticmethod
    def _cleanup_plan_orphan_tops(
        plan: List[Dict[str, Any]],
        eff_max_chars: int,
        eff_max_words: int,
        is_all_uppercase: bool = False,
    ) -> None:
        """
        Rescues stray 1-word top-only functional orphans ('Y', 'de', 'para', 'con', etc.)
        left behind after step stripping or highlight extraction without ever touching
        paired top+bot entries or 'top is None' solo-bottom entries.
        """
        changed = True
        while changed and len(plan) > 1:
            changed = False
            i = 0
            while i < len(plan):
                item = plan[i]
                cur_top = item.get('top')
                if (
                    not cur_top
                    or item.get('bot') is not None
                    or item.get('sticker') is not None
                    or cur_top.get('is_highlight')
                ):
                    i += 1
                    continue

                cur_txt = (cur_top.get('text') or '').strip()
                cur_words = cur_txt.split()
                if len(cur_words) != 1 or _strip_edge_punct(cur_words[0]).lower() not in STRICT_ORPHAN_WORDS:
                    i += 1
                    continue

                cur_ends_sent = cur_txt.rstrip().endswith(('.', '?', '!'))
                merged = False

                # Prefer forward merge into adjacent top-only entry
                if i + 1 < len(plan) and not cur_ends_sent:
                    nxt_item = plan[i + 1]
                    nxt_top = nxt_item.get('top')
                    if (
                        nxt_top
                        and not nxt_top.get('is_highlight')
                        and nxt_item.get('bot') is None
                    ):
                        gap = nxt_top['start'] - cur_top['end']
                        nxt_txt = (nxt_top.get('text') or '').strip()
                        if not is_all_uppercase and nxt_txt and not nxt_txt.startswith(('¿', '¡')):
                            m_cap = re.match(r'^([A-ZÁÉÍÓÚÑÜ])([^\s?!.,;:]*)(.*)$', nxt_txt)
                            if m_cap:
                                first_bare = _strip_edge_punct(m_cap.group(1) + m_cap.group(2)).lower()
                                if first_bare in COMMON_LOWERCASE_WORDS:
                                    nxt_txt = m_cap.group(1).lower() + m_cap.group(2) + m_cap.group(3)
                        joined = f"{cur_txt} {nxt_txt}".strip()
                        if (
                            gap <= 650000
                            and (len(nxt_txt.split()) + 1) <= (eff_max_words + 1)
                            and len(joined) <= max(eff_max_chars + 2, 15)
                        ):
                            nxt_top['start'] = min(cur_top['start'], nxt_top['start'])
                            nxt_top['text'] = joined
                            plan.pop(i)
                            merged = True
                            changed = True
                            continue

                # Fallback backward merge into preceding top-only entry
                if not merged and i > 0:
                    prev_item = plan[i - 1]
                    prev_top = prev_item.get('top')
                    if (
                        prev_top
                        and not prev_top.get('is_highlight')
                        and prev_item.get('bot') is None
                        and not cur_txt.startswith(('¿', '¡'))
                    ):
                        prev_txt = (prev_top.get('text') or '').strip()
                        gap = cur_top['start'] - prev_top['end']
                        joined_txt = cur_txt
                        if not is_all_uppercase and joined_txt and joined_txt[0].isupper():
                            if _strip_edge_punct(cur_words[0]).lower() in COMMON_LOWERCASE_WORDS:
                                joined_txt = joined_txt[0].lower() + joined_txt[1:]
                        joined = f"{prev_txt} {joined_txt}".strip()
                        if (
                            not prev_txt.rstrip().endswith(('.', '?', '!'))
                            and gap <= 500000
                            and (len(prev_txt.split()) + 1) <= (eff_max_words + 1)
                            and len(joined) <= max(eff_max_chars + 2, 15)
                        ):
                            prev_top['end'] = max(prev_top['end'], cur_top['end'])
                            prev_top['text'] = joined
                            plan.pop(i)
                            changed = True
                            continue

                i += 1

    def auto_dual_process(
        self,
        project: CapCutProject,
        highlighter=None,
        openrouter_key: Optional[str] = None,
        model: Optional[str] = None,
        min_pacing_sec: float = 3.0,
        max_pacing_sec: float = 5.0,
        max_chars_per_line: int = HARD_MAX_LINE_CHARS,
        max_words_per_line: int = 3,
        log_fn=None,
        dynamic_subs: Optional[bool] = None,
    ) -> Tuple[int, int]:
        """
        Acoustically locked subtitle generator:
        - If dynamic_subs is enabled: executes multi-layer Dynamic Subs styling across any doctor preset.
        - If layout == 'inline': executes single-track inline rich-text styling with descansos (e.g. Jose Podólogo).
        - If layout == 'dual': executes dual-track top/bottom styling.
        """
        use_dynamic = bool(dynamic_subs) if dynamic_subs is not None else bool(getattr(self, 'dynamic_subs', False))
        if use_dynamic:
            return self.auto_dynamic_process(
                project=project,
                highlighter=highlighter,
                openrouter_key=openrouter_key,
                model=model,
                min_pacing_sec=min_pacing_sec,
                max_pacing_sec=max_pacing_sec,
                max_chars_per_line=max_chars_per_line,
                max_words_per_line=max_words_per_line,
                log_fn=log_fn,
            )

        if getattr(self, 'layout', 'dual') == 'inline':
            return self.auto_inline_process(
                project=project,
                highlighter=highlighter,
                openrouter_key=openrouter_key,
                model=model,
                min_pacing_sec=min_pacing_sec,
                max_pacing_sec=max_pacing_sec,
                max_chars_per_line=max_chars_per_line,
                max_words_per_line=max_words_per_line,
                log_fn=log_fn
            )
        elif getattr(self, 'layout', 'dual') == 'template':
            return self.auto_template_process(
                project=project,
                highlighter=highlighter,
                openrouter_key=openrouter_key,
                model=model,
                min_pacing_sec=min_pacing_sec,
                max_pacing_sec=max_pacing_sec,
                max_chars_per_line=max_chars_per_line,
                max_words_per_line=max_words_per_line,
                log_fn=log_fn
            )
        elif getattr(self, 'layout', 'dual') in ('dentok', 'escalera'):
            return self.auto_dentok_process(
                project=project,
                highlighter=highlighter,
                openrouter_key=openrouter_key,
                model=model,
                min_pacing_sec=min_pacing_sec,
                max_pacing_sec=max_pacing_sec,
                max_chars_per_line=max_chars_per_line,
                max_words_per_line=max_words_per_line,
                log_fn=log_fn
            )

        pacing_cfg = getattr(self, 'pacing', {})
        if (min_pacing_sec == 3.0 or min_pacing_sec is None) and 'min_seconds' in pacing_cfg:
            min_pacing_sec = float(pacing_cfg['min_seconds'])
        if (max_pacing_sec == 5.0 or max_pacing_sec is None) and 'max_seconds' in pacing_cfg:
            max_pacing_sec = float(pacing_cfg['max_seconds'])

        # Reiniciar pistas previas de pasos y SFX gestionados para idempotencia
        self._strip_existing_step_tracks(project.data)
        self._strip_existing_sfx_tracks(project.data)
        project._parse_subtitles()

        is_all_uppercase = (
            (self.default_style.get('uppercase', False) and self.highlight_style.get('uppercase', False))
            or (self.preset_data and self.preset_data.get('uppercase', False))
        )

        raw_items, is_already_dual = self._recover_sequential_subtitles(
            project,
            is_all_uppercase=is_all_uppercase,
        )

        if not raw_items:
            logger.warning("No subtitles found to process.")
            return 0, 0

        # Consolidate split numbers and convert words to digits
        eff_max_chars = int(self.margins.get('max_chars_per_line') or max_chars_per_line or HARD_MAX_LINE_CHARS)
        eff_max_words = int(self.margins.get('max_words_per_line') or max_words_per_line or 3)
        eff_max_hl_chars = int(self.margins.get('max_highlight_chars') or max(16, eff_max_chars))
        raw_items = self._consolidate_number_segments(raw_items, max_chars=eff_max_chars, max_words=eff_max_words)
        forced_phrases = list(getattr(self, 'always_highlight_phrases', []) or [])
        if forced_phrases:
            raw_items = self._regroup_forced_phrases_in_items(
                raw_items,
                forced_phrases,
                all_upper=is_all_uppercase,
            )
        raw_items = rebalance_subtitle_segments(
            raw_items,
            max_chars=eff_max_chars,
            max_words=eff_max_words,
            keep_punctuation=getattr(self, 'keep_punctuation', False)
        )
        self._snap_items_to_video_cuts(raw_items, project.data)

        # Check for OpenRouter AI Processing (Corrección de mayúsculas, ¿?, y selección de highlights)
        ai_phrases = []
        effective_key = openrouter_key or (getattr(highlighter, 'api_key', None) if getattr(highlighter, 'provider', None) == 'openrouter' else None) or os.environ.get('OPENROUTER_API_KEY')
        if effective_key:
            try:
                m = model or getattr(highlighter, 'model', None) or DEFAULT_MODEL
                if log_fn:
                    log_fn(f"[*] Conectando con OpenRouter ({m})...")
                client = OpenRouterClient(api_key=effective_key, model=m)
                ai_res = client.process_subtitles(raw_items, keep_punctuation=getattr(self, 'keep_punctuation', False))
                if ai_res:
                    # Align AI corrections strictly to original acoustic word slots via SequenceMatcher
                    # Prevents index-shifting and guarantees 100% voice synchronization
                    corrected_subs = ai_res.get('corrected_subtitles', [])
                    align_ai_corrections_to_raw_items(raw_items, corrected_subs, keep_punctuation=getattr(self, 'keep_punctuation', False))

                    # Extract highlight phrases from AI response
                    idx_to_text = {item['index']: item['text'] for item in raw_items}
                    for h in ai_res.get('highlights', []):
                        p = convert_spanish_numbers_to_digits(clean_subtitle_text(h.get('phrase', '')))
                        tone = h.get('tone', 'normal')
                        if not p:
                            t_idx = h.get('target_index')
                            if t_idx is not None:
                                p = convert_spanish_numbers_to_digits(clean_subtitle_text(idx_to_text.get(t_idx, '')))
                        if p:
                            ai_phrases.append({'phrase': p, 'tone': tone, 'is_solo': bool(h.get('is_solo', False))})
                    msg = f"[OK] OpenRouter procesó {len(raw_items)} subtítulos y curó {len(ai_phrases)} palabras destacadas."

                    logger.info(msg)
                    if log_fn:
                        log_fn(msg)
                else:
                    msg = "[!] OpenRouter no devolvió resultados válidos. Usando generador acústico offline de respaldo..."
                    logger.warning(msg)
                    if log_fn:
                        log_fn(msg)
            except Exception as e:
                msg = f"[!] Error en OpenRouter ({e}). Usando generador acústico offline de respaldo..."
                logger.warning(msg)
                if log_fn:
                    log_fn(msg)

        raw_items = fix_question_marks_and_broken_tokens(
            raw_items,
            keep_punctuation=getattr(self, 'keep_punctuation', False)
        )

        if getattr(self, 'keep_punctuation', False):
            heuristic_punctuation_fallback(raw_items)

        raw_items = self._split_internal_clause_punctuation(
            raw_items,
            keep_punctuation=getattr(self, 'keep_punctuation', False),
            is_all_uppercase=is_all_uppercase,
            video_cuts=self._get_video_cut_boundaries(project.data),
        )

        raw_items, precomputed_step_plan, ai_phrases = self._run_step_number_preparation(
            raw_items,
            openrouter_key=openrouter_key,
            highlighter=highlighter,
            model=model,
            ai_phrases=ai_phrases,
            is_all_uppercase=is_all_uppercase,
        )

        forced_phrases = list(getattr(self, 'always_highlight_phrases', []) or [])
        if forced_phrases:
            raw_items = self._regroup_forced_phrases_in_items(
                raw_items,
                forced_phrases,
                all_upper=is_all_uppercase,
            )

        full_script = " ".join(item['text'] for item in raw_items)
        phrases_to_highlight = ai_phrases

        if not phrases_to_highlight and highlighter:
            try:
                suggested = highlighter.suggest_highlights(full_script, count=25)
                phrases_to_highlight = [clean_subtitle_text(p) for p in suggested if clean_subtitle_text(p)]
            except Exception as e:
                logger.warning(f"Highlighter error: {e}")

        if not phrases_to_highlight:
            from ai.highlighter import AIHighlighter
            hl = AIHighlighter(provider='heuristic')
            suggested = hl.suggest_highlights(full_script, count=25)
            phrases_to_highlight = [clean_subtitle_text(p) for p in suggested if clean_subtitle_text(p)]

        sanitized_phrases = []
        for entry in phrases_to_highlight:
            if isinstance(entry, dict):
                p_san = sanitize_highlight_phrase(entry.get('phrase', ''), max_chars=eff_max_hl_chars)
                if p_san:
                    entry_copy = dict(entry)
                    entry_copy['phrase'] = p_san
                    sanitized_phrases.append(entry_copy)
            else:
                p_san = sanitize_highlight_phrase(str(entry), max_chars=eff_max_hl_chars)
                if p_san:
                    sanitized_phrases.append(p_san)
        phrases_to_highlight = sanitized_phrases

        self._ensure_opening_3s_highlight(
            raw_items,
            phrases_to_highlight,
            forced_phrases=forced_phrases,
            eff_max_hl_chars=eff_max_hl_chars,
            is_all_uppercase=is_all_uppercase,
        )

        if is_all_uppercase:
            for item in raw_items:
                item['text'] = item['text'].upper()
                if item.get('item') and hasattr(item['item'], 'text'):
                    item['item'].text = item['item'].text.upper()
            for entry in phrases_to_highlight:
                if isinstance(entry, dict):
                    entry['phrase'] = entry['phrase'].upper()

        plan = []
        last_highlight_us = -int(min_pacing_sec * 1e6)
        recent_fallback_words = set()
        solo_count = 0
        last_solo_us = -int(8.0 * 1e6)
        allow_solo = self.preset_data.get('allow_solo_highlights', True) if self.preset_data else True
        max_solo = self.preset_data.get('max_solo_highlights', 2) if self.preset_data else 2
        min_solo_interval_us = int(8.0 * 1e6)
        sticker_count = 0

        for curr_idx, curr in enumerate(raw_items):
            curr_text = curr['text']
            curr_start = curr['start']
            curr_end = curr['end']
            curr_dur = curr['duration']
            words_data = curr['words']
            prev_item = raw_items[curr_idx - 1] if curr_idx > 0 else None
            prev_text = prev_item['text'].strip() if prev_item else ""
            prev_end = prev_item['end'] if prev_item else 0

            matched_highlight = None
            matched_tone = 'normal'
            is_solo_entry = False
            is_forced_hl = False
            time_since_last_sec = (curr_start - last_highlight_us) / 1e6
            time_since_last_fallback_sec = (curr_start - max(0, last_highlight_us)) / 1e6

            forced_match = (
                self._match_forced_highlight(curr_text, forced_phrases, all_upper=is_all_uppercase)
                if forced_phrases else None
            )

            suppress_leadin_hl = False
            if not forced_match and forced_phrases and curr_idx + 1 < len(raw_items):
                nxt_peek = raw_items[curr_idx + 1]
                nxt_gap_us = nxt_peek['start'] - curr_end
                if nxt_gap_us <= 600000 and not curr_text.rstrip().endswith(('.', '?', '!')):
                    if self._match_forced_highlight(nxt_peek.get('text', ''), forced_phrases, all_upper=is_all_uppercase):
                        low_c = curr_text.lower()
                        if 'clínica' in low_c or 'clinica' in low_c or len(curr_text.split()) <= 3:
                            suppress_leadin_hl = True

            if forced_match:
                matched_highlight = forced_match
                matched_tone = 'normal'
                is_solo_entry = False
                is_forced_hl = True
            elif not suppress_leadin_hl and time_since_last_sec >= min_pacing_sec:
                for entry in phrases_to_highlight:
                    if isinstance(entry, dict):
                        p = entry.get('phrase', '')
                        tone = entry.get('tone', 'normal')
                        entry_solo = entry.get('is_solo', False)
                    else:
                        p = str(entry)
                        tone = 'normal'
                        entry_solo = False
                    p_clean = sanitize_highlight_phrase(p, max_chars=eff_max_hl_chars)
                    if not p_clean or p_clean.lower() in SPANISH_STOPWORDS:
                        continue
                    # 1. Exact whole-word or plural/stem match inside curr_text
                    low_curr = curr_text.lower()
                    low_p = p_clean.lower()
                    if low_p in low_curr and len(p_clean) <= eff_max_hl_chars and low_p not in SPANISH_STOPWORDS:
                        is_whole = bool(re.search(r'(?<!\w)' + re.escape(low_p) + r'(?!\w)', low_curr))
                        is_stem = False
                        if not is_whole and len(low_p) >= 4:
                            idx_m = low_curr.find(low_p)
                            s_i, e_i = idx_m, idx_m + len(low_p)
                            while s_i > 0 and not curr_text[s_i - 1].isspace():
                                s_i -= 1
                            while e_i < len(curr_text) and not curr_text[e_i].isspace():
                                e_i += 1
                            tok_bare = re.sub(r'^[¿¡"\'\(\[\{.,;:?!]+|[¿¡"\'\)\]\},.;:?!]+$', '', curr_text[s_i:e_i].lower())
                            if tok_bare.startswith(low_p) and len(tok_bare) <= len(low_p) + 2:
                                is_stem = True
                        if is_whole or is_stem:
                            matched_highlight = p_clean
                            matched_tone = tone
                            is_solo_entry = entry_solo
                            break
                    # 2. Or curr_text is within p_clean (for multi-word AI suggestions spanning short segments)
                    elif (
                        len(curr_text.strip()) >= 3
                        and len(curr_text.strip()) <= eff_max_hl_chars
                        and re.search(r'(?<!\w)' + re.escape(curr_text.strip().lower()) + r'(?!\w)', p_clean.lower())
                    ):
                        cand_text = sanitize_highlight_phrase(curr_text.strip(), max_chars=eff_max_hl_chars)
                        if cand_text and not all(is_weak_highlight_word(w) for w in cand_text.split()):
                            matched_highlight = cand_text
                            matched_tone = tone
                            is_solo_entry = entry_solo
                            break

                # 3. Pacing fallback guarantee: only after real dry spells >= max_pacing_sec, never on weak filler words
                if not matched_highlight and time_since_last_fallback_sec >= max_pacing_sec:
                    cand_words = [
                        w for w in re.findall(r'\b[\wáéíóúÁÉÍÓÚñÑüÜ]+\b', curr_text)
                        if not is_weak_highlight_word(w)
                        and len(w) <= eff_max_hl_chars
                        and (len(w) >= 4 or w.lower() in {'pie', 'ojo', 'voz', 'tos', 'pis', 'sal', 'sol', 'luz'})
                    ]
                    if cand_words:
                        matched_highlight = max(
                            cand_words,
                            key=lambda cw: (
                                100 if self._is_negative_term(cw) else 0,
                                50 if cw.lower() not in recent_fallback_words else 0,
                                min(len(cw), 12) * 3,
                            ),
                        )
                        recent_fallback_words.add(matched_highlight.lower())
                        matched_tone = 'normal'
                        is_solo_entry = False

            if matched_highlight and not is_forced_hl:
                clean_hl_check = sanitize_highlight_phrase(matched_highlight, max_chars=eff_max_hl_chars)
                hl_words = clean_hl_check.split() if clean_hl_check else []
                if (
                    not clean_hl_check
                    or all(is_weak_highlight_word(w) for w in hl_words)
                    or (len(clean_hl_check.strip()) <= 2 and not any(c.isdigit() for c in clean_hl_check))
                ):
                    matched_highlight = None
                else:
                    matched_highlight = clean_hl_check

            if matched_highlight:
                clean_lower_curr = curr_text.lower()
                clean_lower_hl = matched_highlight.lower()
                hl_idx = clean_lower_curr.find(clean_lower_hl)

                if hl_idx != -1:
                    # Expand highlight boundaries to full whitespace-delimited tokens so
                    # plural suffixes ('s') or attached punctuation ('¿', '?') are never split off alone.
                    hl_start_idx = hl_idx
                    hl_end_idx = hl_idx + len(matched_highlight)
                    while hl_start_idx > 0 and not curr_text[hl_start_idx - 1].isspace():
                        hl_start_idx -= 1
                    while hl_end_idx < len(curr_text) and not curr_text[hl_end_idx].isspace():
                        hl_end_idx += 1
                    matched_highlight = curr_text[hl_start_idx:hl_end_idx]
                    prefix_raw = curr_text[:hl_start_idx]
                    suffix_raw = curr_text[hl_end_idx:]
                else:
                    prefix_raw = ""
                    suffix_raw = ""

                # Never leave punctuation-only fragments ('¿', '?', '!', '.') in prefix or suffix
                if prefix_raw.strip() and not re.search(r'[\wáéíóúÁÉÍÓÚñÑüÜ]', prefix_raw):
                    matched_highlight = f"{prefix_raw.strip()}{matched_highlight}"
                    prefix_raw = ""
                if suffix_raw.strip() and not re.search(r'[\wáéíóúÁÉÍÓÚñÑüÜ]', suffix_raw):
                    matched_highlight = f"{matched_highlight}{suffix_raw.strip()}"
                    suffix_raw = ""

                hl_start, hl_end = find_phrase_timing(curr_start, curr_dur, words_data, curr_text, matched_highlight)

                # If keep_punctuation is enabled, attach trailing punctuation from suffix to matched_highlight
                if getattr(self, "keep_punctuation", False) and suffix_raw:
                    punc_match = re.match(r"^([,.:;]+)\s*(.*)$", suffix_raw.strip())
                    if punc_match:
                        matched_highlight += punc_match.group(1)
                        suffix_raw = punc_match.group(2)

                prefix = clean_subtitle_text(prefix_raw, preserve_case=is_all_uppercase, keep_punctuation=getattr(self, "keep_punctuation", False))
                suffix = clean_subtitle_text(suffix_raw, preserve_case=is_all_uppercase, keep_punctuation=getattr(self, "keep_punctuation", False))
                if prefix and not re.search(r'[\wáéíóúÁÉÍÓÚñÑüÜ]', prefix):
                    matched_highlight = f"{prefix}{matched_highlight}"
                    prefix = ""
                if suffix and not re.search(r'[\wáéíóúÁÉÍÓÚñÑüÜ]', suffix):
                    matched_highlight = f"{matched_highlight}{suffix}"
                    suffix = ""
                if is_all_uppercase:
                    prefix = prefix.upper() if prefix else ""
                    suffix = suffix.upper() if suffix else ""

                # Build sticker entry if preset has stickers enabled
                stk_entry = None
                if getattr(self, 'stickers_cfg', {}).get('enabled', False) and getattr(self, 'stickers_cfg', {}).get('pool'):
                    stk_pool = self.stickers_cfg['pool']
                    stk_template = stk_pool[sticker_count % len(stk_pool)]
                    sticker_count += 1
                    stk_entry = {
                        'name': stk_template.get('name'),
                        'resource_id': stk_template.get('resource_id'),
                        'sticker_id': stk_template.get('sticker_id'),
                        'path': stk_template.get('path'),
                        'icon_url': stk_template.get('icon_url'),
                        'preview_cover_url': stk_template.get('preview_cover_url'),
                        'category_id': stk_template.get('category_id', '123456'),
                        'category_name': stk_template.get('category_name', 'Stickers'),
                        'start': hl_start,
                        'duration': curr_end - hl_start,
                        'transform': copy.deepcopy(stk_template.get('clip', {}).get('transform', {'x': 0.0, 'y': 0.0})),
                        'scale': copy.deepcopy(stk_template.get('clip', {}).get('scale', {'x': 1.0, 'y': 1.0})),
                        'rotation': float(stk_template.get('clip', {}).get('rotation', 0.0))
                    }

                bot_text = clean_subtitle_text(
                    matched_highlight,
                    preserve_case=(is_all_uppercase or (matched_highlight.isupper() and len(matched_highlight.strip()) >= 2)),
                    keep_punctuation=getattr(self, 'keep_punctuation', False),
                )
                if forced_phrases:
                    bot_text = self._normalize_forced_brand_text(bot_text, forced_phrases, all_upper=is_all_uppercase)
                if is_all_uppercase:
                    bot_text = bot_text.upper()
                if suffix:
                    # Highlight finishes strictly when the keyword ends, so it doesn't linger while suffix is spoken
                    if (curr_end - hl_end) < 150000 and (curr_end - hl_start) >= 300000:
                        bot_end = max(hl_start + 150000, curr_end - 150000)
                    else:
                        bot_end = min(hl_end, curr_end)

                    # Prevent imperceptible 1-word orphan suffix flash lines ('que', 'la', 'el', etc. or <350ms)
                    suffix_words = suffix.split()
                    suffix_bare = re.sub(r'^[¿¡"\'\(\[\{.,;:?!]+|[¿¡"\'\)\]\},.;:?!]+$', '', suffix.lower())
                    if len(suffix_words) == 1 and (suffix_bare in ORPHAN_SHORT_WORDS or len(suffix_bare) <= 2 or (curr_end - bot_end) < 350000):
                        if (
                            suffix_bare in PROCLITIC_ORPHAN_WORDS
                            and curr_idx + 1 < len(raw_items)
                            and (raw_items[curr_idx + 1]['start'] - curr_end) <= 500000
                            and not suffix.endswith(('?', '!', '.'))
                        ):
                            nxt_item = raw_items[curr_idx + 1]
                            old_nxt_start = nxt_item['start']
                            new_nxt_start = min(old_nxt_start, bot_end)
                            shift_ms = max(0, int((old_nxt_start - new_nxt_start) // 1000))
                            suf_dur_ms = max(50, int((curr_end - bot_end) // 1000))
                            nw = nxt_item.get('words')
                            if isinstance(nw, dict) and 'text' in nw:
                                nw_copy = copy.deepcopy(nw)
                                nw_copy['text'] = [suffix, ' '] + list(nw_copy.get('text', []))
                                nw_copy['start_time'] = [0, suf_dur_ms] + [s + shift_ms for s in nw_copy.get('start_time', [])]
                                nw_copy['end_time'] = [suf_dur_ms, shift_ms] + [e + shift_ms for e in nw_copy.get('end_time', [])]
                                nxt_item['words'] = nw_copy
                            nxt_item['text'] = f"{suffix} {nxt_item['text']}".strip()
                            nxt_item['start'] = new_nxt_start
                            nxt_item['duration'] = nxt_item['end'] - new_nxt_start
                            suffix = ""
                            curr_end = bot_end
                        elif not prefix and len(curr_text.split()) <= 2:
                            bot_text = clean_subtitle_text(
                                f"{bot_text} {suffix}",
                                preserve_case=is_all_uppercase,
                                keep_punctuation=getattr(self, 'keep_punctuation', False)
                            )
                            if is_all_uppercase:
                                bot_text = bot_text.upper()
                            suffix = ""
                            bot_end = curr_end
                else:
                    bot_end = curr_end

                if stk_entry:
                    stk_entry['duration'] = bot_end - hl_start

                keep_punc = getattr(self, 'keep_punctuation', False)
                if prefix:
                    # Standard Dual-Layer: Top general text stays visible across prefix and highlight duration
                    prefix_end_us = max(curr_start + 150000, min(hl_start, bot_end))
                    prefix_entries = self._build_top_plan_entries_for_safe_margins(
                        curr,
                        prefix,
                        curr_start,
                        prefix_end_us,
                        eff_max_chars,
                        eff_max_words,
                        is_all_uppercase,
                        keep_punc,
                    )
                    bot_entry = {
                        'text': bot_text,
                        'start': hl_start,
                        'end': bot_end,
                        'tone': matched_tone
                    }
                    if len(prefix_entries) > 1:
                        plan.extend(prefix_entries[:-1])
                        last_prefix_top = prefix_entries[-1]['top']
                    elif prefix_entries:
                        last_prefix_top = prefix_entries[0]['top']
                    else:
                        last_prefix_top = {
                            'text': clean_subtitle_text(prefix, keep_punctuation=keep_punc),
                            'start': curr_start,
                            'end': bot_end
                        }
                    last_prefix_top['end'] = max(last_prefix_top['end'], bot_end)
                    plan.append({'top': last_prefix_top, 'bot': bot_entry, 'sticker': stk_entry})
                    if suffix:
                        plan.extend(self._build_top_plan_entries_for_safe_margins(
                            curr,
                            suffix,
                            bot_end,
                            curr_end,
                            eff_max_chars,
                            eff_max_words,
                            is_all_uppercase,
                            keep_punc,
                        ))
                    last_highlight_us = hl_start
                else:
                    # Highlight is at the START of this segment (no prefix).
                    # Check whether this is the start of a sentence/clause or continuation of ongoing phrase.
                    SENTENCE_START_CONNECTORS = {
                        'porque', 'pero', 'cuando', 'como', 'si', 'donde', 'aunque', 'mientras', 'pues', 'ya', 'sino',
                        'entonces', 'además', 'así', 'luego'
                    }
                    UNFINISHED_ENDINGS = {
                        'el', 'la', 'los', 'las', 'un', 'una', 'unos', 'unas',
                        'de', 'del', 'a', 'al', 'en', 'con', 'por', 'para', 'sin', 'sobre', 'tras',
                        'y', 'e', 'ni', 'o', 'u', 'que'
                    }

                    is_sentence_start = False
                    if not plan or curr_idx == 0:
                        is_sentence_start = True
                    else:
                        prev_words = prev_text.split()
                        last_prev_word = prev_words[-1].lower() if prev_words else ""
                        curr_words = curr_text.split()
                        first_curr_word = curr_words[0].lower() if curr_words else ""

                        time_gap = curr_start - prev_end
                        if time_gap >= 200000:
                            is_sentence_start = True
                        elif first_curr_word in SENTENCE_START_CONNECTORS:
                            is_sentence_start = True
                        elif last_prev_word in UNFINISHED_ENDINGS:
                            is_sentence_start = False
                        orig_curr = curr.get('orig_text', curr_text).strip()
                        if orig_curr and orig_curr[0].isupper() and last_prev_word not in UNFINISHED_ENDINGS:
                            is_sentence_start = True
                        else:
                            is_sentence_start = False

                    if is_forced_hl and plan and plan[-1].get('top') and plan[-1]['top'].get('text'):
                        prev_top_check = plan[-1]['top']
                        if (
                            not prev_top_check.get('is_highlight')
                            and not prev_top_check['text'].rstrip().endswith(('.', '?', '!'))
                            and (curr_start - prev_top_check['end']) <= 450000
                        ):
                            is_sentence_start = False

                    if is_sentence_start:
                        # User rule: Solo highlights higher up (TOP track), used sparingly.
                        time_since_last_solo = hl_start - last_solo_us
                        can_use_solo = (not is_forced_hl) and (allow_solo and solo_count < max_solo and time_since_last_solo >= min_solo_interval_us)

                        if can_use_solo:
                            solo_count += 1
                            last_solo_us = hl_start
                            last_highlight_us = hl_start
                            plan.append({
                                'top': {
                                    'text': bot_text,
                                    'start': hl_start,
                                    'end': bot_end,
                                    'is_highlight': True,
                                    'tone': matched_tone
                                },
                                'bot': None,
                                'sticker': stk_entry
                            })
                            if suffix:
                                plan.extend(self._build_top_plan_entries_for_safe_margins(
                                    curr,
                                    suffix,
                                    bot_end,
                                    curr_end,
                                    eff_max_chars,
                                    eff_max_words,
                                    is_all_uppercase,
                                    keep_punc,
                                ))
                        elif suffix:
                            # Render dual layer: top general suffix + bottom highlight
                            bot_entry = {
                                'text': bot_text,
                                'start': hl_start,
                                'end': bot_end,
                                'tone': matched_tone
                            }
                            suf_entries = self._build_top_plan_entries_for_safe_margins(
                                curr,
                                suffix,
                                bot_end,
                                curr_end,
                                eff_max_chars,
                                eff_max_words,
                                is_all_uppercase,
                                keep_punc,
                            )
                            if suf_entries:
                                plan.append({'top': suf_entries[0]['top'], 'bot': bot_entry, 'sticker': stk_entry})
                                plan.extend(suf_entries[1:])
                            else:
                                top_entry = {
                                    'text': clean_subtitle_text(suffix, keep_punctuation=keep_punc),
                                    'start': bot_end,
                                    'end': curr_end
                                }
                                plan.append({'top': top_entry, 'bot': bot_entry, 'sticker': stk_entry})
                            last_highlight_us = hl_start
                        elif is_forced_hl:
                            # Forced brand highlights always render on the highlighted bottom layer without duplicating top text
                            bot_entry = {
                                'text': bot_text,
                                'start': hl_start,
                                'end': bot_end,
                                'tone': matched_tone
                            }
                            plan.append({'top': None, 'bot': bot_entry, 'sticker': stk_entry})
                            last_highlight_us = hl_start
                        else:
                            # Full segment is the highlight: create top + bottom dual layer
                            bot_entry = {
                                'text': bot_text,
                                'start': hl_start,
                                'end': bot_end,
                                'tone': matched_tone
                            }
                            top_entry = {
                                'text': clean_subtitle_text(curr_text, keep_punctuation=getattr(self, 'keep_punctuation', False)),
                                'start': curr_start,
                                'end': curr_end
                            }
                            plan.append({'top': top_entry, 'bot': bot_entry, 'sticker': stk_entry})
                            last_highlight_us = hl_start
                    else:
                        # Mid-sentence continuation from preceding segment (same grammatical phrase).
                        if plan and plan[-1].get('top') and plan[-1]['top'].get('text'):
                            prev_top = plan[-1]['top']
                            prev_bare = _strip_edge_punct(prev_top['text']).lower()
                            max_ext_us = 3500000 if is_forced_hl else 2000000
                            max_gap_us = 450000 if is_forced_hl else 150000
                            # Guard against excessive top extension or stretching bare conjunctions like 'y'
                            if (
                                (is_forced_hl or prev_bare not in {'y', 'e', 'o', 'u'})
                                and (bot_end - prev_top['start'] <= max_ext_us)
                                and (curr_start - prev_top['end'] <= max_gap_us)
                            ):
                                prev_top['end'] = max(prev_top['end'], bot_end)


                        bot_entry = {
                            'text': bot_text,
                            'start': hl_start,
                            'end': bot_end,
                            'tone': matched_tone
                        }
                        plan.append({'top': None, 'bot': bot_entry, 'sticker': stk_entry})
                        if suffix:
                            plan.extend(self._build_top_plan_entries_for_safe_margins(
                                curr,
                                suffix,
                                bot_end,
                                curr_end,
                                eff_max_chars,
                                eff_max_words,
                                is_all_uppercase,
                                keep_punc,
                            ))
                        last_highlight_us = hl_start
            else:
                plan.extend(self._build_top_plan_entries_for_safe_margins(
                    curr,
                    curr_text,
                    curr_start,
                    curr_end,
                    eff_max_chars,
                    eff_max_words,
                    is_all_uppercase,
                    getattr(self, 'keep_punctuation', False),
                ))



        self._cleanup_plan_orphan_tops(
            plan,
            eff_max_chars=eff_max_chars,
            eff_max_words=eff_max_words,
            is_all_uppercase=is_all_uppercase,
        )

        res = self.apply_plan(project, plan)
        self._detect_and_apply_step_badges(
            project,
            raw_items,
            openrouter_key=openrouter_key,
            highlighter=highlighter,
            model=model,
            log_fn=log_fn,
            precomputed_step_plan=precomputed_step_plan,
        )
        self._extend_last_subtitle_to_video_end(project.data)
        project._parse_subtitles()
        return res

    def filter_sound_fx_timestamps(
        self,
        start_times_us: List[int],
        draft_data: Optional[Dict[str, Any]] = None
    ) -> List[int]:
        """
        Filters highlight start timestamps according to sound_fx variation settings.
        When variation is 'intermittent' / 'occasional' / 'abde' / 'variations',
        sound fx does not play on every highlight, but only on an intermittent subset (~40-60%),
        preserving rapid bursts (< 0.75s) and spacing out isolated highlights (min gap ~2.2s).
        Also avoids placing clicks within 350ms of existing short sound effects in draft_data.
        """
        if not start_times_us:
            return []

        variation = getattr(self, "sound_fx", {}).get("variation") or getattr(self, "sound_fx", {}).get("mode")
        if variation not in ('intermittent', 'occasional', 'abde', 'variations'):
            return list(start_times_us)

        if len(start_times_us) <= 2:
            return [start_times_us[0]]

        # Gather any existing sound effects in other audio tracks if draft_data is provided
        existing_sfx_starts = []
        if draft_data and isinstance(draft_data, dict):
            for trk in draft_data.get("tracks", []):
                if trk.get("type") == "audio" and trk.get("name") != "Efectos de Sonido":
                    for seg in trk.get("segments", []):
                        t_dur = seg.get("target_timerange", {}).get("duration", 0)
                        if 0 < t_dur < 3500000:
                            existing_sfx_starts.append(seg.get("target_timerange", {}).get("start", 0))

        filtered = []
        burst_threshold_us = 750000   # 0.75s (burst list items)
        min_gap_us = 2200000          # 2.2s minimum separation for isolated clicks
        last_kept_time = -99999999
        last_kept_idx = -999

        for i, st in enumerate(start_times_us):
            # Avoid collision with other sound effects on separate tracks
            if any(abs(st - ex) < 350000 for ex in existing_sfx_starts):
                continue

            # 1. Burst detection (rapid list items like "a, b o c")
            is_burst_prev = (i > 0 and (st - start_times_us[i - 1]) < burst_threshold_us)
            is_burst_next = (i < len(start_times_us) - 1 and (start_times_us[i + 1] - st) < burst_threshold_us)
            is_burst = is_burst_prev or is_burst_next

            if is_burst:
                filtered.append(st)
                last_kept_time = st
                last_kept_idx = i
                continue

            # 2. Skip early intro highlight (< 1.0s) when there are multiple highlights
            if i == 0 and st < 1000000 and len(start_times_us) > 2:
                continue

            gap = st - last_kept_time
            # 3. For non-burst highlights, alternate (skip at least 1 highlight) AND enforce min_gap_us
            if (i - last_kept_idx) >= 2 and gap >= min_gap_us:
                filtered.append(st)
                last_kept_time = st
                last_kept_idx = i

        # Fallback to keep ~40-50% if over-filtered
        if not filtered or len(filtered) < max(1, len(start_times_us) // 3):
            filtered = [
                st for idx, st in enumerate(start_times_us)
                if not any(abs(st - ex) < 350000 for ex in existing_sfx_starts)
                and (idx % 2 == 1 or idx == 0)
            ]
            if not filtered:
                filtered = [start_times_us[0]]

        return filtered

    def _add_sound_track_fx(
        self,
        draft_data: Dict[str, Any],
        start_times_us: List[int],
        volume: float = 0.65,
        sound_name: str = "Click_Mouse_Click_02(864360)",
        sound_path: str = "",
        duration_us: int = 866666,
        track_name: str = "Efectos de Sonido",
        effect_id: str = "6873506883139799041",
        source_start_us: int = 0,
        mat_duration_us: Optional[int] = None,
    ):
        """Injects a synchronized SFX audio track with full CapCut companion metadata."""
        if not start_times_us:
            return

        materials = draft_data.setdefault('materials', {})
        audios = materials.setdefault('audios', [])

        snd_mat = None
        for a in audios:
            a_name = a.get('name', '')
            if (sound_path and a.get('path') == sound_path) or (sound_name and a_name == sound_name):
                snd_mat = a
                break
            if 'Click_Mouse' in sound_name and 'Click_Mouse' in a_name:
                snd_mat = a
                break

        if not snd_mat:
            snd_id = str(uuid.uuid4()).upper()
            snd_mat = {
                "id": snd_id,
                "unique_id": "",
                "type": "sound",
                "name": sound_name,
                "duration": int(mat_duration_us if mat_duration_us is not None else duration_us),
                "path": sound_path,
                "category_name": "Favoritos",
                "wave_points": [],
                "music_id": "",
                "app_id": 1775,
                "text_id": "",
                "tone_type": "",
                "source_platform": 0,
                "video_id": "",
                "effect_id": effect_id,
                "resource_id": "",
                "third_resource_id": "",
                "category_id": "-100",
                "intensifies_path": "",
                "formula_id": "",
                "check_flag": 1,
                "team_id": "",
                "local_material_id": "",
                "is_text_edit_overdub": False,
                "is_ugc": False,
                "is_ai_clone_tone": False,
                "is_ai_clone_tone_post": False,
                "source_from": "",
                "copyright_limit_type": "none",
                "aigc_history_id": "",
                "aigc_item_id": "",
                "music_source": "",
                "pgc_id": "",
                "pgc_name": "",
                "similiar_music_info": {"original_song_id": "", "original_song_name": ""},
                "ai_music_type": 0,
                "ai_music_enter_from": "",
                "lyric_type": 0,
                "tts_task_id": "",
                "tts_generate_scene": "",
                "ai_music_generate_scene": 0,
                "tts_benefit_info": {"benefit_type": "none", "benefit_log_id": "", "benefit_log_extra": "", "benefit_amount": -1},
                "tts_language_info": None
            }
            audios.append(snd_mat)
        else:
            snd_id = snd_mat['id']

        speeds = materials.setdefault('speeds', [])
        placeholder_infos = materials.setdefault('placeholder_infos', [])
        beats = materials.setdefault('beats', [])
        sound_channel_mappings = materials.setdefault('sound_channel_mappings', [])
        vocal_separations = materials.setdefault('vocal_separations', [])

        tracks = draft_data.setdefault('tracks', [])
        audio_tracks = [t for t in tracks if t.get('type') == 'audio']
        eff_track = None
        for at in audio_tracks:
            if at.get('name') == track_name or (
                track_name == "Efectos de Sonido"
                and any(s.get('material_id') == snd_id for s in at.get('segments', []))
            ):
                eff_track = at
                break

        if not eff_track:
            eff_track = {
                "id": str(uuid.uuid4()).upper(),
                "type": "audio",
                "flag": 0,
                "attribute": 0,
                "name": track_name,
                "is_default_name": (track_name == "Efectos de Sonido"),
                "segments": []
            }
            tracks.append(eff_track)
        else:
            eff_track['segments'] = []

        CLICK_DUR = int(duration_us)
        for st in start_times_us:
            s_id = str(uuid.uuid4()).upper()
            p_id = str(uuid.uuid4()).upper()
            b_id = str(uuid.uuid4()).upper()
            scm_id = str(uuid.uuid4()).upper()
            vs_id = str(uuid.uuid4()).upper()

            speeds.append({"id": s_id, "type": "speed", "mode": 0, "speed": 1.0, "curve_speed": None})
            placeholder_infos.append({"id": p_id, "type": "placeholder_info", "meta_type": "none", "res_path": "", "res_text": "", "error_path": "", "error_text": ""})
            beats.append({
                "id": b_id,
                "type": "beats",
                "enable_ai_beats": False,
                "gear": 404,
                "gear_count": 0,
                "mode": 404,
                "user_beats": [],
                "user_delete_ai_beats": None,
                "ai_beats": {
                    "melody_url": "",
                    "melody_path": "",
                    "beats_url": "https://sf16-web-music.capcutstatic.com/obj/tos-alisg-v-2774/66c66029df634795bcf4057f0dfadcb9",
                    "beats_path": "",
                    "melody_percents": [0.0],
                    "beat_speed_infos": []
                }
            })
            sound_channel_mappings.append({"id": scm_id, "type": "none", "audio_channel_mapping": 0, "is_config_open": False})
            vocal_separations.append({"id": vs_id, "type": "vocal_separation", "choice": 0, "removed_sounds": [], "time_range": None, "production_path": "", "final_algorithm": "", "enter_from": ""})

            eff_track['segments'].append({
                "id": str(uuid.uuid4()).upper(),
                "source_timerange": {"start": int(source_start_us), "duration": CLICK_DUR},
                "target_timerange": {"start": st, "duration": CLICK_DUR},
                "render_timerange": {"start": 0, "duration": 0},
                "desc": "",
                "state": 0,
                "speed": 1.0,
                "is_loop": False,
                "is_tone_modify": False,
                "reverse": False,
                "intensifies_audio": False,
                "cartoon": False,
                "volume": volume,
                "last_nonzero_volume": 1.0,
                "clip": None,
                "uniform_scale": None,
                "material_id": snd_id,
                "extra_material_refs": [s_id, p_id, b_id, scm_id, vs_id],
                "render_index": 0,
                "keyframe_refs": [],
                "enable_lut": False,
                "enable_adjust": False,
                "enable_hsl": False,
                "visible": True,
                "group_id": "",
                "enable_color_curves": True,
                "enable_hsl_curves": True,
                "track_render_index": 0,
                "hdr_settings": None,
                "hdr_vivid_settings": None,
                "enable_color_wheels": True,
                "track_attribute": 0,
                "is_placeholder": False,
                "template_id": "",
                "enable_smart_color_adjust": False,
                "template_scene": "default",
                "common_keyframes": [],
                "caption_info": None,
                "responsive_layout": {"enable": False, "target_follow": "", "size_layout": 0, "horizontal_pos_layout": 0, "vertical_pos_layout": 0},
                "enable_color_match_adjust": False,
                "enable_color_correct_adjust": False,
                "enable_adjust_mask": False,
                "raw_segment_id": "",
                "lyric_keyframes": None,
                "enable_video_mask": True,
                "digital_human_template_group_id": "",
                "color_correct_alg_result": "",
                "source": "segmentsourcenormal",
                "enable_mask_stroke": False,
                "enable_mask_shadow": False,
                "enable_color_adjust_pro": False,
                "segment_color_tag": ""
            })

    def _add_click_sound_fx(
        self,
        draft_data: Dict[str, Any],
        start_times_us: List[int],
        volume: float = 0.65,
        sound_name: str = "Click_Mouse_Click_02(864360)",
        sound_path: str = ""
    ):
        """Injects synchronized click SFX on an audio track (upgrading classic Click_Mouse_Click_02 to premium mechanical click)."""
        if not start_times_us:
            return

        start_times_us = self.filter_sound_fx_timestamps(start_times_us, draft_data=draft_data)
        if not start_times_us:
            return

        is_classic_click = (not sound_name) or ('click_mouse' in str(sound_name).lower())
        if is_classic_click:
            mech = DYNAMIC_ANIM_SOUND_PAIRS['aparicion_progresiva']['sound']
            self._add_sound_track_fx(
                draft_data=draft_data,
                start_times_us=start_times_us,
                volume=float(volume),
                sound_name=mech['name'],
                sound_path=resolve_dynamic_sound_path(mech['key']),
                duration_us=int(mech['play_duration']),
                track_name="Efectos de Sonido",
                effect_id=mech['effect_id'],
                source_start_us=int(mech['source_start']),
                mat_duration_us=int(mech['mat_duration']),
            )
            return

        if not sound_path or not os.path.isfile(sound_path):
            snd_file = getattr(self, "sound_fx", {}).get("filename", "")
            sound_path = get_default_click_sound_path(sound_name=sound_name, filename=snd_file)

        self._add_sound_track_fx(
            draft_data=draft_data,
            start_times_us=start_times_us,
            volume=volume,
            sound_name=sound_name,
            sound_path=sound_path,
            duration_us=int(getattr(self, "sound_fx", {}).get("duration", 866666)),
            track_name="Efectos de Sonido",
            effect_id="6873506883139799041",
        )

    def repair_project_subtitles(self, project: CapCutProject) -> Tuple[int, int]:
        """
        Repara la tipografía, tamaño, escala, posición y efectos de los subtítulos existentes
        sin modificar líneas de tiempo (target_timerange / source_timerange) ni editar textos:
        - Pista 0 (Top): Aplica fuente, tamaño, escala, posición Y y sombras de la capa superior.
        - Pista 1 (Bottom): Aplica fuente, tamaño, escala, posición Y, sombras y animación de la capa inferior.
        - Si solo hay 1 pista: Aplica los estilos de la capa superior.
        - Preserva intactos 100% de los timestamps y palabras.
        """
        data = project.data
        materials = data.setdefault('materials', {})
        texts = {t['id']: t for t in materials.setdefault('texts', [])}
        preserved_text_ids, _, _ = self._collect_preserved_overlay_ids(data)
        text_tracks = self._get_subtitle_text_tracks(data)

        if not text_tracks:
            logger.warning("No se encontraron pistas de texto para reparar.")
            return 0, 0

        # Parámetros Top
        top_font_info = self.default_style.get('font', {})
        top_font_name = top_font_info.get('name') or self.default_style.get('font_name', 'none')
        top_font_path = resolve_font_path(top_font_info.get('path') or self.default_style.get('font_path', ''))
        top_font_size = float(self.default_style.get('font_size', 10.0))
        top_rgb = self.default_style.get('rgb_color', [1.0, 1.0, 1.0])

        top_track = text_tracks[0]
        repaired_top = 0

        for seg in top_track.get('segments', []):
            mid = seg.get('material_id')
            tmat = texts.get(mid)
            if not tmat:
                continue

            raw_c = tmat.get('content', '')
            try:
                cj = json.loads(raw_c)
            except Exception:
                cj = {'text': raw_c}

            current_text = (cj.get('text', '') or '').strip()
            cj['text'] = current_text
            if 'recognize_text' in tmat:
                tmat['recognize_text'] = current_text
            if isinstance(tmat.get('words'), dict) and isinstance(tmat['words'].get('text'), list):
                w_txts = tmat['words']['text']
                if len(w_txts) <= 1:
                    tmat['words']['text'] = [current_text]
                else:
                    w_starts = tmat['words'].get('start_time', [])
                    w_ends = tmat['words'].get('end_time', [])
                    has_t = len(w_txts) == len(w_starts) == len(w_ends)
                    while len(w_txts) > 1 and not str(w_txts[0]).strip():
                        w_txts.pop(0)
                        if has_t:
                            w_starts.pop(0)
                            w_ends.pop(0)
                    while len(w_txts) > 1 and not str(w_txts[-1]).strip():
                        w_txts.pop()
                        if has_t:
                            w_starts.pop()
                            w_ends.pop()
            seg_st = seg.get('target_timerange', {}).get('start', 0)
            seg_dur = seg.get('target_timerange', {}).get('duration', 0)
            seg_et = seg_st + seg_dur

            # Check if this segment in top track was a solo highlight
            is_solo_hl = False
            if (self.preset_data and self.preset_data.get('allow_solo_highlights')) or 'deditos' in self.preset_name.lower():
                has_bot = False
                if len(text_tracks) >= 2:
                    has_bot = any(
                        bs.get('target_timerange', {}).get('start', 0) < seg_et - 50000 and
                        (bs.get('target_timerange', {}).get('start', 0) + bs.get('target_timerange', {}).get('duration', 0)) > seg_st + 50000
                        for bs in text_tracks[1].get('segments', [])
                    )
                if not has_bot and (seg.get('extra_material_refs') or float(tmat.get('font_size', 0)) > (top_font_size + 3.0)):
                    is_solo_hl = True

            if is_solo_hl:
                bot_font_info = self.highlight_style.get('font', {})
                bot_font_name = bot_font_info.get('name') or self.highlight_style.get('font_name', 'none')
                bot_font_path = resolve_font_path(bot_font_info.get('path') or self.highlight_style.get('font_path', ''))
                bot_rgb = self.highlight_style.get('rgb_color', [0.9843137, 0.5568628, 0.282353])

                is_bot_upper = self.highlight_style.get('uppercase', False) or (self.preset_data and self.preset_data.get('uppercase', False))
                if is_bot_upper:
                    current_text = current_text.upper()
                    cj['text'] = current_text
                    if 'words' in tmat and isinstance(tmat['words'], dict):
                        tmat['words']['text'] = [w.upper() for w in tmat['words'].get('text', [])]

                bot_font_size = get_effective_font_size(self.highlight_style, current_text)

                seg['clip'] = {
                    'alpha': 1.0,
                    'flip': {'horizontal': False, 'vertical': False},
                    'rotation': 0.0,
                    'scale': copy.deepcopy(self.bot_scale),
                    'transform': {'x': 0.0, 'y': self.y_top}
                }
                seg['uniform_scale'] = {'on': True, 'value': 1.0}

                anim_ref = self._create_animation(data, seg_dur)
                seg['extra_material_refs'] = [anim_ref] if anim_ref else []

                style_entry = {
                    "fill": {"content": {"render_type": "solid", "solid": {"color": bot_rgb}}},
                    "font": {"path": bot_font_path, "id": ""},
                    "size": bot_font_size,
                    "range": [0, len(current_text)],
                    "useLetterColor": True
                }
                if 'shadow' in self.highlight_style and self.highlight_style['shadow']:
                    style_entry["shadows"] = [copy.deepcopy(self.highlight_style['shadow'])]
                cj['styles'] = [style_entry]
                tmat['content'] = json.dumps(cj, ensure_ascii=False, separators=(',', ':'))
                tmat['base_content'] = json.dumps(cj, ensure_ascii=False, separators=(',', ':'))
                tmat['font_path'] = bot_font_path
                tmat['font_title'] = bot_font_name
                tmat['font_size'] = bot_font_size
                tmat['text_color'] = self.highlight_style.get('color', '#FB8E48')
                repaired_top += 1
                continue

            seg['clip'] = {
                'alpha': 1.0,
                'flip': {'horizontal': False, 'vertical': False},
                'rotation': 0.0,
                'scale': copy.deepcopy(self.top_scale),
                'transform': {'x': 0.0, 'y': self.y_top}
            }
            seg['uniform_scale'] = {'on': True, 'value': 1.0}
            seg['extra_material_refs'] = []

            is_top_upper = self.default_style.get('uppercase', False) or (self.preset_data and self.preset_data.get('uppercase', False))
            if is_top_upper:
                current_text = current_text.upper()
                cj['text'] = current_text
                if 'words' in tmat and isinstance(tmat['words'], dict):
                    tmat['words']['text'] = [w.upper() for w in tmat['words'].get('text', [])]

            top_font_size = get_effective_font_size(self.default_style, current_text)

            style_entry = {
                "fill": {
                    "content": {
                        "render_type": "solid",
                        "solid": {"color": top_rgb}
                    }
                },
                "font": {
                    "path": top_font_path,
                    "id": ""
                },
                "size": top_font_size,
                "range": [0, len(current_text)]
            }
            if 'shadow' in self.default_style and self.default_style['shadow']:
                style_entry["shadows"] = [copy.deepcopy(self.default_style['shadow'])]

            cj['styles'] = [style_entry]
            tmat['content'] = json.dumps(cj, ensure_ascii=False, separators=(',', ':'))
            tmat['base_content'] = json.dumps(cj, ensure_ascii=False, separators=(',', ':'))
            tmat['font_path'] = top_font_path
            tmat['font_title'] = top_font_name
            tmat['font_size'] = top_font_size
            tmat['text_color'] = self.default_style.get('color', '#FFFFFF')
            tmat['has_shadow'] = False
            tmat['shadow'] = None
            repaired_top += 1

        repaired_bot = 0
        if len(text_tracks) >= 2:
            bot_font_info = self.highlight_style.get('font', {})
            bot_font_name = bot_font_info.get('name') or self.highlight_style.get('font_name', 'none')
            bot_font_path = resolve_font_path(bot_font_info.get('path') or self.highlight_style.get('font_path', ''))
            bot_rgb = self.highlight_style.get('rgb_color', [1.0, 1.0, 1.0])
            anim_cfg = self.highlight_style.get('animation', {})

            for bot_track in text_tracks[1:]:
                for seg in bot_track.get('segments', []):
                    seg['clip'] = {
                        'alpha': 1.0,
                        'flip': {'horizontal': False, 'vertical': False},
                        'rotation': 0.0,
                        'scale': copy.deepcopy(self.bot_scale),
                        'transform': {'x': 0.0, 'y': self.y_bottom}
                    }
                    seg['uniform_scale'] = {'on': True, 'value': 1.0}

                    # Animación si el preset lo define
                    if anim_cfg and anim_cfg.get('enabled', False):
                        dur_us = seg.get('target_timerange', {}).get('duration', 500000)
                        anim_ref = self._create_animation(data, dur_us)
                        seg['extra_material_refs'] = [anim_ref] if anim_ref else []
                    else:
                        seg['extra_material_refs'] = []

                    mid = seg.get('material_id')
                    tmat = texts.get(mid)
                    if not tmat:
                        continue

                    raw_c = tmat.get('content', '')
                    try:
                        cj = json.loads(raw_c)
                    except Exception:
                        cj = {'text': raw_c}

                    current_text = (cj.get('text', '') or '').strip()
                    cj['text'] = current_text
                    if 'recognize_text' in tmat:
                        tmat['recognize_text'] = current_text
                    if isinstance(tmat.get('words'), dict) and isinstance(tmat['words'].get('text'), list):
                        w_txts = tmat['words']['text']
                        if len(w_txts) <= 1:
                            tmat['words']['text'] = [current_text]
                        else:
                            w_starts = tmat['words'].get('start_time', [])
                            w_ends = tmat['words'].get('end_time', [])
                            has_t = len(w_txts) == len(w_starts) == len(w_ends)
                            while len(w_txts) > 1 and not str(w_txts[0]).strip():
                                w_txts.pop(0)
                                if has_t:
                                    w_starts.pop(0)
                                    w_ends.pop(0)
                            while len(w_txts) > 1 and not str(w_txts[-1]).strip():
                                w_txts.pop()
                                if has_t:
                                    w_starts.pop()
                                    w_ends.pop()
                    is_bot_upper = self.highlight_style.get('uppercase', False) or (self.preset_data and self.preset_data.get('uppercase', False))
                    if is_bot_upper:
                        current_text = current_text.upper()
                        cj['text'] = current_text
                        if 'words' in tmat and isinstance(tmat['words'], dict):
                            tmat['words']['text'] = [w.upper() for w in tmat['words'].get('text', [])]

                    bot_font_size = get_effective_font_size(self.highlight_style, current_text)

                    style_entry = {
                        "fill": {
                            "content": {
                                "render_type": "solid",
                                "solid": {"color": bot_rgb}
                            }
                        },
                        "font": {
                            "path": bot_font_path,
                            "id": ""
                        },
                        "size": bot_font_size,
                        "range": [0, len(current_text)],
                        "useLetterColor": True
                    }
                    if self.highlight_style.get('shadow'):
                        style_entry["shadows"] = [copy.deepcopy(self.highlight_style['shadow'])]

                    cj['styles'] = [style_entry]
                    tmat['content'] = json.dumps(cj, ensure_ascii=False, separators=(',', ':'))
                    tmat['base_content'] = json.dumps(cj, ensure_ascii=False, separators=(',', ':'))
                    tmat['font_path'] = bot_font_path
                    tmat['font_title'] = bot_font_name
                    tmat['font_size'] = bot_font_size
                    tmat['text_color'] = self.highlight_style.get('color', '#FFFFFF')
                    lmw = self.highlight_style.get('line_max_width')
                    if lmw:
                        tmat['line_max_width'] = float(lmw)
                    if self.highlight_style.get('shadow'):
                        tmat['has_shadow'] = True
                        sh = self.highlight_style['shadow']
                        tmat['shadow_color'] = sh.get('color', '#000000')
                        tmat['shadow_alpha'] = float(sh.get('alpha', 0.5))
                        tmat['shadow_distance'] = float(sh.get('distance', 3.0))
                        tmat['shadow_angle'] = float(sh.get('angle', -45.0))
                        tmat['shadow_smoothing'] = float(sh.get('diffuse', 0.45))
                    else:
                        tmat['has_shadow'] = False
                        tmat['shadow'] = None

                    eff_bot_y = self.y_bottom
                    dyn_y_cfg = self.highlight_style.get('dynamic_y') or (self.preset_data.get('bottom', {}).get('dynamic_y') if self.preset_data else None)
                    if dyn_y_cfg and dyn_y_cfg.get('enabled', True):
                        seg_st = seg.get('target_timerange', {}).get('start', 0)
                        seg_dur = seg.get('target_timerange', {}).get('duration', 0)
                        seg_et = seg_st + seg_dur

                        top_text_str = ""
                        for t_seg in text_tracks[0].get('segments', []):
                            t_st = t_seg.get('target_timerange', {}).get('start', 0)
                            t_et = t_st + t_seg.get('target_timerange', {}).get('duration', 0)
                            if max(seg_st, t_st) < min(seg_et, t_et):
                                t_mat = texts.get(t_seg.get('material_id'))
                                if t_mat:
                                    try:
                                        top_text_str = json.loads(t_mat.get('content', '{}')).get('text', '')
                                    except Exception:
                                        top_text_str = t_mat.get('content', '')
                                break

                        descenders = set('pqgyj')
                        has_top_descenders = any(c in descenders for c in top_text_str.lower())
                        has_tall_numbers = any(term.isdigit() and len(term) >= 4 for term in current_text.split()) or len([c for c in current_text if c.isdigit()]) >= 4
                        sz_used = bot_font_size

                        if not top_text_str:
                            eff_bot_y = float(dyn_y_cfg.get('solo_y', self.y_bottom))
                        elif sz_used >= 21.0:
                            if has_top_descenders:
                                eff_bot_y = float(dyn_y_cfg.get('size22_descender_y', dyn_y_cfg.get('descender_y', -0.1200)))
                            else:
                                eff_bot_y = float(dyn_y_cfg.get('size22_y', dyn_y_cfg.get('standard_y', -0.1138)))
                        elif has_tall_numbers:
                            eff_bot_y = float(dyn_y_cfg.get('tall_numbers_y', dyn_y_cfg.get('standard_y', self.y_bottom)))
                        elif has_top_descenders:
                            eff_bot_y = float(dyn_y_cfg.get('descender_y', dyn_y_cfg.get('standard_y', self.y_bottom)))
                        elif current_text.islower() and not any(c.isdigit() for c in current_text) and len(current_text) <= 14 and 'compact_y' in dyn_y_cfg:
                            eff_bot_y = float(dyn_y_cfg.get('compact_y', dyn_y_cfg.get('standard_y', self.y_bottom)))
                        else:
                            eff_bot_y = float(dyn_y_cfg.get('standard_y', self.y_bottom))

                    seg['clip']['transform']['y'] = eff_bot_y
                    repaired_bot += 1

        is_upper_required = (
            (self.default_style.get('uppercase', False) and self.highlight_style.get('uppercase', False))
            or (self.preset_data and self.preset_data.get('uppercase', False))
            or self.default_style.get('uppercase', False)
        )
        if is_upper_required:
            for t_mat in texts.values():
                if t_mat.get('id') in preserved_text_ids or t_mat.get('recognize_task_id') == 'step_badge':
                    continue
                rec_txt = t_mat.get('recognize_text', '')
                if rec_txt:
                    t_mat['recognize_text'] = rec_txt.upper()
                c_raw = t_mat.get('content', '')
                if c_raw:
                    try:
                        c_obj = json.loads(c_raw)
                        c_obj['text'] = c_obj.get('text', '').upper()
                        if 'styles' in c_obj and len(c_obj['styles']) == 1:
                            c_obj['styles'][0]['range'] = [0, len(c_obj['text'])]
                        new_c = json.dumps(c_obj, ensure_ascii=False, separators=(',', ':'))
                        t_mat['content'] = new_c
                        t_mat['base_content'] = new_c
                    except Exception:
                        pass
                if 'words' in t_mat and isinstance(t_mat['words'], dict) and 'text' in t_mat['words']:
                    t_mat['words']['text'] = [w.upper() for w in t_mat['words']['text']]

        project._parse_subtitles()
        return repaired_top, repaired_bot


    def auto_inline_process(
        self,
        project: CapCutProject,
        highlighter=None,
        openrouter_key: Optional[str] = None,
        model: Optional[str] = None,
        min_pacing_sec: Optional[float] = None,
        max_pacing_sec: Optional[float] = None,
        max_chars_per_line: Optional[int] = None,
        max_words_per_line: Optional[int] = None,
        log_fn=None
    ) -> Tuple[int, int]:
        """
        Inline single-track rich-text subtitle styler (e.g. Jose Podólogo):
        - All subtitles remain on Track 0.
        - Highlights are spaced out with generous rests/descansos (min_pacing_sec >= 6.5s and min_neutral_segments >= 3).
        - Subtitles during descansos are 100% white Aglatia.
        - When a highlight occurs, the keyword is styled inline in Yellow (#F4C70F) or Red (#EC1D1D for negative terms)
          directly within the same text material via CapCut is_rich_text styles.
        - Synchronized audio clicks on each highlight onset.
        - 0 commas, 0 dots, 0 colons, 0 ellipses.
        """
        pacing_cfg = getattr(self, 'pacing', {})
        effective_min_pacing = min_pacing_sec if (min_pacing_sec is not None and min_pacing_sec != 3.0) else float(pacing_cfg.get('min_seconds', 6.5))
        min_neutral = int(pacing_cfg.get('min_neutral_segments', 3))

        margin_cfg = getattr(self, 'margins', {})
        effective_max_chars = max_chars_per_line if (max_chars_per_line is not None and max_chars_per_line not in (18, HARD_MAX_LINE_CHARS)) else int(margin_cfg.get('max_chars_per_line', HARD_MAX_LINE_CHARS))

        self._strip_existing_step_tracks(project.data)
        self._strip_existing_sfx_tracks(project.data)
        project._parse_subtitles()

        # 1. Read Track 0 speech subtitles (ignoring Pasos and user overlay tracks)
        text_track_indices = self._get_subtitle_text_track_indices(project.data)
        if text_track_indices:
            first_text_idx = text_track_indices[0]
            subs = [s for s in project.subtitles if s.track_index == first_text_idx]
        else:
            subs = project.subtitles

        if not subs:
            logger.warning("No subtitles found to process.")
            return 0, 0

        raw_items = []
        for idx, s in enumerate(subs):
            txt = clean_subtitle_text(s.text, keep_punctuation=getattr(self, 'keep_punctuation', False))
            if txt and s.duration_us > 0:
                raw_items.append({
                    'index': idx,
                    'item': s,
                    'text': txt,
                    'start': s.start_us,
                    'end': s.start_us + s.duration_us,
                    'duration': s.duration_us,
                    'words': s.text_material.get('words')
                })

        if not raw_items:
            return 0, 0

        eff_max_chars = effective_max_chars
        eff_max_words = int(margin_cfg.get('max_words_per_line', 3))
        raw_items = self._consolidate_number_segments(raw_items, max_chars=eff_max_chars, max_words=eff_max_words)
        raw_items = rebalance_subtitle_segments(
            raw_items,
            max_chars=eff_max_chars,
            max_words=eff_max_words,
            keep_punctuation=getattr(self, 'keep_punctuation', False)
        )
        self._snap_items_to_video_cuts(raw_items, project.data)

        # For inline styling: synchronize Track 0 segments with rebalanced items (merged, resized, or split)
        self._sync_inline_track0_segments(
            project,
            subs,
            first_text_idx if text_track_indices else None,
            raw_items,
        )

        # 2. AI Processing with OpenRouter
        ai_phrases = []
        effective_key = openrouter_key or (getattr(highlighter, 'api_key', None) if getattr(highlighter, 'provider', None) == 'openrouter' else None) or os.environ.get('OPENROUTER_API_KEY')
        if effective_key:
            try:
                m = model or getattr(highlighter, 'model', None) or DEFAULT_MODEL
                if log_fn:
                    log_fn(f"[*] Conectando con OpenRouter ({m})...")
                client = OpenRouterClient(api_key=effective_key, model=m)
                ai_res = client.process_subtitles(raw_items, keep_punctuation=getattr(self, 'keep_punctuation', False))
                if ai_res:
                    # Align AI corrections strictly to original acoustic word slots via SequenceMatcher
                    # Prevents index-shifting and guarantees 100% voice synchronization
                    corrected_subs = ai_res.get('corrected_subtitles', [])
                    align_ai_corrections_to_raw_items(raw_items, corrected_subs, keep_punctuation=getattr(self, 'keep_punctuation', False))

                    idx_to_text = {item['index']: item['text'] for item in raw_items}
                    for h in ai_res.get('highlights', []):
                        p = convert_spanish_numbers_to_digits(clean_subtitle_text(h.get('phrase', '')))
                        tone = h.get('tone', 'normal')
                        if not p:
                            t_idx = h.get('target_index')
                            if t_idx is not None:
                                p = convert_spanish_numbers_to_digits(clean_subtitle_text(idx_to_text.get(t_idx, '')))
                        if p:
                            ai_phrases.append({'phrase': p, 'tone': tone})
                    msg = f"[OK] OpenRouter procesó {len(raw_items)} subtítulos y curó {len(ai_phrases)} palabras destacadas (con descansos)."

                    logger.info(msg)
                    if log_fn:
                        log_fn(msg)
                else:
                    msg = "[!] OpenRouter no devolvió resultados. Usando generador heurístico de respaldo..."
                    logger.warning(msg)
                    if log_fn:
                        log_fn(msg)
            except Exception as e:
                msg = f"[!] Error en OpenRouter ({e}). Usando generador heurístico de respaldo..."
                logger.warning(msg)
                if log_fn:
                    log_fn(msg)

        raw_items = fix_question_marks_and_broken_tokens(
            raw_items,
            keep_punctuation=getattr(self, 'keep_punctuation', False)
        )

        if getattr(self, 'keep_punctuation', False):
            heuristic_punctuation_fallback(raw_items)

        raw_items = self._split_internal_clause_punctuation(
            raw_items,
            keep_punctuation=getattr(self, 'keep_punctuation', False),
            is_all_uppercase=bool(self.preset_data and self.preset_data.get('uppercase', False)),
        )

        raw_items, precomputed_step_plan, ai_phrases = self._run_step_number_preparation(
            raw_items,
            openrouter_key=openrouter_key,
            highlighter=highlighter,
            model=model,
            ai_phrases=ai_phrases,
        )

        keep_punc_inline = getattr(self, 'keep_punctuation', False)
        inline_font_cfg = self.default_style.get('font_path', '')
        split_inline_items: List[Dict[str, Any]] = []
        for it in raw_items:
            split_inline_items.extend(
                split_wide_segment_for_safe_margins(
                    it,
                    max_chars=eff_max_chars,
                    max_words=eff_max_words,
                    font_path=inline_font_cfg,
                    keep_punctuation=keep_punc_inline,
                )
            )
        split_changed = (
            len(split_inline_items) != len(raw_items)
            or any(a.get('text') != b.get('text') for a, b in zip(split_inline_items, raw_items))
        )
        if split_changed:
            for new_idx, it in enumerate(split_inline_items):
                it['index'] = new_idx
            raw_items = split_inline_items

        if precomputed_step_plan or split_changed:
            self._sync_inline_track0_segments(
                project,
                subs,
                first_text_idx if text_track_indices else None,
                raw_items,
            )

        full_script = " ".join(item['text'] for item in raw_items)
        phrases_to_highlight = ai_phrases

        if not phrases_to_highlight and highlighter:
            try:
                suggested = highlighter.suggest_highlights(full_script, count=15)
                phrases_to_highlight = [clean_subtitle_text(p) for p in suggested if clean_subtitle_text(p)]
            except Exception as e:
                logger.warning(f"Highlighter error: {e}")

        if not phrases_to_highlight:
            from ai.highlighter import AIHighlighter
            hl = AIHighlighter(provider='heuristic')
            suggested = hl.suggest_highlights(full_script, count=15)
            phrases_to_highlight = [clean_subtitle_text(p) for p in suggested if clean_subtitle_text(p)]

        # 3. Setup styling configs
        top_style = self.default_style
        hl_style = getattr(self, 'highlight_cfg', self.highlight_style)
        
        font_path = resolve_font_path(top_style.get('font_path', 'Aglatia.ttf'))
        font_size = float(top_style.get('font_size', 9.0))
        letter_spacing = float(top_style.get('letter_spacing', -0.05))
        base_rgb = top_style.get('rgb_color', [1.0, 1.0, 1.0])
        
        hl_rgb = hl_style.get('rgb_color', [0.95686, 0.78039, 0.05882])
        neg_rgb = hl_style.get('negative_rgb_color', [0.92549, 0.11372, 0.11372])
        shadow_cfg = top_style.get('shadow', {
            "alpha": 0.4952380955219269,
            "angle": -45,
            "diffuse": 0.02500000037252903,
            "distance": 2.9999992847442627,
            "content": {"render_type": "solid", "solid": {"color": [0, 0, 0]}},
            "thickness_projection_angle": -45,
            "thickness_projection_distance": 0,
            "thickness_projection_enable": False
        })

        last_highlight_us = -int(effective_min_pacing * 1e6)
        neutral_segments = min_neutral
        highlight_count = 0
        click_starts = []

        # 4. Process each subtitle
        for curr in raw_items:
            curr_text = clean_subtitle_text(curr['text'], keep_punctuation=getattr(self, 'keep_punctuation', False))
            curr_start = curr['start']
            curr_end = curr['end']
            curr_dur = curr['duration']
            words_data = curr['words']
            item_obj = curr['item']

            time_since_last_sec = (curr_start - last_highlight_us) / 1e6
            can_highlight = (time_since_last_sec >= effective_min_pacing) and (neutral_segments >= min_neutral)

            matched_phrase = None
            matched_tone = 'normal'

            if can_highlight:
                lower_text = curr_text.lower()
                import re
                for neg_kw in NEGATIVE_KEYWORDS:
                    if re.search(r'\b' + re.escape(neg_kw) + r'\b', lower_text):
                        matched_phrase = neg_kw
                        matched_tone = 'negative'
                        break

                if not matched_phrase:
                    for entry in phrases_to_highlight:
                        if isinstance(entry, dict):
                            p = entry.get('phrase', '')
                            tone = entry.get('tone', 'normal')
                        else:
                            p = str(entry)
                            tone = 'normal'
                        p_clean = clean_subtitle_text(p)
                        if (
                            p_clean
                            and len(p_clean) <= effective_max_chars
                            and not all(is_weak_highlight_word(w) for w in p_clean.split())
                        ):
                            if re.search(r'(?<!\w)' + re.escape(p_clean.lower()) + r'(?!\w)', lower_text):
                                matched_phrase = p_clean
                                matched_tone = tone
                                if self._is_negative_term(matched_phrase):
                                    matched_tone = 'negative'
                                break

            # Format subtitle
            if matched_phrase and matched_phrase.lower() in curr_text.lower():
                lower_curr = curr_text.lower()
                p_idx = lower_curr.find(matched_phrase.lower())
                p_end = p_idx + len(matched_phrase)
                if len(matched_phrase) >= 4:
                    while p_idx > 0 and not curr_text[p_idx - 1].isspace():
                        p_idx -= 1
                    while p_end < len(curr_text) and not curr_text[p_end].isspace():
                        p_end += 1
                    while p_end > p_idx and curr_text[p_end - 1] in '.,;:!?¿¡"\'':
                        p_end -= 1
                    while p_idx < p_end and curr_text[p_idx] in '.,;:!?¿¡"\'':
                        p_idx += 1
                actual_phrase = curr_text[p_idx:p_end]

                is_neg = (matched_tone == 'negative') or self._is_negative_term(actual_phrase)
                hl_color = neg_rgb if is_neg else hl_rgb

                hl_start, _ = find_phrase_timing(curr_start, curr_dur, words_data, curr_text, actual_phrase)
                click_starts.append(hl_start)

                styles = []
                if p_idx > 0:
                    styles.append({
                        "fill": {"content": {"render_type": "solid", "solid": {"color": base_rgb}}},
                        "font": {"path": font_path, "id": ""},
                        "size": font_size,
                        "shadows": [copy.deepcopy(shadow_cfg)],
                        "range": [0, p_idx]
                    })
                styles.append({
                    "fill": {"content": {"render_type": "solid", "solid": {"color": hl_color}}},
                    "font": {"path": font_path, "id": ""},
                    "size": font_size,
                    "shadows": [copy.deepcopy(shadow_cfg)],
                    "range": [p_idx, p_end],
                    "useLetterColor": True
                })
                if p_end < len(curr_text):
                    styles.append({
                        "fill": {"content": {"render_type": "solid", "solid": {"color": base_rgb}}},
                        "font": {"path": font_path, "id": ""},
                        "size": font_size,
                        "shadows": [copy.deepcopy(shadow_cfg)],
                        "range": [p_end, len(curr_text)]
                    })

                content_obj = {
                    "text": curr_text,
                    "styles": styles
                }
                hex_col = "#EC1D1D" if is_neg else "#F4C70F"
                is_rich = True
                last_highlight_us = hl_start
                neutral_segments = 0
                highlight_count += 1
            else:
                content_obj = {
                    "text": curr_text,
                    "styles": [{
                        "fill": {"content": {"render_type": "solid", "solid": {"color": base_rgb}}},
                        "font": {"path": font_path, "id": ""},
                        "size": font_size,
                        "shadows": [copy.deepcopy(shadow_cfg)],
                        "range": [0, len(curr_text)]
                    }]
                }
                hex_col = "#FFFFFF"
                is_rich = False
                neutral_segments += 1

            # Update material in project
            item_obj.parsed_content = content_obj
            item_obj.text_material['font_path'] = font_path
            item_obj.text_material['font_title'] = "Aglatia"
            item_obj.text_material['font_id'] = ""
            item_obj.text_material['font_resource_id'] = ""
            item_obj.text_material['font_source_platform'] = 0
            item_obj.text_material['fonts'] = []
            item_obj.text_material['letter_spacing'] = letter_spacing
            item_obj.text_material['font_size'] = font_size
            item_obj.text_material['text_color'] = hex_col
            item_obj.text_material['is_rich_text'] = is_rich
            item_obj.text_material['has_shadow'] = False
            item_obj.sync_content_to_material()

            # Align transform y and scale
            seg = item_obj.segment
            if seg:
                clip = seg.setdefault('clip', {})
                clip['scale'] = top_style.get('scale', {"x": 1.355, "y": 1.355})
                trans = clip.setdefault('transform', {})
                trans['y'] = top_style.get('y', -0.11634766240146056)

        # 5. Clean up any extra text tracks from old dual runs
        if len(text_track_indices) > 1:
            for extra_idx in text_track_indices[1:]:
                project.data['tracks'][extra_idx]['segments'] = []

        # 6. Add sound FX for each highlight onset
        if getattr(self, 'sound_fx', {}).get('enabled', True) and click_starts:
            vol = float(self.sound_fx.get('volume', 0.65))
            snd_name = self.sound_fx.get('name', 'Click_Mouse_Click_02(864360)')
            snd_path = self.sound_fx.get('path')
            snd_file = self.sound_fx.get('filename', '')
            if not snd_path or not os.path.isfile(snd_path):
                snd_path = get_default_click_sound_path(sound_name=snd_name, filename=snd_file)
            self._add_click_sound_fx(project.data, click_starts, volume=vol, sound_name=snd_name, sound_path=snd_path)

        self._detect_and_apply_step_badges(
            project,
            raw_items,
            openrouter_key=openrouter_key,
            highlighter=highlighter,
            model=model,
            log_fn=log_fn,
            precomputed_step_plan=precomputed_step_plan,
        )
        project.clean_all_subtitles()
        project._parse_subtitles()
        return len(raw_items), highlight_count


    def auto_template_process(
        self,
        project: CapCutProject,
        highlighter=None,
        openrouter_key: Optional[str] = None,
        model: Optional[str] = None,
        min_pacing_sec: Optional[float] = None,
        max_pacing_sec: Optional[float] = None,
        max_chars_per_line: Optional[int] = None,
        max_words_per_line: Optional[int] = None,
        log_fn=None
    ) -> Tuple[int, int]:
        """
        Single-track CapCut native template subtitle styler (e.g. Ana Otorrino / 0922):
        - Subtitles are styled using CapCut's native text_template_subtitle with loop floating animation.
        - Base words: Liliana Bold, #FFFFFF, size 9.
        - Highlight words: Liliana Black, #FDE69A, size 11, useLetterColor: true within the same subtitle.
        - Fixed layer name 'D6B3869B-42B9-43ED-8435-C814651D7122' ensures exact CapCut template engine binding.
        - Generous pacing every ~3-5s.
        - 0 commas, 0 dots, 0 colons, 0 ellipses.
        """
        pacing_cfg = getattr(self, 'pacing', {})
        effective_min_pacing = min_pacing_sec if (min_pacing_sec is not None and min_pacing_sec != 3.0) else float(pacing_cfg.get('min_seconds', 3.0))
        min_neutral = int(pacing_cfg.get('min_neutral_segments', 1))

        margin_cfg = getattr(self, 'margins', {})
        eff_max_chars = max_chars_per_line if (max_chars_per_line is not None and max_chars_per_line not in (18, HARD_MAX_LINE_CHARS)) else int(margin_cfg.get('max_chars_per_line', HARD_MAX_LINE_CHARS))

        self._strip_existing_step_tracks(project.data)
        self._strip_existing_sfx_tracks(project.data)
        project._parse_subtitles()
        preserved_text_ids, preserved_tmpl_ids, preserved_anim_ids = self._collect_preserved_overlay_ids(project.data)

        # 1. Read Track 0 speech subtitles (ignoring Pasos and user overlay tracks)
        text_track_indices = self._get_subtitle_text_track_indices(project.data)
        if not text_track_indices:
            logger.warning("No text track found in project.")
            return 0, 0
        first_text_idx = text_track_indices[0]
        text_track = project.data['tracks'][first_text_idx]
        segments = text_track.get('segments', [])
        if not segments:
            logger.warning("No segments in text track.")
            return 0, 0

        materials = project.data.setdefault('materials', {})
        texts_list = materials.setdefault('texts', [])
        texts_by_id = {t['id']: t for t in texts_list if isinstance(t, dict) and 'id' in t}
        templates_by_id = {t['id']: t for t in materials.setdefault('text_templates', []) if isinstance(t, dict) and 'id' in t}

        raw_items = []
        for idx, seg in enumerate(segments):
            mat_id = seg.get('material_id')
            t_mat = None
            if mat_id in texts_by_id:
                t_mat = texts_by_id[mat_id]
            elif mat_id in templates_by_id:
                res_list = templates_by_id[mat_id].get('text_info_resources', [])
                if res_list and res_list[0].get('text_material_id') in texts_by_id:
                    t_mat = texts_by_id[res_list[0]['text_material_id']]

            raw_text = ''
            if t_mat:
                c_str = t_mat.get('content', '')
                try:
                    c_obj = json.loads(c_str)
                    raw_text = c_obj.get('text', '')
                except Exception:
                    raw_text = t_mat.get('recognize_text', '')

            txt = clean_subtitle_text(raw_text, keep_punctuation=getattr(self, 'keep_punctuation', False))
            tr = seg.get('target_timerange', {})
            start_us = tr.get('start', 0)
            dur_us = tr.get('duration', 0)

            raw_items.append({
                'index': idx,
                'segment': seg,
                'text_material': t_mat,
                'text': txt,
                'start': start_us,
                'end': start_us + dur_us,
                'duration': dur_us,
                'words': t_mat.get('words') if t_mat else None
            })

        if not raw_items:
            return 0, 0

        # Helper: never allow isolated single words / connectors as independent segments
        ORPHAN_CONNECTORS = {
            'que', 'la', 'lo', 'el', 'de', 'y', 'en', 'un', 'una', 'a', 'por', 'con', 'o',
            'pero', 'si', 'es', 'se', 'te', 'me', 'su', 'al', 'del', 'los', 'las', 'unos', 'unas'
        }

        def merge_orphan_subtitles(items):
            merged = []
            i = 0
            while i < len(items):
                curr = items[i]
                words = curr['text'].split()
                is_orphan = (len(words) <= 1 and (not words or words[0].lower() in ORPHAN_CONNECTORS)) or (len(words) == 1 and curr['duration'] < 700000)
                if is_orphan:
                    if i + 1 < len(items):
                        nxt = items[i+1]
                        nxt['text'] = curr['text'] + ' ' + nxt['text']
                        c_w = curr.get('words') or {}
                        n_w = nxt.get('words') or {}
                        if c_w and n_w:
                            nxt_shift_ms = int((nxt['start'] - curr['start']) // 1000)
                            shifted_n_starts = [s + nxt_shift_ms for s in n_w.get('start_time', [])]
                            shifted_n_ends = [e + nxt_shift_ms for e in n_w.get('end_time', [])]
                            nxt['words'] = {
                                'text': c_w.get('text', []) + [' '] + n_w.get('text', []),
                                'start_time': c_w.get('start_time', []) + [0] + shifted_n_starts,
                                'end_time': c_w.get('end_time', []) + [0] + shifted_n_ends
                            }
                        nxt['duration'] = (nxt['start'] + nxt['duration']) - curr['start']
                        nxt['start'] = curr['start']
                    elif merged:
                        prev = merged[-1]
                        prev['text'] = prev['text'] + ' ' + curr['text']
                        prev['duration'] = (curr['start'] + curr['duration']) - prev['start']
                    i += 1
                    continue
                merged.append(curr)
                i += 1
            return merged

        def split_long_subtitles(items, max_chars=44, max_words=9):
            final_items = []

            def _split_item(item):
                txt = item['text']
                words_list = txt.split()
                if len(words_list) <= max_words and len(txt) <= max_chars:
                    return [item]

                w_dict = item.get('words') or {}
                tokens = w_dict.get('text', [])
                starts = w_dict.get('start_time', [])
                ends = w_dict.get('end_time', [])

                word_indices = [idx for idx, t in enumerate(tokens) if t.strip()]
                if len(word_indices) <= 3:
                    return [item]

                mid_idx = len(word_indices) // 2
                best_split_k = mid_idx
                best_penalty = float('inf')

                for k in range(max(2, mid_idx - 2), min(len(word_indices) - 1, mid_idx + 3)):
                    w_before = tokens[word_indices[k-1]].lower()
                    w_after = tokens[word_indices[k]].lower()
                    pen = abs(k - mid_idx) * 6
                    if w_before in {'un', 'una', 'el', 'la', 'los', 'las', 'de', 'del', 'al', 'su', 'mi', 'tu', 'y', 'o'}:
                        pen += 50
                    if w_after in {'y', 'pero', 'que', 'cuando', 'donde', 'porque', 'aunque', 'para', 'de', 'en'}:
                        pen -= 15
                    if pen < best_penalty:
                        best_penalty = pen
                        best_split_k = k

                split_tok_idx = word_indices[best_split_k]
                split_time_ms = ends[word_indices[best_split_k - 1]] if best_split_k - 1 < len(ends) else int((item['duration'] // 2000))
                split_time_us = int(split_time_ms * 1000)

                toks_a = tokens[:split_tok_idx]
                starts_a = starts[:split_tok_idx]
                ends_a = ends[:split_tok_idx]
                txt_a = "".join(toks_a).strip()
                dur_a_us = max(400000, min(item['duration'] - 400000, split_time_us))

                item_a = {
                    'text': txt_a,
                    'start': item['start'],
                    'duration': dur_a_us,
                    'words': {'text': toks_a, 'start_time': starts_a, 'end_time': ends_a}
                }

                toks_b = tokens[split_tok_idx:]
                shift_ms = int(dur_a_us // 1000)
                starts_b = [max(0, s - shift_ms) for s in starts[split_tok_idx:]]
                ends_b = [max(0, e - shift_ms) for e in ends[split_tok_idx:]]
                txt_b = "".join(toks_b).strip()
                start_b_us = item['start'] + dur_a_us
                dur_b_us = max(400000, item['duration'] - dur_a_us)

                item_b = {
                    'text': txt_b,
                    'start': start_b_us,
                    'duration': dur_b_us,
                    'words': {'text': toks_b, 'start_time': starts_b, 'end_time': ends_b}
                }

                out = []
                out.extend(_split_item(item_a))
                out.extend(_split_item(item_b))
                return out

            for it in items:
                final_items.extend(_split_item(it))
            return final_items

        def balance_line(text: str, max_len: int = eff_max_chars) -> str:
            words = text.split()
            if not words:
                return text
            if len(text) <= max_len or len(words) <= 2:
                return text

            best_split = len(words) // 2
            best_penalty = float('inf')

            for i in range(1, len(words)):
                l1 = ' '.join(words[:i])
                l2 = ' '.join(words[i:])

                p_len1 = max(0, len(l1) - max_len) * 25
                p_len2 = max(0, len(l2) - max_len) * 25
                p_diff = abs(len(l1) - len(l2)) * 1.5

                if len(words[:i]) == 1:
                    p_len1 += 120
                if len(words[i:]) == 1:
                    p_len2 += 120

                if words[i-1].lower() in {'de', 'que', 'en', 'a', 'la', 'el', 'un', 'una', 'y', 'al', 'del'}:
                    p_len1 += 35

                total_p = p_len1 + p_len2 + p_diff
                if total_p < best_penalty:
                    best_penalty = total_p
                    best_split = i

            line1 = ' '.join(words[:best_split])
            line2 = ' '.join(words[best_split:])
            return f'{line1}\n{line2}'

        # Preprocessing: repair broken words/question marks, merge orphans, and split overflowing cards
        raw_items = fix_question_marks_and_broken_tokens(
            raw_items,
            keep_punctuation=getattr(self, 'keep_punctuation', False)
        )
        raw_items = merge_orphan_subtitles(raw_items)
        raw_items = split_long_subtitles(raw_items, max_chars=44, max_words=9)
        for idx, it in enumerate(raw_items):
            it['index'] = idx

        # 2. AI Processing with OpenRouter or Heuristic Highlighter
        ai_phrases = []
        effective_key = openrouter_key or (getattr(highlighter, 'api_key', None) if getattr(highlighter, 'provider', None) == 'openrouter' else None) or os.environ.get('OPENROUTER_API_KEY')
        if not effective_key:
            cfg_p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.cc_subs_pro_config.json')
            if os.path.isfile(cfg_p):
                try:
                    with open(cfg_p, 'r', encoding='utf-8') as f:
                        cfg_d = json.load(f)
                        effective_key = cfg_d.get('openrouter_key') or cfg_d.get('api_key')
                except Exception:
                    pass
        if effective_key:
            try:
                m = model or getattr(highlighter, 'model', None) or DEFAULT_MODEL
                if log_fn:
                    log_fn(f"[*] Conectando con OpenRouter ({m})...")
                client = OpenRouterClient(api_key=effective_key, model=m)
                ai_res = client.process_subtitles(raw_items)
                if ai_res:
                    idx_to_text = {item['index']: item['text'] for item in raw_items}
                    for h in ai_res.get('highlights', []):
                        p = convert_spanish_numbers_to_digits(clean_subtitle_text(h.get('phrase', '')))
                        tone = h.get('tone', 'normal')
                        if not p:
                            t_idx = h.get('target_index')
                            if t_idx is not None:
                                p = convert_spanish_numbers_to_digits(clean_subtitle_text(idx_to_text.get(t_idx, '')))
                        if p:
                            ai_phrases.append({'phrase': p, 'tone': tone})
                    msg = f"[+] OpenRouter procesó subtítulos y curó {len(ai_phrases)} palabras destacadas para la plantilla."
                    logger.info(msg)
                    if log_fn:
                        log_fn(msg)
            except Exception as e:
                msg = f"[!] Error en OpenRouter ({e}). Usando generador heurístico de respaldo..."
                logger.warning(msg)
                if log_fn:
                    log_fn(msg)

        if getattr(self, 'keep_punctuation', False):
            heuristic_punctuation_fallback(raw_items)

        raw_items = self._split_internal_clause_punctuation(
            raw_items,
            keep_punctuation=getattr(self, 'keep_punctuation', False),
            is_all_uppercase=bool(self.preset_data and self.preset_data.get('uppercase', False)),
        )

        raw_items, precomputed_step_plan, ai_phrases = self._run_step_number_preparation(
            raw_items,
            openrouter_key=openrouter_key,
            highlighter=highlighter,
            model=model,
            ai_phrases=ai_phrases,
        )

        full_script = " ".join(item['text'] for item in raw_items)
        phrases_to_highlight = ai_phrases

        if not phrases_to_highlight and highlighter:
            try:
                suggested = highlighter.suggest_highlights(full_script, count=15)
                phrases_to_highlight = [{'phrase': clean_subtitle_text(p), 'tone': 'normal'} for p in suggested if clean_subtitle_text(p)]
            except Exception as e:
                logger.warning(f"Highlighter error: {e}")

        if not phrases_to_highlight:
            from ai.highlighter import AIHighlighter
            hl = AIHighlighter(provider='heuristic')
            suggested = hl.suggest_highlights(full_script, count=15)
            phrases_to_highlight = [{'phrase': clean_subtitle_text(p), 'tone': 'normal'} for p in suggested if clean_subtitle_text(p)]

        # 3. Setup styling configs
        top_style = self.default_style
        hl_style = getattr(self, 'highlight_cfg', self.highlight_style)
        tmpl_cfg = getattr(self, 'preset_data', {}).get('template', {})
        anim_cfg = getattr(self, 'preset_data', {}).get('animation', {})

        base_font = resolve_font_path(top_style.get('font_path', 'Liliana-Bold.otf'))
        hl_font = resolve_font_path(hl_style.get('font_path', 'Liliana-Black.otf'))
        base_size = float(top_style.get('font_size', 9.0))
        hl_size = float(hl_style.get('font_size', 11.0))
        base_color = top_style.get('rgb_color', [1, 1, 1])
        hl_color = hl_style.get('rgb_color', [0.99215686321258545, 0.901960790157318, 0.60392159223556519])
        y_pos = float(top_style.get('y', -0.049913544668588106))
        layer_name = tmpl_cfg.get('layer_name', 'D6B3869B-42B9-43ED-8435-C814651D7122')
        effect_id = tmpl_cfg.get('effect_id', '7331663549263023366')
        tmpl_name = tmpl_cfg.get('name', '基础上浮')
        tmpl_path = resolve_effect_path(effect_id, tmpl_cfg.get('path', ''))

        anim_res_id = anim_cfg.get('resource_id', '7258195155394499074')
        anim_path = resolve_effect_path('55651785', anim_cfg.get('path', ''))
        anim_duration = int(anim_cfg.get('duration', 500000))

        shadow_obj = top_style.get('shadow', {
            "thickness_projection_angle": -45,
            "thickness_projection_enable": False,
            "alpha": 0.9206600189208984,
            "distance": 4.902493000030518,
            "content": {"render_type": "solid", "solid": {"color": [0, 0, 0]}},
            "feather": 0.017568999901413918,
            "diffuse": 0.017568999901413918,
            "angle": -28.152999877929688,
            "thickness_projection_distance": 0
        })

        last_highlight_us = -int(effective_min_pacing * 1e6)
        neutral_segments = min_neutral
        highlight_count = 0
        click_starts = []

        new_texts = []
        new_tmpls = []
        new_anims = []
        new_segments = []

        # 4. Process each subtitle segment
        for item_idx, curr in enumerate(raw_items):
            clean_text = clean_subtitle_text(curr['text'], keep_punctuation=getattr(self, 'keep_punctuation', False))
            formatted_text = balance_line(clean_text)
            curr_start = curr['start']
            curr_dur = curr['duration']
            old_t_mat = curr.get('text_material')

            # Acoustic healing & lead-out duration calculation
            nxt_start = raw_items[item_idx + 1]['start'] if item_idx + 1 < len(raw_items) else curr_start + curr_dur + 5000000

            old_w = curr.get('words') or (old_t_mat.get('words', {}) if (old_t_mat and isinstance(old_t_mat.get('words'), dict)) else {})
            old_words_list = []
            for txt, ws, we in zip(old_w.get('text', []), old_w.get('start_time', []), old_w.get('end_time', [])):
                if txt.strip():
                    old_words_list.append((txt.strip(), ws, we))

            max_wend_us = (max(we for _, _, we in old_words_list) * 1000) if old_words_list else curr_dur
            eff_dur = max(curr_dur, max_wend_us)
            if curr_start + eff_dur > nxt_start - 50000 and item_idx + 1 < len(raw_items):
                eff_dur = max(curr_dur, nxt_start - curr_start - 50000)

            gap_after = nxt_start - (curr_start + eff_dur)
            padding_us = min(500000, gap_after - 80000) if gap_after > 150000 else 0
            final_dur_us = eff_dur + padding_us
            final_dur_ms = int(final_dur_us // 1000)

            # Tokenize preserving spaces and newlines so letter indexing never drifts
            tokens = [tok for tok in re.split(r'(\s+)', formatted_text) if tok]
            text_words = [tok for tok in tokens if not tok.isspace()]
            
            matched_timings = []
            if len(old_words_list) <= 1 and len(text_words) > 1:
                step_ms = final_dur_ms / len(text_words)
                for k, tw in enumerate(text_words):
                    ws = int(k * step_ms)
                    we = int((k + 1) * step_ms)
                    matched_timings.append((tw, ws, we))
            else:
                old_idx = 0
                for tw in text_words:
                    clean_tw = re.sub(r'[^\w]', '', tw.lower())
                    found = False
                    while old_idx < len(old_words_list):
                        ow, ow_s, ow_e = old_words_list[old_idx]
                        old_idx += 1
                        clean_ow = re.sub(r'[^\w]', '', ow.lower())
                        if clean_tw == clean_ow or clean_tw in clean_ow or clean_ow in clean_tw:
                            matched_timings.append((tw, ow_s, ow_e))
                            found = True
                            break
                    if not found:
                        prev_e = matched_timings[-1][2] if matched_timings else 0
                        matched_timings.append((tw, prev_e, min(prev_e + 250, final_dur_ms)))

            # Accelerate word entrance timings so final words appear earlier and have ample display time
            if matched_timings:
                last_idx = len(matched_timings) - 1
                last_w, last_s, last_e = matched_timings[last_idx]

                min_last_hold = max(550, int(final_dur_ms * 0.42))
                if final_dur_ms < 1100:
                    min_last_hold = max(420, int(final_dur_ms * 0.45))
                min_last_hold = min(min_last_hold, max(300, final_dur_ms - 200))

                target_last_start = max(0, final_dur_ms - min_last_hold)

                if last_s > target_last_start and last_s > 0:
                    alpha = target_last_start / float(last_s)
                    new_matched = []
                    for k_idx, (tw, s_val, e_val) in enumerate(matched_timings):
                        if k_idx == last_idx:
                            new_s = target_last_start
                            new_e = final_dur_ms
                        else:
                            new_s = int(s_val * alpha)
                            nxt_s_scaled = int(matched_timings[k_idx + 1][1] * alpha) if k_idx + 1 < last_idx else target_last_start
                            scaled_e = int(e_val * alpha)
                            new_e = max(new_s, min(scaled_e, nxt_s_scaled))
                        new_matched.append((tw, new_s, new_e))
                    matched_timings = new_matched
                else:
                    matched_timings[last_idx] = (last_w, min(last_s, target_last_start), final_dur_ms)

                if matched_timings[-1][2] > final_dur_ms:
                    max_t = matched_timings[-1][2]
                    matched_timings = [
                        (tw, int(s * final_dur_ms / max_t), int(e * final_dur_ms / max_t))
                        for (tw, s, e) in matched_timings
                    ]

            token_texts = []
            token_starts = []
            token_ends = []
            word_k = 0
            for tok in tokens:
                token_texts.append(tok)
                if not tok.isspace():
                    tw, ws, we = matched_timings[word_k]
                    ws_ms = int(ws)
                    we_ms = int(we)
                    if word_k == len(text_words) - 1:
                        we_ms = max(we_ms, final_dur_ms)
                    token_starts.append(ws_ms)
                    token_ends.append(we_ms)
                    word_k += 1
                else:
                    prev_e = token_ends[-1] if token_ends else 0
                    nxt_s = int(matched_timings[word_k][1]) if word_k < len(matched_timings) else prev_e
                    token_starts.append(prev_e)
                    token_ends.append(max(prev_e, nxt_s))

            time_since_last_sec = (curr_start - last_highlight_us) / 1e6
            can_highlight = (time_since_last_sec >= effective_min_pacing) and (neutral_segments >= min_neutral)

            matched_phrase = None
            hl_range = None

            if can_highlight:
                clean_lower = formatted_text.lower()
                for cand in phrases_to_highlight:
                    cand_str = cand.get('phrase', '') if isinstance(cand, dict) else str(cand)
                    cand_clean = clean_subtitle_text(cand_str)
                    if not cand_clean or all(is_weak_highlight_word(w) for w in cand_clean.split()):
                        continue

                    cand_words = cand_clean.split()
                    if not cand_words:
                        continue

                    # 1. Whole-word regex match
                    pattern = r'\b' + r'\s+'.join(re.escape(w) for w in cand_words) + r'\b'
                    m = re.search(pattern, formatted_text, re.IGNORECASE)
                    if m:
                        matched_phrase = cand_clean
                        hl_range = (m.start(), m.end())
                        break

                    # 2. Substring match expanded to full word boundaries (e.g. "composición" -> "recomposición")
                    if len(cand_clean) >= 4:
                        idx_match = clean_lower.find(cand_clean.lower())
                        if idx_match != -1:
                            matched_phrase = cand_clean
                            raw_start = idx_match
                            raw_end = idx_match + len(cand_clean)
                            # Expand to full word boundaries so we never split prefixes/suffixes like "re-"
                            while raw_start > 0 and not formatted_text[raw_start - 1].isspace():
                                raw_start -= 1
                            while raw_end < len(formatted_text) and not formatted_text[raw_end].isspace():
                                raw_end += 1
                            while raw_end > raw_start and formatted_text[raw_end - 1] in '.,;:!?¿¡"\'':
                                raw_end -= 1
                            while raw_start < raw_end and formatted_text[raw_start] in '.,;:!?¿¡"\'':
                                raw_start += 1
                            hl_range = (raw_start, raw_end)
                            break

            # Build styles
            styles = []
            L = len(formatted_text)
            if hl_range:
                h_start, h_end = hl_range
                if h_start > 0:
                    styles.append({
                        "fill": {"content": {"render_type": "solid", "solid": {"color": base_color}}},
                        "font": {"path": base_font, "id": ""},
                        "range": [0, h_start],
                        "size": int(base_size),
                        "shadows": [copy.deepcopy(shadow_obj)]
                    })
                styles.append({
                    "fill": {"content": {"render_type": "solid", "solid": {"color": hl_color}}},
                    "font": {"path": hl_font, "id": ""},
                    "range": [h_start, h_end],
                    "size": int(hl_size),
                    "useLetterColor": True,
                    "shadows": [copy.deepcopy(shadow_obj)]
                })
                if h_end < L:
                    styles.append({
                        "fill": {"content": {"render_type": "solid", "solid": {"color": base_color}}},
                        "font": {"path": base_font, "id": ""},
                        "range": [h_end, L],
                        "size": int(base_size),
                        "shadows": [copy.deepcopy(shadow_obj)]
                    })
                last_highlight_us = curr_start
                neutral_segments = 0
                highlight_count += 1
                click_starts.append(curr_start)
            else:
                styles.append({
                    "fill": {"content": {"render_type": "solid", "solid": {"color": base_color}}},
                    "font": {"path": base_font, "id": ""},
                    "range": [0, L],
                    "size": int(base_size),
                    "shadows": [copy.deepcopy(shadow_obj)]
                })
                neutral_segments += 1

            new_text_id = str(uuid.uuid4()).upper()
            new_tmpl_id = str(uuid.uuid4()).upper()
            new_anim_id = str(uuid.uuid4()).upper()
            new_info_id = str(uuid.uuid4()).upper()

            # Text material
            text_mat = {
                "id": new_text_id,
                "name": layer_name,
                "recognize_text": clean_text,
                "recognize_task_id": old_t_mat.get('recognize_task_id', '') if old_t_mat else '',
                "content": json.dumps({"text": formatted_text, "styles": styles}, ensure_ascii=False, separators=(',', ':')),
                "base_content": "",
                "type": "text",
                "font_path": hl_font if hl_range else base_font,
                "font_size": hl_size if hl_range else base_size,
                "font_title": "none",
                "font_name": "",
                "fonts": [],
                "text_color": "#fde69a" if hl_range else "#ffffff",
                "text_alpha": 1.0,
                "alignment": 1,
                "line_feed": 1,
                "line_spacing": 0.05752961029877559,
                "is_rich_text": True,
                "has_shadow": False,
                "shadow_color": "#000000ea",
                "shadow_alpha": 0.9206600189208984,
                "shadow_distance": 4.902493000030518,
                "shadow_smoothing": 0.017568999901413918,
                "shadow_angle": -28.152999877929688,
                "shadow_point": {"x": 0.0, "y": 0.0},
                "shadow_thickness_projection_enable": False,
                "shadow_thickness_projection_angle": 0.0,
                "words": {"text": token_texts, "start_time": token_starts, "end_time": token_ends},
                "current_words": {"start_time": [], "end_time": [], "text": []},
                "global_alpha": 1.0,
                "combo_info": {"text_templates": []},
                "caption_template_info": {"category_id": "", "category_name": "", "effect_id": "", "is_new": False, "path": "", "request_id": "", "resource_id": "", "resource_name": "", "source_platform": 0, "third_resource_id": ""},
                "layer_weight": 1,
                "letter_spacing": 0.0,
                "text_curve": None,
                "text_loop_on_path": False,
                "offset_on_path": 0.0,
                "enable_path_typesetting": False,
                "text_exceeds_path_process_type": 0,
                "text_typesetting_paths": None,
                "text_typesetting_paths_file": "",
                "text_typesetting_path_index": 0,
                "border_alpha": 0.0,
                "border_color": "",
                "border_width": 0.0,
                "border_mode": 0,
                "style_name": "",
                "initial_scale": 1.0,
                "font_url": "",
                "typesetting": 0,
                "use_effect_default_color": False,
                "shape_clip_x": False,
                "shape_clip_y": False,
                "ktv_color": "",
                "text_to_audio_ids": [],
                "bold_width": 0.008,
                "italic_degree": 10,
                "underline": False,
                "underline_width": 0.05,
                "underline_offset": 0.22,
                "sub_type": 0,
                "check_flag": 47,
                "text_size": 30,
                "font_category_name": "",
                "font_source_platform": 0,
                "font_third_resource_id": "",
                "font_category_id": "",
                "add_type": 1,
                "operation_type": 0,
                "recognize_type": 0,
                "background_color": "",
                "background_alpha": 1.0,
                "background_style": 0,
                "background_round_radius": 0.0,
                "background_width": 0.14,
                "background_height": 0.14,
                "background_vertical_offset": 0.0,
                "background_horizontal_offset": 0.0,
                "background_fill": "",
                "single_char_bg_enable": False,
                "single_char_bg_color": "",
                "single_char_bg_alpha": 1.0,
                "single_char_bg_round_radius": 0.3,
                "single_char_bg_width": 0.0,
                "single_char_bg_height": 0.0,
                "single_char_bg_vertical_offset": 0.0,
                "single_char_bg_horizontal_offset": 0.0,
                "font_team_id": "",
                "tts_auto_update": False,
                "text_preset_resource_id": "",
                "group_id": f"Auto_{int(curr_start // 1000)}",
                "preset_id": "",
                "preset_name": "",
                "preset_category": "",
                "preset_category_id": "",
                "preset_index": 0,
                "preset_has_set_alignment": False,
                "force_apply_line_max_width": True,
                "language": "en-US",
                "relevance_segment": [],
                "original_size": [],
                "fixed_width": -1.0,
                "fixed_height": -1.0,
                "autoAdaptCanvasEnabled": False,
                "line_max_width": 0.82,
                "oneline_cutoff": False,
                "cutoff_postfix": "",
                "subtitle_template_original_fontsize": 0.0,
                "subtitle_keywords": None,
                "inner_padding": -1.0,
                "multi_language_current": "none",
                "source_from": "",
                "is_lyric_effect": False,
                "lyric_group_id": "",
                "lyrics_template": {"category_id": "", "category_name": "", "effect_id": "", "panel": "", "path": "", "request_id": "", "resource_id": "", "resource_name": ""},
                "is_batch_replace": False,
                "is_words_linear": False,
                "ssml_content": "",
                "subtitle_keywords_config": None,
                "sub_template_id": -1,
                "translate_original_text": ""
            }
            new_texts.append(text_mat)

            # Animation material
            anim_mat = {
                "id": new_anim_id,
                "type": "sticker_animation",
                "animations": [{
                    "id": "",
                    "type": "loop",
                    "start": 0,
                    "duration": anim_duration,
                    "path": anim_path,
                    "platform": "all",
                    "resource_id": anim_res_id,
                    "third_resource_id": "",
                    "source_platform": 0,
                    "name": "",
                    "category_id": "",
                    "category_name": "",
                    "panel": "",
                    "material_type": "sticker",
                    "anim_adjust_params": None,
                    "request_id": ""
                }],
                "multi_language_current": "none"
            }
            new_anims.append(anim_mat)

            # Template material
            max_line_len = max(len(l) for l in formatted_text.split('\n'))
            tmpl_mat = {
                "id": new_tmpl_id,
                "version": "1.0.0",
                "effect_id": effect_id,
                "resource_id": effect_id,
                "third_resource_id": tmpl_cfg.get('third_resource_id', '7262313922844168705'),
                "name": tmpl_name,
                "type": "text_template_subtitle",
                "path": tmpl_path,
                "category_id": "",
                "category_name": "",
                "platform": "all",
                "text_to_audio_ids": [],
                "source_platform": 1,
                "resources": [
                    {
                        "panel": "fonts",
                        "path": resolve_font_path("ProximaNova-Semibold.ttf"),
                        "resource_id": "7148719615961469441",
                        "source_platform": 0
                    },
                    {
                        "panel": "text",
                        "path": anim_path,
                        "resource_id": anim_res_id,
                        "source_platform": 0
                    }
                ],
                "formula_id": "",
                "text_info_resources": [{
                    "id": new_info_id,
                    "attach_info": {
                        "start_time": 0,
                        "duration": final_dur_us,
                        "original_size_width": float(max_line_len * 22.0),
                        "original_size_height": 105.0 if '\n' in formatted_text else 52.0,
                        "clip": {
                            "scale": {"x": 1.085138201713562, "y": 1.085138201713562},
                            "rotation": 0.0,
                            "transform": {"x": 0.0, "y": 0.0},
                            "flip": {"vertical": False, "horizontal": False},
                            "alpha": 1.0
                        }
                    },
                    "text_material_id": new_text_id,
                    "extra_material_refs": [new_anim_id],
                    "clip_type": "",
                    "lyric_keyframes": [],
                    "word_index": [],
                    "order_in_layer": 0,
                    "capital": ""
                }],
                "non_text_info_resources": [],
                "check_flag": 7,
                "text_template_preset_resource_id": "",
                "is_3d": False,
                "is_pre_rendered": False,
                "aigc_type": "none",
                "text_template_resource_type": "subtitle_template",
                "aigc_config": {
                    "prompt": "", "seed": 0, "model": "",
                    "font_item": {"category_id": "", "category_name": "", "effect_id": "", "file_uri": "", "id": str(uuid.uuid4()).upper(), "path": "", "request_id": "", "resource_id": "", "source_platform": 0, "team_id": "", "third_resource_id": "", "title": ""}
                },
                "request_id": "",
                "origin_word_info": {"end_time": 0, "keyword_ranges": [], "start_time": 0, "text": "", "words": []},
                "current_word_info": {"end_time": 0, "keyword_ranges": [], "start_time": 0, "text": "", "words": []},
                "is_dynamic_build": False,
                "is_ai_emoji": False,
                "is_lyric_effect": False,
                "lyric_group_id": "",
                "merge_content": "",
                "is_uneven_animation": False,
                "material_text_ranges": [],
                "ai_emoji_config": None,
                "preview_time": 0.1,
                "render_mode": 0
            }
            new_tmpls.append(tmpl_mat)

            # Build segment in track
            new_seg = {
                "id": str(uuid.uuid4()).upper(),
                "material_id": new_tmpl_id,
                "target_timerange": {
                    "start": curr_start,
                    "duration": final_dur_us
                },
                "source_timerange": None,
                "render_timerange": {"start": 0, "duration": 0},
                "speed": 1.0,
                "volume": 1.0,
                "extra_material_refs": [new_anim_id],
                "render_index": 14000,
                "track_render_index": first_text_idx,
                "clip": {
                    "scale": {"x": 1.0, "y": 1.0},
                    "transform": {"x": 0.0, "y": y_pos},
                    "rotation": 0.0,
                    "flip": {"vertical": False, "horizontal": False},
                    "alpha": 1.0
                },
                "uniform_scale": {"on": True, "value": 1.0},
                "visible": True,
                "enable_color_curves": True,
                "enable_hsl_curves": True,
                "enable_color_wheels": True,
                "enable_video_mask": True
            }
            new_segments.append(new_seg)

        # 5. Update track segments and materials in project (preserving overlay materials)
        preserved_texts = [t for t in texts_list if isinstance(t, dict) and t.get('id') in preserved_text_ids]
        preserved_tmpls = [tm for tm in materials.get('text_templates', []) if isinstance(tm, dict) and tm.get('id') in preserved_tmpl_ids]
        text_track['segments'] = new_segments
        materials['texts'] = preserved_texts + new_texts
        materials['text_templates'] = preserved_tmpls + new_tmpls

        existing_non_sticker_anims = [
            a for a in materials.get('material_animations', [])
            if a.get('type') != 'sticker_animation' or a.get('id') in preserved_anim_ids
        ]
        materials['material_animations'] = existing_non_sticker_anims + new_anims

        # 6. Clean up any extra text tracks from old dual runs
        if len(text_track_indices) > 1:
            for extra_idx in text_track_indices[1:]:
                project.data['tracks'][extra_idx]['segments'] = []

        # 7. Add sound FX if configured
        if getattr(self, 'sound_fx', {}).get('enabled', False) and click_starts:
            vol = float(self.sound_fx.get('volume', 0.65))
            snd_name = self.sound_fx.get('name', 'Click_Mouse_Click_02(864360)')
            snd_path = self.sound_fx.get('path')
            snd_file = self.sound_fx.get('filename', '')
            if not snd_path or not os.path.isfile(snd_path):
                snd_path = get_default_click_sound_path(sound_name=snd_name, filename=snd_file)
            self._add_click_sound_fx(project.data, click_starts, volume=vol, sound_name=snd_name, sound_path=snd_path)

        self._detect_and_apply_step_badges(
            project,
            raw_items,
            openrouter_key=openrouter_key,
            highlighter=highlighter,
            model=model,
            log_fn=log_fn,
            precomputed_step_plan=precomputed_step_plan,
        )
        self._extend_last_subtitle_to_video_end(project.data)
        project._parse_subtitles()
        return len(raw_items), highlight_count

    @staticmethod
    def _chunk_dentok_escalera(text: str) -> List[str]:
        """
        Particiona una tarjeta de subtítulo (hook o punchline clave) en 2 a 4 peldaños
        en formato escalera para el estilo Dentok.
        Evita cortar en conectores/preposiciones finales y respeta la sintaxis natural española.
        """
        words = text.split()
        n = len(words)
        if n <= 1:
            return [text]
        if n == 2:
            return [words[0], words[1]]

        CONNECTING_END_WORDS = {
            'de', 'del', 'en', 'a', 'al', 'con', 'por', 'para', 'sin', 'sobre',
            'el', 'la', 'los', 'las', 'un', 'una', 'unos', 'unas',
            'y', 'e', 'ni', 'o', 'u', 'que', 'su', 'sus', 'mi', 'mis', 'tu', 'tus',
            'te', 'me', 'se', 'nos', 'le', 'les', 'como', 'tan', 'más'
        }
        NATURAL_START_WORDS = {
            'un', 'una', 'el', 'la', 'los', 'las', 'de', 'del', 'en', 'para', 'por', 'con', 'sin', 'ni', 'y'
        }

        if n in (3, 4):
            target_k_options = [2, 3]
        elif n in (5, 6):
            target_k_options = [3, 4]
        else:
            target_k_options = [4, 3]

        best_chunks = None
        best_penalty = float('inf')

        for k in target_k_options:
            def get_partitions(remaining_words, parts_left):
                if parts_left == 1:
                    if 1 <= len(remaining_words) <= 4:
                        yield [remaining_words]
                    return
                for sz in range(1, min(4, len(remaining_words) - parts_left + 2)):
                    chunk = remaining_words[:sz]
                    rest = remaining_words[sz:]
                    for sub in get_partitions(rest, parts_left - 1):
                        yield [chunk] + sub

            for partition in get_partitions(words, k):
                pen = 0
                for idx_p, part in enumerate(partition[:-1]):
                    last_w = part[-1].lower().strip('.,!?')
                    next_first_w = partition[idx_p + 1][0].lower().strip('.,!?')
                    if last_w in CONNECTING_END_WORDS:
                        pen += 120
                    if next_first_w in NATURAL_START_WORDS:
                        pen -= 35
                    if len(part) > 3:
                        pen += 30
                    if len(part) == 1 and last_w in CONNECTING_END_WORDS:
                        pen += 80

                punch = partition[-1]
                last_w = punch[-1].lower().strip('.,!?')
                if last_w in CONNECTING_END_WORDS:
                    pen += 150
                if len(punch) > 3:
                    pen += 40

                sizes = [len(p) for p in partition]
                pen += (max(sizes) - min(sizes)) * 6
                if n >= 7 and k == 4:
                    pen -= 30

                if pen < best_penalty:
                    best_penalty = pen
                    best_chunks = partition

        if not best_chunks:
            step_sz = max(1, n // 3)
            best_chunks = [words[i:i + step_sz] for i in range(0, n, step_sz)]

        res = []
        for i, p in enumerate(best_chunks):
            s = ' '.join(p)
            if i == 0:
                s = s[0].upper() + s[1:] if len(s) > 1 else s.upper()
            res.append(s)
        return res

    def auto_dentok_process(
        self,
        project: Any,
        highlighter: Optional[Any] = None,
        openrouter_key: Optional[str] = None,
        model: Optional[str] = None,
        min_pacing_sec: float = 20.0,
        max_pacing_sec: float = 30.0,
        max_chars_per_line: int = HARD_MAX_LINE_CHARS,
        max_words_per_line: int = 6,
        log_fn: Optional[Callable[[str], None]] = None
    ) -> Tuple[int, int]:
        """
        Procesa subtítulos según las especificaciones del preset Dentok:
        - Hook (Segmento 0) SIEMPRE en formato escalera con Playfair Display Italic (#FFFFFF).
        - Momentos clave muy escasos (espaciados >= 20s, máx 2-3 en todo el video) en formato escalera.
        - Peldaños 0..(K-2) en tamaño 14.08, peldaño punchline en 18.08.
        - Tiempos de entrada progresivos por peldaño y salida simultánea al final de la tarjeta.
        - Subtítulos generales largos y elegantes sin animación en Helvetica Regular (#FFFFFF),
          tamaño 6.2, y=-0.167.
        - Pista 0 (flag=1) aloja subtítulos generales; Pistas 1..4 (flag=0) alojan los 4 peldaños de escalera.
        """
        self._strip_existing_step_tracks(project.data)
        self._strip_existing_sfx_tracks(project.data)
        project._parse_subtitles()
        preserved_text_ids, preserved_tmpl_ids, _ = self._collect_preserved_overlay_ids(project.data)

        # 1. Extraer subtítulos solo de pistas de subtítulos (preservando Pasos y overlays)
        text_track_indices = self._get_subtitle_text_track_indices(project.data)
        if not text_track_indices:
            logger.warning("No text track found in project.")
            return 0, 0

        materials = project.data.setdefault('materials', {})
        texts_list = materials.setdefault('texts', [])
        texts_by_id = {t['id']: t for t in texts_list if isinstance(t, dict) and 'id' in t}
        templates_by_id = {t['id']: t for t in materials.setdefault('text_templates', []) if isinstance(t, dict) and 'id' in t}

        all_segments = []
        for t_idx in text_track_indices:
            t = project.data['tracks'][t_idx]
            for seg in t.get('segments', []):
                all_segments.append(seg)

        all_segments.sort(key=lambda s: s.get('target_timerange', {}).get('start', 0))

        raw_items = []
        seen_starts = set()
        for seg in all_segments:
            st = seg.get('target_timerange', {}).get('start', 0)
            mat_id = seg.get('material_id')
            t_mat = None
            if mat_id in texts_by_id:
                t_mat = texts_by_id[mat_id]
            elif mat_id in templates_by_id:
                res_list = templates_by_id[mat_id].get('text_info_resources', [])
                if res_list and res_list[0].get('text_material_id') in texts_by_id:
                    t_mat = texts_by_id[res_list[0]['text_material_id']]

            raw_text = ''
            if t_mat:
                c_str = t_mat.get('content', '')
                try:
                    c_obj = json.loads(c_str)
                    raw_text = c_obj.get('text', '')
                except Exception:
                    raw_text = t_mat.get('recognize_text', '')

            txt = clean_subtitle_text(raw_text, keep_punctuation=getattr(self, 'keep_punctuation', False))
            if not txt:
                continue

            if st in seen_starts:
                continue
            seen_starts.add(st)

            tr = seg.get('target_timerange', {})
            start_us = tr.get('start', 0)
            dur_us = tr.get('duration', 0)

            raw_items.append({
                'index': len(raw_items),
                'segment': seg,
                'text_material': t_mat,
                'text': txt,
                'start': start_us,
                'end': start_us + dur_us,
                'duration': dur_us,
                'words': t_mat.get('words') if t_mat else None
            })

        if not raw_items:
            return 0, 0

        # Helper para evitar conectores o palabras sueltas aisladas
        ORPHAN_CONNECTORS = {
            'que', 'la', 'lo', 'el', 'de', 'y', 'en', 'un', 'una', 'a', 'por', 'con', 'o',
            'pero', 'si', 'es', 'se', 'te', 'me', 'su', 'al', 'del', 'los', 'las', 'unos', 'unas'
        }

        def merge_orphan_subtitles(items):
            merged = []
            i = 0
            while i < len(items):
                curr = items[i]
                words = curr['text'].split()
                is_orphan = (len(words) <= 1 and (not words or words[0].lower() in ORPHAN_CONNECTORS)) or (len(words) == 1 and curr['duration'] < 700000)
                if is_orphan:
                    if i + 1 < len(items):
                        nxt = items[i+1]
                        nxt['text'] = curr['text'] + ' ' + nxt['text']
                        c_w = curr.get('words') or {}
                        n_w = nxt.get('words') or {}
                        if c_w and n_w:
                            nxt_shift_ms = int((nxt['start'] - curr['start']) // 1000)
                            shifted_n_starts = [s + nxt_shift_ms for s in n_w.get('start_time', [])]
                            shifted_n_ends = [e + nxt_shift_ms for e in n_w.get('end_time', [])]
                            nxt['words'] = {
                                'text': c_w.get('text', []) + [' '] + n_w.get('text', []),
                                'start_time': c_w.get('start_time', []) + [0] + shifted_n_starts,
                                'end_time': c_w.get('end_time', []) + [0] + shifted_n_ends
                            }
                        nxt['duration'] = (nxt['start'] + nxt['duration']) - curr['start']
                        nxt['start'] = curr['start']
                    elif merged:
                        prev = merged[-1]
                        prev['text'] = prev['text'] + ' ' + curr['text']
                        prev['duration'] = (curr['start'] + curr['duration']) - prev['start']
                    i += 1
                    continue
                merged.append(curr)
                i += 1
            return merged

        raw_items = fix_question_marks_and_broken_tokens(
            raw_items,
            keep_punctuation=getattr(self, 'keep_punctuation', False)
        )
        raw_items = merge_orphan_subtitles(raw_items)

        # Helper para dividir tarjetas largas que desborden los márgenes seguros de pantalla (como en Ana Otorrino)
        CLAUSE_STARTERS = {'y', 'pero', 'que', 'cuando', 'donde', 'porque', 'aunque', 'para', 'de', 'en', 'por', 'con', 'sin', 'como', 'si'}
        CONNECTORS_BEFORE = {'un', 'una', 'el', 'la', 'los', 'las', 'de', 'del', 'al', 'su', 'mi', 'tu', 'y', 'o'}

        def split_long_subtitles(items, max_chars=42, max_words=8):
            final_items = []
            def _split_item(item):
                if item.get('index') == 0:
                    return [item]
                txt = item['text']
                words_list = txt.split()
                if len(words_list) <= max_words and len(txt) <= max_chars:
                    return [item]
                w_dict = item.get('words') or {}
                tokens = w_dict.get('text', [])
                starts = w_dict.get('start_time', [])
                ends = w_dict.get('end_time', [])
                word_indices = [idx for idx, t in enumerate(tokens) if t.strip()]
                if len(word_indices) <= 3:
                    word_indices = list(range(len(words_list)))
                    tokens = words_list
                    starts = [0] * len(words_list)
                    ends = [int(item['duration'] // 1000)] * len(words_list)

                mid_idx = len(word_indices) // 2
                best_split_k = mid_idx
                best_penalty = float('inf')
                for k in range(max(2, mid_idx - 2), min(len(word_indices) - 1, mid_idx + 3)):
                    w_before = tokens[word_indices[k-1]].lower()
                    w_after = tokens[word_indices[k]].lower()
                    pen = abs(k - mid_idx) * 6
                    if w_before in CONNECTORS_BEFORE:
                        pen += 50
                    if w_after in CLAUSE_STARTERS:
                        pen -= 25
                    if pen < best_penalty:
                        best_penalty = pen
                        best_split_k = k
                split_tok_idx = word_indices[best_split_k]
                split_time_ms = ends[word_indices[best_split_k - 1]] if best_split_k - 1 < len(ends) else int((item['duration'] // 2000))
                split_time_us = int(split_time_ms * 1000)
                toks_a = tokens[:split_tok_idx]
                txt_a = " ".join([t for t in toks_a if t.strip()]).strip()
                dur_a_us = max(400000, min(item['duration'] - 400000, split_time_us))
                item_a = {'index': item.get('index'), 'text': txt_a, 'start': item['start'], 'end': item['start'] + dur_a_us, 'duration': dur_a_us, 'words': {'text': toks_a, 'start_time': starts[:split_tok_idx], 'end_time': ends[:split_tok_idx]}}
                toks_b = tokens[split_tok_idx:]
                shift_ms = int(dur_a_us // 1000)
                starts_b = [max(0, s - shift_ms) for s in starts[split_tok_idx:]] if starts else []
                ends_b = [max(0, e - shift_ms) for e in ends[split_tok_idx:]] if ends else []
                txt_b = " ".join([t for t in toks_b if t.strip()]).strip()
                start_b_us = item['start'] + dur_a_us
                dur_b_us = max(400000, item['duration'] - dur_a_us)
                item_b = {'index': item.get('index'), 'text': txt_b, 'start': start_b_us, 'end': start_b_us + dur_b_us, 'duration': dur_b_us, 'words': {'text': toks_b, 'start_time': starts_b, 'end_time': ends_b}}
                out = []
                out.extend(_split_item(item_a))
                out.extend(_split_item(item_b))
                return out
            for it in items:
                final_items.extend(_split_item(it))
            return final_items

        margin_cfg = getattr(self, 'margins', {})
        max_tot = int(margin_cfg.get('max_chars_total', 42))
        max_wds = int(margin_cfg.get('max_words_per_line', 5)) * 2
        raw_items = split_long_subtitles(raw_items, max_chars=max_tot, max_words=max_wds)
        for idx, it in enumerate(raw_items):
            it['index'] = idx

        # Helper para equilibrar líneas de subtítulos generales dentro de la zona segura
        eff_max_chars = max_chars_per_line if (max_chars_per_line is not None and max_chars_per_line not in (18, HARD_MAX_LINE_CHARS)) else int(margin_cfg.get('max_chars_per_line', HARD_MAX_LINE_CHARS))

        def balance_line(text: str, max_len: int = eff_max_chars) -> str:
            words = text.split()
            if not words:
                return text
            if len(text) <= max_len or len(words) < 2:
                t = ' '.join(words)
                return t[0].upper() + t[1:] if len(t) > 1 else t.upper()

            best_split = len(words) // 2
            best_penalty = float('inf')

            for i in range(1, len(words)):
                l1 = ' '.join(words[:i])
                l2 = ' '.join(words[i:])

                p_len1 = max(0, len(l1) - max_len) * 45
                p_len2 = max(0, len(l2) - max_len) * 45
                p_diff = abs(len(l1) - len(l2)) * 1.5

                if len(words[:i]) == 1:
                    p_len1 += 120
                if len(words[i:]) == 1:
                    p_len2 += 120

                if words[i-1].lower() in CONNECTORS_BEFORE:
                    p_len1 += 35

                total_p = p_len1 + p_len2 + p_diff
                if total_p < best_penalty:
                    best_penalty = total_p
                    best_split = i

            line1 = ' '.join(words[:best_split])
            line2 = ' '.join(words[best_split:])
            line1 = line1[0].upper() + line1[1:] if len(line1) > 1 else line1.upper()
            return f'{line1}\n{line2}'

        # 2. Selección de tarjetas en Formato Escalera
        # Regla central: El Hook (índice 0) SIEMPRE es Escalera.
        # Momentos clave posteriores muy espaciados (>= 20s, máximo 2-3 en total).
        pacing_cfg = getattr(self, 'pacing', {})
        min_sec_between = float(pacing_cfg.get('min_seconds_between_highlights', min_pacing_sec or 20.0))
        max_hl = int(pacing_cfg.get('max_highlights_per_video', 3))

        escalera_indices = {0}
        last_hl_time_us = raw_items[0]['start']

        ai_phrases = []
        effective_key = openrouter_key or (getattr(highlighter, 'api_key', None) if getattr(highlighter, 'provider', None) == 'openrouter' else None) or os.environ.get('OPENROUTER_API_KEY')
        if not effective_key:
            cfg_p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.cc_subs_pro_config.json')
            if os.path.isfile(cfg_p):
                try:
                    with open(cfg_p, 'r', encoding='utf-8') as f:
                        cfg_d = json.load(f)
                        effective_key = cfg_d.get('openrouter_key') or cfg_d.get('api_key')
                except Exception:
                    pass

        if effective_key:
            try:
                m = model or getattr(highlighter, 'model', None) or DEFAULT_MODEL
                if log_fn:
                    log_fn(f"[*] Conectando con OpenRouter ({m}) para identificar momentos clave...")
                client = OpenRouterClient(api_key=effective_key, model=m)
                ai_res = client.process_subtitles(raw_items)
                if ai_res:
                    for h in ai_res.get('highlights', []):
                        p = clean_subtitle_text(h.get('phrase', ''))
                        if p:
                            ai_phrases.append(p.lower())
            except Exception as e:
                logger.warning(f"OpenRouter highlight check skipped: {e}")

        raw_items, precomputed_step_plan, ai_phrases = self._run_step_number_preparation(
            raw_items,
            openrouter_key=openrouter_key,
            highlighter=highlighter,
            model=model,
            ai_phrases=ai_phrases,
        )

        for it in raw_items[1:]:
            if len(escalera_indices) >= max_hl:
                break
            time_gap = (it['start'] - last_hl_time_us) / 1e6
            if time_gap < min_sec_between:
                continue

            it_lower = it['text'].lower()
            is_key_moment = False

            for p in ai_phrases:
                if p in it_lower or it_lower in p:
                    is_key_moment = True
                    break

            if not is_key_moment:
                if any(w in it_lower for w in ['somos dentok', 'dentok', 'ranking', 'importante', 'atención']):
                    is_key_moment = True

            if is_key_moment:
                escalera_indices.add(it['index'])
                last_hl_time_us = it['start']

        # 3. Configuraciones de estilo
        general_cfg = getattr(self, 'general_cfg', {}) or getattr(self, 'default_style', {})
        escalera_cfg = getattr(self, 'escalera_cfg', {}) or getattr(self, 'highlight_style', {})

        gen_font_path = resolve_font_path(general_cfg.get('font_path', 'Helvetica Regular.otf'))
        gen_font_title = general_cfg.get('font_title', 'Helvetica')
        gen_font_size = float(general_cfg.get('font_size', 6.2))
        gen_y = float(general_cfg.get('y', -0.167))
        gen_scale = general_cfg.get('scale', {"x": 1.316435, "y": 1.316435})
        gen_shadow = general_cfg.get('shadow', {
            "alpha": 0.5, "angle": -45.0, "diffuse": 0.025, "distance": 3.0,
            "content": {"render_type": "solid", "solid": {"color": [0, 0, 0]}},
            "thickness_projection_angle": -45.0, "thickness_projection_distance": 0.0,
            "thickness_projection_enable": False
        })

        esc_font_path = resolve_font_path(escalera_cfg.get('font_path', 'PlayfairDisplay-Italic.ttf'))
        esc_font_title = escalera_cfg.get('font_title', 'Playfair Display')
        esc_base_size = float(escalera_cfg.get('font_size', 14.08))
        esc_punch_size = float(escalera_cfg.get('font_size_punchline', 18.08))
        esc_scale = escalera_cfg.get('scale', {"x": 1.316435, "y": 1.316435})
        esc_shadow = escalera_cfg.get('shadow', {
            "alpha": 0.4963, "angle": -45.0, "diffuse": 0.025, "distance": 3.0,
            "content": {"render_type": "solid", "solid": {"color": [0, 0, 0]}},
            "thickness_projection_angle": -45.0, "thickness_projection_distance": 0.0,
            "thickness_projection_enable": False
        })

        staircase_cfg = escalera_cfg.get('staircase', {})
        start_x = float(staircase_cfg.get('start_x', -0.16))
        step_x = float(staircase_cfg.get('step_x', 0.12))
        start_y = float(staircase_cfg.get('start_y', -0.14))
        step_y = float(staircase_cfg.get('step_y', -0.095))

        new_texts = []
        general_segments = []
        escalera_segments_by_step: Dict[int, List[Dict[str, Any]]] = {0: [], 1: [], 2: [], 3: []}
        highlight_count = 0

        # 4. Generación de segmentos
        for it in raw_items:
            seg_start_us = it['start']
            seg_dur_us = it['duration']
            seg_end_us = it['end']

            if it['index'] in escalera_indices:
                highlight_count += 1
                chunks = self._chunk_dentok_escalera(it['text'])
                K = len(chunks)

                coords = []
                for k in range(K):
                    y_k = start_y + k * step_y
                    if K == 2:
                        x_k = -0.12 if k == 0 else 0.08
                    elif K == 3:
                        x_k = start_x if k == 0 else (-0.02 if k == 1 else 0.12)
                    else:
                        x_k = [-0.1636, -0.0273, -0.0795, -0.0526][min(k, 3)]
                    coords.append((x_k, y_k))

                w_info = it.get('words') or {}
                raw_toks = w_info.get('text', [])
                raw_starts = w_info.get('start_time', [])

                tok_words = []
                for idx_tok, tok in enumerate(raw_toks):
                    if tok.strip() and idx_tok < len(raw_starts):
                        tok_words.append((tok.strip().lower(), raw_starts[idx_tok]))

                for k, chunk_text in enumerate(chunks):
                    is_punchline = (k == K - 1)
                    f_size = esc_punch_size if is_punchline else esc_base_size
                    pos_x, pos_y = coords[k]

                    if k == 0:
                        step_st_us = seg_start_us
                    else:
                        first_chunk_w = chunk_text.split()[0].lower().strip('.,!?')
                        matched_ms = None
                        for tw, t_ms in tok_words:
                            if tw == first_chunk_w or first_chunk_w in tw:
                                matched_ms = t_ms
                                break
                        if matched_ms is not None and matched_ms > 0:
                            step_st_us = seg_start_us + int(matched_ms * 1000)
                        else:
                            step_st_us = seg_start_us + int((k / K) * seg_dur_us * 0.75)

                    step_st_us = max(seg_start_us, min(seg_end_us - 350000, step_st_us))
                    step_dur_us = seg_end_us - step_st_us

                    formatted_step_text = chunk_text + ' '
                    mat_id = str(uuid.uuid4()).upper()

                    content_obj = {
                        "text": formatted_step_text,
                        "styles": [{
                            "fill": {"content": {"render_type": "solid", "solid": {"color": [1.0, 1.0, 1.0]}}},
                            "font": {"path": esc_font_path, "id": ""},
                            "size": f_size,
                            "shadows": [copy.deepcopy(esc_shadow)],
                            "range": [0, len(formatted_step_text)]
                        }]
                    }
                    new_texts.append({
                        "id": mat_id,
                        "type": "subtitle",
                        "recognize_task_id": "manual_styled",
                        "recognize_text": formatted_step_text,
                        "name": "",
                        "content": json.dumps(content_obj, ensure_ascii=False, separators=(',', ':')),
                        "base_content": json.dumps(content_obj, ensure_ascii=False, separators=(',', ':')),
                        "font_path": esc_font_path,
                        "font_title": esc_font_title,
                        "font_id": "",
                        "font_resource_id": "",
                        "font_source_platform": 0,
                        "fonts": [],
                        "letter_spacing": 0.0,
                        "font_size": f_size,
                        "text_color": "#FFFFFF",
                        "is_rich_text": False,
                        "has_shadow": False,
                        "words": {"start_time": [0], "end_time": [int(step_dur_us // 1000)], "text": [formatted_step_text]}
                    })

                    step_seg = {
                        "id": str(uuid.uuid4()).upper(),
                        "material_id": mat_id,
                        "source_timerange": None,
                        "target_timerange": {
                            "start": step_st_us,
                            "duration": step_dur_us
                        },
                        "render_timerange": {"start": 0, "duration": 0},
                        "clip": {
                            "scale": copy.deepcopy(esc_scale),
                            "transform": {"x": pos_x, "y": pos_y},
                            "rotation": 0.0,
                            "flip": {"vertical": False, "horizontal": False},
                            "alpha": 1.0
                        },
                        "uniform_scale": {"on": True, "value": 1.0},
                        "visible": True,
                        "speed": 1.0,
                        "volume": 1.0,
                        "extra_material_refs": [],
                        "render_index": 14000,
                        "enable_color_curves": True,
                        "enable_hsl_curves": True,
                        "enable_color_wheels": True,
                        "enable_video_mask": True
                    }
                    escalera_step_idx = min(k, 3)
                    escalera_segments_by_step[escalera_step_idx].append(step_seg)
            else:
                gen_text = balance_line(it['text'], max_len=eff_max_chars)
                mat_id = str(uuid.uuid4()).upper()

                content_obj = {
                    "text": gen_text,
                    "styles": [{
                        "fill": {"content": {"render_type": "solid", "solid": {"color": [1.0, 1.0, 1.0]}}},
                        "font": {"path": gen_font_path, "id": ""},
                        "size": gen_font_size,
                        "shadows": [copy.deepcopy(gen_shadow)],
                        "range": [0, len(gen_text)]
                    }]
                }
                new_texts.append({
                    "id": mat_id,
                    "type": "subtitle",
                    "recognize_task_id": "manual_styled",
                    "recognize_text": gen_text,
                    "name": "",
                    "content": json.dumps(content_obj, ensure_ascii=False, separators=(',', ':')),
                    "base_content": json.dumps(content_obj, ensure_ascii=False, separators=(',', ':')),
                    "font_path": gen_font_path,
                    "font_title": gen_font_title,
                    "font_id": "",
                    "font_resource_id": "",
                    "font_source_platform": 0,
                    "fonts": [],
                    "letter_spacing": 0.0,
                    "font_size": gen_font_size,
                    "text_color": "#FFFFFF",
                    "is_rich_text": False,
                    "has_shadow": False,
                    "words": {"start_time": [0], "end_time": [int(seg_dur_us // 1000)], "text": [gen_text]}
                })

                gen_seg = {
                    "id": str(uuid.uuid4()).upper(),
                    "material_id": mat_id,
                    "source_timerange": None,
                    "target_timerange": {
                        "start": seg_start_us,
                        "duration": seg_dur_us
                    },
                    "render_timerange": {"start": 0, "duration": 0},
                    "clip": {
                        "scale": copy.deepcopy(gen_scale),
                        "transform": {"x": 0.0, "y": gen_y},
                        "rotation": 0.0,
                        "flip": {"vertical": False, "horizontal": False},
                        "alpha": 1.0
                    },
                    "uniform_scale": {"on": True, "value": 1.0},
                    "visible": True,
                    "speed": 1.0,
                    "volume": 1.0,
                    "extra_material_refs": [],
                    "render_index": 14000,
                    "enable_color_curves": True,
                    "enable_hsl_curves": True,
                    "enable_color_wheels": True,
                    "enable_video_mask": True
                }
                general_segments.append(gen_seg)

        # 5. Organización de Pistas en CapCut
        # Pista General (flag=1) y 4 Pistas de Escalera (flag=0), preservando overlays del usuario
        tracks = project.data.setdefault('tracks', [])
        existing_text_tracks = self._get_subtitle_text_tracks(project.data)

        while len(existing_text_tracks) < 5:
            new_trk = {
                "id": str(uuid.uuid4()).upper(),
                "type": "text",
                "flag": 0,
                "attribute": 0,
                "name": f"Text_{len(existing_text_tracks)}",
                "is_default_name": True,
                "segments": []
            }
            tracks.append(new_trk)
            existing_text_tracks.append(new_trk)

        gen_track = existing_text_tracks[0]
        gen_track['flag'] = 1
        gen_track['name'] = "General"
        gen_track['segments'] = general_segments

        for step_idx in range(4):
            e_track = existing_text_tracks[1 + step_idx]
            e_track['flag'] = 0
            e_track['name'] = f"Escalera_{step_idx}"
            e_track['segments'] = escalera_segments_by_step[step_idx]

        for extra_trk in existing_text_tracks[5:]:
            extra_trk['segments'] = []

        preserved_texts = [t for t in texts_list if isinstance(t, dict) and t.get('id') in preserved_text_ids]
        preserved_tmpls = [tm for tm in materials.get('text_templates', []) if isinstance(tm, dict) and tm.get('id') in preserved_tmpl_ids]
        materials['texts'] = preserved_texts + new_texts
        materials['text_templates'] = preserved_tmpls

        self._detect_and_apply_step_badges(
            project,
            raw_items,
            openrouter_key=openrouter_key,
            highlighter=highlighter,
            model=model,
            log_fn=log_fn,
            precomputed_step_plan=precomputed_step_plan,
        )
        self._extend_last_subtitle_to_video_end(project.data)
        project._parse_subtitles()
        if log_fn:
            log_fn(f"[+] Preset Dentok aplicado: {len(general_segments)} subtítulos generales, {highlight_count} tarjeta(s) en escalera.")
        return len(raw_items), highlight_count

    def _get_doctor_default_anim_cfg(self, hl_style: Dict[str, Any]) -> Dict[str, Any]:
        """
        Obtiene la animación de entrada propia del preset del doctor (si existe y no es 'loop').
        Si el preset no trae animación propia (ej. Gala, Carrillo, Juan), usa Aparición progresiva.
        """
        candidates = [
            (hl_style or {}).get('animation'),
            (self.highlight_style or {}).get('animation'),
            ((self.preset_data or {}).get('bottom') or {}).get('animation'),
            ((self.preset_data or {}).get('escalera') or {}).get('animation'),
        ]
        for cand in candidates:
            if (
                isinstance(cand, dict)
                and cand.get('enabled', True)
                and cand.get('resource_id')
                and cand.get('type', 'in') != 'loop'
            ):
                cfg = copy.deepcopy(cand)
                res_id = str(cfg['resource_id'])
                cfg['enabled'] = True
                cfg['resource_id'] = res_id
                cfg['third_resource_id'] = str(cfg.get('third_resource_id', res_id))
                cfg['category_id'] = cfg.get('category_id', 'ruchang')
                cfg['category_name'] = cfg.get('category_name', 'Entrada')
                cfg['type'] = cfg.get('type', 'in')
                cfg['duration'] = int(cfg.get('duration', 333333))
                cfg['path'] = cfg.get('path', '')
                return cfg
        return copy.deepcopy(DYNAMIC_ANIM_SOUND_PAIRS['aparicion_progresiva']['anim'])

    def _resolve_dynamic_preset_styles(self) -> Dict[str, Any]:
        """
        Resuelve estilos Base y Highlight agnósticos al layout del preset activo
        (dual, inline, template o dentok), conservando fuentes, colores, sombras y geometría base.
        """
        base_src = self.default_style or self.general_cfg or {}
        base_style = copy.deepcopy(base_src) if isinstance(base_src, dict) else {}

        if self.highlight_style and (self.highlight_style.get('font_path') or self.highlight_style.get('color')):
            hl_src = self.highlight_style
        elif self.highlight_cfg and (self.highlight_cfg.get('font_path') or self.highlight_cfg.get('color')):
            hl_src = self.highlight_cfg
        elif self.escalera_cfg and (self.escalera_cfg.get('font_path') or self.escalera_cfg.get('color')):
            hl_src = self.escalera_cfg
        else:
            hl_src = base_style

        hl_style = copy.deepcopy(hl_src) if isinstance(hl_src, dict) else copy.deepcopy(base_style)

        # Complete missing visual defaults so text material creation works for every preset
        if not base_style.get('font_path') and not (base_style.get('font') or {}).get('path'):
            base_style['font_name'] = base_style.get('font_name', 'Montserrat Medium')
            base_style['font_path'] = 'Montserrat-Medium.ttf'
        if not base_style.get('color'):
            base_style['color'] = '#FFFFFF'
            base_style['rgb_color'] = [1.0, 1.0, 1.0]
        base_size = float(base_style.get('font_size', 10.0))
        base_style['font_size'] = base_size

        if not hl_style.get('font_path') and not (hl_style.get('font') or {}).get('path'):
            hl_style['font_name'] = base_style.get('font_name', 'PT Serif')
            hl_style['font_path'] = base_style.get('font_path', 'PT Serif Regular.ttf')
        if not hl_style.get('color'):
            hl_style['color'] = '#F5D90E'
            hl_style['rgb_color'] = [0.9607843160629272, 0.8509804010391235, 0.054901961237192154]
        if 'font_size' not in hl_style:
            hl_style['font_size'] = round(max(base_size + 2.5, base_size * 1.35), 2)
        if not hl_style.get('shadow') and base_style.get('shadow'):
            hl_style['shadow'] = copy.deepcopy(base_style['shadow'])
        if self.preset_data and self.preset_data.get('uppercase', False):
            base_style['uppercase'] = True
            hl_style['uppercase'] = True

        y_top = float(base_style.get('y', self.y_top if self.y_top is not None else Y_TOP_DEFAULT))
        raw_y_bot = float(hl_style.get('y', self.y_bottom if self.y_bottom is not None else Y_BOTTOM_DEFAULT))
        raw_dy = abs(y_top - raw_y_bot)
        dy = max(0.064, min(0.095, raw_dy)) if raw_dy >= 0.03 else 0.068
        y_bot = y_top - dy

        base_scale = copy.deepcopy(self.top_scale or SCALE_DEFAULT)
        hl_scale = copy.deepcopy(self.bot_scale or base_scale)
        doctor_anim_cfg = self._get_doctor_default_anim_cfg(hl_style)

        return {
            'base_style': base_style,
            'hl_style': hl_style,
            'y_top': y_top,
            'y_bot': y_bot,
            'dy': dy,
            'x_base': float(base_style.get('x', getattr(self, 'x_top', 0.0) or 0.0)),
            'base_scale': base_scale,
            'hl_scale': hl_scale,
            'base_size': base_size,
            'doctor_anim_cfg': doctor_anim_cfg,
        }

    @staticmethod
    def _is_very_short_highlight_text(text: str) -> bool:
        """True para palabras destacadas muy cortas de 1 sola palabra (<= 5 letras, ej. 'beige', 'paz', 'luz')."""
        bare = _strip_edge_punct(str(text or '').strip())
        return bool(bare and ' ' not in bare and len(bare) <= 5)

    @staticmethod
    def _compute_organized_hl_scale_mult(
        text: str,
        hl_style: Dict[str, Any],
        is_top_row: bool = False,
    ) -> float:
        """
        Ajusta automáticamente el tamaño de la destacada según su longitud (estilo Costa calida 3):
        cortas más grandes para punch visual y largas compactadas para mantener márgenes limpios.
        """
        bare = _strip_edge_punct(str(text or '').strip())
        clean_len = len(bare)
        dyn_cfg = hl_style.get('dynamic_font_size') or {}
        has_dyn_font = bool(dyn_cfg.get('enabled')) or (
            'font_size_short' in hl_style
            and 'font_size_long' in hl_style
            and float(hl_style.get('font_size_short', 0)) > float(hl_style.get('font_size_long', 0))
        )
        if has_dyn_font:
            if clean_len >= 16:
                return 0.84
            if clean_len >= 13:
                return 0.90
            return 1.00

        if is_top_row:
            if clean_len <= 5:
                return 1.08
            if clean_len <= 9:
                return 1.00
            if clean_len <= 13:
                return 0.88
            return 0.82

        if clean_len <= 3:
            return 1.38
        if clean_len <= 5:
            return 1.24
        if clean_len <= 8:
            return 1.12
        if clean_len <= 11:
            return 1.00
        if clean_len <= 14:
            return 0.85
        return 0.82

    @staticmethod
    def _compute_closing_base_scale_mult(text: str) -> float:
        """Amplía sutilmente la línea base de cierre en bloques dinámicos según su brevedad."""
        clean_len = len(_strip_edge_punct(str(text or '').strip()))
        if clean_len <= 8:
            return 1.25
        if clean_len <= 12:
            return 1.16
        if clean_len <= 16:
            return 1.08
        return 1.00

    @staticmethod
    def _organize_vertical_stack_positions(
        rows_meta: List[Dict[str, Any]],
        y_start: float,
        dy: float,
        base_size: float,
    ) -> List[float]:
        """
        Organiza las posiciones verticales Y de un bloque de 2..4 filas proporcionalmente
        a los tamaños reales de cada capa para evitar choques o huecos excesivos.
        """
        if not rows_meta:
            return []
        heights: List[float] = []
        for rm in rows_meta:
            f_sz = float(rm.get('font_size') or base_size)
            sc = float(rm.get('scale_mult', 1.0))
            rel = (f_sz / max(base_size, 1.0)) * sc
            heights.append(max(0.88, min(2.0, rel)))

        ys: List[float] = [float(y_start)]
        for k in range(1, len(rows_meta)):
            h_prev = heights[k - 1]
            h_curr = heights[k]
            prev_is_big_hl = bool(rows_meta[k - 1].get('is_hl') and h_prev >= 1.65)
            gap_mult = max(
                1.0,
                0.38 * h_prev + 0.44 * h_curr + (0.28 if prev_is_big_hl else 0.04),
            )
            step_y = max(max(dy, 0.062), dy * gap_mult)
            ys.append(ys[-1] - step_y)

        # If a tall 3-4 line cascade drops past safe lower margin (-0.320), lift the whole stack gently
        if len(ys) >= 2 and ys[-1] < -0.320:
            lift = min(0.085, -0.320 - ys[-1])
            ys = [y + lift for y in ys]

        return [round(max(-0.34, min(0.25, y)), 6) for y in ys]

    @staticmethod
    def _clamp_dynamic_scale_and_x(
        text_str: str,
        style_cfg: Dict[str, Any],
        base_scale: Dict[str, float],
        scale_mult: float,
        pos_x: float,
        eff_max_chars: int,
        is_all_uppercase: bool = False,
        force_font_size: Optional[float] = None,
    ) -> Tuple[Dict[str, float], float]:
        """Clamps dynamic scale multipliers and horizontal offsets to keep text strictly inside safe margins."""
        scale_out = copy.deepcopy(base_scale or SCALE_DEFAULT)
        target_mult = float(scale_mult)

        nom_size = float(style_cfg.get('font_size', 10.0) or 10.0)
        used_size = float(force_font_size) if force_font_size is not None else get_effective_font_size(style_cfg, text_str)
        size_ratio = (used_size / max(nom_size, 1.0)) if force_font_size is not None else 1.0

        font_path_or_name = (style_cfg.get('font') or {}).get('path') or style_cfg.get('font_path', '')
        upper_flag = bool(is_all_uppercase or style_cfg.get('uppercase', False))
        vis_ratio = measure_visual_width_ratio(
            text_str,
            font_path_or_name=font_path_or_name,
            max_chars=max(eff_max_chars, 16),
            is_uppercase=upper_flag,
        ) * target_mult * max(1.0, size_ratio * 0.92)

        if vis_ratio > SAFE_MARGIN_VISUAL_MAX_RATIO:
            adj = max(0.68, SAFE_MARGIN_VISUAL_MAX_RATIO / vis_ratio)
            target_mult *= adj

        if abs(pos_x) > 0.001:
            half_width = min(0.75, 0.45 * vis_ratio)
            max_abs_x = max(0.0, 0.78 - half_width)
            if abs(pos_x) > max_abs_x:
                pos_x = max_abs_x if pos_x > 0 else -max_abs_x

        if isinstance(scale_out, dict) and 'x' in scale_out and 'y' in scale_out:
            scale_out['x'] = round(float(scale_out['x']) * target_mult, 6)
            scale_out['y'] = round(float(scale_out['y']) * target_mult, 6)
        return scale_out, round(float(pos_x), 6)

    @staticmethod
    def _slice_words_for_subtext(
        item: Dict[str, Any],
        sub_text: str,
        start_us: int,
        end_us: int,
    ) -> Optional[Dict[str, Any]]:
        """Extracts proportional word metadata slice matching sub_text inside item."""
        orig_toks = _extract_word_tokens(item) if isinstance(item, dict) and item.get('words') else []
        sub_words = sub_text.split()
        if not sub_words:
            return None
        dur_ms = max(1, int((end_us - start_us) // 1000))
        if not orig_toks:
            return {'start_time': [0], 'end_time': [dur_ms], 'text': [sub_text]}

        seg_bares = [_strip_edge_punct(w).lower() for w in sub_words]
        orig_bares = [_strip_edge_punct(t['word']).lower() for t in orig_toks]
        matched_toks = None
        for off in range(len(orig_bares) - len(seg_bares) + 1):
            if orig_bares[off:off + len(seg_bares)] == seg_bares:
                matched_toks = orig_toks[off:off + len(seg_bares)]
                break
        if not matched_toks:
            return {'start_time': [0], 'end_time': [dur_ms], 'text': [sub_text]}

        w_text: List[str] = []
        w_start: List[int] = []
        w_end: List[int] = []
        base_us = int(start_us)
        for idx_t, tok in enumerate(matched_toks):
            if idx_t > 0:
                w_text.append(' ')
                w_start.append(max(0, (matched_toks[idx_t - 1]['end_us'] - base_us) // 1000))
                w_end.append(max(0, (tok['start_us'] - base_us) // 1000))
            w_text.append(tok['word'])
            w_start.append(max(0, (tok['start_us'] - base_us) // 1000))
            w_end.append(max(0, (tok['end_us'] - base_us) // 1000))
        return {'text': w_text, 'start_time': w_start, 'end_time': w_end}

    def _ensure_opening_3s_highlight(
        self,
        raw_items: List[Dict[str, Any]],
        phrases_to_highlight: List[Any],
        forced_phrases: List[str],
        eff_max_hl_chars: int,
        is_all_uppercase: bool = False,
    ) -> None:
        """
        Garantiza que los primeros 3 segundos del video tengan al menos 1 palabra destacada
        (aunque no sea un término médico fuerte, por ej. 'normal'), para mantener retención en el hook.
        """
        if not raw_items:
            return
        early_items = [it for it in raw_items if int(it.get('start', 0)) < 3_000_000]
        if not early_items:
            return

        # Check if any forced or curated phrase already matches in the first 3 seconds
        for it in early_items:
            txt = (it.get('text') or '').strip()
            if not txt:
                continue
            if forced_phrases and self._match_forced_highlight(txt, forced_phrases, all_upper=is_all_uppercase):
                return
            low_txt = txt.lower()
            for entry in phrases_to_highlight:
                p = entry.get('phrase', '') if isinstance(entry, dict) else str(entry)
                p_clean = sanitize_highlight_phrase(p, max_chars=eff_max_hl_chars)
                if not p_clean:
                    continue
                if re.search(r'(?<!\w)' + re.escape(p_clean.lower()) + r'(?!\w)', low_txt):
                    return

        # No early highlight found: promote best content word inside [0.35s, 3.0s] (fallback to [0.0s, 3.0s])
        best_cand = None
        best_score = -1
        for it in early_items:
            st = int(it.get('start', 0))
            txt = (it.get('text') or '').strip()
            for w in re.findall(r'\b[\wáéíóúÁÉÍÓÚñÑüÜ]+\b', txt):
                bare = _strip_edge_punct(w)
                if len(bare) > eff_max_hl_chars or is_weak_highlight_word(bare):
                    continue
                if len(bare) < 4 and not any(c.isdigit() for c in bare):
                    continue
                score = min(len(bare), 10) * 3
                if 400_000 <= st <= 2_600_000:
                    score += 20
                if self._is_negative_term(bare):
                    score += 30
                if score > best_score:
                    best_score = score
                    best_cand = bare.upper() if is_all_uppercase else bare

        if best_cand:
            phrases_to_highlight.insert(0, {'phrase': best_cand, 'tone': 'negative' if self._is_negative_term(best_cand) else 'normal', 'is_solo': False})

    def _match_dynamic_highlight_in_item(
        self,
        curr_text: str,
        phrases_to_highlight: List[Any],
        forced_phrases: List[str],
        eff_max_hl_chars: int,
        is_all_uppercase: bool = False,
    ) -> Tuple[Optional[str], str, bool]:
        """Matches forced brand phrase or AI/heuristic highlight inside curr_text."""
        if forced_phrases:
            f_match = self._match_forced_highlight(curr_text, forced_phrases, all_upper=is_all_uppercase)
            if f_match:
                return f_match, 'normal', True

        low_curr = curr_text.lower()
        for entry in phrases_to_highlight:
            if isinstance(entry, dict):
                p = entry.get('phrase', '')
                tone = entry.get('tone', 'normal')
            else:
                p = str(entry)
                tone = 'normal'
            p_clean = sanitize_highlight_phrase(p, max_chars=eff_max_hl_chars)
            if not p_clean or p_clean.lower() in SPANISH_STOPWORDS:
                continue
            low_p = p_clean.lower()
            if low_p in low_curr and len(p_clean) <= eff_max_hl_chars:
                is_whole = bool(re.search(r'(?<!\w)' + re.escape(low_p) + r'(?!\w)', low_curr))
                is_stem = False
                if not is_whole and len(low_p) >= 4:
                    idx_m = low_curr.find(low_p)
                    s_i, e_i = idx_m, idx_m + len(low_p)
                    while s_i > 0 and not curr_text[s_i - 1].isspace():
                        s_i -= 1
                    while e_i < len(curr_text) and not curr_text[e_i].isspace():
                        e_i += 1
                    tok_bare = re.sub(r'^[¿¡"\'\(\[\{.,;:?!]+|[¿¡"\'\)\]\},.;:?!]+$', '', curr_text[s_i:e_i].lower())
                    if tok_bare.startswith(low_p) and len(tok_bare) <= len(low_p) + 2:
                        is_stem = True
                if is_whole or is_stem:
                    hl_words = p_clean.split()
                    if hl_words and not all(is_weak_highlight_word(w) for w in hl_words):
                        return p_clean, tone, False
            elif (
                len(curr_text.strip()) >= 3
                and len(curr_text.strip()) <= eff_max_hl_chars
                and re.search(r'(?<!\w)' + re.escape(curr_text.strip().lower()) + r'(?!\w)', low_p)
            ):
                cand = sanitize_highlight_phrase(curr_text.strip(), max_chars=eff_max_hl_chars)
                if cand and not all(is_weak_highlight_word(w) for w in cand.split()):
                    return cand, tone, False
        return None, 'normal', False

    def _prepare_dynamic_chunks(
        self,
        raw_items: List[Dict[str, Any]],
        base_style: Dict[str, Any],
        eff_max_chars: int,
        eff_max_words: int,
        eff_max_hl_chars: int,
        phrases_to_highlight: List[Any],
        forced_phrases: List[str],
        is_all_uppercase: bool = False,
        keep_punctuation_override: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        """
        Splits overly wide items, extracts intra-segment [prefix] + [highlight] + [suffix]
        acoustically so multi-layer blocks have crisp 1-3 word steps, and ensures highlight coverage.
        """
        keep_punc = bool(keep_punctuation_override) if keep_punctuation_override is not None else getattr(self, 'keep_punctuation', False)
        font_cfg = base_style.get('font_path', '')
        compact_items: List[Dict[str, Any]] = []
        for it in raw_items:
            pieces = split_wide_segment_for_safe_margins(
                it,
                max_chars=eff_max_chars,
                max_words=eff_max_words,
                font_path=font_cfg,
                is_uppercase=is_all_uppercase,
                keep_punctuation=keep_punc,
            )
            for p in pieces:
                p_txt = clean_subtitle_text(p.get('text', ''), preserve_case=is_all_uppercase, keep_punctuation=keep_punc)
                if not p_txt or int(p.get('end', 0)) <= int(p.get('start', 0)):
                    continue
                compact_items.append({
                    'text': p_txt,
                    'start': int(p['start']),
                    'end': int(p['end']),
                    'duration': int(p['end']) - int(p['start']),
                    'words': p.get('words'),
                })

        chunks: List[Dict[str, Any]] = []
        for curr in compact_items:
            curr_text = curr['text']
            curr_start = curr['start']
            curr_end = curr['end']
            curr_dur = curr['duration']

            matched_hl, matched_tone, is_forced = self._match_dynamic_highlight_in_item(
                curr_text,
                phrases_to_highlight=phrases_to_highlight,
                forced_phrases=forced_phrases,
                eff_max_hl_chars=eff_max_hl_chars,
                is_all_uppercase=is_all_uppercase,
            )
            if not matched_hl:
                chunks.append({
                    'text': curr_text,
                    'start': curr_start,
                    'end': curr_end,
                    'duration': curr_dur,
                    'words': curr.get('words'),
                    'is_hl': False,
                    'tone': 'normal',
                    'is_forced': False,
                })
                continue

            low_curr = curr_text.lower()
            hl_idx = low_curr.find(matched_hl.lower())
            if hl_idx != -1:
                hl_s_i = hl_idx
                hl_e_i = hl_idx + len(matched_hl)
                while hl_s_i > 0 and not curr_text[hl_s_i - 1].isspace():
                    hl_s_i -= 1
                while hl_e_i < len(curr_text) and not curr_text[hl_e_i].isspace():
                    hl_e_i += 1
                matched_hl = curr_text[hl_s_i:hl_e_i]
                prefix_raw = curr_text[:hl_s_i]
                suffix_raw = curr_text[hl_e_i:]
            else:
                prefix_raw = ""
                suffix_raw = ""

            if prefix_raw.strip() and not re.search(r'[\wáéíóúÁÉÍÓÚñÑüÜ]', prefix_raw):
                matched_hl = f"{prefix_raw.strip()}{matched_hl}"
                prefix_raw = ""
            if suffix_raw.strip() and not re.search(r'[\wáéíóúÁÉÍÓÚñÑüÜ]', suffix_raw):
                matched_hl = f"{matched_hl}{suffix_raw.strip()}"
                suffix_raw = ""

            prefix = clean_subtitle_text(prefix_raw, preserve_case=is_all_uppercase, keep_punctuation=keep_punc)
            suffix = clean_subtitle_text(suffix_raw, preserve_case=is_all_uppercase, keep_punctuation=keep_punc)
            hl_txt = clean_subtitle_text(matched_hl, preserve_case=is_all_uppercase, keep_punctuation=keep_punc)
            if forced_phrases:
                hl_txt = self._normalize_forced_brand_text(hl_txt, forced_phrases, all_upper=is_all_uppercase)

            hl_start, hl_end = find_phrase_timing(curr_start, curr_dur, curr.get('words'), curr_text, matched_hl)

            # Attach tiny dangling single-token suffix if < 350ms or bare orphan word so no stray fragment flashes
            if suffix:
                suf_bare = _strip_edge_punct(suffix).lower()
                if len(suffix.split()) == 1 and (suf_bare in STRICT_ORPHAN_WORDS or (curr_end - hl_end) < 280000):
                    if not prefix:
                        hl_txt = f"{hl_txt} {suffix}".strip()
                        suffix = ""
                        hl_end = curr_end

            if prefix and hl_start > curr_start + 120000 and curr_end > hl_start + 140000:
                p_end = min(hl_start, curr_end - 140000)
                chunks.append({
                    'text': prefix,
                    'start': curr_start,
                    'end': p_end,
                    'duration': p_end - curr_start,
                    'words': self._slice_words_for_subtext(curr, prefix, curr_start, p_end),
                    'is_hl': False,
                    'tone': 'normal',
                    'is_forced': False,
                })
                mid_end = min(hl_end, curr_end) if (suffix and curr_end - hl_end >= 220000) else curr_end
                mid_end = max(p_end + 140000, mid_end)
                chunks.append({
                    'text': hl_txt,
                    'start': p_end,
                    'end': mid_end,
                    'duration': mid_end - p_end,
                    'words': self._slice_words_for_subtext(curr, hl_txt, p_end, mid_end),
                    'is_hl': True,
                    'tone': matched_tone,
                    'is_forced': is_forced,
                })
                if suffix and mid_end < curr_end - 180000:
                    chunks.append({
                        'text': suffix,
                        'start': mid_end,
                        'end': curr_end,
                        'duration': curr_end - mid_end,
                        'words': self._slice_words_for_subtext(curr, suffix, mid_end, curr_end),
                        'is_hl': False,
                        'tone': 'normal',
                        'is_forced': False,
                    })
            elif suffix and hl_end < curr_end - 220000 and hl_end > curr_start + 140000:
                chunks.append({
                    'text': hl_txt,
                    'start': curr_start,
                    'end': hl_end,
                    'duration': hl_end - curr_start,
                    'words': self._slice_words_for_subtext(curr, hl_txt, curr_start, hl_end),
                    'is_hl': True,
                    'tone': matched_tone,
                    'is_forced': is_forced,
                })
                chunks.append({
                    'text': suffix,
                    'start': hl_end,
                    'end': curr_end,
                    'duration': curr_end - hl_end,
                    'words': self._slice_words_for_subtext(curr, suffix, hl_end, curr_end),
                    'is_hl': False,
                    'tone': 'normal',
                    'is_forced': False,
                })
            else:
                chunks.append({
                    'text': curr_text,
                    'start': curr_start,
                    'end': curr_end,
                    'duration': curr_dur,
                    'words': curr.get('words'),
                    'is_hl': True,
                    'tone': matched_tone,
                    'is_forced': is_forced,
                })

        # Ensure rhythmic density: never leave > 4.2s dry spell of >= 4 chunks with zero highlight candidates
        last_hl_end = 0
        for idx, ch in enumerate(chunks):
            if ch['is_hl']:
                last_hl_end = ch['end']
                continue
            if idx >= 1 and (ch['start'] - last_hl_end) >= 4_200_000:
                words_in_ch = ch['text'].split()
                strong = [
                    w for w in words_in_ch
                    if not is_weak_highlight_word(w)
                    and len(_strip_edge_punct(w)) >= 4
                ]
                if strong and len(words_in_ch) <= 2:
                    ch['is_hl'] = True
                    last_hl_end = ch['end']

        return chunks

    @staticmethod
    def _dynamic_window_contiguous(
        chunks: List[Dict[str, Any]],
        start_idx: int,
        count: int,
        max_total_us: int,
        is_all_uppercase: bool = False,
    ) -> bool:
        """
        True solo si chunks[start_idx : start_idx + count] forman parte de la MISMA oración/cláusula
        continua, evitando combinar el final de una frase con el inicio de la siguiente.
        """
        if start_idx + count > len(chunks):
            return False
        total_dur = chunks[start_idx + count - 1]['end'] - chunks[start_idx]['start']
        if total_dur <= 0 or total_dur > max_total_us:
            return False

        UNFINISHED_BRIDGE_WORDS = {
            'de', 'del', 'en', 'a', 'al', 'con', 'por', 'para', 'sin', 'sobre', 'entre',
            'y', 'e', 'o', 'u', 'que', 'se', 'me', 'te', 'le', 'nos', 'es', 'son',
            'no', 'muy', 'más', 'tan', 'un', 'una', 'unos', 'unas', 'el', 'la', 'los', 'las',
            'su', 'sus', 'tu', 'tus', 'mi', 'mis', 'este', 'esta', 'estos', 'estas',
        }
        NEW_CLAUSE_STARTERS = {
            'empezamos', 'este', 'esta', 'estos', 'estas', 'ese', 'esa', 'esos', 'esas',
            'aquí', 'ahora', 'entonces', 'además', 'pero', 'también', 'ideal', 'tenemos',
            'convirtiendo', 'cabes', 'mira', 'cuando', 'si', 'porque', 'aunque',
        }

        for k in range(start_idx, start_idx + count - 1):
            cur = chunks[k]
            nxt = chunks[k + 1]
            cur_stripped = cur['text'].rstrip()
            nxt_stripped = nxt['text'].lstrip()

            # 1. Nunca cruzar signos de puntuación de cierre o pausa entre cláusulas/enumeraciones
            if cur_stripped.endswith(('.', '?', '!', ',', ';', ':')):
                return False

            # 2. Pausa respiratoria > 250ms suele marcar cambio de idea/oración
            if (nxt['start'] - cur['end']) > 250_000:
                return False

            cur_words = cur_stripped.split()
            nxt_words = nxt_stripped.split()
            cur_last_bare = _strip_edge_punct(cur_words[-1]).lower() if cur_words else ''
            nxt_first_bare = _strip_edge_punct(nxt_words[0]).lower() if nxt_words else ''

            # 3. Inicio en mayúscula de nueva oración (cuando el preset no es todo mayúsculas)
            if (
                not is_all_uppercase
                and nxt_stripped
                and nxt_stripped[0].isupper()
                and cur_last_bare not in UNFINISHED_BRIDGE_WORDS
            ):
                return False

            # 4. Evitar pegar el inicio de una nueva cláusula/oración tras una palabra cerrada
            if (
                cur_last_bare not in UNFINISHED_BRIDGE_WORDS
                and nxt_first_bare in NEW_CLAUSE_STARTERS
            ):
                return False

        return True

    def _build_dynamic_choreography(
        self,
        chunks: List[Dict[str, Any]],
        dyn_styles: Dict[str, Any],
        eff_max_chars: int,
        is_all_uppercase: bool = False,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Coreografía dinámica fiel a Costa calida 3:
        - La mayoría de las destacadas conservan el efecto propio del doctor (+ click mecánico premium).
        - Las destacadas muy cortas (<= 5 caracteres) usan Mini zoom (+ 清脆上升双击) y escala ampliada.
        - Los tamaños se ajustan según longitud y todas las filas se auto-organizan en Y sin choques.
        - De vez en cuando se arman patrones de escalera (3A/3B/3C, Dual Invertido y Escalera 4 capas)
          en oraciones destacadas continuas, intercalados con descansos neutros.
        """
        base_style = dyn_styles['base_style']
        hl_style = dyn_styles['hl_style']
        y_top = dyn_styles['y_top']
        dy = dyn_styles['dy']
        x_base = dyn_styles['x_base']
        base_scale = dyn_styles['base_scale']
        hl_scale = dyn_styles['hl_scale']
        base_size = dyn_styles['base_size']
        base_font_path = (base_style.get('font') or {}).get('path') or base_style.get('font_path', '')

        text_events: List[Dict[str, Any]] = []
        sound_events: List[Dict[str, Any]] = []

        def _primary_hl_anim(text_str: str) -> str:
            return 'mini_zoom' if self._is_very_short_highlight_text(text_str) else 'doctor_default'

        def _sound_pair_valid(anim_key: Optional[str]) -> bool:
            return bool(anim_key and (anim_key == 'doctor_default' or anim_key in DYNAMIC_ANIM_SOUND_PAIRS))

        def _emit_layer(
            chunk: Dict[str, Any],
            end_us: int,
            is_hl: bool,
            pos_x: float,
            pos_y: float,
            scale_mult: float = 1.0,
            anim_key: Optional[str] = None,
            force_font_size: Optional[float] = None,
            layer_order: int = 0,
        ):
            style_ref = copy.deepcopy(hl_style if is_hl else base_style)
            if is_hl:
                neg_col = style_ref.get('negative_color') or base_style.get('negative_color')
                neg_rgb = style_ref.get('negative_rgb_color') or base_style.get('negative_rgb_color')
                if neg_col and neg_rgb and (chunk.get('tone') == 'negative' or self._is_negative_term(chunk['text'])):
                    style_ref['color'] = neg_col
                    style_ref['rgb_color'] = neg_rgb

            ref_scale = hl_scale if is_hl else base_scale
            adj_scale, adj_x = self._clamp_dynamic_scale_and_x(
                chunk['text'],
                style_ref,
                ref_scale,
                scale_mult=scale_mult,
                pos_x=pos_x,
                eff_max_chars=eff_max_chars,
                is_all_uppercase=is_all_uppercase,
                force_font_size=force_font_size,
            )
            clamped_y = round(max(-0.34, min(0.25, float(pos_y))), 6)
            st_us = int(chunk['start'])
            et_us = max(st_us + 80_000, int(end_us))

            text_events.append({
                'text': chunk['text'],
                'start': st_us,
                'end': et_us,
                'style_cfg': style_ref,
                'is_highlight': is_hl,
                'force_font_size': force_font_size,
                'scale': adj_scale,
                'x': adj_x,
                'y': clamped_y,
                'anim_key': anim_key,
                'layer_order': layer_order,
                'is_forced': bool(chunk.get('is_forced')),
            })
            if _sound_pair_valid(anim_key):
                sound_events.append({
                    'start': st_us,
                    'anim_key': anim_key,
                })

        def _emit_organized_stack(specs: List[Dict[str, Any]], block_end_us: int, y_anchor: float = y_top):
            """Calcula escalas y posiciones verticales organizadas para un bloque apilado de N filas."""
            rows_meta: List[Dict[str, Any]] = []
            for sp in specs:
                st_cfg = hl_style if sp['is_hl'] else base_style
                f_sz = float(sp.get('force_font_size') or get_effective_font_size(st_cfg, sp['chunk']['text']))
                rows_meta.append({
                    'is_hl': sp['is_hl'],
                    'scale_mult': sp.get('scale_mult', 1.0),
                    'font_size': f_sz,
                })
            ys = self._organize_vertical_stack_positions(rows_meta, y_start=y_anchor, dy=dy, base_size=base_size)
            for idx_sp, sp in enumerate(specs):
                _emit_layer(
                    sp['chunk'],
                    block_end_us,
                    is_hl=sp['is_hl'],
                    pos_x=sp.get('pos_x', x_base),
                    pos_y=ys[idx_sp],
                    scale_mult=sp.get('scale_mult', 1.0),
                    anim_key=sp.get('anim_key'),
                    force_font_size=sp.get('force_font_size'),
                    layer_order=idx_sp,
                )

        n = len(chunks)
        i = 0
        # Abrir con 1 descanso neutro si no hay destacada forzada al inicio
        rest_remaining = 1 if (n >= 5 and not chunks[0].get('is_forced') and not chunks[0].get('is_hl')) else 0
        std_duals_since_special = 0
        last_special_end_us = -5_000_000
        last_staircase_end_us = -10_000_000
        last_inverted_end_us = -5_000_000
        triple_cycle = 0
        last_special_pattern = ''

        _INV_MODIFIER_STARTERS = {'de', 'del', 'en', 'con', 'sin', 'por', 'para', 'al'}
        _CLAUSE_CONJ_STARTERS = {'y', 'e', 'o', 'u', 'pero', 'sino', 'porque', 'cuando', 'aunque', 'mientras', 'entonces'}

        def _starts_with_clause_conj(txt: str) -> bool:
            ws = str(txt or '').strip().split()
            return bool(ws and _strip_edge_punct(ws[0]).lower() in _CLAUSE_CONJ_STARTERS)

        while i < n:
            curr = chunks[i]

            is_short_or_enum_hl = bool(
                curr.get('is_hl')
                and (
                    self._is_very_short_highlight_text(curr['text'])
                    or (i + 1 < n and chunks[i + 1].get('is_hl'))
                )
            )
            if rest_remaining > 0 and not curr.get('is_forced') and not is_short_or_enum_hl:
                _emit_layer(curr, curr['end'], is_hl=False, pos_x=x_base, pos_y=y_top, scale_mult=1.0, anim_key=None, layer_order=0)
                i += 1
                rest_remaining -= 1
                continue

            allow_special = (
                (std_duals_since_special >= 2 and (curr['start'] - last_special_end_us) >= 4_500_000)
                or (std_duals_since_special >= 1 and last_special_end_us < 0)
                or (curr['start'] - last_special_end_us) >= 8_500_000
            )

            # 1. Escalera Clímax de 4 capas (de vez en cuando en oraciones continuas destacadas)
            if (
                allow_special
                and last_special_pattern != 'staircase_4'
                and (curr['start'] - last_staircase_end_us) >= 9_000_000
                and self._dynamic_window_contiguous(chunks, i, 4, max_total_us=3_600_000, is_all_uppercase=is_all_uppercase)
                and not chunks[i]['is_hl']
                and not _starts_with_clause_conj(chunks[i + 1]['text'])
                and not _starts_with_clause_conj(chunks[i + 2]['text'])
                and len(chunks[i]['text']) <= 10
                and (chunks[i + 2]['is_hl'] or chunks[i + 3]['is_hl'])
            ):
                c0, c1, c2, c3 = chunks[i], chunks[i + 1], chunks[i + 2], chunks[i + 3]
                block_end = c3['end']
                c0_size = round(base_size * 1.45, 2)
                w0_ratio = measure_visual_width_ratio(c0['text'], base_font_path, max_chars=16, is_uppercase=is_all_uppercase) * 1.35
                w1_ratio = measure_visual_width_ratio(c1['text'], base_font_path, max_chars=16, is_uppercase=is_all_uppercase)
                x0_stair = round(max(-0.28, min(-0.12, -0.45 * abs(w1_ratio - w0_ratio * 0.45))), 4)
                y_stair_start = min(0.10, y_top + dy * 1.15)

                if c2['is_hl']:
                    hl_sc = self._compute_organized_hl_scale_mult(c2['text'], hl_style)
                    c3_sc = self._compute_closing_base_scale_mult(c3['text'])
                    specs = [
                        {'chunk': c0, 'is_hl': False, 'pos_x': x0_stair, 'scale_mult': 1.0, 'anim_key': None, 'force_font_size': c0_size},
                        {'chunk': c1, 'is_hl': False, 'pos_x': -0.03, 'scale_mult': 1.0, 'anim_key': 'desenfoque_ascendente'},
                        {'chunk': c2, 'is_hl': True, 'pos_x': 0.0, 'scale_mult': hl_sc, 'anim_key': _primary_hl_anim(c2['text'])},
                        {'chunk': c3, 'is_hl': False, 'pos_x': 0.0, 'scale_mult': c3_sc, 'anim_key': 'mini_zoom'},
                    ]
                else:
                    hl_sc = self._compute_organized_hl_scale_mult(c3['text'], hl_style)
                    specs = [
                        {'chunk': c0, 'is_hl': False, 'pos_x': x0_stair, 'scale_mult': 1.0, 'anim_key': None, 'force_font_size': c0_size},
                        {'chunk': c1, 'is_hl': False, 'pos_x': -0.03, 'scale_mult': 1.0, 'anim_key': 'desenfoque_ascendente'},
                        {'chunk': c2, 'is_hl': False, 'pos_x': 0.0, 'scale_mult': 1.08, 'anim_key': 'manifestar'},
                        {'chunk': c3, 'is_hl': True, 'pos_x': 0.0, 'scale_mult': hl_sc, 'anim_key': _primary_hl_anim(c3['text'])},
                    ]
                _emit_organized_stack(specs, block_end_us=block_end, y_anchor=y_stair_start)
                i += 4
                std_duals_since_special = 0
                last_special_end_us = block_end
                last_staircase_end_us = block_end
                last_special_pattern = 'staircase_4'
                rest_remaining = 2 if (n - i) >= 5 else 1
                continue

            # 2. Cascada Triple en escalera vertical (de vez en cuando en oraciones continuas)
            can_triple_mid = (
                self._dynamic_window_contiguous(chunks, i, 3, max_total_us=2_900_000, is_all_uppercase=is_all_uppercase)
                and not chunks[i]['is_hl']
                and not _starts_with_clause_conj(chunks[i + 1]['text'])
                and chunks[i + 1]['is_hl']
                and not chunks[i + 2]['is_hl']
            )
            can_triple_end = (
                self._dynamic_window_contiguous(chunks, i, 3, max_total_us=2_900_000, is_all_uppercase=is_all_uppercase)
                and not chunks[i]['is_hl']
                and not _starts_with_clause_conj(chunks[i + 1]['text'])
                and not chunks[i + 1]['is_hl']
                and chunks[i + 2]['is_hl']
            )
            if allow_special and (can_triple_mid or can_triple_end):
                c0, c1, c2 = chunks[i], chunks[i + 1], chunks[i + 2]
                block_end = c2['end']
                if can_triple_mid:
                    hl_sc = self._compute_organized_hl_scale_mult(c1['text'], hl_style)
                    c2_sc = self._compute_closing_base_scale_mult(c2['text'])
                    if triple_cycle % 2 == 0:
                        # 3A: Base -> Highlight (Desenfoque ascendente + 棍子挥舞4) -> Base ampliada (Mini zoom + 清脆上升双击)
                        specs = [
                            {'chunk': c0, 'is_hl': False, 'pos_x': x_base, 'scale_mult': 1.0, 'anim_key': None},
                            {'chunk': c1, 'is_hl': True, 'pos_x': 0.0, 'scale_mult': min(1.18, hl_sc), 'anim_key': 'desenfoque_ascendente'},
                            {'chunk': c2, 'is_hl': False, 'pos_x': 0.0, 'scale_mult': min(1.14, c2_sc), 'anim_key': 'mini_zoom'},
                        ]
                        last_special_pattern = 'triple_3a'
                    else:
                        # 3B: Base -> Highlight (Mini zoom si corta / efecto doctor) -> Base ampliada (Manifestar + Unbrella_01)
                        specs = [
                            {'chunk': c0, 'is_hl': False, 'pos_x': x_base, 'scale_mult': 1.0, 'anim_key': None},
                            {'chunk': c1, 'is_hl': True, 'pos_x': 0.0, 'scale_mult': hl_sc, 'anim_key': _primary_hl_anim(c1['text'])},
                            {'chunk': c2, 'is_hl': False, 'pos_x': 0.0, 'scale_mult': c2_sc, 'anim_key': 'manifestar'},
                        ]
                        last_special_pattern = 'triple_3b'
                    triple_cycle += 1
                else:
                    # 3C: Base -> Base (Manifestar + Unbrella_01) -> Highlight final (Mini zoom si corta / efecto doctor)
                    hl_sc = self._compute_organized_hl_scale_mult(c2['text'], hl_style)
                    specs = [
                        {'chunk': c0, 'is_hl': False, 'pos_x': x_base, 'scale_mult': 1.0, 'anim_key': None},
                        {'chunk': c1, 'is_hl': False, 'pos_x': 0.0, 'scale_mult': 1.0, 'anim_key': 'manifestar'},
                        {'chunk': c2, 'is_hl': True, 'pos_x': 0.0, 'scale_mult': hl_sc, 'anim_key': _primary_hl_anim(c2['text'])},
                    ]
                    last_special_pattern = 'triple_3c'
                _emit_organized_stack(specs, block_end_us=block_end, y_anchor=y_top)
                i += 3
                std_duals_since_special = 0
                last_special_end_us = block_end
                rest_remaining = 1
                continue

            # 3. Dual Invertido (Highlight arriba + complemento preposicional ampliado abajo, ej. "Lámparas" + "de diseño")
            if (
                curr['is_hl']
                and (curr['start'] - last_inverted_end_us) >= 2_500_000
                and self._dynamic_window_contiguous(chunks, i, 2, max_total_us=2_200_000, is_all_uppercase=is_all_uppercase)
                and not chunks[i + 1]['is_hl']
            ):
                c0, c1 = chunks[i], chunks[i + 1]
                c1_words = c1['text'].split()
                c1_first = _strip_edge_punct(c1_words[0]).lower() if c1_words else ''
                if len(c1_words) <= 2 and len(c1['text']) <= 16 and c1_first in _INV_MODIFIER_STARTERS:
                    block_end = c1['end']
                    hl_sc = self._compute_organized_hl_scale_mult(c0['text'], hl_style, is_top_row=True)
                    c1_sc = self._compute_closing_base_scale_mult(c1['text'])
                    specs = [
                        {'chunk': c0, 'is_hl': True, 'pos_x': 0.0, 'scale_mult': hl_sc, 'anim_key': _primary_hl_anim(c0['text'])},
                        {'chunk': c1, 'is_hl': False, 'pos_x': 0.0, 'scale_mult': c1_sc, 'anim_key': 'desenfoque_ascendente'},
                    ]
                    _emit_organized_stack(specs, block_end_us=block_end, y_anchor=y_top)
                    i += 2
                    std_duals_since_special += 1
                    last_inverted_end_us = block_end
                    rest_remaining = 1
                    continue

            # 4. Dual Clásico (mayoría de destacadas: Base arriba sin anim + Highlight con efecto del doctor o Mini zoom en cortas)
            if (
                not curr['is_hl']
                and self._dynamic_window_contiguous(chunks, i, 2, max_total_us=2_400_000, is_all_uppercase=is_all_uppercase)
                and chunks[i + 1]['is_hl']
            ):
                c0, c1 = chunks[i], chunks[i + 1]
                block_end = c1['end']
                hl_sc = self._compute_organized_hl_scale_mult(c1['text'], hl_style)
                specs = [
                    {'chunk': c0, 'is_hl': False, 'pos_x': x_base, 'scale_mult': 1.0, 'anim_key': None},
                    {'chunk': c1, 'is_hl': True, 'pos_x': 0.0, 'scale_mult': hl_sc, 'anim_key': _primary_hl_anim(c1['text'])},
                ]
                _emit_organized_stack(specs, block_end_us=block_end, y_anchor=y_top)
                i += 2
                std_duals_since_special += 1
                rest_remaining = 1
                continue

            # 5. Enumeración Rápida Solo (2 highlights cortos seguidos)
            if (
                curr['is_hl']
                and self._dynamic_window_contiguous(chunks, i, 2, max_total_us=2_000_000, is_all_uppercase=is_all_uppercase)
                and chunks[i + 1]['is_hl']
            ):
                c0, c1 = chunks[i], chunks[i + 1]
                sc0 = self._compute_organized_hl_scale_mult(c0['text'], hl_style)
                sc1 = self._compute_organized_hl_scale_mult(c1['text'], hl_style)
                _emit_layer(c0, c0['end'], is_hl=True, pos_x=0.0, pos_y=y_top - dy * 0.22, scale_mult=sc0, anim_key=_primary_hl_anim(c0['text']), layer_order=0)
                _emit_layer(c1, c1['end'], is_hl=True, pos_x=0.0, pos_y=y_top - dy * 0.22, scale_mult=sc1, anim_key=_primary_hl_anim(c1['text']), layer_order=0)
                i += 2
                std_duals_since_special += 1
                rest_remaining = 1
                continue

            # 6. Highlight aislado (corta con Mini zoom, normal con efecto del doctor)
            if curr['is_hl']:
                sc = self._compute_organized_hl_scale_mult(curr['text'], hl_style)
                _emit_layer(curr, curr['end'], is_hl=True, pos_x=0.0, pos_y=y_top - dy * 0.18, scale_mult=sc, anim_key=_primary_hl_anim(curr['text']), layer_order=0)
                i += 1
                std_duals_since_special += 1
                rest_remaining = 1
                continue

            # Descanso neutro (1 capa en y_top, base_style, sin animación ni sonido)
            _emit_layer(curr, curr['end'], is_hl=False, pos_x=x_base, pos_y=y_top, scale_mult=1.0, anim_key=None, layer_order=0)
            i += 1

        return text_events, sound_events

    def _apply_dynamic_sound_events(
        self,
        draft_data: Dict[str, Any],
        sound_events: List[Dict[str, Any]],
        sound_pairs_by_key: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> int:
        """
        Inyecta los SFX dinámicos emparejados 1-a-1 con cada animación (incluyendo 'doctor_default'
        con click mecánico premium 单击机械键盘10 recortado 200ms), empaquetando segmentos sin solapamiento.
        """
        self._strip_existing_sfx_tracks(draft_data)
        if not sound_events:
            return 0

        pairs_map = sound_pairs_by_key or DYNAMIC_ANIM_SOUND_PAIRS

        materials = draft_data.setdefault('materials', {})
        audios = materials.setdefault('audios', [])
        speeds = materials.setdefault('speeds', [])
        placeholder_infos = materials.setdefault('placeholder_infos', [])
        beats = materials.setdefault('beats', [])
        sound_channel_mappings = materials.setdefault('sound_channel_mappings', [])
        vocal_separations = materials.setdefault('vocal_separations', [])

        snd_mat_by_key: Dict[str, str] = {}
        for anim_key, pair in pairs_map.items():
            s_cfg = pair['sound']
            s_name = s_cfg['name']
            s_eff_id = s_cfg['effect_id']
            s_path = resolve_dynamic_sound_path(s_cfg['key'])

            existing_id = None
            for a in audios:
                if a.get('effect_id') == s_eff_id or a.get('name') == s_name or (s_path and a.get('path') == s_path):
                    existing_id = a.get('id')
                    a['path'] = s_path
                    break

            if not existing_id:
                existing_id = str(uuid.uuid4()).upper()
                audios.append({
                    "id": existing_id,
                    "unique_id": "",
                    "type": "sound",
                    "name": s_name,
                    "duration": int(s_cfg['mat_duration']),
                    "path": s_path,
                    "category_name": s_cfg.get('category_name', 'Tendencias'),
                    "wave_points": [],
                    "music_id": "",
                    "app_id": 1775,
                    "text_id": "",
                    "tone_type": "",
                    "source_platform": 0,
                    "video_id": "",
                    "effect_id": s_eff_id,
                    "resource_id": "",
                    "third_resource_id": "",
                    "category_id": s_cfg.get('category_id', ''),
                    "intensifies_path": "",
                    "formula_id": "",
                    "check_flag": 1,
                    "team_id": "",
                    "local_material_id": "",
                    "is_text_edit_overdub": False,
                    "is_ugc": False,
                    "is_ai_clone_tone": False,
                    "is_ai_clone_tone_post": False,
                    "source_from": "",
                    "copyright_limit_type": "none",
                    "aigc_history_id": "",
                    "aigc_item_id": "",
                    "music_source": "",
                    "pgc_id": "",
                    "pgc_name": "",
                    "similiar_music_info": {"original_song_id": "", "original_song_name": ""},
                    "ai_music_type": 0,
                    "ai_music_enter_from": "",
                    "lyric_type": 0,
                    "tts_task_id": "",
                    "tts_generate_scene": "",
                    "ai_music_generate_scene": 0,
                    "tts_benefit_info": {"benefit_type": "none", "benefit_log_id": "", "benefit_log_extra": "", "benefit_amount": -1},
                    "tts_language_info": None,
                })
            snd_mat_by_key[anim_key] = existing_id

        # Greedy interval packing onto minimal non-overlapping audio tracks
        sorted_events = sorted(sound_events, key=lambda e: int(e['start']))
        track_bins: List[Dict[str, Any]] = []
        injected = 0

        for ev in sorted_events:
            anim_key = ev.get('anim_key')
            pair = pairs_map.get(anim_key)
            if not pair:
                continue
            s_cfg = pair['sound']
            mat_id = snd_mat_by_key[anim_key]
            st_us = int(ev['start'])
            play_dur = int(s_cfg['play_duration'])
            src_start = int(s_cfg['source_start'])
            vol = float(s_cfg['volume'])
            et_us = st_us + play_dur

            chosen_bin = None
            for tb in track_bins:
                if tb['last_end'] <= st_us:
                    chosen_bin = tb
                    break
            if chosen_bin is None:
                trk_idx_num = len(track_bins) + 1
                trk_name = "Efectos de Sonido" if trk_idx_num == 1 else f"Efectos de Sonido {trk_idx_num}"
                chosen_bin = {
                    'last_end': 0,
                    'track': {
                        "id": str(uuid.uuid4()).upper(),
                        "type": "audio",
                        "flag": 0,
                        "attribute": 0,
                        "name": trk_name,
                        "is_default_name": (trk_idx_num == 1),
                        "segments": [],
                    },
                }
                track_bins.append(chosen_bin)

            s_id = str(uuid.uuid4()).upper()
            p_id = str(uuid.uuid4()).upper()
            b_id = str(uuid.uuid4()).upper()
            scm_id = str(uuid.uuid4()).upper()
            vs_id = str(uuid.uuid4()).upper()

            speeds.append({"id": s_id, "type": "speed", "mode": 0, "speed": 1.0, "curve_speed": None})
            placeholder_infos.append({"id": p_id, "type": "placeholder_info", "meta_type": "none", "res_path": "", "res_text": "", "error_path": "", "error_text": ""})
            beats.append({
                "id": b_id,
                "type": "beats",
                "enable_ai_beats": False,
                "gear": 404,
                "gear_count": 0,
                "mode": 404,
                "user_beats": [],
                "user_delete_ai_beats": None,
                "ai_beats": {
                    "melody_url": "",
                    "melody_path": "",
                    "beats_url": "https://sf16-web-music.capcutstatic.com/obj/tos-alisg-v-2774/66c66029df634795bcf4057f0dfadcb9",
                    "beats_path": "",
                    "melody_percents": [0.0],
                    "beat_speed_infos": [],
                },
            })
            sound_channel_mappings.append({"id": scm_id, "type": "none", "audio_channel_mapping": 0, "is_config_open": False})
            vocal_separations.append({"id": vs_id, "type": "vocal_separation", "choice": 0, "removed_sounds": [], "time_range": None, "production_path": "", "final_algorithm": "", "enter_from": ""})

            chosen_bin['track']['segments'].append({
                "id": str(uuid.uuid4()).upper(),
                "source_timerange": {"start": src_start, "duration": play_dur},
                "target_timerange": {"start": st_us, "duration": play_dur},
                "render_timerange": {"start": 0, "duration": 0},
                "desc": "",
                "state": 0,
                "speed": 1.0,
                "is_loop": False,
                "is_tone_modify": False,
                "reverse": False,
                "intensifies_audio": False,
                "cartoon": False,
                "volume": vol,
                "last_nonzero_volume": 1.0,
                "clip": None,
                "uniform_scale": None,
                "material_id": mat_id,
                "extra_material_refs": [s_id, p_id, b_id, scm_id, vs_id],
                "render_index": 0,
                "keyframe_refs": [],
                "enable_lut": False,
                "enable_adjust": False,
                "enable_hsl": False,
                "visible": True,
                "group_id": "",
                "enable_color_curves": True,
                "enable_hsl_curves": True,
                "track_render_index": 0,
                "hdr_settings": None,
                "hdr_vivid_settings": None,
                "enable_color_wheels": True,
                "track_attribute": 0,
                "is_placeholder": False,
                "template_id": "",
                "enable_smart_color_adjust": False,
                "template_scene": "default",
                "common_keyframes": [],
                "caption_info": None,
                "responsive_layout": {"enable": False, "target_follow": "", "size_layout": 0, "horizontal_pos_layout": 0, "vertical_pos_layout": 0},
                "enable_color_match_adjust": False,
                "enable_color_correct_adjust": False,
                "enable_adjust_mask": False,
                "raw_segment_id": "",
                "lyric_keyframes": None,
                "enable_video_mask": True,
                "digital_human_template_group_id": "",
                "color_correct_alg_result": "",
                "source": "segmentsourcenormal",
                "enable_mask_stroke": False,
                "enable_mask_shadow": False,
                "enable_color_adjust_pro": False,
                "segment_color_tag": "",
            })
            chosen_bin['last_end'] = et_us
            injected += 1

        tracks = draft_data.setdefault('tracks', [])
        for tb in track_bins:
            tracks.append(tb['track'])
        return injected

    def auto_dynamic_process(
        self,
        project: CapCutProject,
        highlighter=None,
        openrouter_key: Optional[str] = None,
        model: Optional[str] = None,
        min_pacing_sec: Optional[float] = None,
        max_pacing_sec: Optional[float] = None,
        max_chars_per_line: Optional[int] = None,
        max_words_per_line: Optional[int] = None,
        log_fn=None,
    ) -> Tuple[int, int]:
        """
        Motor 'Subs dinámicos' (basado en Costa calida 3, compatible con cualquier preset):
        - Preserva fuentes, colores, sombras y geometría base del preset seleccionado.
        - Alterna descansos neutros (1 capa) con bloques multicapa (Dual Clásico, Dual Invertido,
          Cascada Triple 3A/3B/3C, Escalera Clímax de 4 capas y Enumeración Rápida Solo).
        - Empareja 1-a-1 las 4 animaciones con su efecto de sonido exacto, incluyendo el click
          mecánico premium (单击机械键盘10 recortado 200ms) en lugar del click clásico.
        """
        self._strip_existing_step_tracks(project.data)
        self._strip_existing_sfx_tracks(project.data)
        project._parse_subtitles()

        dyn_styles = self._resolve_dynamic_preset_styles()
        base_style = dyn_styles['base_style']
        hl_style = dyn_styles['hl_style']

        is_all_uppercase = bool(
            (base_style.get('uppercase', False) and hl_style.get('uppercase', False))
            or (self.preset_data and self.preset_data.get('uppercase', False))
        )

        raw_items, _ = self._recover_sequential_subtitles(project, is_all_uppercase=is_all_uppercase)
        if not raw_items:
            logger.warning("No subtitles found to process in Dynamic Subs mode.")
            return 0, 0

        eff_max_chars = int(self.margins.get('max_chars_per_line') or max_chars_per_line or HARD_MAX_LINE_CHARS)
        eff_max_words = int(self.margins.get('max_words_per_line') or max_words_per_line or 3)
        eff_max_hl_chars = int(self.margins.get('max_highlight_chars') or max(16, eff_max_chars))

        raw_items = self._consolidate_number_segments(raw_items, max_chars=eff_max_chars, max_words=eff_max_words)
        forced_phrases = list(getattr(self, 'always_highlight_phrases', []) or [])
        if forced_phrases:
            raw_items = self._regroup_forced_phrases_in_items(raw_items, forced_phrases, all_upper=is_all_uppercase)

        raw_items = rebalance_subtitle_segments(
            raw_items,
            max_chars=eff_max_chars,
            max_words=eff_max_words,
            keep_punctuation=getattr(self, 'keep_punctuation', False),
        )
        self._snap_items_to_video_cuts(raw_items, project.data)

        # OpenRouter AI curation (ortografía, signos ¿?, highlights curados)
        ai_phrases: List[Any] = []
        effective_key = (
            openrouter_key
            or (getattr(highlighter, 'api_key', None) if getattr(highlighter, 'provider', None) == 'openrouter' else None)
            or os.environ.get('OPENROUTER_API_KEY')
        )
        if effective_key:
            try:
                m = model or getattr(highlighter, 'model', None) or DEFAULT_MODEL
                if log_fn:
                    log_fn(f"[*] [Subs dinámicos] Conectando con OpenRouter ({m})...")
                client = OpenRouterClient(api_key=effective_key, model=m)
                # En Subs dinámicos solicitamos puntuación gramatical interna (. ,) para no cruzar oraciones al armar escaleras
                ai_res = client.process_subtitles(raw_items, keep_punctuation=True)
                if ai_res:
                    corrected_subs = ai_res.get('corrected_subtitles', [])
                    align_ai_corrections_to_raw_items(raw_items, corrected_subs, keep_punctuation=True)
                    idx_to_text = {item['index']: item['text'] for item in raw_items}
                    for h in ai_res.get('highlights', []):
                        p = convert_spanish_numbers_to_digits(clean_subtitle_text(h.get('phrase', '')))
                        tone = h.get('tone', 'normal')
                        if not p:
                            t_idx = h.get('target_index')
                            if t_idx is not None:
                                p = convert_spanish_numbers_to_digits(clean_subtitle_text(idx_to_text.get(t_idx, '')))
                        if p:
                            ai_phrases.append({'phrase': p, 'tone': tone, 'is_solo': bool(h.get('is_solo', False))})
                    if log_fn:
                        log_fn(f"[OK] OpenRouter curó {len(ai_phrases)} destacadas para el flujo dinámico.")
            except Exception as e:
                logger.warning(f"OpenRouter dynamic processing fallback: {e}")

        raw_items = fix_question_marks_and_broken_tokens(
            raw_items,
            keep_punctuation=True,
        )
        if getattr(self, 'keep_punctuation', False):
            heuristic_punctuation_fallback(raw_items)

        raw_items = self._split_internal_clause_punctuation(
            raw_items,
            keep_punctuation=getattr(self, 'keep_punctuation', False),
            is_all_uppercase=is_all_uppercase,
            video_cuts=self._get_video_cut_boundaries(project.data),
        )

        raw_items, precomputed_step_plan, ai_phrases = self._run_step_number_preparation(
            raw_items,
            openrouter_key=openrouter_key,
            highlighter=highlighter,
            model=model,
            ai_phrases=ai_phrases,
            is_all_uppercase=is_all_uppercase,
        )

        if forced_phrases:
            raw_items = self._regroup_forced_phrases_in_items(raw_items, forced_phrases, all_upper=is_all_uppercase)

        full_script = " ".join(item['text'] for item in raw_items)
        phrases_to_highlight = list(ai_phrases)
        if not phrases_to_highlight and highlighter:
            try:
                suggested = highlighter.suggest_highlights(full_script, count=25)
                phrases_to_highlight = [clean_subtitle_text(p) for p in suggested if clean_subtitle_text(p)]
            except Exception as e:
                logger.warning(f"Highlighter error: {e}")

        if not phrases_to_highlight:
            from ai.highlighter import AIHighlighter
            hl = AIHighlighter(provider='heuristic')
            suggested = hl.suggest_highlights(full_script, count=25)
            phrases_to_highlight = [clean_subtitle_text(p) for p in suggested if clean_subtitle_text(p)]

        sanitized_phrases = []
        for entry in phrases_to_highlight:
            if isinstance(entry, dict):
                p_san = sanitize_highlight_phrase(entry.get('phrase', ''), max_chars=eff_max_hl_chars)
                if p_san:
                    ec = dict(entry)
                    ec['phrase'] = p_san
                    sanitized_phrases.append(ec)
            else:
                p_san = sanitize_highlight_phrase(str(entry), max_chars=eff_max_hl_chars)
                if p_san:
                    sanitized_phrases.append(p_san)
        phrases_to_highlight = sanitized_phrases

        self._ensure_opening_3s_highlight(
            raw_items,
            phrases_to_highlight,
            forced_phrases=forced_phrases,
            eff_max_hl_chars=eff_max_hl_chars,
            is_all_uppercase=is_all_uppercase,
        )

        chunks = self._prepare_dynamic_chunks(
            raw_items,
            base_style=base_style,
            eff_max_chars=eff_max_chars,
            eff_max_words=eff_max_words,
            eff_max_hl_chars=eff_max_hl_chars,
            phrases_to_highlight=phrases_to_highlight,
            forced_phrases=forced_phrases,
            is_all_uppercase=is_all_uppercase,
            keep_punctuation_override=True,
        )
        if not chunks:
            return 0, 0

        text_events, sound_events = self._build_dynamic_choreography(
            chunks,
            dyn_styles=dyn_styles,
            eff_max_chars=eff_max_chars,
            is_all_uppercase=is_all_uppercase,
        )

        # Materializar pistas de texto dinámicas sin colisiones ni solapamientos
        data = project.data
        preserved_text_ids, preserved_tmpl_ids, preserved_anim_ids = self._collect_preserved_overlay_ids(data)
        materials = data.setdefault('materials', {})
        materials['texts'] = [
            t for t in materials.get('texts', [])
            if isinstance(t, dict) and t.get('id') in preserved_text_ids
        ]
        if preserved_tmpl_ids:
            materials['text_templates'] = [
                tm for tm in materials.get('text_templates', [])
                if isinstance(tm, dict) and tm.get('id') in preserved_tmpl_ids
            ]
        materials['material_animations'] = [
            a for a in materials.get('material_animations', [])
            if isinstance(a, dict) and a.get('id') in preserved_anim_ids
        ]

        # Determine animations/sound toggles
        anim_enabled = bool(getattr(self, 'enable_animations', True))
        sorted_events = sorted(text_events, key=lambda ev: (ev['start'], -ev['end'], ev['layer_order']))

        tracks = data.setdefault('tracks', [])
        sub_tracks = self._get_subtitle_text_tracks(data)

        # Allocate onto non-overlapping subtitle text tracks (up to 4+ tracks)
        track_bins: List[Dict[str, Any]] = []
        for idx_tr, existing_tr in enumerate(sub_tracks):
            existing_tr['segments'] = []
            existing_tr['flag'] = 1
            existing_tr['name'] = ""
            track_bins.append({'track': existing_tr, 'last_end': 0, 'existing': True})

        anim_count = 0
        stk_track = None
        has_stickers = bool(getattr(self, 'stickers_cfg', {}).get('enabled', False) and getattr(self, 'stickers_cfg', {}).get('pool'))
        if has_stickers:
            stk_track = self._ensure_sticker_track(data)
            stk_track['segments'] = []
        sticker_idx = 0
        last_stk_end = 0

        dyn_pairs = dict(DYNAMIC_ANIM_SOUND_PAIRS)
        dyn_pairs['doctor_default'] = {
            'anim': dyn_styles['doctor_anim_cfg'],
            'sound': DYNAMIC_ANIM_SOUND_PAIRS['aparicion_progresiva']['sound'],
        }

        for ev in sorted_events:
            st_us = int(ev['start'])
            et_us = int(ev['end'])
            dur_us = et_us - st_us
            if dur_us <= 0:
                continue

            chosen_bin = None
            for tb in track_bins:
                if tb['last_end'] <= st_us:
                    chosen_bin = tb
                    break
            if chosen_bin is None:
                new_trk = {
                    "id": str(uuid.uuid4()).upper(),
                    "type": "text",
                    "flag": 1,
                    "attribute": 0,
                    "name": "",
                    "is_default_name": True,
                    "segments": [],
                }
                text_positions = [idx_t for idx_t, t in enumerate(tracks) if t.get('type') == 'text' and not is_non_subtitle_text_track(t)]
                insert_pos = (max(text_positions) + 1) if text_positions else len(tracks)
                tracks.insert(insert_pos, new_trk)
                chosen_bin = {'track': new_trk, 'last_end': 0, 'existing': True}
                track_bins.append(chosen_bin)

            mat_id = self._create_text_material(
                data,
                ev['text'],
                ev['style_cfg'],
                is_highlight=ev['is_highlight'],
                force_font_size=ev.get('force_font_size'),
            )
            extra_refs: List[str] = []
            anim_key = ev.get('anim_key')
            if anim_enabled and anim_key and anim_key in dyn_pairs:
                anim_cfg = dyn_pairs[anim_key]['anim']
                anim_ref = self._create_animation_from_config(data, anim_cfg, duration_us=dur_us)
                if anim_ref:
                    extra_refs.append(anim_ref)
                    anim_count += 1

            chosen_bin['track']['segments'].append({
                "id": str(uuid.uuid4()).upper(),
                "material_id": mat_id,
                "target_timerange": {"start": st_us, "duration": dur_us},
                "source_timerange": None,
                "render_timerange": {"start": 0, "duration": 0},
                "clip": {
                    "scale": ev['scale'],
                    "transform": {"x": ev['x'], "y": ev['y']},
                    "rotation": 0.0,
                    "flip": {"vertical": False, "horizontal": False},
                    "alpha": 1.0,
                },
                "extra_material_refs": extra_refs,
                "uniform_scale": {"on": True, "value": 1.0},
                "state": 0,
                "speed": 1.0,
                "visible": True,
            })
            chosen_bin['last_end'] = et_us

            if stk_track is not None and ev['is_highlight'] and st_us >= last_stk_end:
                stk_pool = self.stickers_cfg['pool']
                stk_tpl = stk_pool[sticker_idx % len(stk_pool)]
                sticker_idx += 1
                stk_info = {
                    'name': stk_tpl.get('name'),
                    'resource_id': stk_tpl.get('resource_id'),
                    'sticker_id': stk_tpl.get('sticker_id'),
                    'path': stk_tpl.get('path'),
                    'icon_url': stk_tpl.get('icon_url'),
                    'preview_cover_url': stk_tpl.get('preview_cover_url'),
                    'category_id': stk_tpl.get('category_id', '123456'),
                    'category_name': stk_tpl.get('category_name', 'Stickers'),
                }
                stk_mat_id = self._create_sticker_material(data, stk_info)
                stk_track['segments'].append({
                    "id": str(uuid.uuid4()).upper(),
                    "material_id": stk_mat_id,
                    "target_timerange": {"start": st_us, "duration": dur_us},
                    "source_timerange": None,
                    "render_timerange": {"start": 0, "duration": 0},
                    "clip": {
                        "scale": copy.deepcopy(stk_tpl.get('clip', {}).get('scale', {'x': 1.0, 'y': 1.0})),
                        "transform": copy.deepcopy(stk_tpl.get('clip', {}).get('transform', {'x': 0.0, 'y': 0.0})),
                        "rotation": float(stk_tpl.get('clip', {}).get('rotation', 0.0)),
                        "flip": {"vertical": False, "horizontal": False},
                        "alpha": 1.0,
                    },
                    "extra_material_refs": [],
                    "uniform_scale": {"on": True, "value": 1.0},
                    "state": 0,
                    "speed": 1.0,
                    "visible": True,
                })
                last_stk_end = et_us

        # Remove unused empty subtitle tracks so draft stays clean
        for tb in track_bins:
            if not tb['track'].get('segments') and tb['track'] in tracks:
                tracks.remove(tb['track'])

        sfx_count = 0
        if anim_enabled and not bool((getattr(self, 'sound_fx', {}) or {}).get('dynamic_mute', False)):
            sfx_count = self._apply_dynamic_sound_events(data, sound_events, sound_pairs_by_key=dyn_pairs)

        self._detect_and_apply_step_badges(
            project,
            raw_items,
            openrouter_key=openrouter_key,
            highlighter=highlighter,
            model=model,
            log_fn=log_fn,
            precomputed_step_plan=precomputed_step_plan,
        )
        self._extend_last_subtitle_to_video_end(project.data)
        project._parse_subtitles()

        if log_fn:
            active_tracks = sum(1 for tb in track_bins if tb['track'].get('segments'))
            log_fn(
                f"[+] ⚡ Subs dinámicos aplicados ({self.preset_name}): {len(sorted_events)} capas en {active_tracks} pista(s), "
                f"{anim_count} animación(es) con {sfx_count} efecto(s) de sonido sincronizados (incl. click mecánico premium)."
            )
        return len(sorted_events), anim_count
