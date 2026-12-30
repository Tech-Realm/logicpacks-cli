"""lp deploy finds the backends the server builds from a generated Dockerfile (Go, Rust, Rails, Ruby + Procfile, Deno, Bun, Django),
says so in the plan line, names what it found when it finds nothing, and leaves Rust's target/ out of the upload. No network."""
import io
import os
import shutil
import sys
import tarfile
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp import deploy  # noqa: E402


class Stacks(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def w(self, rel, body=""):
        p = os.path.join(self.d, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(body)

    def rt(self):
        be = deploy.backend_at(self.d)
        return be and be["runtime"]

    def test_go_rust_deno(self):
        self.w("go.mod", "module m\n")
        self.assertEqual(self.rt(), "go")
        os.remove(os.path.join(self.d, "go.mod"))
        self.w("Cargo.toml", "[package]\nname='x'\n")
        self.assertEqual(self.rt(), "rust")
        os.remove(os.path.join(self.d, "Cargo.toml"))
        self.w("deno.jsonc", "{}")
        self.assertEqual(self.rt(), "deno")

    def test_rails_even_with_package_json(self):
        self.w("Gemfile", 'gem "rails", "~> 8.0"\n')
        self.w("package.json", '{"dependencies": {"express": "4"}}')
        self.assertEqual(self.rt(), "rails")

    def test_ruby_needs_procfile(self):
        self.w("Gemfile", 'gem "sinatra"\n')
        self.assertIsNone(self.rt())
        self.w("Procfile", "web: bundle exec ruby app.rb -p $PORT\n")
        self.assertEqual(self.rt(), "ruby")

    def test_bun(self):
        self.w("package.json", '{"dependencies": {"hono": "4"}}')
        self.w("index.ts", "Bun.serve({ fetch: app.fetch })\n")
        self.assertEqual(self.rt(), "bun")

    def test_hono_on_node_stays_node(self):
        self.w("package.json", '{"dependencies": {"hono": "4", "@hono/node-server": "1"}}')
        self.w("package-lock.json", "{}")
        self.w("index.ts", "serve(app)\n")
        self.assertEqual(self.rt(), "node")

    def test_django_is_python_with_its_own_plan_line(self):
        self.w("manage.py", "os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mysite.settings')  # django\n")
        self.w("requirements.txt", "Django\n")
        be = deploy.backend_at(self.d)
        self.assertEqual(be["runtime"], "python")
        p, line = deploy._plan(self.d, None, be)
        self.assertIn("Django", line)

    def test_plan_line_for_a_stack(self):
        self.w("go.mod", "module m\n")
        p, line = deploy._plan(self.d, None, deploy.backend_at(self.d))
        self.assertEqual(p["backend"]["runtime"], "go")
        self.assertIn("Go image built on LogicPacks from a generated Dockerfile", line)

    def test_found_files(self):
        self.w("Procfile", "web: ./x\n")
        self.w("README.md")
        self.assertEqual(deploy._found_files(self.d), "Procfile")
        self.assertEqual(deploy._found_files(os.path.join(self.d, "nope")), "the folder does not exist")

    def test_monorepo_sees_go_and_rust_services(self):
        for sub, f in (("api", "go.mod"), ("server", "Cargo.toml")):
            self.w(os.path.join(sub, f), "x")
        self.assertEqual(sorted(c["dir"] for c in deploy._monorepo(self.d)), ["api", "server"])

    def test_rust_target_not_uploaded(self):
        self.w("Cargo.toml", "[package]\nname='x'\n")
        self.w("src/main.rs", "fn main(){}")
        self.w("target/release/x", "big")
        self.w("src/target/keep.rs", "")
        blob, _ = deploy.pack_dir(self.d)
        names = tarfile.open(fileobj=io.BytesIO(blob)).getnames()
        self.assertIn("src/main.rs", names)
        self.assertIn("src/target/keep.rs", names)
        self.assertFalse([n for n in names if n.startswith("target/")])


if __name__ == "__main__":
    unittest.main()
