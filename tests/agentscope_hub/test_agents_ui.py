"""The "Agents" name, the Hermes look (webui/build.py patches 9 and 10) and the
agents that sync keeps out of the hub (sync.NOT_IN_HUB)."""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from agentscope_hub import sync
from agentscope_hub.webui import build

FRONTEND = build.SOURCE
FILES = ("index.html", "package.json", "src/index.css", "src/i18n/locales/en.json",
         "src/components/layout/AppSidebar.tsx", "src/components/chat/ChatContent.tsx",
         "src/components/chat/tool-renderers/_shared.tsx", "src/App.tsx", "src/pages/chat/index.tsx",
         "src/pages/chat/ChatViewport.tsx", "src/i18n/index.ts")


class FakeAPI:
    def __init__(self):
        self.calls = []

    def items(self, path, key):
        return []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        return {"agent_id": f"id-{body['name']}"}


class SyncTests(unittest.TestCase):
    def test_sync_skips_non_gamedev_agents(self):
        api = FakeAPI()
        ids = sync.ensure_agents(api)
        for name in sync.NOT_IN_HUB:
            self.assertNotIn(name, ids)
        for name in ("batman", "openmu-godot", "godot-dev", "cpp-native", "webgames-dev", "manager"):
            self.assertIn(name, ids)


