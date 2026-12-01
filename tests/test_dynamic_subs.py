import json
import os
import tempfile
import unittest

from core.capcut_draft import CapCutProject
from core.dual_styler import DYNAMIC_ANIM_SOUND_PAIRS, DualStyler
from core.platform_paths import get_base_dir, resolve_dynamic_sound_path, resolve_effect_path
from core.text_utils import is_weak_highlight_word


COSTA_CALIDA_3_RAW_SEGMENTS = [
    (0, 200000, "pues"),
    (200000, 833333, "efectivamente"),
    (1033333, 1066667, "Mira cómo cambia"),
    (2100000, 833333, "cuando combinas"),
    (2933333, 866667, "una luz cálida"),
    (3900000, 466666, "con muebles"),
    (4366666, 733334, "que se adapten a"),
    (5100000, 833333, "esa temperatura"),
    (5966666, 900000, "pasas de tener"),
    (6866666, 800000, "un hogar"),
    (7666666, 466667, "industrial"),
    (8333333, 433333, "o FRíO"),
    (8900000, 300000, "a UNO"),
    (9200000, 900000, "que transmite"),
    (10100000, 466666, "calidez"),
    (10566666, 766667, "y compañía"),
    (11366666, 766667, "en Costa calidad"),
    (12133333, 600000, "tenemos justo"),
    (12733333, 733333, "lo que necesitas"),
    (13533333, 500000, "lámparas"),
    (14033333, 600000, "de diseño"),
    (14633333, 500000, "que crean"),
    (15133333, 666667, "ese ambiente"),
    (15800000, 500000, "de Paz"),
    (16300000, 766666, "y relajación"),
    (17100000, 666666, "combinado"),
    (17766666, 600000, "con muebles"),
    (18366666, 1333334, "en tonos neutros"),
    (19700000, 366666, "beige"),
    (20066666, 866667, "Madera suaves"),
    (20933333, 700000, "potenciando"),
    (21633333, 600000, "esa calidez"),
    (22300000, 400000, "comenta"),
    (22700000, 666666, "LA palabra luz"),
    (23366666, 766667, "y te enviamos"),
    (24133333, 766667, "nuestro catálogo"),
    (24900000, 433333, "con todos"),
    (25333333, 266667, "nuestros"),
    (25600000, 633333, "productos"),
    (26233333, 600000, "y con todas"),
    (26833333, 733333, "nuestras ofertas"),
    (27600000, 666666, "COMPáRTELO"),
    (28266666, 500000, "para que MáS"),
    (28766666, 666667, "gente lo sepa"),
]


class _CuratedHighlighter:
    def suggest_highlights(self, script, count=25):
        return [
            "luz cálida",
            "que se adapten",
            "industrial",
            "calidez",
            "lámparas",
            "paz",
            "tonos neutros",
            "beige",
            "Maderas suaves",
            "ofertas",
        ]


