import os
import sys
from typing import Optional, List

def get_base_dir() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def get_mac_capcut_roots() -> List[str]:
    """Returns candidate CapCut User Data directories on macOS in order of preference."""
    return [
        os.path.expanduser('~/Movies/CapCut/User Data'),
        os.path.expanduser('~/Library/Containers/com.lemon.capcut/Data/Movies/CapCut/User Data'),
        os.path.expanduser('~/Library/Application Support/CapCut/User Data')
    ]

def get_default_draft_dir() -> str:
    if sys.platform == 'darwin':
        for root in get_mac_capcut_roots():
            draft_dir = os.path.join(root, 'Projects', 'com.lveditor.draft')
            if os.path.isdir(draft_dir):
                return draft_dir
        # Default fallback
        return os.path.expanduser('~/Movies/CapCut/User Data/Projects/com.lveditor.draft')
    else:
        return os.path.expandvars(r'%LOCALAPPDATA%\CapCut\User Data\Projects\com.lveditor.draft')

def get_lufast_draft_dir() -> str:
    env_dir = (os.environ.get('LUFAST_PROJECTS_DIR') or '').strip()
    if env_dir:
        return env_dir
    std_dir = os.path.join(os.path.expanduser('~'), 'Documents', 'LuFast', 'projects')
    lite_dir = os.path.join(os.path.expanduser('~'), 'Documents', 'LuFast-Lite', 'projects')
    if not os.path.isdir(std_dir) and os.path.isdir(lite_dir):
        return lite_dir
    return std_dir

def get_capcut_cache_dirs() -> List[str]:
    """Returns all existing or candidate CapCut cache directories."""
    dirs = []
    if sys.platform == 'darwin':
        for root in get_mac_capcut_roots():
            cache_dir = os.path.join(root, 'Cache')
            if os.path.isdir(cache_dir) and cache_dir not in dirs:
                dirs.append(cache_dir)
        if not dirs:
            dirs.append(os.path.expanduser('~/Movies/CapCut/User Data/Cache'))
    else:
        dirs.append(os.path.expandvars(r'%LOCALAPPDATA%\CapCut\User Data\Cache'))
    return dirs

def resolve_font_path(font_path_or_name: str) -> str:
    if not font_path_or_name:
        return font_path_or_name

    fname = os.path.basename(font_path_or_name)
    if not fname:
        return font_path_or_name.replace('\\', '/')

    # 1. Prioritize OS installed fonts (Windows/Mac) so CapCut's UI dropdown detects the font name
    if sys.platform == 'darwin':
        mac_dirs = [
            os.path.expanduser('~/Library/Fonts'),
            '/Library/Fonts',
            '/System/Library/Fonts'
        ]
        for md in mac_dirs:
            p = os.path.join(md, fname)
            if os.path.isfile(p):
                return p
    else:
        win_dirs = [
            os.path.expandvars(r'%LOCALAPPDATA%\Microsoft\Windows\Fonts'),
            r'C:\Windows\Fonts'
        ]
        for wd in win_dirs:
            p = os.path.join(wd, fname)
            if os.path.isfile(p):
                return p.replace('\\', '/')

    # 2. If directly pointing to an existing file
    if os.path.isfile(font_path_or_name):
        return font_path_or_name.replace('\\', '/')

    # 3. Fallback to bundled CC Subs Pro assets folder
    base_dir = get_base_dir()
    bundled = os.path.join(base_dir, 'assets', 'fonts', fname)
    if os.path.isfile(bundled):
        return bundled.replace('\\', '/')

    return font_path_or_name.replace('\\', '/')

def _resolve_sound_asset(cache_filename: str, bundled_filenames: tuple) -> str:
    """Resolve an audio asset from CapCut music cache first, then bundled assets/audio."""
    base_dir = get_base_dir()
    for cache_dir in get_capcut_cache_dirs():
        cached_mp3 = os.path.join(cache_dir, 'music', cache_filename)
        if os.path.isfile(cached_mp3):
            return cached_mp3.replace('\\', '/')

    for fname in bundled_filenames:
        bundled_path = os.path.join(base_dir, 'assets', 'audio', fname)
        if os.path.isfile(bundled_path):
            return bundled_path.replace('\\', '/')

    return os.path.join(base_dir, 'assets', 'audio', bundled_filenames[0]).replace('\\', '/')


DYNAMIC_SOUND_ASSETS = {
    'mech_click_10': ('c4d477a8f9888e5ef04cff851898b3bb.mp3', ('c4d477a8f9888e5ef04cff851898b3bb.mp3',), '单击机械键盘10'),
    'stick_whoosh_4': ('6d684ca6c91702e638834b6715c6b918.mp3', ('6d684ca6c91702e638834b6715c6b918.mp3',), '棍子挥舞4'),
    'crisp_rising_double': ('76be853bab69fbd996f94fe45fa40d5b.mp3', ('76be853bab69fbd996f94fe45fa40d5b.mp3',), '清脆上升双击'),
    'umbrella_01': ('174b912be2d6b593e5bcfaac141d3308.mp3', ('174b912be2d6b593e5bcfaac141d3308.mp3',), 'Unbrella_01'),
}


