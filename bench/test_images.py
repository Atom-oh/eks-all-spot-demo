"""00-image.sh without arguments must push every tag that the manifests pull. Nothing is built or deployed here."""
import glob, os, pathlib, re, subprocess, tempfile, unittest
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
NAMES = ("APP_TAG", "LOAD_TAG", "TOOLS_TAG", "SEARCH_LOAD_TAG")

def lib(command, **extra):
    env = {q: v for q, v in os.environ.items() if q not in NAMES} | extra
    with tempfile.TemporaryDirectory() as work:
        return subprocess.run(["bash", "-c", f'source "$1"; {command}', "-", f"{ROOT}/scripts/lib.sh"], env=env | {"WORK": work}, capture_output=True, text=True, check=True).stdout.split()
def pulled(tags):
    """file -> tags: "${IMAGE}:tag" in a manifest, and the version of an application whose image is ${IMAGE}."""
    out = {}
    for f in glob.glob(f"{ROOT}/app-manifests/**/*.yaml", recursive=True):
        s = re.sub(r"(?m)(^|\s)#.*$", "", pathlib.Path(f).read_text()); got = re.findall(r"\$\{IMAGE\}:(\$\{\w+\}|[\w.-]+)", s)
        if re.search(r'image: "?\$\{IMAGE\}"?\s*[,}\n]', s): got += re.findall(r'\bversion: "?(\$\{\w+\}|[\w.-]+)', s)
        if got: out[os.path.relpath(f, ROOT)] = {re.sub(r"\$\{(\w+)\}", lambda m: tags[m[1]], t) for t in got}
    return out

class Tags(unittest.TestCase):
    def check(self, **extra):
        tags = dict(zip(NAMES, lib("printf '%s\\n' " + " ".join(f'"${n}"' for n in NAMES), **extra))); made = lib("image_tags", **extra); found = pulled(tags)
        for f in ("app-manifests/fare/services.yaml", "app-manifests/fare/load.yaml", "app-manifests/fare/guard.yaml", "app-manifests/search/zone.yaml", "app-manifests/webapp.yaml"): self.assertIn(f, found)
        for f, t in found.items(): self.assertLessEqual(t, set(made), f)
        self.assertEqual(len(made), len(set(made)), "a second push of an immutable tag fails")
    def test_the_defaults(self): self.check()
    def test_a_new_tag_from_the_environment(self): self.check(APP_TAG="g9")
    def test_the_script_uses_the_list(self): self.assertIn("${TAGS:-$(image_tags)}", pathlib.Path(ROOT, "scripts/00-image.sh").read_text())

if __name__ == "__main__": unittest.main()