def _make_words_metadata(text: str, dur_us: int):
    words = text.split()
    dur_ms = max(100, int(dur_us // 1000))
    step = max(40, dur_ms // max(1, len(words)))
    w_txt, w_st, w_et = [], [], []
    cur = 0
    for idx, w in enumerate(words):
        if idx > 0:
            w_txt.append(" ")
            w_st.append(cur)
            w_et.append(cur)
        end_w = dur_ms if idx == len(words) - 1 else min(dur_ms, cur + step)
        w_txt.append(w)
        w_st.append(cur)
        w_et.append(end_w)
        cur = end_w
    return {"text": w_txt, "start_time": w_st, "end_time": w_et}


def _create_temp_project(tmpdir: str, include_ranking_overlay: bool = False) -> CapCutProject:
    texts = []
    segs = []
    total_dur = 0
    for idx, (st, dur, txt) in enumerate(COSTA_CALIDA_3_RAW_SEGMENTS):
        mat_id = f"MAT_{idx}"
        texts.append({
            "id": mat_id,
            "type": "subtitle",
            "recognize_task_id": "raw_asr",
            "recognize_text": txt,
            "content": json.dumps({"text": txt, "styles": [{"range": [0, len(txt)]}]}, ensure_ascii=False),
            "words": _make_words_metadata(txt, dur),
        })
        segs.append({
            "id": f"SEG_{idx}",
            "material_id": mat_id,
            "target_timerange": {"start": st, "duration": dur},
            "extra_material_refs": [],
        })
        total_dur = max(total_dur, st + dur)

    tracks = [{"id": "TRK_0", "type": "text", "flag": 1, "name": "", "segments": segs}]
    if include_ranking_overlay:
        texts.append({
            "id": "OVL_MAT",
            "type": "text",
            "recognize_task_id": "",
            "content": json.dumps({"text": "TOP 5 LÁMPARAS", "styles": [{"range": [0, 15]}]}),
            "words": {"start_time": [0], "end_time": [1000], "text": ["TOP 5 LÁMPARAS"]},
        })
        tracks.append({
            "id": "TRK_RANK",
            "type": "text",
            "flag": 0,
            "name": "Ranking Puesto #1",
            "segments": [{
                "id": "SEG_RANK",
                "material_id": "OVL_MAT",
                "target_timerange": {"start": 0, "duration": total_dur},
                "extra_material_refs": [],
            }],
        })

    draft_path = os.path.join(tmpdir, "draft_content.json")
    with open(draft_path, "w", encoding="utf-8") as f:
        json.dump({
            "duration": total_dur,
            "materials": {
                "texts": texts,
                "text_templates": [],
                "material_animations": [],
                "audios": [],
                "speeds": [],
                "placeholder_infos": [],
                "beats": [],
                "sound_channel_mappings": [],
                "vocal_separations": [],
            },
            "tracks": tracks,
        }, f, ensure_ascii=False)
    return CapCutProject(tmpdir)


class TestDynamicSubs(unittest.TestCase):
    def test_bundled_dynamic_assets_exist_and_resolve(self):
        base_dir = get_base_dir()
        for anim_key, pair in DYNAMIC_ANIM_SOUND_PAIRS.items():
            res_id = pair["anim"]["resource_id"]
            eff_dir = os.path.join(base_dir, "assets", "effects", res_id)
            self.assertTrue(os.path.isdir(eff_dir), f"Missing effect folder for {anim_key}: {eff_dir}")
            resolved_eff = resolve_effect_path(res_id)
            self.assertTrue(os.path.exists(resolved_eff), f"Could not resolve effect {res_id}")

            snd_key = pair["sound"]["key"]
            resolved_snd = resolve_dynamic_sound_path(snd_key)
            self.assertTrue(os.path.isfile(resolved_snd), f"Missing dynamic SFX file for {snd_key}: {resolved_snd}")
            self.assertGreater(os.path.getsize(resolved_snd), 1000)

    def test_dynamic_subs_costa_calida_pairing_scaling_and_layout(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = _create_temp_project(tmpdir, include_ranking_overlay=True)
            styler = DualStyler.from_preset("costa_calida")
            total_segs, total_anims = styler.auto_dual_process(
                proj,
                highlighter=_CuratedHighlighter(),
                dynamic_subs=True,
            )

            self.assertGreater(total_segs, 35)
            self.assertGreaterEqual(total_anims, 8)

            data = proj.data
            texts_by_id = {t["id"]: t for t in data["materials"].get("texts", [])}
            anim_by_id = {a["id"]: a for a in data["materials"].get("material_animations", [])}
            audio_by_id = {a["id"]: a for a in data["materials"].get("audios", [])}

            # Verify classic Click_Mouse_Click_02 is NOT injected in Dynamic Subs mode
            for a_mat in audio_by_id.values():
                self.assertNotIn("Click_Mouse_Click_02", a_mat.get("name", ""))

            sub_tracks = [t for t in data["tracks"] if t.get("type") == "text" and t.get("name") != "Ranking Puesto #1"]
            self.assertGreaterEqual(len(sub_tracks), 3, "Expected occasional 3-4 track staircases")

            # Protected Ranking overlay track must stay untouched
            rank_tracks = [t for t in data["tracks"] if t.get("name") == "Ranking Puesto #1"]
            self.assertEqual(len(rank_tracks), 1)
            self.assertEqual(len(rank_tracks[0]["segments"]), 1)

            expected_anim_to_sfx = {
                "7646371244257955092": ("单击机械键盘10", 200000, 1.0),
                "7629344963611872528": ("棍子挥舞4", 0, 0.364),
                "6763469998330483213": ("清脆上升双击", 0, 1.0),
                "7647062672126561557": ("Unbrella_01", 0, 1.0),
            }
            animated_pairs_observed = []
            seen_anim_res_ids = set()
            all_seg_records = []

            for trk in sub_tracks:
                segs = sorted(trk["segments"], key=lambda s: s["target_timerange"]["start"])
                for idx, seg in enumerate(segs):
                    cur_tr = seg["target_timerange"]
                    if idx + 1 < len(segs):
                        nxt_tr = segs[idx + 1]["target_timerange"]
                        self.assertLessEqual(
                            cur_tr["start"] + cur_tr["duration"],
                            nxt_tr["start"],
                            f"Text track overlap detected in {trk.get('id')}",
                        )
                    txt = json.loads(texts_by_id[seg["material_id"]]["content"]).get("text", "")
                    y_pos = float(seg["clip"]["transform"]["y"])
                    sc_x = float(seg["clip"]["scale"]["x"])
                    self.assertGreaterEqual(y_pos, -0.34)
                    self.assertLessEqual(y_pos, 0.25)

                    res_id = None
                    for ref_id in seg.get("extra_material_refs", []):
                        anim_obj = anim_by_id.get(ref_id)
                        if anim_obj and anim_obj.get("animations"):
                            res_id = anim_obj["animations"][0]["resource_id"]
                            seen_anim_res_ids.add(res_id)
                            animated_pairs_observed.append((cur_tr["start"], res_id))

                    all_seg_records.append({
                        "start": cur_tr["start"],
                        "end": cur_tr["start"] + cur_tr["duration"],
                        "text": txt,
                        "y": y_pos,
                        "scale": sc_x,
                        "anim_res_id": res_id,
                    })

            self.assertGreaterEqual(len(seen_anim_res_ids), 3)

            # Verify very short highlights ('beige', 'paz') get Mini zoom (6763469998330483213)
            # and larger scale than long highlights ('tonos neutros')
            beige_recs = [r for r in all_seg_records if r["text"].strip().lower() == "beige"]
            paz_recs = [r for r in all_seg_records if r["text"].strip().lower() == "paz"]
            long_recs = [r for r in all_seg_records if "tonos neutros" in r["text"].strip().lower()]
            self.assertTrue(beige_recs, "Expected 'beige' segment")
            self.assertEqual(beige_recs[0]["anim_res_id"], "6763469998330483213")
            if paz_recs:
                self.assertEqual(paz_recs[0]["anim_res_id"], "6763469998330483213")
            if long_recs:
                self.assertGreater(beige_recs[0]["scale"], long_recs[0]["scale"])

            # Verify vertical organization inside every simultaneous multi-layer block (end_us groups >= 2)
            blocks_by_end = {}
            for r in all_seg_records:
                blocks_by_end.setdefault(r["end"], []).append(r)

            staircase_blocks = [b for b in blocks_by_end.values() if len(b) >= 3]
            standard_blocks = [b for b in blocks_by_end.values() if len(b) == 2]
            self.assertGreaterEqual(len(staircase_blocks), 2, "Expected occasional 3-4 layer staircases")
            self.assertGreaterEqual(len(standard_blocks), len(staircase_blocks), "Standard 2-layer blocks should not be outnumbered by staircases")

            for grp in blocks_by_end.values():
                if len(grp) < 2:
                    continue
                grp_sorted = sorted(grp, key=lambda x: x["start"])
                for k in range(len(grp_sorted) - 1):
                    self.assertGreater(
                        grp_sorted[k]["y"],
                        grp_sorted[k + 1]["y"] + 0.050,
                        f"Insufficient vertical gap inside stacked block: {grp_sorted}",
                    )

            # Verify 1-to-1 SFX matching and zero overlap inside audio tracks
            sfx_tracks = [t for t in data["tracks"] if t.get("type") == "audio"]
            self.assertGreaterEqual(len(sfx_tracks), 1)
            audio_events = []
            for atrk in sfx_tracks:
                asegs = sorted(atrk["segments"], key=lambda s: s["target_timerange"]["start"])
                for idx, aseg in enumerate(asegs):
                    atr = aseg["target_timerange"]
                    if idx + 1 < len(asegs):
                        natr = asegs[idx + 1]["target_timerange"]
                        self.assertLessEqual(atr["start"] + atr["duration"], natr["start"])
                    a_mat = audio_by_id[aseg["material_id"]]
                    audio_events.append((
                        atr["start"],
                        a_mat.get("name"),
                        aseg["source_timerange"]["start"],
                        float(aseg["volume"]),
                    ))

            self.assertEqual(len(animated_pairs_observed), len(audio_events))
            for st_us, res_id in animated_pairs_observed:
                exp_sfx, exp_src_st, exp_vol = expected_anim_to_sfx[res_id]
                matched = [
                    ev for ev in audio_events
                    if ev[0] == st_us and ev[1] == exp_sfx and ev[2] == exp_src_st and abs(ev[3] - exp_vol) < 0.005
                ]
                self.assertTrue(matched, f"Missing paired SFX {(exp_sfx, exp_src_st, exp_vol)} at {st_us}us for {res_id}")

    def test_preserves_each_doctors_own_default_animation_for_majority_of_highlights(self):
        # Gerardo uses Entrada deslizante (7646371622298914068), Alvaro uses Corte con láser (7229621702668325378)
        for preset_name, expected_doc_res_id in [
            ("gerardo", "7646371622298914068"),
            ("alvaro", "7229621702668325378"),
        ]:
            with self.subTest(preset=preset_name):
                with tempfile.TemporaryDirectory() as tmpdir:
                    proj = _create_temp_project(tmpdir)
                    styler = DualStyler.from_preset(preset_name)
                    styler.auto_dual_process(proj, highlighter=_CuratedHighlighter(), dynamic_subs=True)

                    data = proj.data
                    anim_by_id = {a["id"]: a for a in data["materials"].get("material_animations", [])}
                    audio_by_id = {a["id"]: a for a in data["materials"].get("audios", [])}
                    anim_counts = {}
                    doc_anim_starts = []
                    for trk in data["tracks"]:
                        if trk.get("type") != "text":
                            continue
                        for seg in trk.get("segments", []):
                            for ref_id in seg.get("extra_material_refs", []):
                                anim_obj = anim_by_id.get(ref_id)
                                if anim_obj and anim_obj.get("animations"):
                                    rid = anim_obj["animations"][0]["resource_id"]
                                    anim_counts[rid] = anim_counts.get(rid, 0) + 1
                                    if rid == expected_doc_res_id:
                                        doc_anim_starts.append(seg["target_timerange"]["start"])

                    # Doctor's own highlight animation must be used and be at least tied/dominant among animations
                    self.assertGreaterEqual(anim_counts.get(expected_doc_res_id, 0), 3)
                    self.assertEqual(anim_counts.get(expected_doc_res_id, 0), max(anim_counts.values()))
                    # Very short highlights still trigger Mini zoom
                    self.assertGreaterEqual(anim_counts.get("6763469998330483213", 0), 1)

                    # Doctor's animation timestamps must all be paired with trimmed 单击机械键盘10
                    mech_clicks = []
                    for trk in data["tracks"]:
                        if trk.get("type") != "audio":
                            continue
                        for seg in trk.get("segments", []):
                            amat = audio_by_id.get(seg["material_id"], {})
                            if amat.get("name") == "单击机械键盘10" and seg["source_timerange"]["start"] == 200000:
                                mech_clicks.append(seg["target_timerange"]["start"])
                    for dst in doc_anim_starts:
                        self.assertIn(dst, mech_clicks)

    def test_idempotency_rerun_dynamic_and_switch_back_classic_dual(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = _create_temp_project(tmpdir, include_ranking_overlay=False)
            styler = DualStyler.from_preset("costa_calida")

            styler.auto_dual_process(proj, highlighter=_CuratedHighlighter(), dynamic_subs=True)
            first_pass_words = " ".join(
                s.text.strip() for s in sorted(proj.subtitles, key=lambda x: x.start_us)
            ).split()

            styler.auto_dual_process(proj, highlighter=_CuratedHighlighter(), dynamic_subs=True)
            second_pass_words = " ".join(
                s.text.strip() for s in sorted(proj.subtitles, key=lambda x: x.start_us)
            ).split()

            self.assertEqual(len(second_pass_words), len(first_pass_words))
            sfx_tracks_2 = [t for t in proj.data["tracks"] if t.get("type") == "audio"]
            self.assertGreaterEqual(len(sfx_tracks_2), 1)
            self.assertLessEqual(len(sfx_tracks_2), 3)

            styler.auto_dual_process(proj, highlighter=_CuratedHighlighter(), dynamic_subs=False)
            text_tracks = [t for t in proj.data["tracks"] if t.get("type") == "text"]
            self.assertEqual(len(text_tracks), 2)
            sfx_tracks_classic = [t for t in proj.data["tracks"] if t.get("type") == "audio"]
            self.assertEqual(len(sfx_tracks_classic), 1)
            self.assertEqual(sfx_tracks_classic[0].get("name"), "Efectos de Sonido")
            audios_by_id = {a["id"]: a for a in proj.data["materials"].get("audios", [])}
            for seg in sfx_tracks_classic[0]["segments"]:
                amat = audios_by_id.get(seg["material_id"], {})
                self.assertEqual(amat.get("name"), "单击机械键盘10")
                self.assertEqual(seg["source_timerange"], {"start": 200000, "duration": 400000})
                self.assertEqual(seg["target_timerange"]["duration"], 400000)

    def test_dynamic_subs_compatible_across_presets(self):
        for preset_name in ("gerardo", "carrillo", "ana", "dentok", "jose"):
            with self.subTest(preset=preset_name):
                with tempfile.TemporaryDirectory() as tmpdir:
                    proj = _create_temp_project(tmpdir)
                    styler = DualStyler.from_preset(preset_name)
                    segs, anims = styler.auto_dual_process(
                        proj,
                        highlighter=_CuratedHighlighter(),
                        dynamic_subs=True,
                    )
                    self.assertGreater(segs, 25)
                    self.assertGreaterEqual(anims, 6)
                    if preset_name == "carrillo":
                        for sub in proj.subtitles:
                            self.assertEqual(sub.text, sub.text.upper())

    def test_never_combines_separate_sentences_into_staircase_or_inverted_dual(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            segs_raw = [
                (0, 600000, "se vea más amplia"),
                (600000, 600000, "y mucho más organizada."),
                (1200000, 600000, "Empezamos con sofás"),
                (1800000, 600000, "plegables muy cómodos."),
                (2400000, 500000, "Ideal para estas Navidades."),
                (2900000, 500000, "Cabes tú y tu familia,"),
                (3400000, 700000, "convirtiendo tu salón"),
                (4100000, 700000, "en zona de reunión."),
            ]
            texts, segs = [], []
            for idx, (st, dur, txt) in enumerate(segs_raw):
                mid = f"M{idx}"
                texts.append({
                    "id": mid,
                    "type": "subtitle",
                    "recognize_task_id": "raw_asr",
                    "recognize_text": txt,
                    "content": json.dumps({"text": txt, "styles": [{"range": [0, len(txt)]}]}, ensure_ascii=False),
                    "words": _make_words_metadata(txt, dur),
                })
                segs.append({
                    "id": f"S{idx}",
                    "material_id": mid,
                    "target_timerange": {"start": st, "duration": dur},
                    "extra_material_refs": [],
                })
            with open(os.path.join(tmpdir, "draft_content.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "duration": 4800000,
                    "materials": {"texts": texts, "text_templates": [], "material_animations": [], "audios": []},
                    "tracks": [{"id": "T0", "type": "text", "flag": 1, "name": "", "segments": segs}],
                }, f, ensure_ascii=False)

            proj = CapCutProject(tmpdir)
            styler = DualStyler.from_preset("costa_calida")

            class _CrossBoundaryHL:
                def suggest_highlights(self, script, count=25):
                    return ["organizada", "Navidades", "salón"]

            styler.auto_dual_process(proj, highlighter=_CrossBoundaryHL(), dynamic_subs=True)
            texts_by_id = {t["id"]: t for t in proj.data["materials"]["texts"]}

            blocks_by_end = {}
            for trk in proj.data["tracks"]:
                if trk.get("type") != "text":
                    continue
                for seg in trk["segments"]:
                    tr = seg["target_timerange"]
                    txt = json.loads(texts_by_id[seg["material_id"]]["content"]).get("text", "")
                    blocks_by_end.setdefault(tr["start"] + tr["duration"], []).append(txt.lower())

            for grp in blocks_by_end.values():
                joined = " | ".join(grp)
                self.assertFalse("organizada" in joined and "empezamos" in joined, f"Crossed sentence boundary: {joined}")
                self.assertFalse("navidades" in joined and "cabes" in joined, f"Crossed sentence boundary: {joined}")
                self.assertFalse("familia" in joined and "convirtiendo" in joined, f"Crossed clause boundary: {joined}")

    def test_never_starts_staircase_on_adjective_tail_before_clause_conjunction(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            segs_raw = [
                (0, 500000, "se utilizaron"),
                (500000, 600000, "2 genéticas"),
                (1100000, 500000, "diferentes"),
                (1600000, 450000, "y se"),
                (2050000, 450000, "aplicaron"),
                (2500000, 600000, "ultravioleta"),
            ]
            texts, segs = [], []
            for idx, (st, dur, txt) in enumerate(segs_raw):
                mid = f"M{idx}"
                texts.append({
                    "id": mid,
                    "type": "subtitle",
                    "recognize_task_id": "raw_asr",
                    "recognize_text": txt,
                    "content": json.dumps({"text": txt, "styles": [{"range": [0, len(txt)]}]}, ensure_ascii=False),
                    "words": _make_words_metadata(txt, dur),
                })
                segs.append({
                    "id": f"S{idx}",
                    "material_id": mid,
                    "target_timerange": {"start": st, "duration": dur},
                    "extra_material_refs": [],
                })
            with open(os.path.join(tmpdir, "draft_content.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "duration": 3100000,
                    "materials": {"texts": texts, "text_templates": [], "material_animations": [], "audios": []},
                    "tracks": [{"id": "T0", "type": "text", "flag": 1, "name": "", "segments": segs}],
                }, f, ensure_ascii=False)

            proj = CapCutProject(tmpdir)
            styler = DualStyler.from_preset("juan")

            class _UvHL:
                def suggest_highlights(self, script, count=25):
                    return ["ultravioleta"]

            styler.auto_dual_process(proj, highlighter=_UvHL(), dynamic_subs=True)
            texts_by_id = {t["id"]: t for t in proj.data["materials"]["texts"]}
            blocks_by_end = {}
            for trk in proj.data["tracks"]:
                if trk.get("type") != "text":
                    continue
                for seg in trk["segments"]:
                    tr = seg["target_timerange"]
                    txt = json.loads(texts_by_id[seg["material_id"]]["content"]).get("text", "")
                    blocks_by_end.setdefault(tr["start"] + tr["duration"], []).append(txt.lower())

            for grp in blocks_by_end.values():
                joined = " | ".join(grp)
                self.assertFalse("diferentes" in joined and "ultravioleta" in joined, f"Staircase started on adjective tail: {joined}")

    def test_snaps_subtitle_start_to_nearby_video_cut_and_filters_gente(self):
        self.assertTrue(is_weak_highlight_word("gente"))
        self.assertTrue(is_weak_highlight_word("persona"))

        with tempfile.TemporaryDirectory() as tmpdir:
            texts = [
                {
                    "id": "M0",
                    "type": "subtitle",
                    "recognize_task_id": "raw_asr",
                    "recognize_text": "nada,",
                    "content": json.dumps({"text": "nada,", "styles": [{"range": [0, 5]}]}),
                    "words": _make_words_metadata("nada,", 305000),
                },
                {
                    "id": "M1",
                    "type": "subtitle",
                    "recognize_task_id": "raw_asr",
                    "recognize_text": "te digo",
                    "content": json.dumps({"text": "te digo", "styles": [{"range": [0, 7]}]}),
                    "words": _make_words_metadata("te digo", 435000),
                },
                {
                    "id": "M2",
                    "type": "subtitle",
                    "recognize_task_id": "raw_asr",
                    "recognize_text": "cama.",
                    "content": json.dumps({"text": "cama.", "styles": [{"range": [0, 5]}]}),
                    "words": _make_words_metadata("cama.", 505000),
                },
                {
                    "id": "M3",
                    "type": "subtitle",
                    "recognize_task_id": "raw_asr",
                    "recognize_text": "Duermes",
                    "content": json.dumps({"text": "Duermes", "styles": [{"range": [0, 7]}]}),
                    "words": _make_words_metadata("Duermes", 415000),
                },
            ]
            tracks = [
                {
                    "id": "V0",
                    "type": "video",
                    "segments": [
                        {"id": "VS0", "target_timerange": {"start": 0, "duration": 1733000}},
                        {"id": "VS1", "target_timerange": {"start": 1733000, "duration": 3929000}},
                        {"id": "VS2", "target_timerange": {"start": 5662000, "duration": 1500000}},
                    ],
                },
                {
                    "id": "T0",
                    "type": "text",
                    "flag": 1,
                    "name": "",
                    "segments": [
                        {"id": "S0", "material_id": "M0", "target_timerange": {"start": 45000, "duration": 1595000}, "extra_material_refs": []},
                        {"id": "S1", "material_id": "M1", "target_timerange": {"start": 1645000, "duration": 435000}, "extra_material_refs": []},
                        {"id": "S2", "material_id": "M2", "target_timerange": {"start": 5320000, "duration": 505000}, "extra_material_refs": []},
                        {"id": "S3", "material_id": "M3", "target_timerange": {"start": 5825000, "duration": 415000}, "extra_material_refs": []},
                    ],
                },
            ]
            with open(os.path.join(tmpdir, "draft_content.json"), "w", encoding="utf-8") as f:
                json.dump({"duration": 7162000, "materials": {"texts": texts, "text_templates": [], "material_animations": [], "audios": []}, "tracks": tracks}, f)

            proj = CapCutProject(tmpdir)
            styler = DualStyler.from_preset("abde")
            styler.auto_dual_process(proj, dynamic_subs=False)

            texts_by_id = {t["id"]: t for t in proj.data["materials"]["texts"]}
            first_starts = [
                seg["target_timerange"]["start"]
                for trk in proj.data["tracks"] if trk.get("type") == "text"
                for seg in trk["segments"]
                if "nada" in json.loads(texts_by_id[seg["material_id"]]["content"]).get("text", "").lower()
            ]
            te_digo_starts = [
                seg["target_timerange"]["start"]
                for trk in proj.data["tracks"] if trk.get("type") == "text"
                for seg in trk["segments"]
                if "te digo" in json.loads(texts_by_id[seg["material_id"]]["content"]).get("text", "").lower()
            ]
            duermes_starts = [
                seg["target_timerange"]["start"]
                for trk in proj.data["tracks"] if trk.get("type") == "text"
                for seg in trk["segments"]
                if "duermes" in json.loads(texts_by_id[seg["material_id"]]["content"]).get("text", "").lower()
            ]
            self.assertEqual(first_starts, [0])
            self.assertEqual(te_digo_starts, [1733000])
            self.assertEqual(duermes_starts, [5662000])

            # Last subtitle must extend cleanly to the end of the final video clip (7162000)
            last_end = max(
                seg["target_timerange"]["start"] + seg["target_timerange"]["duration"]
                for trk in proj.data["tracks"] if trk.get("type") == "text"
                for seg in trk["segments"]
            )
            self.assertEqual(last_end, 7162000)

    def test_splits_internal_clause_punctuation_and_preserves_tsh_acronym(self):
        items = [
            {
                "index": 0,
                "text": "al tuntún, hay",
                "start": 2960000,
                "end": 3796000,
                "duration": 836000,
                "words": {
                    "text": ["al", " ", "tuntún,", " ", "hay"],
                    "start_time": [0, 150, 150, 620, 620],
                    "end_time": [150, 150, 620, 620, 836],
                },
            },
            {
                "index": 1,
                "text": "3 cosas",
                "start": 3796000,
                "end": 4430000,
                "duration": 634000,
                "words": {
                    "text": ["3", " ", "cosas"],
                    "start_time": [0, 180, 180],
                    "end_time": [180, 180, 634],
                },
            },
        ]
        res = DualStyler._split_internal_clause_punctuation(items, keep_punctuation=True, is_all_uppercase=False)
        self.assertEqual([r["text"] for r in res], ["al tuntún,", "Hay 3 cosas"])

        from core.text_utils import clean_subtitle_text
        self.assertEqual(clean_subtitle_text("TSH", keep_punctuation=True), "TSH")

    def test_split_items_at_video_cuts_and_opening_3s_highlight(self):
        draft = {
            "tracks": [
                {
                    "type": "video",
                    "segments": [
                        {"target_timerange": {"start": 0, "duration": 1_245_000}},
                        {"target_timerange": {"start": 1_245_000, "duration": 915_000}},
                        {"target_timerange": {"start": 2_160_000, "duration": 1_055_000}},
                    ],
                }
            ]
        }
        items = [
            {"start": 0, "end": 680_000, "text": "Esto puede ser"},
            {"start": 680_000, "end": 1_500_000, "text": "normal esto"},
            {"start": 1_500_000, "end": 2_440_000, "text": "también esto"},
            {"start": 2_440_000, "end": 3_215_000, "text": "dudoso"},
        ]
        split_res = DualStyler._split_items_at_video_cuts(items, draft, keep_punctuation=True)
        for seg in split_res:
            self.assertNotIn("también esto", seg["text"].lower())
            self.assertNotIn("normal esto", seg["text"].lower())

        styler = DualStyler()
        phrases = ["juntan"]
        forced = []
        raw_items = [
            {"start": 0, "end": 680_000, "text": "Esto puede ser"},
            {"start": 680_000, "end": 1_245_000, "text": "normal,"},
            {"start": 1_245_000, "end": 2_160_000, "text": "Esto también,"},
            {"start": 2_160_000, "end": 3_215_000, "text": "Esto dudoso,"},
            {"start": 5_060_000, "end": 5_940_000, "text": "juntan varias"},
        ]
        styler._ensure_opening_3s_highlight(
            raw_items,
            phrases,
            forced,
            eff_max_hl_chars=24,
            is_all_uppercase=False,
        )
        self.assertTrue(
            any(
                (p.get("phrase", "") if isinstance(p, dict) else str(p)).lower().strip(",.") == "normal"
                for p in phrases
            ),
            f"Expected 'normal' in opening 3s highlights, got {phrases}",
        )


if __name__ == "__main__":
    unittest.main()