def resolve_dynamic_sound_path(sound_key_or_name: str) -> str:
    """Resolve any of the 4 dynamic-subs SFX files from CapCut cache or bundled assets/audio."""
    raw = str(sound_key_or_name or '').strip()
    low = raw.lower()
    if raw in DYNAMIC_SOUND_ASSETS:
        cache_name, bundled_names, _ = DYNAMIC_SOUND_ASSETS[raw]
        return _resolve_sound_asset(cache_name, bundled_names)
    for cache_name, bundled_names, disp_name in DYNAMIC_SOUND_ASSETS.values():
        if disp_name.lower() == low or cache_name.lower() == low:
            return _resolve_sound_asset(cache_name, bundled_names)
    return get_default_click_sound_path(sound_name=raw)


def get_default_click_sound_path(sound_name: str = "Click_Mouse_Click_02(864360)", filename: str = "") -> str:
    # 0. Dynamic Subs sound effects
    lower_name = str(sound_name).lower()
    lower_file = str(filename).lower()
    for cache_name, bundled_names, disp_name in DYNAMIC_SOUND_ASSETS.values():
        if disp_name.lower() in lower_name or cache_name.lower() in lower_file or cache_name.lower() in lower_name:
            return _resolve_sound_asset(cache_name, bundled_names)

    # 1. Enter / Click / Select sound (used for top-left step numbers)
    if (
        "enter / click" in lower_name
        or "enter_click" in lower_file
        or "4cd0c7ee14c07e29164fd10df012a008" in lower_file
    ):
        return _resolve_sound_asset(
            '4cd0c7ee14c07e29164fd10df012a008.mp3',
            ('enter_click_select.mp3', '4cd0c7ee14c07e29164fd10df012a008.mp3'),
        )

    # 2. Chinese mouse click 1
    if "鼠标单击1" in str(sound_name) or "25b5bc6c42f453173fbf056859eec22b" in str(filename):
        return _resolve_sound_asset(
            '25b5bc6c42f453173fbf056859eec22b.mp3',
            ('25b5bc6c42f453173fbf056859eec22b.mp3', 'mouse_click_1.mp3'),
        )

    # 3. Default standard click sound
    return _resolve_sound_asset(
        '33f11a55221681b3fefec3346290169e.mp3',
        ('click_mouse_02.mp3',),
    )


def get_step_enter_sound_path() -> str:
    """Resolve the bundled/cached 'Enter / Click / Select sound' asset for step badges."""
    return get_default_click_sound_path(
        sound_name="Enter / Click / Select sound",
        filename="enter_click_select.mp3",
    )

def resolve_effect_path(resource_id: str, default_subpath: str = "") -> str:
    if not resource_id:
        return ""
    base_dir = get_base_dir()
    
    # 1. Check CapCut effect cache on current platform
    for cache_dir in get_capcut_cache_dirs():
        eff_cache = os.path.join(cache_dir, 'effect', resource_id)
        if os.path.isdir(eff_cache):
            subdirs = [os.path.join(eff_cache, d) for d in os.listdir(eff_cache) if os.path.isdir(os.path.join(eff_cache, d)) and not d.endswith('_tmp')]
            if subdirs:
                return subdirs[0].replace('\\', '/')
            return eff_cache.replace('\\', '/')

    # 2. Check bundled assets
    bundled_dir = os.path.join(base_dir, 'assets', 'effects', resource_id)
    if os.path.isdir(bundled_dir):
        subdirs = [os.path.join(bundled_dir, d) for d in os.listdir(bundled_dir) if os.path.isdir(os.path.join(bundled_dir, d)) and not d.endswith('_tmp')]
        if subdirs:
            return subdirs[0].replace('\\', '/')
        return bundled_dir.replace('\\', '/')

    return default_subpath.replace('\\', '/')

def resolve_sticker_path(resource_id: str, default_subpath: str = "") -> str:
    if not resource_id:
        return ""
    base_dir = get_base_dir()

    # 1. Check CapCut artistEffect cache on current platform
    for cache_dir in get_capcut_cache_dirs():
        stk_cache = os.path.join(cache_dir, 'artistEffect', resource_id)
        if os.path.isdir(stk_cache):
            subdirs = [os.path.join(stk_cache, d) for d in os.listdir(stk_cache) if os.path.isdir(os.path.join(stk_cache, d)) and not d.endswith('_tmp')]
            if subdirs:
                return subdirs[0].replace('\\', '/')
            return stk_cache.replace('\\', '/')

    # 2. Check bundled assets
    bundled_dir = os.path.join(base_dir, 'assets', 'stickers', resource_id)
    if os.path.isdir(bundled_dir):
        subdirs = [os.path.join(bundled_dir, d) for d in os.listdir(bundled_dir) if os.path.isdir(os.path.join(bundled_dir, d)) and not d.endswith('_tmp')]
        if subdirs:
            return subdirs[0].replace('\\', '/')
        return bundled_dir.replace('\\', '/')

    # 3. If default_subpath exists, return normalized
    if default_subpath and os.path.exists(default_subpath):
        return default_subpath.replace('\\', '/')

    return default_subpath.replace('\\', '/')