@unittest.skipUnless(FRONTEND.is_dir(), "no upstream frontend checkout")
class WebUITests(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp())
        for name in FILES:
            (self.work / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(FRONTEND / name, self.work / name)
        (self.work / "public").mkdir()

    def tearDown(self):
        shutil.rmtree(self.work)

    def run_patches(self):
        build.patch_agents_name(self.work)
        build.patch_hermes_look(self.work)

    def test_owner_sees_agents_and_hermes_look(self):
        self.run_patches()
        self.run_patches()  # a second run changes nothing
        page = (self.work / "index.html").read_text()
        self.assertIn("<title>Agents</title>", page)
        self.assertIn("classList.add('dark')", page)
        sidebar = (self.work / "src/components/layout/AppSidebar.tsx").read_text()
        self.assertEqual(sidebar.count('<span className="agents-wordmark">Agents</span>'), 1)
        self.assertNotIn("<AgentScope ", sidebar)
        self.assertNotIn("an AgentScope service", (self.work / "src/i18n/locales/en.json").read_text())
        css = (self.work / "src/index.css").read_text()
        self.assertEqual(css.count("Patch 10 (coding-cli)"), 1)
        for token in ("#041c1c", "#ffe6cb", "#34d399", "'Oswald Variable'", "'Mona Sans Variable'"):
            self.assertIn(token, css)
        deps = json.loads((self.work / "package.json").read_text())["dependencies"]
        self.assertTrue(set(build.HERMES_FONTS) <= set(deps))
        self.assertIn("<svg", (self.work / "public/agentscope.svg").read_text())


    def run_page_patches(self):
        # Patches 5, 7 and 12 run once on the fresh copy, as in the build.
        sidebar = self.work / "src/components/layout/AppSidebar.tsx"
        build.patch_sidebar(sidebar)
        build.patch_whatsapp(sidebar)
        build.patch_memory(sidebar)
        build.patch_hub_pages(self.work)

    def test_hub_pages_in_the_layout_and_removed_pages(self):
        """Patch 13: Accounts and WhatsApp are routes of the UI; Channels,
        Knowledge Bases, the tour and the language button are gone; the
        Memory button (patch 12) stays."""
        self.run_page_patches()
        build.patch_hub_pages(self.work)  # a second run of patch 13 changes nothing
        sidebar = (self.work / "src/components/layout/AppSidebar.tsx").read_text()
        for gone in ("navigate('/channel')", "navigate('/knowledge')", "handleStartTour", "handleToggleLanguage",
                     "useOnborda", "'Claude accounts'", "window.location.assign"):
            self.assertNotIn(gone, sidebar)
        for kept in ("navigate('/accounts')", "navigate('/whatsapp')", "tooltip={{ children: 'Accounts'"):
            self.assertEqual(sidebar.count(kept), 1, kept)
        self.assertEqual(sidebar.count("navigate('/memory')"), 1)
        self.assertLess(sidebar.index("navigate('/skill')"), sidebar.index("navigate('/memory')"))
        self.assertLess(sidebar.index("navigate('/credential')"), sidebar.index("navigate('/accounts')"))
        self.assertLess(sidebar.index("navigate('/accounts')"), sidebar.index("navigate('/whatsapp')"))
        app = (self.work / "src/App.tsx").read_text()
        for gone in ("Onborda", "KnowledgePage", "ChannelPage", "buildChatTour"):
            self.assertNotIn(gone, app)
        for route in ("path: '/accounts', element: <AccountsPage />", "path: '/whatsapp', element: <WhatsAppPage />",
                      "path: '/claude-accounts', element: <Navigate to=\"/accounts\" replace />"):
            self.assertEqual(app.count(route), 1, route)
        self.assertIn("<RouterProvider router={router} />", app)
        self.assertNotIn("ChatTourController", (self.work / "src/pages/chat/index.tsx").read_text())
        self.assertIn("useKbRetired() || true", (self.work / "src/pages/chat/ChatViewport.tsx").read_text())
        self.assertIn("lng: 'en'", (self.work / "src/i18n/index.ts").read_text())
        for name in build.HUB_PAGES:
            self.assertTrue((self.work / "src/pages/hub" / name).is_file(), name)


class JevCardTests(unittest.TestCase):
    """The JEV (TypeSafe) card of the Accounts page (service.jev_card)."""

    def setUp(self):
        from agentscope_hub import service
        self.service = service
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = (service.JEV_KEY_FILE, service.JEV_RUNS, dict(service._JEV))
        service.JEV_KEY_FILE = self.tmp / "typesafe_api_key.env"
        service.JEV_RUNS = str(self.tmp / "runs/*/telemetry/run.json")
        service._JEV.update(at=0.0, card=None)
        self.env = os.environ.pop("TYPESAFE_API_KEY", None)

    def tearDown(self):
        self.service.JEV_KEY_FILE, self.service.JEV_RUNS, jev = self.saved
        self.service._JEV.clear()
        self.service._JEV.update(jev)
        if self.env is not None:
            os.environ["TYPESAFE_API_KEY"] = self.env
        shutil.rmtree(self.tmp)

    def test_no_key(self):
        card = self.service.jev_card(fetch=lambda key: self.fail("no key, no call"), now=100.0)
        self.assertEqual(card["status"], "nokey")
        self.assertFalse(card["key"])

    def test_key_models_usage_and_cache(self):
        self.service.JEV_KEY_FILE.write_text("# note\nexport TYPESAFE_API_KEY='ts-secret-1234'\n")
        run = self.tmp / "runs/r1/telemetry"
        run.mkdir(parents=True)
        (run / "run.json").write_text(json.dumps({"started": 50.0, "usage": [
            {"kind": "llm", "model": "claude", "calls": 9, "input": 9, "output": 9},
            {"kind": "decision", "model": "jev-1.13.0", "calls": 3, "input": 120, "output": 12}]}))
        calls = []

        def fetch(key):
            calls.append(key)
            return 200, {"models": [{"name": "jev-latest"}, {"name": "jev-preview"}]}

        card = self.service.jev_card(fetch=fetch, now=100.0)
        self.assertEqual(calls, ["ts-secret-1234"])
        self.assertEqual(card["status"], "ready")
        self.assertEqual(card["models"], ["jev-latest", "jev-preview"])
        self.assertEqual((card["usage"]["runs"], card["usage"]["calls"], card["usage"]["input"],
                          card["usage"]["output"]), (1, 3, 120, 12))
        self.assertNotIn("ts-secret-1234", json.dumps(card))
        self.service.jev_card(fetch=fetch, now=200.0)  # kept for 5 minutes
        self.assertEqual(len(calls), 1)

    def test_refused_key(self):
        os.environ["TYPESAFE_API_KEY"] = "ts-bad"
        try:
            card = self.service.jev_card(fetch=lambda key: (401, {}), now=100.0)
        finally:
            del os.environ["TYPESAFE_API_KEY"]
        self.assertEqual(card["status"], "refused")


class StableFontTests(unittest.TestCase):
    def test_fonts_get_stable_names_for_service_pages(self):
        out = Path(tempfile.mkdtemp())
        try:
            (out / "assets").mkdir()
            for prefix in build.STABLE_FONTS.values():
                (out / "assets" / f"{prefix}Ab12.woff2").write_bytes(prefix.encode())
            build.stable_fonts(out)
            for name, prefix in build.STABLE_FONTS.items():
                self.assertEqual((out / "fonts" / f"{name}.woff2").read_bytes(), prefix.encode())
            pages = Path(sync.__file__).parent
            for page in ("accounts.html", "whatsapp.html"):
                text = (pages / page).read_text()
                for name in build.STABLE_FONTS:
                    self.assertIn(f'url("fonts/{name}.woff2")', text)
                self.assertIn("#041c1c", text)
        finally:
            shutil.rmtree(out)


if __name__ == "__main__":
    unittest.main()
