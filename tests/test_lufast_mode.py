import os
import sys
import json
import tempfile
import tkinter as tk
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import gui
from core.platform_paths import get_lufast_draft_dir


class TestCCSubsProLuFastMode(unittest.TestCase):
    def test_get_lufast_draft_dir_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("LUFAST_PROJECTS_DIR")
            os.environ["LUFAST_PROJECTS_DIR"] = tmp
            try:
                self.assertEqual(get_lufast_draft_dir(), tmp)
            finally:
                if old is None:
                    os.environ.pop("LUFAST_PROJECTS_DIR", None)
                else:
                    os.environ["LUFAST_PROJECTS_DIR"] = old

    def test_gui_lufast_toggle_and_project_loading(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = os.path.join(tmp, "Test_LuFast_Proj")
            os.makedirs(os.path.join(proj_dir, "lufast_cache"), exist_ok=True)
            draft = {
                "duration": 2_000_000,
                "materials": {
                    "texts": [{
                        "id": "T1",
                        "type": "subtitle",
                        "recognize_task_id": "lufast_whisper_1",
                        "recognize_text": "Hola mundo",
                        "content": json.dumps({"text": "Hola mundo", "styles": [{"range": [0, 10]}]}),
                        "words": {"text": ["Hola", " ", "mundo"], "start_time": [0, 400, 400], "end_time": [400, 400, 1000]},
                    }]
                },
                "tracks": [{
                    "id": "TRK1",
                    "type": "text",
                    "flag": 1,
                    "name": "",
                    "segments": [{
                        "id": "S1",
                        "material_id": "T1",
                        "target_timerange": {"start": 0, "duration": 1_000_000},
                    }],
                }],
            }
            with open(os.path.join(proj_dir, "draft_content.json"), "w", encoding="utf-8") as f:
                json.dump(draft, f)

            old = os.environ.get("LUFAST_PROJECTS_DIR")
            os.environ["LUFAST_PROJECTS_DIR"] = tmp
            try:
                try:
                    app = gui.CCSubsProGUI(initial_editor="lufast", initial_project=proj_dir)
                    app.withdraw()
                    app.update_idletasks()
                except tk.TclError:
                    self.skipTest("Tkinter display not available")
                    return
                try:
                    self.assertEqual(app.target_editor.get(), "lufast")
                    self.assertTrue(app._is_lufast_project(proj_dir))
                    self.assertEqual(os.path.abspath(app.selected_project_path.get()), os.path.abspath(proj_dir))
                    self.assertIn("LuFast", app.lbl_proj_section.cget("text"))
                    self.assertLessEqual(app.winfo_reqheight(), 700)
                finally:
                    app.destroy()
            finally:
                if old is None:
                    os.environ.pop("LUFAST_PROJECTS_DIR", None)
                else:
                    os.environ["LUFAST_PROJECTS_DIR"] = old

    def test_close_lufast_subtitle_gaps_preserves_highlights_and_pasos(self):
        from core.capcut_draft import close_lufast_subtitle_gaps
        data = {
            "tracks": [
                {
                    "id": "main",
                    "type": "text",
                    "name": "",
                    "segments": [
                        {"id": "s1", "target_timerange": {"start": 0, "duration": 500_000}},
                        {"id": "s2", "target_timerange": {"start": 540_000, "duration": 400_000}},
                        {"id": "s3", "target_timerange": {"start": 1_400_000, "duration": 300_000}},
                    ],
                },
                {
                    "id": "hl",
                    "type": "text",
                    "name": "",
                    "segments": [
                        {"id": "h1", "target_timerange": {"start": 100_000, "duration": 300_000}},
                        {"id": "h2", "target_timerange": {"start": 1_500_000, "duration": 300_000}},
                    ],
                },
                {
                    "id": "pasos",
                    "type": "text",
                    "name": "Pasos",
                    "segments": [
                        {"id": "p1", "target_timerange": {"start": 0, "duration": 400_000}},
                        {"id": "p2", "target_timerange": {"start": 800_000, "duration": 400_000}},
                    ],
                },
            ]
        }
        healed = close_lufast_subtitle_gaps(data)
        self.assertEqual(healed, 2)
        main_segs = data["tracks"][0]["segments"]
        self.assertEqual(main_segs[0]["target_timerange"]["duration"], 540_000)
        self.assertEqual(main_segs[1]["target_timerange"]["duration"], 860_000)
        # Highlights and Pasos tracks must keep their original gaps
        self.assertEqual(data["tracks"][1]["segments"][0]["target_timerange"]["duration"], 300_000)
        self.assertEqual(data["tracks"][2]["segments"][0]["target_timerange"]["duration"], 400_000)


if __name__ == "__main__":
    unittest.main()
